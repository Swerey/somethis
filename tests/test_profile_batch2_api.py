# -*- coding: utf-8 -*-
"""个人中心第二批接口回归测试（临时测试库，不污染 data/hupu.db）

覆盖本批次新增 / 改造的接口：
- GET  /api/me/comments                     我的评论（帖子评论 + 视频评论合并分页）
- GET  /api/me/reports                      举报列表附加 target_title / target_url / target_available
- POST /api/me/avatar                       头像文件上传（含格式、空文件、超大文件校验）
- GET  /api/me/notifications                站内通知列表
- GET  /api/me/notifications/unread-count   未读数
- POST /api/me/notifications/{id}/read      单条已读（含越权 404、幂等）
- POST /api/me/notifications/read-all       全部已读

运行：python -m pytest tests/test_profile_batch2_api.py -v
"""
import io
import os
import sys
import tempfile
import uuid

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="hupu_profile2_")
os.environ["HUPU_DB_PATH"] = os.path.join(_TMP_DIR, "profile2.db")

_BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from db import init_db  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main as app_main  # noqa: E402
import audit.pipeline as audit_pipeline  # noqa: E402
import routers.posts as posts_mod  # noqa: E402

init_db()

PWD = "p2pass123"
_S = {}


def _auth(token):
    return {"Authorization": "Bearer " + token}


def _png_bytes(size=32):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (size, size), (60, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(scope="module", autouse=True)
def _audit_pass_through():
    """测试库无机审服务，审核管线会 fail-closed 把内容置为待审，
    这里把审核入口替换为「放行」，以便验证内容可见后的评论/通知链路。"""
    orig_post, orig_text = posts_mod.audit_post, posts_mod.audit_text

    def _visible(*_a, **_k):
        return audit_pipeline._base_result()

    posts_mod.audit_post = _visible
    posts_mod.audit_text = _visible
    try:
        yield
    finally:
        posts_mod.audit_post = orig_post
        posts_mod.audit_text = orig_text


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app_main.app) as c:
        yield c


def _register(c, nickname):
    name = "p2_" + uuid.uuid4().hex[:8]
    r = c.post("/api/auth/register",
               json={"username": name, "password": PWD, "nickname": nickname})
    assert r.status_code in (200, 201), r.text
    data = r.json()
    token = data["token"]
    uid = (data.get("user") or {}).get("id")
    if uid is None:
        uid = c.get("/api/auth/me", headers=_auth(token)).json()["user"]["id"]
    return {"token": token, "uid": int(uid), "username": name}


def _author(c):
    if not _S.get("author"):
        _S["author"] = _register(c, "评论作者")
    return _S["author"]


def _visitor(c):
    if not _S.get("visitor"):
        _S["visitor"] = _register(c, "评论访客")
    return _S["visitor"]


def _create_post(c, who, title):
    r = c.post("/api/posts",
               json={"title": title, "content": "个人中心第二批测试用帖", "category": "闲聊"},
               headers=_auth(who["token"]))
    assert r.status_code in (200, 201), r.text
    body = r.json()
    pid = (body.get("post") or {}).get("id") or body.get("id")
    assert pid, body
    return int(pid)


# --------------------------------------------------------------- 未登录 401
def test_requires_login(client):
    assert client.get("/api/me/comments").status_code == 401
    assert client.get("/api/me/notifications").status_code == 401
    assert client.get("/api/me/notifications/unread-count").status_code == 401
    assert client.post("/api/me/notifications/read-all").status_code == 401
    assert client.post("/api/me/notifications/1/read").status_code == 401
    assert client.post("/api/me/avatar",
                       files={"file": ("a.png", _png_bytes(), "image/png")}).status_code == 401


# --------------------------------------------------------------- 我的评论
def test_my_comments(client):
    author = _author(client)
    tag = uuid.uuid4().hex[:8]
    title = "评论目标帖-" + tag
    pid = _create_post(client, author, title)

    r = client.post(f"/api/posts/{pid}/comments",
                    json={"content": "自评内容-" + tag},
                    headers=_auth(author["token"]))
    assert r.status_code in (200, 201), r.text

    r = client.get("/api/me/comments?page=1&page_size=50", headers=_auth(author["token"]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] >= 1
    hit = next((x for x in body["items"] if x["content"] == "自评内容-" + tag), None)
    assert hit is not None, body
    assert hit["source"] == "post"
    assert hit["target_id"] == pid
    assert hit["target_title"] == title
    assert hit["target_available"] is True
    assert hit["target_url"] == f"post.html?id={pid}"
    assert hit["target_page"] == "post"
    assert hit["status"] in ("visible", "folded")

    # type 过滤与非法分支
    r = client.get("/api/me/comments?type=post&page=1&page_size=10", headers=_auth(author["token"]))
    assert r.status_code == 200 and all(x["source"] == "post" for x in r.json()["items"])
    r = client.get("/api/me/comments?type=video&page=1&page_size=10", headers=_auth(author["token"]))
    assert r.status_code == 200
    assert client.get("/api/me/comments?type=bad",
                      headers=_auth(author["token"])).status_code == 400

    _S["post_id"] = pid
    _S["post_title"] = title


# --------------------------------------------------------------- 举报对象跳转
def test_report_target_jump(client):
    author = _author(client)
    visitor = _visitor(client)
    pid = _S["post_id"]
    title = _S["post_title"]

    r = client.post("/api/reports",
                    json={"target_type": "post", "target_id": pid, "reason": "举报跳转测试"},
                    headers=_auth(visitor["token"]))
    assert r.status_code in (200, 201), r.text

    r = client.get("/api/me/reports?page=1&page_size=20", headers=_auth(visitor["token"]))
    assert r.status_code == 200, r.text
    hit = next((x for x in r.json()["items"] if x["target_id"] == pid), None)
    assert hit is not None, r.text
    assert hit["target_available"] is True
    assert hit["target_url"] == f"post.html?id={pid}"
    assert hit["target_title"] == title
    assert hit["target_type"] in ("post", "posts")

    # 目标被逻辑删除后降级为纯文本（不可点击）
    r = client.delete(f"/api/posts/{pid}", headers=_auth(author["token"]))
    assert r.status_code == 200, r.text
    r = client.get("/api/me/reports?page=1&page_size=20", headers=_auth(visitor["token"]))
    hit = next((x for x in r.json()["items"] if x["target_id"] == pid), None)
    assert hit is not None
    assert hit["target_available"] is False
    assert hit["target_url"] == ""


# --------------------------------------------------------------- 头像上传
def test_avatar_upload(client):
    author = _author(client)
    png = _png_bytes()
    r = client.post("/api/me/avatar",
                    files={"file": ("avatar.png", png, "image/png")},
                    headers=_auth(author["token"]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["avatar"].startswith("/uploads/avatars/")
    assert body["size"] == len(png)

    # 已写回 users.avatar
    r = client.get("/api/me/profile", headers=_auth(author["token"]))
    assert r.json()["avatar"] == body["avatar"]

    # 落盘文件真实存在，测试结束后清理，避免留下测试图片
    disk = os.path.join(_BACKEND_DIR, "..", "static", body["avatar"].lstrip("/").replace("/", os.sep))
    disk = os.path.abspath(disk)
    assert os.path.isfile(disk)
    try:
        # 非法 MIME
        r = client.post("/api/me/avatar",
                        files={"file": ("a.txt", b"not an image", "text/plain")},
                        headers=_auth(author["token"]))
        assert r.status_code == 400, r.text
        # 空文件
        r = client.post("/api/me/avatar",
                        files={"file": ("a.png", b"", "image/png")},
                        headers=_auth(author["token"]))
        assert r.status_code == 400, r.text
        # 超过 2MB（MIME 合法但体积超限）
        big = b"\x89PNG\r\n\x1a\n" + b"0" * (2 * 1024 * 1024 + 16)
        r = client.post("/api/me/avatar",
                        files={"file": ("big.png", big, "image/png")},
                        headers=_auth(author["token"]))
        assert r.status_code == 400, r.text
        # 伪装成 png 的非图片内容
        r = client.post("/api/me/avatar",
                        files={"file": ("fake.png", b"not really a png", "image/png")},
                        headers=_auth(author["token"]))
        assert r.status_code == 400, r.text
    finally:
        if os.path.isfile(disk):
            os.remove(disk)


# --------------------------------------------------------------- 站内通知
def test_notifications(client):
    author = _author(client)
    visitor = _visitor(client)
    tag = uuid.uuid4().hex[:8]
    title = "通知目标帖-" + tag
    pid = _create_post(client, author, title)

    # 访客评论 -> 楼主收到通知
    r = client.post(f"/api/posts/{pid}/comments",
                    json={"content": "通知触发评论-" + tag},
                    headers=_auth(visitor["token"]))
    assert r.status_code in (200, 201), r.text

    r = client.get("/api/me/notifications?page=1&page_size=50", headers=_auth(author["token"]))
    assert r.status_code == 200, r.text
    body = r.json()
    hit = next((n for n in body["items"]
                if n["type"] == "comment" and n["link"] == f"post.html?id={pid}"), None)
    assert hit is not None, body
    assert hit["is_read"] is False
    assert hit["actor_id"] == visitor["uid"]
    assert "新评论" in hit["title"]
    assert tag in hit["content"]

    # 未读数
    r = client.get("/api/me/notifications/unread-count", headers=_auth(author["token"]))
    assert r.status_code == 200
    assert r.json()["total"] >= 1

    # 越权：访客不能把楼主的通知标为已读
    assert client.post(f"/api/me/notifications/{hit['id']}/read",
                       headers=_auth(visitor["token"])).status_code == 404

    # 本人单条已读，且幂等
    assert client.post(f"/api/me/notifications/{hit['id']}/read",
                       headers=_auth(author["token"])).status_code == 200
    assert client.post(f"/api/me/notifications/{hit['id']}/read",
                       headers=_auth(author["token"])).status_code == 200

    # 过滤：只读未读、按类型
    r = client.get("/api/me/notifications?unread_only=1&page_size=50", headers=_auth(author["token"]))
    assert r.status_code == 200
    assert all(not n["is_read"] for n in r.json()["items"])
    r = client.get("/api/me/notifications?type=like&page_size=50", headers=_auth(author["token"]))
    assert r.status_code == 200
    assert all(n["type"] == "like" for n in r.json()["items"])
    assert client.get("/api/me/notifications?type=bad",
                      headers=_auth(author["token"])).status_code == 400

    # 关注通知
    r = client.post(f"/api/users/{visitor['uid']}/follow", headers=_auth(author["token"]))
    assert r.status_code == 200, r.text
    r = client.get("/api/me/notifications?type=follow&page_size=20",
                   headers=_auth(visitor["token"]))
    assert r.status_code == 200
    assert any(n["link"] == f"user_page.html?id={author['uid']}" for n in r.json()["items"])

    # 全部已读
    r = client.post("/api/me/notifications/read-all", headers=_auth(author["token"]))
    assert r.status_code == 200
    assert r.json()["read"] >= 0
    r = client.get("/api/me/notifications/unread-count", headers=_auth(author["token"]))
    assert r.json()["total"] == 0
