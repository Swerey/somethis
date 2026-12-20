"""管理端路由：视频审核 / 存疑队列 / 用户管理 / 违规记录 / 统计"""
import logging
import os
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from db import db_cursor, BASE_DIR
from auth import require_admin
from audit.engine import MODEL_LATENCIES, health as engine_health
from audit.pipeline import _record_violation
from audit import rules
from audit_logs import write_audit_log
from notify import push_notification, TYPE_APPEAL_RESULT, TYPE_REPORT_RESULT
from search_index import (
    SOURCE_POST as IDX_POST,
    SOURCE_VIDEO as IDX_VIDEO,
    SOURCE_LIVE as IDX_LIVE,
    remove_index, upsert_index,
)
from models import (
    STATUS_BANNED,
    STATUS_VIDEO_APPROVED, STATUS_VIDEO_PENDING, STATUS_VIDEO_REJECTED,
    USER_STATUS_ACTIVE, USER_STATUS_BANNED,
    SOURCE_POST, SOURCE_VIDEO,
    SOURCE_DANMAKU, SOURCE_COMMENT, SOURCE_VIDEO_COMMENT, SOURCE_LIVE,
    SOURCE_LIVE_TITLE,
    CREDIT_PENALTY,
    APPEAL_PENDING, APPEAL_APPROVED, APPEAL_REJECTED,
)

router = APIRouter(prefix="/api/admin", tags=["admin"])

logger = logging.getLogger("audit")

UPLOAD_DIR = os.path.join(os.path.dirname(BASE_DIR), "uploads")
STATIC_DIR = os.path.join(os.path.dirname(BASE_DIR), "static")
AUTO_BAN_CREDIT_THRESHOLD = 30  # 信用分低于该值自动封号


def _video_thumb(cover_url: str) -> str:
    """从封面 URL 推导缩略图 URL（文件存在才返回，供管理端列表/预览回退原图）"""
    if not cover_url or not cover_url.startswith("/uploads/covers/"):
        return ""
    fname = cover_url.rsplit("/", 1)[-1]
    thumb_rel = f"/uploads/covers/thumbs/thumb_{fname}"
    if os.path.exists(os.path.join(STATIC_DIR, thumb_rel.lstrip("/"))):
        return thumb_rel
    return ""

# _SOURCE_TABLE：source_type -> 实体内容表（用于审核详情回显来源原文）。
# 注意：SOURCE_LIVE_TITLE（开播标题待审）刻意不在此表内——标题被拒时房间尚未创建，
# 不存在可回显/可更新的实体行，详情接口返回 source=None 由前端展示占位，不得报错。
_SOURCE_TABLE = {
    SOURCE_POST: "posts",
    SOURCE_VIDEO: "videos",
    SOURCE_DANMAKU: "danmaku",
    SOURCE_COMMENT: "comments",
    SOURCE_VIDEO_COMMENT: "video_comments",
    SOURCE_LIVE: "live_messages",
}


def _today_start() -> str:
    return datetime.now().strftime("%Y-%m-%d 00:00:00")


class VideoReviewReq(BaseModel):
    action: str = Field(..., pattern="^(approve|reject)$")


class ReviewBanReq(BaseModel):
    pass


class UserBanReq(BaseModel):
    action: str = Field(..., pattern="^(ban|unban)$")
    reason: str = Field("", max_length=200, description="封禁原因")
    duration_hours: int = Field(0, ge=0, le=24 * 365, description="封禁时长（小时），0 表示永久")


class ReviewBatchReq(BaseModel):
    review_ids: list[int] = Field(..., min_length=1, max_length=100)
    action: str = Field(..., pattern="^(ban|clear)$")


class BannedWordReq(BaseModel):
    word: str = Field(..., min_length=1, max_length=50)
    category: str = Field("辱骂暴力", max_length=32)
    risk_level: str = Field("mid", pattern="^(high|mid|low)$")


# 内容来源口径归一：兼容 models 源类型（posts/videos/comments/video_comment/danmaku/live）、
# 前端表名口径（posts/videos/comments/video_comments/danmaku/live_messages）与索引口径（post/video/live）
_SOURCE_ALIASES = {
    "post": SOURCE_POST, "posts": SOURCE_POST,
    "video": SOURCE_VIDEO, "videos": SOURCE_VIDEO,
    "comment": SOURCE_COMMENT, "comments": SOURCE_COMMENT,
    "video_comment": SOURCE_VIDEO_COMMENT, "video_comments": SOURCE_VIDEO_COMMENT,
    "danmaku": SOURCE_DANMAKU,
    "live": SOURCE_LIVE, "live_message": SOURCE_LIVE, "live_messages": SOURCE_LIVE,
    "live_room_title": SOURCE_LIVE_TITLE, "live_title": SOURCE_LIVE_TITLE,
    "live_room_titles": SOURCE_LIVE_TITLE,
}


def _canon_source(source_type: str) -> str:
    """把各种来源口径统一为 models 中的源类型常量，未知口径原样返回"""
    return _SOURCE_ALIASES.get((source_type or "").strip(), source_type)


def _content_notify_target(cur, source_type: str, source_id: int):
    """把处置的内容来源换算成站内通知的跳转目标 (target_type, target_id, link)

    评论类来源回溯到所属帖子/视频，保证通知点开能落到可见页面；
    弹幕、直播消息等无独立页面来源返回空跳转，前端只展示纯文本。
    """
    st = _canon_source(source_type)
    sid = int(source_id or 0)
    if st == SOURCE_POST and sid > 0:
        return "posts", sid, f"post.html?id={sid}"
    if st == SOURCE_VIDEO and sid > 0:
        return "videos", sid, f"video.html?id={sid}"
    if st == SOURCE_COMMENT and sid > 0:
        row = cur.execute("SELECT post_id FROM comments WHERE id=?", (sid,)).fetchone()
        if row is not None and row["post_id"]:
            return "posts", int(row["post_id"]), f"post.html?id={row['post_id']}"
        return "", 0, ""
    if st == SOURCE_VIDEO_COMMENT and sid > 0:
        row = cur.execute("SELECT video_id FROM video_comments WHERE id=?", (sid,)).fetchone()
        if row is not None and row["video_id"]:
            return "videos", int(row["video_id"]), f"video.html?id={row['video_id']}"
        return "", 0, ""
    return "", 0, ""


_BAN_TARGET = {
    SOURCE_POST: "posts",
    SOURCE_DANMAKU: "danmaku",
    SOURCE_COMMENT: "comments",
    SOURCE_VIDEO_COMMENT: "video_comments",
    SOURCE_LIVE: "live_messages",
}

_RESTORE_TARGET = {
    SOURCE_POST: ("posts", "visible"),
    SOURCE_VIDEO: ("videos", STATUS_VIDEO_APPROVED),
    SOURCE_DANMAKU: ("danmaku", "visible"),
    SOURCE_COMMENT: ("comments", "visible"),
    SOURCE_VIDEO_COMMENT: ("video_comments", "visible"),
    SOURCE_LIVE: ("live_messages", "visible"),
}

# 显式 no-restore / no-ban 来源（P0-2c 收尾）：
# 开播标题在房间创建前即被拒绝，review_queue 里只有标题原文与结论，没有任何
# 可恢复（也没有可封禁）的内容实体。此类来源绝不能落到 _RESTORE_TARGET /
# _BAN_TARGET 的兜底映射上（否则会拿 source_id=0 误更新 live_messages），
# 处置时仅标记 review_queue 状态 + 写审计日志。
_NO_RESTORE_SOURCES = {
    SOURCE_LIVE_TITLE: "开播标题未创建房间，无可恢复/可封禁的内容实体",
}


def _is_no_restore(source_type: str) -> bool:
    """该来源是否属于「只标记队列状态、不动任何内容表」的类型"""
    return _canon_source(source_type) in _NO_RESTORE_SOURCES


def _apply_content_ban(cur, source_type: str, source_id: int):
    """将 review_queue 指向的内容标记为 banned（复用外层连接，避免嵌套 db_cursor 死锁）"""
    if _is_no_restore(source_type):
        # 显式 no-ban：该类来源无实体行可封禁，返回 0 表示未改动任何内容表
        return 0
    table = _BAN_TARGET.get(_canon_source(source_type))
    if table is None:
        return 0
    cur.execute(f"UPDATE {table} SET status=? WHERE id=?", (STATUS_BANNED, source_id))
    return cur.rowcount


def _restore_content(cur, source_type: str, source_id: int) -> bool:
    """误判回退：把被折叠/封禁的内容恢复为可见状态（复用外层连接），返回是否真的发生恢复

    显式 no-restore 分支：SOURCE_LIVE_TITLE 这类没有实体行的来源直接返回 False，
    不做任何 SELECT/UPDATE，避免拿 source_id=0 误更新 live_messages。
    """
    if _is_no_restore(source_type):
        return False
    spec = _RESTORE_TARGET.get(_canon_source(source_type))
    if spec is None:
        return False
    table, ok_status = spec
    try:
        cur.execute(f"SELECT status FROM {table} WHERE id=?", (source_id,))
        row = cur.fetchone()
    except Exception:
        return False
    if row is None or row["status"] == ok_status:
        return False
    cur.execute(f"UPDATE {table} SET status=? WHERE id=?", (ok_status, source_id))
    return True


def _sync_index(source_type: str, source_id: int, visible: bool) -> None:
    """事务外调用：内容可见性变化后同步搜索索引。

    visible=True 表示内容刚恢复可见，需要重新入库；False 表示内容被封禁/下架，需要摘除。
    """
    source_type = _canon_source(source_type)
    if source_type in _NO_RESTORE_SOURCES:
        # 显式 no-op：无实体来源（如开播标题待审）不走任何索引增删
        return
    try:
        if source_type == SOURCE_POST:
            if not visible:
                remove_index(IDX_POST, source_id)
                return
            with db_cursor() as cur:
                row = cur.execute(
                    "SELECT p.title, p.content, p.summary, p.category, p.status, u.nickname "
                    "FROM posts p JOIN users u ON p.user_id=u.id WHERE p.id=?", (source_id,)
                ).fetchone()
            row = dict(row) if row else None
            if row and row["status"] == "visible":
                upsert_index(IDX_POST, source_id, row["title"] or "",
                             body=f"{row['summary'] or ''} {row['content'] or ''}".strip(),
                             url=f"post.html?id={source_id}",
                             category=row["category"] or "",
                             author=row["nickname"] or "", status="visible")
            else:
                remove_index(IDX_POST, source_id)
        elif source_type == SOURCE_VIDEO:
            if not visible:
                remove_index(IDX_VIDEO, source_id)
                return
            with db_cursor() as cur:
                row = cur.execute(
                    "SELECT v.*, u.nickname FROM videos v JOIN users u ON v.user_id=u.id WHERE v.id=?",
                    (source_id,)
                ).fetchone()
            row = dict(row) if row else None
            if row and row["status"] == STATUS_VIDEO_APPROVED:
                upsert_index(IDX_VIDEO, source_id, row.get("title") or "",
                             body=row.get("description") or "",
                             url=f"video.html?id={source_id}",
                             cover=row.get("cover_url") or row.get("cover") or "",
                             category=row.get("category") or "",
                             author=row.get("nickname") or "", status="approved",
                             created_at=row.get("created_at") or "")
            else:
                remove_index(IDX_VIDEO, source_id)
        elif source_type == SOURCE_LIVE and not visible:
            remove_index(IDX_LIVE, source_id)
    except Exception as e:
        logger.warning("索引同步失败 %s/%s visible=%s: %s", source_type, source_id, visible, e)


def _auto_ban_user(cur, user_id: int):
    """信用分低于阈值自动封禁用户（复用外层连接）。M6：自动封禁写审计日志。"""
    cur.execute("SELECT credit_score FROM users WHERE id=?", (user_id,))
    row = cur.fetchone()
    if row is not None and row["credit_score"] < AUTO_BAN_CREDIT_THRESHOLD:
        cur.execute("UPDATE users SET status=? WHERE id=?", (USER_STATUS_BANNED, user_id))
        write_audit_log(action="auto_ban", target_type="user", target_id=user_id,
                        detail=f"信用分低于阈值({AUTO_BAN_CREDIT_THRESHOLD})自动封禁", cur=cur)
        logger.info("auto_ban user_id=%s credit=%s", user_id, row["credit_score"])
        return True
    return False


@router.get("/videos/review")
def review_video_list(page: int = 1, page_size: int = 20, user=Depends(require_admin)):
    """待审视频队列（status=pending）"""
    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    offset = (page - 1) * page_size
    with db_cursor() as cur:
        # 同标题只保留最新一条待审（历史种子数据存在重复插入，审核队列会出现同一视频重复出现）
        total = cur.execute(
            "SELECT COUNT(*) FROM (SELECT MAX(id) AS mid FROM videos WHERE status=? GROUP BY title)",
            (STATUS_VIDEO_PENDING,),
        ).fetchone()[0]
        rows = cur.execute(
            """SELECT v.*, u.username, u.nickname FROM videos v
               JOIN users u ON v.user_id = u.id
               WHERE v.status=? AND v.id IN (
                   SELECT MAX(id) FROM videos WHERE status=? GROUP BY title
               )
               ORDER BY v.created_at DESC LIMIT ? OFFSET ?""",
            (STATUS_VIDEO_PENDING, STATUS_VIDEO_PENDING, page_size, offset),
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["thumb_url"] = _video_thumb(d.get("cover_url") or "")
        items.append(d)
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.post("/videos/{video_id}/review")
def review_video(video_id: int, req: VideoReviewReq, user=Depends(require_admin)):
    """视频审核：approve 上架 / reject 驳回"""
    with db_cursor() as cur:
        cur.execute("SELECT id FROM videos WHERE id=?", (video_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="视频不存在")
        new_status = STATUS_VIDEO_APPROVED if req.action == "approve" else STATUS_VIDEO_REJECTED
        cur.execute("UPDATE videos SET status=? WHERE id=?", (new_status, video_id))
        cur.execute(
            """SELECT v.*, u.username, u.nickname FROM videos v
               JOIN users u ON v.user_id = u.id WHERE v.id=?""",
            (video_id,),
        )
        row = dict(cur.fetchone())
        row["thumb_url"] = _video_thumb(row.get("cover_url") or "")
    if new_status == STATUS_VIDEO_APPROVED:
        upsert_index(IDX_VIDEO, video_id, row.get("title") or "",
                     body=row.get("description") or "",
                     url=f"video.html?id={video_id}",
                     cover=row.get("cover_url") or row.get("cover") or "",
                     category=row.get("category") or "",
                     author=row.get("nickname") or "", status="approved",
                     created_at=row.get("created_at") or "")
    else:
        remove_index(IDX_VIDEO, video_id)
    return {"video": row, "action": req.action}


@router.get("/videos/{video_id}/file")
def review_video_file(video_id: int, user=Depends(require_admin)):
    """管理端流式预览视频文件（待审视频也可播放）"""
    with db_cursor() as cur:
        cur.execute("SELECT file_path FROM videos WHERE id=?", (video_id,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="视频不存在")
    path = row["file_path"]
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="视频文件缺失")
    return FileResponse(path, media_type="video/mp4")


@router.get("/reviews")
def review_queue_list(page: int = 1, page_size: int = 20, status: str = "pending",
                      risk_level: str = "", source_type: str = "", label: str = "",
                      date_from: str = "", date_to: str = "", sort: str = "created",
                      user=Depends(require_admin)):
    """存疑上报队列：status + risk_level + source_type + 日期筛选；
    排序 sort：created(默认)/risk(高危优先)/reports(举报数优先)（批次二）"""
    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    offset = (page - 1) * page_size
    allowed = {"pending", "resolved", "auto_folded"}
    where_parts = []
    params: list = []
    if status == "all":
        pass
    elif status in allowed:
        where_parts.append("r.status=?")
        params.append(status)
    else:
        raise HTTPException(status_code=400, detail="status 仅支持 pending/resolved/auto_folded/all")
    if risk_level:
        if risk_level not in ("high", "mid", "low"):
            raise HTTPException(status_code=400, detail="risk_level 仅支持 high/mid/low")
        where_parts.append("r.risk_level=?")
        params.append(risk_level)
    if source_type:
        # 兼容别名口径（live_title / live_room_titles 等）统一归一到 models 源类型
        where_parts.append("r.source_type=?")
        params.append(_canon_source(source_type))
    if label:
        where_parts.append("r.label=?")
        params.append(label)
    if date_from:
        where_parts.append("r.created_at >= ?")
        params.append(date_from + " 00:00:00")
    if date_to:
        where_parts.append("r.created_at <= ?")
        params.append(date_to + " 23:59:59")
    order_map = {
        "created": "r.created_at DESC, r.id DESC",
        "risk": "CASE r.risk_level WHEN 'high' THEN 0 WHEN 'mid' THEN 1 ELSE 2 END ASC, r.created_at DESC",
        "reports": "report_count DESC, r.created_at DESC",
    }
    order_sql = order_map.get(sort, order_map["created"])
    where_sql = " AND ".join(where_parts) if where_parts else "1=1"
    with db_cursor() as cur:
        total = cur.execute(
            f"SELECT COUNT(*) FROM review_queue r WHERE {where_sql}", params
        ).fetchone()[0]
        rows = cur.execute(
            f"""SELECT r.*, u.username, u.nickname, u.credit_score,
                (SELECT COUNT(*) FROM reports rp
                 WHERE rp.target_type = r.source_type AND rp.target_id = r.source_id
                   AND rp.status = 'pending') AS report_count,
                (SELECT COUNT(*) FROM appeals a WHERE a.source_type = r.source_type AND a.source_id = r.source_id AND a.status = 'pending') AS appeal_count
               FROM review_queue r JOIN users u ON r.user_id = u.id
               WHERE {where_sql}
               ORDER BY {order_sql} LIMIT ? OFFSET ?""",
            params + [page_size, offset],
        ).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "status": status,
            "sort": sort, "items": [dict(r) for r in rows]}


@router.post("/reviews/{review_id}/ban")
def review_ban(review_id: int, user=Depends(require_admin)):
    """确认违规：内容 banned + 记违规 + 扣信用分（低分自动封号）"""
    with db_cursor() as cur:
        cur.execute("SELECT * FROM review_queue WHERE id=?", (review_id,))
        item = cur.fetchone()
        if item is None:
            raise HTTPException(status_code=404, detail="队列条目不存在")
        item = dict(item)
        if item["status"] != "pending":
            raise HTTPException(status_code=400, detail="该条目已处理")

        _apply_content_ban(cur, item["source_type"], item["source_id"])
        no_restore = _is_no_restore(item["source_type"])
        _record_violation(
            item["user_id"], item["content"], item["source_type"],
            item["source_id"], item["label"], item["risk_level"], "banned",
            _conn=cur,
        )
        cur.execute(
            "UPDATE review_queue SET status='resolved', action='ban', handled_by=?, handled_at=datetime('now','localtime') WHERE id=?",
            (user["id"], review_id),
        )
        cur.execute(
            "INSERT INTO audit_log (operator_id, action, target_type, target_id, detail) VALUES (?,?,?,?,?)",
            (user["id"], "review_ban", item["source_type"], item["source_id"],
             f"确认违规 {item['label']}/{item['risk_level']}"
             + ("（该来源无内容实体，未改动任何内容表）" if no_restore else "")),
        )
        auto_banned = _auto_ban_user(cur, item["user_id"])
        # 站内通知：告知内容作者复核结论（评论类回溯到所属帖子/视频）
        n_type, n_id, n_link = _content_notify_target(
            cur, item["source_type"], item["source_id"])
        push_notification(
            cur, item["user_id"], TYPE_REPORT_RESULT, "内容复核结果：确认违规",
            f"你的内容经复核确认违规（{item['label']}/{item['risk_level']}），已下线处理"
            + ("，信用分扣减后账号已被自动封禁" if auto_banned else ""),
            target_type=n_type, target_id=n_id, link=n_link, actor_id=user["id"],
        )
        cur.execute("SELECT credit_score, status FROM users WHERE id=?", (item["user_id"],))
        user_state = dict(cur.fetchone())
    if not no_restore:
        # no-restore 来源（如开播标题待审）没有实体也没有搜索索引，跳过索引同步
        _sync_index(item["source_type"], item["source_id"], visible=False)
    logger.info("review_ban review_id=%s user_id=%s source_type=%s source_id=%s label=%s risk=%s auto_banned=%s",
                review_id, item["user_id"], item["source_type"], item["source_id"],
                item["label"], item["risk_level"], auto_banned)
    return {"ok": True, "item": item, "user": user_state, "auto_banned": auto_banned}


@router.post("/reviews/{review_id}/clear")
def review_clear(review_id: int, user=Depends(require_admin)):
    """误判放行：队列 resolved，内容保持 visible；回退已扣信用分（T08）"""
    with db_cursor() as cur:
        cur.execute("SELECT * FROM review_queue WHERE id=?", (review_id,))
        item = cur.fetchone()
        if item is None:
            raise HTTPException(status_code=404, detail="队列条目不存在")
        if item["status"] != "pending":
            raise HTTPException(status_code=400, detail="该条目已处理")

        rollback = _rollback_violation_credit(
            cur, item["user_id"], item["source_type"], item["source_id"],
            candidates=_content_texts(cur, item["source_type"], item["source_id"]))
        no_restore = _is_no_restore(item["source_type"])
        restored = _restore_content(cur, item["source_type"], item["source_id"])
        if no_restore:
            restore_desc = "否（该来源无内容实体，仅标记队列结论）"
        else:
            restore_desc = "是" if restored else "无需"
        cur.execute(
            "UPDATE review_queue SET status='resolved', action='clear', handled_by=?, handled_at=datetime('now','localtime') WHERE id=?",
            (user["id"], review_id),
        )
        cur.execute(
            "INSERT INTO audit_log (operator_id, action, target_type, target_id, detail) VALUES (?,?,?,?,?)",
            (user["id"], "review_clear", item["source_type"], item["source_id"],
             f"误判放行{rollback}，内容恢复={restore_desc}"),
        )
        # 站内通知：告知内容作者误判已放行、信用分回退
        n_type, n_id, n_link = _content_notify_target(
            cur, item["source_type"], item["source_id"])
        push_notification(
            cur, item["user_id"], TYPE_REPORT_RESULT, "内容复核结果：误判放行",
            f"你被拦截的内容经复核判定为误判，已放行{rollback}",
            target_type=n_type, target_id=n_id, link=n_link, actor_id=user["id"],
        )
    if not no_restore:
        # no-restore 来源（如开播标题待审）不参与索引同步，避免拿 source_id=0 误操作
        _sync_index(item["source_type"], item["source_id"], visible=True)
    logger.info("review_clear review_id=%s user_id=%s source_type=%s source_id=%s rollback=%s restored=%s",
                review_id, item["user_id"], item["source_type"], item["source_id"], rollback, restored)
    return {"ok": True, "action": "clear", "rollback": rollback, "restored": restored}


def _violation_aliases(source_type: str) -> list:
    """返回同一来源的全部写法（规范名 + 历史别名），用于跨别名匹配历史违规记录"""
    st = _canon_source(source_type)
    return sorted({k for k, v in _SOURCE_ALIASES.items() if v == st} | {st})


def _find_violation(cur, user_id: int, source_type: str, source_id: int,
                    candidates: list = None, columns: str = "id, label, risk_level",
                    include_reverted: bool = False):
    """定位一条内容对应的违规记录，返回 (row, matched_by)。

    P1 修复（申诉关联缺陷）：发帖/投视频是「先审核、后入库」，审核时内容 id 还没生成，
    audit_text 收到的 source_id=0，历史 violations 里因此存在 source_id=0 的记录
    （真实库 posts 32 条、videos 1 条）。只看 source_id 精确匹配会漏掉这些记录，
    导致申诉页「原违规记录」为空、通过申诉也不回退信用分。

    匹配顺序：
      1) source_id 精确匹配（source_type 同时接受规范名与历史别名）；
      2) source_id=0/空 时用「同用户 + 同来源 + 内容完全相等」兜底；
         candidates 由调用方按业务口径精确构造（如帖子为 title+"\\n"+content），
         只做等值比较，不做模糊匹配，避免把无关违规记录关联到该申诉。
    """
    aliases = _violation_aliases(source_type)
    holder = ",".join("?" for _ in aliases)
    rev = "" if include_reverted else " AND reverted=0"
    row = cur.execute(
        f"""SELECT {columns} FROM violations
            WHERE user_id=? AND source_type IN ({holder}) AND source_id=?{rev}
            ORDER BY id DESC LIMIT 1""",
        [user_id] + aliases + [source_id],
    ).fetchone()
    if row is not None:
        return row, "source_id"
    texts = [t for t in (candidates or []) if t]
    if source_id and texts:
        row = cur.execute(
            f"""SELECT {columns} FROM violations
                WHERE user_id=? AND source_type IN ({holder})
                  AND (source_id=0 OR source_id IS NULL)
                  AND content IN ({",".join("?" for _ in texts)}){rev}
                ORDER BY id DESC LIMIT 1""",
            [user_id] + aliases + texts,
        ).fetchone()
        if row is not None:
            return row, "user_content"
    return None, None


def _content_texts(cur, source_type: str, source_id: int) -> list:
    """取被处置内容的文本，构造 violations.content 的等值候选（供 _find_violation 兜底匹配）

    审核发生在内容入库之前，历史违规记录的 content 是审核入参原文：
    帖子为「标题\\n正文」，视频为「标题 简介」，其余来源就是正文本身。
    """
    spec = _RESTORE_TARGET.get(_canon_source(source_type))
    if spec is None or not source_id:
        return []
    table = spec[0]
    try:
        if table == "videos":
            src = cur.execute(
                "SELECT title, description FROM videos WHERE id=?", (source_id,)).fetchone()
            if src is None:
                return []
            return [src["title"], f"{src['title'] or ''} {src['description'] or ''}"]
        if table == "posts":
            src = cur.execute(
                "SELECT title, content FROM posts WHERE id=?", (source_id,)).fetchone()
            if src is None:
                return []
            return [src["content"], f"{src['title'] or ''}\n{src['content'] or ''}"]
        src = cur.execute(
            f"SELECT content FROM {table} WHERE id=?", (source_id,)).fetchone()
        return [src["content"]] if src is not None else []
    except Exception:
        return []


def _rollback_violation_credit(cur, user_id: int, source_type: str, source_id: int,
                              candidates: list = None) -> dict:
    """误判回退：把该用户同来源内容最近一条未回退违规标记 reverted=1，
    恢复相应信用分并写流水；若用户因此被自动封禁则一并解封。返回回退明细。

    candidates 用于历史 source_id=0 数据的兜底定位（见 _find_violation）。
    """
    result = {"reverted": False, "refunded_credit": 0, "unbanned": False,
              "matched_by": None}
    viol, matched_by = _find_violation(
        cur, user_id, source_type, source_id,
        candidates=candidates, columns="id, risk_level, label")
    if viol is None:
        return result
    result["matched_by"] = matched_by
    penalty = CREDIT_PENALTY.get(viol["risk_level"], 1)
    cur.execute("UPDATE violations SET reverted=1 WHERE id=?", (viol["id"],))
    cur.execute(
        "UPDATE users SET credit_score = MIN(100, credit_score + ?) WHERE id=?",
        (penalty, user_id),
    )
    cur.execute(
        "INSERT INTO credit_log (user_id, delta, reason, ref_id) VALUES (?,?,?,?)",
        (user_id, penalty, "误判回退", viol["id"]),
    )
    result["reverted"] = True
    result["refunded_credit"] = penalty
    cur.execute("SELECT status FROM users WHERE id=?", (user_id,))
    if cur.fetchone()["status"] == USER_STATUS_BANNED:
        cur.execute(
            "UPDATE users SET status=? WHERE id=?",
            (USER_STATUS_ACTIVE, user_id),
        )
        result["unbanned"] = True
    return result


@router.get("/users")
def list_users(keyword: str = "", phone: str = "", sort: str = "id", page: int = 1,
               page_size: int = 20, user=Depends(require_admin)):
    """用户列表：keyword 模糊搜索（用户名/昵称/手机号）+ phone 精确搜索；排序（id/credit/username/created/status/violations）"""
    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    offset = (page - 1) * page_size
    where = ""
    params: list = []
    if keyword:
        kw = f"%{keyword}%"
        where = "WHERE u.username LIKE ? OR u.nickname LIKE ? OR u.phone LIKE ?"
        params = [kw, kw, kw]
    elif phone:
        where = "WHERE u.phone LIKE ?"
        params = [f"%{phone}%"]
    order = {
        "id": "u.id",
        "credit": "u.credit_score DESC, u.id",
        "username": "u.username, u.id",
        "created": "u.created_at DESC, u.id",
        "status": "u.status, u.id",
        "violations": "(SELECT COUNT(*) FROM violations v WHERE v.user_id = u.id) DESC, u.id",
    }.get(sort, "u.id")
    with db_cursor() as cur:
        total = cur.execute(f"SELECT COUNT(*) FROM users u {where}", params).fetchone()[0]
        rows = cur.execute(
            f"""SELECT u.id, u.username, u.nickname, u.phone, u.avatar, u.credit_score,
                       u.role, u.status, u.banned_reason, u.banned_until, u.created_at,
                       (SELECT COUNT(*) FROM violations v WHERE v.user_id = u.id) AS violation_count
                FROM users u {where} ORDER BY {order} LIMIT ? OFFSET ?""",
            params + [page_size, offset],
        ).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}


@router.post("/users/{user_id}/ban")
def ban_user(user_id: int, req: UserBanReq, user=Depends(require_admin)):
    """封禁/解封用户：封禁支持原因与时长（duration_hours>0 时记录到期时间）"""
    if user_id == user["id"]:
        raise HTTPException(status_code=400, detail="不能操作管理员自己")
    with db_cursor() as cur:
        cur.execute("SELECT id FROM users WHERE id=?", (user_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        if req.action == "ban":
            banned_until = None
            if req.duration_hours > 0:
                banned_until = (datetime.now() + timedelta(hours=req.duration_hours)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            cur.execute(
                "UPDATE users SET status=?, banned_reason=?, banned_until=? WHERE id=?",
                (USER_STATUS_BANNED, req.reason, banned_until, user_id),
            )
            detail = f"原因:{req.reason or '未填写'} 时长:{req.duration_hours}h"
        else:
            cur.execute(
                "UPDATE users SET status=?, banned_reason='', banned_until=NULL WHERE id=?",
                (USER_STATUS_ACTIVE, user_id),
            )
            detail = "解封"
        cur.execute(
            "INSERT INTO audit_log (operator_id, action, target_type, target_id, detail) VALUES (?,?,?,?,?)",
            (user["id"], "ban" if req.action == "ban" else "unban", "user", user_id, detail),
        )
        cur.execute(
            """SELECT id, username, nickname, credit_score, role, status,
                      banned_reason, banned_until FROM users WHERE id=?""",
            (user_id,),
        )
        row = dict(cur.fetchone())
    logger.info("user_%s operator=%s target_user=%s detail=%s",
                "ban" if req.action == "ban" else "unban", user["id"], user_id, detail)
    return {"user": row, "action": req.action}


class CreditAdjustReq(BaseModel):
    """信用分调整入参：delta 为增减值（-100~100，0 无意义会被拒绝），reason 为调整原因"""
    delta: int = Field(default=0)
    reason: str = Field(default="", max_length=100)


@router.get("/users/{user_id}/detail")
def user_detail(user_id: int, user=Depends(require_admin)):
    """用户详情：基础信息 + 内容量统计 + 最近违规记录 + 举报关系（供用户管理页展开查看）"""
    with db_cursor() as cur:
        row = cur.execute(
            """SELECT id, username, nickname, phone, avatar, credit_score, role, status,
                      banned_reason, banned_until, created_at FROM users WHERE id=?""",
            (user_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        detail = dict(row)
        phone = (detail.get("phone") or "").strip()
        detail["phone_masked"] = (phone[:3] + "****" + phone[-4:]) if len(phone) == 11 else ""
        detail["phone_bound"] = bool(phone)
        counts = {}
        for key, sql in (
            ("posts", "SELECT COUNT(*) FROM posts WHERE user_id=?"),
            ("comments", "SELECT COUNT(*) FROM comments WHERE user_id=?"),
            ("video_comments", "SELECT COUNT(*) FROM video_comments WHERE user_id=?"),
            ("danmaku", "SELECT COUNT(*) FROM danmaku WHERE user_id=?"),
            ("violations", "SELECT COUNT(*) FROM violations WHERE user_id=?"),
            ("reports_made", "SELECT COUNT(*) FROM reports WHERE user_id=?"),
            ("unread_notifications",
             "SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0"),
        ):
            counts[key] = cur.execute(sql, (user_id,)).fetchone()[0]
        # 违规次数：users 表无此列，与列表页同口径用工单统计值，供详情弹窗直接展示
        detail["violation_count"] = counts["violations"]
        violations = [dict(r) for r in cur.execute(
            """SELECT id, source_type, source_id, label, risk_level, action, created_at
               FROM violations WHERE user_id=? ORDER BY id DESC LIMIT 20""",
            (user_id,),
        ).fetchall()]
        credit_logs = [dict(r) for r in cur.execute(
            """SELECT id, delta, reason, ref_id, created_at FROM credit_log
               WHERE user_id=? ORDER BY id DESC LIMIT 10""",
            (user_id,),
        ).fetchall()]
    return {"user": detail, "counts": counts, "recent_violations": violations,
            "recent_credit_logs": credit_logs}


@router.post("/users/{user_id}/credit")
def adjust_user_credit(user_id: int, req: CreditAdjustReq, user=Depends(require_admin)):
    """调整用户信用分（人工恢复/追加扣分）：0~100 区间裁剪，写 credit_log 与审计日志"""
    if req.delta == 0:
        raise HTTPException(status_code=400, detail="调整值不能为 0")
    if req.delta < -100 or req.delta > 100:
        raise HTTPException(status_code=400, detail="单次调整范围 -100~100")
    reason = (req.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="请填写调整原因（将写入审计日志）")
    with db_cursor() as cur:
        row = cur.execute("SELECT id, credit_score FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        before = int(row["credit_score"] or 0)
        after = max(0, min(100, before + req.delta))
        if after == before:
            raise HTTPException(status_code=400,
                                detail=f"信用分已到边界（{before}），本次调整不生效")
        real_delta = after - before
        cur.execute("UPDATE users SET credit_score=? WHERE id=?", (after, user_id))
        cur.execute(
            "INSERT INTO credit_log (user_id, delta, reason, ref_id) VALUES (?,?,?,?)",
            (user_id, real_delta, reason, 0),
        )
        write_audit_log(
            operator_id=user["id"], action="credit_adjust", target_type="user",
            target_id=user_id,
            detail=f"{before}->{after} 原因:{reason}", cur=cur,
        )
    logger.info("credit_adjust operator=%s target_user=%s %s->%s",
                user["id"], user_id, before, after)
    return {"ok": True, "user_id": user_id, "before": before, "after": after,
            "delta": real_delta}


@router.get("/live/rooms")
def admin_live_rooms(user=Depends(require_admin)):
    """管理端直播间列表 + 最近弹幕预览

    弹幕预览严格白名单 status IN ('visible','warned')：blocked/banned 拦截弹幕虽已入库
    留痕，但不在此预览中展示（避免拦截内容经管理端列表外泄），仅以 blocked_count 提示
    该房间存在拦截记录；需要查看明细请走 /live/rooms/{room_id}/blocked-messages。
    """
    with db_cursor() as cur:
        rooms = cur.execute(
            """SELECT r.*, u.username, u.nickname FROM live_rooms r
               JOIN users u ON r.user_id = u.id
               ORDER BY r.created_at DESC""",
        ).fetchall()
        items = []
        for r in rooms:
            d = dict(r)
            msgs = cur.execute(
                """SELECT m.id, m.content, m.status, m.created_at, u.nickname
                   FROM live_messages m JOIN users u ON m.user_id = u.id
                   WHERE m.room_id=? AND m.status IN ('visible','warned')
                   ORDER BY m.id DESC LIMIT 20""",
                (d["id"],),
            ).fetchall()
            d["messages"] = [dict(m) for m in msgs]
            d["blocked_count"] = cur.execute(
                "SELECT COUNT(*) FROM live_messages WHERE room_id=? AND status IN ('blocked','banned')",
                (d["id"],),
            ).fetchone()[0]
            items.append(d)
    return {"items": items}


@router.get("/live/rooms/{room_id}/blocked-messages")
def admin_live_blocked_messages(room_id: int, limit: int = 50, user=Depends(require_admin)):
    """拦截弹幕留痕追溯（管理端内部只读接口）

    blocked/banned 弹幕按真实状态入库留痕，但对观众完全不可见（不广播、不进历史、
    不进搜索索引/语义向量、不计入公开统计）。本接口仅供管理员事后追溯，属内部用途。
    """
    limit = min(max(1, limit), 200)
    with db_cursor() as cur:
        cur.execute("SELECT id FROM live_rooms WHERE id=?", (room_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="直播间不存在")
        rows = cur.execute(
            """SELECT m.id, m.content, m.status, m.created_at, m.user_id,
                      u.username, u.nickname
               FROM live_messages m JOIN users u ON m.user_id = u.id
               WHERE m.room_id=? AND m.status IN ('blocked','banned')
               ORDER BY m.id DESC LIMIT ?""",
            (room_id, limit),
        ).fetchall()
    return {"room_id": room_id, "total": len(rows), "items": [dict(r) for r in rows]}


@router.post("/live/rooms/{room_id}/close")
def admin_live_close(room_id: int, user=Depends(require_admin)):
    """管理端强制下播"""
    with db_cursor() as cur:
        cur.execute("SELECT id FROM live_rooms WHERE id=?", (room_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="直播间不存在")
        cur.execute("UPDATE live_rooms SET status='off' WHERE id=?", (room_id,))
        cur.execute("SELECT * FROM live_rooms WHERE id=?", (room_id,))
        row = dict(cur.fetchone())
    remove_index(IDX_LIVE, room_id)
    try:
        from routers.live import _room_connections
        _room_connections.pop(room_id, None)
    except Exception:
        pass
    return {"room": row, "action": "close"}


@router.get("/violations")
def list_violations(page: int = 1, page_size: int = 30, user=Depends(require_admin)):
    """待复核队列：最近违规记录"""
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    offset = (page - 1) * page_size
    with db_cursor() as cur:
        total = cur.execute("SELECT COUNT(*) FROM violations").fetchone()[0]
        rows = cur.execute(
            """SELECT v.*, u.username, u.nickname, u.credit_score
               FROM violations v JOIN users u ON v.user_id = u.id
               ORDER BY v.created_at DESC LIMIT ? OFFSET ?""",
            (page_size, offset),
        ).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}


@router.get("/stats")
def stats(user=Depends(require_admin)):
    """平台健康度 + 六类分布 + 拦截趋势"""
    today = _today_start()
    with db_cursor() as cur:
        # 六类分布
        labels = cur.execute(
            "SELECT label, COUNT(*) AS cnt FROM violations GROUP BY label ORDER BY cnt DESC"
        ).fetchall()
        # 近 7 天拦截趋势
        rows7 = cur.execute(
            """SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS cnt
               FROM violations WHERE created_at >= datetime('now', 'localtime', '-6 days')
               GROUP BY day ORDER BY day""",
        ).fetchall()
        trend = [dict(r) for r in rows7]
        # 今日拦截量 & 内容总量（拦截率口径）
        today_violations = cur.execute(
            "SELECT COUNT(*) FROM violations WHERE created_at >= ?", (today,)
        ).fetchone()[0]
        today_posts = cur.execute(
            "SELECT COUNT(*) FROM posts WHERE created_at >= ?", (today,)
        ).fetchone()[0]
        today_comments = cur.execute(
            "SELECT COUNT(*) FROM comments WHERE created_at >= ?", (today,)
        ).fetchone()[0]
        today_danmaku = cur.execute(
            "SELECT COUNT(*) FROM danmaku WHERE created_at >= ?", (today,)
        ).fetchone()[0]
        today_videos = cur.execute(
            "SELECT COUNT(*) FROM videos WHERE created_at >= ?", (today,)
        ).fetchone()[0]
        # 总违规量 & 高危占比
        total_violations = cur.execute("SELECT COUNT(*) FROM violations").fetchone()[0]
        high_risk = cur.execute(
            "SELECT COUNT(*) FROM violations WHERE risk_level = 'high'"
        ).fetchone()[0]
        # 待办总览（批次五新增）：各业务台的待处理量，供管理后台首页一眼掌握工作量
        pending_reviews = cur.execute(
            "SELECT COUNT(*) FROM review_queue WHERE status='pending'"
        ).fetchone()[0]
        pending_reports = cur.execute(
            "SELECT COUNT(*) FROM reports WHERE status='pending'"
        ).fetchone()[0]
        pending_appeals = cur.execute(
            "SELECT COUNT(*) FROM appeals WHERE status=?", (APPEAL_PENDING,)
        ).fetchone()[0]
        pending_videos = cur.execute(
            "SELECT COUNT(*) FROM videos WHERE status=?", (STATUS_VIDEO_PENDING,)
        ).fetchone()[0]

    total_content = today_posts + today_comments + today_danmaku + today_videos
    block_rate = round(today_violations / total_content * 100, 2) if total_content else 0.0
    avg_latency = round(sum(MODEL_LATENCIES) / len(MODEL_LATENCIES), 2) if MODEL_LATENCIES else None

    return {
        "today_violations": today_violations,
        "total_violations": total_violations,
        "high_risk_count": high_risk,
        "block_rate": block_rate,
        "avg_latency_ms": avg_latency,
        "today_content_total": total_content,
        "label_distribution": [dict(r) for r in labels],
        "trend": trend,
        "todo": {
            "pending_reviews": pending_reviews,
            "pending_reports": pending_reports,
            "pending_appeals": pending_appeals,
            "pending_videos": pending_videos,
            "total": pending_reviews + pending_reports + pending_appeals + pending_videos,
        },
    }


@router.get("/engine/health")
def admin_engine_health(user=Depends(require_admin)):
    """识别服务健康状态：在线/离线 + 最近采样延迟（批次一新增）"""
    ok = engine_health()
    avg = round(sum(MODEL_LATENCIES) / len(MODEL_LATENCIES), 2) if MODEL_LATENCIES else None
    today = _today_start()
    with db_cursor() as cur:
        today_blocked = cur.execute(
            "SELECT COUNT(*) FROM violations WHERE created_at >= ?", (today,)
        ).fetchone()[0]
        today_folded = cur.execute(
            "SELECT COUNT(*) FROM review_queue WHERE status='auto_folded' AND created_at >= ?", (today,)
        ).fetchone()[0]
        today_pending = cur.execute(
            "SELECT COUNT(*) FROM review_queue WHERE status='pending' AND created_at >= ?", (today,)
        ).fetchone()[0]
        handled_today = cur.execute(
            "SELECT COUNT(*) FROM review_queue WHERE handled_at IS NOT NULL AND handled_at >= ?", (today,)
        ).fetchone()[0]
        resolved_today = cur.execute(
            "SELECT COUNT(*) FROM review_queue WHERE handled_at IS NOT NULL AND handled_at >= ? AND action IN ('ban','clear')", (today,)
        ).fetchone()[0]
        try:
            word_count = cur.execute(
                "SELECT COUNT(*) FROM banned_words WHERE enabled=1"
            ).fetchone()[0]
        except Exception:
            word_count = 0
    batch_success_rate = round(resolved_today * 100 / handled_today, 1) if handled_today else None
    dict_online = bool(rules._loaded and rules._index) or word_count > 0
    return {
        "online": ok,
        "model_online": ok,
        "dictionary_online": dict_online,
        "dictionary_count": max(len(rules._index) if rules._loaded else 0, word_count),
        "database_online": True,
        "avg_latency_ms": avg,
        "model_latencies_sampled": len(MODEL_LATENCIES),
        "today_blocked": today_blocked,
        "today_folded": today_folded,
        "today_pending": today_pending,
        "batch_success_rate": batch_success_rate,
        "message": "识别服务在线" if ok else "识别服务离线，仅词典可用",
    }


@router.get("/reviews/{review_id}/context")
def review_context(review_id: int, user=Depends(require_admin)):
    """存疑条目上下文：队列详情 + 源内容全文 + 用户最近内容 + 最近违规（批次一新增）"""
    with db_cursor() as cur:
        cur.execute("SELECT * FROM review_queue WHERE id=?", (review_id,))
        item = cur.fetchone()
        if item is None:
            raise HTTPException(status_code=404, detail="队列条目不存在")
        item = dict(item)

        ctx = {
            "source": None,
            # 无实体的来源（如开播标题待审）：前端据此展示「无可恢复实体」而不是「记录不存在」
            "no_restore": _is_no_restore(item["source_type"]),
            "no_restore_reason": _NO_RESTORE_SOURCES.get(_canon_source(item["source_type"]), ""),
        }
        table = _SOURCE_TABLE.get(_canon_source(item["source_type"]))
        if table:
            cur.execute(f"SELECT * FROM {table} WHERE id=?", (item["source_id"],))
            row = cur.fetchone()
            ctx["source"] = dict(row) if row else None

        recent = []
        for t in ("posts", "comments", "danmaku", "video_comments", "live_messages"):
            # live_messages 含 blocked/banned 拦截留痕，管理端上下文同样按白名单过滤，
            # 保证拦截内容不经审核详情外泄；需追溯请走 /live/rooms/{id}/blocked-messages
            extra = " AND status IN ('visible','warned')" if t == "live_messages" else ""
            try:
                cur.execute(
                    f"""SELECT ? AS src, id, content, status, created_at
                        FROM {t} WHERE user_id=?{extra} ORDER BY id DESC LIMIT 5""",
                    (t, item["user_id"]),
                )
                recent.extend(dict(r) for r in cur.fetchall())
            except Exception:
                continue
        recent.sort(key=lambda x: x["created_at"] or "", reverse=True)

        violations = cur.execute(
            """SELECT id, content, label, risk_level, action, reverted, created_at
               FROM violations WHERE user_id=? ORDER BY id DESC LIMIT 10""",
            (item["user_id"],),
        ).fetchall()
        cur.execute(
            "SELECT credit_score, status, banned_reason, banned_until FROM users WHERE id=?",
            (item["user_id"],),
        )
        user_state = dict(cur.fetchone())
    matched = rules.quick_check(item.get("content") or "")
    return {
        "review": item,
        "context": ctx,
        "recent_content": recent[:10],
        "violations": [dict(v) for v in violations],
        "matched_words": (matched[2] if matched else []),
        "matched_label": (matched[0] if matched else ""),
        "user": user_state,
    }


@router.post("/reviews/batch")
def review_batch(req: ReviewBatchReq, user=Depends(require_admin)):
    """批量处置存疑队列：ban 确认违规 / clear 误判放行（批次一新增）"""
    results = []
    sync_items = []
    with db_cursor() as cur:
        for rid in req.review_ids:
            cur.execute("SELECT * FROM review_queue WHERE id=?", (rid,))
            item = cur.fetchone()
            if item is None:
                results.append({"review_id": rid, "ok": False, "detail": "不存在"})
                continue
            if item["status"] != "pending":
                results.append({"review_id": rid, "ok": False, "detail": "已处理"})
                continue
            if req.action == "ban":
                _apply_content_ban(cur, item["source_type"], item["source_id"])
                _record_violation(
                    item["user_id"], item["content"], item["source_type"],
                    item["source_id"], item["label"], item["risk_level"], "banned",
                    _conn=cur,
                )
                cur.execute(
                    "UPDATE review_queue SET status='resolved', action='ban', handled_by=?, handled_at=datetime('now','localtime') WHERE id=?",
                    (user["id"], rid),
                )
                auto_banned = _auto_ban_user(cur, item["user_id"])
                n_type, n_id, n_link = _content_notify_target(
                    cur, item["source_type"], item["source_id"])
                push_notification(
                    cur, item["user_id"], TYPE_REPORT_RESULT, "内容复核结果：确认违规",
                    f"你的内容经复核确认违规（{item['label']}/{item['risk_level']}），已下线处理"
                    + ("，信用分扣减后账号已被自动封禁" if auto_banned else ""),
                    target_type=n_type, target_id=n_id, link=n_link, actor_id=user["id"],
                )
                if _is_no_restore(item["source_type"]):
                    # 无实体来源（开播标题待审）：不参与索引同步，仅队列结论
                    pass
                else:
                    sync_items.append((item["source_type"], item["source_id"], False))
                results.append({"review_id": rid, "ok": True, "detail": "ban",
                                "auto_banned": auto_banned,
                                "no_restore": _is_no_restore(item["source_type"])})
            else:
                rollback = _rollback_violation_credit(
                    cur, item["user_id"], item["source_type"], item["source_id"],
                    candidates=_content_texts(cur, item["source_type"], item["source_id"]))
                restored = _restore_content(cur, item["source_type"], item["source_id"])
                cur.execute(
                    "UPDATE review_queue SET status='resolved', action='clear', handled_by=?, handled_at=datetime('now','localtime') WHERE id=?",
                    (user["id"], rid),
                )
                if _is_no_restore(item["source_type"]):
                    # 无实体来源（开播标题待审）：不参与索引同步，仅队列结论
                    pass
                else:
                    sync_items.append((item["source_type"], item["source_id"], True))
                results.append({"review_id": rid, "ok": True, "detail": "clear",
                                "rollback": rollback, "restored": restored,
                                "no_restore": _is_no_restore(item["source_type"])})
            cur.execute(
                "INSERT INTO audit_log (operator_id, action, target_type, target_id, detail) VALUES (?,?,?,?,?)",
                (user["id"], f"batch_{req.action}", "review", rid, ""),
            )
    for st, sid, visible in sync_items:
        _sync_index(st, sid, visible=visible)
    logger.info("review_batch operator=%s action=%s ids=%s ok=%s",
                user["id"], req.action, req.review_ids,
                [r["ok"] for r in results])
    return {"ok": True, "action": req.action, "results": results}


@router.get("/banned_words")
def admin_banned_words(page: int = 1, page_size: int = 50, keyword: str = "",
                       category: str = "", risk_level: str = "",
                       user=Depends(require_admin)):
    """管理端维护的违规词列表（banned_words 表，分页）

    P1 修复：新增 keyword / category / risk_level 查询参数，筛选全部在库内完成，
    total 与分页都基于筛选结果，避免前端只在当前页做本地过滤导致跨页漏词。
    """
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    offset = (page - 1) * page_size
    kw = (keyword or "").strip()
    conds, params = [], []
    if kw:
        conds.append("word LIKE ?")
        params.append(f"%{kw.lower()}%")
    if category:
        conds.append("category = ?")
        params.append(category)
    if risk_level in ("high", "mid", "low"):
        conds.append("risk_level = ?")
        params.append(risk_level)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    with db_cursor() as cur:
        total = cur.execute(f"SELECT COUNT(*) FROM banned_words{where}", params).fetchone()[0]
        rows = cur.execute(
            f"""SELECT id, word, category, risk_level, enabled, created_at
               FROM banned_words{where} ORDER BY id DESC LIMIT ? OFFSET ?""",
            params + [page_size, offset],
        ).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "keyword": kw,
            "category": category, "risk_level": risk_level,
            "items": [dict(r) for r in rows]}


@router.post("/banned_words")
def admin_banned_word_add(req: BannedWordReq, user=Depends(require_admin)):
    """新增违规词（同名词存在时直接重新启用并更新属性），写入后重载词典立即生效"""
    word = req.word.strip().lower()
    if not word:
        raise HTTPException(status_code=400, detail="违规词不能为空")
    with db_cursor() as cur:
        cur.execute("SELECT id FROM banned_words WHERE word=?", (word,))
        exist = cur.fetchone()
        if exist:
            cur.execute(
                "UPDATE banned_words SET category=?, risk_level=?, enabled=1 WHERE id=?",
                (req.category, req.risk_level, exist["id"]),
            )
            wid = exist["id"]
            created = False
        else:
            cur.execute(
                "INSERT INTO banned_words (word, category, risk_level) VALUES (?,?,?)",
                (word, req.category, req.risk_level),
            )
            wid = cur.lastrowid
            created = True
        cur.execute("SELECT * FROM banned_words WHERE id=?", (wid,))
        row = dict(cur.fetchone())
    rules.reload_dictionary()
    return {"created": created, "word": row}


@router.delete("/banned_words/{word_id}")
def admin_banned_word_delete(word_id: int, user=Depends(require_admin)):
    """删除违规词（从维护表移除），重载词典立即生效"""
    with db_cursor() as cur:
        cur.execute("SELECT id, word FROM banned_words WHERE id=?", (word_id,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="违规词不存在")
        cur.execute("DELETE FROM banned_words WHERE id=?", (word_id,))
    rules.reload_dictionary()
    return {"ok": True, "deleted": {"id": row["id"], "word": row["word"]}}


@router.get("/audit-logs")
def admin_audit_logs(page: int = 1, page_size: int = 20, operator_id: int = 0,
                     action: str = "", user=Depends(require_admin)):
    """审计日志列表（M6）：分页 + 操作者 + 动作类型筛选

    action 示例：dict_block / dict_fold / dict_warn / model_block / review_enqueue /
    review_ban / review_clear / batch_ban / batch_clear / review_auto_fold /
    auto_ban / ban / unban / appeal_submit / appeal_review / live_mute / live_unmute / live_kick
    """
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    offset = (page - 1) * page_size
    where_parts = []
    params: list = []
    if operator_id:
        where_parts.append("a.operator_id=?")
        params.append(operator_id)
    if action:
        where_parts.append("a.action=?")
        params.append(action)
    where_sql = " AND ".join(where_parts) if where_parts else "1=1"
    with db_cursor() as cur:
        total = cur.execute(
            f"SELECT COUNT(*) FROM audit_log a WHERE {where_sql}", params
        ).fetchone()[0]
        rows = cur.execute(
            f"""SELECT a.id, a.operator_id, a.action, a.target_type, a.target_id,
                       a.detail, a.created_at, u.username AS operator_name
               FROM audit_log a LEFT JOIN users u ON a.operator_id = u.id
               WHERE {where_sql}
               ORDER BY a.id DESC LIMIT ? OFFSET ?""",
            params + [page_size, offset],
        ).fetchall()
    return {
        "total": total, "page": page, "page_size": page_size,
        "operator_id": operator_id or None, "action": action or None,
        "items": [dict(r) for r in rows],
    }


@router.get("/appeals")
def admin_appeals(status: str = "pending", page: int = 1, page_size: int = 20,
                  user=Depends(require_admin)):
    """申诉列表（管理端）：默认只看待处理，可按 status(pending/approved/rejected/all) 筛选

    逐条附：被申诉内容摘要与当前状态、原违规记录（violations 最近一条）、申诉人信息。
    这些是复核「通过后是否真的需要恢复内容/回退扣分」的判断依据。
    """
    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    offset = (page - 1) * page_size
    filtered = status in ("pending", "approved", "rejected")
    where = "a.status=?" if filtered else "1=1"
    params: list = [status] if filtered else []
    with db_cursor() as cur:
        total = cur.execute(
            f"SELECT COUNT(*) FROM appeals a WHERE {where}", params
        ).fetchone()[0]
        rows = cur.execute(
            f"""SELECT a.*, u.username, u.nickname
                FROM appeals a LEFT JOIN users u ON a.user_id = u.id
                WHERE {where} ORDER BY a.id DESC LIMIT ? OFFSET ?""",
            params + [page_size, offset],
        ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            st = _canon_source(d["source_type"])
            spec = _RESTORE_TARGET.get(st)
            vio_candidates: list = []
            if spec is not None:
                table = spec[0]
                # videos 表无 content 列，用 title 作摘要
                col = "title AS content" if table == "videos" else "content"
                try:
                    src = cur.execute(
                        f"SELECT {col}, status FROM {table} WHERE id=?", (d["source_id"],)
                    ).fetchone()
                except Exception:
                    src = None
                if src is not None:
                    d["target_content"] = src["content"]
                    d["content_status"] = src["status"]
                vio_candidates = _content_texts(cur, d["source_type"], d["source_id"])
            vio, matched_by = _find_violation(
                cur, d["user_id"], d["source_type"], d["source_id"],
                candidates=vio_candidates,
                columns="id, content, label, risk_level, action, created_at")
            d["violation"] = dict(vio) if vio else None
            # 关联口径：source_id=精确命中 / user_content=按用户+内容回溯（历史 source_id=0 数据）
            d["violation_match"] = matched_by
            items.append(d)
    return {"total": total, "page": page, "page_size": page_size,
            "status": status, "items": items}


class AppealReviewReq(BaseModel):
    action: str = Field(..., pattern="^(approve|reject)$")
    reply: str = Field("", max_length=500, description="处置回复（可选）")


@router.post("/appeals/{appeal_id}/review")
def admin_appeal_review(appeal_id: int, req: AppealReviewReq, user=Depends(require_admin)):
    """申诉处置（M6 补审计闭环）：approve 通过（回退扣分/解封） / reject 驳回"""
    with db_cursor() as cur:
        cur.execute("SELECT * FROM appeals WHERE id=?", (appeal_id,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="申诉不存在")
        if row["status"] != APPEAL_PENDING:
            raise HTTPException(status_code=400, detail="该申诉已处理")
        new_status = APPEAL_APPROVED if req.action == "approve" else APPEAL_REJECTED
        cur.execute(
            "UPDATE appeals SET status=?, reply=?, handled_by=?, handled_at=datetime('now','localtime') WHERE id=?",
            (new_status, req.reply, user["id"], appeal_id),
        )
        detail = f"申诉{'通过' if req.action == 'approve' else '驳回'}"
        restored = False
        if req.action == "approve":
            rollback = _rollback_violation_credit(
                cur, row["user_id"], row["source_type"], row["source_id"],
                candidates=_content_texts(cur, row["source_type"], row["source_id"])
            )
            restored = _restore_content(cur, row["source_type"], row["source_id"])
            detail += f"，回退违规与信用分 {rollback}，内容恢复={'是' if restored else '无需'}"
        write_audit_log(operator_id=user["id"], action="appeal_review",
                        target_type="appeal", target_id=appeal_id, detail=detail, cur=cur)
        # 站内通知：告知申诉人处置结果
        push_notification(
            cur, row["user_id"], TYPE_APPEAL_RESULT,
            "申诉结果：已通过" if req.action == "approve" else "申诉结果：已驳回",
            (req.reply or ("申诉已通过，相关处置已回退" if req.action == "approve"
                           else "申诉未通过")),
            target_type="appeals", target_id=appeal_id, link="profile.html",
            actor_id=user["id"],
        )
        cur.execute(
            """SELECT a.*, u.username, u.nickname FROM appeals a
               JOIN users u ON a.user_id = u.id WHERE a.id=?""",
            (appeal_id,),
        )
        item = dict(cur.fetchone())
    if req.action == "approve":
        _sync_index(row["source_type"], row["source_id"], visible=True)
    logger.info("appeal_review operator=%s appeal_id=%s action=%s reply=%s",
                user["id"], appeal_id, req.action, req.reply or "")
    return {"ok": True, "action": req.action, "appeal": item, "restored": restored}
