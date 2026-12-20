"""P0 全文检索索引：SQLite FTS5（字级切分）+ Python 精排

设计要点：
1. SQLite 内置 unicode61 分词器对连续中文按整段切分，等于无法检索；
   这里在写入/查询两侧统一做「字 + 双字」切分（中文）与西文原词切分，绕开分词器缺陷。
2. FTS5 只负责「召回」（快、粗），最终排序在 Python 里按业务权重精排：
   标题整串命中 > 标题双字命中 > 正文双字命中 > 正文单字命中。
3. 元数据（标题原文、URL、封面、作者、时间）以 UNINDEXED 列存在同一张虚表，
   避免额外建映射表，135 条量级下 DELETE 扫描成本可忽略。
4. 索引与业务表解耦：业务侧只需在写操作后调用 upsert()/remove()，或直接用
   rebuild_all() 全量重建（新库初始化、历史数据补齐场合）。
"""
import logging
import re

from db import db_cursor

logger = logging.getLogger("search")

_CN_RUN = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[A-Za-z0-9]+")
_PUNCT = re.compile(r"[^\w\u4e00-\u9fff]+")

# 允许被搜索的内容类型 -> 业务表
# 索引内 source_type 统一写复数口径（与 models.SOURCE_POST="posts"、
# violations.source_type 对齐）；历史索引里帖子曾写单数 "post"，
# 这里保留为兼容别名，只用于「读」与「删除」，不再写入。
SOURCE_POST = "posts"
SOURCE_POST_LEGACY = "post"
SOURCE_VIDEO = "video"
SOURCE_LIVE = "live"
# 对外（前端 type 参数 / 路由白名单）仍沿用单数 post，避免破坏既有接口
ALL_SOURCES = ("post", SOURCE_VIDEO, SOURCE_LIVE)


def canon_source(source_type: str) -> str:
    """写入侧规范化：帖子统一落复数口径，其余类型原样返回。"""
    st = (source_type or "").strip().lower()
    return SOURCE_POST if st == SOURCE_POST_LEGACY else st


def index_types(source_type: str) -> tuple:
    """把任意口径的 source_type 展开成索引里可能存在的取值集合。

    'post' / 'posts' 都代表帖子，需同时命中历史单数与新复数记录；
    other 类型只有一个取值。
    """
    st = (source_type or "").strip().lower()
    if st in (SOURCE_POST, SOURCE_POST_LEGACY):
        return (SOURCE_POST, SOURCE_POST_LEGACY)
    return (st,)


# 查询侧停用词：疑问/请求/口语词不参与召回与打分。否则「库里为什么三分这么准」
# 会让「为什么」命中「篮球纪念品为什么贵」这类无关内容并抢到最高分。
# 仅作用于查询串，索引侧仍全量建 token，避免「华为」被「为」字规则误伤。
_Q_STOP = [
    "为什么", "什么时候", "什么时间", "是什么", "怎么样", "怎么办",
    "哪些", "哪个", "哪里", "是不是", "有没有", "多少钱",
    "怎么", "怎样", "如何", "能否", "可以", "请问", "告诉", "介绍",
    "一下", "值得", "推荐", "多少", "什么",
    "这么", "那么", "这样", "那样", "这里", "那里",
]
_Q_STOP.sort(key=len, reverse=True)


def strip_query_stop(q: str) -> str:
    """剥离查询中的疑问/请求词；整体被剥空时回退原文。"""
    s = q or ""
    for w in _Q_STOP:
        if w in s:
            s = s.replace(w, " ")
    s = " ".join(s.split())
    return s or (q or "")


def tokenize(text: str) -> str:
    """把文本切成 FTS5 可用的 token 串：中文出单字 + 双字，西文出原词。"""
    if not text:
        return ""
    out = []
    for seg in _CN_RUN.findall(text):
        out.extend(seg)                                  # 单字
        out.extend(seg[i:i + 2] for i in range(len(seg) - 1))  # 双字
    out.extend(_WORD.findall(text))
    return " ".join(out)


def _dedup(seq):
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _build_match(q: str):
    """构造两级 MATCH 表达式，返回 (强表达式, 弱表达式)。

    强：中文双字 + 西文前缀 —— 精确、噪声低，正常检索走这一级；
    弱：中文单字 —— 仅当强召回为空时兜底（如「神作」只记得一个字）。
    西文不能加引号，FTS5 中引号内 "abc*" 会被当字面短语，通配符失效。
    """
    q = strip_query_stop(q)
    strong, weak = [], []
    for seg in _CN_RUN.findall(q):
        if len(seg) >= 2:
            strong.extend(seg[i:i + 2] for i in range(len(seg) - 1))
            weak.extend(seg)
        else:
            weak.append(seg)
    strong.extend(f"{w}*" for w in _WORD.findall(q))
    strong_expr = " OR ".join(
        f'"{t}"' if not t.endswith("*") else t for t in _dedup(strong)
    )
    weak_expr = " OR ".join(f'"{t}"' for t in _dedup(weak + [t.rstrip("*") for t in _dedup(strong)]))
    return strong_expr, weak_expr


def ensure_schema() -> None:
    """建立 FTS5 虚表（幂等）。"""
    with db_cursor() as cur:
        cur.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
                source_type UNINDEXED,
                source_id   UNINDEXED,
                title_tok,
                body_tok,
                title       UNINDEXED,
                snippet     UNINDEXED,
                url         UNINDEXED,
                cover       UNINDEXED,
                category    UNINDEXED,
                author      UNINDEXED,
                status      UNINDEXED,
                created_at  UNINDEXED,
                tokenize = 'unicode61 remove_diacritics 2'
            )
            """
        )


def remove(source_type: str, source_id: int) -> None:
    """删除一条索引记录（内容下线/删除时调用）。

    删除时按兼容集合匹配：历史单数 "post" 与复数 "posts" 一并清掉，
    避免口径切换后旧记录残留成幽灵结果。
    """
    types = index_types(source_type)
    sql = ("DELETE FROM search_index WHERE source_type IN (%s) AND source_id=?"
           % ",".join("?" * len(types)))
    with db_cursor() as cur:
        cur.execute(sql, list(types) + [int(source_id)])
    _vec_hook("remove", source_type, source_id)


def upsert(
    source_type: str,
    source_id: int,
    title: str,
    body: str = "",
    url: str = "",
    cover: str = "",
    category: str = "",
    author: str = "",
    status: str = "",
    created_at: str = "",
    snippet_len: int = 80,
) -> None:
    """新增或更新一条索引（先删后插，保证唯一）。

    写入侧统一用 canon_source 规范化：帖子落复数 "posts"；
    先按兼容集合删除，历史上写成单数 "post" 的同一条会被顺手升级，
    不会因为口径不同而在索引里留下两条。
    """
    ensure_schema()
    source_type = canon_source(source_type)
    types = index_types(source_type)
    delete_sql = ("DELETE FROM search_index WHERE source_type IN (%s) AND source_id=?"
                  % ",".join("?" * len(types)))
    body = body or ""
    snippet = _PUNCT.sub(" ", body).strip()
    if len(snippet) > snippet_len:
        snippet = snippet[:snippet_len] + "…"
    if not snippet:
        snippet = _PUNCT.sub(" ", title or "").strip()[:snippet_len]
    try:
        with db_cursor() as cur:
            cur.execute(delete_sql, list(types) + [int(source_id)])
            cur.execute(
                "INSERT INTO search_index (source_type, source_id, title_tok, body_tok,"
                " title, snippet, url, cover, category, author, status, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    source_type, int(source_id),
                    tokenize(f"{title or ''} {category or ''}"),
                    tokenize(body),
                    title or "", snippet,
                    url or "", cover or "", category or "", author or "",
                    status or "", created_at or "",
                ),
            )
    except Exception as e:  # 索引失败不能阻断业务主流程
        logger.warning("索引写入失败 %s#%s: %s", source_type, source_id, e)
        return
    _vec_hook("upsert", source_type, source_id)


_BULK_MODE = False


def _vec_hook(kind: str, source_type: str, source_id: int) -> None:
    """把向量同步挂到索引写入之后。

    延迟导入 + 内部吞异常：embedding 依赖 torch，没装或模型缺失时
    全文检索必须照常可用，不能让语义检索的缺失拖垮主链路。
    全量重建期间置 _BULK_MODE，避免为 100 多条各排一次编码任务。
    """
    if _BULK_MODE:
        return
    try:
        import embedding
        if kind == "upsert":
            embedding.schedule_sync(source_type, source_id)
        else:
            embedding.schedule_remove(source_type, source_id)
    except Exception as e:  # noqa: BLE001
        logger.info("跳过向量同步 %s/%s: %s", source_type, source_id, e)


# ---------------------------------------------------------------- 打分

def _score(q: str, title: str, snippet: str, category: str = "") -> float:
    """业务权重精排：标题整串命中权重最高，其次双字、单字。

    全程 lower 比较：FTS5 索引侧做大小写折叠，若这里区分大小写，
    "iphone" 会命中召回但被打 0 分过滤掉。
    """
    q = (q or "").strip().lower()
    if not q:
        return 0.0
    t, b, cg = (title or "").lower(), (snippet or "").lower(), (category or "").lower()
    score = 0.0
    if q in t:
        score += 100.0
    if q in b:
        score += 40.0
    if cg and q in cg:
        score += 30.0
    q_toks = [x for x in tokenize(strip_query_stop(q)).split() if x]
    # 优先用「有效词」（双字 + 数字/西文）打分：单字噪声大、容易虚高。
    # 例：查询「GTA6 发售」若把「发」「售」都算命中，
    # 无关的「愚者不灭 10 月 22 日发售」会压过真正的 GTA6 内容。
    effective = [x for x in q_toks if len(x) >= 2 or x.isdigit()]
    if effective:
        q_toks = effective
    if not q_toks:
        return score

    def _w(tok: str) -> float:
        """词权重：西文/数字等专有名词 4，中文词 2。"""
        return 4.0 if re.search(r"[0-9a-z]", tok) else 2.0

    w_total = sum(_w(x) for x in q_toks) or 1.0
    t_set = set(x.lower() for x in tokenize(t).split())
    b_set = set(x.lower() for x in tokenize(b).split())
    c_set = set(x.lower() for x in tokenize(cg).split())

    def _hits(tokens) -> float:
        return sum(_w(x) for x in q_toks if x in tokens)

    score += 60.0 * _hits(t_set) / w_total
    score += 25.0 * _hits(b_set) / w_total
    score += 15.0 * _hits(c_set) / w_total
    return score


def search(
    q: str,
    source_type: str = "all",
    page: int = 1,
    size: int = 10,
) -> dict:
    """检索入口。source_type: all / post / video / live。

    两级召回：先用双字/前缀（强）匹配，为空才回退单字（弱）匹配，
    避免「原神」这类词被「神」单字召回污染。
    """
    q = (q or "").strip()
    empty = {"query": q, "total": 0, "page": page, "size": size, "items": []}
    if not q:
        return empty
    strong_expr, weak_expr = _build_match(q)
    if not strong_expr and not weak_expr:
        return empty

    base = (
        "SELECT source_type, source_id, title, snippet, url, cover, category,"
        " author, status, created_at FROM search_index WHERE search_index MATCH ?"
    )
    # 状态白名单：索引里可能残留 folded 帖子 / pending+rejected 视频
    # 帖子同时匹配复数（现行写入口径）与单数（历史记录），否则老索引会整批漏召回
    filter_sql = (
        " AND ((source_type IN ('posts', 'post') AND status = 'visible')"
        " OR (source_type = 'video' AND status = 'approved')"
        " OR (source_type = 'live' AND status = 'live'))"
    )
    filter_params = []
    if source_type and source_type != "all":
        _types = index_types(source_type)
        filter_sql = " AND source_type IN (%s)" % ",".join("?" * len(_types))
        filter_params = list(_types)

    rows, matched_mode = [], "strong"
    for expr, mode in ((strong_expr, "strong"), (weak_expr, "weak")):
        if not expr:
            continue
        try:
            with db_cursor() as cur:
                rows = [
                    dict(r) for r in cur.execute(
                        base + filter_sql + " LIMIT 200", [expr] + filter_params
                    ).fetchall()
                ]
        except Exception as e:
            logger.warning("检索失败 q=%s expr=%s: %s", q, expr, e)
            rows = []
        if rows:
            matched_mode = mode
            break

    for r in rows:
        r["score"] = round(_score(q, r["title"], r["snippet"], r.get("category") or ""), 2)
    # 弱召回时提高门槛：单字查询允许擦边（用户就输了一个字），
    # 多字查询若只剩单字擦边，说明库里没有该内容，应返回空而不是噪声。
    q_tok_n = len([x for x in tokenize(q).split() if x])
    if matched_mode == "strong":
        min_score = 5.0
    else:
        min_score = 20.0 if q_tok_n <= 1 else 40.0
    rows = [r for r in rows if r["score"] >= min_score]
    rows.sort(key=lambda r: (-r["score"], r.get("created_at") or ""))

    total = len(rows)
    start = max(0, (page - 1) * size)
    return {
        "query": q,
        "total": total,
        "page": page,
        "size": size,
        "match_mode": matched_mode,
        "items": rows[start:start + size],
    }


# ---------------------------------------------------------------- 全量重建

def rebuild_all() -> dict:
    """把 posts / videos / live_rooms 三张业务表全量灌进索引，返回各类条数。

    注意：必须先读完业务表、关闭连接，再逐条 upsert。
    若在 db_cursor 事务内直接调 upsert()，会给同一 SQLite 库开第二个写连接，
    WAL 下与未提交事务互斥，表现为 busy_timeout 5 秒后写入失败。
    """
    ensure_schema()
    with db_cursor() as cur:
        cur.execute("DELETE FROM search_index")

    with db_cursor() as cur:
        post_rows = [
            dict(r) for r in cur.execute(
                "SELECT p.id, p.title, p.content, p.summary, p.category, p.created_at,"
                " u.nickname FROM posts p LEFT JOIN users u ON u.id=p.user_id WHERE p.status = 'visible'"
            ).fetchall()
        ]
        video_rows = [
            dict(r) for r in cur.execute(
                "SELECT v.id, v.title, v.description, v.category, v.created_at,"
                " v.cover_url, v.cover, u.nickname FROM videos v"
                " LEFT JOIN users u ON u.id=v.user_id WHERE v.status = 'approved'"
            ).fetchall()
        ]
        live_rows = [
            dict(r) for r in cur.execute(
                "SELECT l.id, l.title, l.status, l.created_at, l.cover, u.nickname"
                " FROM live_rooms l LEFT JOIN users u ON u.id=l.user_id WHERE l.status = 'live'"
            ).fetchall()
        ]

    global _BULK_MODE
    _BULK_MODE = True
    stats = {SOURCE_POST: 0, SOURCE_VIDEO: 0, SOURCE_LIVE: 0}
    for r in post_rows:
        upsert(
            SOURCE_POST, r["id"], r["title"],
            body=f"{r['summary'] or ''} {r['content'] or ''}".strip(),
            url=f"post.html?id={r['id']}", category=r["category"] or "",
            author=r["nickname"] or "", status="visible", created_at=r["created_at"] or "",
        )
        stats[SOURCE_POST] += 1
    for r in video_rows:
        upsert(
            SOURCE_VIDEO, r["id"], r["title"], body=r["description"] or "",
            url=f"video.html?id={r['id']}", cover=r["cover_url"] or r["cover"] or "",
            category=r["category"] or "", author=r["nickname"] or "",
            status="approved", created_at=r["created_at"] or "",
        )
        stats["video"] += 1
    for r in live_rows:
        upsert(
            SOURCE_LIVE, r["id"], r["title"], body="",
            url=f"live_room.html?id={r['id']}", cover=r["cover"] or "",
            author=r["nickname"] or "", status=r["status"] or "",
            created_at=r["created_at"] or "",
        )
        stats["live"] += 1

    _BULK_MODE = False
    try:
        import embedding
        embedding.schedule_full_rebuild()
    except Exception as e:  # noqa: BLE001
        logger.info("跳过向量全量重建: %s", e)

    logger.info("检索索引重建完成: %s", stats)
    return stats


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    print("重建结果:", rebuild_all())

# 业务侧调用别名（语义更清晰，避免与 SQL 的 upsert 混淆）
upsert_index = upsert
remove_index = remove
