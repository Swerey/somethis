"""审核引擎：调用识别服务 /predict，带超时与容错兜底"""
import http.client
import json
import threading
import time

from config import AUDIT_SERVICE_URL, AUDIT_SERVICE_TIMEOUT

# M6：识别服务地址集中到 config（默认 http://127.0.0.1:8000）
SERVICE_BASE_URL = AUDIT_SERVICE_URL
SERVICE_PATH = "/predict" if not SERVICE_BASE_URL.endswith("/") else "predict"
SERVICE_URL = SERVICE_BASE_URL + "/predict"
TIMEOUT = AUDIT_SERVICE_TIMEOUT

# 模型调用延迟采样（最近 100 次，供健康度统计）
MODEL_LATENCIES = []

# 长连接：线程局部 HTTPConnection，避免每次调用重建 TCP（S1 推理加速）
_conn_local = threading.local()


def _host_port():
    base = SERVICE_BASE_URL.replace("http://", "").replace("https://", "")
    host, _, port = base.partition(":")
    return host, int(port) if port else 80


def _get_conn():
    conn = getattr(_conn_local, "conn", None)
    if conn is None:
        host, port = _host_port()
        conn = http.client.HTTPConnection(host, port, timeout=TIMEOUT)
        _conn_local.conn = conn
    return conn


def _reset_conn():
    conn = getattr(_conn_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _conn_local.conn = None


# ---- 服务可用性快速探测（TTL 缓存）----
# 目的：识别服务离线时，弹幕/评论发送链路过去要等满 TIMEOUT（或路由层硬超时约 2s）
# 才拿到 None 并降级。这里用一次 0.1s 的 HTTP 探活 + 10s 缓存，让离线期间的请求
# 直接快速失败走 fail-closed 降级；服务恢复后缓存过期自动重新探活，10s 内回到正常审核。
PROBE_TTL_SECONDS = 10.0     # 探测结果缓存有效期（秒）
PROBE_TIMEOUT_SECONDS = 0.08  # 单次探测硬超时（秒），留余量保证不阻塞主请求超过 100ms

_probe_lock = threading.Lock()
# updated_at=0 表示"尚未探测过"，此时视为可用（走原有链路，由 predict 自行失败并回写）
_probe_state = {"available": True, "updated_at": 0.0}


def _probe_once() -> bool:
    """服务探活：0.1s 内对 /health 发起一次 HTTP 请求。

    只要能拿到任意 HTTP 响应（含 404/5xx）就说明服务进程活着；
    连接被拒或 100ms 内无响应（含"端口在但服务挂死"）一律判定不可用。
    单次耗时上限 PROBE_TIMEOUT_SECONDS，绝不会阻塞主请求超过 100ms。
    """
    host, port = _host_port()
    conn = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=PROBE_TIMEOUT_SECONDS)
        conn.request("GET", "/health")
        conn.getresponse()
        return True
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass



def is_service_available(force: bool = False) -> bool:
    """识别服务是否可用（结果缓存 PROBE_TTL_SECONDS 秒）。

    - 缓存新鲜：直接返回，零网络开销；
    - 缓存过期或 force=True：做一次 TCP 探测并回写缓存；
    - 双检锁保证并发请求只触发一次真实探测，避免探测风暴。
    """
    if not force:
        updated_at = _probe_state["updated_at"]
        if updated_at and (time.monotonic() - updated_at) < PROBE_TTL_SECONDS:
            return _probe_state["available"]

    with _probe_lock:
        if not force:
            updated_at = _probe_state["updated_at"]
            if updated_at and (time.monotonic() - updated_at) < PROBE_TTL_SECONDS:
                return _probe_state["available"]
        available = _probe_once()
        _probe_state["available"] = available
        _probe_state["updated_at"] = time.monotonic()
        return available


def service_available_cached() -> bool:
    """只读缓存，不做任何探测（供路由层零开销决定超时预算）。

    尚未探测过时返回 True（保持原有 P0-2 超时口径）。
    """
    updated_at = _probe_state["updated_at"]
    if not updated_at:
        return True
    if (time.monotonic() - updated_at) >= PROBE_TTL_SECONDS:
        return True  # 缓存已过期，不做结论，交回正常链路
    return _probe_state["available"]


def mark_service_status(available: bool) -> bool:
    """回写可用性缓存（predict 结果、探测结果、测试均可用）"""
    with _probe_lock:
        _probe_state["available"] = bool(available)
        _probe_state["updated_at"] = time.monotonic()
    return bool(available)


def refresh_service_status() -> bool:
    """强制刷新探测结果（对外可测试接口），返回最新可用性"""
    return is_service_available(force=True)


def reset_service_probe() -> None:
    """清空探测缓存（测试用）：下一次 is_service_available() 会重新探活"""
    with _probe_lock:
        _probe_state["available"] = True
        _probe_state["updated_at"] = 0.0



def predict(texts: list[str]):
    """调用识别服务批量预测。

    返回 {"results": [...], "latency_ms": ...}；
    服务不可达/超时/异常时返回 None（由 pipeline 做容错兜底）。
    """
    if not texts:
        return None
    # 探测缓存在 TTL 内已认定服务不可用 → 直接快速失败（<1ms），
    # 让 pipeline 立即走 fail-closed 暂缓待审，不再发起必然失败的 HTTP 请求。
    if not is_service_available():
        return None
    payload = json.dumps({"texts": texts}).encode("utf-8")
    conn = _get_conn()
    t0 = time.perf_counter()
    try:
        conn.request("POST", SERVICE_PATH, body=payload,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            _reset_conn()
            mark_service_status(False)
            return None
        data = json.loads(body.decode("utf-8"))
        data["latency_ms"] = round((time.perf_counter() - t0) * 1000, 3)
        MODEL_LATENCIES.append(data["latency_ms"])
        if len(MODEL_LATENCIES) > 100:
            MODEL_LATENCIES.pop(0)
        mark_service_status(True)
        return data
    except Exception as exc:
        # 容错：不因识别服务故障导致平台崩溃；同时回写缓存，后续 10s 内快速降级
        _reset_conn()
        mark_service_status(False)
        return None



def health() -> bool:
    """探测识别服务是否在线"""
    host, port = _host_port()
    try:
        conn = http.client.HTTPConnection(host, port, timeout=0.5)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        ok = resp.status == 200
        conn.close()
        return ok
    except Exception:
        return False
