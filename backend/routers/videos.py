"""视频路由：上传（含标题/描述审核）/ 列表 / 详情"""
import json
import os
import shutil
import struct
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from db import db_cursor, BASE_DIR
from search_index import remove_index, upsert_index
from auth import get_current_user, get_optional_user
from audit.pipeline import audit_text, enqueue_review
from models import (STATUS_VIDEO_APPROVED, STATUS_VIDEO_OFFLINE, STATUS_VIDEO_PENDING,
                    SOURCE_VIDEO_COMMENT, CATEGORIES, STATUS_DELETED, STATUS_VISIBLE)
from notify import push_notification, TYPE_VIDEO_COMMENT, TYPE_VIDEO_REPLY

router = APIRouter(prefix="/api/videos", tags=["videos"])

STATIC_DIR = os.path.join(os.path.dirname(BASE_DIR), "static")
UPLOAD_DIR = os.path.join(STATIC_DIR, "videos")          # 视频落盘 static/videos
COVER_DIR = os.path.join(STATIC_DIR, "uploads", "covers")  # 封面落盘 static/uploads/covers
ALLOWED_EXT = {".mp4", ".webm", ".mov", ".mkv", ".avi"}
ALLOWED_COVER_EXT = {".jpg", ".jpeg", ".png", ".webp"}
MAX_SIZE = 200 * 1024 * 1024  # 200MB
MAX_COVER_SIZE = 10 * 1024 * 1024  # 封面 10MB
THUMB_DIR = os.path.join(COVER_DIR, "thumbs")  # 封面缩略图目录 static/uploads/covers/thumbs
THUMB_WIDTH = 360  # 缩略图宽度上限（等比缩放）
# MIME 白名单（批次三：上传内容类型二次校验，防止伪装扩展名）
VIDEO_MIME = {
    "video/mp4", "video/webm", "video/quicktime",  # mov
    "video/x-matroska",                            # mkv
    "video/x-msvideo",                             # avi
}
COVER_MIME = {"image/jpeg", "image/png", "image/webp"}

# P1-2 三：视频分类白名单（"推荐"是聚合视图，不作为视频真实分类）
VIDEO_CATEGORIES = [c for c in CATEGORIES if c != "推荐"]
UNCATEGORIZED = "未分类"


def _norm_category(raw: str) -> str:
    """规范化视频分类：空值回落“闲聊”，不在白名单内则拒绝，避免脏分类进入库内。"""
    c = (raw or "").strip()
    if not c or c == UNCATEGORIZED:
        return "闲聊"
    if c not in VIDEO_CATEGORIES:
        raise HTTPException(status_code=400, detail=f"不支持的分类：{c}")
    return c


class VideoCommentReq(BaseModel):
    content: str = Field(..., min_length=1, max_length=500)
    parent_id: int = Field(0, ge=0, description="楼中楼父评论 id，0 表示顶层评论")


def _can_manage(row, user) -> bool:
    """内容处置权限：作者本人或管理员"""
    return bool(user) and (user["id"] == row["user_id"] or user.get("role") == "admin")


def _thumb_url(cover_url: str) -> str:
    """从封面 URL 推导缩略图 URL（缩略图文件存在才返回，否则空串供前端回退原图）"""
    if not cover_url or not cover_url.startswith("/uploads/covers/"):
        return ""
    fname = cover_url.rsplit("/", 1)[-1]
    thumb_rel = f"/uploads/covers/thumbs/thumb_{fname}"
    if os.path.exists(os.path.join(STATIC_DIR, thumb_rel.lstrip("/"))):
        return thumb_rel
    return ""


def _probe_duration(path: str) -> int:
    """纯标准库解析 MP4 时长（秒）：遍历顶层 atom 找 moov，在 moov 内找 mvhd。
    返回 0 表示无法解析（非 MP4 容器 / 文件缺失），前端据此隐藏时长角标。"""
    try:
        with open(path, "rb") as f:
            size = os.path.getsize(path)
            # 顶层 atom 扫描
            while f.tell() + 8 <= size:
                head = f.read(8)
                if len(head) < 8:
                    break
                atom_size, atom_type = struct.unpack(">I4s", head)
                if atom_type == b"moov":
                    return _mvhd_duration(f, atom_size - 8 if atom_size > 1 else size - f.tell())
                if atom_size == 1:  # 64 位扩展大小
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    atom_size = struct.unpack(">Q", ext)[0]
                if atom_size == 0:
                    atom_size = size - f.tell()
                if atom_size < 8:
                    break
                f.seek(atom_size - 8, 1)
    except Exception:
        return 0
    return 0


def _mvhd_duration(f, moov_body_size: int) -> int:
    """在 moov 内扫描 mvhd，返回时长秒数（0 表示解析失败）"""
    end = f.tell() + moov_body_size
    while f.tell() + 8 <= end:
        head = f.read(8)
        if len(head) < 8:
            break
        atom_size, atom_type = struct.unpack(">I4s", head)
        if atom_type == b"mvhd":
            body = f.read(min(atom_size - 8, 128)) if atom_size > 1 else b""
            if len(body) < 16:
                return 0
            ver = body[0]
            if ver == 1:
                if len(body) < 28:
                    return 0
                timescale = struct.unpack(">I", body[20:24])[0]
                duration = struct.unpack(">Q", body[24:32])[0]
            else:
                if len(body) < 20:
                    return 0
                timescale = struct.unpack(">I", body[12:16])[0]
                duration = struct.unpack(">I", body[16:20])[0]
            if timescale <= 0:
                return 0
            return int(round(duration / timescale))
        if atom_size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            atom_size = struct.unpack(">Q", ext)[0]
        if atom_size < 8:
            break
        f.seek(atom_size - 8, 1)
    return 0


@router.post("/upload")
async def upload(
    title: str = Form(...),
    description: str = Form(""),
    category: str = Form(""),
    file: UploadFile = File(...),
    cover: UploadFile = File(None),
    user=Depends(get_current_user),
):
    # P1-2 三：分类先规范化（空值回落闲聊，非法值直接 400，避免落库脏数据）
    cat = _norm_category(category)
    # 1. 标题 + 描述过审核管线（词典命中即拦）
    audit = audit_text(f"{title} {description}", user["id"], "videos", 0)
    if audit["status"] == "blocked":
        raise HTTPException(status_code=400, detail=f"标题或描述含违规内容，已拦截：{audit['message']}")

    # 2. 校验文件类型与大小，视频保存到 static/videos（可播放 URL /videos/文件名）
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(status_code=400, detail=f"不支持的视频格式：{ext}，支持 {ALLOWED_EXT}")
    # 批次三：MIME 二次校验，防止伪装扩展名上传非视频文件
    if (file.content_type or "").lower() not in VIDEO_MIME:
        raise HTTPException(status_code=400, detail=f"视频内容类型校验失败：{file.content_type}，仅支持 {sorted(VIDEO_MIME)}")
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    fname = f"v_{ts}{ext}"
    fpath = os.path.join(UPLOAD_DIR, fname)
    n = 1
    while os.path.exists(fpath):
        fname = f"v_{ts}_{n}{ext}"
        fpath = os.path.join(UPLOAD_DIR, fname)
        n += 1
    with open(fpath, "wb") as out:
        shutil.copyfileobj(file.file, out, length=1024 * 1024)
    if os.path.getsize(fpath) > MAX_SIZE:
        os.remove(fpath)
        raise HTTPException(status_code=400, detail="文件超过 200MB 上限")
    url = f"/videos/{fname}"

    # 2.5 可选封面保存到 static/uploads/covers（可访问 URL /uploads/covers/封面名）
    #     批次三：封面 MIME + 大小校验，并生成 360px 宽缩略图供列表页加速展示
    cover_url = ""
    thumb_url = ""
    if cover is not None and cover.filename:
        cext = os.path.splitext(cover.filename or "")[1].lower()
        if cext not in ALLOWED_COVER_EXT:
            raise HTTPException(status_code=400, detail=f"不支持的封面格式：{cext}，支持 {ALLOWED_COVER_EXT}")
        if (cover.content_type or "").lower() not in COVER_MIME:
            raise HTTPException(status_code=400, detail=f"封面内容类型校验失败：{cover.content_type}，仅支持 {sorted(COVER_MIME)}")
        os.makedirs(COVER_DIR, exist_ok=True)
        cname = f"cover_{ts}_{uuid.uuid4().hex[:6]}{cext}"
        cpath = os.path.join(COVER_DIR, cname)
        with open(cpath, "wb") as out:
            shutil.copyfileobj(cover.file, out, length=1024 * 1024)
        if os.path.getsize(cpath) > MAX_COVER_SIZE:
            os.remove(cpath)
            raise HTTPException(status_code=400, detail="封面超过 10MB 上限")
        cover_url = f"/uploads/covers/{cname}"
        # 缩略图：等比缩放至 THUMB_WIDTH 宽，存 thumbs 子目录，原图保留
        try:
            from PIL import Image
            os.makedirs(THUMB_DIR, exist_ok=True)
            tname = f"thumb_{cname}"
            tpath = os.path.join(THUMB_DIR, tname)
            with Image.open(cpath) as img:
                img = img.convert("RGB")
                w, h = img.size
                if w > THUMB_WIDTH:
                    img = img.resize((THUMB_WIDTH, max(1, int(h * THUMB_WIDTH / w))), Image.LANCZOS)
                img.save(tpath, "JPEG", quality=82)
            thumb_url = f"/uploads/covers/thumbs/{tname}"
        except Exception:
            # 缩略图失败不阻断上传，仅降级为原图
            thumb_url = ""

    # 3. 入库：落 status=pending，待管理员人工审核（标题/描述仅做拦截判断）；duration 由 MP4 头解析
    duration = _probe_duration(fpath)
    with db_cursor() as cur:
        # P1 修复：标题/简介审核在上传入库之前完成，audit_text 收到的 source_id 只能是 0，
        # 违规记录因此以 source_id=0 落库；入库拿到 vid 后回填真实视频 id，
        # 保证申诉/复核台能按内容 id 关联到原违规记录。
        prev_vio_max = cur.execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM violations").fetchone()["m"]
        cur.execute(
            "INSERT INTO videos (user_id, title, description, category, file_path, cover, cover_url, url, status, audit_json, duration) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (user["id"], title, description, cat, fpath, cover_url, cover_url, url,
             STATUS_VIDEO_PENDING, json.dumps(audit, ensure_ascii=False), duration),
        )
        vid = cur.lastrowid
        cur.execute(
            """UPDATE violations SET source_id=?
               WHERE id>? AND user_id=? AND source_type IN ('video','videos')
                 AND (source_id=0 OR source_id IS NULL)""",
            (vid, prev_vio_max, user["id"]),
        )
        cur.execute("SELECT * FROM videos WHERE id=?", (vid,))
        row = dict(cur.fetchone())

    row["audit"] = audit
    row["status"] = STATUS_VIDEO_PENDING
    row["thumb_url"] = thumb_url
    return {"video": row, "pending": True}


@router.get("")
def list_videos(category: str = "", page: int = 1, page_size: int = 20):
    """用户端列表：仅展示已审核通过（approved）的视频

    P1-2 三：category 参数真正参与 SQL 过滤（此前只声明未使用，前端筛选必然无效）。
    - 空 / "全部" / "推荐"：不过滤（"推荐"是聚合视图）
    - "未分类"：命中 category 为空 / NULL / 字面“未分类”的历史数据
    - 其它：精确匹配，非法值返回 400 而不是静默返回全量
    """
    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    offset = (page - 1) * page_size
    cat = (category or "").strip()
    where_extra = ""
    params_extra: list = []
    if cat and cat not in ("全部", "推荐"):
        if cat == UNCATEGORIZED:
            where_extra = " AND (v.category IS NULL OR TRIM(v.category) = '' OR v.category = ?)"
            params_extra.append(UNCATEGORIZED)
        elif cat in VIDEO_CATEGORIES:
            where_extra = " AND v.category = ?"
            params_extra.append(cat)
        else:
            raise HTTPException(status_code=400, detail=f"不支持的分类：{cat}")
    with db_cursor() as cur:
        # 同标题只保留最新一条（历史种子数据存在重复插入，列表/下拉会出现同一视频重复出现）
        total = cur.execute(
            """SELECT COUNT(*) FROM videos v WHERE v.status = ? AND v.id IN (
                   SELECT MAX(id) FROM videos WHERE status = ? GROUP BY title
               )""" + where_extra,
            (STATUS_VIDEO_APPROVED, STATUS_VIDEO_APPROVED, *params_extra),
        ).fetchone()[0]
        rows = cur.execute(
            """SELECT v.*, u.nickname, u.avatar
               FROM videos v JOIN users u ON v.user_id = u.id
               WHERE v.status = ? AND v.id IN (
                   SELECT MAX(id) FROM videos WHERE status = ? GROUP BY title
               )""" + where_extra + """
               ORDER BY v.created_at DESC LIMIT ? OFFSET ?""",
            (STATUS_VIDEO_APPROVED, STATUS_VIDEO_APPROVED, *params_extra, page_size, offset),
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["thumb_url"] = _thumb_url(d.get("cover_url") or "")
        # 历史数据兼容：空分类统一对外呈现“未分类”，前端不出现空白标签
        d["category"] = (d.get("category") or "").strip() or UNCATEGORIZED
        items.append(d)
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "category": cat,
        "items": items,
    }


@router.get("/categories")
def video_categories():
    """视频分类清单 + 各分类已通过数量，供前端筛选控件真实取数（含“未分类”兜底桶）。"""
    with db_cursor() as cur:
        rows = cur.execute(
            """SELECT COALESCE(NULLIF(TRIM(v.category), ''), ?) AS cat, COUNT(*) AS n
               FROM videos v
               WHERE v.status = ? AND v.id IN (
                   SELECT MAX(id) FROM videos WHERE status = ? GROUP BY title
               )
               GROUP BY cat""",
            (UNCATEGORIZED, STATUS_VIDEO_APPROVED, STATUS_VIDEO_APPROVED),
        ).fetchall()
    counts = {r["cat"]: r["n"] for r in rows}
    items = []
    for c in VIDEO_CATEGORIES:
        items.append({"category": c, "count": counts.get(c, 0)})
    if counts.get(UNCATEGORIZED):
        items.append({"category": UNCATEGORIZED, "count": counts[UNCATEGORIZED]})
    return {
        "total": sum(r["n"] for r in rows),
        "items": items,
        "empty": [c["category"] for c in items if not c["count"]],
    }


@router.get("/{video_id}")
def video_detail(video_id: int, user=Depends(get_optional_user)):
    """用户端详情：公开访问仅 approved；作者本人与管理员可预览待审/驳回/已下架视频"""
    with db_cursor() as cur:
        cur.execute(
            """SELECT v.*, u.nickname, u.avatar
               FROM videos v JOIN users u ON v.user_id = u.id
               WHERE v.id=?""",
            (video_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="视频不存在或未通过审核")
        # 已删除的视频对所有人（含作者本人）都按不存在处理，避免删除后仍可从详情页访问
        if row["status"] == STATUS_DELETED:
            raise HTTPException(status_code=404, detail="视频不存在或未通过审核")
        if row["status"] != STATUS_VIDEO_APPROVED and not _can_manage(row, user):
            raise HTTPException(status_code=404, detail="视频不存在或未通过审核")
        if row["status"] == STATUS_VIDEO_APPROVED:
            cur.execute("UPDATE videos SET view_count = view_count + 1 WHERE id=?", (video_id,))
            v = dict(row)
            v["view_count"] += 1
        else:
            v = dict(row)
    v["thumb_url"] = _thumb_url(v.get("cover_url") or "")
    with db_cursor() as cur:
        v["comment_count"] = cur.execute(
            "SELECT COUNT(*) FROM video_comments WHERE video_id=? AND status='visible'",
            (video_id,),
        ).fetchone()[0]
    return {"video": v}


@router.get("/{video_id}/comments")
def list_video_comments(video_id: int, page: int = 1, page_size: int = 50):
    """视频评论列表：仅返回 visible 评论，未通过审核的视频按不存在处理"""
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    offset = (page - 1) * page_size
    with db_cursor() as cur:
        cur.execute("SELECT id FROM videos WHERE id=? AND status=?", (video_id, STATUS_VIDEO_APPROVED))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="视频不存在或未通过审核")
        total = cur.execute(
            "SELECT COUNT(*) FROM video_comments WHERE video_id=? AND status='visible'",
            (video_id,),
        ).fetchone()[0]
        rows = cur.execute(
            """SELECT c.*, u.nickname, u.avatar
               FROM video_comments c JOIN users u ON c.user_id = u.id
               WHERE c.video_id=? AND c.status='visible'
               ORDER BY c.created_at ASC LIMIT ? OFFSET ?""",
            (video_id, page_size, offset),
        ).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}


@router.post("/{video_id}/comments")
def create_video_comment(video_id: int, req: VideoCommentReq, user=Depends(get_current_user)):
    """发布视频评论：接入审核管线，blocked 拦截；存疑放行展示并上报管理端"""
    with db_cursor() as cur:
        cur.execute("SELECT id FROM videos WHERE id=? AND status=?", (video_id, STATUS_VIDEO_APPROVED))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="视频不存在或未通过审核")

    # 楼中楼：校验父评论归属本视频且未被删除；只允许两级，回复的回复统一挂到顶层评论
    parent_id = int(req.parent_id or 0)
    reply_to_uid = 0
    if parent_id > 0:
        with db_cursor() as cur:
            parent = cur.execute(
                "SELECT id, parent_id, user_id FROM video_comments WHERE id=? AND video_id=? AND status<>?",
                (parent_id, video_id, STATUS_DELETED),
            ).fetchone()
        if parent is None:
            raise HTTPException(status_code=400, detail="回复的评论不存在或已被删除")
        reply_to_uid = int(parent["user_id"] or 0)
        if parent["parent_id"]:
            parent_id = parent["parent_id"]

    audit = audit_text(req.content, user["id"], SOURCE_VIDEO_COMMENT, video_id)
    if audit["status"] == "blocked":
        raise HTTPException(status_code=400, detail=f"评论含违规内容，已拦截：{audit['message']}")

    with db_cursor() as cur:
        cur.execute(
            "INSERT INTO video_comments (video_id, user_id, content, status, parent_id)"
            " VALUES (?,?,?,?,?)",
            (video_id, user["id"], req.content, audit["status"], parent_id),
        )
        cid = cur.lastrowid
        cur.execute(
            """SELECT c.*, u.nickname, u.avatar
               FROM video_comments c JOIN users u ON c.user_id = u.id WHERE c.id=?""",
            (cid,),
        )
        comment = dict(cur.fetchone())
        # 站内通知：视频作者收到新评论；楼中楼额外通知被回复者
        vid_row = cur.execute(
            "SELECT user_id, title FROM videos WHERE id=?", (video_id,)).fetchone()
        actor_name = user.get("nickname") or user.get("username") or "有用户"
        # 待审核评论不把原文转发给视频作者，避免违规内容经通知二次扩散
        shown = audit.get("status") == STATUS_VISIBLE
        if vid_row is not None:
            vid_title = vid_row["title"] or f"视频 #{video_id}"
            body = (f"{actor_name} 在《{vid_title}》：{req.content}" if shown
                    else f"{actor_name} 评论了你的视频《{vid_title}》，内容待审核")
            push_notification(
                cur, vid_row["user_id"],
                TYPE_VIDEO_REPLY if parent_id > 0 else TYPE_VIDEO_COMMENT,
                "你的视频收到新回复" if parent_id > 0 else "你的视频收到新评论",
                body,
                target_type="videos", target_id=video_id,
                link=f"video.html?id={video_id}", actor_id=user["id"],
            )
        if reply_to_uid > 0:
            push_notification(
                cur, reply_to_uid, TYPE_VIDEO_REPLY, "你的评论收到新回复",
                f"{actor_name} 回复了你：{req.content}" if shown
                else f"{actor_name} 回复了你的评论，内容待审核",
                target_type="videos", target_id=video_id,
                link=f"video.html?id={video_id}", actor_id=user["id"],
            )

    if audit.get("needs_review"):
        enqueue_review(SOURCE_VIDEO_COMMENT, cid, user["id"], req.content,
                       audit.get("review_label", audit.get("label", "")),
                       audit.get("review_risk", "mid"))
        comment["needs_review"] = True
    return {"comment": comment, "audit": audit}


@router.delete("/{video_id}/comments/{comment_id}")
def delete_video_comment(video_id: int, comment_id: int, user=Depends(get_current_user)):
    """删除视频评论：评论作者本人、视频作者（UP 主）或管理员可操作。

    逻辑删除为 deleted，其下回复一并删除，避免出现指向已删评论的孤立回复。
    """
    with db_cursor() as cur:
        cm = cur.execute(
            "SELECT * FROM video_comments WHERE id=? AND video_id=?", (comment_id, video_id)
        ).fetchone()
        if cm is None:
            raise HTTPException(status_code=404, detail="评论不存在")
        if cm["status"] == STATUS_DELETED:
            raise HTTPException(status_code=400, detail="评论已删除")
        video = cur.execute("SELECT user_id FROM videos WHERE id=?", (video_id,)).fetchone()
        is_owner = user["id"] == cm["user_id"]
        is_up = bool(video) and user["id"] == video["user_id"]
        if not (is_owner or is_up or user.get("role") == "admin"):
            raise HTTPException(status_code=403, detail="只能删除自己的评论或自己视频下的评论")
        removed = cur.execute(
            "SELECT COUNT(*) FROM video_comments WHERE (id=? OR parent_id=?) AND status<>?",
            (comment_id, comment_id, STATUS_DELETED),
        ).fetchone()[0]
        cur.execute(
            "UPDATE video_comments SET status=? WHERE (id=? OR parent_id=?) AND status<>?",
            (STATUS_DELETED, comment_id, comment_id, STATUS_DELETED),
        )
    return {"ok": True, "comment_id": comment_id, "removed": removed,
            "status": STATUS_DELETED}


@router.post("/{video_id}/offline")
def offline_video(video_id: int, user=Depends(get_current_user)):
    """作者主动下架视频（管理员可代下架）：软下架为 offline，移出公开列表、详情与搜索索引"""
    with db_cursor() as cur:
        row = cur.execute(
            "SELECT id, user_id, status FROM videos WHERE id=?", (video_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="视频不存在")
        if not _can_manage(row, user):
            raise HTTPException(status_code=403, detail="只能下架自己上传的视频")
        if row["status"] == STATUS_VIDEO_OFFLINE:
            raise HTTPException(status_code=400, detail="视频已下架")
        cur.execute("UPDATE videos SET status=? WHERE id=?", (STATUS_VIDEO_OFFLINE, video_id))
    remove_index("video", video_id)
    return {"ok": True, "video_id": video_id, "status": STATUS_VIDEO_OFFLINE}


@router.post("/{video_id}/online")
def online_video(video_id: int, user=Depends(get_current_user)):
    """作者重新上架自己下架的视频：回到 pending 等待人工复核，避免绕过审核直接公开"""
    with db_cursor() as cur:
        row = cur.execute(
            "SELECT id, user_id, status FROM videos WHERE id=?", (video_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="视频不存在")
        if not _can_manage(row, user):
            raise HTTPException(status_code=403, detail="只能上架自己上传的视频")
        if row["status"] != STATUS_VIDEO_OFFLINE:
            raise HTTPException(status_code=400, detail="当前状态无需重新上架")
        cur.execute("UPDATE videos SET status=? WHERE id=?", (STATUS_VIDEO_PENDING, video_id))
    return {"ok": True, "video_id": video_id, "status": STATUS_VIDEO_PENDING}


@router.delete("/{video_id}")
def delete_video(video_id: int, user=Depends(get_current_user)):
    """作者删除自己的视频（管理员可代删）：逻辑删除为 deleted 并移出搜索索引。

    与「主动下架」区分：下架可重新上架，删除后详情与「我的视频」都不再返回；
    磁盘文件保留，不做物理删除，避免误删不可恢复。
    """
    with db_cursor() as cur:
        row = cur.execute(
            "SELECT id, user_id, status FROM videos WHERE id=?", (video_id,)
        ).fetchone()
        if row is None or row["status"] == STATUS_DELETED:
            raise HTTPException(status_code=404, detail="视频不存在")
        if not _can_manage(row, user):
            raise HTTPException(status_code=403, detail="只能删除自己上传的视频")
        cur.execute("UPDATE videos SET status=? WHERE id=?", (STATUS_DELETED, video_id))
    remove_index("video", video_id)
    return {"ok": True, "video_id": video_id, "status": STATUS_DELETED}


class VideoEditReq(BaseModel):
    title: str = ""
    description: str = ""
    category: str = ""


@router.put("/{video_id}")
def edit_video(video_id: int, req: VideoEditReq, user=Depends(get_current_user)):
    """P1-2 三：视频编辑接口（补全 category 写链路，此前只有上传没有编辑）。

    - 仅作者本人可改
    - 标题/描述发生变更需重新过审：命中拦截直接 400；通过则回 pending 等人工复核
    - 仅改分类不触发重审（分类限定在白名单内，是受控字段）
    """
    with db_cursor() as cur:
        cur.execute("SELECT * FROM videos WHERE id=?", (video_id,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="视频不存在")
    row = dict(row)
    if row["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="只能编辑自己上传的视频")

    new_title = (req.title or "").strip() or (row.get("title") or "")
    new_desc = req.description if req.description else (row.get("description") or "")
    new_cat = _norm_category(req.category if req.category else (row.get("category") or ""))
    content_changed = new_title != (row.get("title") or "") or new_desc != (row.get("description") or "")
    status = row.get("status")
    audit = None
    if content_changed:
        audit = audit_text(f"{new_title} {new_desc}", user["id"], "videos", video_id)
        if audit["status"] == "blocked":
            raise HTTPException(status_code=400, detail=f"标题或描述含违规内容，已拦截：{audit['message']}")
        status = STATUS_VIDEO_PENDING

    with db_cursor() as cur:
        cur.execute(
            "UPDATE videos SET title=?, description=?, category=?, status=?, audit_json=? WHERE id=?",
            (new_title, new_desc, new_cat, status,
             json.dumps(audit, ensure_ascii=False) if audit else (row.get("audit_json") or ""),
             video_id),
        )
        cur.execute("SELECT * FROM videos WHERE id=?", (video_id,))
        updated = dict(cur.fetchone())

    updated["category"] = (updated.get("category") or "").strip() or UNCATEGORIZED
    if status == STATUS_VIDEO_APPROVED:
        try:
            upsert_index("video", video_id, new_title, new_desc or "",
                         f"video.html?id={video_id}", updated.get("cover_url") or "",
                         new_cat, updated.get("nickname") or user.get("nickname") or "",
                         status="visible")
        except Exception:
            pass
    return {
        "ok": True,
        "video": updated,
        "reaudit": bool(content_changed),
        "audit": audit,
        "message": "已保存，标题或简介有变更需重新审核" if content_changed else "已保存",
    }


@router.get("/file/{video_id}")
def video_file(video_id: int):
    """流式返回视频文件（播放器用）：仅 approved 可访问"""
    with db_cursor() as cur:
        cur.execute("SELECT file_path FROM videos WHERE id=? AND status=?", (video_id, STATUS_VIDEO_APPROVED))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="视频不存在或未通过审核")
    path = row["file_path"]
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="视频文件缺失")
    return FileResponse(path, media_type="video/mp4")
