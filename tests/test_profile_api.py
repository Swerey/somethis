# -*- coding: utf-8 -*-
"""个人中心接口回归测试（临时测试库，不污染 data/hupu.db）

覆盖 backend/routers/profile.py 的 8 个接口：
- GET  /api/me/profile            资料与统计
- PUT  /api/me/profile            昵称/头像修改（含校验失败分支）
- POST /api/me/password           改密（含原密码错误分支、改回）
- GET  /api/me/posts|videos|likes 我的内容
- GET  /api/me/following|followers 关注关系
- GET  /api/me/reports            我的举报

运行：python -m pytest tests/test_profile_api.py -v
"""
import os
import sys
import tempfile
import uuid

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="hupu_profile_")
os.environ["HUPU_DB_PATH"] = os.path.join(_TMP_DIR, "profile.db")

_BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from db import init_db  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main as app_main  # noqa: E402

init_db()

_S = {"token": None, "pwd": "prof123", "post_id": None, "uid": None}


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app_main.app) as c:
        _ensure(c)
        yield c


def _auth(token=None):
    return {"Authorization": "Bearer " + (token or _S["token"])}


def _register_login(c):
    name = "prof_user_" + uuid.uuid4().hex[:8]
    r = c.post("/api/auth/register", json={"username": name, "password": _S["pwd"], "nickname": "资料用户"})
    assert r.status_code in (200, 201), r.text
    payload = r.json()
    token = payload["token"]
    uid = (payload.get("user") or {}).get("id")
    if uid is None:
        me = c.get("/api/auth/me", headers=_auth(token))
        uid = me.json()["user"]["id"]
    return token, uid


def _ensure(c):
    if _S["token"]:
        return
    _S["token"], _S["uid"] = _register_login(c)


def test_requires_login(client):
    assert client.get("/api/me/profile").status_code == 401


def test_get_profile(client):
    r = client.get("/api/me/profile", headers=_auth())
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["id"] == _S["uid"]
    assert "password_hash" not in d
    assert set(["post_count", "video_count", "like_count", "following_count", "follower_count"]).issubset(d["stats"].keys())


def test_update_profile(client):
    r = client.put("/api/me/profile", headers=_auth(), json={"nickname": "资料用户改", "avatar": "/uploads/rule_tech_1.jpg"})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["nickname"] == "资料用户改"
    # 空昵称
    r = client.put("/api/me/profile", headers=_auth(), json={"nickname": "   "})
    assert r.status_code == 400
    # 超长昵称
    r = client.put("/api/me/profile", headers=_auth(), json={"nickname": "长" * 30})
    assert r.status_code == 400
    # 非法头像协议
    r = client.put("/api/me/profile", headers=_auth(), json={"avatar": "javascript:alert(1)"})
    assert r.status_code == 400
    # 空请求体
    r = client.put("/api/me/profile", headers=_auth(), json={})
    assert r.status_code == 400


def test_change_password(client):
    # 原密码错误
    r = client.post("/api/me/password", headers=_auth(), json={"old_password": "wrong_pwd", "new_password": "newprof456"})
    assert r.status_code == 400
    # 新密码过短
    r = client.post("/api/me/password", headers=_auth(), json={"old_password": _S["pwd"], "new_password": "123"})
    assert r.status_code == 400
    # 正常改密
    r = client.post("/api/me/password", headers=_auth(), json={"old_password": _S["pwd"], "new_password": "newprof456"})
    assert r.status_code == 200, r.text
    name_resp = client.get("/api/auth/me", headers=_auth())
    username = name_resp.json()["user"]["username"]
    assert client.post("/api/auth/login", json={"username": username, "password": "newprof456"}).status_code == 200
    # 新密码与原密码相同
    r = client.post("/api/me/password", headers=_auth(), json={"old_password": "newprof456", "new_password": "newprof456"})
    assert r.status_code == 400
    # 改回原密码，避免影响其它用例
    r = client.post("/api/me/password", headers=_auth(), json={"old_password": "newprof456", "new_password": _S["pwd"]})
    assert r.status_code == 200, r.text


def test_my_content(client):
    r = client.post("/api/posts", headers=_auth(), json={"title": "个人中心测试帖", "content": "用于验证我的帖子列表", "category": "闲聊"})
    assert r.status_code in (200, 201), r.text
    body = r.json()
    _S["post_id"] = body.get("id") or (body.get("post") or {}).get("id")

    r = client.get("/api/me/posts?page=1&page_size=10", headers=_auth())
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["total"] >= 1
    assert any(i["title"] == "个人中心测试帖" for i in d["items"])
    assert "status" in d["items"][0]

    for path in ("/api/me/videos", "/api/me/likes"):
        r = client.get(path + "?page=1&page_size=10", headers=_auth())
        assert r.status_code == 200, r.text
        assert "total" in r.json() and "items" in r.json()


def test_my_reports(client):
    if not _S["post_id"]:
        pytest.skip("依赖发帖用例")
    r = client.post("/api/reports", headers=_auth(), json={"target_type": "post", "target_id": _S["post_id"], "reason": "个人中心举报测试"})
    assert r.status_code in (200, 201), r.text
    r = client.get("/api/me/reports?page=1&page_size=10", headers=_auth())
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["total"] >= 1
    assert any(i["reason"] == "个人中心举报测试" for i in d["items"])


def test_following_and_followers(client):
    admin_id = 1
    r = client.post(f"/api/users/{admin_id}/follow", headers=_auth())
    assert r.status_code == 200, r.text
    r = client.get("/api/me/following?page=1&page_size=10", headers=_auth())
    assert r.status_code == 200, r.text
    assert r.json()["total"] >= 1
    assert any(i["id"] == admin_id for i in r.json()["items"])

    admin_token = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).json()["token"]
    r = client.get("/api/me/followers?page=1&page_size=10", headers=_auth(admin_token))
    assert r.status_code == 200, r.text
    assert any(i["id"] == _S["uid"] for i in r.json()["items"])
