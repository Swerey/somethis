"""语义检索：bge-small-zh-v1.5 本地向量化 + SQLite 向量表 + 向量召回

为什么自建而不是调接口：
  毕设要求不依赖第三方商用 AI 接口，向量化必须本地跑。
  模型只用 transformers + torch（项目环境已具备），不引入 sentence-transformers，
  避免为了一个 mean-pooling 多装一整条依赖链。

设计要点：
  1) 模型延迟加载：首次调用才读权重，不影响服务启动；
  2) 向量存 SQLite：条目量级几百～几万，用 BLOB 存 float32 已足够，
     不引入 faiss/hnswlib；进程内缓存矩阵，索引变更时失效；
  3) 文本=f"{标题} {分类} {摘要}"：摘要已是正文分片，比整篇正文更贴近检索意图；
  4) 与 FTS5 的融合用 RRF（Reciprocal Rank Fusion）：只融合排名不融合分数量纲，
     FTS5 的 0~225 分与余弦 0~1 无法直接相加，RRF 正好回避这个问题。
"""
import logging
import os
import threading
from functools import lru_cache

import numpy as np

from config import MODEL_DIR
from db import db_cursor

logger = logging.getLogger("embedding")

# 索引内 source_type 的帖类口径：现行写入用复数 "posts"（与 models.SOURCE_POST、
# violations.source_type 一致），历史索引里是单数 "post"。
# 这里不 import search_index，避免与 search_index 对 embedding 的延迟导入互相牵扯。
_POST_TYPES = ("posts", "post")
_OK_STATUS = {"posts": "visible", "post": "visible",
              "video": "approved", "live": "live"}


def _canon_post(source_type: str) -> str:
    """写入侧规范化：帖子统一落复数口径。"""
    st = (source_type or "").strip().lower()
    return "posts" if st == "post" else st


def _types_of(source_type: str) -> list:
    """把任意口径展开成索引/向量表里可能存在的取值集合（兼容历史单数）。"""
    st = (source_type or "").strip().lower()
    return list(_POST_TYPES) if st in _POST_TYPES else [st]

# 模型目录不再硬编码：由 config.MODEL_DIR 统一解析
# （环境变量 SOMEWHERE_MODEL_DIR / BGE_MODEL_DIR 优先 → 项目根 models/bge-small-zh-v1.5 → 历史路径兜底）
# bge 中文模型的检索指令前缀，查询侧必须带、文档侧不能带
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
DEVICE = os.environ.get("BGE_DEVICE", "cpu")
MAX_LEN = 256

_model_lock = threading.Lock()
_matrix_lock = threading.Lock()
_matrix_cache = {"key": None, "ids": [], "types": [], "vecs": None}


class ModelNotReady(RuntimeError):
    """模型缺失或加载失败，接口层据此返回 503 而非 500。"""


@lru_cache(maxsize=1)
def _load():
    """加载分词器与模型（进程内只加载一次）。"""
    if not os.path.isdir(MODEL_DIR):
        raise ModelNotReady(f"本地向量模型目录不存在：{MODEL_DIR}")
    try:
        import torch
        from transformers import AutoModel, AutoTokenizer
    except Exception as e:  # 依赖缺失
        raise ModelNotReady(f"向量模型依赖不可用：{e}")

    try:
        tok = AutoTokenizer.from_pretrained(MODEL_DIR)
        model = AutoModel.from_pretrained(MODEL_DIR)
    except Exception as e:
        raise ModelNotReady(f"向量模型加载失败：{e}")

    model.eval()
    if DEVICE != "cpu":
        try:
            model = model.to(DEVICE)
        except Exception:
            logger.warning("向量模型迁移到 %s 失败，回退 CPU", DEVICE)
    torch.set_num_threads(max(1, min(8, os.cpu_count() or 1)))
    return tok, model


def is_ready() -> bool:
    return os.path.isdir(MODEL_DIR)


def _encode(texts, is_query: bool = False, batch: int = 16) -> np.ndarray:
    """文本 → 归一化向量（mean pooling + L2 norm）。"""
    if not texts:
        return np.zeros((0, 512), dtype=np.float32)
    tok, model = _load()
    import torch

    if is_query:
        texts = [QUERY_PREFIX + t for t in texts]

    out = []
    for i in range(0, len(texts), batch):
        chunk = texts[i:i + batch]
        enc = tok(chunk, padding=True, truncation=True, max_length=MAX_LEN,
                  return_tensors="pt")
        if DEVICE != "cpu":
            enc = {k: v.to(DEVICE) for k, v in enc.items()}
        with torch.no_grad():
            hidden = model(**enc).last_hidden_state
        mask = enc["attention_mask"].unsqueeze(-1).float()
        vec = (hidden * mask).sum(1) / mask.sum(1).clamp(min=1e-6)
        vec = torch.nn.functional.normalize(vec, p=2, dim=1)
        out.append(vec.cpu().numpy().astype(np.float32))
    return np.vstack(out)


# ------------------------------------------------------------------ 向量表

def ensure_vec_schema() -> None:
    with db_cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS semantic_vectors ("
            " source_type TEXT NOT NULL,"
            " source_id INTEGER NOT NULL,"
            " dim INTEGER NOT NULL,"
            " vec BLOB NOT NULL,"
            " content_hash TEXT DEFAULT '',"
            " updated_at TEXT DEFAULT '',"
            " PRIMARY KEY (source_type, source_id))"
        )


def _doc_text(row) -> str:
    parts = [row["title"] or "", row["category"] or "", row["snippet"] or ""]
    return " ".join(p for p in parts if p).strip()[:400]


def _hash(text: str) -> str:
    import hashlib
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _load_index_rows(source_type: str = "all"):
    sql = ("SELECT source_type, source_id, title, snippet, category, status "
           "FROM search_index")
    params = []
    # 帖子按兼容集合匹配：复数（现行写入）+ 单数（历史索引）
    cond = ("((source_type IN ('posts', 'post') AND status='visible')"
            " OR (source_type='video' AND status='approved')"
            " OR (source_type='live' AND status='live'))")
    if source_type and source_type != "all":
        types = _types_of(source_type)
        sql += " WHERE source_type IN (%s) AND " % ",".join("?" * len(types)) + cond
        params.extend(types)
    else:
        sql += " WHERE " + cond
    with db_cursor() as cur:
        return [dict(r) for r in cur.execute(sql, params).fetchall()]


def rebuild_vectors(source_type: str = "all") -> dict:
    """全量重建向量（幂等，可反复跑）。"""
    ensure_vec_schema()
    rows = _load_index_rows(source_type)
    if not rows:
        return {"total": 0, "encoded": 0, "skipped": 0}

    with db_cursor() as cur:
        raw_old = {(r["source_type"], r["source_id"]): r["content_hash"]
                   for r in cur.execute(
                       "SELECT source_type, source_id, content_hash FROM semantic_vectors"
                       " WHERE dim > 0"
                   ).fetchall()}
        # 同一帖子若同时存在复数与历史单数两条向量，删掉单数那条，避免召回重复
        for (st, sid) in list(raw_old):
            if st == "post" and ("posts", sid) in raw_old:
                cur.execute(
                    "DELETE FROM semantic_vectors WHERE source_type='post' AND source_id=?",
                    (sid,))
                raw_old.pop((st, sid), None)
    # 历史单数口径折算成复数后再比对，命中即跳过重编码（不因口径不同白算一遍）
    old = {(_canon_post(st), sid): h for (st, sid), h in raw_old.items()}

    todo, skipped = [], 0
    for r in rows:
        text = _doc_text(r)
        h = _hash(text)
        if old.get((_canon_post(r["source_type"]), r["source_id"])) == h:
            skipped += 1
            continue
        todo.append((r, text, h))

    encoded = 0
    if todo:
        vecs = _encode([t for _, t, _ in todo], is_query=False)
        with db_cursor() as cur:
            for (r, _t, h), v in zip(todo, vecs):
                st = _canon_post(r["source_type"])
                types = _types_of(st)
                # 先清同 id 的历史单数行，保证同一帖子在向量表里只有一条
                cur.execute(
                    "DELETE FROM semantic_vectors WHERE source_type IN (%s)"
                    " AND source_id=?" % ",".join("?" * len(types)),
                    types + [r["source_id"]])
                cur.execute(
                    "INSERT OR REPLACE INTO semantic_vectors"
                    "(source_type, source_id, dim, vec, content_hash, updated_at)"
                    " VALUES(?,?,?,?,?,datetime('now','localtime'))",
                    (st, r["source_id"], int(v.shape[0]),
                     v.astype(np.float32).tobytes(), h),
                )
            # 清理已从索引消失的条目（SQLite 不支持行值 NOT IN 列表，用 Python 算差集）
            alive = {(_canon_post(r["source_type"]), r["source_id"]) for r in rows}
            for k in old:
                if k not in alive:
                    types = _types_of(k[0])
                    cur.execute(
                        "DELETE FROM semantic_vectors WHERE source_type IN (%s)"
                        " AND source_id=?" % ",".join("?" * len(types)),
                        types + [k[1]])
        encoded = len(todo)
    invalidate_cache()
    return {"total": len(rows), "encoded": encoded, "skipped": skipped}


def sync_one(source_type: str, source_id: int) -> None:
    """单条增量同步：只重编码这一条，失败不影响主业务。

    帖子统一落复数口径；读索引、删旧向量都按兼容集合匹配，
    所以索引里还是历史单数 "post" 时也能正常同步并把该条升级为复数。
    """
    try:
        ensure_vec_schema()
        source_type = _canon_post(source_type)
        types = _types_of(source_type)
        in_clause = "source_type IN (%s)" % ",".join("?" * len(types))
        with db_cursor() as cur:
            row = cur.execute(
                "SELECT source_type, source_id, title, snippet, category, status"
                " FROM search_index WHERE " + in_clause + " AND source_id=?",
                types + [source_id],
            ).fetchone()
            if not row or row["status"] not in ("visible", "approved", "live"):
                cur.execute(
                    "DELETE FROM semantic_vectors WHERE " + in_clause + " AND source_id=?",
                    types + [source_id])
                invalidate_cache()
                return
            row = dict(row)
            text, h = _doc_text(row), _hash(_doc_text(row))
            # 先清同 id 的历史单数行，避免与将要写入的复数行并存
            cur.execute(
                "DELETE FROM semantic_vectors WHERE " + in_clause + " AND source_id=?",
                types + [source_id])
            cur.execute(
                "INSERT OR REPLACE INTO semantic_vectors"
                "(source_type, source_id, dim, vec, content_hash, updated_at)"
                " VALUES(?,?,?,?,?,datetime('now','localtime'))",
                (source_type, source_id, 0, b"", h),
            )
        v = _encode([text], is_query=False)[0]
        with db_cursor() as cur:
            cur.execute(
                "UPDATE semantic_vectors SET dim=?, vec=?, content_hash=?,"
                " updated_at=datetime('now','localtime')"
                " WHERE " + in_clause + " AND source_id=?",
                (int(v.shape[0]), v.tobytes(), h) + tuple(types) + (source_id,),
            )
        invalidate_cache()
    except Exception as e:
        logger.warning("向量增量同步失败 %s/%s: %s", source_type, source_id, e)


def remove_vector(source_type: str, source_id: int) -> None:
    try:
        ensure_vec_schema()
        types = _types_of(_canon_post(source_type))
        with db_cursor() as cur:
            cur.execute(
                "DELETE FROM semantic_vectors WHERE source_type IN (%s) AND source_id=?"
                % ",".join("?" * len(types)),
                types + [source_id])
        invalidate_cache()
    except Exception as e:
        logger.warning("向量删除失败 %s/%s: %s", source_type, source_id, e)


# ------------------------------------------------------------------ 检索

def invalidate_cache() -> None:
    with _matrix_lock:
        _matrix_cache["key"] = None


def _matrix():
    """加载 (ids, types, 向量矩阵)，用条数+最大 updated_at 做缓存键。"""
    ensure_vec_schema()
    with db_cursor() as cur:
        key = cur.execute(
            "SELECT COUNT(*) c, IFNULL(MAX(updated_at),'') m, IFNULL(SUM(dim),0) d"
            " FROM semantic_vectors").fetchone()
        key = (key["c"], key["m"], key["d"])
        with _matrix_lock:
            if _matrix_cache["key"] == key and _matrix_cache["vecs"] is not None:
                return _matrix_cache["ids"], _matrix_cache["types"], _matrix_cache["vecs"]
        rows = [dict(r) for r in cur.execute(
            "SELECT source_type, source_id, dim, vec FROM semantic_vectors"
            " WHERE dim > 0").fetchall()]

    ids, types, vecs = [], [], []
    for r in rows:
        try:
            v = np.frombuffer(r["vec"], dtype=np.float32)
        except Exception:
            continue
        if v.size != r["dim"]:
            continue
        ids.append((r["source_type"], r["source_id"]))
        types.append(r["source_type"])
        vecs.append(v)
    mat = np.vstack(vecs).astype(np.float32) if vecs else np.zeros((0, 512), dtype=np.float32)
    with _matrix_lock:
        _matrix_cache.update({"key": key, "ids": ids, "types": types, "vecs": mat})
    return ids, types, mat


def semantic_search(q: str, source_type: str = "all", size: int = 10,
                    min_sim: float = 0.45, rel: float = 0.95) -> dict:
    """纯向量召回。返回结构与 search_index.search 对齐，便于前端复用。

    阈值标定依据（bge-small-zh + 站内 116 条语料实测）：
      「库里三分」      相关 0.607/0.606/0.600，下一条直接跌到 0.514
      「国庆旅游攻略」  相关 0.519，之后 0.481/0.469 全是无关
      「想换台续航好的手机」0.542 手机，0.527/0.525 却是篮球新闻
    可见相关与无关的绝对差距只有 0.01~0.09，单靠绝对阈值切不干净。
    因此双约束：绝对下限 min_sim 挡住整体偏低的长句，
    相对下限 top*rel 砍掉紧贴头名但语义无关的条目（宁缺勿滥）。
    """
    q = (q or "").strip()
    empty = {"query": q, "total": 0, "page": 1, "size": size,
             "match_mode": "semantic", "items": []}
    if not q:
        return empty

    ids, types, mat = _matrix()
    if mat.shape[0] == 0:
        return empty

    qv = _encode([q], is_query=True)[0]
    scores = mat @ qv

    order = np.argsort(-scores)
    best = float(scores[order[0]]) if order.size else 0.0
    floor = max(min_sim, best * rel)
    if floor > 0.98:  # 近乎完全命中时不要把唯一结果也切掉
        floor = min(floor, 0.98)
    picked = []
    for i in order:
        if float(scores[i]) < floor:
            break
        if source_type and source_type != "all" and types[i] not in _types_of(source_type):
            continue
        picked.append((ids[i], float(scores[i])))
        if len(picked) >= max(size * 3, 60):
            break

    if not picked:
        return empty

    # 与 FTS5 的白名单保持一致，避免把下架/待审内容捞回来
    cand = {f"{t}|{i}": s for (t, i), s in picked}
    by_type = {}
    for key in cand:
        st, sid = key.split("|")
        by_type.setdefault(st, []).append(int(sid))

    rows = []
    with db_cursor() as cur:
        for st, sid_list in by_type.items():
            # 向量表里的 st 可能仍是历史单数，索引里可能已是复数，按兼容集合回表
            st_types = _types_of(st)
            sql = ("SELECT source_type, source_id, title, snippet, url, cover, category,"
                   " author, status, created_at FROM search_index"
                   " WHERE source_type IN (%s) AND source_id IN (%s)"
                   % (",".join("?" * len(st_types)),
                      ",".join("?" * len(sid_list))))
            rows += [dict(r) for r in cur.execute(sql, st_types + sid_list).fetchall()]

    items, seen = [], set()
    for r in rows:
        if r["status"] != _OK_STATUS.get(r["source_type"]):
            continue
        if (r["source_type"], r["source_id"]) in seen:
            continue
        seen.add((r["source_type"], r["source_id"]))
        key = f'{r["source_type"]}|{r["source_id"]}'
        sim = cand.get(key)
        if sim is None:
            # 索引与向量口径一复一单时的回退取分（同一帖子，id 不会变）
            sim = cand.get(f'posts|{r["source_id"]}',
                           cand.get(f'post|{r["source_id"]}', 0.0))
        r["score"] = round(sim * 100, 2)
        r["similarity"] = round(sim, 4)
        items.append(r)
    items.sort(key=lambda r: -r["score"])

    return {"query": q, "total": len(items), "page": 1, "size": size,
            "match_mode": "semantic", "items": items[:size]}


def rrf_fuse(*ranked_lists, k: int = 60, weights=None) -> list:
    """Reciprocal Rank Fusion：按排名融合多路召回，回避分数量纲问题。"""
    if not ranked_lists:
        return []
    weights = weights or [1.0] * len(ranked_lists)
    table = {}
    for w, items in zip(weights, ranked_lists):
        for rank, it in enumerate(items, start=1):
            key = (it.get("source_type"), it.get("source_id"))
            slot = table.setdefault(key, {"item": dict(it), "rrf": 0.0, "ranks": {}})
            slot["rrf"] += w * (1.0 / (k + rank))
            slot["ranks"][str(rank)] = round(w * (1.0 / (k + rank)), 5)
    fused = sorted(table.values(), key=lambda s: -s["rrf"])
    out = []
    for s in fused:
        it = s["item"]
        it["rrf"] = round(s["rrf"], 6)
        out.append(it)
    return out


def hybrid_search(q: str, source_type: str = "all", size: int = 10) -> dict:
    """全文 + 向量双路召回，RRF 融合。任一路为空时自动退化为另一路。"""
    from search_index import search as fts_search

    fts = fts_search(q, source_type=source_type, page=1, size=max(size * 2, 30))

    # 极短关键词（如「GTA6」「影之刃零」）不做语义召回：
    # 实测 bge-small-zh 对 4 字以内、尤其含英文缩写的查询，句向量退化为"泛领域向量"，
    # 问「GTA6」时前 5 条全是库里、华为、量子计算，真正的 GTA6 文章排到 10 名开外。
    # 这类查询本来就是精确词匹配场景，全文检索更准，语义只会引入噪声。
    short_kw = len(q.replace(" ", "")) <= 4
    if short_kw:
        sem = {"items": [], "total": 0}
    else:
        try:
            sem = semantic_search(q, source_type=source_type, size=max(size * 2, 30))
        except ModelNotReady as e:
            logger.warning("语义召回不可用，退化为纯全文检索：%s", e)
            sem = {"items": [], "total": 0}

    fused = rrf_fuse(fts.get("items", []), sem.get("items", []), weights=[1.0, 0.8])
    # 相对阈值：低于头名 55% 的融合结果属于"顺带捞进来的"，宁可少给。
    # 例：问「库里三分」时《长安万里》票房这类条目 RRF 只有头名的一半不到。
    if fused:
        top = fused[0]["rrf"]
        fused = [f for f in fused if f["rrf"] >= top * 0.55]
    return {
        "query": q,
        "total": len(fused),
        "page": 1,
        "size": size,
        "match_mode": "fts_only" if short_kw else "hybrid",
        "fts_total": fts.get("total", 0),
        "semantic_total": sem.get("total", 0),
        "items": fused[:size],
    }

# ------------------------------------------------------------------ 异步同步
# 发帖、审核、开播都会写索引，若同步等向量编码（单条约 0.3s，首次加载模型更久）
# 用户点「发布」要卡好几秒。这里改成入队，由后台单线程慢慢消化。

import queue as _queue_mod

_task_q = _queue_mod.Queue(maxsize=5000)
_worker_lock = threading.Lock()
_worker_alive = False


def _worker_loop() -> None:
    while True:
        task = _task_q.get()
        try:
            kind, source_type, source_id = task
            if kind == "upsert":
                sync_one(source_type, source_id)
            elif kind == "remove":
                remove_vector(source_type, source_id)
            elif kind == "full":
                rebuild_vectors()
        except Exception as e:
            logger.warning("向量后台任务失败 %s: %s", task, e)
        finally:
            _task_q.task_done()


def _ensure_worker() -> None:
    global _worker_alive
    with _worker_lock:
        if _worker_alive:
            return
        t = threading.Thread(target=_worker_loop, name="vec-sync", daemon=True)
        t.start()
        _worker_alive = True


def _submit(kind: str, source_type: str = "", source_id: int = 0) -> None:
    _ensure_worker()
    try:
        _task_q.put_nowait((kind, source_type, source_id))
    except _queue_mod.Full:
        logger.warning("向量任务队列已满，丢弃 %s %s/%s", kind, source_type, source_id)


def schedule_sync(source_type: str, source_id: int) -> None:
    """业务侧写索引后调用：异步补该条向量。"""
    _submit("upsert", source_type, int(source_id))


def schedule_remove(source_type: str, source_id: int) -> None:
    """业务侧删索引后调用：异步删向量。"""
    _submit("remove", source_type, int(source_id))


def schedule_full_rebuild() -> None:
    _submit("full")


def warmup(block: bool = False) -> dict:
    """预热：把模型权重和向量矩阵提前装好，避免首个搜索请求等 15s。

    block=False 时丢给后台线程，服务启动不被拖慢。
    """
    def _run():
        try:
            _load()
            ensure_vec_schema()
            with db_cursor() as cur:
                n = cur.execute("SELECT COUNT(*) c FROM semantic_vectors").fetchone()["c"]
            if n == 0:
                rebuild_vectors()
            _matrix()
            logger.info("向量检索预热完成")
        except ModelNotReady as e:
            logger.warning("向量检索未启用：%s", e)
        except Exception as e:
            logger.warning("向量检索预热失败：%s", e)

    if block:
        _run()
        return {"ok": True}
    threading.Thread(target=_run, name="vec-warmup", daemon=True).start()
    return {"ok": True}
