"""P3 工具层：本地模型可调用的站内数据工具

模型自己不掌握平台内容，涉及站内事实时必须走这里的工具，避免凭空编造。
工具结果全部序列化为 JSON 回灌给模型，单个结果按 token 预算做截断。

工具清单：
- search_platform  站内语义 + 全文混合检索（帖子 / 视频 / 直播）
- hot_content      榜单类查询：热门帖子 / 视频 / 直播
- platform_stats   平台规模与审核数据自检
"""
import json
import logging

import embedding
from db import db_cursor
from search_index import search as fts_search

logger = logging.getLogger("agent_tools")

# 单条依据的摘要截断长度，控制回灌给 7B 模型的 token 量
SNIPPET_LIMIT = 80
LINK_MAP = {
    "post": "post.html?id={sid}",
    "video": "video.html?id={sid}",
    "live": "live_room.html?id={sid}",
}
TYPE_ALIAS = {"all": "all", "post": "post", "posts": "post", "video": "video", "videos": "video", "live": "live",
              "帖子": "post", "视频": "video", "直播": "live"}


def _norm_type(t: str) -> str:
    return TYPE_ALIAS.get((t or "all").strip().lower(), "all")


def _slim(item: dict) -> dict:
    st = item.get("source_type") or "post"
    sid = item.get("source_id")
    snip = (item.get("snippet") or "").replace("\n", " ").strip()
    if len(snip) > SNIPPET_LIMIT:
        snip = snip[:SNIPPET_LIMIT] + "…"
    return {
        "type": st,
        "id": sid,
        "title": item.get("title") or "",
        "snippet": snip,
        "category": item.get("category") or "",
        "created_at": (item.get("created_at") or "")[:10],
        "link": (LINK_MAP.get(st, "post.html?id={sid}")).format(sid=sid),
    }


def search_platform(query: str, source_type: str = "all", size: int = 5) -> dict:
    """站内混合检索：向量 + 全文 RRF 融合，短关键词退回纯全文避免语义噪声。"""
    query = (query or "").strip()
    source_type = _norm_type(source_type)
    size = max(1, min(int(size or 5), 8))
    if not query:
        return {"query": query, "total": 0, "items": [], "note": "空查询"}
    try:
        res = embedding.hybrid_search(query, source_type=source_type, size=size)
        items = res.get("items") or []
        mode = res.get("mode") or "hybrid"
    except embedding.ModelNotReady:
        res = fts_search(query, source_type=source_type, page=1, size=size)
        items = res.get("items") or []
        mode = "fts"
    except Exception as e:
        logger.warning("工具检索失败，回落全文: %s", e)
        res = fts_search(query, source_type=source_type, page=1, size=size)
        items = res.get("items") or []
        mode = "fts"
    return {"query": query, "type": source_type, "mode": mode, "total": res.get("total", len(items)),
            "items": [_slim(i) for i in items]}


def hot_content(kind: str = "post", size: int = 5) -> dict:
    """榜单查询：按热度字段取前 N 条（帖子看点赞，视频看播放，直播看在线人数）。"""
    kind = _norm_type(kind)
    size = max(1, min(int(size or 5), 10))
    items = []
    with db_cursor() as cur:
        if kind in ("post", "all"):
            cur.execute(
                "SELECT id, title, category, like_count, comment_count, created_at FROM posts "
                "WHERE status='visible' ORDER BY like_count DESC, id DESC LIMIT ?", (size,))
            for r in cur.fetchall():
                items.append({"type": "post", "id": r[0], "title": r[1], "category": r[2] or "",
                              "heat": f"点赞 {r[3]} / 评论 {r[4]}", "created_at": (r[5] or "")[:10],
                              "link": LINK_MAP["post"].format(sid=r[0])})
            if kind == "post":
                return {"kind": "post", "items": items}
        if kind in ("video", "all"):
            cur.execute(
                "SELECT id, title, category, view_count, created_at FROM videos "
                "WHERE status='approved' ORDER BY view_count DESC, id DESC LIMIT ?", (size,))
            for r in cur.fetchall():
                items.append({"type": "video", "id": r[0], "title": r[1], "category": r[2] or "",
                              "heat": f"播放 {r[3]}", "created_at": (r[4] or "")[:10],
                              "link": LINK_MAP["video"].format(sid=r[0])})
            if kind == "video":
                return {"kind": "video", "items": items}
        if kind in ("live", "all"):
            cur.execute(
                "SELECT id, title, viewer_count, status, created_at FROM live_rooms "
                "WHERE status='live' ORDER BY viewer_count DESC, id DESC LIMIT ?", (size,))
            for r in cur.fetchall():
                items.append({"type": "live", "id": r[0], "title": r[1], "category": "",
                              "heat": f"在线 {r[2]} / 状态 {r[3]}", "created_at": (r[4] or "")[:10],
                              "link": LINK_MAP["live"].format(sid=r[0])})
    return {"kind": kind, "items": items}


def platform_stats() -> dict:
    """平台规模与合规数据：公开可见内容量、全量计数、审核处置量、检索索引规模。"""
    out = {}
    with db_cursor() as cur:
        # 主口径：只统计用户实际可见的内容，与列表接口状态白名单保持一致
        for t, label, cond in (("posts", "帖子", "status='visible'"),
                               ("videos", "视频", "status='approved'"),
                               ("live_rooms", "直播间", "status='live'"),
                               ("comments", "评论", "status='visible'"),
                               ("danmaku", "弹幕", "status='visible'")):
            try:
                out[label] = cur.execute(f"SELECT COUNT(*) FROM {t} WHERE {cond}").fetchone()[0]
            except Exception:
                pass
        # 辅助口径：全量计数，便于解释未公开部分
        for t, label in (("posts", "帖子含未公开"), ("videos", "视频含未公开"),
                         ("live_rooms", "直播间含未开播")):
            try:
                out[label] = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except Exception:
                pass
        for t, label in (("violations", "违规记录"), ("banned_words", "违禁词"),
                         ("appeals", "申诉")):
            try:
                out[label] = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            except Exception:
                pass
    try:
        out["向量检索就绪"] = embedding.is_ready()
    except Exception:
        out["向量检索就绪"] = False
    return out


# ---------------------------------------------------------------- 工具注册

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "search_platform",
            "description": "站内内容检索。当用户询问本站有哪些帖子、视频、直播，或需要平台内的具体内容作为回答依据时调用。返回标题、摘要与访问链接。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索词，取用户问题里的核心实体或主题词，不要带疑问句整句"},
                    "type": {"type": "string", "enum": ["all", "post", "video", "live"], "description": "内容类型，默认 all"},
                    "size": {"type": "integer", "description": "返回条数，1-8，默认 5"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "hot_content",
            "description": "榜单查询：取平台上最热门的帖子、视频或直播。用户问“最近什么最火”“热门有哪些”时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["post", "video", "live"], "description": "榜单类型，默认 post"},
                    "size": {"type": "integer", "description": "返回条数，1-10，默认 5"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "platform_stats",
            "description": "平台规模与合规数据统计：帖子/视频/直播/评论数量、违规处置量、违禁词数量、检索索引状态。用户问平台有多少内容、审核情况时调用。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]

_TOOL_IMPL = {
    "search_platform": search_platform,
    "hot_content": hot_content,
    "platform_stats": platform_stats,
}


def run_tool(name: str, args: dict) -> dict:
    """执行工具，异常不外抛，统一转成 {"error": ...} 回灌给模型。"""
    fn = _TOOL_IMPL.get(name)
    if not fn:
        return {"error": f"未知工具 {name}"}
    if not isinstance(args, dict):
        args = {}
    try:
        return fn(**{k: v for k, v in args.items() if v is not None})
    except TypeError as e:
        return {"error": f"参数不匹配: {e}"}
    except Exception as e:
        logger.warning("工具 %s 执行失败: %s", name, e)
        return {"error": str(e)}


def dump(obj) -> str:
    """工具结果序列化：紧凑 JSON，控制回灌长度。"""
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return text if len(text) <= 3000 else text[:3000] + "…(截断)"
