# -*- coding: utf-8 -*-
"""时钟抽象（架构 §2、§6）。

模块约定了两种时间：
    - 墙钟（datetime）：跨天判定、CSV 时间列、首末次时间
    - 单调时钟（float）：间隔计算、活跃时长、KPM 滑窗

两者必须分开：墙钟会被用户改系统时间而不连续，单调时钟不会但无绝对意义。

模块通过构造参数 clock 注入，`clock.now()` 必须返回 datetime。
FakeClock 供离线测试在毫秒内推进数百秒，不依赖真实时间。
"""

from datetime import datetime, timedelta
import time


class Clock:
    """真实时钟。方法名 now / monotonic 与模块约定一致。"""

    __slots__ = ()

    def now(self):
        """本地墙钟。"""
        return datetime.now()

    def monotonic(self):
        """单调秒。Windows 上即 perf_counter，精度足够做间隔统计。"""
        return time.perf_counter()

    def today(self):
        return self.now().strftime("%Y-%m-%d")


class FakeClock:
    """可推进的假时钟，仅测试使用。

    单调时间与墙钟同步推进，保证"间隔"与"日期"两个维度不矛盾。
    """

    def __init__(self, start=None, monotonic_start=1000.0):
        self._wall = start or datetime(2026, 12, 10, 9, 0, 0)
        self._mono = float(monotonic_start)

    def now(self):
        return self._wall

    def monotonic(self):
        return self._mono

    def today(self):
        return self._wall.strftime("%Y-%m-%d")

    def advance(self, seconds):
        """同时推进两种时间，返回自身便于链式调用。"""
        self._wall += timedelta(seconds=float(seconds))
        self._mono += float(seconds)
        return self

    def set_now(self, value):
        """跨天测试：直接把墙钟挪到指定时刻，单调时间不变。"""
        if isinstance(value, str):
            value = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        self._wall = value
        return self
