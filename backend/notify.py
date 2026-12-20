"""站内通知写入 helper

各业务写入口（帖子评论、视频评论、点赞、关注、举报处置、申诉审核）调用本模块，
统一产生 notifications 记录，避免每个路由各写一段 INSERT。

设计口径：
- 不给自己发通知：接收者与触发者为同一人时直接跳过（自己评论/点赞自己的内容）
- 接收者必须存在：避免产生指向不存在用户的孤儿通知（历史脏数据里出现过的现象）
- dedup=True 用于可反复切换的状态类通知（点赞、关注）：同一 actor + type + target
  已有通知时复用原记录，不重复堆积
- 本模块只写不 commit，事务边界由调用方的 db_cursor() 统一控制
- 任何写入异常都以返回 0 的方式静默降级，绝不影响主业务（评论/点赞）成功
"""

import logging

logger = logging.getLogger("audit")

TYPE_COMMENT = "comment"
TYPE_REPLY = "reply"
TYPE_VIDEO_COMMENT = "video_comment"
TYPE_VIDEO_REPLY = "video_reply"
TYPE_LIKE = "like"
TYPE_FOLLOW = "follow"
TYPE_REPORT_RESULT = "report_result"
TYPE_APPEAL_RESULT = "appeal_result"

TITLE_MAX = 80
CONTENT_MAX = 200


def push_notification(cur, user_id, ntype: str, title: str, content: str = "",
                      target_type: str = "", target_id: int = 0, link: str = "",
                      actor_id=None, dedup: bool = False) -> int:
    """写入一条通知，返回通知 id；跳过或失败时返回 0"""
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return 0
    if uid <= 0:
        return 0
    try:
        aid = int(actor_id) if actor_id is not None else None
    except (TypeError, ValueError):
        aid = None
    if aid is not None and aid == uid:
        return 0
    tid = int(target_id or 0)
    try:
        if dedup:
            row = cur.execute(
                "SELECT id FROM notifications WHERE user_id=? AND type=? AND target_type=? "
                "AND target_id=? AND actor_id IS ?",
                (uid, ntype, target_type or "", tid, aid),
            ).fetchone()
            if row is not None:
                return int(row["id"])
        if cur.execute("SELECT id FROM users WHERE id=?", (uid,)).fetchone() is None:
            return 0
        cur.execute(
            "INSERT INTO notifications (user_id, actor_id, type, title, content, "
            "target_type, target_id, link, is_read) VALUES (?,?,?,?,?,?,?,?,0)",
            (uid, aid, ntype, (title or "")[:TITLE_MAX], (content or "")[:CONTENT_MAX],
             target_type or "", tid, link or ""),
        )
        return int(cur.lastrowid or 0)
    except Exception:  # noqa: BLE001 - 通知失败不得影响主业务
        logger.warning("notification_push_failed user_id=%s type=%s", uid, ntype, exc_info=True)
        return 0
