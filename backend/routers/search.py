"""P0/P1 检索路由：平台内容统一搜索（帖子 / 视频 / 直播）

- GET /api/search                关键词检索，支持类型过滤、分页
- GET /api/search/suggest        搜索建议（标题前缀命中，给前端下拉用）
- GET /api/search/route          单输入框意图判定（检索 or 对话），纯判定不查库
- GET /api/search/smart          智能入口：判定 + 按需直接返回结果/对话上下文
- GET  /api/search/semantic      纯向量语义检索（P2）
- GET  /api/search/hybrid        全文 + 向量 RRF 融合检索（P2）
- POST /api/search/rebuild       全量重建索引（仅管理员）
- POST /api/search/embedding/rebuild  全量重建向量（仅管理员）
- GET  /api/search/stats         索引 / 向量规模自检

设计原则：完全离线、零外部依赖，不调用任何第三方服务。
"""
import logging

from fastapi import APIRouter, Depends, Query

from auth import get_optional_user, require_admin
from query_router import ROUTE_CHAT, route as route_query
from search_index import ALL_SOURCES, rebuild_all, search as do_search
import embedding

router = APIRouter(prefix="/api/search", tags=["search"])
logger = logging.getLogger("search")


@router.get("")
def search_content(
    q: str = Query(..., min_length=1, max_length=60, description="搜索关键词"),
    type: str = Query("all", description="内容类型：all / post / video / live"),
    page: int = Query(1, ge=1, le=100),
    size: int = Query(10, ge=1, le=50),
    user=Depends(get_optional_user),
):
    """统一内容检索：返回按相关度排序的帖子/视频/直播列表。"""
    source_type = (type or "all").strip().lower()
    if source_type not in ALL_SOURCES and source_type != "all":
        source_type = "all"
    result = do_search(q, source_type=source_type, page=page, size=size)
    result["type"] = source_type
    return result


@router.get("/suggest")
def suggest(
    q: str = Query(..., min_length=1, max_length=30),
    limit: int = Query(8, ge=1, le=20),
    user=Depends(get_optional_user),
):
    """搜索建议：取相关度最高的若干条标题，供输入框下拉展示。"""
    result = do_search(q, source_type="all", page=1, size=limit)
    titles = [
        {"title": it["title"], "type": it["source_type"], "id": it["source_id"]}
        for it in result.get("items", [])
    ]
    return {"query": q, "suggestions": titles}


@router.get("/route")
def route_only(
    q: str = Query(..., min_length=1, max_length=60, description="用户输入原文"),
    user=Depends(get_optional_user),
):
    """只做意图判定，不查库：用于前端在用户输入时即时切换入口样式。"""
    return route_query(q)


@router.get("/smart")
def smart_entry(
    q: str = Query(..., min_length=1, max_length=60, description="用户输入原文"),
    type: str = Query("all", description="chat 预检索时的内容类型过滤"),
    size: int = Query(10, ge=1, le=50),
    mode: str = Query("hybrid", description="检索模式：hybrid 混合 / fts 仅全文"),
    user=Depends(get_optional_user),
):
    """单输入框智能入口。

    search 分支：直接返回检索结果，前端照常渲染列表；
    chat 分支：返回 route=chat，若 need_retrieval 则同时给出站内预检索结果
              （context），供 P3 对话层作为回答依据，避免模型凭空编造平台内容。
    前端只需调这一个接口，按 route 字段决定展开结果列表还是打开对话浮窗。
    """
    decision = route_query(q)

    if decision["route"] != ROUTE_CHAT:
        source_type = (type or "all").strip().lower()
        if source_type not in ALL_SOURCES and source_type != "all":
            source_type = "all"
        if (mode or "").strip().lower() == "fts":
            result = do_search(q, source_type=source_type, page=1, size=size)
        else:
            result = embedding.hybrid_search(q, source_type=source_type, size=size)
        result.update({
            "route": decision["route"],
            "confidence": decision["confidence"],
            "reasons": decision["reasons"],
            "type": source_type,
        })
        return result

    payload = {
        "route": ROUTE_CHAT,
        "confidence": decision["confidence"],
        "reasons": decision["reasons"],
        "need_retrieval": decision["need_retrieval"],
        "query": q,
        "context": [],
        "total": 0,
    }
    if decision["need_retrieval"] and decision["search_terms"]:
        try:
            hits = embedding.hybrid_search(decision["search_terms"], source_type="all", size=8)
        except embedding.ModelNotReady:
            hits = do_search(decision["search_terms"], source_type="all", page=1, size=8)
        items = hits.get("items", []) or []
        # 相对阈值：低于头名 45% 且低于绝对 8 分的视为噪声丢弃，
        # 否则「库里三分准」会把「篮球纪念品为什么贵」一起塞给对话层当依据。
        if items:
            top = items[0].get("score") or 0.0
            # 绝对门槛用 12 而不是 8：实测"有没有说唱歌手的新闻"这类站内无对应内容的提问，
            # 仍会靠单字命中捞到 10 分左右的脑机接口/AR 眼镜文章，被当成回答依据反而误导。
            # 真实相关的头名分在 56~160（GTA6 56.7、库里 72.5、影之刃零 160），12 分不会误伤。
            floor = max(12.0, top * 0.45)
            items = [i for i in items if (i.get("score") or 0.0) >= floor]
        payload["context"] = items[:5]
        payload["total"] = len(payload["context"])
    return payload


@router.get("/semantic")
def semantic(
    q: str = Query(..., min_length=1, max_length=60),
    type: str = Query("all", description="内容类型：all / post / video / live"),
    size: int = Query(10, ge=1, le=50),
    min_sim: float = Query(0.45, ge=0.0, le=1.0, description="余弦相似度绝对下限"),
    user=Depends(get_optional_user),
):
    """纯向量语义检索：用于验证「换一种说法也能搜到」。"""
    source_type = (type or "all").strip().lower()
    if source_type not in ALL_SOURCES and source_type != "all":
        source_type = "all"
    try:
        result = embedding.semantic_search(q, source_type=source_type,
                                           size=size, min_sim=min_sim)
    except embedding.ModelNotReady as e:
        return {"error": "semantic_unavailable", "detail": str(e), "items": [], "total": 0}
    result["type"] = source_type
    return result


@router.get("/hybrid")
def hybrid(
    q: str = Query(..., min_length=1, max_length=60),
    type: str = Query("all", description="内容类型：all / post / video / live"),
    size: int = Query(10, ge=1, le=50),
    user=Depends(get_optional_user),
):
    """全文 + 向量双路召回，RRF 融合排序。"""
    source_type = (type or "all").strip().lower()
    if source_type not in ALL_SOURCES and source_type != "all":
        source_type = "all"
    result = embedding.hybrid_search(q, source_type=source_type, size=size)
    result["type"] = source_type
    return result


@router.get("/stats")
def stats(user=Depends(get_optional_user)):
    """索引规模自检：各类内容条数与向量覆盖情况，用于确认索引/向量是否同步。"""
    from db import db_cursor
    with db_cursor() as cur:
        rows = cur.execute(
            "SELECT source_type, COUNT(*) AS n FROM search_index GROUP BY source_type"
        ).fetchall()
        vec_rows = cur.execute(
            "SELECT source_type, COUNT(*) AS n FROM semantic_vectors WHERE dim > 0"
            " GROUP BY source_type"
        ).fetchall() if embedding.is_ready() else []
    counts = {r["source_type"]: r["n"] for r in rows}
    vectors = {r["source_type"]: r["n"] for r in vec_rows}
    return {
        "indexed": counts,
        "total": sum(counts.values()),
        "vectors": vectors,
        "vector_total": sum(vectors.values()),
        "embedding_ready": embedding.is_ready(),
        "pending_vector": {k: counts.get(k, 0) - vectors.get(k, 0) for k in counts},
    }


@router.post("/embedding/rebuild")
def rebuild_vectors(user=Depends(require_admin)):
    """全量重建向量（管理员）：换模型或索引大规模变动后使用。"""
    try:
        result = embedding.rebuild_vectors()
    except embedding.ModelNotReady as e:
        return {"status": "error", "detail": str(e)}
    logger.info("管理员 %s 触发向量重建: %s", user.get("username"), result)
    return {"status": "ok", "rebuilt": result}


@router.post("/rebuild")
def rebuild(user=Depends(require_admin)):
    """全量重建索引（管理员）：新库初始化或历史数据补齐时使用。"""
    result = rebuild_all()
    logger.info("管理员 %s 触发索引重建: %s", user.get("username"), result)
    return {"status": "ok", "rebuilt": result}
