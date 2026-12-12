# -*- coding: utf-8 -*-
"""Raw Input 采集源（架构 §3.0）。

作用：
    取鼠标硬件的**原始位移 counts**，绕过系统指针加速。手部距离唯一的可信来源：
        hand_m = counts / dpi * 25.4 / 1000
    GetCursorPos 给的是屏幕坐标 px，受指针加速影响，算不出手部行程。

线程模型：
    独立 daemon 线程创建 message-only 窗口并注册 RAWINPUTDEVICE；收到 WM_INPUT
    在回调里累加 counts。采集线程每帧调 take() 取走并清零。
    本文件只管计数，不判断业务、不碰落盘、不认识 mouse 模块。

硬约束：
    - 非 Windows 或注册失败时 start() 返回 False 并写 error，**绝不抛异常**
    - 只累加真实鼠标设备：虚拟 HID 总线会报"没动鼠标但距离在涨"，必须过滤
    - WM_INPUT 回调里只做一次 hypot + 一次加锁，不做任何 I/O
    - 注册失败不算致命：上层按 degraded 处理，采集照常走 GetCursorPos
"""

import ctypes
import math
import os
import sys
import threading
import time

from .win32 import IS_WINDOWS, POINT, kernel32, user32

# -- 消息 --------------------------------------------------------------------
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_INPUT = 0x00FF

# -- GetRawInputData ---------------------------------------------------------
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
RIDEV_INPUTSINK = 0x00000100       # 后台也能收到，不需要窗口有焦点
RIM_TYPEMOUSE = 0

# 会产生鼠标事件的虚拟总线，必须排除，否则会出现"没动鼠标但距离增长"。
# 代价是真的挂在 ROOT\ 下的设备会被误过滤，所以 --rawinput 诊断会打印真实设备名。
VIRTUAL_DEVICE_MARKERS = (
    "TENCENTMYAPPSHIDBUS",
    "EDGEONEVIRTUALBUS",
    "ROOT\\",
    "SWD\\",
)


if IS_WINDOWS:

    class RAWINPUTDEVICE(ctypes.Structure):
        _fields_ = [
            ("usUsagePage", ctypes.c_ushort),
            ("usUsage", ctypes.c_ushort),
            ("dwFlags", ctypes.c_uint),
            ("hwndTarget", ctypes.c_void_p),
        ]

    class RAWINPUTDEVICELIST(ctypes.Structure):
        _fields_ = [("hDevice", ctypes.c_void_p), ("dwType", ctypes.c_uint)]

    class RAWINPUTHEADER(ctypes.Structure):
        _fields_ = [
            ("dwType", ctypes.c_uint),
            ("dwSize", ctypes.c_uint),
            ("hDevice", ctypes.c_void_p),
            ("wParam", ctypes.c_size_t),
        ]

    class RAWMOUSE(ctypes.Structure):
        # usFlags(2) + 对齐(2) + union(4) + ulRawButtons + lLastX + lLastY + ulExtra
        _fields_ = [
            ("usFlags", ctypes.c_ushort),
            ("_pad", ctypes.c_ushort),
            ("ulButtons", ctypes.c_ulong),
            ("ulRawButtons", ctypes.c_ulong),
            ("lLastX", ctypes.c_long),
            ("lLastY", ctypes.c_long),
            ("ulExtraInformation", ctypes.c_ulong),
        ]

    class RAWINPUT(ctypes.Structure):
        _fields_ = [("header", RAWINPUTHEADER), ("mouse", RAWMOUSE)]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("message", ctypes.c_uint),
            ("wParam", ctypes.c_size_t),
            ("lParam", ctypes.c_ssize_t),
            ("time", ctypes.c_uint),
            ("pt", POINT),
        ]

    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
                                 ctypes.c_size_t, ctypes.c_ssize_t)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint),
            ("style", ctypes.c_uint),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", ctypes.c_void_p),
            ("hIcon", ctypes.c_void_p),
            ("hCursor", ctypes.c_void_p),
            ("hbrBackground", ctypes.c_void_p),
            ("lpszMenuName", ctypes.c_wchar_p),
            ("lpszClassName", ctypes.c_wchar_p),
            ("hIconSm", ctypes.c_void_p),
        ]

    kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    kernel32.GetModuleHandleW.restype = ctypes.c_void_p
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = ctypes.c_ushort
    user32.CreateWindowExW.argtypes = [
        ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                      ctypes.c_size_t, ctypes.c_ssize_t]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE),
                                               ctypes.c_uint, ctypes.c_uint]
    user32.RegisterRawInputDevices.restype = ctypes.c_int
    user32.GetRawInputData.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                       ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint),
                                       ctypes.c_uint]
    user32.GetRawInputData.restype = ctypes.c_uint
    user32.GetRawInputDeviceList.argtypes = [ctypes.c_void_p,
                                             ctypes.POINTER(ctypes.c_uint),
                                             ctypes.c_uint]
    user32.GetRawInputDeviceList.restype = ctypes.c_uint
    user32.GetRawInputDeviceInfoW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                              ctypes.c_void_p,
                                              ctypes.POINTER(ctypes.c_uint)]
    user32.GetRawInputDeviceInfoW.restype = ctypes.c_uint
    user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), ctypes.c_void_p,
                                   ctypes.c_uint, ctypes.c_uint]
    user32.GetMessageW.restype = ctypes.c_int
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t
    user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                    ctypes.c_size_t, ctypes.c_ssize_t]
    user32.PostMessageW.restype = ctypes.c_int
    user32.DestroyWindow.argtypes = [ctypes.c_void_p]
    user32.DestroyWindow.restype = ctypes.c_int
    user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
    user32.UnregisterClassW.restype = ctypes.c_int


class RawInputSource:
    """Raw Input 采集源。对外只有 take() / start() / stop() / error。

    生命周期：
        source = RawInputSource()
        if source.start():   # 同步等待最多 timeout 秒，返回是否注册成功
            counts = source.take()      # 每帧调用，取走并清零
        source.stop()

    线程崩溃或注册失败只写 error，不抛异常；调用方据此降级。
    """

    def __init__(self):
        self.counts = 0.0
        self.started = False
        self.error = None
        self.allowed_devices = set()
        self.filtered_devices = []
        self._lock = threading.Lock()
        self._hwnd = None
        self._wndproc = None              # 必须持有引用，否则回调被 GC
        self._thread = None
        self._class_name = "KeyboardMouseTrackerRawInput_%d" % os.getpid()

    # -- 对外 ------------------------------------------------------------
    def take(self):
        """取出并清零累计 counts。无 Raw Input 时恒为 0。"""
        with self._lock:
            value = self.counts
            self.counts = 0.0
            return value

    def start(self, timeout=2.0):
        """启动采集线程并等待注册结果。非 Windows 或失败返回 False。"""
        if not IS_WINDOWS:
            self.error = "非 Windows 平台不支持 Raw Input"
            return False
        if self.started:
            return True
        self._thread = threading.Thread(target=self._run, name="rawinput", daemon=True)
        self._thread.start()
        deadline = time.time() + max(0.1, timeout)
        while time.time() < deadline:
            if self.started or self.error:
                break
            time.sleep(0.02)
        return self.started

    def stop(self, timeout=1.0):
        """关闭 message-only 窗口并结束消息循环。幂等。"""
        hwnd = self._hwnd
        if IS_WINDOWS and hwnd:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self.started = False
        self._thread = None
        self._hwnd = None

    def describe(self):
        """诊断信息：允许/过滤的设备清单，供托盘「诊断信息」使用。"""
        return {
            "available": IS_WINDOWS,
            "started": self.started,
            "error": self.error,
            "allowed": len(self.allowed_devices),
            "filtered": list(self.filtered_devices),
        }

    # -- 线程内部 ---------------------------------------------------------
    def _enumerate_devices(self):
        """枚举鼠标设备，返回 (允许的句柄集合, 被过滤的设备名列表)。

        枚举失败时返回空集合：此时不做设备过滤（宁可多收，也不要一个都收不到）。
        """
        size = ctypes.sizeof(RAWINPUTDEVICELIST)
        count = ctypes.c_uint(0)
        user32.GetRawInputDeviceList(None, ctypes.byref(count), size)
        if count.value == 0:
            return set(), []

        buf = (RAWINPUTDEVICELIST * count.value)()
        got = user32.GetRawInputDeviceList(ctypes.byref(buf), ctypes.byref(count), size)
        if got in (0, 0xFFFFFFFF):
            return set(), ["<枚举失败>"]

        allowed, filtered = set(), []
        for i in range(min(got, count.value)):
            dev = buf[i]
            if dev.dwType != RIM_TYPEMOUSE:
                continue
            need = ctypes.c_uint(0)
            user32.GetRawInputDeviceInfoW(dev.hDevice, RIDI_DEVICENAME, None,
                                          ctypes.byref(need))
            if need.value == 0:
                continue
            name_buf = ctypes.create_unicode_buffer(need.value + 2)
            user32.GetRawInputDeviceInfoW(dev.hDevice, RIDI_DEVICENAME, name_buf,
                                          ctypes.byref(need))
            upper = name_buf.value.upper()
            if any(marker in upper for marker in VIRTUAL_DEVICE_MARKERS):
                filtered.append(name_buf.value)
            else:
                allowed.add(dev.hDevice)
        return allowed, filtered

    def _run(self):
        try:
            self.allowed_devices, self.filtered_devices = self._enumerate_devices()

            self._wndproc = WNDPROC(
                lambda h, m, w, l: user32.DefWindowProcW(h, m, w, l))
            cls = WNDCLASSEXW()
            cls.cbSize = ctypes.sizeof(WNDCLASSEXW)
            cls.lpfnWndProc = self._wndproc
            cls.lpszClassName = self._class_name
            cls.hInstance = kernel32.GetModuleHandleW(None)
            if not user32.RegisterClassExW(ctypes.byref(cls)):
                self.error = "RegisterClassExW 失败 (err=%s)" % ctypes.get_last_error()
                return

            self._hwnd = user32.CreateWindowExW(
                0, self._class_name, "", 0, 0, 0, 0, 0,
                ctypes.c_void_p(-3),          # HWND_MESSAGE：只收消息，不显示
                None, cls.hInstance, None)
            if not self._hwnd:
                self.error = "CreateWindowExW 失败 (err=%s)" % ctypes.get_last_error()
                return

            rid = RAWINPUTDEVICE()
            rid.usUsagePage = 0x01                # Generic Desktop
            rid.usUsage = 0x02                    # Mouse
            rid.dwFlags = RIDEV_INPUTSINK         # 后台也能收到
            rid.hwndTarget = self._hwnd
            if not user32.RegisterRawInputDevices(
                    ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE)):
                self.error = ("RegisterRawInputDevices 失败 (err=%s)"
                              % ctypes.get_last_error())
                return

            self.started = True
            msg = MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_INPUT:
                    self._handle(msg.lParam)
                else:
                    user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:                   # 线程内不得把异常抛给解释器
            self.error = "Raw Input 线程异常: %r" % (exc,)
        finally:
            self.started = False
            hwnd = self._hwnd
            if IS_WINDOWS and hwnd:
                user32.DestroyWindow(hwnd)
                user32.UnregisterClassW(self._class_name, None)
                self._hwnd = None

    def _handle(self, lparam):
        """WM_INPUT：取出原始结构，交给 _accumulate。"""
        try:
            raw = RAWINPUT()
            size = ctypes.c_uint(ctypes.sizeof(RAWINPUT))
            got = user32.GetRawInputData(ctypes.c_void_p(lparam), RID_INPUT,
                                         ctypes.byref(raw), ctypes.byref(size),
                                         ctypes.sizeof(RAWINPUTHEADER))
            if got in (0, 0xFFFFFFFF):
                return
            self._accumulate(raw)
        except Exception:
            pass                                  # 单帧解析失败不影响后续

    def _accumulate(self, raw):
        """把一次 RAWINPUT 的位移累进 counts。与线程解耦，便于离线测试。"""
        if raw.header.dwType != RIM_TYPEMOUSE:
            return
        if self.allowed_devices and raw.header.hDevice not in self.allowed_devices:
            return
        # MOUSE_MOVE_ABSOLUTE（bit0）：lLastX/Y 是绝对坐标，不能当位移
        if raw.mouse.usFlags & 0x01:
            return
        dx, dy = raw.mouse.lLastX, raw.mouse.lLastY
        if dx == 0 and dy == 0:
            return
        step = math.hypot(dx, dy)
        with self._lock:
            self.counts += step


__all__ = ["RawInputSource", "VIRTUAL_DEVICE_MARKERS", "RIM_TYPEMOUSE"]
