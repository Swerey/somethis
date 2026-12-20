"""个人中心接口（prefix=/api/me）

补齐用户侧业务闭环：此前仅有 GET /api/me/credits，缺少
- 个人资料查看 / 修改（users.nickname、users.avatar 有列但无写入口）
- 修改密码
- 我的帖子 / 视频 / 点赞 / 举报 / 关注 / 粉丝 列表

统一口径：分页参数 page、page_size（默认 1、20，上限 50）；
敏感字段（password_hash、phone）不对外返回。
"""
import io
import json
import os
import re
import time
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel

from auth import get_current_user, hash_password, verify_password
from db import db_cursor
from models import STATUS_DELETED, STATUS_VISIBLE

router = APIRouter(prefix="/api/me", tags=["me"])

NICKNAME_MAX = 24
AVATAR_MAX = 500
PASSWORD_MIN = 6
PASSWORD_MAX = 64

# 头像上传：落盘到 static/uploads/avatars/，库里只存站内相对路径
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATIC_DIR = os.path.join(PROJECT_DIR, "static")
AVATAR_URL_PREFIX = "/uploads/avatars"
AVATAR_DIR = os.path.join(STATIC_DIR, "uploads", "avatars")
AVATAR_MAX_BYTES = 2 * 1024 * 1024
# 既校验前端声明的 content_type，也用 Pillow 校验真实图片内容，避免改扩展名绕过
AVATAR_MIME = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
               "image/webp": ".webp", "image/gif": ".gif"}

# 举报目标类型别名归一：前端表名（posts/videos/live_messages…）与后端源类型（post/video/live…）并存
_TARGET_ALIASES = {
    "post": "posts", "video": "videos", "comment": "comments",
    "video_comment": "video_comments", "live_message": "live_messages",
    "live": "live_messages",
}


def _canon_target(target_type: str) -> str:
    """把举报/通知里的目标类型归一到内容表名口径"""
    t = (target_type or "").strip().lower()
    return _TARGET_ALIASES.get(t, t)



# ---------------------------------------------------------------- 工具函数
def mask_phone(phone: str) -> str:
    """手机号脱敏：11 位返回 138****8000，其余原样返回（空串表示未绑定）"""
    p = (phone or "").strip()
    if len(p) == 11 and p.isdigit():
        return p[:3] + "****" + p[-4:]
    return p


def _page_args(page: int, page_size: int):
    page = page if page and page > 0 else 1
    page_size = page_size if page_size and page_size > 0 else 20
    page_size = min(page_size, 50)
    return page, page_size, (page - 1) * page_size


def _count(cur, sql: str, *args) -> int:
    cur.execute(sql, args)
    row = cur.fetchone()
    return int(row[0]) if row else 0


def _me_dict(cur, uid: int) -> dict:
    cur.execute(
        "SELECT id, username, nickname, avatar, credit_score, status, role, phone, "
        "banned_reason, banned_until, created_at FROM users WHERE id=?",
        (uid,),
    )
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    data = dict(row)
    raw_phone = (data.pop("phone", "") or "").strip()
    data["phone_masked"] = mask_phone(raw_phone)
    data["phone_bound"] = bool(raw_phone)
    data["stats"] = {
        "post_count": _count(cur, "SELECT COUNT(*) FROM posts WHERE user_id=? AND status<>'deleted'", uid),
        "comment_count": _count(cur, "SELECT COUNT(*) FROM comments WHERE user_id=? AND status<>'deleted'", uid),
        "video_count": _count(cur, "SELECT COUNT(*) FROM videos WHERE user_id=? AND status<>?", uid, STATUS_DELETED),
        "like_count": _count(cur, "SELECT COUNT(*) FROM post_likes WHERE user_id=?", uid),
        "following_count": _count(cur, "SELECT COUNT(*) FROM follows WHERE user_id=?", uid),
        "follower_count": _count(cur, "SELECT COUNT(*) FROM follows WHERE follow_user_id=?", uid),
    }
    return data


def _write_audit(cur, operator_id: int, action: str, target_id: int, detail: dict):
    cur.execute(
        "INSERT INTO audit_log(operator_id, action, target_type, target_id, detail, created_at) "
        "VALUES(?,?,?,?,?,datetime('now'))",
        (operator_id, action, "users", target_id, json.dumps(detail, ensure_ascii=False)),
    )


# ---------------------------------------------------------------- 资料读写
@router.get("/profile")
def my_profile(user=Depends(get_current_user)):
    """本人完整资料 + 内容统计（不含密码与手机号明文以外的敏感项）"""
    with db_cursor() as cur:
        data = _me_dict(cur, int(user["id"]))
    return data


class ProfileUpdateReq(BaseModel):
    nickname: Optional[str] = None
    avatar: Optional[str] = None


@router.put("/profile")
def update_profile(req: ProfileUpdateReq, user=Depends(get_current_user)):
    """更新昵称 / 头像地址（两者至少传一个）"""
    uid = int(user["id"])
    fields, params, changed = [], [], {}

    if req.nickname is not None:
        nickname = req.nickname.strip()
        if not nickname:
            raise HTTPException(status_code=400, detail="昵称不能为空")
        if len(nickname) > NICKNAME_MAX:
            raise HTTPException(status_code=400, detail=f"昵称最多 {NICKNAME_MAX} 个字符")
        fields.append("nickname=?")
        params.append(nickname)
        changed["nickname"] = nickname

    if req.avatar is not None:
        avatar = req.avatar.strip()
        if len(avatar) > AVATAR_MAX:
            raise HTTPException(status_code=400, detail=f"头像地址最多 {AVATAR_MAX} 个字符")
        if avatar and not (avatar.startswith("http://") or avatar.startswith("https://") or avatar.startswith("/")):
            raise HTTPException(status_code=400, detail="头像地址需为 http(s) 链接或以 / 开头的站内路径")
        fields.append("avatar=?")
        params.append(avatar)
        changed["avatar"] = avatar

    if not fields:
        raise HTTPException(status_code=400, detail="未提供需要修改的字段")

    with db_cursor() as cur:
        params.append(uid)
        cur.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=?", tuple(params))
        _write_audit(cur, uid, "profile_update", uid, changed)
        data = _me_dict(cur, uid)
    return {"ok": True, "message": "资料已更新", "user": data}


# ---------------------------------------------------------------- 修改密码
class PasswordChangeReq(BaseModel):
    old_password: str
    new_password: str


@router.post("/password")
def change_password(req: PasswordChangeReq, user=Depends(get_current_user)):
    """修改登录密码：校验原密码，新密码长度 6-64 且不得与原密码相同"""
    uid = int(user["id"])
    new_pwd = req.new_password or ""
    if len(new_pwd) < PASSWORD_MIN or len(new_pwd) > PASSWORD_MAX:
        raise HTTPException(status_code=400, detail=f"新密码长度需在 {PASSWORD_MIN}-{PASSWORD_MAX} 之间")
    if not verify_password(req.old_password or "", user.get("password_hash") or ""):
        raise HTTPException(status_code=400, detail="原密码错误")
    if req.old_password == new_pwd:
        raise HTTPException(status_code=400, detail="新密码不能与原密码相同")

    with db_cursor() as cur:
        cur.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_pwd), uid))
        _write_audit(cur, uid, "password_change", uid, {"username": user.get("username")})
    return {"ok": True, "message": "密码已修改，请使用新密码登录"}


# ---------------------------------------------------------------- 手机号
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")


class PhoneUpdateReq(BaseModel):
    phone: str
    password: str


@router.put("/phone")
def update_phone(req: PhoneUpdateReq, user=Depends(get_current_user)):
    """绑定 / 更换手机号：校验登录密码 + 11 位大陆手机号 + 库内唯一，返回脱敏号码"""
    uid = int(user["id"])
    phone = (req.phone or "").strip()
    if not PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="手机号格式不正确，需为 11 位大陆手机号")
    if not verify_password(req.password or "", user.get("password_hash") or ""):
        raise HTTPException(status_code=400, detail="登录密码错误")
    masked = mask_phone(phone)
    with db_cursor() as cur:
        cur.execute("SELECT id FROM users WHERE phone=? AND id<>?", (phone, uid))
        if cur.fetchone() is not None:
            raise HTTPException(status_code=400, detail="该手机号已被其他账号绑定")
        cur.execute("SELECT phone FROM users WHERE id=?", (uid,))
        row = cur.fetchone()
        before = ((row["phone"] if row else "") or "").strip()
        cur.execute("UPDATE users SET phone=? WHERE id=?", (phone, uid))
        _write_audit(cur, uid, "phone_update", uid,
                     {"before": mask_phone(before), "after": masked})
        data = _me_dict(cur, uid)
    action = "更换" if before else "绑定"
    return {"ok": True, "message": f"手机号已{action}", "phone_masked": masked, "user": data}


# ---------------------------------------------------------------- 我的内容
@router.get("/posts")
def my_posts(page: int = 1, page_size: int = 20, user=Depends(get_current_user)):
    """我的帖子（含全部状态，便于自查审核/折叠情况）"""
    uid = int(user["id"])
    page, page_size, offset = _page_args(page, page_size)
    with db_cursor() as cur:
        total = _count(cur, "SELECT COUNT(*) FROM posts WHERE user_id=? AND status<>'deleted'", uid)
        cur.execute(
            "SELECT id, title, summary, category, status, like_count, comment_count, created_at "
            "FROM posts WHERE user_id=? AND status<>'deleted' ORDER BY id DESC LIMIT ? OFFSET ?",
            (uid, page_size, offset),
        )
        items = [dict(r) for r in cur.fetchall()]
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.get("/videos")
def my_videos(page: int = 1, page_size: int = 20, user=Depends(get_current_user)):
    """我的视频（含 pending/rejected 等全部状态）"""
    uid = int(user["id"])
    page, page_size, offset = _page_args(page, page_size)
    with db_cursor() as cur:
        total = _count(cur, "SELECT COUNT(*) FROM videos WHERE user_id=? AND status<>?", uid, STATUS_DELETED)
        cur.execute(
            "SELECT id, title, description, cover, cover_url, category, status, view_count, duration, created_at "
            "FROM videos WHERE user_id=? AND status<>? ORDER BY id DESC LIMIT ? OFFSET ?",
            (uid, STATUS_DELETED, page_size, offset),
        )
        items = [dict(r) for r in cur.fetchall()]
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.get("/likes")
def my_likes(page: int = 1, page_size: int = 20, user=Depends(get_current_user)):
    """我点赞过的帖子（仅展示仍公开可见的内容）"""
    uid = int(user["id"])
    page, page_size, offset = _page_args(page, page_size)
    with db_cursor() as cur:
        total = _count(
            cur,
            "SELECT COUNT(*) FROM post_likes l JOIN posts p ON p.id=l.post_id "
            "WHERE l.user_id=? AND p.status=?",
            uid, STATUS_VISIBLE,
        )
        cur.execute(
            "SELECT p.id, p.title, p.summary, p.category, p.like_count, p.comment_count, p.created_at, "
            "u.id AS author_id, u.username AS author_name, u.nickname AS author_nickname, "
            "l.created_at AS liked_at "
            "FROM post_likes l JOIN posts p ON p.id=l.post_id JOIN users u ON u.id=p.user_id "
            "WHERE l.user_id=? AND p.status=? ORDER BY l.id DESC LIMIT ? OFFSET ?",
            (uid, STATUS_VISIBLE, page_size, offset),
        )
        items = [dict(r) for r in cur.fetchall()]
    return {"total": total, "page": page, "page_size": page_size, "items": items}


def _report_target_info(cur, target_type: str, target_id: int) -> dict:
    """举报对象摘要 + 站内跳转地址

    目标已被删除 / 物理不存在时 target_available=False 且 target_url 为空，
    前端降级为纯文本展示，避免用户点到 404 页面。
    """
    info = {"target_title": "", "target_url": "", "target_available": False}
    tid = int(target_id or 0)
    if tid <= 0:
        return info
    target_type = _canon_target(target_type)
    if target_type == "posts":
        row = cur.execute("SELECT id, title, status FROM posts WHERE id=?", (tid,)).fetchone()
        if row is not None and row["status"] != STATUS_DELETED:
            info.update(target_available=True, target_title=row["title"] or "",
                        target_url=f"post.html?id={tid}")
    elif target_type == "videos":
        row = cur.execute("SELECT id, title, status FROM videos WHERE id=?", (tid,)).fetchone()
        if row is not None and (row["status"] or "") != STATUS_DELETED:
            info.update(target_available=True, target_title=row["title"] or "",
                        target_url=f"video.html?id={tid}")
    elif target_type == "comments":
        row = cur.execute(
            "SELECT c.id, c.content, c.post_id, p.title, p.status FROM comments c "
            "LEFT JOIN posts p ON p.id=c.post_id WHERE c.id=?", (tid,)).fetchone()
        if row is not None:
            title = row["title"] or f"帖子 #{row['post_id']}"
            info["target_title"] = f"帖子《{title}》下的评论：{(row['content'] or '')[:30]}"
            if row["status"] != STATUS_DELETED:
                info.update(target_available=True, target_url=f"post.html?id={row['post_id']}")
    elif target_type == "video_comments":
        row = cur.execute(
            "SELECT c.id, c.content, c.video_id, v.title FROM video_comments c "
            "LEFT JOIN videos v ON v.id=c.video_id WHERE c.id=?", (tid,)).fetchone()
        if row is not None:
            title = row["title"] or f"视频 #{row['video_id']}"
            info["target_title"] = f"视频《{title}》下的评论：{(row['content'] or '')[:30]}"
            info.update(target_available=True, target_url=f"video.html?id={row['video_id']}")
    elif target_type == "danmaku":
        row = cur.execute(
            "SELECT d.id, d.content, d.video_id, v.title FROM danmaku d "
            "LEFT JOIN videos v ON v.id=d.video_id WHERE d.id=?", (tid,)).fetchone()
        if row is not None:
            title = row["title"] or f"视频 #{row['video_id']}"
            info["target_title"] = f"视频《{title}》的弹幕：{(row['content'] or '')[:30]}"
            info.update(target_available=True, target_url=f"video.html?id={row['video_id']}")
    elif target_type == "live_messages":
        row = cur.execute(
            "SELECT m.id, m.content, m.room_id, r.title FROM live_messages m "
            "LEFT JOIN live_rooms r ON r.id=m.room_id WHERE m.id=?", (tid,)).fetchone()
        if row is not None:
            title = row["title"] or f"直播间 #{row['room_id']}"
            info["target_title"] = f"{title} 的弹幕：{(row['content'] or '')[:30]}"
            info.update(target_available=True, target_url=f"live_room.html?id={row['room_id']}")
    return info


@router.get("/reports")
def my_reports(page: int = 1, page_size: int = 20, user=Depends(get_current_user)):
    """我提交的举报记录、处理状态，以及被举报对象的摘要与站内跳转地址"""
    uid = int(user["id"])
    page, page_size, offset = _page_args(page, page_size)
    with db_cursor() as cur:
        total = _count(cur, "SELECT COUNT(*) FROM reports WHERE user_id=?", uid)
        cur.execute(
            "SELECT id, target_type, target_id, reason, status, created_at, handled_at "
            "FROM reports WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
            (uid, page_size, offset),
        )
        items = []
        for r in cur.fetchall():
            d = dict(r)
            d.update(_report_target_info(cur, d["target_type"], d["target_id"]))
            items.append(d)
    return {"total": total, "page": page, "page_size": page_size, "items": items}


def _comment_branch(source: str) -> str:
    """构造单源评论查询分支（帖子评论 / 视频评论），供 UNION ALL 合并与统一分页"""
    if source == "post":
        table, fk, parent = "comments", "post_id", "posts"
    else:
        table, fk, parent = "video_comments", "video_id", "videos"
    return (
        f"SELECT c.id AS id, '{source}' AS source, c.content AS content, c.status AS status, "
        f"c.created_at AS created_at, c.parent_id AS parent_id, c.{fk} AS target_id, "
        f"p.title AS target_title, p.status AS target_status "
        f"FROM {table} c LEFT JOIN {parent} p ON p.id = c.{fk} "
        f"WHERE c.user_id = ? AND c.status <> ?"
    )


@router.get("/comments")
def my_comments(type: str = "all", page: int = 1, page_size: int = 20,
                user=Depends(get_current_user)):
    """我的评论（帖子评论 + 视频评论），含所属内容标题、状态与站内跳转地址

    type: all / post / video，默认 all；两源按时间倒序合并后统一分页。
    """
    uid = int(user["id"])
    page, page_size, offset = _page_args(page, page_size)
    kind = (type or "all").strip().lower()
    if kind not in ("all", "post", "video"):
        raise HTTPException(status_code=400, detail="type 仅支持 all / post / video")

    branches, params = [], []
    if kind in ("all", "post"):
        branches.append(_comment_branch("post"))
        params.extend([uid, STATUS_DELETED])
    if kind in ("all", "video"):
        branches.append(_comment_branch("video"))
        params.extend([uid, STATUS_DELETED])
    union_sql = " UNION ALL ".join(branches)

    with db_cursor() as cur:
        total = int(cur.execute(
            f"SELECT COUNT(*) FROM ({union_sql})", params).fetchone()[0])
        cur.execute(
            f"SELECT * FROM ({union_sql}) ORDER BY created_at DESC, source ASC, id DESC "
            f"LIMIT ? OFFSET ?", params + [page_size, offset])
        items = []
        for r in cur.fetchall():
            d = dict(r)
            if d["source"] == "post":
                alive = d.get("target_status") != STATUS_DELETED
                d["target_url"] = f"post.html?id={d['target_id']}" if alive else ""
                d["target_page"] = "post"
            else:
                # 视频被物理删除时 target_status 为空，同样降级为纯文本，避免跳到空页面
                alive = bool(d.get("target_status")) and d.get("target_status") != STATUS_DELETED
                d["target_url"] = f"video.html?id={d['target_id']}" if alive else ""
                d["target_page"] = "video"
            d["target_title"] = d.get("target_title") or ""
            d["target_available"] = bool(d["target_url"])
            items.append(d)
    return {"total": total, "page": page, "page_size": page_size,
            "type": kind, "items": items}


# ---------------------------------------------------------------- 头像上传
@router.post("/avatar")
async def upload_avatar(file: UploadFile = File(...), user=Depends(get_current_user)):
    """上传头像文件（jpg/png/webp/gif，≤2MB），落盘后写回 users.avatar

    与 PUT /api/me/profile 的 avatar 字段互补：本接口负责文件上传，
    返回的 url 可直接填入 avatar 字段（也已在服务端直接落库）。
    """
    uid = int(user["id"])
    ext = AVATAR_MIME.get((file.content_type or "").lower())
    if ext is None:
        raise HTTPException(status_code=400, detail="仅支持 jpg / png / webp / gif 格式的图片")

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(data) > AVATAR_MAX_BYTES:
        raise HTTPException(status_code=400, detail="头像文件不能超过 2MB")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - 非法图片统一按 400 返回
        raise HTTPException(status_code=400, detail="文件不是有效的图片") from None

    os.makedirs(AVATAR_DIR, exist_ok=True)
    filename = f"u{uid}_{int(time.time() * 1000)}{ext}"
    with open(os.path.join(AVATAR_DIR, filename), "wb") as fh:
        fh.write(data)
    url = f"{AVATAR_URL_PREFIX}/{filename}"

    with db_cursor() as cur:
        cur.execute("UPDATE users SET avatar=? WHERE id=?", (url, uid))
        _write_audit(cur, uid, "avatar_upload", uid,
                     {"avatar": url, "size": len(data), "content_type": file.content_type})
    return {"ok": True, "message": "头像已更新", "avatar": url, "size": len(data)}


# ---------------------------------------------------------------- 社交关系
@router.get("/following")
def my_following(page: int = 1, page_size: int = 20, user=Depends(get_current_user)):
    """我关注的人"""
    uid = int(user["id"])
    page, page_size, offset = _page_args(page, page_size)
    with db_cursor() as cur:
        total = _count(cur, "SELECT COUNT(*) FROM follows WHERE user_id=?", uid)
        cur.execute(
            "SELECT u.id, u.username, u.nickname, u.avatar, u.credit_score, u.created_at, f.created_at AS followed_at "
            "FROM follows f JOIN users u ON u.id=f.follow_user_id "
            "WHERE f.user_id=? ORDER BY f.id DESC LIMIT ? OFFSET ?",
            (uid, page_size, offset),
        )
        items = [dict(r) for r in cur.fetchall()]
    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.get("/followers")
def my_followers(page: int = 1, page_size: int = 20, user=Depends(get_current_user)):
    """关注我的人（粉丝）"""
    uid = int(user["id"])
    page, page_size, offset = _page_args(page, page_size)
    with db_cursor() as cur:
        total = _count(cur, "SELECT COUNT(*) FROM follows WHERE follow_user_id=?", uid)
        cur.execute(
            "SELECT u.id, u.username, u.nickname, u.avatar, u.credit_score, u.created_at, f.created_at AS followed_at "
            "FROM follows f JOIN users u ON u.id=f.user_id "
            "WHERE f.follow_user_id=? ORDER BY f.id DESC LIMIT ? OFFSET ?",
            (uid, page_size, offset),
        )
        items = [dict(r) for r in cur.fetchall()]
    return {"total": total, "page": page, "page_size": page_size, "items": items}
