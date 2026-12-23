"""P3 本地大模型对话：Ollama 后端封装（完全离线，不调用任何第三方云服务）

- 模型：qwen2.5:7b-instruct-q4_K_M（4bit 量化，约 4.7GB）
- 服务：本机 Ollama（默认 127.0.0.1:11434），独立进程运行，与平台进程隔离
- 能力：流式生成、函数调用（tools）、上下文裁剪、显存 / 上下文参数控制
- 模型文件位置由 OLLAMA_MODELS 指定（本机为 D:\\ollama\\models）

设计原则：只走本机 HTTP，禁一切云接口；模型不可用时降级为纯检索依据展示。
"""
import json
import logging
import os

import requests

logger = logging.getLogger("llm")

OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
LLM_MODEL = os.environ.get("AGENT_LLM_MODEL", "qwen2.5:7b-instruct-q4_K_M")
# 4bit 7B 在 8GB 显存上，上下文给 4096：B3 系统提示 + 5 条检索依据 + 最近 6 轮
# 实测约 2100~2300 tokens，2048 会触发 Ollama 400 超上下文；4096 的 KV cache
# 约 235MB，与 4.6GB 模型合计仍在 8GB 显存内，再大则易被 WDDM 溢出到内存
NUM_CTX = int(os.environ.get("AGENT_NUM_CTX", "4096"))
NUM_PREDICT = int(os.environ.get("AGENT_NUM_PREDICT", "600"))
TEMPERATURE = float(os.environ.get("AGENT_TEMPERATURE", "0.3"))
# 尽量全量上 GPU；显存不足时由 Ollama 自行分层回落
NUM_GPU = int(os.environ.get("AGENT_NUM_GPU", "99"))
# 模型驻留时间，过长会长期占用显存影响游戏/其他 GPU 任务
KEEP_ALIVE = os.environ.get("AGENT_KEEP_ALIVE", "10m")
CONNECT_TIMEOUT = 3
READ_TIMEOUT = 180


class LLMNotReady(RuntimeError):
    """本地模型未就绪（Ollama 未启动 / 模型未拉取）"""


def _url(path: str) -> str:
    return f"{OLLAMA_HOST}{path}"


def available() -> bool:
    """Ollama 服务是否在运行"""
    try:
        r = requests.get(_url("/api/version"), timeout=CONNECT_TIMEOUT)
        return r.status_code == 200
    except Exception:
        return False


def model_present() -> bool:
    """目标模型是否已拉取到本地"""
    try:
        r = requests.get(_url("/api/tags"), timeout=CONNECT_TIMEOUT)
        if r.status_code != 200:
            return False
        names = [m.get("name", "") for m in (r.json().get("models") or [])]
        return any(n == LLM_MODEL or n.split(":")[0] == LLM_MODEL.split(":")[0] for n in names)
    except Exception:
        return False


def is_ready() -> bool:
    return available() and model_present()


def status() -> dict:
    """给 /api/agent/status 用的自检快照"""
    info = {"host": OLLAMA_HOST, "model": LLM_MODEL, "num_ctx": NUM_CTX, "service_up": False, "model_present": False, "loaded": []}
    try:
        r = requests.get(_url("/api/version"), timeout=CONNECT_TIMEOUT)
        info["service_up"] = r.status_code == 200
        info["version"] = r.json().get("version")
    except Exception as e:
        info["error"] = str(e)
        return info
    try:
        r = requests.get(_url("/api/tags"), timeout=CONNECT_TIMEOUT)
        names = [m.get("name", "") for m in (r.json().get("models") or [])]
        info["model_present"] = any(n == LLM_MODEL or n.split(":")[0] == LLM_MODEL.split(":")[0] for n in names)
        info["installed"] = names
    except Exception as e:
        info["error"] = str(e)
    try:
        r = requests.get(_url("/api/ps"), timeout=CONNECT_TIMEOUT)
        models = r.json().get("models") or []
        info["loaded"] = [m.get("name") for m in models]
        if models:
            m0 = models[0]
            vram = m0.get("size_vram") or 0
            size = m0.get("size") or 0
            info["vram_bytes"] = vram
            info["size_bytes"] = size
            # size_vram 占总 size 的比例反映 GPU 占比，100% 即全量上卡
            info["gpu_percent"] = round(vram * 100.0 / size, 1) if size else 0.0
            info["processor"] = ("100% GPU" if size and vram >= size * 0.98
                                 else "100% CPU" if vram == 0 else f"{info['gpu_percent']}% GPU")
            info["context"] = m0.get("context_length") or m0.get("context")
    except Exception:
        pass
    return info


def warmup(block: bool = False) -> dict:
    """预热：把模型载入显存（首次约 5-20 秒）。block=False 时仍在后台线程调用方处理。"""
    if not available():
        return {"ok": False, "detail": "ollama service down"}
    if not model_present():
        return {"ok": False, "detail": f"model {LLM_MODEL} not pulled"}
    payload = {
        "model": LLM_MODEL,
        "messages": [{"role": "user", "content": "你好"}],
        "stream": False,
        "options": {"num_ctx": NUM_CTX, "num_predict": 8, "temperature": 0},
        "keep_alive": KEEP_ALIVE,
    }
    try:
        r = requests.post(_url("/api/chat"), json=payload, timeout=(CONNECT_TIMEOUT, 180))
        r.raise_for_status()
        return {"ok": True, "detail": "model loaded", "model": LLM_MODEL}
    except Exception as e:
        logger.warning("LLM 预热失败: %s", e)
        return {"ok": False, "detail": str(e)}


def trim_messages(messages, max_turns: int = 6, max_chars: int = 8000):
    """上下文裁剪：保留 system 与最近 max_turns 轮对话，总字符数上限 max_chars。

    平台是本地 7B 模型，上下文过长会拖慢首字延迟，这里做硬约束。
    """
    if not messages:
        return []
    system = [m for m in messages if m.get("role") == "system"]
    others = [m for m in messages if m.get("role") != "system"]
    # 一轮 = user + assistant，最多 2*max_turns 条
    others = others[-max_turns * 2:]
    out = system[:1] + others
    # 从后往前累计字符，超限则丢最老的一条
    total = sum(len(m.get("content") or "") for m in out)
    while total > max_chars and len(out) > len(system) + 1:
        dropped = out.pop(len(system))
        total -= len(dropped.get("content") or "")
    return out


def chat_stream(messages, tools=None):
    """流式对话，逐块产出事件字典。

    yield {"type": "token", "text": "..."}         增量文本
    yield {"type": "tool_calls", "calls": [...]}   模型请求调用工具（本轮无文本时出现）
    yield {"type": "done", "stats": {...}}         本轮结束，附生成速度等指标
    """
    if not available():
        raise LLMNotReady("Ollama 服务未启动（127.0.0.1:11434 不可达）")
    if not model_present():
        raise LLMNotReady(f"本地模型 {LLM_MODEL} 未就绪")

    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "stream": True,
        "options": {
            "num_ctx": NUM_CTX,
            "num_predict": NUM_PREDICT,
            "temperature": TEMPERATURE,
            "top_p": 0.9,
            "repeat_penalty": 1.1,
            # 7B 4bit 全量放 GPU，避免部分层落 CPU 造成 token/s 骤降
            "num_gpu": NUM_GPU,
        },
        "keep_alive": KEEP_ALIVE,
    }
    if tools:
        payload["tools"] = tools

    stats = {}
    with requests.post(_url("/api/chat"), json=payload, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)) as resp:
        if resp.status_code != 200:
            detail = resp.text[:300]
            raise LLMNotReady(f"Ollama 返回 {resp.status_code}: {detail}")
        for raw in resp.iter_lines(decode_unicode=False):
            if not raw:
                continue
            try:
                chunk = json.loads(raw.decode("utf-8", "ignore"))
            except Exception:
                continue
            msg = chunk.get("message") or {}
            text = msg.get("content") or ""
            if text:
                yield {"type": "token", "text": text}
            calls = msg.get("tool_calls") or []
            if calls:
                yield {"type": "tool_calls", "calls": calls}
            if chunk.get("done"):
                eval_count = chunk.get("eval_count") or 0
                eval_ns = chunk.get("eval_duration") or 0
                stats = {
                    "eval_count": eval_count,
                    "prompt_eval_count": chunk.get("prompt_eval_count") or 0,
                    "total_duration_ms": round((chunk.get("total_duration") or 0) / 1e6, 1),
                    "tokens_per_sec": round(eval_count / (eval_ns / 1e9), 2) if eval_ns else None,
                    "model": LLM_MODEL,
                }
                yield {"type": "done", "stats": stats}
                return
    yield {"type": "done", "stats": stats}
