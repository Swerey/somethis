"""弹幕路由：发送（同步审核，通过后才对外可见）/ 拉取（仅返回已放行弹幕）

P0-2：取消旧「先入库 visible 并立即展示、后台线程异步审核后置处置」时序。
发送时同步调用审核管线（与帖子同一口径），只有审核放行的弹幕才写入对外
可见状态；folded / blocked / banned 以及审核服务降级、审核调用超时产生的
待审弹幕一律不对外展示，并按既有逻辑写入 review_queue 交人工复核。
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from db import db_cursor
from auth import get_current_user
from audit import engine
from audit.pipeline import (
    audit_text,
    audit_batch,
    enqueue_review,
    _degraded_pending_result as _degraded_pending,
)
from models import SOURCE_DANMAKU

logger = logging.getLogger("audit")

router = APIRouter(prefix="/api/danmaku", tags=["danmaku"])

# ---- P0-2 同步审核：发送链路加硬超时，避免识别服务变慢时用户长时间等待 ----
# 单条/批量审核最多等待 AUDIT_TIMEOUT_SECONDS，超时按降级待审处理（fail-closed），不放行
AUDIT_TIMEOUT_SECONDS = max(0.8, min(2.0, float(engine.TIMEOUT) + 0.5))
# 探测缓存判定识别服务不可用时的收窄超时：此时 engine.predict 会在 <1ms 内快速失败，
# pipeline 立即走 fail-closed 暂缓待审，线程池不应再等满 AUDIT_TIMEOUT_SECONDS（约 2s）。
DEGRADED_AUDIT_TIMEOUT_SECONDS = 0.15
_audit_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="danmaku-audit")

# 审核放行的对外可见状态：visible 为完全通过；warned 为低危提示态（内容本身已通过审核）
VISIBLE_STATUSES = ("visible", "warned")
BLOCKED_STATUSES = ("blocked", "banned")


def _run_audit(fn, *args):
    """在线程池中执行审核调用并加硬超时。

    超时或异常返回 None，由调用方按降级待审（_degraded_pending）处理，
    绝不在审核结果未知时放行内容。
    """
    # 探测缓存（零开销只读）判定服务不可用时用收窄超时，避免等满约 2s；
    # 缓存未探测过或已过期时沿用 P0-2 原口径，由 engine.predict 内部探活/失败回写。
    degraded = not engine.service_available_cached()
    timeout = DEGRADED_AUDIT_TIMEOUT_SECONDS if degraded else AUDIT_TIMEOUT_SECONDS
    try:
        return _audit_pool.submit(fn, *args).result(timeout=timeout)
    except FutureTimeout:
        logger.warning("danmaku_audit_timeout timeout=%ss degraded=%s", timeout, degraded)
        return None
    except Exception as exc:
        logger.warning("danmaku_audit_error err=%s", exc)
        return None


def _audit_sync(content: str, user_id: int, video_id: int) -> dict:
    """同步审核单条弹幕，超时/异常降级为待审。"""
    audit = _run_audit(audit_text, content, user_id, SOURCE_DANMAKU, video_id)
    if not isinstance(audit, dict):
        return _degraded_pending(SOURCE_DANMAKU, video_id, user_id)
    return audit


def _enqueue_if_needed(cur_audit: dict, danmaku_id: int, user_id: int, content: str):
    """存疑弹幕写入 review_queue（与异步时代的入队口径一致）。"""
    if not cur_audit.get("needs_review"):
        return
    enqueue_review(SOURCE_DANMAKU, danmaku_id, user_id, content,
                   cur_audit.get("review_label", cur_audit.get("label", "")),
                   cur_audit.get("review_risk", "mid"))


def _persist_danmaku(cursor, video_id: int, user_id: int, content: str, cur_audit: dict):
    """按审核结论写入弹幕，返回 (弹幕记录, 最终状态, 审核结果)。"""
    cur_audit = cur_audit or {}
    status = cur_audit.get("status") or "folded"
    if status not in VISIBLE_STATUSES + BLOCKED_STATUSES + ("folded",):
        status = "folded"
    cursor.execute(
        "INSERT INTO danmaku (video_id, user_id, content, status) VALUES (?,?,?,?)",
        (video_id, user_id, content, status),
    )
    row = cursor.execute("SELECT * FROM danmaku WHERE id=?", (cursor.lastrowid,)).fetchone()
    return dict(row), status, cur_audit


def _result_message(status: str, cur_audit: dict) -> str:
    """按审核状态给出对前端友好的提示语。"""
    if status in VISIBLE_STATUSES:
        return cur_audit.get("message") or "审核通过，弹幕已展示"
    if status in BLOCKED_STATUSES:
        detail = cur_audit.get("message") or cur_audit.get("label") or ""
        return "弹幕含违规内容，已拦截" + (("：" + detail) if detail else "")
    return "已发送，审核通过后展示"


class DanmakuReq(BaseModel):
    video_id: int
    content: str = Field(..., min_length=1, max_length=200)


class DanmakuBatchReq(BaseModel):
    video_id: int
    texts: list[str] = Field(..., min_length=1, max_length=50)


@router.post("")
def send_danmaku(req: DanmakuReq, user=Depends(get_current_user)):
    """发送单条弹幕：同步审核，仅放行（visible/warned）才对外可见（P0-2）"""
    with db_cursor() as cur:
        cur.execute("SELECT id FROM videos WHERE id=?", (req.video_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="视频不存在")

    audit = _audit_sync(req.content, user["id"], req.video_id)
    with db_cursor() as cur:
        d, status, audit = _persist_danmaku(cur, req.video_id, user["id"], req.content, audit)
    _enqueue_if_needed(audit, d["id"], user["id"], req.content)

    visible = status in VISIBLE_STATUSES
    blocked = status in BLOCKED_STATUSES
    return {
        "danmaku": d,
        "audit": audit,
        "status": status,
        "visible": visible,
        "pending": (not visible and not blocked),
        "blocked": blocked,
        "message": _result_message(status, audit),
    }


@router.post("/batch")
def send_danmaku_batch(req: DanmakuBatchReq, user=Depends(get_current_user)):
    """批量发送弹幕：同步批量审核，仅放行条目对外可见，其余待审/拦截（P0-2）"""
    with db_cursor() as cur:
        cur.execute("SELECT id FROM videos WHERE id=?", (req.video_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="视频不存在")

    texts = [(t or "").strip() for t in req.texts]
    texts = [t for t in texts if t]
    if not texts:
        return {"saved": [], "pending": [], "blocked": [], "message": "没有可发送的内容"}

    audits = _run_audit(audit_batch, texts, user["id"], SOURCE_DANMAKU, req.video_id)
    if not isinstance(audits, list) or len(audits) != len(texts):
        # 审核整体超时/异常：全部按降级待审处理，不对外展示
        audits = [_degraded_pending(SOURCE_DANMAKU, req.video_id, user["id"]) for _ in texts]

    saved, pending, blocked = [], [], []
    for text, audit in zip(texts, audits):
        with db_cursor() as cur:
            d, status, audit = _persist_danmaku(cur, req.video_id, user["id"], text, audit)
        _enqueue_if_needed(audit, d["id"], user["id"], text)
        if status in VISIBLE_STATUSES:
            saved.append(d)
        elif status in BLOCKED_STATUSES:
            blocked.append({"text": text, "audit": audit, "danmaku": d, "status": status})
        else:
            pending.append({"danmaku": d, "audit": audit, "status": status})
    return {
        "saved": saved,
        "pending": pending,
        "blocked": blocked,
        "message": (f"审核完成：通过 {len(saved)} 条，待审 {len(pending)} 条，"
                    f"拦截 {len(blocked)} 条"),
    }


@router.get("")
def list_danmaku(video_id: int, page: int = 1, page_size: int = 500, limit: int = 0):
    """拉取视频弹幕（分页）：仅返回审核放行状态（visible/warned）

    P0-2：待审 folded 与 blocked/banned 一律不对外返回，避免审核未通过的
    内容被其他观众拉到；管理员复核通过后由 _restore_content 恢复可见。
    """
    page = max(1, page)
    if limit > 0:
        page_size = min(limit, 2000)
    page_size = min(max(1, page_size), 2000)
    offset = (page - 1) * page_size
    with db_cursor() as cur:
        total = cur.execute(
            """SELECT COUNT(*) FROM danmaku d
               WHERE d.video_id=? AND d.status IN ('visible','warned')""",
            (video_id,),
        ).fetchone()[0]
        rows = cur.execute(
            """SELECT d.id, d.content, d.status, d.created_at, u.nickname
               FROM danmaku d JOIN users u ON d.user_id = u.id
               WHERE d.video_id=? AND d.status IN ('visible','warned')
               ORDER BY d.id ASC LIMIT ? OFFSET ?""",
            (video_id, page_size, offset),
        ).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}
