# -*- coding: utf-8 -*-
"""B3 心跳回归测试：Ollama 预填充阶段（无 token 输出）必须持续下发 ping 事件。

覆盖：
1. `_iter_llm_events` 在底层迭代空闲时按间隔产出 heartbeat，且不改变有效事件顺序
2. 底层迭代抛出的异常（含 LLMNotReady）原样透传给调用方
3. `_stream` 在首 token 前输出 ping 事件，并把处理器信息放进 meta
"""
import json
import os
import sys
import tempfile
import time

_TMP_DIR = tempfile.mkdtemp(prefix="hupu_b3_hb_")
os.environ.setdefault("HUPU_DB_PATH", os.path.join(_TMP_DIR, "b3hb.db"))

_BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import pytest  # noqa: E402

import llm  # noqa: E402
from routers import agent as agent_router  # noqa: E402
from routers.agent import _iter_llm_events, _stream  # noqa: E402


def test_heartbeat_emitted_while_idle():
    def slow_stream():
        time.sleep(0.45)
        yield {"type": "token", "text": "你好"}
        time.sleep(0.45)
        yield {"type": "done", "stats": {"eval_count": 2}}

    events = list(_iter_llm_events(slow_stream(), hb_secs=0.1))
    beats = [e for e in events if e.get("type") == "heartbeat"]
    assert beats, "空闲期必须产出 heartbeat"
    assert beats[0].get("stage") == "prefill"
    # 心跳不改变有效事件的相对顺序
    assert [e["type"] for e in events if e["type"] != "heartbeat"] == ["token", "done"]


def test_heartbeat_absent_when_stream_is_fast():
    def fast_stream():
        yield {"type": "token", "text": "a"}
        yield {"type": "done", "stats": {}}

    events = list(_iter_llm_events(fast_stream(), hb_secs=0.5))
    assert all(e["type"] != "heartbeat" for e in events)


def test_exception_is_propagated():
    def boom():
        yield {"type": "token", "text": "a"}
        raise llm.LLMNotReady("ollama down")

    collected = []
    with pytest.raises(llm.LLMNotReady):
        for ev in _iter_llm_events(boom(), hb_secs=0.05):
            collected.append(ev)
    assert collected and collected[0]["type"] == "token"


def test_stream_outputs_ping_before_first_token(monkeypatch):
    def fake_chat_stream(messages, tools=None):
        time.sleep(0.4)
        yield {"type": "token", "text": "站内热门帖子有："}
        yield {"type": "token", "text": "《测试帖》"}
        yield {"type": "done", "stats": {"eval_count": 5, "tokens_per_sec": 9.0}}

    monkeypatch.setattr(llm, "chat_stream", fake_chat_stream)
    monkeypatch.setattr(agent_router, "_processor_hint", lambda: "cpu")
    monkeypatch.setattr(agent_router, "route_query", lambda q: {"route": agent_router.ROUTE_CHAT, "confidence": 0.9,
                                                               "need_retrieval": False})
    monkeypatch.setattr(agent_router, "HEARTBEAT_SECS", 0.1)
    monkeypatch.setattr(agent_router, "_iter_llm_events",
                        lambda it, stage="prefill", hb_secs=agent_router.HEARTBEAT_SECS: _iter_llm_events(it, stage, 0.1))

    chunks = list(_stream("推荐几个热门帖子", [], "all", False))
    joined = "".join(chunks)
    assert "event: ping" in joined, "首 token 前必须下发心跳，避免前端表现为卡死"
    assert joined.index("event: ping") < joined.index("event: token")
    assert '"processor": "cpu"' in joined
    assert "event: done" in joined
    # 正文明文校验只看 token 事件内容；tool 事件里的工具名属于正常结构化事件
    texts = []
    for block in joined.split("\n\n"):
        if not block.startswith("event: token"):
            continue
        for line in block.split("\n"):
            if line.startswith("data:"):
                texts.append(json.loads(line[5:].strip()).get("t") or "")
    answer = "".join(texts)
    assert "站内热门帖子有" in answer
    assert "hot_content" not in answer
