# -*- coding: utf-8 -*-
"""管理端第五批：待办总览 / 举报处置增强 / 用户详情与信用分调整（临时测试库）

覆盖：
- GET  /api/admin/stats                    待办总览 todo 字段齐全且为整数
- POST /api/admin/reports/{id}/resolve     处置备注落库 + 审计留痕 + 重复处置 400 + 不存在 404
- POST /api/admin/reports/batch_resolve    批量处置（含部分已处理跳过）
- GET  /api/admin/users/{id}/detail        用户详情（counts / 最近违规 / 最近信用分日志）
- POST /api/admin/users/{id}/credit        信用分调整（0 值 400、越界 400、正常调整落库并写审计）
- 非管理员 / 未登录访问管理接口返回 403 / 401

运行：python -m pytest tests/test_admin_batch5_api.py -v
"""
import os
import sys
import tempfile
import uuid

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="hupu_admin_b5_")
os.environ["HUPU_DB_PATH"] = os.path.join(_TMP_DIR, "admin_b5.db")

_BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from db import init_db, db_cursor  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main as app_main  # noqa: E402

init_db()

_PWD = "adminb5123"
_S = {"admin_token": None, "user_token": None, "uid": None}

# 被测用户的初始信用分（db 默认值），用于校验调整前后
_INIT_CREDIT = 100


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app_main.app) as c:
        _ensure(c)
        yield c


def _auth(token):
    return {"Authorization": "Bearer " + token}


def _login(c, username, password):
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _register(c, prefix):
    username = prefix + uuid.uuid4().hex[:8]
    r = c.post("/api/auth/register", json={"username": username, "password": _PWD})
    assert r.status_code in (200, 201), r.text
    d = r.json()
    return d["token"], d["user"]["id"], username


def _ensure(c):
    if _S["admin_token"]:
        return
    _S["admin_token"] = _login(c, "admin", "admin123")
    _S["user_token"], _S["uid"], _ = _register(c, "b5_user_")


def _make_report(uid, target_id=999901, reason="测试举报", status="pending"):
    """直接落一条举报记录，避免依赖前端举报链路"""
    with db_cursor() as cur:
        cur.execute(
            "INSERT INTO reports (user_id, target_type, target_id, reason, status) VALUES (?,?,?,?,?)",
            (uid, "posts", target_id, reason, status),
        )
        return cur.lastrowid


def _report_row(rid):
    with db_cursor() as cur:
        cur.execute("SELECT * FROM reports WHERE id=?", (rid,))
        row = cur.fetchone()
    return dict(row) if row else None


def _audit_count(target_id, action="report_resolve"):
    with db_cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action=? AND target_id=?",
            (action, target_id),
        )
        return cur.fetchone()["n"]


def _user_credit(uid):
    with db_cursor() as cur:
        cur.execute("SELECT credit_score FROM users WHERE id=?", (uid,))
        row = cur.fetchone()
    return row["credit_score"] if row else None


# ------------------------------------------------------------ 待办总览
def test_stats_todo_requires_admin(client):
    assert client.get("/api/admin/stats").status_code == 401
    r = client.get("/api/admin/stats", headers=_auth(_S["user_token"]))
    assert r.status_code == 403


def test_stats_todo_fields(client):
    r = client.get("/api/admin/stats", headers=_auth(_S["admin_token"]))
    assert r.status_code == 200, r.text
    d = r.json()
    assert "todo" in d, "stats 缺少 todo 待办字段"
    todo = d["todo"]
    for k in ("pending_reviews", "pending_reports", "pending_appeals", "pending_videos", "total"):
        assert k in todo, "todo 缺少 %s" % k
        assert isinstance(todo[k], int) and todo[k] >= 0, "%s 应为非负整数" % k
    assert todo["total"] == (
        todo["pending_reviews"] + todo["pending_reports"]
        + todo["pending_appeals"] + todo["pending_videos"]
    )


# ------------------------------------------------------------ 举报处置增强
def test_report_resolve_with_note(client):
    rid = _make_report(_S["uid"])
    before_audit = _audit_count(rid)
    r = client.post(
        "/api/admin/reports/%d/resolve" % rid,
        json={"note": "已核实，内容无问题"},
        headers=_auth(_S["admin_token"]),
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True

    row = _report_row(rid)
    assert row["status"] == "resolved"
    assert row["handled_note"] == "已核实，内容无问题"
    assert row["handled_by"] == 1
    assert row["handled_at"]
    assert _audit_count(rid) == before_audit + 1, "处置未写审计日志"

    # 举报人应收到处置通知
    with db_cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE user_id=? AND type='report_result'",
            (_S["uid"],),
        )
        assert cur.fetchone()["n"] >= 1


def test_report_resolve_repeat_400(client):
    rid = _make_report(_S["uid"], target_id=999902)
    assert client.post(
        "/api/admin/reports/%d/resolve" % rid, json={}, headers=_auth(_S["admin_token"])
    ).status_code == 200
    r = client.post(
        "/api/admin/reports/%d/resolve" % rid, json={}, headers=_auth(_S["admin_token"])
    )
    assert r.status_code == 400
    assert "已处理" in r.json()["detail"]


def test_report_resolve_missing_404(client):
    r = client.post(
        "/api/admin/reports/987654321/resolve", json={}, headers=_auth(_S["admin_token"])
    )
    assert r.status_code == 404


def test_report_resolve_requires_admin(client):
    rid = _make_report(_S["uid"], target_id=999903)
    r = client.post("/api/admin/reports/%d/resolve" % rid, json={}, headers=_auth(_S["user_token"]))
    assert r.status_code == 403
    assert client.post("/api/admin/reports/%d/resolve" % rid, json={}).status_code == 401


def test_report_batch_resolve(client):
    rid1 = _make_report(_S["uid"], target_id=999904)
    rid2 = _make_report(_S["uid"], target_id=999905)
    rid3 = _make_report(_S["uid"], target_id=999906, status="resolved")

    r = client.post(
        "/api/admin/reports/batch_resolve",
        json={"report_ids": [rid1, rid2, rid3, rid2], "note": "批量核实无异常"},
        headers=_auth(_S["admin_token"]),
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["requested"] == 3, "重复 ID 应去重"
    assert d["processed"] == 2
    assert d["skipped"] == 1
    assert _report_row(rid1)["handled_note"] == "批量核实无异常"
    assert _report_row(rid2)["status"] == "resolved"
    assert _report_row(rid2)["handled_note"] == "批量核实无异常"

    # 全部已处理时再批量处置，应全部跳过
    r2 = client.post(
        "/api/admin/reports/batch_resolve",
        json={"report_ids": [rid1, rid2]},
        headers=_auth(_S["admin_token"]),
    )
    assert r2.status_code == 200
    assert r2.json()["processed"] == 0
    assert r2.json()["skipped"] == 2


def test_report_batch_resolve_invalid(client):
    r = client.post(
        "/api/admin/reports/batch_resolve",
        json={"report_ids": []},
        headers=_auth(_S["admin_token"]),
    )
    assert r.status_code in (400, 422)
    r = client.post(
        "/api/admin/reports/batch_resolve",
        json={"report_ids": list(range(1, 60))},
        headers=_auth(_S["admin_token"]),
    )
    assert r.status_code in (400, 422)
    r = client.post(
        "/api/admin/reports/batch_resolve",
        json={"report_ids": [1]},
        headers=_auth(_S["user_token"]),
    )
    assert r.status_code == 403


# ------------------------------------------------------------ 用户详情
def test_user_detail(client):
    r = client.get("/api/admin/users/%d/detail" % _S["uid"], headers=_auth(_S["admin_token"]))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["user"]["id"] == _S["uid"]
    assert "phone" in d["user"] and "credit_score" in d["user"]
    assert "phone_masked" in d["user"], "详情应返回脱敏手机号"
    assert d["user"]["violation_count"] == d["counts"]["violations"], "详情违规次数应与工单统计一致"
    for k in ("posts", "comments", "video_comments", "danmaku",
              "violations", "reports_made", "unread_notifications"):
        assert k in d["counts"], "详情 counts 缺少 %s" % k
    assert isinstance(d["recent_violations"], list)
    assert isinstance(d["recent_credit_logs"], list)


def test_user_detail_missing_404(client):
    assert client.get(
        "/api/admin/users/987654321/detail", headers=_auth(_S["admin_token"])
    ).status_code == 404


def test_user_detail_requires_admin(client):
    assert client.get(
        "/api/admin/users/%d/detail" % _S["uid"], headers=_auth(_S["user_token"])
    ).status_code == 403
    assert client.get("/api/admin/users/%d/detail" % _S["uid"]).status_code == 401


# ------------------------------------------------------------ 信用分调整
def test_credit_adjust_zero_rejected(client):
    r = client.post(
        "/api/admin/users/%d/credit" % _S["uid"],
        json={"delta": 0, "reason": "无效调整"},
        headers=_auth(_S["admin_token"]),
    )
    assert r.status_code == 400


def test_credit_adjust_out_of_range_rejected(client):
    for bad in (-101, 101):
        r = client.post(
            "/api/admin/users/%d/credit" % _S["uid"],
            json={"delta": bad, "reason": "越界"},
            headers=_auth(_S["admin_token"]),
        )
        assert r.status_code == 400, bad


def test_credit_adjust_requires_reason(client):
    r = client.post(
        "/api/admin/users/%d/credit" % _S["uid"],
        json={"delta": 5},
        headers=_auth(_S["admin_token"]),
    )
    assert r.status_code in (400, 422)


def test_credit_adjust_success(client):
    before = _user_credit(_S["uid"])
    with db_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM credit_log WHERE user_id=?", (_S["uid"],))
        logs_before = cur.fetchone()["n"]
        cur.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action='credit_adjust' AND target_id=?",
            (_S["uid"],),
        )
        audit_before = cur.fetchone()["n"]

    r = client.post(
        "/api/admin/users/%d/credit" % _S["uid"],
        json={"delta": -7, "reason": "人工核查扣分"},
        headers=_auth(_S["admin_token"]),
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["before"] == before
    assert d["after"] == max(0, min(100, before - 7))
    assert d["delta"] == -7
    assert _user_credit(_S["uid"]) == d["after"]

    with db_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM credit_log WHERE user_id=?", (_S["uid"],))
        assert cur.fetchone()["n"] == logs_before + 1
        cur.execute("SELECT delta, reason FROM credit_log WHERE user_id=? ORDER BY id DESC LIMIT 1", (_S["uid"],))
        last = cur.fetchone()
        assert last["delta"] == -7
        assert last["reason"] == "人工核查扣分"
        cur.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action='credit_adjust' AND target_id=?",
            (_S["uid"],),
        )
        assert cur.fetchone()["n"] == audit_before + 1


def test_credit_adjust_requires_admin(client):
    r = client.post(
        "/api/admin/users/%d/credit" % _S["uid"],
        json={"delta": 3, "reason": "越权"},
        headers=_auth(_S["user_token"]),
    )
    assert r.status_code == 403
    assert client.post(
        "/api/admin/users/%d/credit" % _S["uid"], json={"delta": 3, "reason": "未登录"}
    ).status_code == 401
