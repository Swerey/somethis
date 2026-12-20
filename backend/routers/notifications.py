"""站内通知接口

口径：
- 全部接口要求登录，未登录返回 401
- 仅返回当前用户自己的通知，越权访问他人通知一律 404
- 支持按已读状态、通知类型过滤；分页沿用 page / page_size（上限 50）
- 已读操作为幂等：重复标记不报错
"""

import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from auth import get_current_user
from db import db_cursor

router = APIRouter(prefix="/api/me/notifications", tags=["me"])

PAGE_SIZE_MAX = 50
NOTIFICATION_TYPES = (
    "comment", "reply", "video_comment", "video_reply",
    "like", "follow", "report_result", "appeal_result",
)


def _page_args(page: int, page_size: int):
    try:
        p = max(1, int(page or 1))
    except (TypeError, ValueError):
        p = 1
    try:
        size = int(page_size or 20)
    except (TypeError, ValueError):
        size = 20
    size = max(1, min(PAGE_SIZE_MAX, size))
    return p, size, (p - 1) * size


def _row_to_dict(row, cur=None) -> dict:
    d = dict(row)
    d["is_read"] = bool(d.get("is_read"))
    d["target_id"] = int(d.get("target_id") or 0)
    return d


@router.get("")
def list_notifications(page: int = 1, page_size: int = 20, unread_only: int = 0,
                       type: str = "", user=Depends(get_current_user)):
    """我的通知列表，按时间倒序；unread_only=1 只看未读，type 可按通知类型过滤"""
    uid = int(user["id"])
    page, page_size, offset = _page_args(page, page_size)
    ntype = (type or "").strip().lower()
    if ntype and ntype not in NOTIFICATION_TYPES:
        raise HTTPException(status_code=400, detail="不支持的通知类型")

    where = ["n.user_id=?"]
    params = [uid]
    if unread_only:
        where.append("n.is_read=0")
    if ntype:
        where.append("n.type=?")
        params.append(ntype)
    where_sql = " AND ".join(where)

    with db_cursor() as cur:
        total = int(cur.execute(
            f"SELECT COUNT(*) FROM notifications n WHERE {where_sql}", params).fetchone()[0])
        unread = int(cur.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0",
            (uid,)).fetchone()[0])
        cur.execute(
            "SELECT n.id, n.type, n.title, n.content, n.target_type, n.target_id, "
            "n.link, n.is_read, n.created_at, n.actor_id, "
            "COALESCE(u.nickname, u.username, '') AS actor_name, u.avatar AS actor_avatar "
            f"FROM notifications n LEFT JOIN users u ON u.id=n.actor_id "
            f"WHERE {where_sql} ORDER BY n.id DESC LIMIT ? OFFSET ?",
            params + [page_size, offset])
        items = [_row_to_dict(r) for r in cur.fetchall()]
    return {"total": total, "unread": unread, "page": page, "page_size": page_size,
            "items": items}


@router.get("/unread-count")
def unread_count(user=Depends(get_current_user)):
    """未读总数 + 分类未读数，供导航角标使用"""
    uid = int(user["id"])
    with db_cursor() as cur:
        rows = cur.execute(
            "SELECT type, COUNT(*) AS c FROM notifications WHERE user_id=? AND is_read=0 "
            "GROUP BY type", (uid,)).fetchall()
    by_type = {r["type"]: int(r["c"]) for r in rows}
    return {"total": sum(by_type.values()), "by_type": by_type}


@router.post("/read-all")
def read_all(user=Depends(get_current_user)):
    """全部标为已读，返回本次影响条数"""
    uid = int(user["id"])
    with db_cursor() as cur:
        cur.execute("UPDATE notifications SET is_read=1 WHERE user_id=? AND is_read=0", (uid,))
        affected = int(cur.rowcount or 0)
    return {"ok": True, "read": affected}


@router.post("/{notification_id}/read")
def read_one(notification_id: int, user=Depends(get_current_user)):
    """单条标为已读；不属于自己的通知返回 404"""
    uid = int(user["id"])
    with db_cursor() as cur:
        row = cur.execute(
            "SELECT id FROM notifications WHERE id=? AND user_id=?",
            (notification_id, uid)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="通知不存在")
        cur.execute("UPDATE notifications SET is_read=1 WHERE id=?", (notification_id,))
    return {"ok": True, "id": notification_id}
