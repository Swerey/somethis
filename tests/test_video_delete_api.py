# -*- coding: utf-8 -*-
"""视频删除接口回归测试（临时测试库，不污染 data/hupu.db）

覆盖第三批新增接口与联动：DELETE /api/videos/{video_id}
- 未登录 401
- 目标不存在 404
- 非作者 403
- 作者删除成功：状态置 deleted、详情 404、我的视频列表不含、统计 video_count 减 1
- 重复删除 404（幂等提示）
- 管理员代删成功

运行：python -m pytest tests/test_video_delete_api.py -v
"""
import os
import sys
import tempfile
import uuid

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="hupu_videodel_")
os.environ.setdefault("HUPU_DB_PATH", os.path.join(_TMP_DIR, "videodel.db"))

_BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from db import init_db, db_cursor  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main as app_main  # noqa: E402
import search_index  # noqa: E402

init_db()
search_index.ensure_schema()

_S = {"pwd": "vd123456", "a": {}, "b": {}, "admin": {}, "v_a1": None, "v_a2": None, "v_b": None}


def _auth(token):
    return {"Authorization": "Bearer " + token}


def _register(c, prefix):
    name = prefix + uuid.uuid4().hex[:8]
    r = c.post("/api/auth/register", json={"username": name, "password": _S["pwd"], "nickname": prefix})
    assert r.status_code in (200, 201), r.text
    payload = r.json()
    token = payload["token"]
    uid = (payload.get("user") or {}).get("id")
    if uid is None:
        uid = c.get("/api/auth/me", headers=_auth(token)).json()["user"]["id"]
    return {"token": token, "id": uid, "username": name}


def _make_video(uid, title, status="approved"):
    with db_cursor() as cur:
        cur.execute(
            "INSERT INTO videos (user_id, title, description, status, category) VALUES (?,?,?,?,?)",
            (uid, title, "删除用例简介", status, "闲聊"),
        )
        return cur.lastrowid


def _stats_video_count(c, token):
    r = c.get("/api/me/profile", headers=_auth(token))
    assert r.status_code == 200, r.text
    data = r.json()
    node = data.get("stats") or data.get("stat") or data
    return (node or {}).get("video_count")


@pytest.fixture(scope="module")
def client():
    init_db()
    search_index.ensure_schema()
    with TestClient(app_main.app) as c:
        if not _S["a"]:
            _S["a"] = _register(c, "vda_")
            _S["b"] = _register(c, "vdb_")
            _S["admin"] = _register(c, "vdadm_")
            with db_cursor() as cur:
                cur.execute("UPDATE users SET role='admin' WHERE id=?", (_S["admin"]["id"],))
            _S["v_a1"] = _make_video(_S["a"]["id"], "作者A待删视频")
            _S["v_a2"] = _make_video(_S["a"]["id"], "作者A保留视频", status="offline")
            _S["v_b"] = _make_video(_S["b"]["id"], "作者B视频")
        yield c


def test_delete_requires_login(client):
    r = client.delete("/api/videos/%d" % _S["v_a1"])
    assert r.status_code == 401, r.text


def test_delete_not_found(client):
    r = client.delete("/api/videos/99999999", headers=_auth(_S["a"]["token"]))
    assert r.status_code == 404, r.text


def test_delete_forbidden_for_non_author(client):
    r = client.delete("/api/videos/%d" % _S["v_a1"], headers=_auth(_S["b"]["token"]))
    assert r.status_code == 403, r.text
    d = client.get("/api/videos/%d" % _S["v_a1"], headers=_auth(_S["a"]["token"]))
    assert d.status_code == 200, d.text


def test_author_delete_success_and_effects(client):
    before = _stats_video_count(client, _S["a"]["token"])
    r = client.delete("/api/videos/%d" % _S["v_a1"], headers=_auth(_S["a"]["token"]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("ok") is True
    assert body.get("video_id") == _S["v_a1"]
    assert body.get("status") == "deleted"

    # 详情对作者本人也按不存在处理
    d = client.get("/api/videos/%d" % _S["v_a1"], headers=_auth(_S["a"]["token"]))
    assert d.status_code == 404, d.text

    # 我的视频列表不含已删除
    lst = client.get("/api/me/videos?page=1&page_size=50", headers=_auth(_S["a"]["token"]))
    assert lst.status_code == 200, lst.text
    ids = [v["id"] for v in lst.json()["items"]]
    assert _S["v_a1"] not in ids
    assert _S["v_a2"] in ids

    # 统计随之减少
    after = _stats_video_count(client, _S["a"]["token"])
    assert after == (before or 0) - 1

    # 库内状态落为 deleted，磁盘文件未物理删除
    with db_cursor() as cur:
        row = cur.execute("SELECT status FROM videos WHERE id=?", (_S["v_a1"],)).fetchone()
    assert row["status"] == "deleted"


def test_delete_twice_returns_404(client):
    r = client.delete("/api/videos/%d" % _S["v_a1"], headers=_auth(_S["a"]["token"]))
    assert r.status_code == 404, r.text


def test_admin_can_delete_others_video(client):
    r = client.delete("/api/videos/%d" % _S["v_b"], headers=_auth(_S["admin"]["token"]))
    assert r.status_code == 200, r.text
    assert r.json().get("status") == "deleted"
