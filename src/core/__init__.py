# -*- coding: utf-8 -*-
"""core：公共底座。模块 agent 只读，不得修改（架构 §3.1）。"""

from .bus import EventBus
from .clock import Clock, FakeClock
from .config import Config, GLOBAL_DEFAULTS, SCHEMA_VERSION
from .errors import (STATE_DEGRADED, STATE_DISABLED, STATE_ERROR, STATE_OK,
                     ConfigError, KeyboardMouseTrackerError, ModuleLoadError,
                     PlatformError, VALID_STATES, normalize_state)
from .logs import setup as setup_logging
from .storage import Storage

__all__ = [
    "EventBus", "Clock", "FakeClock",
    "Config", "GLOBAL_DEFAULTS", "SCHEMA_VERSION",
    "Storage", "setup_logging",
    "STATE_OK", "STATE_DEGRADED", "STATE_DISABLED", "STATE_ERROR",
    "VALID_STATES", "normalize_state",
    "KeyboardMouseTrackerError", "ConfigError", "PlatformError", "ModuleLoadError",
]
