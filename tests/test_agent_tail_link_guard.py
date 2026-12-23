"""B3 遗留收口：非预取路径下模型把站内相对链接当来源清单外泄，以及多类型榜单一并预取。

问题现象（8080 真实链路复现）：
    非预取路径回答末尾出现
        【2】 video.html?id=5 【3】 video.html?id=8 【4】 video.html?id=6
    同一句里问「热门视频和热门帖子」时只预取了视频榜，模型对帖子答「暂无该统计」，
    凭空否认了站内已有数据。

本文件守护两条确定性兜底：
1. _OutGuard 一旦发现 `*.html?` 相对路径，从该行行首整行截断（流式逐字到达也要截住）；
2. _forced_facts 对一句话里提到的多种榜单类型全部预取。
"""
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from routers import agent  # noqa: E402
import agent_tools  # noqa: E402


def _stream_through_guard(text: str, allow_link: bool = False, chunk: int = 1) -> str:
    """按 chunk 大小逐段过一遍守卫，模拟真实 SSE 逐 token 输出。"""
    guard = agent._OutGuard(allow_link=allow_link)
    out = []
    for i in range(0, len(text), chunk):
        out.append(guard.feed(text[i:i + chunk]))
    out.append(guard.flush())
    return "".join(out)


class TestLocalLinkGuard:
    def test_char_stream_truncates_link_dump(self):
        raw = ("以下是热门视频：\n- 小米18 Pro 深度评测【1】\n"
               "\n【2】 video.html?id=5 【3】 video.html?id=8 【4】 video.html?id=6")
        got = _stream_through_guard(raw, chunk=1)
        assert "video.html" not in got
        assert "深度评测" in got
        assert "【2】" not in got

    def test_chunk_stream_truncates_link_dump(self):
        raw = "热门帖子如下：\n1. GTA6 定档【1】\npost.html?id=47 post.html?id=48"
        got = _stream_through_guard(raw, chunk=7)
        assert "post.html" not in got
        assert "GTA6 定档" in got

    def test_link_allowed_still_strips_relative_path(self):
        # 即使上下文里有 http 依据，相对路径也不会被渲染成链接，仍需清理
        raw = "见帖子【1】\npost.html?id=47"
        got = _stream_through_guard(raw, allow_link=True)
        assert "post.html" not in got
        assert "见帖子" in got

    def test_normal_answer_untouched(self):
        raw = "平台目前有 14 条热门视频：\n- 小米18 Pro 深度评测：播放量 48323【1】\n- 高速充电桩实测：36678【2】"
        assert _stream_through_guard(raw, chunk=3).rstrip() == raw

    def test_flush_path_truncates_leftover(self):
        guard = agent._OutGuard(allow_link=False)
        guard.feed("结论：热度较高。\n")  # 不触发截断
        assert guard._local_cut("结论\n【2】 live.html?id=9") == 3

    def test_no_false_positive_on_sentence_dot(self):
        raw = "站点地址是 video.html 页面之外的说明。"
        got = _stream_through_guard(raw)
        # 不含 ? 查询串，不是来源清单，保留正文
        assert "video.html" in got


class TestLinkNoteStrip:
    """结尾机械说明行：「【1】【2】为视频链接，点击可查看具体内容。」"""

    @pytest.mark.parametrize("note", [
        "【1】【2】【3】【4】【5】【6】【7】【8】【9】【10】为视频链接，点击可查看具体内容。",
        "【1】【2】【3】【4】【5】处链接可详情。",
    ])
    def test_note_lines_dropped(self, note):
        raw = "热门视频：\n- 小米18 Pro 深度评测【1】\n- 高速充电桩实测【2】\n\n" + note
        got = _stream_through_guard(raw, chunk=1)
        assert "点击" not in got
        assert "链接可详情" not in got
        assert "深度评测" in got
        assert got.rstrip().endswith("高速充电桩实测【2】")

    def test_standalone_ref_tail_dropped(self):
        raw = "热门视频：\n- 小米18 Pro 深度评测【1】\n- 高速充电桩实测【2】\n\n【1】 "
        got = _stream_through_guard(raw, chunk=1)
        assert got.rstrip().endswith("高速充电桩实测【2】")

    def test_inline_ref_kept_at_end(self):
        # 正文条目末尾的编号与文字同行，不能被当成悬空引用删掉
        raw = "热门视频：\n- 小米18 Pro 深度评测【1】\n- 高速充电桩实测【2】"
        got = _stream_through_guard(raw, chunk=1)
        assert got.rstrip().endswith("高速充电桩实测【2】")

    def test_real_content_lines_kept(self):
        raw = ("热门帖子：\n- 小米18 Pro 深度评测【1】\n- 高速充电桩实测：假期真的变慢充吗【2】\n"
               "以上 5 条视频热度较高，可在搜索页查看【3】")
        got = _stream_through_guard(raw, chunk=2)
        assert "以上 5 条视频热度较高" in got

    def test_is_link_note_line_direct(self):
        assert agent._is_link_note_line("【1】【2】【3】为视频链接，点击可查看具体内容。")
        assert agent._is_link_note_line("【1】【2】【3】【4】【5】处链接可详情。")
        assert not agent._is_link_note_line("- 小米18 Pro 深度评测【1】")
        assert not agent._is_link_note_line("《牧神记》百集名场面混剪，播放量：25,307【4】")
        assert not agent._is_link_note_line("普通正文没有编号")


class TestMultiKindFacts:
    def test_both_kinds_prefetched(self, monkeypatch):
        calls = []

        def fake_run(name, args, question=""):
            calls.append((name, dict(args)))
            if name == "platform_stats":
                return {"帖子": 24, "视频": 14}
            return {"kind": args.get("kind"), "items": [{"type": args.get("kind"), "id": 1, "title": "t"}]}

        monkeypatch.setattr(agent_tools, "run_tool", fake_run)
        facts = agent._forced_facts("把站里热门视频和热门帖子都列给我看看")
        kinds = [a.get("kind") for n, a, _ in facts if n == "hot_content"]
        assert "video" in kinds and "post" in kinds

    def test_single_kind_keeps_single_fetch(self, monkeypatch):
        calls = []

        def fake_run(name, args, question=""):
            calls.append((name, dict(args)))
            return {"kind": args.get("kind"), "items": []}

        monkeypatch.setattr(agent_tools, "run_tool", fake_run)
        agent._forced_facts("推荐几个热门视频")
        kinds = [args.get("kind") for n, args in calls if n == "hot_content"]
        assert kinds == ["video"]


class TestInferKinds:
    @pytest.mark.parametrize("q,expect", [
        ("热门视频和热门帖子都列一下", ["video", "post"]),
        ("推荐几个热门视频", ["video"]),
        ("站内热门帖子有哪些", ["post"]),
        ("现在有哪些直播", ["live"]),
        ("今天天气怎么样", []),
    ])
    def test_infer_kinds(self, q, expect):
        assert agent_tools.infer_kinds(q) == expect
