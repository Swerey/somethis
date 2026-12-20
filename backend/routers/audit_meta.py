"""审核服务状态接口。

修复（第二项）：此前前端只有「提交之后」才知道审核服务离线，用户发帖/评论/弹幕前
完全无从知晓。这里提供只读探活接口，供页面加载时查询并常驻展示提示条。

复用 audit.engine.service_available_cached()（带 TTL 缓存），不做额外网络请求放大。
"""

from fastapi import APIRouter

from audit import engine

router = APIRouter()

_OFFLINE_MESSAGE = "识别服务暂不可用，内容将暂缓待审，人工复核通过后展示"
_ONLINE_MESSAGE = "审核服务在线，内容按规则实时判定"


@router.get("/status")
def audit_status():
    """返回审核识别服务是否可用。探活异常一律按不可用处理，绝不静默假装正常。"""
    available = False
    try:
        # 必须是真实探活：service_available_cached() 是“只读缓存、无缓存时乐观返回 True”，
        # 用它会让离线提示永远不出现。is_service_available() 探测上限 100ms 且有 10s 缓存。
        available = bool(engine.is_service_available())
    except Exception:
        available = False
    return {
        "available": available,
        "degraded": not available,
        "message": _ONLINE_MESSAGE if available else _OFFLINE_MESSAGE,
    }
