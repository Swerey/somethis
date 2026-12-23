"""P3 对话路由：本地大模型驱动的站内问答（SSE 流式）

- POST /api/agent/chat    对话主入口，text/event-stream 流式返回
- GET  /api/agent/status  本地模型自检（服务 / 模型 / 显存占用）

对话链路：意图判定 → 按需预检索站内依据 → 本地模型流式生成 → 工具调用回灌（≤2 轮）→ 输出
所有推理都在本机完成，不调用任何第三方云接口。
"""
import json
import logging
import queue
import re
import threading
import time

import requests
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
# 首字等待心跳间隔（秒）：Ollama 预填充阶段不吐 token，必须主动上报进度，否则前端表现为卡死
HEARTBEAT_SECS = 1.5
_PROC_CACHE = {"t": 0.0, "v": None}

SYSTEM_PROMPT = """你是「SomeWhere」社区平台的站内 AI 助手，运行在本机 7B 量化模型上，完全离线。

你的职责：基于平台真实数据回答用户问题，包括找内容、看热度、讲平台规则与数据。

硬性规则：
1. 站内事实（帖子、视频、直播、数量、热度）只能来自工具返回或【站内检索依据】，禁止编造标题、数字、链接、用户。
2. 依据为空或不足时，直接说明「站内没找到相关内容」，并给出一个更易命中的关键词建议；不要假装知道。
3. 用中文回答，先给结论再列要点，控制在 250 字以内，必要时用「-」列出 3 条以内要点。
4. 引用站内内容时在句末标注编号，编号只能用中文方括号【1】【2】；禁止使用 [1] [2] 这类英文方括号编号，禁止在回答末尾自己再抄一遍来源清单。
5. 不解释你的工具调用过程，不输出思考步骤，不提及模型名称与参数量。
6. 与平台无关的通用知识问题可以正常回答，但不要冒充站内数据。
7. 涉及站内数量、统计、排行的问题，必须先调用 platform_stats 或 hot_content 工具；工具没返回的字段就回答「暂无该统计」，绝不能自己填数字。
7.1 工具结果里【对外口径】与【内部核对口径】互斥：回答用户只用【对外口径】的数字；【内部核对口径】含未公开内容，任何情况下都不得出现在回答里，也不要因为它把口径说成「总计」。
7.2 「对外口径」「内部核对口径」这类标签是给你看的内部标记，回答里绝对不能出现这些字样，直接说数字和对象即可。
7.3 同一句话里不得先给出数字再说「暂无该统计」之类的否定结论；也不要用【1】【2】这类编号去指代不存在的依据。
7.4 带指代的追问（这个数字、上面说的、包含哪些、统计范围是什么）要先结合 history 理解对象，再调用 platform_stats 或 hot_content 复核后作答，不要直接回「暂无该统计」。
7.5 回答里不要出现「口径」这个词，同一个数字不要在两行里重复罗列，说完结论就停。
8. 链接只能原样复制【站内检索依据】或工具结果里给出的链接。依据和工具结果都没有链接时，不要输出任何「参考：」列表，更不能虚构域名。
8.1 禁止输出「点击阅读」「点击查看」「查看详情」「点击进入」「点击链接」这类没有实际链接的占位文字；工具结果里的「点赞 353 / 评论 6」是热度字段，只用来描述热度，不要拼成来源行。
8.2 用户问「热门视频」「推荐视频」时必须调用 hot_content 且 kind 传 video；问「热门帖子」时 kind 传 post；问直播时 kind 传 live。类型问错会导致回答内容错位。"""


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
        # 编号统一用【N】：与系统提示要求的编号格式一致，避免模型把 [1] 半角编号抄进正文后括号不配对
        lines.append(
            f"【{idx}】({it['type']}) {it['title']} | 摘要：{it['snippet']} | 链接：{it['link']}")
    return "\n".join(lines)


_STAT_WORDS = ("多少", "数量", "统计", "几条", "几个", "总数", "一共", "总计", "各有多少")
_HOT_WORDS = ("最热", "热门", "热度", "排行", "最受欢迎", "最多人")


def _forced_facts(q: str):
    """统计 / 热度类问题确定性预取真数据，避免 7B 模型凭想象给数字。"""
    facts = []
    stat_hit = any(w in q for w in _STAT_WORDS)
    hot_hit = any(w in q for w in _HOT_WORDS)
    # 预取榜单也要按用户问的对象选类型：问视频却预取帖子榜，模型会把帖子当视频答
    kind = agent_tools.infer_kind(q) or "post"
    try:
        if stat_hit:
            facts.append(("platform_stats", {}, agent_tools.run_tool("platform_stats", {}, question=q)))
        # 纯问数量的场景不塞热度榜，否则 7B 容易抓榜单当答案
        if hot_hit and (not stat_hit or "热" in q or "榜" in q or "排行" in q):
            # 一句话同时问了多种类型（如「热门视频和热门帖子都列一下」）时全部预取：
            # 只给一种，模型会对另一种凭空答「暂无该统计」，等于否定了站内真实数据
            kinds = agent_tools.infer_kinds(q)
            if len(kinds) >= 2:
                for k in kinds[:3]:
                    hot_args = {"kind": k, "size": 5}
                    facts.append(("hot_content", hot_args,
                                  agent_tools.run_tool("hot_content", hot_args, question=q)))
            else:
                hot_args = {"kind": kind, "size": 5}
                facts.append(("hot_content", hot_args, agent_tools.run_tool("hot_content", hot_args, question=q)))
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
                   "禁止输出任何链接、# 占位符或「以上为示例」之类说明；只给结论与要点。"
                   "禁止在末尾逐条重复列举来源、禁止输出「点击阅读」「点击查看」等无链接占位文字，"
                   "编号只用【1】这种全角形式，不要用 [1] 半角方括号。")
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


# 引用标注兜底（B3 复测遗留）：无链接依据时，7B 会把「点击阅读」这类占位词和热度字段
# 拼成半成品来源行，例如「[1] 点击阅读点赞 353 / 评论 6]」，右括号多出一个。
# 提示词已禁止这种写法，后端再做一层确定性清理，避免模型换种说法就漏出去。
_PLACEHOLDER_RE = re.compile(r"点击(?:阅读|查看|进入|此处|链接|播放|获取|了解)|查看详情|阅读全文|详见链接|戳这里")
_PLACEHOLDER_WORDS = ("点击阅读", "点击查看", "点击进入", "点击此处", "点击链接", "点击播放", "点击获取",
                      "点击了解", "查看详情", "阅读全文", "详见链接", "戳这里")
# 单独成词的半角编号 [1] → 全角【1】，与提示要求的编号格式统一（后面紧跟「(」的 Markdown 链接不动）
_REF_NUM_RE = re.compile(r"\[(\d{1,2})\](?=\s|$|[^\w(（])", re.M)


def _strip_placeholders(text: str) -> str:
    """剥离没有实际链接的占位词，保留其后的真实内容。"""
    if not text or ("点击" not in text and "查看" not in text and "阅读" not in text and "详见" not in text):
        return text
    return _PLACEHOLDER_RE.sub("", text)


def _strip_dangling_placeholder(text: str) -> str:
    """收尾时剥掉结尾被截断的占位词（如「点击阅」），避免半截词尾留在回答末尾。"""
    t = text or ""
    stripped = t.rstrip()
    for w in _PLACEHOLDER_WORDS:
        for k in range(len(w) - 1, 1, -1):
            if stripped.endswith(w[:k]):
                return stripped[:-k].rstrip()
    return text


def _normalize_ref_numbers(text: str) -> str:
    """把模型写出的半角引用编号统一成全角【N】。"""
    if not text or "[" not in text:
        return text
    return _REF_NUM_RE.sub(lambda m: f"【{m.group(1)}】", text)


# 模型习惯在结尾补一句「【1】【2】【3】为视频链接，点击可查看具体内容。」——编号指向的链接
# 在正文里并不存在，纯属机械收尾，还会把「点击」这类占位引导词带出来。
# 判定方式：该行去掉编号后，剩余字符全部来自「链接说明词表」，才算说明行；否则保留。
_NOTE_CHARS = set("为是的不以上见处具体内容链接点击查看详情视频帖子直播编号来源原文如下可前往打开复制粘贴条项")
_REF_TOKEN_RE = re.compile(r"【\d{1,2}】")
_NOTE_STRIP_RE = re.compile(r"[\s，。；、：:,.!！?？（）()【】\[\]「」“”\"'—…·]+")


def _is_link_note_line(line: str) -> bool:
    """判断一行是否只是「【N】…链接可查看」这类机械收尾说明。"""
    s = (line or "").strip().lstrip("-*•> ").strip()
    s = re.sub(r"^\d+[.、)]\s*", "", s)
    if not s or not _REF_TOKEN_RE.search(s):
        return False
    rest = _NOTE_STRIP_RE.sub("", _REF_TOKEN_RE.sub("", s))
    if not rest:
        return False         # 纯编号行可能只是正文条目被流式切开，不能据此判定
    return all(ch in _NOTE_CHARS for ch in rest)


# 回答末尾单独成行的编号（前面有换行）必然是悬空引用：正文条目里的编号与文字同行，不会被误删
_TRAILING_REFS_RE = re.compile(r"(?:\n[ \t]*)+(?:【\d{1,2}】[ \t]*)+$")


def _strip_trailing_dangling_refs(text: str) -> str:
    if not text or "【" not in text:
        return text
    return _TRAILING_REFS_RE.sub("", text)


def _drop_link_notes(text: str, final: bool = False) -> str:
    """删除机械收尾的链接说明行（「【1】【2】为视频链接，点击可查看具体内容。」）。"""
    if not text or "【" not in text:
        return text
    lines = text.split("\n")
    kept = []
    for idx, line in enumerate(lines):
        is_last = idx == len(lines) - 1
        if is_last and not final:
            kept.append(line)          # 未收尾时最后一行可能还没写完，先不动
            continue
        kept.append("" if _is_link_note_line(line) else line)
    out = "\n".join(kept)
    # 删掉说明行后可能留下连续空行
    return re.sub(r"\n{3,}", "\n\n", out)


class _RefStream:
    """引用标注流式清理：逐字维护半角方括号深度，多余的「]」直接丢弃。

    模型输出「[1] 点击阅读点赞 353 / 评论 6]」时，第二个「]」没有配对的「[」，
    扫到时 depth 已是 0，可安全丢弃；Markdown 链接 [文字](url) 成对出现，不受影响。
    换行视为一次配对边界重置，避免跨行错误吞掉合法括号。
    """

    def __init__(self):
        self.depth = 0

    def feed(self, text: str) -> str:
        if not text or ("[" not in text and "]" not in text):
            return text
        out = []
        for ch in text:
            if ch == "[":
                self.depth += 1
                out.append(ch)
            elif ch == "]":
                if self.depth > 0:
                    self.depth -= 1
                    out.append(ch)
                # depth == 0：多出来的右括号，丢弃
            elif ch == "\n":
                self.depth = 0
                out.append(ch)
            else:
                out.append(ch)
        return "".join(out)


# 裸工具调用明文兜底：7B 模型偶发把内部工具调用（含参数 JSON）原样吐进正文，
# 例如 hot_content{"kind": "post", "size": 3}。这类片段绝不能出现在用户可见回答里。
_STRIP_KEYS = r"kind|size|type|query|q|id|limit|source_type|title|args"
# 已知工具名 + 任意参数括号（含空参数），用负向后顾替代 \b：
# 中文与字母相邻时 \b 不成立（汉字也算 \w），旧写法会漏掉「榜单hot_content{…}」这类紧邻输出。
_TOOLCALL_NAMES_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:hot_content|platform_stats|search_platform)\s*"
    r"(?:\{[^{}]{0,400}\}|\[[^\[\]]{0,200}\]|\([^()]{0,200}\))",
    re.I,
)
# 任意标识符 + 参数 JSON：连函数名一起剥离，避免只删掉 JSON 却把工具名留在正文里
_TOOLCALL_RE = re.compile(
    r"(?<![A-Za-z0-9_])[a-z][a-z0-9_]{2,31}\s*\{\s*\"" + "(" + _STRIP_KEYS + r")" + r"\"\s*:[^{}]{0,300}\}"
)
# 兜底：正文里孤立的参数 JSON 块
_TOOLCALL_JSON_RE = re.compile(
    r"\{\s*\"(?:kind|size|type|query|q|id|limit|source_type|title|args)\"\s*:[^{}]{0,300}\}"
)


def _strip_toolcall(text: str) -> str:
    """剥离误混入正文的裸工具调用明文；无命中时原样返回。"""
    if not text:
        return text
    if "{" not in text and "[" not in text and "(" not in text:
        return text
    cleaned = _TOOLCALL_NAMES_RE.sub("", text)
    cleaned = _TOOLCALL_RE.sub("", cleaned)
    cleaned = _TOOLCALL_JSON_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    # 若剥掉工具调用后只剩标点/空白，返回空串，避免输出一堆孤立符号
    if cleaned and not re.search(r"[\w\u4e00-\u9fff]", cleaned):
        return ""
    return cleaned


class _OutGuard:
    """流式输出守卫：7B 模型习惯性追加「参考：」段并编造链接，这里做截断兜底。

    - 命中「参考」标记：直接截断，后续不再输出
    - 无真实链接依据时，命中 http(s):// 或 ](# 占位：截断
    为保证跨 token 的标记也能识别，末尾保留 3 个字符延迟发送。
    """

    MARKS = ("参考：", "参考:", "\n参考", "参考资料")
    # 站内相对链接（video.html?id=5、post.html?id=47 这类）模型会当成「来源」罗列在回答末尾，
    # 正文里不会渲染成可点链接，用户看到的就是一串死路径；命中即从该行行首整行截断。
    LOCAL_LINK_RE = re.compile(r"(?<![\w/.-])(?:post|video|live|user|search|index|profile)\.html\?", re.I)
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

    # 已知工具名：流式输出里这些名字后面若紧跟参数括号，说明是裸调用，整段不能外泄
    TOOL_NAMES = ("hot_content", "platform_stats", "search_platform")

    # 无链接占位词：逐字流式下会跨 token 到达，先按前缀压住，整词收齐后由 _strip_placeholders 剥掉
    PLACEHOLDERS = _PLACEHOLDER_WORDS

    @staticmethod
    def _local_cut(buf: str):
        """返回站内相对链接所在行的行首下标；无命中返回 None。

        模型把 `video.html?id=5` 这类路径当「来源清单」贴在回答末尾时，要从行首整行切掉，
        否则会留下「【2】 」这种只剩编号的残缺行。
        """
        m = _OutGuard.LOCAL_LINK_RE.search(buf or "")
        if not m:
            return None
        return buf.rfind("\n", 0, m.start()) + 1

    @classmethod
    def _hold_placeholder(cls, buf: str, end: int) -> int:
        """待释放片段末尾若落在占位词的前缀上（如「点击」「点击阅」），回退到前缀起点。

        需要反复回退：「点击阅读」既是「点击阅读」的完整词，也在「阅读全文」的前缀位置上，
        只回退一层会留下「点击」这种半截词单独流出去。
        """
        while end > 0:
            seg = buf[:end]
            best = end
            for w in cls.PLACEHOLDERS:
                for k in range(min(len(w) - 1, len(seg)), 0, -1):
                    if seg.endswith(w[:k]):
                        best = min(best, len(seg) - k)
                        break
            if best >= end:
                break
            end = best
        return end

    @classmethod
    def _hold_tool_prefix(cls, buf: str, end: int) -> int:
        """待释放片段末尾若只是某个工具名的前缀，回退到该前缀起点，等后续字符再判定。

        逐字符流式下固定 3 字符延迟盖不住 14 字符的 platform_stats，工具名会先漏出去；
        这里把「疑似工具名」整体压住，直到确认后面不是参数括号（普通文本）再放行。
        """
        low = buf[:end].lower()
        for name in cls.TOOL_NAMES:
            for k in range(min(len(name), len(low)), 0, -1):
                if low.endswith(name[:k]):
                    start = len(low) - k
                    prev = low[start - 1] if start > 0 else ""
                    if not prev or not re.match(r"[A-Za-z0-9_]", prev):
                        return start
                    break
        return end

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
        # 站内相对链接无论有无 http 依据都不能外泄：从该行行首切，保留前面已生成的有效内容
        line_start = self._local_cut(self.buf)
        if line_start is not None and (cut is None or line_start < cut):
            cut = line_start
        if cut is not None:
            self.stopped = True
            out, self.buf = self.buf[:cut], ""
            return _tidy(_normalize_ref_numbers(_strip_placeholders(
                _strip_toolcall(self._strip_labels(out, final=True)))))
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
        # 待输出片段里若含未闭合的工具调用（如 hot_content{"kind": … 尚未收到 "}），
        # 先压住不发，等后续 token 补齐后整段剥离，避免半个 JSON 流到用户面前
        last_open = self.buf.rfind("{", 0, end)
        if last_open >= 0 and self.buf.find("}", last_open, end) < 0:
            m = re.search(r"[a-z][a-z0-9_]{2,31}\s*$", self.buf[:last_open])
            hold = m.start() if m else last_open
            if hold < end:
                end = hold
        # 待释放片段末尾若只是工具名的一部分（hot_conte / platform_st…），同样先压住：
        # 逐字符流式下 3 字符延迟不足以覆盖 14 字符的工具名，函数名会先漏出去
        held = self._hold_tool_prefix(self.buf, end)
        if held < end and len(self.buf) - held <= 400:
            end = held
        # 末尾若只是「点击阅读」这类占位词的前缀，也先压住，等整词到齐再剥，避免漏出半截
        ph = self._hold_placeholder(self.buf, end)
        if ph < end and len(self.buf) - ph <= 64:
            end = ph
        # 站内链接要跨多个 token 才能判定（video.html?id=5）：
        # 3 字符延迟压不住「video.」，尾巴上的英文/路径片段先扣住，确认不是 *.html? 再放行
        m_tok = re.search(r"[A-Za-z0-9_./-]{1,32}$", self.buf[:end])
        if m_tok and len(self.buf) - m_tok.start() <= 40:
            end = m_tok.start()
        # 紧随其后的引用编号（【2】 【3】 这种纯编号连排）也先扣住：
        # 若后面接的是 *.html? 来源清单，截断时这些编号会变成只剩编号的残缺行
        m_ref = re.search(r"(?:【\d{1,2}】[ \t]*)+$", self.buf[:end])
        if m_ref and len(self.buf) - m_ref.start() <= 48:
            end = m_ref.start()
        # 以编号开头的行（【1】【2】…为视频链接，点击可查看）整行扣住：
        # 等这一行写完才能判定是机械说明还是正常正文，写完再决定丢弃或放行
        nl = self.buf.rfind("\n", 0, end)
        seg = self.buf[nl + 1:end]
        if seg.lstrip().startswith("【") and len(seg) <= 200:
            end = nl + 1
        if end <= 0:
            return ""
        out, self.buf = self.buf[:end], self.buf[end:]
        # 切出来的片段末尾若落在占位词的前缀上（如「点击阅」），退回缓冲等整词收齐，
        # 否则 _strip_placeholders 只认完整词，半截词会原样流到用户面前
        while out and self.buf:
            hold = 0
            for w in _PLACEHOLDER_WORDS:
                for k in range(min(len(w) - 1, len(out)), 0, -1):
                    if out.endswith(w[:k]):
                        hold = max(hold, k)
                        break
            if not hold:
                break
            self.buf = out[-hold:] + self.buf
            out = out[:-hold]
        piece = _normalize_ref_numbers(_strip_placeholders(_strip_toolcall(self._strip_labels(out))))
        piece = _drop_link_notes(piece, final=False)
        if piece and piece.strip():
            self.started = True
        return piece

    def flush(self) -> str:
        if self.stopped:
            return ""
        out, self.buf = self.buf, ""
        # 收尾缓冲区里若还压着站内相对链接行，同样从行首切掉
        lc = self._local_cut(out)
        if lc is not None:
            out = out[:lc]
        out = _strip_trailing_dangling_refs(_drop_link_notes(out, final=True))
        return _tidy(_normalize_ref_numbers(_strip_dangling_placeholder(_strip_placeholders(
            _strip_toolcall(self._strip_labels(out, final=True))))))


def _processor_hint():
    """轻量探测模型当前跑在 GPU 还是 CPU（30 秒缓存）。

    首字慢的真实成因通常不是后端链路阻塞，而是模型被 Ollama 判定显存不足后回落到 CPU 推理：
    prompt 预填充阶段（1000+ token）在 CPU 上要 10-50 秒且不产生任何 token。此前端提示需要该信息。
    """
    now = time.time()
    if _PROC_CACHE["v"] is not None and now - _PROC_CACHE["t"] < 30:
        return _PROC_CACHE["v"]
    hint = None
    try:
        r = requests.get(f"{llm.OLLAMA_HOST}/api/ps", timeout=1)
        models = (r.json() or {}).get("models") or []
        if models:
            m0 = models[0]
            size = m0.get("size") or 0
            vram = m0.get("size_vram") or 0
            if size:
                if vram >= size * 0.98:
                    hint = "gpu"
                elif vram == 0:
                    hint = "cpu"
                else:
                    hint = f"hybrid:{round(vram * 100.0 / size)}%"
    except Exception:
        hint = None
    _PROC_CACHE["t"] = now
    _PROC_CACHE["v"] = hint
    return hint


def _iter_llm_events(iterable, stage="prefill", hb_secs=HEARTBEAT_SECS):
    """把同步的 llm.chat_stream 迭代放到后台线程，主生成器在空闲期持续产出心跳事件。

    这样 Ollama 预填充阶段（无 token 输出）也能每隔 hb_secs 推送一次进度，避免前端长时间无任何回包。
    原迭代内部抛出的异常会原样抛回调用方，保持原有错误处理语义。
    """
    q = queue.Queue()
    _end = object()

    def _worker():
        try:
            for ev in iterable:
                q.put(ev)
        except BaseException as exc:  # noqa: BLE001
            q.put(exc)
        finally:
            q.put(_end)

    threading.Thread(target=_worker, daemon=True).start()
    while True:
        try:
            item = q.get(timeout=hb_secs)
        except queue.Empty:
            yield {"type": "heartbeat", "stage": stage}
            continue
        if item is _end:
            return
        if isinstance(item, BaseException):
            raise item
        yield item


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
        "processor": _processor_hint(),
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
    # 引用标注的关键字清理在 OutGuard 内完成；括号配对需要跨 token 记住深度，单独一路状态机
    refstream = _RefStream()
    answer_parts = []
    stats = {}
    try:
        for round_idx in range(MAX_TOOL_ROUNDS + 1):
            allow_tools = round_idx < MAX_TOOL_ROUNDS
            pending_calls = []
            round_text = ""
            for ev in _iter_llm_events(llm.chat_stream(messages, tools=agent_tools.TOOL_SPECS if allow_tools else None)):
                if ev["type"] == "heartbeat":
                    yield _sse("ping", {"stage": ev.get("stage"), "elapsed_ms": round((time.time() - t0) * 1000)})
                    continue
                if ev["type"] == "token":
                    round_text += ev["text"]
                    piece = refstream.feed(guard.feed(ev["text"]))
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
                result = agent_tools.run_tool(name, raw_args, question=q)
                # 兜底纠正后以实际执行的参数为准回报前端，避免 UI 显示 kind=post 却看到视频数据
                if name == "hot_content" and isinstance(result, dict) and result.get("kind"):
                    raw_args = {**(raw_args if isinstance(raw_args, dict) else {}), "kind": result["kind"]}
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

    tail = refstream.feed(guard.flush())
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
