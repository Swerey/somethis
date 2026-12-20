# -*- coding: utf-8 -*-
"""pytest 全局初始化：保证测试全程使用临时库，不污染 data/hupu.db

存在的必要性：
    项目里除 tests/test_smoke.py 外还有 temp/test_smart.py 等脚本，它们在
    pytest 收集阶段就会被 import，并且会 `import main` / `import db`。
    backend/config.py 的 DATABASE_PATH 是在模块导入时读取 HUPU_DB_PATH 的，
    一旦这些模块先被导入，DATABASE_PATH 就被固定为真实库 data/hupu.db，
    tests/test_smoke.py 模块内再设置 os.environ["HUPU_DB_PATH"] 已经来不及，
    冒烟测试会直接跑在真实库上（表现为「用户名已存在」400，随后 admin token
    拿不到导致后续用例级联失败）。

    根 conftest.py 由 pytest 在所有测试模块收集之前加载，是唯一能"抢在
    backend/config.py 导入之前"设置环境变量的位置。
"""
import os
import shutil
import sys
import tempfile

_ROOT = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.join(_ROOT, "backend")

# 1) 临时库：必须在任何 backend 模块导入之前写入环境变量
_TMP_DIR = tempfile.mkdtemp(prefix="hupu_pytest_")
_DB_PATH = os.path.join(_TMP_DIR, "pytest.db")
os.environ["HUPU_DB_PATH"] = _DB_PATH

# 2) 测试期固定单 worker，避免 Windows 下 uvicorn 多 worker 报 WinError 10022
os.environ.setdefault("PLATFORM_WORKERS", "1")

# 3) backend 目录加入 sys.path，测试模块可 `import main` / `from db import ...`
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """整个测试会话结束后清理临时库目录"""
    shutil.rmtree(_TMP_DIR, ignore_errors=True)
