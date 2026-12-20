"""P3 对话路由：本地大模型驱动的站内问答（SSE 流式）

- POST /api/agent/chat    对话主入口，text/event-stream 流式返回
- GET  /api/agent/status  本地模型自检（服务 / 模型 / 显存占用）

对话链路：意图判定 → 按需预检索站内依据 → 本地模型流式生成 → 工具调用回灌（≤2 轮）→ 输出
所有推理都在本机完成，不调用任何第三方云接口。
"""
import json
import logging
import time

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import agent_tools
import embedding
import llm
from auth import get_current_user
from query_router import ROUTE_CHAT, route as route_query
from search_index import search as fts_search

router = APIRouter()
logger = logging.getLogger("agent")

MAX_TOOL_ROUNDS = 2
HISTORY_TURNS = 6

SYSTEM_PROMPT = """你是「SomeWhere」社区平台的站内 AI 助手，运行在本机 7B 量化模型上，完全离线。

你的职责：基于平台真实数据回答用户问题，包括找内容、看热度、讲平台规则与数据。

硬性规则：
1. 站内事实（帖子、视频、直播、数量、热度）只能来自工具返回或【站内检索依据】，禁止编造标题、数字、链接、用户。
2. 依据为空或不足时，直接说明「站内没找到相关内容」，并给出一个更易命中的关键词建议；不要假装知道。
3. 用中文回答，先给结论再列要点，控制在 250 字以内，必要时用「-」列出 3 条以内要点。
4. 引用站内内容时在句末标注编号如【1】，回答末尾用「参考：」列出对应标题与链接。
5. 不解释你的工具调用过程，不输出思考步骤，不提及模型名称与参数量。
6. 与平台无关的通用知识问题可以正常回答，但不要冒充站内数据。
7. 涉及站内数量、统计、排行的问题，必须先调用 platform_stats 或 hot_content 工具；工具没返回的字段就回答「暂无该统计」，绝不能自己填数字。
7.1 工具结果里【对外口径】与【内部核对口径】互斥：回答用户只用【对外口径】的数字；【内部核对口径】含未公开内容，任何情况下都不得出现在回答里，也不要因为它把口径说成「总计」。
7.2 「对外口径」「内部核对口径」这类标签是给你看的内部标记，回答里绝对不能出现这些字样，直接说数字和对象即可。
7.3 同一句话里不得先给出数字再说「暂无该统计」之类的否定结论；也不要用【1】【2】这类编号去指代不存在的依据。
7.4 带指代的追问（这个数字、上面说的、包含哪些、统计范围是什么）要先结合 history 理解对象，再调用 platform_stats 或 hot_content 复核后作答，不要直接回「暂无该统计」。
7.5 回答里不要出现「口径」这个词，同一个数字不要在两行里重复罗列，说完结论就停。
8. 链接只能原样复制【站内检索依据】或工具结果里给出的链接。依据和工具结果都没有链接时，不要输出任何「参考：」列表，更不能虚构域名。"""


class ChatTurn(BaseModel):
    role: str = Field(..., description="user / assistant")
    content: str = Field("", description="消息正文")


class ChatRequest(BaseModel):
    q: str = Field(..., min_length=1, max_length=500, description="用户输入")
    history: list[ChatTurn] = Field(default_factory=list, description="最近若干轮对话，前端回传")
    type: str = Field("all", description="检索范围：all / post / video / live")
    pre_retrieval: bool = Field(True, description="是否在生成前做一次站内预检索")


def _sse(event: str, data) -> str:
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def _pre_retrieve(q: str, decision: dict, source_type: str):
    """生成前预检索：把站内依据塞进 system，省掉模型一次工具往返。"""
    if not decision.get("need_retrieval") and len(q) <= 8:
        return [], "skip"
    terms = decision.get("search_terms") or q
    try:
        hits = embedding.hybrid_search(terms, source_type=source_type, size=8)
        items = hits.get("items") or []
        mode = hits.get("mode") or "hybrid"
    except embedding.ModelNotReady:
        hits = fts_search(terms, source_type=source_type, page=1, size=8)
        items = hits.get("items") or []
        mode = "fts"
    except Exception as e:
        logger.warning("预检索失败，回落全文: %s", e)
        hits = fts_search(terms, source_type=source_type, page=1, size=8)
        items = hits.get("items") or []
        mode = "fts"
    if not items:
        return [], mode
    top = items[0].get("score") or 0.0
    # 与 /api/search/smart 一致的相关度门槛，避免弱相关内容被当成依据
    floor = max(12.0, top * 0.45) if mode == "fts" else 0.0
    kept = [i for i in items if (i.get("score") or 0.0) >= floor][:5]
    return [agent_tools._slim(i) for i in kept], mode


def _context_block(items) -> str:
    if not items:
        return "【站内检索依据】本次未检索到相关内容。"
    lines = ["【站内检索依据】以下条目来自平台数据库，引用时标编号："]
    for idx, it in enumerate(items, 1):
        lines.append(
            f"[{idx}] ({it['type']}) {it['title']} | 摘要：{it['snippet']} | 链接：{it['link']}")
    return "\n".join(lines)


_STAT_WORDS = ("多少", "数量", "统计", "几条", "几个", "总数", "一共", "总计", "各有多少")
_HOT_WORDS = ("最热", "热门", "热度", "排行", "最受欢迎", "最多人")


def _forced_facts(q: str):
    """统计 / 热度类问题确定性预取真数据，避免 7B 模型凭想象给数字。"""
    facts = []
    stat_hit = any(w in q for w in _STAT_WORDS)
    hot_hit = any(w in q for w in _HOT_WORDS)
    try:
        if stat_hit:
            facts.append(("platform_stats", {}, agent_tools.run_tool("platform_stats", {})))
        # 纯问数量的场景不塞热度榜，否则 7B 容易抓榜单当答案
        if hot_hit and (not stat_hit or "热" in q or "榜" in q or "排行" in q):
            facts.append(("hot_content", {"size": 5}, agent_tools.run_tool("hot_content", {"size": 5})))
    except Exception as e:
        logger.warning("事实预取失败: %s", e)
    return facts


# 平台统计的主口径（对外可见内容量）与内部口径（含未公开全量）必须分开，否则 7B 模型会把两套数字混用
_INTERNAL_STAT_HINTS = ("未公开", "未开播", "违规", "违禁", "申诉", "全量")


def _split_stats(result):
    """把 platform_stats 拆成对外口径 / 内部核对口径两组。"""
    if not isinstance(result, dict):
        return None, None
    public, internal = {}, {}
    for k, v in result.items():
        if any(h in str(k) for h in _INTERNAL_STAT_HINTS):
            internal[k] = v
        else:
            public[k] = v
    return public, internal


def _facts_block(facts, q: str = "") -> str:
    if not facts:
        return ""
    ask_count = any(w in (q or "") for w in _STAT_WORDS)
    lines = ["【站内实时数据】由工具直查数据库得到，回答相关问题时必须逐字采用，禁止改写或估算："]
    if ask_count:
        lines.append("【本轮重点】用户在问数量/统计，第一句必须直接给出 platform_stats 的数字，"
                     "热度榜只能作为补充，不能只讲热门内容。")
    for name, args, result in facts:
        head = f"- {name}{json.dumps(args, ensure_ascii=False) if args else ''}"
        if name == "platform_stats":
            public, internal = _split_stats(result)
            if public:
                lines.append(f"{head}【对外口径｜回答用户时必须用这一组】: "
                             f"{json.dumps(public, ensure_ascii=False)}")
            if internal:
                lines.append(f"{name}【内部核对口径｜含未公开内容，严禁出现在回答里】: "
                             f"{json.dumps(internal, ensure_ascii=False)}")
            continue
        lines.append(f"{head}: {agent_tools.dump(result)[:1200]}")
    return "\n".join(lines)


def _build_messages(q: str, history, items, decision, facts=None):
    system = SYSTEM_PROMPT + "\n\n" + _context_block(items)
    if facts:
        system += "\n\n" + _facts_block(facts, q)
    # 没有带链接的依据时，模型极易编造「参考：」段和 # 占位链接，这里从末尾再压一次
    has_link = any((it.get("link") or "").startswith("http") for it in (items or []))
    if not has_link:
        system += ("\n\n【格式硬约束】本次没有可引用的站内链接。回答中禁止出现「参考：」段落，"
                   "禁止输出任何链接、# 占位符或「以上为示例」之类说明；只给结论与要点。")
    msgs = [{"role": "system", "content": system}]
    for h in history[-HISTORY_TURNS * 2:]:
        role = "assistant" if h.role == "assistant" else "user"
        content = (h.content or "").strip()
        if content:
            msgs.append({"role": role, "content": content})
    msgs.append({"role": "user", "content": q})
    return llm.trim_messages(msgs, max_turns=HISTORY_TURNS)


def _tidy(text: str) -> str:
    """截断后清理悬挂的列表符号、冒号与空行。"""
    t = (text or "").rstrip()
    while t and t[-1] in "-—–:：、，, ":
        t = t[:-1].rstrip()
    return t


class _OutGuard:
    """流式输出守卫：7B 模型习惯性追加「参考：」段并编造链接，这里做截断兜底。

    - 命中「参考」标记：直接截断，后续不再输出
    - 无真实链接依据时，命中 http(s):// 或 ](# 占位：截断
    为保证跨 token 的标记也能识别，末尾保留 3 个字符延迟发送。
    """

    MARKS = ("参考：", "参考:", "\n参考", "参考资料")
    # 提示词里的口径标签，7B 模型有时会照抄进回答，这里兜底剥离
    LABEL_KEYS = ("对外口径", "内部核对口径", "必须用这一组", "严禁出现在回答里")
    # 「暂无该统计，但其实是 72 条」这类自相矛盾开头，直接剥掉前缀
    NEG_PREFIXES = ("暂无该统计，", "暂无该统计。", "抱歉，暂无该统计，", "抱歉，暂无该统计。")

    def __init__(self, allow_link: bool):
        self.allow_link = allow_link
        self.buf = ""
        self.stopped = False
        self.started = False

    TURN_WORDS = ("但是", "但", "不过", "然而", "其实", "事实上")

    def _handle_head(self, buf: str):
        """处理回答开头：返回 (处理后的缓冲, 是否继续等待更多字符)。

        「暂无该统计，但……」「抱歉，暂无该统计，不过……」这类自相矛盾开头整段剥掉，
        只保留后面的真实内容；卡在前缀或转折词半截上时不写入缓冲，避免丢字。
        """
        if self.started or not buf:
            return buf, False
        for p in self.NEG_PREFIXES:
            if buf.startswith(p):
                base = buf[len(p):]
                while True:
                    rest = base.lstrip(" \t，,。；;")
                    if not rest:
                        return buf, True
                    for w in self.TURN_WORDS:
                        if rest.startswith(w):
                            base = rest[len(w):]
                            break
                    else:
                        if any(w.startswith(rest) for w in self.TURN_WORDS):
                            return buf, True
                        return rest, False
        if any(p.startswith(buf) for p in self.NEG_PREFIXES):
            return buf, True
        return buf, False

    @classmethod
    def _strip_labels(cls, text: str, final: bool = False) -> str:
        out, i = [], 0
        while i < len(text):
            if text[i] == "【":
                j = text.find("】", i)
                if j < 0:
                    tail = text[i + 1:]
                    # 收尾时残留的半个标签（模型输出被截断）直接丢弃
                    if final and any(k.startswith(tail) or tail.startswith(k[:len(tail) or 1]) for k in cls.LABEL_KEYS):
                        break
                    out.append(text[i:])
                    break
                if any(k in text[i + 1:j] for k in cls.LABEL_KEYS):
                    i = j + 1
                    continue
                out.append(text[i:j + 1])
                i = j + 1
            else:
                out.append(text[i])
                i += 1
        return "".join(out)

    def feed(self, text: str) -> str:
        if self.stopped:
            return ""
        self.buf += text
        # 开头若只有「暂无该统计，」这类前缀，等后续内容到齐再决定是否剥离
        if not self.started:
            newbuf, wait = self._handle_head(self.buf)
            if wait:
                return ""
            self.buf = newbuf
        cut = None
        for m in self.MARKS:
            idx = self.buf.find(m)
            if idx >= 0 and (cut is None or idx < cut):
                cut = idx
        if not self.allow_link:
            for m in ("http://", "https://", "](#)"):
                idx = self.buf.find(m)
                if idx >= 0 and (cut is None or idx < cut):
                    cut = idx
        if cut is not None:
            self.stopped = True
            out, self.buf = self.buf[:cut], ""
            return _tidy(self._strip_labels(out, final=True))
        # 末尾 3 字符延迟发送，且绝不在未闭合的「【」处切断（标签可能跨 token）
        end = max(len(self.buf) - 3, 0)
        k = self.buf.rfind("【", 0, end)
        while k >= 0:
            j = self.buf.find("】", k)
            if j >= 0 and j < end:
                break
            end = k
            k = self.buf.rfind("【", 0, end)
        # 尾部悬挂的空白与列表符号也先压住，避免回答末尾留下孤立的「-」
        back = 0
        while back < 12 and end - back > 0 and self.buf[end - back - 1] in " \t\r\n-—–:：、，, ":
            back += 1
        end -= back
        if end <= 0:
            return ""
        out, self.buf = self.buf[:end], self.buf[end:]
        piece = self._strip_labels(out)
        if piece and piece.strip():
            self.started = True
        return piece

    def flush(self) -> str:
        if self.stopped:
            return ""
        out, self.buf = self.buf, ""
        return _tidy(self._strip_labels(out, final=True))


def _stream(q, history, source_type, pre_retrieval):
    t0 = time.time()
    decision = route_query(q)
    items, mode = ([], "off")
    if pre_retrieval and decision.get("route") == ROUTE_CHAT:
        items, mode = _pre_retrieve(q, decision, source_type)
    yield _sse("meta", {
        "route": decision.get("route"),
        "confidence": decision.get("confidence"),
        "need_retrieval": decision.get("need_retrieval"),
        "retrieval_mode": mode,
        "model": llm.LLM_MODEL,
    })
    if items:
        yield _sse("context", {"total": len(items), "items": items})

    facts = _forced_facts(q)
    for name, args, result in facts:
        yield _sse("tool", {"name": name, "args": args, "prefetched": True,
                            "brief": agent_tools.dump(result)[:400]})

    messages = _build_messages(q, history, items, decision, facts)
    used_tools = [{"name": n, "args": a, "ms": 0.0, "hits": 0, "prefetched": True}
                  for n, a, _ in facts]
    guard = _OutGuard(allow_link=any((it.get("link") or "").startswith("http") for it in (items or [])))
    answer_parts = []
    stats = {}
    try:
        for round_idx in range(MAX_TOOL_ROUNDS + 1):
            allow_tools = round_idx < MAX_TOOL_ROUNDS
            pending_calls = []
            round_text = ""
            for ev in llm.chat_stream(messages, tools=agent_tools.TOOL_SPECS if allow_tools else None):
                if ev["type"] == "token":
                    round_text += ev["text"]
                    piece = guard.feed(ev["text"])
                    if piece:
                        answer_parts.append(piece)
                        yield _sse("token", {"t": piece})
                elif ev["type"] == "tool_calls":
                    pending_calls.extend(ev.get("calls") or [])
                elif ev["type"] == "done":
                    stats = ev.get("stats") or {}
            if not pending_calls:
                break
            # 执行工具并回灌
            assistant_msg = {"role": "assistant", "content": round_text or "", "tool_calls": pending_calls}
            messages = llm.trim_messages(messages + [assistant_msg], max_turns=HISTORY_TURNS + 2)
            for call in pending_calls:
                fn = (call.get("function") or {})
                name = fn.get("name") or ""
                raw_args = fn.get("arguments") or {}
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except Exception:
                        raw_args = {}
                t_tool = time.time()
                result = agent_tools.run_tool(name, raw_args)
                used_tools.append({"name": name, "args": raw_args,
                                   "ms": round((time.time() - t_tool) * 1000, 1),
                                   "hits": len(result.get("items") or []) if isinstance(result, dict) else 0})
                yield _sse("tool", {"name": name, "args": raw_args, "brief": agent_tools.dump(result)[:400]})
                messages.append({"role": "tool", "name": name, "content": agent_tools.dump(result)})
    except llm.LLMNotReady as e:
        logger.warning("本地模型未就绪: %s", e)
        yield _sse("error", {"code": "llm_not_ready", "message": str(e)})
        return
    except Exception as e:
        logger.exception("对话生成异常")
        yield _sse("error", {"code": "generate_failed", "message": str(e)})
        return

    tail = guard.flush()
    if tail:
        answer_parts.append(tail)
        yield _sse("token", {"t": tail})

    yield _sse("done", {
        "elapsed_ms": round((time.time() - t0) * 1000, 1),
        "chars": len("".join(answer_parts)),
        "tools": used_tools,
        "stats": stats,
    })


@router.post("/chat")
async def chat(req: ChatRequest, user=Depends(get_current_user)):
    """SSE 流式对话。前端用 fetch + ReadableStream 逐事件渲染。"""
    if not llm.available():
        return StreamingResponse(
            iter([_sse("error", {"code": "llm_not_ready", "message": "本地模型服务未启动（Ollama 127.0.0.1:11434 不可达）"})]),
            media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    if not llm.model_present():
        return StreamingResponse(
            iter([_sse("error", {"code": "llm_not_ready", "message": f"本地模型 {llm.LLM_MODEL} 未拉取"})]),
            media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    source_type = (req.type or "all").strip().lower()
    if source_type not in ("all", "post", "video", "live"):
        source_type = "all"
    gen = _stream(req.q, req.history or [], source_type, req.pre_retrieval)
    return StreamingResponse(gen, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                      "Connection": "keep-alive"})


@router.get("/status")
def status(user=Depends(get_current_user)):
    """本地模型自检：服务、模型、显存占用、检索就绪度。"""
    snap = llm.status()
    try:
        snap["retrieval_ready"] = embedding.is_ready()
    except Exception:
        snap["retrieval_ready"] = False
    snap["tools"] = [t["function"]["name"] for t in agent_tools.TOOL_SPECS]
    return snap
