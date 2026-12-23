"""B3 复测遗留两项问题的回归测试。

1) 视频推荐错位：用户问「推荐热门视频」，模型调 hot_content 未传 kind=video。
   这里固化工具层的意图兜底（infer_kind + run_tool 纠正）与 schema 约束。
2) 引用标注格式瑕疵：「[1] 点击阅读点赞 353 / 评论 6]」这类占位词残留与括号不配对。
   这里固化占位词剥离、半角编号归一与流式括号配对。
"""
import os
import sys

import pytest

BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


# ---------- 1) 视频 / 帖子 / 直播 榜单类型兜底 ----------

def test_infer_kind_video():
    import agent_tools

    assert agent_tools.infer_kind("推荐几个热门视频给我看看") == "video"
    assert agent_tools.infer_kind("最近有什么好看的短片") == "video"


def test_infer_kind_post_and_live():
    import agent_tools

    assert agent_tools.infer_kind("帮我推荐几个社区热门帖子") == "post"
    assert agent_tools.infer_kind("现在有哪些热闹的直播间") == "live"


def test_infer_kind_unknown_returns_empty():
    import agent_tools

    # 没说对象时返回空串，表示不干预模型给的 kind
    assert agent_tools.infer_kind("最近什么最火") == ""


def test_run_tool_overrides_post_to_video(monkeypatch):
    """模型漏传或传错 kind=post，工具层按用户原话纠正为 video。"""
    import agent_tools

    captured = {}

    def fake_hot_content(kind="post", size=5):
        captured["kind"] = kind
        captured["size"] = size
        return {"kind": kind, "items": [{"type": kind, "title": "占位"}]}

    monkeypatch.setitem(agent_tools._TOOL_IMPL, "hot_content", fake_hot_content)

    # 模型完全没传 kind
    res = agent_tools.run_tool("hot_content", {"size": 3}, question="推荐几个热门视频给我看看")
    assert captured["kind"] == "video"
    assert res["kind"] == "video"

    # 模型传了默认的 post
    captured.clear()
    agent_tools.run_tool("hot_content", {"kind": "post", "size": 3}, question="推荐几个热门视频给我看看")
    assert captured["kind"] == "video"


def test_run_tool_keeps_kind_when_intent_unclear(monkeypatch):
    """用户没说对象时，保持模型给的 kind，不做武断纠正。"""
    import agent_tools

    captured = {}

    def fake_hot_content(kind="post", size=5):
        captured["kind"] = kind
        return {"kind": kind, "items": []}

    monkeypatch.setitem(agent_tools._TOOL_IMPL, "hot_content", fake_hot_content)
    agent_tools.run_tool("hot_content", {"kind": "post"}, question="最近什么最火")
    assert captured["kind"] == "post"


def test_hot_content_schema_forces_kind():
    import agent_tools

    spec = next(s for s in agent_tools.TOOL_SPECS if s["function"]["name"] == "hot_content")
    params = spec["function"]["parameters"]
    assert "kind" in params["required"]
    desc = params["properties"]["kind"]["description"]
    assert "video" in desc and "post" in desc


# ---------- 2) 引用标注格式清理 ----------

def _agent():
    import routers.agent as agent_mod

    return agent_mod


def test_strip_placeholders_removes_click_read():
    agent_mod = _agent()
    raw = "[1] 点击阅读点赞 353 / 评论 6]"
    assert agent_mod._strip_placeholders(raw) == "[1] 点赞 353 / 评论 6]"


def test_normalize_ref_numbers_to_fullwidth():
    agent_mod = _agent()
    assert agent_mod._normalize_ref_numbers("1. 《乔丹最后一舞》【1】 ok") == "1. 《乔丹最后一舞》【1】 ok"
    assert agent_mod._normalize_ref_numbers("[1] 标题\n[2] 标题2") == "【1】 标题\n【2】 标题2"
    # Markdown 链接不能被改写
    assert agent_mod._normalize_ref_numbers("[1](https://x.test/a)") == "[1](https://x.test/a)"


def test_refstream_drops_unpaired_right_bracket():
    agent_mod = _agent()
    rs = agent_mod._RefStream()
    out = rs.feed("[1] 点赞 353 / 评论 6]")
    assert out.count("[") == out.count("]") == 1
    assert out == "[1] 点赞 353 / 评论 6"


def test_refstream_keeps_paired_markdown_link():
    agent_mod = _agent()
    rs = agent_mod._RefStream()
    out = rs.feed("详见 [视频页](video.html?id=3) 说明")
    assert out == "详见 [视频页](video.html?id=3) 说明"


def test_refstream_handles_cross_token_brackets():
    """括号跨 token 到达时，深度状态要跨片保持。"""
    agent_mod = _agent()
    rs = agent_mod._RefStream()
    parts = ["[1", "] 点赞", " 353 / 评论 6", "]"]
    out = "".join(rs.feed(p) for p in parts)
    assert out.count("[") == out.count("]")
    assert out == "[1] 点赞 353 / 评论 6"


def test_outguard_placeholder_split_across_tokens():
    """占位词被 token 切成「点击」+「阅读」时也不能漏出半截。"""
    agent_mod = _agent()
    guard = agent_mod._OutGuard(allow_link=False)
    out = ""
    for tok in ["热门帖子：", "点赞 353 / 评论 6 【1】", " 点击", "阅读", " 查看详情", " 结束"]:
        out += guard.feed(tok)
    out += guard.flush()
    assert "点击" not in out
    assert "查看详情" not in out
    assert "点赞 353 / 评论 6" in out


def test_outguard_full_b3_sample_no_residue():
    """B3 复测真实出现的整段残留，经过 OutGuard + RefStream 后应无残留且括号配对。"""
    agent_mod = _agent()
    guard = agent_mod._OutGuard(allow_link=False)
    refstream = agent_mod._RefStream()
    raw = ("最近的热门帖子有：1. 《乔丹「最后一舞」总冠军球衣3.9亿落槌》【1】 "
           "2. 国庆档破10亿【2】 "
           "[1] 点击阅读点赞 353 / 评论 6] [2] 点击阅读点赞 258 / 评论 3] [3] 点击阅读点赞 229")
    out = ""
    for ch in raw:
        out += refstream.feed(guard.feed(ch))
    out += refstream.feed(guard.flush())
    assert "点击" not in out
    assert out.count("[") == out.count("]")
    assert "点赞 353 / 评论 6" in out
