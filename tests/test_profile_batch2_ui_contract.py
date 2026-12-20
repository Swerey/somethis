# -*- coding: utf-8 -*-
"""个人中心第二批「前端消费契约」回归测试（临时测试库，不污染 data/hupu.db）

本文件锁定第二批四项功能的前后端契约，防止只改后端或只改前端导致口径漂移：
- 我的评论：type 过滤（post/video/非法 400）、target_url / target_page 与静态页面文件一致
- 举报对象跳转：target_url 指向的页面文件真实存在，target_available 与 target_url 同步
- 头像上传：上传后 avatar URL 可被静态挂载直接取回（200）
- 站内通知：列表 unread 与 unread-count.total 一致（导航未读角标数据源）
- 前端入口：profile.html 含评论筛选与通知锚点，ui.js 含通知入口与未读角标

运行：python -m pytest tests/test_profile_batch2_ui_contract.py -v
"""
import io
import os
import sys
import tempfile
import uuid

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="hupu_profile2ui_")
os.environ.setdefault("HUPU_DB_PATH", os.path.join(_TMP_DIR, "profile2ui.db"))

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BACKEND_DIR = os.path.join(_ROOT, "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from db import init_db  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main as app_main  # noqa: E402
import audit.pipeline as audit_pipeline  # noqa: E402
import routers.posts as posts_mod  # noqa: E402
import routers.videos as videos_mod  # noqa: E402

init_db()

STATIC_DIR = os.path.join(_ROOT, "static")
PWD = "p2uipass123"
_S = {}


def _auth(token):
    return {"Authorization": "Bearer " + token}


def _png_bytes(size=24):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (size, size), (30, 140, 90)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(scope="module", autouse=True)
def _audit_pass_through():
    """测试库无机审服务，审核管线 fail-closed 会把内容置为待审，这里放行以验证评论链路。"""
    pairs = [
        (posts_mod, "audit_post", "audit_text"),
        (videos_mod, "audit_post", "audit_text"),
    ]
    backup = []
    for mod, *names in pairs:
        for n in names:
            if hasattr(mod, n):
                backup.append((mod, n, getattr(mod, n)))
                setattr(mod, n, lambda *_a, **_k: audit_pipeline._base_result())
    yield
    for mod, n, orig in backup:
        setattr(mod, n, orig)


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app_main.app) as c:
        yield c


def _register(c, nickname):
    name = "p2ui_" + uuid.uuid4().hex[:8]
    r = c.post("/api/auth/register", json={"username": name, "password": PWD, "nickname": nickname})
    assert r.status_code in (200, 201), r.text
    data = r.json()
    token = data["token"]
    uid = (data.get("user") or {}).get("id")
    if uid is None:
        uid = c.get("/api/auth/me", headers=_auth(token)).json()["user"]["id"]
    return {"token": token, "uid": int(uid), "username": name}


def _me(c):
    if not _S.get("me"):
        _S["me"] = _register(c, "契约主体")
    return _S["me"]


def _other(c):
    if not _S.get("other"):
        _S["other"] = _register(c, "契约他人")
    return _S["other"]


def _create_post(c, who, title="契约测试帖"):
    r = c.post("/api/posts", json={"title": title, "content": "前端契约测试正文", "category": "闲聊"},
               headers=_auth(who["token"]))
    assert r.status_code in (200, 201), r.text
    body = r.json()
    pid = (body.get("post") or {}).get("id") or body.get("id")
    assert pid, body
    return int(pid)


def _create_video(c, who, title="契约测试视频"):
    """视频线上只提供 multipart 上传，上传后为待审；这里上传后置为已通过以便评论链路可见。"""
    from db import db_cursor
    from models import STATUS_VIDEO_APPROVED
    payload = b"\x00\x00\x00\x18ftypmp42" + b"0" * 64
    r = c.post("/api/videos/upload",
               data={"title": title, "description": "前端契约测试视频简介", "category": "游戏"},
               files={"file": ("c.mp4", payload, "video/mp4")},
               headers=_auth(who["token"]))
    assert r.status_code in (200, 201), r.text
    body = r.json()
    vid = int((body.get("video") or {}).get("id") or body.get("id"))
    with db_cursor() as cur:
        cur.execute("UPDATE videos SET status=? WHERE id=?", (STATUS_VIDEO_APPROVED, vid))
    return vid


# ------------------------------------------------ 我的评论：type 过滤与跳转目标
def test_my_comments_type_filter_contract(client):
    me, other = _me(client), _other(client)
    pid = _create_post(client, other, "契约-帖子评论目标")
    vid = _create_video(client, other, "契约-视频评论目标")

    r = client.post(f"/api/posts/{pid}/comments", json={"content": "帖子侧评论"}, headers=_auth(me["token"]))
    assert r.status_code in (200, 201), r.text
    r = client.post(f"/api/videos/{vid}/comments", json={"content": "视频侧评论"}, headers=_auth(me["token"]))
    assert r.status_code in (200, 201), r.text

    all_res = client.get("/api/me/comments?page=1&page_size=50", headers=_auth(me["token"]))
    assert all_res.status_code == 200, all_res.text
    items = all_res.json()["items"]
    sources = {i["source"] for i in items}
    assert {"post", "video"} <= sources, sources

    for t, expect in (("post", "post"), ("video", "video")):
        res = client.get(f"/api/me/comments?type={t}&page=1&page_size=50", headers=_auth(me["token"]))
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["items"], body
        assert all(i["source"] == expect for i in body["items"]), body["items"]
        assert body["total"] >= 1

    bad = client.get("/api/me/comments?type=danmaku", headers=_auth(me["token"]))
    assert bad.status_code == 400, bad.text

    # 每条评论的跳转地址必须能在 static 下找到对应页面，且与 target_page 对应
    page_of = {"post": "post.html", "video": "video.html"}
    for i in items:
        assert i["target_available"] is True, i
        assert i["target_title"], i
        url = i["target_url"]
        assert url == f"{page_of[i['source']]}?id={i['target_id']}", (i["source"], url)
        assert i["target_page"] == i["source"], i
        assert os.path.isfile(os.path.join(STATIC_DIR, page_of[i["source"]])), page_of[i["source"]]


# ------------------------------------------------ 举报对象跳转：页面文件真实存在
def test_report_target_jump_contract(client):
    me, other = _me(client), _other(client)
    pid = _create_post(client, other, "契约-举报目标帖")
    vid = _create_video(client, other, "契约-举报目标视频")

    r = client.post("/api/reports", json={"target_type": "posts", "target_id": pid, "reason": "契约测试-帖子"},
                    headers=_auth(me["token"]))
    assert r.status_code in (200, 201), r.text
    r = client.post("/api/reports", json={"target_type": "videos", "target_id": vid, "reason": "契约测试-视频"},
                    headers=_auth(me["token"]))
    assert r.status_code in (200, 201), r.text

    res = client.get("/api/me/reports?page=1&page_size=50", headers=_auth(me["token"]))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total"] >= 2, body

    page_by_type = {"posts": "post.html", "videos": "video.html", "comments": "post.html",
                    "video_comments": "video.html", "danmaku": "video.html", "live_messages": "live_room.html"}
    checked = 0
    for item in body["items"]:
        ttype = item.get("target_type")
        if ttype not in page_by_type:
            continue
        if item.get("target_available"):
            url = item.get("target_url") or ""
            assert url.startswith(page_by_type[ttype] + "?id="), (ttype, url)
            page = url.split("?")[0]
            assert os.path.isfile(os.path.join(STATIC_DIR, page)), page
            assert item.get("target_title"), item
            checked += 1
        else:
            assert (item.get("target_url") or "") == "", item
    assert checked >= 2, body["items"]

    # 非法举报类型在提交处即被拒绝（422）
    bad = client.post("/api/reports", json={"target_type": "users", "target_id": 1, "reason": "x"},
                      headers=_auth(me["token"]))
    assert bad.status_code == 422, bad.text


# ------------------------------------------------ 头像上传：URL 可被静态挂载取回
def test_avatar_upload_static_contract(client):
    me = _me(client)
    r = client.post("/api/me/avatar",
                    files={"file": ("c.png", _png_bytes(), "image/png")},
                    headers=_auth(me["token"]))
    assert r.status_code in (200, 201), r.text
    avatar = r.json()["avatar"]
    assert avatar.startswith("/uploads/avatars/"), avatar

    got = client.get(avatar)
    assert got.status_code == 200, (avatar, got.status_code)
    assert len(got.content) > 0

    prof = client.get("/api/me/profile", headers=_auth(me["token"]))
    assert prof.status_code == 200
    assert prof.json()["avatar"] == avatar

    # 非图片 MIME 必须拒绝
    bad = client.post("/api/me/avatar",
                      files={"file": ("x.txt", b"hello world", "text/plain")},
                      headers=_auth(me["token"]))
    assert bad.status_code == 400, bad.text


# ------------------------------------------------ 站内通知：列表 unread 与 unread-count 一致
def test_notification_badge_contract(client):
    me, other = _me(client), _other(client)
    pid = _create_post(client, other, "契约-通知触发帖")
    r = client.post(f"/api/posts/{pid}/comments", json={"content": "触发作者通知"}, headers=_auth(other["token"]))
    assert r.status_code in (200, 201), r.text
    # other 自评自帖不产生通知；由 me 评论 other 的帖子产生通知给 other
    r = client.post(f"/api/posts/{pid}/comments", json={"content": "契约通知正文"}, headers=_auth(me["token"]))
    assert r.status_code in (200, 201), r.text

    lst = client.get("/api/me/notifications?page=1&page_size=50", headers=_auth(other["token"]))
    assert lst.status_code == 200, lst.text
    body = lst.json()
    assert body["unread"] >= 1, body

    cnt = client.get("/api/me/notifications/unread-count", headers=_auth(other["token"]))
    assert cnt.status_code == 200, cnt.text
    cbody = cnt.json()
    assert cbody["total"] == body["unread"], (cbody, body["unread"])
    assert isinstance(cbody.get("by_type"), dict) and cbody["by_type"], cbody

    # unread_only=1 的条数必须等于未读数
    unread_list = client.get("/api/me/notifications?unread_only=1&page=1&page_size=50",
                             headers=_auth(other["token"]))
    assert unread_list.status_code == 200
    ubody = unread_list.json()
    assert len(ubody["items"]) == cbody["total"], (len(ubody["items"]), cbody["total"])

    # 全部已读后角标归零
    assert client.post("/api/me/notifications/read-all", headers=_auth(other["token"])).status_code == 200
    cnt2 = client.get("/api/me/notifications/unread-count", headers=_auth(other["token"])).json()
    assert cnt2["total"] == 0, cnt2


# ------------------------------------------------ 前端入口存在性（防回退）
def test_frontend_entries_present():
    profile = open(os.path.join(STATIC_DIR, "profile.html"), encoding="utf-8").read()
    for kw in ('id="cmtFilter"', "filterComments(", "commentType", 'id="notice"', "gotoHash",
               "target_available", "target_url", "/api/me/avatar", "unread_only"):
        assert kw in profile, kw

    ui = open(os.path.join(STATIC_DIR, "ui.js"), encoding="utf-8").read()
    for kw in ("navNoticeBadge", "startNoticeBadge", "refreshNoticeBadge", "profile.html#notice",
               "/api/me/notifications/unread-count"):
        assert kw in ui, kw
