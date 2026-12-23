# -*- coding: utf-8 -*-
"""B3 回归测试：输出侧裸工具调用明文剥离。

覆盖：
1. `_strip_toolcall` 纯函数：函数名+JSON、裸参数 JSON、正常文本、纯标点
2. `_OutGuard` 流式拼接后不得出现工具调用明文（含跨 token 切分）
"""
import os
import sys
import tempfile

_TMP_DIR = tempfile.mkdtemp(prefix="hupu_b3_")
os.environ.setdefault("HUPU_DB_PATH", os.path.join(_TMP_DIR, "b3.db"))

_BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from routers.agent import _strip_toolcall, _OutGuard  # noqa: E402

POISON = '好的，我来查一下 hot_content{"kind": "post", "size": 3} 的结果'


def test_strip_function_with_json_payload():
    out = _strip_toolcall(POISON)
    assert "hot_content" not in out
    assert "{" not in out and "}" not in out
    assert "好的" in out


def test_strip_bare_argument_json():
    assert _strip_toolcall('{"kind": "post", "size": 3}') == ""


def test_strip_keeps_normal_text():
    text = "站内热门帖子有 3 篇，点赞最高的是乔丹球衣那篇。"
    assert _strip_toolcall(text) == text


def test_strip_multiple_calls_inline():
    out = _strip_toolcall('先查 search_posts{"q": "篮球", "size": 3} 再查 platform_stats{} 完成')
    assert "search_posts" not in out
    assert "platform_stats" not in out
    assert "{" not in out


def test_outguard_stream_split_tokens():
    guard = _OutGuard(True)
    pieces = ['我来查 ', 'hot_content{"kind":', ' "post", "size": 3}', ' 结果如下']
    buf = "".join(guard.feed(p) or "" for p in pieces)
    buf += guard.feed("") or ""
    buf += guard.flush() or ""
    assert "hot_content" not in buf
    assert "{" not in buf


def test_strip_call_adjacent_to_chinese():
    """汉字与工具名紧邻时（\\b 失效场景）函数名不得残留。"""
    out = _strip_toolcall('榜单hot_content{"kind":"post","size":3}结果如上')
    assert "hot_content" not in out
    assert '"kind"' not in out
    assert out == "榜单结果如上"


def test_strip_empty_bracket_call_without_brace():
    """不含花括号的空参数调用（platform_stats[]）也要剥离。"""
    out = _strip_toolcall('platform_stats[] 稍等')
    assert "platform_stats" not in out
    assert out.strip() == "稍等"


def test_strip_parenthesis_call():
    out = _strip_toolcall('查询中 search_platform(type="post") 请稍候')
    assert "search_platform" not in out
    assert "type=" not in out


def test_outguard_stream_char_by_char_long_toolname():
    """逐字符流式：3 字符延迟盖不住 14 字符工具名，函数名同样不得漏出。"""
    guard = _OutGuard(True)
    payload = '看板：platform_stats{"metric": "daily", "range": "7d"}结束'
    buf = "".join(guard.feed(ch) or "" for ch in payload)
    buf += guard.feed("") or ""
    buf += guard.flush() or ""
    assert "platform_stats" not in buf
    assert "metric" not in buf
    assert buf == "看板：结束"


def test_outguard_stream_keeps_normal_text():
    """普通长文本逐字符流式不得被工具名延迟机制吞字。"""
    guard = _OutGuard(True)
    payload = "今天社区新增 12 条帖子，热门榜单第 1 名是《影》，评论 34 条。"
    buf = "".join(guard.feed(ch) or "" for ch in payload)
    buf += guard.feed("") or ""
    buf += guard.flush() or ""
    assert buf == payload
