"""举报路由：用户一键举报（弹幕/评论/视频/帖子/直播弹幕）+ 管理端待处理举报列表与处置

批次二新增：举报作为人工审核的辅助信号，review_queue 与违规处置会引用举报次数加权。
"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from db import db_cursor
from auth import get_current_user, require_admin
from audit_logs import write_audit_log
from notify import push_notification, TYPE_REPORT_RESULT
from models import (
    SOURCE_POST, SOURCE_VIDEO, SOURCE_DANMAKU, SOURCE_COMMENT,
    SOURCE_VIDEO_COMMENT, SOURCE_LIVE,
)

router = APIRouter(tags=["reports"])
logger = logging.getLogger("audit")

# 举报目标：同时接受前端表名（posts/videos/live_messages…）与后端源类型（posts/videos/live…）两种写法，
# 统一映射为 (内容表, 源类型)，源类型用于 reports/review_queue/violations 三处口径一致
VALID_TARGETS = {
    "posts": ("posts", SOURCE_POST), "post": ("posts", SOURCE_POST),
    "videos": ("videos", SOURCE_VIDEO), "video": ("videos", SOURCE_VIDEO),
    "danmaku": ("danmaku", SOURCE_DANMAKU),
    "comments": ("comments", SOURCE_COMMENT), "comment": ("comments", SOURCE_COMMENT),
    "video_comments": ("video_comments", SOURCE_VIDEO_COMMENT),
    "video_comment": ("video_comments", SOURCE_VIDEO_COMMENT),
    "live_messages": ("live_messages", SOURCE_LIVE),
    "live_message": ("live_messages", SOURCE_LIVE),
    "live": ("live_messages", SOURCE_LIVE),
}

# 同一目标累计多少条待处理举报后自动进入人工审核队列
REPORT_QUEUE_THRESHOLD = 3

_TARGET_LABELS = {
    "posts": "帖子", "videos": "视频", "danmaku": "弹幕", "comments": "评论",
    "video_comments": "视频评论", "live_messages": "直播消息",
}


def _notify_link(target_type: str, target_id: int):
    """举报对象换算为站内跳转 (target_type, target_id, link)；无独立页面的来源返回空跳转"""
    entry = VALID_TARGETS.get((target_type or "").strip())
    tid = int(target_id or 0)
    if entry and tid > 0:
        table = entry[0]
        if table == "posts":
            return "posts", tid, f"post.html?id={tid}"
        if table == "videos":
            return "videos", tid, f"video.html?id={tid}"
    return "", 0, ""


def _target_label(target_type: str) -> str:
    """举报对象的中文名称，用于通知正文"""
    entry = VALID_TARGETS.get((target_type or "").strip())
    return _TARGET_LABELS.get(entry[0], "内容") if entry else "内容"

TARGET_PATTERN = "^(posts|post|videos|video|danmaku|comments|comment|video_comments|video_comment|live_messages|live_message|live)$"


class ReportReq(BaseModel):
    target_type: str = Field(..., pattern=TARGET_PATTERN)
    target_id: int = Field(..., gt=0)
    reason: str = Field("", max_length=200, description="举报理由，可选")


@router.post("/api/reports")
def create_report(req: ReportReq, user=Depends(get_current_user)):
    """一键举报：校验目标存在；同一举报人对同一目标存在 pending 举报时不重复创建"""
    spec = VALID_TARGETS.get(req.target_type)
    if spec is None:
        raise HTTPException(status_code=400, detail="不支持的举报对象类型")
    table, source_type = spec
    with db_cursor() as cur:
        try:
            row = cur.execute(f"SELECT id FROM {table} WHERE id=?", (req.target_id,)).fetchone()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"目标表不存在: {exc}") from exc
        if row is None:
            raise HTTPException(status_code=404, detail="举报目标不存在")
        dup = cur.execute(
            """SELECT id FROM reports
               WHERE user_id=? AND target_type=? AND target_id=? AND status='pending'""",
            (user["id"], source_type, req.target_id),
        ).fetchone()
        if dup is not None:
            return {"ok": True, "duplicated": True, "report_id": dup["id"],
                    "message": "你已举报过该内容，等待管理员处理"}
        cur.execute(
            "INSERT INTO reports (user_id, target_type, target_id, reason) VALUES (?,?,?,?)",
            (user["id"], source_type, req.target_id, req.reason.strip()),
        )
        rid = cur.lastrowid
        # 举报聚合：同一目标累计达到阈值时自动进入人工审核队列，避免举报只堆积不处置
        queued_id = None
        if REPORT_QUEUE_THRESHOLD > 0:
            cnt = cur.execute(
                "SELECT COUNT(*) FROM reports WHERE target_type=? AND target_id=? AND status='pending'",
                (source_type, req.target_id),
            ).fetchone()[0]
            if cnt >= REPORT_QUEUE_THRESHOLD:
                waiting = cur.execute(
                    "SELECT id FROM review_queue WHERE source_type=? AND source_id=? AND status='pending'",
                    (source_type, req.target_id),
                ).fetchone()
                if waiting is None:
                    owner = cur.execute(
                        f"SELECT user_id FROM {table} WHERE id=?", (req.target_id,)
                    ).fetchone()
                    if owner is not None:
                        cur.execute(
                            """INSERT INTO review_queue (source_type, source_id, user_id, content, label, risk_level)
                               VALUES (?,?,?,?,?,?)""",
                            (source_type, req.target_id, owner["user_id"],
                             f"[举报聚合 x{cnt}] {req.reason.strip() or '未填写理由'}",
                             "用户举报聚合", "mid"),
                        )
                        queued_id = cur.lastrowid
    if queued_id:
        logger.info("report_auto_enqueued target_type=%s target_id=%s review_id=%s",
                    source_type, req.target_id, queued_id)
    logger.info("report_created user_id=%s target_type=%s target_id=%s reason=%s",
                user["id"], source_type, req.target_id, req.reason[:30])
    return {"ok": True, "report_id": rid, "message": "举报已提交，感谢反馈",
            "review_id": queued_id}


@router.get("/api/reports/mine")
def my_report_state(target_type: str = "posts", target_id: int = 0,
                    target_ids: str = "", user=Depends(get_current_user)):
    """P1-2 二：查询当前用户对某目标的举报状态，用于前端回显“已举报”。

    - 单目标：target_type=posts&target_id=38 → reported / status / report_id
    - 批量：target_ids=38,39,40 → states 字典，便于列表页一次请求批量回显
    status 取 pending/resolved/rejected 中最“新”的一条，pending 优先。
    """
    spec = VALID_TARGETS.get(target_type or "")
    if spec is None:
        raise HTTPException(status_code=400, detail="不支持的举报对象类型")
    _, source_type = spec
    ids: list[int] = []
    if target_ids:
        for part in target_ids.split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
    if target_id:
        ids.append(target_id)
    ids = list(dict.fromkeys(ids))[:200]
    if not ids:
        raise HTTPException(status_code=400, detail="缺少 target_id 或 target_ids")
    marks = ",".join("?" for _ in ids)
    with db_cursor() as cur:
        rows = cur.execute(
            f"""SELECT id, target_id, status FROM reports
                WHERE user_id=? AND target_type=? AND target_id IN ({marks})
                ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, id DESC""",
            (user["id"], source_type, *ids),
        ).fetchall()
    states = {}
    for r in rows:
        tid = r["target_id"]
        if tid in states:
            continue
        states[tid] = {"reported": True, "status": r["status"], "report_id": r["id"]}
    first = states.get(target_id) or {"reported": False, "status": "", "report_id": 0}
    return {
        "ok": True,
        "target_type": source_type,
        "reported": first["reported"],
        "status": first["status"],
        "report_id": first["report_id"],
        "states": {str(k): v for k, v in states.items()},
    }


@router.get("/api/admin/reports")
def admin_reports(status: str = "pending", page: int = 1, page_size: int = 20,
                  user=Depends(require_admin)):
    """管理端举报列表：默认 pending，可按 status(resolved/all) 筛选"""
    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    offset = (page - 1) * page_size
    where = "r.status=?" if status != "all" else "1=1"
    params: list = [status] if status != "all" else []
    with db_cursor() as cur:
        total = cur.execute(f"SELECT COUNT(*) FROM reports r WHERE {where}", params).fetchone()[0]
        rows = cur.execute(
            f"""SELECT r.*, u.username AS reporter_name, u.nickname AS reporter_nick
               FROM reports r
               JOIN users u ON r.user_id = u.id
               WHERE {where}
               ORDER BY r.id DESC LIMIT ? OFFSET ?""",
            params + [page_size, offset],
        ).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            # 补被举报内容摘要与所有者（供审核辅助参考）
            spec = VALID_TARGETS.get(d["target_type"])
            if spec:
                table = spec[0]
                # videos 表无 content 列，用 title 作摘要
                src_col = "title AS content" if table == "videos" else "content"
                src = cur.execute(f"SELECT id, {src_col}, user_id FROM {table} WHERE id=?",
                                  (d["target_id"],)).fetchone()
                if src:
                    d["target_content"] = src["content"]
                    owner = cur.execute(
                        "SELECT username, nickname FROM users WHERE id=?", (src["user_id"],)
                    ).fetchone()
                    d["target_owner"] = dict(owner) if owner else None
            items.append(d)
    return {"total": total, "page": page, "page_size": page_size,
            "status": status, "items": items}


class ReportResolveReq(BaseModel):
    """举报处置入参：note 为处置备注（选填，≤200 字），持久化到 reports.handled_note 并写入审计详情"""
    note: str = Field(default="", max_length=200)


class ReportBatchResolveReq(BaseModel):
    """举报批量处置入参：report_ids 为举报 id 列表（去重后 1~50 条），note 同单条处置"""
    report_ids: list[int] = Field(default_factory=list)
    note: str = Field(default="", max_length=200)


def _do_resolve_report(cur, report_id: int, note: str, operator_id: int) -> dict:
    """举报处置核心实现（复用外层连接）：置 resolved、写处置备注、通知举报人、写审计日志

    返回 {"report_id", "ok", "skipped", "reason"?}；不存在与已处理都算 skipped，
    由调用方决定映射成 404 / 400 或批量结果中的跳过项，保证重复处置不会重复累计通知与审计。
    """
    row = cur.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
    if row is None:
        return {"report_id": report_id, "ok": False, "skipped": True, "reason": "举报不存在"}
    if (row["status"] or "") == "resolved":
        return {"report_id": report_id, "ok": False, "skipped": True, "reason": "该举报已处理"}
    note = (note or "").strip()
    cur.execute(
        "UPDATE reports SET status='resolved', handled_by=?, "
        "handled_at=datetime('now','localtime'), handled_note=? WHERE id=?",
        (operator_id, note, report_id),
    )
    # 站内通知：告知举报人处置结果（同一举报重复处置不重复堆积）
    n_type, n_id, n_link = _notify_link(row["target_type"], row["target_id"])
    body = f"你举报的{_target_label(row['target_type'])}已由管理员处理完成"
    if note:
        body += f"（处理说明：{note}）"
    push_notification(
        cur, row["user_id"], TYPE_REPORT_RESULT, "你的举报已处理", body,
        target_type=n_type, target_id=n_id, link=n_link,
        actor_id=operator_id, dedup=True,
    )
    # 审计日志：管理端所有处置动作均留痕，备注进入 detail 便于事后复核
    write_audit_log(
        operator_id=operator_id, action="report_resolve", target_type="reports",
        target_id=report_id,
        detail=f"{_target_label(row['target_type'])}#{row['target_id']} 处置备注:{note or '无'}",
        cur=cur,
    )
    return {"report_id": report_id, "ok": True, "skipped": False, "note": note}


@router.post("/api/admin/reports/{report_id}/resolve")
def admin_report_resolve(report_id: int, req: ReportResolveReq = ReportResolveReq(),
                         user=Depends(require_admin)):
    """举报处置完成（标记 resolved + 处置备注 + 审计），不影响被举报内容状态（内容处置走复核台）"""
    with db_cursor() as cur:
        res = _do_resolve_report(cur, report_id, req.note, user["id"])
        if res["skipped"]:
            code = 404 if res["reason"] == "举报不存在" else 400
            raise HTTPException(status_code=code, detail=res["reason"])
    logger.info("report_resolved operator=%s report_id=%s note=%s",
                user["id"], report_id, (req.note or "")[:40])
    return {"ok": True, "report_id": report_id, "note": (req.note or "").strip()}


@router.post("/api/admin/reports/batch_resolve")
def admin_reports_batch_resolve(req: ReportBatchResolveReq, user=Depends(require_admin)):
    """批量处置举报：逐条置 resolved（已处理/不存在计入 skipped，不中断整批）"""
    ids: list[int] = []
    for x in req.report_ids or []:
        if int(x) > 0 and int(x) not in ids:
            ids.append(int(x))
    if not ids:
        raise HTTPException(status_code=400, detail="请选择要处置的举报")
    if len(ids) > 50:
        raise HTTPException(status_code=400, detail="单次最多处置 50 条举报")
    results: list[dict] = []
    ok_n = skip_n = 0
    with db_cursor() as cur:
        for rid in ids:
            r = _do_resolve_report(cur, rid, req.note, user["id"])
            results.append(r)
            ok_n += 1 if r["ok"] else 0
            skip_n += 1 if r["skipped"] else 0
    logger.info("report_batch_resolved operator=%s requested=%s processed=%s skipped=%s",
                user["id"], len(ids), ok_n, skip_n)
    return {"ok": True, "requested": len(ids), "processed": ok_n, "skipped": skip_n,
            "results": results}
