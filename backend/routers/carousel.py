"""主页推荐轮播：公开聚合接口 + 管理端置顶管理接口

- GET /api/carousel        ：置顶优先 + 热度/最新交替聚合，上限 8
- POST /api/admin/carousel ：新增/更新置顶项（幂等，同类型+目标重复则更新）
- DELETE /api/admin/carousel/{id} ：取消置顶
- PUT  /api/admin/carousel/{id}   ：更新置顶项（排序/生效时间）

置顶项仅存 carousel_items 表，聚合项每次动态计算，目标被删除/封禁时自动跳过。
"""
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from db import db_cursor
from auth import require_admin

router = APIRouter(prefix="/api", tags=["carousel"])

MAX_ITEMS = 8
HOT_TAKE = 6
LATEST_TAKE = 2
INSERT_POSITIONS = {2, 5}  # 最新帖穿插位置（热度为主、穿插 1-2 个最新）


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# 修复（第三项）：轮播封面真实化。
# 原实现帖子一律 cover=None、视频直接取 videos.cover_url，导致 /api/carousel 返回的
# 8 条 cover_url 全为 null，前端只能渲染占位纹理。
# 现按「真实存在的静态图」优先：视频原封面 → 该条目专属封面 → 通用兜底封面。
STATIC_DIR = Path(__file__).resolve().parents[2] / "static"


def _cover_exists(url: str) -> bool:
    try:
        return bool(url) and (STATIC_DIR / url.lstrip("/")).is_file()
    except (OSError, ValueError):
        return False


def _cover_for(kind: str, tid: int, t: dict) -> Optional[str]:
    if kind == "video":
        cu = (t.get("cover_url") or "").strip()
        if _cover_exists(cu):
            return cu
        for cand in (f"/uploads/covers/video_{tid}.jpg", "/uploads/covers/video_default.jpg"):
            if _cover_exists(cand):
                return cand
        return None
    for cand in (f"/uploads/covers/post_{tid}.jpg", "/uploads/covers/post_default.jpg"):
        if _cover_exists(cand):
            return cand
    return None


def _item_url(kind: str, tid: int) -> str:
    return f"post.html?id={tid}" if kind == "post" else f"video.html?id={tid}"


def _fetch_target(cur, kind: str, tid: int):
    """拉取目标详情；帖子需 visible、视频需 approved，否则视为不可用返回 None。"""
    if kind == "post":
        row = cur.execute(
            "SELECT id, title, summary, category, like_count, comment_count, status "
            "FROM posts WHERE id=?",
            (tid,),
        ).fetchone()
        if not row or row["status"] != "visible":
            return None
        return dict(row)
    row = cur.execute(
        "SELECT id, title, description, cover_url, view_count, status FROM videos WHERE id=?",
        (tid,),
    ).fetchone()
    if not row or row["status"] != "approved":
        return None
    return dict(row)


def _build(kind: str, tid: int, t: dict, pinned: bool = False, pinned_id: int = 0,
           sort_order=None, order: int = 0) -> dict:
    cover = _cover_for(kind, tid, t)
    return {
        "id": pinned_id,
        "kind": kind,
        "target_id": tid,
        "title": t["title"],
        "summary": t.get("summary") or t.get("description") or "",
        "cover_url": cover,
        "url": _item_url(kind, tid),
        "is_pinned": pinned,
        # P1-2 四：显式下发排序字段，前端据此可稳定控制顺序；
        # 动态聚合项没有人工排序值，统一给 None（前端按 order 自然序兜底）。
        "sort_order": sort_order,
        "order": order,
    }


# 历史字段兼容：早期 carousel_items 可能只有 order_index/sort/position/weight/seq 之类字段，
# 也可能完全没有排序字段（只有自增 id）。统一在这里解析出可用的 ORDER BY。
_LEGACY_ORDER_COLS = ("order_index", "sort", "position", "weight", "seq")


def _carousel_columns(cur) -> set:
    try:
        return {r["name"] for r in cur.execute("PRAGMA table_info(carousel_items)").fetchall()}
    except Exception:
        return set()


def _sorted_by(cols: set) -> str:
    """标注本次使用的排序口径，供接口自检。"""
    if "sort_order" in cols:
        return "sort_order"
    for c in _LEGACY_ORDER_COLS:
        if c in cols:
            return f"legacy:{c}"
    return "rowid"


def _resolve_order(cur) -> str:
    """按实际表结构拼 ORDER BY：sort_order 优先，缺失时回落历史字段，最后用 rowid 保证稳定。"""
    cols = _carousel_columns(cur)
    parts = []
    if "sort_order" in cols:
        parts.append("COALESCE(sort_order, 0) ASC")
    for c in _LEGACY_ORDER_COLS:
        if c in cols:
            parts.append(f'COALESCE("{c}", 0) ASC')
    if "created_at" in cols:
        parts.append("created_at ASC")
    parts.append("rowid ASC")
    return ", ".join(parts)


def _fetch_hot(cur, exclude_keys, limit):
    """热度聚合：帖子 like+comment*2、视频 view_count，按热度降序。"""
    rows = cur.execute(
        "SELECT 'post' AS kind, id FROM posts WHERE status='visible' ORDER BY (like_count + comment_count * 2) DESC, id DESC LIMIT ?",
        (limit * 2,),
    ).fetchall()
    out = []
    for r in rows:
        key = ("post", r["id"])
        if key in exclude_keys:
            continue
        t = _fetch_target(cur, "post", r["id"])
        if t:
            out.append(_build("post", r["id"], t))
        if len(out) >= limit:
            break
    rows = cur.execute(
        "SELECT id FROM videos WHERE status='approved' ORDER BY view_count DESC, id DESC LIMIT ?",
        (limit * 2,),
    ).fetchall()
    for r in rows:
        key = ("video", r["id"])
        if key in exclude_keys:
            continue
        t = _fetch_target(cur, "video", r["id"])
        if t:
            out.append(_build("video", r["id"], t))
        if len(out) >= limit:
            break
    return out


def _fetch_latest(cur, exclude_keys, limit):
    rows = cur.execute(
        "SELECT 'post' AS kind, id FROM posts WHERE status='visible' ORDER BY id DESC LIMIT ?",
        (limit * 2,),
    ).fetchall()
    out = []
    for r in rows:
        key = ("post", r["id"])
        if key in exclude_keys:
            continue
        t = _fetch_target(cur, "post", r["id"])
        if t:
            out.append(_build("post", r["id"], t))
        if len(out) >= limit:
            break
    return out


def _merge_interspersed(hot, latest, capacity):
    """热度为主、在指定位置穿插最新，去重后返回。"""
    merged = []
    seen = set()
    hi = li = 0
    while len(merged) < capacity and (hi < len(hot) or li < len(latest)):
        if len(merged) in INSERT_POSITIONS and li < len(latest):
            cand = latest[li]
            li += 1
            key = (cand["kind"], cand["target_id"])
            if key in seen:
                continue
            merged.append(cand)
            seen.add(key)
        elif hi < len(hot):
            cand = hot[hi]
            hi += 1
            key = (cand["kind"], cand["target_id"])
            if key in seen:
                continue
            merged.append(cand)
            seen.add(key)
        elif li < len(latest):
            cand = latest[li]
            li += 1
            key = (cand["kind"], cand["target_id"])
            if key in seen:
                continue
            merged.append(cand)
            seen.add(key)
        else:
            break
    return merged


@router.get("/carousel")
def get_carousel():
    now = _now()
    items = []
    pinned_keys = set()
    with db_cursor() as cur:
        cols = _carousel_columns(cur)
        # 历史表可能没有 sort_order 列：只 SELECT 真实存在的列，避免旧库直接 500
        pick = ["id", "item_type", "item_id"] + (["sort_order"] if "sort_order" in cols else [])
        rows = cur.execute(
            "SELECT " + ", ".join(pick) + " FROM carousel_items "
            "WHERE (start_at IS NULL OR start_at <= ?) AND (end_at IS NULL OR end_at > ?) "
            "ORDER BY " + _resolve_order(cur) + " LIMIT ?",
            (now, now, MAX_ITEMS),
        ).fetchall()
        pos = 0
        for row in rows:
            kind, tid = row["item_type"], row["item_id"]
            t = _fetch_target(cur, kind, tid)
            if not t:
                continue
            so = row["sort_order"] if "sort_order" in cols else None
            items.append(_build(kind, tid, t, pinned=True, pinned_id=row["id"],
                                sort_order=so, order=pos))
            pinned_keys.add((kind, tid))
            pos += 1
        capacity = MAX_ITEMS - len(items)
        if capacity > 0:
            hot = _fetch_hot(cur, pinned_keys, capacity)
            latest = _fetch_latest(cur, pinned_keys, min(capacity, LATEST_TAKE))
            for it in _merge_interspersed(hot, latest, capacity):
                it["order"] = pos
                pos += 1
                items.append(it)
    return {
        "ok": True,
        "items": items,
        "total": len(items),
        "pinned_count": len(pinned_keys),
        # 便于联调核对：本次实际命中的排序口径（sort_order / legacy:xxx / rowid）
        "sorted_by": _sorted_by(cols),
    }


class CarouselUpsertReq(BaseModel):
    item_type: str = Field(..., pattern="^(post|video)$")
    item_id: int = Field(..., gt=0)
    sort_order: int = Field(0, ge=0)
    start_at: str = Field("", max_length=64)
    end_at: str = Field("", max_length=64)
    # 历史字段别名：老客户端/老管理页可能发 order / order_index / position
    order: Optional[int] = None
    order_index: Optional[int] = None
    position: Optional[int] = None


class CarouselUpdateReq(BaseModel):
    sort_order: Optional[int] = None
    start_at: str = Field("", max_length=64)
    end_at: str = Field("", max_length=64)
    order: Optional[int] = None
    order_index: Optional[int] = None
    position: Optional[int] = None


def _explicit(req) -> set:
    """本次请求显式传入的字段名（兼容 pydantic v1 / v2）。"""
    return set(getattr(req, "model_fields_set", None) or getattr(req, "__fields_set__", set()) or set())


def _pick_order(req, default: int = 0) -> int:
    """排序值取值优先级：显式 sort_order > 历史别名 order/order_index/position > 默认。"""
    given = _explicit(req)
    if "sort_order" in given and req.sort_order is not None:
        return max(0, int(req.sort_order))
    for alias in ("order", "order_index", "position"):
        if alias in given:
            v = getattr(req, alias, None)
            if v is not None:
                return max(0, int(v))
    return default


@router.post("/admin/carousel")
def upsert_carousel(req: CarouselUpsertReq, user=Depends(require_admin)):
    with db_cursor() as cur:
        t = _fetch_target(cur, req.item_type, req.item_id)
        if not t:
            raise HTTPException(400, "目标不存在或不可用于轮播（帖子需可见、视频需已通过）")
        start_at = req.start_at.strip() or None
        end_at = req.end_at.strip() or None
        so = _pick_order(req, 0)
        existing = cur.execute(
            "SELECT id FROM carousel_items WHERE item_type=? AND item_id=?",
            (req.item_type, req.item_id),
        ).fetchone()
        if existing:
            cur.execute(
                "UPDATE carousel_items SET sort_order=?, start_at=?, end_at=?, created_by=? WHERE id=?",
                (so, start_at, end_at, user["id"], existing["id"]),
            )
            return {"ok": True, "id": existing["id"], "updated": True, "sort_order": so}
        cur.execute(
            "INSERT INTO carousel_items (item_type, item_id, sort_order, start_at, end_at, created_by) "
            "VALUES (?,?,?,?,?,?)",
            (req.item_type, req.item_id, so, start_at, end_at, user["id"]),
        )
        return {"ok": True, "id": cur.lastrowid, "updated": False, "sort_order": so}


@router.delete("/admin/carousel/{item_id}")
def delete_carousel(item_id: int, user=Depends(require_admin)):
    with db_cursor() as cur:
        cur.execute("DELETE FROM carousel_items WHERE id=?", (item_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "置顶项不存在")
    return {"ok": True, "deleted": item_id}


@router.put("/admin/carousel/{item_id}")
def update_carousel(item_id: int, req: CarouselUpdateReq, user=Depends(require_admin)):
    with db_cursor() as cur:
        row = cur.execute("SELECT * FROM carousel_items WHERE id=?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(404, "置顶项不存在")
        cur.execute(
            "UPDATE carousel_items SET sort_order=?, start_at=?, end_at=?, created_by=? WHERE id=?",
            (_pick_order(req, row["sort_order"] if "sort_order" in row.keys() else 0),
             req.start_at.strip() or None, req.end_at.strip() or None, user["id"], item_id),
        )
    return {"ok": True, "id": item_id}


class CarouselReorderReq(BaseModel):
    ids: list = Field(default_factory=list)
    order_ids: list = Field(default_factory=list)  # 历史别名


@router.put("/admin/carousel")
def reorder_carousel(req: CarouselReorderReq, user=Depends(require_admin)):
    """按传入 id 顺序批量重写 sort_order（0,1,2...），保证前台顺序完全可控。"""
    ids = []
    for v in (req.ids or []) + (req.order_ids or []):
        try:
            i = int(v)
        except Exception:
            continue
        if i > 0 and i not in ids:
            ids.append(i)
    if not ids:
        raise HTTPException(400, "请提供要排序的置顶项 id 列表")
    with db_cursor() as cur:
        hit = 0
        for idx, cid in enumerate(ids):
            cur.execute(
                "UPDATE carousel_items SET sort_order=?, created_by=? WHERE id=?",
                (idx, user["id"], cid),
            )
            hit += cur.rowcount or 0
    return {"ok": True, "count": len(ids), "updated": hit}
