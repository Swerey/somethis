"""帖子路由：发帖/列表/详情/评论/点赞/关注/实时预检"""
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from db import db_cursor
from search_index import (
    SOURCE_POST as IDX_POST,
    remove_index, upsert_index,
)
from auth import decode_token, get_current_user
from audit.pipeline import audit_post, audit_text, enqueue_review
from audit import rules, engine
from models import SOURCE_COMMENT, SOURCE_POST, STATUS_DELETED, STATUS_VISIBLE
from notify import push_notification, TYPE_COMMENT, TYPE_FOLLOW, TYPE_LIKE, TYPE_REPLY

router = APIRouter(prefix="/api/posts", tags=["posts"])


class PostReq(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)
    content: str = Field(..., min_length=1, max_length=5000)
    category: str = Field("闲聊", max_length=20)
    summary: str = Field("", max_length=200, description="帖子简介，可选；不传则自动从正文截取")


class CommentReq(BaseModel):
    content: str = Field(..., min_length=1, max_length=500)
    parent_id: int = Field(0, ge=0, description="楼中楼父评论 id，0 表示顶层评论")


def _can_manage(row, user) -> bool:
    """内容处置权限：作者本人或管理员"""
    return bool(user) and (user["id"] == row["user_id"] or user.get("role") == "admin")


class PrecheckReq(BaseModel):
    text: str = Field(..., min_length=1, max_length=5000)


def _post_dict(row, cur):
    p = dict(row)
    # 列表接口已通过聚合子查询带回 comment_count，避免 N+1 逐行 COUNT
    if "comment_count" not in p:
        cur.execute("SELECT COUNT(*) FROM comments WHERE post_id=?", (p["id"],))
        p["comment_count"] = cur.fetchone()[0]
    return p


@router.post("/precheck")
def precheck(req: PrecheckReq):
    """编辑时实时预检：返回违规提示，不落库不扣分"""
    hit = rules.quick_check(req.text)
    if hit is not None:
        label, risk, words = hit
        return {"safe": False, "label": label, "risk": risk, "words": words,
                "message": f"命中违规词：{'、'.join(words)}（{label}）"}
    resp = engine.predict([req.text])
    if resp is None:
        # P0-1：识别服务不可用 → fail-closed，不再返回 safe=true，带降级标识供前端提示
        return {"safe": False, "degraded": True, "status": "degraded",
                "label": "待审核", "risk": "mid", "words": [],
                "message": "审核服务暂不可用，内容将暂缓待审，发布后需人工复核"}
    item = resp["results"][0]
    if item.get("label", "正常") == "正常":
        return {"safe": True, "message": "内容正常", "words": []}
    return {"safe": False, "label": item.get("label"), "risk": "mid", "words": [],
            "message": f"模型判定疑似{item.get('label')}"}


@router.post("")
def create_post(req: PostReq, user=Depends(get_current_user)):
    audit = audit_post(req.title, req.content, user["id"], 0)
    if audit["status"] == "blocked":
        raise HTTPException(status_code=400, detail=f"帖子含违规内容，已拦截：{audit['message']}")
    summary = (req.summary or "").strip()
    if not summary:
        summary = " ".join(req.content.split())[:80]
    with db_cursor() as cur:
        # P1 修复：审核发生在入库之前，audit_post 收到的 source_id 只能是 0，
        # 违规记录会以 source_id=0 落库，导致申诉/复核台按内容 id 关联不到违规记录。
        # 入库拿到 pid 后，把本次审核新增的 posts 来源违规记录回填为真实帖子 id。
        prev_vio_max = cur.execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM violations").fetchone()["m"]
        cur.execute(
            "INSERT INTO posts (user_id, title, content, category, status, summary) VALUES (?,?,?,?,?,?)",
            (user["id"], req.title, req.content, req.category, audit["status"], summary),
        )
        pid = cur.lastrowid
        cur.execute(
            """UPDATE violations SET source_id=?
               WHERE id>? AND user_id=? AND source_type IN ('post','posts')
                 AND (source_id=0 OR source_id IS NULL)""",
            (pid, prev_vio_max, user["id"]),
        )
        cur.execute(
            """SELECT p.*, u.nickname, u.avatar
               FROM posts p JOIN users u ON p.user_id = u.id WHERE p.id=?""",
            (pid,),
        )
        post = _post_dict(cur.fetchone(), cur)
    if audit["status"] == "visible":
        upsert_index(IDX_POST, pid, req.title,
                     body=f"{summary} {req.content}", url=f"post.html?id={pid}",
                     category=req.category, author=user.get("nickname") or "",
                     status="visible")
    if audit.get("needs_review"):
        enqueue_review(SOURCE_POST, pid, user["id"], req.content,
                       audit.get("review_label", audit.get("label", "")),
                       audit.get("review_risk", "mid"))
        post["needs_review"] = True
    return {"post": post, "audit": audit}


@router.get("")
def list_posts(category: str = "", tab: str = "latest", page: int = 1, page_size: int = 20):
    """tab: latest 最新 / hot 精华(热榜，按点赞数)"""
    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    offset = (page - 1) * page_size
    where = "WHERE p.status = 'visible'"
    params = []
    if category and category != "推荐":
        where += " AND p.category = ?"
        params.append(category)
    order = "p.created_at DESC" if tab == "latest" else "p.like_count DESC, p.created_at DESC"
    with db_cursor() as cur:
        total = cur.execute(f"SELECT COUNT(*) FROM posts p {where}", params).fetchone()[0]
        rows = cur.execute(
            f"""SELECT p.*, u.nickname, u.avatar,
                       (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id) AS comment_count
                FROM posts p
                JOIN users u ON p.user_id = u.id {where}
                ORDER BY {order} LIMIT ? OFFSET ?""",
            params + [page_size, offset],
        ).fetchall()
        items = [_post_dict(r, cur) for r in rows]
    return {"total": total, "page": page, "page_size": page_size, "items": items}


def _optional_viewer(authorization: str):
    """可选登录态：解析成功返回 {id, role}，未登录或凭证无效返回 None（不抛错）"""
    if not (authorization or "").startswith("Bearer "):
        return None
    try:
        payload = decode_token(authorization[7:].strip())
        uid = int(payload.get("sub", 0))
    except Exception:
        return None
    with db_cursor() as cur:
        row = cur.execute("SELECT id, role FROM users WHERE id=?", (uid,)).fetchone()
    return dict(row) if row else None


@router.get("/{post_id}")
def post_detail(post_id: int, page: int = 1, page_size: int = 100,
                authorization: str = Header(default="")):
    page = max(1, page)
    page_size = min(max(1, page_size), 500)
    offset = (page - 1) * page_size
    with db_cursor() as cur:
        cur.execute(
            """SELECT p.*, u.nickname, u.avatar
               FROM posts p JOIN users u ON p.user_id = u.id WHERE p.id=?""",
            (post_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="帖子不存在")
        # 非公开状态（折叠/封禁/待审）仅作者本人与管理员可见，其余按不存在处理
        if row["status"] != "visible":
            viewer = _optional_viewer(authorization)
            allowed = bool(viewer) and (viewer["id"] == row["user_id"]
                                        or viewer.get("role") == "admin")
            # 已删除帖子对作者本人也不再展示（前端删除后应跳转列表），仅管理员保留可追溯入口
            if row["status"] == STATUS_DELETED:
                allowed = bool(viewer) and viewer.get("role") == "admin"
            if not allowed:
                raise HTTPException(status_code=404, detail="帖子不存在")
        post = _post_dict(row, cur)
        # P1-2 二：回显当前登录用户的点赞与举报状态，避免前端盲猜
        viewer = _optional_viewer(authorization)
        liked = False
        reported = None
        if viewer:
            liked = cur.execute(
                "SELECT 1 FROM post_likes WHERE post_id=? AND user_id=?",
                (post_id, viewer["id"]),
            ).fetchone() is not None
            rp = cur.execute(
                """SELECT id, status FROM reports
                   WHERE user_id=? AND target_type='posts' AND target_id=?
                   ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, id DESC LIMIT 1""",
                (viewer["id"], post_id),
            ).fetchone()
            if rp is not None:
                reported = {"id": rp["id"], "status": rp["status"]}
        total = cur.execute(
            "SELECT COUNT(*) FROM comments WHERE post_id=? AND status='visible'",
            (post_id,),
        ).fetchone()[0]
        cur.execute(
            """SELECT c.*, u.nickname, u.avatar FROM comments c
               JOIN users u ON c.user_id = u.id
               WHERE c.post_id=? AND c.status='visible'
               ORDER BY c.created_at ASC LIMIT ? OFFSET ?""",
            (post_id, page_size, offset),
        )
        comments = [dict(r) for r in cur.fetchall()]
    return {"post": post, "comments": comments, "total": total,
            "page": page, "page_size": page_size,
            "liked": liked, "reported": reported}


@router.post("/{post_id}/comments")
def create_comment(post_id: int, req: CommentReq, user=Depends(get_current_user)):
    audit = audit_text(req.content, user["id"], SOURCE_COMMENT, post_id)
    if audit["status"] == "blocked":
        raise HTTPException(status_code=400, detail=f"评论含违规内容，已拦截：{audit['message']}")
    with db_cursor() as cur:
        # 仅公开帖子可评论，折叠/封禁内容不接受新评论（避免给不可见内容继续引流）
        exists = cur.execute(
            "SELECT id FROM posts WHERE id=? AND status='visible'", (post_id,)
        ).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="帖子不存在")
        # 楼中楼：校验父评论归属本帖子且未被删除；只允许两级，回复的回复统一挂到顶层评论
        parent_id = int(req.parent_id or 0)
        reply_to_uid = 0
        if parent_id > 0:
            parent = cur.execute(
                "SELECT id, parent_id, user_id FROM comments WHERE id=? AND post_id=? AND status<>?",
                (parent_id, post_id, STATUS_DELETED),
            ).fetchone()
            if parent is None:
                raise HTTPException(status_code=400, detail="回复的评论不存在或已被删除")
            reply_to_uid = int(parent["user_id"] or 0)
            if parent["parent_id"]:
                parent_id = parent["parent_id"]
        cur.execute(
            "INSERT INTO comments (post_id, user_id, content, status, parent_id) VALUES (?,?,?,?,?)",
            (post_id, user["id"], req.content, audit["status"], parent_id),
        )
        cur.execute("UPDATE posts SET comment_count = comment_count + 1 WHERE id=?", (post_id,))
        cid = cur.lastrowid
        # 站内通知：楼主收到新评论；楼中楼额外通知被回复者（原始父评论作者）
        post_row = cur.execute(
            "SELECT user_id, title FROM posts WHERE id=?", (post_id,)).fetchone()
        actor_name = user.get("nickname") or user.get("username") or "有用户"
        # 待审核评论不把原文转发给楼主，避免违规内容经通知二次扩散
        shown = audit.get("status") == STATUS_VISIBLE
        if post_row is not None:
            post_title = post_row["title"] or f"帖子 #{post_id}"
            if shown:
                body = f"{actor_name} 在《{post_title}》：{req.content}"
            else:
                body = f"{actor_name} 评论了你的帖子《{post_title}》，内容待审核"
            push_notification(
                cur, post_row["user_id"],
                TYPE_REPLY if parent_id > 0 else TYPE_COMMENT,
                "你的帖子收到新回复" if parent_id > 0 else "你的帖子收到新评论",
                body,
                target_type="posts", target_id=post_id,
                link=f"post.html?id={post_id}", actor_id=user["id"],
            )
        if reply_to_uid > 0:
            push_notification(
                cur, reply_to_uid, TYPE_REPLY, "你的评论收到新回复",
                f"{actor_name} 回复了你：{req.content}" if shown
                else f"{actor_name} 回复了你的评论，内容待审核",
                target_type="posts", target_id=post_id,
                link=f"post.html?id={post_id}", actor_id=user["id"],
            )
        cur.execute(
            """SELECT c.*, u.nickname, u.avatar FROM comments c
               JOIN users u ON c.user_id = u.id WHERE c.id=?""",
            (cid,),
        )
        comment = dict(cur.fetchone())
    if audit.get("needs_review"):
        enqueue_review(SOURCE_COMMENT, cid, user["id"], req.content,
                       audit.get("review_label", audit.get("label", "")),
                       audit.get("review_risk", "mid"))
        comment["needs_review"] = True
    return {"comment": comment, "audit": audit}


@router.put("/{post_id}")
def update_post(post_id: int, req: PostReq, user=Depends(get_current_user)):
    """作者编辑自己的帖子（管理员可代编辑）：内容重新过审核，已删除帖子不可编辑"""
    with db_cursor() as cur:
        row = cur.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        if row is None or row["status"] == STATUS_DELETED:
            raise HTTPException(status_code=404, detail="帖子不存在")
        if not _can_manage(row, user):
            raise HTTPException(status_code=403, detail="只能编辑自己发布的帖子")
    audit = audit_post(req.title, req.content, user["id"], post_id)
    if audit["status"] == "blocked":
        raise HTTPException(status_code=400, detail=f"帖子含违规内容，已拦截：{audit['message']}")
    summary = (req.summary or "").strip()
    if not summary:
        summary = " ".join(req.content.split())[:80]
    with db_cursor() as cur:
        cur.execute(
            "UPDATE posts SET title=?, content=?, category=?, summary=?, status=? WHERE id=?",
            (req.title, req.content, req.category, summary, audit["status"], post_id),
        )
        cur.execute(
            """SELECT p.*, u.nickname, u.avatar
               FROM posts p JOIN users u ON p.user_id = u.id WHERE p.id=?""",
            (post_id,),
        )
        post = _post_dict(cur.fetchone(), cur)
    # 编辑后状态可能由 visible 变为折叠/待审，需同步搜索索引，避免旧正文继续被检索到
    if audit["status"] == "visible":
        upsert_index(IDX_POST, post_id, req.title,
                     body=f"{summary} {req.content}", url=f"post.html?id={post_id}",
                     category=req.category, author=post.get("nickname") or "",
                     status="visible")
    else:
        remove_index(IDX_POST, post_id)
    if audit.get("needs_review"):
        enqueue_review(SOURCE_POST, post_id, user["id"], req.content,
                       audit.get("review_label", audit.get("label", "")),
                       audit.get("review_risk", "mid"))
        post["needs_review"] = True
    return {"post": post, "audit": audit}


@router.delete("/{post_id}")
def delete_post(post_id: int, user=Depends(get_current_user)):
    """作者删除自己的帖子（管理员可代删）：逻辑删除为 deleted，并移出搜索索引"""
    with db_cursor() as cur:
        row = cur.execute("SELECT id, user_id, status FROM posts WHERE id=?", (post_id,)).fetchone()
        if row is None or row["status"] == STATUS_DELETED:
            raise HTTPException(status_code=404, detail="帖子不存在")
        if not _can_manage(row, user):
            raise HTTPException(status_code=403, detail="只能删除自己发布的帖子")
        cur.execute("UPDATE posts SET status=? WHERE id=?", (STATUS_DELETED, post_id))
    remove_index(IDX_POST, post_id)
    return {"ok": True, "post_id": post_id, "status": STATUS_DELETED}


@router.delete("/{post_id}/comments/{comment_id}")
def delete_comment(post_id: int, comment_id: int, user=Depends(get_current_user)):
    """删除评论：评论作者本人、帖子作者（楼主）或管理员可操作。

    逻辑删除为 deleted，其下回复一并删除，避免出现指向已删评论的孤立回复；
    帖子 comment_count 按实际删除条数同步回退。
    """
    with db_cursor() as cur:
        cm = cur.execute(
            "SELECT * FROM comments WHERE id=? AND post_id=?", (comment_id, post_id)
        ).fetchone()
        if cm is None:
            raise HTTPException(status_code=404, detail="评论不存在")
        if cm["status"] == STATUS_DELETED:
            raise HTTPException(status_code=400, detail="评论已删除")
        post = cur.execute("SELECT user_id FROM posts WHERE id=?", (post_id,)).fetchone()
        is_owner = user["id"] == cm["user_id"]
        is_lz = bool(post) and user["id"] == post["user_id"]
        if not (is_owner or is_lz or user.get("role") == "admin"):
            raise HTTPException(status_code=403, detail="只能删除自己的评论或自己帖子下的评论")
        removed = cur.execute(
            "SELECT COUNT(*) FROM comments WHERE (id=? OR parent_id=?) AND status<>?",
            (comment_id, comment_id, STATUS_DELETED),
        ).fetchone()[0]
        cur.execute(
            "UPDATE comments SET status=? WHERE (id=? OR parent_id=?) AND status<>?",
            (STATUS_DELETED, comment_id, comment_id, STATUS_DELETED),
        )
        cur.execute(
            "UPDATE posts SET comment_count=MAX(comment_count-?, 0) WHERE id=?",
            (removed, post_id),
        )
    return {"ok": True, "comment_id": comment_id, "removed": removed,
            "status": STATUS_DELETED}


@router.post("/{post_id}/like")
def like_post(post_id: int, user=Depends(get_current_user)):
    with db_cursor() as cur:
        cur.execute("SELECT id FROM posts WHERE id=? AND status='visible'", (post_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="帖子不存在")
        cur.execute("SELECT id FROM post_likes WHERE post_id=? AND user_id=?", (post_id, user["id"]))
        liked = cur.fetchone()
        if liked:
            cur.execute("DELETE FROM post_likes WHERE id=?", (liked["id"],))
            cur.execute("UPDATE posts SET like_count = MAX(0, like_count - 1) WHERE id=?", (post_id,))
            liked_flag = False
        else:
            cur.execute("INSERT INTO post_likes (post_id, user_id) VALUES (?,?)", (post_id, user["id"]))
            cur.execute("UPDATE posts SET like_count = like_count + 1 WHERE id=?", (post_id,))
            liked_flag = True
            # 站内通知：点赞只通知帖子作者；同一人反复点赞/取消不重复堆积（dedup）
            post_row = cur.execute(
                "SELECT user_id, title FROM posts WHERE id=?", (post_id,)).fetchone()
            if post_row is not None:
                actor_name = user.get("nickname") or user.get("username") or "有用户"
                push_notification(
                    cur, post_row["user_id"], TYPE_LIKE, "你的帖子收到点赞",
                    f"{actor_name} 点赞了《{post_row['title'] or ('帖子 #' + str(post_id))}》",
                    target_type="posts", target_id=post_id,
                    link=f"post.html?id={post_id}", actor_id=user["id"], dedup=True,
                )
        cur.execute("SELECT like_count FROM posts WHERE id=?", (post_id,))
        like_count = cur.fetchone()["like_count"]
    return {"liked": liked_flag, "like_count": like_count}


@router.post("/user/{target_id}/follow")
def follow_user(target_id: int, user=Depends(get_current_user)):
    if target_id == user["id"]:
        raise HTTPException(status_code=400, detail="不能关注自己")
    with db_cursor() as cur:
        cur.execute("SELECT id FROM users WHERE id=?", (target_id,))
        if cur.fetchone() is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        cur.execute("SELECT id FROM follows WHERE user_id=? AND follow_user_id=?", (user["id"], target_id))
        existed = cur.fetchone()
        if existed:
            cur.execute("DELETE FROM follows WHERE id=?", (existed["id"],))
            following = False
        else:
            cur.execute("INSERT INTO follows (user_id, follow_user_id) VALUES (?,?)", (user["id"], target_id))
            following = True
            # 站内通知：被关注者收到提醒；反复关注/取关不重复堆积（dedup）
            actor_name = user.get("nickname") or user.get("username") or "有用户"
            push_notification(
                cur, target_id, TYPE_FOLLOW, "有人关注了你",
                f"{actor_name} 关注了你",
                target_type="users", target_id=user["id"],
                link=f"user_page.html?id={user['id']}", actor_id=user["id"], dedup=True,
            )
    return {"following": following}


@router.get("/users/active")
def active_users(limit: int = 10):
    """活跃用户榜：按 帖子+评论+弹幕 内容量统计"""
    with db_cursor() as cur:
        # 一次 LEFT JOIN 聚合替代三组相关子查询（每用户 3 次扫描 -> 1 次分组聚合）
        rows = cur.execute(
            """SELECT u.id, u.username, u.nickname, u.avatar, u.credit_score,
                      COUNT(DISTINCT p.id) AS pc,
                      COUNT(DISTINCT c.id) AS cc,
                      COUNT(DISTINCT d.id) AS dc
               FROM users u
               LEFT JOIN posts p ON p.user_id = u.id AND p.status='visible'
               LEFT JOIN comments c ON c.user_id = u.id AND c.status='visible'
               LEFT JOIN danmaku d ON d.user_id = u.id AND d.status='visible'
               GROUP BY u.id
               ORDER BY (pc + cc + dc) DESC, u.id ASC
               LIMIT ?""",
            (min(max(1, limit), 50),),
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["activity"] = d["pc"] + d["cc"] + d["dc"]
        items.append(d)
    return {"items": items}
