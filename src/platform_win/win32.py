# -*- coding: utf-8 -*-
"""Win32 绑定（架构 §12：统一 ctypes，不用 pywin32）。

只做两件事：声明签名、包一层安全调用。任何业务判断都在 screen.py 或模块里。

全部函数在非 Windows 或调用失败时返回 None / 0，绝不抛异常惊动采集线程。
"""

import ctypes
import sys

IS_WINDOWS = sys.platform == "win32"

# -- SystemMetrics 索引 ------------------------------------------------------
SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SM_CMONITORS = 80

# -- GetDeviceCaps 索引 ------------------------------------------------------
HORZSIZE = 4
VERTSIZE = 6
HORZRES = 8
VERTRES = 10
LOGPIXELSX = 88

# -- 鼠标按键 VK（B 模块与屏幕度量共用）-------------------------------------
VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
VK_MBUTTON = 0x04
VK_XBUTTON1 = 0x05
VK_XBUTTON2 = 0x06

_dpi_done = False

if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetCursorPos.restype = ctypes.c_int
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.GetDoubleClickTime.argtypes = []
    user32.GetDoubleClickTime.restype = ctypes.c_uint
    gdi32.GetDeviceCaps.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.GetDeviceCaps.restype = ctypes.c_int
    kernel32.GetTickCount64.argtypes = []
    kernel32.GetTickCount64.restype = ctypes.c_ulonglong
else:                                    # 非 Windows：保留同名占位，便于测试导入
    POINT = None
    user32 = gdi32 = kernel32 = None


def enable_dpi_awareness():
    """进程级 DPI 感知。必须在使用任何坐标之前调用一次。

    不调用时，Windows 会对进程做 DPI 虚拟化：GetCursorPos 返回逻辑坐标，
    与屏幕物理像素不一致，屏幕行程换算会整体偏小。此函数幂等。
    """
    global _dpi_done
    if _dpi_done or not IS_WINDOWS:
        return _dpi_done
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness(2)         # 2 = PER_MONITOR_DPI_AWARE
        _dpi_done = True
    except Exception:
        try:
            user32.SetProcessDPIAware()
            _dpi_done = True
        except Exception:
            _dpi_done = False
    return _dpi_done


def get_cursor_pos():
    """当前光标物理像素坐标。失败返回 None。

    只读，不调用 SetCursorPos —— 采集绝不允许移动用户光标。
    """
    if not IS_WINDOWS:
        return None
    pt = POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return pt.x, pt.y


def get_system_metrics(index):
    if not IS_WINDOWS:
        return 0
    return int(user32.GetSystemMetrics(index))


def get_async_key_state(vk):
    """高字节位 0x8000 表示当前按下。返回原始值，由模块自行取位。"""
    if not IS_WINDOWS:
        return 0
    return int(user32.GetAsyncKeyState(int(vk)))


def get_double_click_time():
    if not IS_WINDOWS:
        return 500
    value = int(user32.GetDoubleClickTime())
    return value if value > 0 else 500


def get_device_caps(index):
    """取主显示器物理尺寸/分辨率（mm 与 px）。失败返回 0。"""
    if not IS_WINDOWS:
        return 0
    hdc = user32.GetDC(None)
    if not hdc:
        return 0
    try:
        return int(gdi32.GetDeviceCaps(hdc, int(index)))
    finally:
        user32.ReleaseDC(None, hdc)


def get_tick_count64():
    """开机以来的毫秒数（64 位，不溢出）。"""
    if not IS_WINDOWS:
        return 0
    return int(kernel32.GetTickCount64())
