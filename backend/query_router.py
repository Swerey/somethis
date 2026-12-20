"""QueryRouter：统一输入框的意图路由（零依赖、纯规则，可后续换成本地 LLM 判定）

作用：用户只面对一个输入框，由本模块判断这句话该走哪条链路——
  search  → FTS5 全文检索，直接给结果列表（关键词式输入）
  chat    → 需要组织语言回答，进入对话链路（问句式输入）
  chat 且 need_retrieval=True → 先检索再作答，避免模型凭空编造平台内容

为什么先用规则而不是模型：
  1) P3 的本机 LLM 尚未部署，规则版现在就能跑通整条交互链路；
  2) 规则判定耗时微秒级，不受显存/模型加载影响；
  3) LLM 就位后可把 route() 内部替换为模型打分，对外契约不变，前端无需改。

判定依据是可解释的信号累加，每个信号都记在 reasons 里，便于调参与排查。
"""
import re

ROUTE_SEARCH = "search"
ROUTE_CHAT = "chat"

# 疑问词：出现即强烈暗示"要一个答案"而非"要一批结果"
_QUESTION_WORDS = (
    "怎么", "如何", "为什么", "为啥", "是什么", "什么是", "什么样",
    "有哪些", "哪个", "哪些", "多少", "多久", "多大", "几次",
    "什么时候", "什么时间", "几号", "哪天", "几月", "几点", "多少钱",
    "是否", "能不能", "可不可以", "会不会", "有没有", "行不行",
    "怎么样", "怎么办", "值得吗", "值得买", "值得入", "靠谱吗", "好用吗",
    "是什么", "是谁", "是哪", "在哪", "哪里", "用什么",
    "求推荐", "推荐一下", "对比", "区别", "差别", "哪个好", "哪个更好",
)
# 显性需求表达：用户还没想好关键词，要的是被引导而非被检索
_DEMAND_WORDS = ("想换", "想买", "想找", "想要", "需要", "打算", "考虑")
# 祈使/请求：用户在要一个加工后的结论
_REQUEST_WORDS = (
    "帮我", "帮忙", "给我", "替我", "找一下", "查一下", "搜一下",
    "总结", "概括", "解释", "介绍一下", "说说", "讲讲", "告诉我",
    "分析", "评价", "点评", "梳理", "整理",
    "推荐", "挑几个", "选几个", "来几个", "来点",
)
# 语气助词结尾
_TAIL_PARTICLES = ("吗", "呢", "吧", "么")
# 人称：自然语言对话特征
_PERSONAL = ("你", "我", "我的", "你觉得", "你们")
# 寒暄语：单独成词时判为对话，无需检索
_GREETINGS = {"你好", "您好", "hi", "hello", "在吗", "在不在",
              "早", "早上好", "晚上好", "谢谢", "谢了", "嗨"}
# 内容实体：平台内可检索的对象类型词，用于判断是否需要先检索
_ENTITY_HINTS = (
    "视频", "帖子", "直播", "弹幕", "用户", "评论", "番剧", "游戏",
    "手机", "数码", "体育", "影视", "科技", "生活", "排行", "榜单",
)

# 中文停用词：从问句里剥离后，剩下的才是可检索关键词
_STOPWORDS = (
    "的", "了", "吗", "呢", "吧", "啊", "是", "在", "有", "和", "与",
    # 长词必须排在单字前面（替换时按长度降序），否则"什么时候"会被拆成"时候"
    "什么时候", "什么时间", "什么时候发售", "时候", "几号", "哪天", "几月",
    "怎么", "如何", "为什么", "为啥", "什么", "哪些", "哪个", "多少",
    "能不能", "可不可以", "会不会", "有没有", "是否", "请问", "帮我",
    "我想", "我要", "想", "要", "请", "一下", "这个", "那个", "哪个好",
    "推荐", "告诉我", "说说", "介绍一下", "总结", "你", "我",
    "谁", "哪", "咋", "这么", "那么",
)


def _extract_terms(q: str) -> str:
    """剥离疑问/停用成分，抽出可用于检索的实词串。"""
    s = q
    for w in sorted(_STOPWORDS, key=len, reverse=True):
        s = s.replace(w, " ")
    s = re.sub(r"[，。！？、,.!?~…\s]+", " ", s).strip()
    return s


def route(q: str) -> dict:
    """判定输入该走检索还是对话。

    返回：
      route            search / chat
      confidence       0~1，信号越密集越确定
      reasons          命中的信号说明，便于调试与前端提示
      need_retrieval   chat 场景下是否需要先查平台内容
      search_terms     提取出的检索词（chat 且需检索时用）
    """
    q = (q or "").strip()
    if not q:
        return {"route": ROUTE_SEARCH, "confidence": 0.0, "reasons": ["空输入"],
                "need_retrieval": False, "search_terms": ""}

    # 0) 寒暄语：不该走检索，也不必查站内内容，直接交给对话层
    if q.lower().strip("!！~。 ") in _GREETINGS:
        return {"route": ROUTE_CHAT, "confidence": 0.95, "score": 0.0,
                "reasons": ["寒暄语"], "need_retrieval": False, "search_terms": ""}

    score = 0.0
    reasons = []

    # 1) 结尾问号：最强的单信号
    if re.search(r"[?？]\s*$", q):
        score += 3.0
        reasons.append("以问号结尾")

    # 2) 疑问词
    hit_q = [w for w in _QUESTION_WORDS if w in q]
    if hit_q:
        score += 3.0
        reasons.append("疑问词：" + "、".join(hit_q[:3]))

    # 3) 祈使/请求
    hit_r = [w for w in _REQUEST_WORDS if w in q]
    if hit_r:
        score += 3.0
        reasons.append("请求词：" + "、".join(hit_r[:3]))

    # 3.5) 显性需求表达
    hit_d = [w for w in _DEMAND_WORDS if w in q]
    if hit_d:
        score += 3.0
        reasons.append("需求词：" + "、".join(hit_d[:2]))

    # 4) 语气助词结尾
    if q.endswith(_TAIL_PARTICLES):
        score += 2.0
        reasons.append("句末语气词")

    # 5) 人称代词：口语化表达
    hit_p = [w for w in _PERSONAL if w in q]
    if hit_p:
        score += 1.0
        reasons.append("含人称：" + "、".join(hit_p[:2]))

    # 6) 句子长度：长句基本是自然语言，短词基本是关键词
    n = len(q)
    if n > 8:
        score += 2.0
        reasons.append(f"长句（{n} 字）")
    elif n <= 6:
        score -= 1.0
        reasons.append(f"短词（{n} 字）")

    verdict = ROUTE_CHAT if score >= 3.0 else ROUTE_SEARCH
    confidence = min(0.99, abs(score) / 6.0 + 0.35) if score != 0 else 0.4

    # chat 场景判断是否需要先检索平台内容
    terms = _extract_terms(q)
    need_retrieval = False
    if verdict == ROUTE_CHAT:
        # 抽出的实词足够长，或命中平台内容实体词，说明答案可能要落到站内数据
        has_entity = any(w in q for w in _ENTITY_HINTS)
        if len(terms) >= 2 or has_entity:
            need_retrieval = True
            reasons.append("回答前需检索站内内容")

    return {
        "route": verdict,
        "confidence": round(confidence, 2),
        "score": round(score, 1),
        "reasons": reasons,
        "need_retrieval": need_retrieval,
        "search_terms": terms,
    }


if __name__ == "__main__":
    samples = [
        "GTA6", "影之刃", "库里 三分", "iphone", "游戏",
        "GTA6 什么时候发售？", "影之刃零值得买吗", "库里为什么三分这么准",
        "帮我推荐几款续航好的手机", "这个世界赛冠军是谁",
        "你好", "介绍一下这个平台", "有哪些数码区的视频",
        "想换台续航好的手机", "PS5 和 Xbox 怎么选",
    ]
    for s in samples:
        r = route(s)
        print(f"{s:<24} -> {r['route']:<6} conf={r['confidence']:<5} "
              f"retr={str(r['need_retrieval']):<5} | {'; '.join(r['reasons'])}")
