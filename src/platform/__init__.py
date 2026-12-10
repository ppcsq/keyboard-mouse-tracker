# -*- coding: utf-8 -*-
"""platform：Win32 平台能力（总 agent 维护，模块只读）。

PlatformContext 是模块拿到的唯一平台入口。模块不得自行 ctypes 调 GetCursorPos /
GetAsyncKeyState 之外的底层协商，也不得自行安装钩子。

HookHost 与 RawInput 按架构 §3.0 决策**当前不建**：
    - 二者只在 hook 模式 / high_precision 模式下被需要
    - 建了不用会引入消息循环与设备过滤的复杂度，且平白多一个线程
占位字段保持 None，模块据此判定"底座未提供"，走降级路径。
"""

from .screen import ScreenInfo, probe as probe_screen

HOOKHOST_DEFERRED = (
    "platform/hookhost.py 未落地：架构 §3.0 已决策当前不建。"
    "需要滚轮统计、注入过滤或钩子精度时再启用"
)
RAWINPUT_DEFERRED = (
    "platform/rawinput.py 未落地：仅 mouse_move 的 high_precision 模式需要"
)


class PlatformContext:
    """传给每个模块的平台句柄集合。字段缺失即为"能力不可用"。"""

    __slots__ = ("screen", "hookhost", "rawinput", "hooks_alive")

    def __init__(self, screen=None, hookhost=None, rawinput=None, hooks_alive=False):
        self.screen = screen
        self.hookhost = hookhost
        self.rawinput = rawinput
        self.hooks_alive = bool(hooks_alive)

    # 供模块显式探测，避免它去猜属性名
    def hook_available(self):
        return self.hookhost is not None and self.hooks_alive

    def rawinput_available(self):
        return self.rawinput is not None

    def describe(self):
        return {
            "screen": self.screen.describe() if self.screen else "不可用",
            "hook_available": self.hook_available(),
            "rawinput_available": self.rawinput_available(),
            "hook_note": HOOKHOST_DEFERRED,
        }


__all__ = ["PlatformContext", "ScreenInfo", "probe_screen",
           "HOOKHOST_DEFERRED", "RAWINPUT_DEFERRED"]
