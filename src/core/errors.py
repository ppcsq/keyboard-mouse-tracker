# -*- coding: utf-8 -*-
"""错误与降级约定（架构 §6、§11）。

统一四态语义，所有模块的 snapshot()["state"] 只能取这四个值之一。
"""

STATE_OK = "ok"
STATE_DEGRADED = "degraded"
STATE_DISABLED = "disabled"
STATE_ERROR = "error"

VALID_STATES = (STATE_OK, STATE_DEGRADED, STATE_DISABLED, STATE_ERROR)


class KeyboardMouseTrackerError(Exception):
    """本项目所有自定义异常的基类。"""


class ConfigError(KeyboardMouseTrackerError):
    """配置无法读取或结构非法。调用方应退回内置默认值，而不是中断启动。"""


class PlatformError(KeyboardMouseTrackerError):
    """Win32 调用失败或返回了明显不合理的值。"""


class ModuleLoadError(KeyboardMouseTrackerError):
    """模块导入失败。main 应记录后跳过，不得阻断其他模块。"""


def normalize_state(value, default=STATE_OK):
    """把任意输入收敛到四态，避免 UI 收到非法状态。"""
    return value if value in VALID_STATES else default
