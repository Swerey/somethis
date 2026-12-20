# -*- coding: utf-8 -*-
"""个人中心第三批：手机号绑定 / 更换闭环测试（临时测试库，不污染 data/hupu.db）

覆盖：
- PUT  /api/me/phone          绑定 / 更换手机号（格式、密码、唯一性、审计）
- GET  /api/me/profile        手机号脱敏返回（phone_masked / phone_bound，不含明文）
- static/profile.html         前端入口与 savePhone 调用契约

运行：python -m pytest tests/test_profile_batch3_phone.py -v
"""
import os
import sys
import tempfile
import uuid

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="hupu_phone_")
os.environ["HUPU_DB_PATH"] = os.path.join(_TMP_DIR, "phone.db")

_BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from db import init_db, db_cursor  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main as app_main  # noqa: E402

init_db()

_S = {"token": None, "uid": None, "pwd": "phone123", "other_uid": None}
_PROJECT_DIR = os.path.dirname(_BACKEND_DIR)


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app_main.app) as c:
        _ensure(c)
        yield c


def _auth(token=None):
    return {"Authorization": "Bearer " + (token or _S["token"])}


def _register(c, prefix, phone=""):
    username = prefix + uuid.uuid4().hex[:8]
    r = c.post("/api/auth/register", json={"username": username, "password": _S["pwd"], "phone": phone})
    assert r.status_code in (200, 201), r.text
    d = r.json()
    return d["token"], d["user"]["id"]


def _ensure(c):
    if _S["token"]:
        return
    _S["token"], _S["uid"] = _register(c, "phone_user_")


def _uniq_phone():
    """生成不冲突的 11 位手机号（139 + 8 位随机数字）"""
    return "139" + uuid.uuid4().int.__str__()[:8].ljust(8, "0")


def _db_phone(uid):
    with db_cursor() as cur:
        cur.execute("SELECT phone FROM users WHERE id=?", (uid,))
        row = cur.fetchone()
    return (row["phone"] if row else "") or ""


def _audit_rows(uid, action="phone_update"):
    with db_cursor() as cur:
        cur.execute("SELECT action, detail FROM audit_log WHERE operator_id=? AND action=?", (uid, action))
        return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------- 鉴权
def test_phone_requires_login(client):
    r = client.put("/api/me/phone", json={"phone": _uniq_phone(), "password": "x"})
    assert r.status_code == 401


# ---------------------------------------------------------------- 校验分支
def test_phone_invalid_format(client):
    for bad in ("12345", "12812345678", "1381234567a", "138123456789", ""):
        r = client.put("/api/me/phone", json={"phone": bad, "password": _S["pwd"]}, headers=_auth())
        assert r.status_code == 400, bad
        assert "手机号格式" in r.json()["detail"]


def test_phone_wrong_password(client):
    r = client.put("/api/me/phone", json={"phone": _uniq_phone(), "password": "wrong-pwd"}, headers=_auth())
    assert r.status_code == 400
    assert "密码" in r.json()["detail"]


# ---------------------------------------------------------------- 绑定 / 更换
def test_phone_bind_success(client):
    _ensure(client)
    phone = _uniq_phone()
    r = client.put("/api/me/phone", json={"phone": phone, "password": _S["pwd"]}, headers=_auth())
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert "绑定" in d["message"]
    assert d["phone_masked"] == phone[:3] + "****" + phone[-4:]
    # 落库明文、审计留痕（审计里只存脱敏）
    assert _db_phone(_S["uid"]) == phone
    rows = _audit_rows(_S["uid"])
    assert rows, "缺少 phone_update 审计"
    assert phone not in rows[-1]["detail"]
    assert "****" in rows[-1]["detail"]


def test_phone_duplicate_conflict(client):
    _ensure(client)
    phone = _db_phone(_S["uid"])
    assert phone, "前置绑定用例未通过"
    other_token, other_uid = _register(client, "phone_other_")
    _S["other_uid"] = other_uid
    r = client.put("/api/me/phone", json={"phone": phone, "password": _S["pwd"]}, headers=_auth(other_token))
    assert r.status_code == 400
    assert "已被其他账号绑定" in r.json()["detail"]
    assert _db_phone(other_uid) == ""


def test_phone_change_success(client):
    _ensure(client)
    old = _db_phone(_S["uid"])
    new = _uniq_phone()
    r = client.put("/api/me/phone", json={"phone": new, "password": _S["pwd"]}, headers=_auth())
    assert r.status_code == 200, r.text
    assert "更换" in r.json()["message"]
    assert _db_phone(_S["uid"]) == new
    assert old != new
    rows = _audit_rows(_S["uid"])
    assert len(rows) >= 2


# ---------------------------------------------------------------- 资料接口脱敏
def test_profile_phone_masked_only(client):
    _ensure(client)
    r = client.get("/api/me/profile", headers=_auth())
    assert r.status_code == 200
    d = r.json()
    raw = _db_phone(_S["uid"])
    assert "phone" not in d, "资料接口不得返回手机号明文"
    assert d["phone_bound"] is True
    assert d["phone_masked"] == raw[:3] + "****" + raw[-4:]
    assert raw not in str(d)


# ---------------------------------------------------------------- 前端入口契约
def test_frontend_phone_entry(client):
    html = open(os.path.join(_PROJECT_DIR, "static", "profile.html"), encoding="utf-8").read()
    assert 'id="pfPhone"' in html
    assert 'id="pfPhoneInput"' in html
    assert 'id="pfPhonePwd"' in html
    assert "savePhone()" in html
    assert "async function savePhone" in html
    assert "/api/me/phone" in html
    assert "phone_masked" in html
