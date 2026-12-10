#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
鼠标移动距离记录器 (Mouse Move Distance Tracker)
================================================

双度量:
    screen_m : 光标在屏幕上累计划过的物理长度。由屏幕物理尺寸直接算出,
               无需鼠标 DPI, 无需标定。
    hand_m   : 手部(鼠标)实际移动的物理长度。需要鼠标 DPI:
               - 默认按配置的 mouse_dpi 估算, 受系统指针加速影响, 误差较大
               - 开启 high_precision 后改用 Raw Input 的原始 counts, 免疫指针加速

统计口径:
    - today_*   : 今日累计, 每天 00:00 归零
    - session_* : 本次开机累计, 重启时归零, 跨零点不清零

数据文件 (data/ 目录):
    daily_summary.csv        每日累计 (一天一行)
    session_state.json       进程状态, 用于重启后恢复累计

    注: 不记录单次移动明细, 逐段数据仅内存聚合, 结算后丢弃。

用法:
    pythonw mouse_tracker.py        正常运行 (托盘常驻)
    python  mouse_tracker.py --probe      只读探测: 屏幕尺寸与光标坐标, 不动鼠标
    python  mouse_tracker.py --test       离线自测: 虚拟坐标 + 虚拟时钟, 不碰鼠标
    python  mouse_tracker.py --rawcheck   检查 Raw Input 可用性与设备过滤
"""

import argparse
import csv
import ctypes
import json
import math
import os
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from datetime import datetime, timedelta

# --------------------------------------------------------------------------
# 路径与常量
# --------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

DEFAULT_CONFIG = {
    "sampling_hz": 25,          # 轮询频率
    "segment_gap_ms": 300,      # 停顿多久算一次移动结束
    "max_jump_px": 2500,        # 单次采样位移超过此值视为程序瞬移光标
    "min_segment_px": 3,        # 一段总距离小于此值视为抖动
    "mouse_dpi": 1000,          # 手部距离换算用 DPI, 未知时按常见办公鼠标取值
    "dpi_is_estimate": True,    # True 表示 DPI 是估算值, 界面标注"约"
    "high_precision": False,    # True 则启用 Raw Input, 手部距离改用硬件 counts
    "screen_width_mm": 0,       # 0 = 自动探测; 填值则强制覆盖
    "screen_height_mm": 0,
}

SUMMARY_FIELDS = ["date", "screen_m", "hand_m", "segments", "first_move", "last_move"]
INCH_MM = 25.4


# --------------------------------------------------------------------------
# Win32 基础
# --------------------------------------------------------------------------
class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
gdi32.GetDeviceCaps.restype = ctypes.c_int
kernel32.GetTickCount64.restype = ctypes.c_ulonglong
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

HORZSIZE, VERTSIZE, HORZRES, VERTRES = 4, 6, 8, 10


def enable_dpi_awareness() -> None:
    """让 GetCursorPos / GDI 返回物理像素与物理尺寸, 而非缩放后的逻辑值。"""
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)  # PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


def boot_timestamp() -> float:
    """由系统运行时长反推开机时刻 (epoch 秒)。"""
    try:
        return time.time() - kernel32.GetTickCount64() / 1000.0
    except Exception:
        return time.time()


def read_cursor():
    """读取当前光标物理像素坐标。失败返回 None (锁屏/切换桌面时可能发生)。"""
    pt = POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return (int(pt.x), int(pt.y))


# --------------------------------------------------------------------------
# 屏幕物理尺寸
# --------------------------------------------------------------------------
class ScreenMetrics:
    """像素与物理尺寸的对应关系, 用于把像素换算成屏幕上的物理长度。"""

    def __init__(self, width_mm: int, height_mm: int, width_px: int, height_px: int,
                 source: str):
        self.width_mm = width_mm
        self.height_mm = height_mm
        self.width_px = width_px
        self.height_px = height_px
        self.source = source

    @property
    def px_per_mm(self) -> float:
        if self.width_mm <= 0:
            return 0.0
        return self.width_px / self.width_mm

    @property
    def valid(self) -> bool:
        return self.px_per_mm > 0

    def px_to_meters(self, px: float) -> float:
        if not self.valid:
            return 0.0
        return px / self.px_per_mm / 1000.0

    def describe(self) -> str:
        if not self.valid:
            return "屏幕尺寸未知"
        diag = math.hypot(self.width_mm, self.height_mm) / INCH_MM
        return (f"{self.width_mm}x{self.height_mm} mm ({diag:.1f} 寸), "
                f"{self.width_px}x{self.height_px} px, "
                f"{self.px_per_mm:.3f} px/mm [{self.source}]")


def detect_screen(cfg: dict) -> ScreenMetrics:
    """优先用配置覆盖; 否则从 GDI 读取; 异常时按 96DPI 兜底。"""
    hdc = user32.GetDC(None)
    try:
        w_mm = gdi32.GetDeviceCaps(hdc, HORZSIZE)
        h_mm = gdi32.GetDeviceCaps(hdc, VERTSIZE)
        w_px = gdi32.GetDeviceCaps(hdc, HORZRES)
        h_px = gdi32.GetDeviceCaps(hdc, VERTRES)
    finally:
        user32.ReleaseDC(None, hdc)

    if int(cfg.get("screen_width_mm") or 0) > 0:
        return ScreenMetrics(int(cfg["screen_width_mm"]),
                             int(cfg.get("screen_height_mm") or 0),
                             w_px, h_px, "config")

    # 部分显示器 EDID 不报尺寸, 系统会按 96DPI 硬推
    if w_mm <= 0 or h_mm <= 0 or w_px <= 0:
        w_mm = int(w_px / 96.0 * INCH_MM)
        h_mm = int(h_px / 96.0 * INCH_MM)
        return ScreenMetrics(w_mm, h_mm, w_px, h_px, "fallback-96dpi")

    return ScreenMetrics(w_mm, h_mm, w_px, h_px, "gdi")


# --------------------------------------------------------------------------
# 手部距离换算
# --------------------------------------------------------------------------
class HandModel:
    """
    counts 与 DPI 直接对应: hand_mm = counts / dpi * 25.4
    估算模式用像素冒充 counts (等价于假设 1 count = 1 pixel);
    高精度模式用 Raw Input 的真实 counts。
    """

    def __init__(self, cfg: dict):
        dpi = float(cfg.get("mouse_dpi") or 1000)
        self.dpi = dpi if dpi > 0 else 1000.0
        self.is_estimate = bool(cfg.get("dpi_is_estimate", True))

    def units_to_meters(self, units: float) -> float:
        return units / self.dpi * INCH_MM / 1000.0

    def describe(self) -> str:
        tag = "估算" if self.is_estimate else "指定"
        return f"{self.dpi:.0f} DPI ({tag})"


# --------------------------------------------------------------------------
# Raw Input (高精度模式)
# --------------------------------------------------------------------------
WM_INPUT = 0x00FF
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
RIDEV_INPUTSINK = 0x00000100
RIM_TYPEMOUSE = 0

# 会产生鼠标事件的虚拟总线, 必须排除, 否则会出现"没动鼠标但距离增长"
VIRTUAL_DEVICE_MARKERS = (
    "TENCENTMYAPPSHIDBUS",
    "EDGEONEVIRTUALBUS",
    "ROOT\\",
    "SWD\\",
)


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", ctypes.c_ushort),
        ("usUsage", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint),
        ("hwndTarget", wintypes.HWND),
    ]


class RAWINPUTDEVICELIST(ctypes.Structure):
    _fields_ = [("hDevice", wintypes.HANDLE), ("dwType", ctypes.c_uint)]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", ctypes.c_uint),
        ("dwSize", ctypes.c_uint),
        ("hDevice", wintypes.HANDLE),
        ("wParam", wintypes.WPARAM),
    ]


class RAWMOUSE(ctypes.Structure):
    # usFlags(2) + 对齐(2) + union(4) + ulRawButtons + lLastX + lLastY + ulExtraInformation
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


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, ctypes.c_uint,
                             wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("style", ctypes.c_uint),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", ctypes.c_uint),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", ctypes.c_uint),
        ("pt", POINT),
    ]


user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = ctypes.c_ushort
user32.CreateWindowExW.argtypes = [
    ctypes.c_uint, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_uint,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.argtypes = [wintypes.HWND, ctypes.c_uint,
                                  wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE),
                                           ctypes.c_uint, ctypes.c_uint]
user32.RegisterRawInputDevices.restype = wintypes.BOOL
user32.GetRawInputData.argtypes = [wintypes.HANDLE, ctypes.c_uint, wintypes.LPVOID,
                                   ctypes.POINTER(ctypes.c_uint), ctypes.c_uint]
user32.GetRawInputData.restype = ctypes.c_uint
user32.GetRawInputDeviceList.argtypes = [wintypes.LPVOID,
                                         ctypes.POINTER(ctypes.c_uint),
                                         ctypes.c_uint]
user32.GetRawInputDeviceList.restype = ctypes.c_uint
user32.GetRawInputDeviceInfoW.argtypes = [wintypes.HANDLE, wintypes.UINT,
                                          wintypes.LPVOID,
                                          ctypes.POINTER(ctypes.c_uint)]
user32.GetRawInputDeviceInfoW.restype = ctypes.c_uint
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND,
                               ctypes.c_uint, ctypes.c_uint]
user32.GetMessageW.restype = ctypes.c_int
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DestroyWindow.argtypes = [wintypes.HWND]


class RawInputSource:
    """
    在独立线程中创建 message-only 窗口并注册 Raw Input。
    只累加真实鼠标设备的相对位移, 屏蔽虚拟 HID 总线。
    """

    def __init__(self):
        self.counts = 0.0
        self.started = False
        self.error = None
        self._lock = threading.Lock()
        self._hwnd = None
        self._wndproc = None          # 必须持有引用, 否则回调被 GC
        self.allowed_devices = set()
        self.filtered_devices = []

    # ---------- 设备枚举与过滤 ----------
    def _enumerate_devices(self):
        size = ctypes.sizeof(RAWINPUTDEVICELIST)
        count = ctypes.c_uint(0)
        # pRawInputDeviceList 为 NULL 时返回 0, 仅用于取数量
        user32.GetRawInputDeviceList(None, ctypes.byref(count), size)
        if count.value == 0:
            return set(), []

        buf = (RAWINPUTDEVICELIST * count.value)()
        got = user32.GetRawInputDeviceList(ctypes.byref(buf), ctypes.byref(count), size)
        if got == 0xFFFFFFFF or got == 0:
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
            if any(m in upper for m in VIRTUAL_DEVICE_MARKERS):
                filtered.append(name_buf.value)
            else:
                allowed.add(dev.hDevice)
        return allowed, filtered

    # ---------- 线程与消息循环 ----------
    def start(self, timeout: float = 2.0) -> bool:
        threading.Thread(target=self._run, name="rawinput", daemon=True).start()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.started or self.error:
                break
            time.sleep(0.02)
        return self.started

    def _run(self) -> None:
        try:
            allowed, filtered = self._enumerate_devices()
            self.allowed_devices = allowed
            self.filtered_devices = filtered

            self._wndproc = WNDPROC(lambda h, m, w, l: user32.DefWindowProcW(h, m, w, l))
            cls = WNDCLASSEXW()
            cls.cbSize = ctypes.sizeof(WNDCLASSEXW)
            cls.lpfnWndProc = self._wndproc
            cls.lpszClassName = "MouseTrackerRawInputWnd"
            cls.hInstance = kernel32.GetModuleHandleW(None)
            if not user32.RegisterClassExW(ctypes.byref(cls)):
                self.error = f"RegisterClassEx 失败 (err={ctypes.get_last_error()})"
                return

            hwnd_message = wintypes.HWND(-3)          # HWND_MESSAGE
            self._hwnd = user32.CreateWindowExW(
                0, cls.lpszClassName, "", 0, 0, 0, 0, 0,
                hwnd_message, None, cls.hInstance, None)
            if not self._hwnd:
                self.error = f"CreateWindowEx 失败 (err={ctypes.get_last_error()})"
                return

            rid = RAWINPUTDEVICE()
            rid.usUsagePage = 0x01                    # Generic Desktop
            rid.usUsage = 0x02                        # Mouse
            rid.dwFlags = RIDEV_INPUTSINK             # 后台也能收到
            rid.hwndTarget = self._hwnd
            if not user32.RegisterRawInputDevices(
                    ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE)):
                self.error = (f"RegisterRawInputDevices 失败 "
                              f"(err={ctypes.get_last_error()})")
                return

            self.started = True
            msg = MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_INPUT:
                    self._handle(msg.lParam)
                else:
                    user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self.error = f"Raw Input 线程异常: {exc}"

    def _handle(self, lparam) -> None:
        try:
            raw = RAWINPUT()
            size = ctypes.c_uint(ctypes.sizeof(RAWINPUT))
            got = user32.GetRawInputData(wintypes.HANDLE(lparam), RID_INPUT,
                                         ctypes.byref(raw), ctypes.byref(size),
                                         ctypes.sizeof(RAWINPUTHEADER))
            if got == 0 or got == 0xFFFFFFFF:
                return
            if raw.header.dwType != RIM_TYPEMOUSE:
                return
            if self.allowed_devices and raw.header.hDevice not in self.allowed_devices:
                return
            # MOUSE_MOVE_ABSOLUTE (bit0=1) 无有效相对位移, 跳过
            if raw.mouse.usFlags & 0x01:
                return
            dx, dy = raw.mouse.lLastX, raw.mouse.lLastY
            if dx == 0 and dy == 0:
                return
            step = math.hypot(dx, dy)
            with self._lock:
                self.counts += step
        except Exception:
            pass

    def take(self) -> float:
        """取出并清零累计 counts。"""
        with self._lock:
            v = self.counts
            self.counts = 0.0
            return v


# --------------------------------------------------------------------------
# 核心采集器
# --------------------------------------------------------------------------
class MouseTracker:
    """坐标来源、时钟、数据目录、屏幕度量、手部模型均可注入, 以便离线测试。"""

    def __init__(self, cfg: dict, pos_provider=None, perf_fn=None, wall_fn=None,
                 data_dir=None, screen: ScreenMetrics = None,
                 hand: HandModel = None, raw_source=None):
        self.cfg = cfg
        self.hz = max(1, int(cfg.get("sampling_hz", 25)))
        self.gap_s = max(0.05, float(cfg.get("segment_gap_ms", 300)) / 1000.0)
        self.max_jump = float(cfg.get("max_jump_px", 2500))
        self.min_seg = float(cfg.get("min_segment_px", 3))

        self.screen = screen if screen is not None else detect_screen(cfg)
        self.hand = hand if hand is not None else HandModel(cfg)
        self.raw = raw_source
        self.high_precision = bool(cfg.get("high_precision", False)) and raw_source is not None

        self.data_dir = data_dir or DATA_DIR
        self.state_file = os.path.join(self.data_dir, "session_state.json")
        self.summary_file = os.path.join(self.data_dir, "daily_summary.csv")
        os.makedirs(self.data_dir, exist_ok=True)

        self._pos_provider = pos_provider or read_cursor
        self._perf = perf_fn or time.perf_counter
        self._wall = wall_fn or datetime.now

        self.today_screen_m = 0.0
        self.today_hand_m = 0.0
        self.session_screen_m = 0.0
        self.session_hand_m = 0.0
        self.today_segments = 0
        self.today_first_move = None
        self.today_last_move = None
        self.today_date = self._wall().strftime("%Y-%m-%d")
        self.seq = 0

        self._seg = None
        self._last_move_ts = 0.0

        self._paused = False
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._last_state_save = 0.0
        self._last_pos = None
        self.last_error = None

        self._restore_state()

    # ---------- 状态持久化 ----------
    def _restore_state(self) -> None:
        """恢复累计值。仅当仍是同一次开机且同一天时才继承。"""
        if not os.path.isfile(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            return

        if abs(time.time() - float(st.get("boot_ts", 0))) < 120:
            self.session_screen_m = float(st.get("session_screen_m", 0))
            self.session_hand_m = float(st.get("session_hand_m", 0))
        if st.get("date") == self.today_date:
            self.today_screen_m = float(st.get("today_screen_m", 0))
            self.today_hand_m = float(st.get("today_hand_m", 0))
            self.today_segments = int(st.get("today_segments", 0))
            self.today_first_move = st.get("first_move")
            self.today_last_move = st.get("last_move")
            self.seq = int(st.get("seq", 0))

    def save_state(self) -> None:
        with self._lock:
            snapshot = {
                "boot_ts": boot_timestamp(),
                "date": self.today_date,
                "today_screen_m": round(self.today_screen_m, 3),
                "today_hand_m": round(self.today_hand_m, 3),
                "session_screen_m": round(self.session_screen_m, 3),
                "session_hand_m": round(self.session_hand_m, 3),
                "today_segments": self.today_segments,
                "first_move": self.today_first_move,
                "last_move": self.today_last_move,
                "seq": self.seq,
                "hand_mode": "raw" if self.high_precision else "estimate",
                "saved_at": self._wall().strftime("%Y-%m-%d %H:%M:%S"),
            }
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_file)
        except Exception as exc:
            self.last_error = f"state: {exc}"

    # ---------- 汇总落盘 ----------
    def _write_summary(self) -> None:
        """把当天汇总 upsert 进 daily_summary.csv (整体重写, 天数有限)。"""
        rows = {}
        if os.path.isfile(self.summary_file):
            try:
                with open(self.summary_file, "r", encoding="utf-8-sig", newline="") as f:
                    for row in csv.DictReader(f):
                        if row.get("date"):
                            rows[row["date"]] = row
            except Exception:
                rows = {}

        rows[self.today_date] = {
            "date": self.today_date,
            "screen_m": f"{self.today_screen_m:.2f}",
            "hand_m": f"{self.today_hand_m:.2f}",
            "segments": self.today_segments,
            "first_move": self.today_first_move or "",
            "last_move": self.today_last_move or "",
        }
        try:
            with open(self.summary_file, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
                w.writeheader()
                for key in sorted(rows):
                    w.writerow({k: rows[key].get(k, "") for k in SUMMARY_FIELDS})
        except Exception as exc:
            self.last_error = f"summary: {exc}"

    # ---------- 段结算 ----------
    def _finalize_segment(self) -> None:
        """结算一段: 仅把距离并入累计, 不留明细。"""
        seg = self._seg
        self._seg = None
        if seg is None:
            return
        px = seg["dist_px"]
        if px < self.min_seg:
            return

        screen_m = self.screen.px_to_meters(px)
        # 估算模式下用像素冒充 counts; 高精度模式的手部距离由 Raw Input 单独累加
        hand_m = 0.0 if self.high_precision else self.hand.units_to_meters(px)

        with self._lock:
            self.seq += 1
            self.today_screen_m += screen_m
            self.session_screen_m += screen_m
            self.today_hand_m += hand_m
            self.session_hand_m += hand_m
            self.today_segments += 1
            if self.today_first_move is None:
                self.today_first_move = seg["start_dt"]
            self.today_last_move = seg["end_dt"]

    def _rollover_if_needed(self, now_dt: datetime) -> None:
        today = now_dt.strftime("%Y-%m-%d")
        if today == self.today_date:
            return
        self._finalize_segment()
        with self._lock:
            self._write_summary()        # 先把旧一天的数据写入汇总
            self.today_screen_m = 0.0
            self.today_hand_m = 0.0
            self.today_segments = 0
            self.today_first_move = None
            self.today_last_move = None
            self.today_date = today
            self.seq = 0
        self.save_state()

    # ---------- 采样 ----------
    def start(self) -> None:
        threading.Thread(target=self._loop, name="sampler", daemon=True).start()

    def _loop(self) -> None:
        interval = 1.0 / self.hz
        next_tick = self._perf()
        while not self._stop.is_set():
            next_tick += interval
            try:
                self.tick()
            except Exception as exc:
                self.last_error = f"tick: {exc}"
            delay = next_tick - self._perf()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = self._perf()

    def tick(self) -> None:
        """执行一次采样。逻辑与时钟解耦, 测试可直接调用。"""
        if self._paused:
            self._last_pos = None
            if self.raw is not None:
                self.raw.take()          # 暂停期间丢弃 Raw Input 累积
            return

        now = self._perf()
        now_dt = self._wall()
        self._rollover_if_needed(now_dt)

        # 高精度模式: 先把 Raw Input 累积的 counts 并入手部距离
        if self.high_precision and self.raw is not None:
            counts = self.raw.take()
            if counts > 0:
                hand_m = self.hand.units_to_meters(counts)
                with self._lock:
                    self.today_hand_m += hand_m
                    self.session_hand_m += hand_m

        pos = self._pos_provider()
        if pos is None:
            self._last_pos = None
            return

        x, y = pos
        prev = self._last_pos
        self._last_pos = (x, y)

        if prev is None:
            return
        dx, dy = x - prev[0], y - prev[1]
        if dx == 0 and dy == 0:
            return

        step = math.hypot(dx, dy)
        if step > self.max_jump:
            # 程序瞬移光标 (如切换窗口), 不计入距离, 并结束当前段
            if self._seg is not None:
                self._finalize_segment()
            return

        if self._seg is not None and (now - self._last_move_ts) > self.gap_s:
            self._finalize_segment()

        stamp = now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        if self._seg is None:
            # 段对象仅存在于内存, 结算后即丢弃, 不落盘
            self._seg = {"start_dt": stamp, "end_dt": stamp, "dist_px": 0.0}

        seg = self._seg
        seg["dist_px"] += step
        seg["end_dt"] = stamp
        self._last_move_ts = now

        if now - self._last_state_save > 30:
            self._last_state_save = now
            self.save_state()
            with self._lock:
                self._write_summary()

    # ---------- 对外接口 ----------
    def snapshot(self) -> dict:
        with self._lock:
            return {
                "today_screen_m": self.today_screen_m,
                "today_hand_m": self.today_hand_m,
                "session_screen_m": self.session_screen_m,
                "session_hand_m": self.session_hand_m,
                "today_segments": self.today_segments,
                "paused": self._paused,
                "date": self.today_date,
                "error": self.last_error,
            }

    def toggle_pause(self) -> None:
        self._paused = not self._paused
        if self._paused:
            self._finalize_segment()

    @property
    def paused(self) -> bool:
        return self._paused

    def stop(self) -> None:
        self._stop.set()
        self._finalize_segment()
        self.save_state()
        with self._lock:
            self._write_summary()


# --------------------------------------------------------------------------
# 显示格式化
# --------------------------------------------------------------------------
def fmt_m(m: float) -> str:
    if m >= 1000:
        return f"{m / 1000:.2f} 公里"
    if m >= 1:
        return f"{m:.1f} 米"
    return f"{m * 100:.0f} 厘米"


def hand_prefix(tracker: MouseTracker) -> str:
    """DPI 为估算值时, 手部距离前面加"约"。"""
    return "约" if tracker.hand.is_estimate else ""


# --------------------------------------------------------------------------
# 托盘界面
# --------------------------------------------------------------------------
def build_icon_image():
    """用 Pillow 现画一个鼠标图标, 免去外部图片依赖。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([19, 7, 45, 57], radius=13, fill=(58, 142, 235, 255),
                        outline=(255, 255, 255, 255), width=2)
    d.line([32, 9, 32, 27], fill=(255, 255, 255, 255), width=2)
    d.ellipse([29, 14, 35, 22], fill=(255, 255, 255, 255))
    return img


def run_tray(tracker: MouseTracker, cfg: dict) -> None:
    import pystray

    def tip() -> str:
        s = tracker.snapshot()
        p = hand_prefix(tracker)
        return f"今日 屏幕 {fmt_m(s['today_screen_m'])} · 手部 {p}{fmt_m(s['today_hand_m'])}"

    def text_today_screen(item):
        s = tracker.snapshot()
        return f"今日·屏幕行程: {fmt_m(s['today_screen_m'])}"

    def text_today_hand(item):
        s = tracker.snapshot()
        return f"今日·手部移动: {hand_prefix(tracker)}{fmt_m(s['today_hand_m'])}"

    def text_session(item):
        s = tracker.snapshot()
        return (f"本次开机: 屏幕 {fmt_m(s['session_screen_m'])} · "
                f"手部 {hand_prefix(tracker)}{fmt_m(s['session_hand_m'])}")

    def text_pause(item):
        return "继续记录" if tracker.paused else "暂停记录"

    def on_open_dir(icon, item):
        os.startfile(tracker.data_dir)

    def on_pause(icon, item):
        tracker.toggle_pause()

    def on_quit(icon, item):
        tracker.stop()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(text_today_screen, None, enabled=False),
        pystray.MenuItem(text_today_hand, None, enabled=False),
        pystray.MenuItem(text_session, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("打开数据目录", on_open_dir),
        pystray.MenuItem(text_pause, on_pause),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", on_quit),
    )

    icon = pystray.Icon("mouse_tracker", build_icon_image(), tip(), menu)

    def refresher() -> None:
        while True:
            time.sleep(2.0)
            try:
                icon.title = tip()
                icon.update_menu()
            except Exception:
                pass

    threading.Thread(target=refresher, name="tray-refresh", daemon=True).start()
    tracker.start()
    icon.run()


# --------------------------------------------------------------------------
# 离线测试: 虚拟坐标源 + 虚拟时钟, 完全不触碰真实鼠标
# --------------------------------------------------------------------------
class FakeClock:
    def __init__(self, start_dt=None):
        self.t = 0.0
        self.wall = start_dt or datetime(2026, 12, 10, 10, 0, 0)

    def perf(self):
        return self.t

    def now(self):
        return self.wall

    def advance(self, seconds: float):
        self.t += seconds
        self.wall += timedelta(seconds=seconds)


class FakeCursor:
    """按预设序列返回坐标, 序列耗尽后停留在最后一点。"""

    def __init__(self, points):
        self.points = list(points)
        self.i = 0

    def __call__(self):
        if not self.points:
            return None
        if self.i < len(self.points):
            p = self.points[self.i]
            self.i += 1
        else:
            p = self.points[-1]
        return p


class FakeRaw:
    """模拟 Raw Input 累积器。"""

    def __init__(self, counts=0.0):
        self.counts = counts

    def take(self):
        v = self.counts
        self.counts = 0.0
        return v


TEST_SCREEN = ScreenMetrics(600, 330, 2560, 1440, "test")


def _build(cfg, points, clock, tmpdir, raw=None):
    return MouseTracker(cfg, pos_provider=FakeCursor(points),
                        perf_fn=clock.perf, wall_fn=clock.now,
                        data_dir=tmpdir, screen=TEST_SCREEN,
                        hand=HandModel(cfg), raw_source=raw)


def _feed(tracker, clock, frames, interval=0.04):
    """推进虚拟时间并采样若干帧。"""
    for _ in range(frames):
        tracker.tick()
        clock.advance(interval)


def run_tests() -> int:
    results = []

    def check(name, ok, detail=""):
        results.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ->  {detail}" if detail else ""))

    base = dict(DEFAULT_CONFIG)

    # 1. 屏幕行程换算 (2560px / 600mm => 4.2667 px/mm; 400px => 0.09375m)
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        pts = [(0, 0)] + [(4 * i, 0) for i in range(1, 101)]
        tk = _build(dict(base), pts, clock, td)
        _feed(tk, clock, len(pts))
        tk._finalize_segment()
        s = tk.snapshot()
        expect = 400 / (2560 / 600) / 1000
        check("屏幕行程 400px = 9.375cm", abs(s["today_screen_m"] - expect) < 1e-9,
              f"{s['today_screen_m'] * 100:.3f} cm")

    # 2. 手部距离估算 (1000 DPI: 1000px => 25.4mm)
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        pts = [(0, 0)] + [(10 * i, 0) for i in range(1, 101)]
        tk = _build(dict(base), pts, clock, td)
        _feed(tk, clock, len(pts))
        tk._finalize_segment()
        s = tk.snapshot()
        check("手部估算 1000px@1000dpi = 2.54cm",
              abs(s["today_hand_m"] - 0.0254) < 1e-9,
              f"{s['today_hand_m'] * 100:.3f} cm")

    # 3. 两种度量独立且量级正确
    #    屏幕 60cm/2560px = 42.67 px/cm; 鼠标 1000dpi = 393.7 counts/cm
    #    两者之比 ≈ 393.7/42.67 ≈ 9.23 (手移动 1cm, 光标走 9.23cm)
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        pts = [(0, 0)] + [(10 * i, 0) for i in range(1, 101)]
        tk = _build(dict(base), pts, clock, td)
        _feed(tk, clock, len(pts))
        tk._finalize_segment()
        s = tk.snapshot()
        ratio = s["today_screen_m"] / s["today_hand_m"] if s["today_hand_m"] else 0
        check("屏幕/手部 比值 ≈ 9.2 (高DPI放大)", 8.5 < ratio < 10.0, f"比值 {ratio:.2f}")

    # 4. 高精度模式使用 counts
    with tempfile.TemporaryDirectory() as td:
        cfg = dict(base)
        cfg["high_precision"] = True
        clock = FakeClock()
        raw = FakeRaw(1000.0)
        tk = _build(cfg, [(0, 0), (0, 0)], clock, td, raw=raw)
        _feed(tk, clock, 2)
        s = tk.snapshot()
        check("高精度模式按 counts 算手部距离",
              abs(s["today_hand_m"] - 0.0254) < 1e-9,
              f"1000 counts @1000dpi = {s['today_hand_m'] * 100:.2f} cm")

    # 5. 高精度模式下不与像素重复计
    with tempfile.TemporaryDirectory() as td:
        cfg = dict(base)
        cfg["high_precision"] = True
        clock = FakeClock()
        raw = FakeRaw(500.0)
        pts = [(0, 0)] + [(10 * i, 0) for i in range(1, 51)]
        tk = _build(cfg, pts, clock, td, raw=raw)
        _feed(tk, clock, len(pts))
        tk._finalize_segment()
        s = tk.snapshot()
        check("高精度模式不重复计手部距离",
              abs(s["today_hand_m"] - 0.0127) < 1e-9 and s["today_screen_m"] > 0,
              f"手部 {s['today_hand_m'] * 100:.3f}cm, 屏幕 {s['today_screen_m'] * 100:.2f}cm")

    # 6. 停顿切段
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        seg_a = [(0, 0)] + [(5 * i, 0) for i in range(1, 11)]
        tk = _build(dict(base), seg_a, clock, td)
        _feed(tk, clock, len(seg_a))
        clock.advance(0.6)
        tk._pos_provider = FakeCursor([(50 + 5 * i, 0) for i in range(1, 11)])
        _feed(tk, clock, 10)
        tk._finalize_segment()
        check("停顿 600ms 切分为 2 段", tk.snapshot()["today_segments"] == 2,
              f"段数 {tk.snapshot()['today_segments']}")

    # 7. 跳变过滤
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        tk = _build(dict(base), [(0, 0), (3000, 0)], clock, td)
        _feed(tk, clock, 2)
        tk._finalize_segment()
        s = tk.snapshot()
        check("跳变 3000px 不计入", s["today_screen_m"] == 0 and s["today_segments"] == 0)

    # 8. 抖动过滤
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        tk = _build(dict(base), [(0, 0), (2, 0)], clock, td)
        _feed(tk, clock, 2)
        tk._finalize_segment()
        check("2px 抖动丢弃", tk.snapshot()["today_segments"] == 0)

    # 9. 落盘结构
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        pts = [(0, 0)] + [(10 * i, 0) for i in range(1, 21)]
        tk = _build(dict(base), pts, clock, td)
        _feed(tk, clock, len(pts))
        tk._finalize_segment()
        tk.save_state()
        tk._write_summary()
        check("不生成单次明细文件", not os.path.exists(os.path.join(td, "segments")))

        with open(os.path.join(td, "daily_summary.csv"), "r",
                  encoding="utf-8-sig", newline="") as f:
            srows = list(csv.DictReader(f))
        check("汇总含 screen_m 与 hand_m 两列",
              len(srows) == 1 and "screen_m" in srows[0] and "hand_m" in srows[0],
              f"{srows[0] if srows else '无'}")

        with open(os.path.join(td, "session_state.json"), "r", encoding="utf-8") as f:
            st = json.load(f)
        check("state 含四项累计",
              all(k in st for k in ("today_screen_m", "today_hand_m",
                                    "session_screen_m", "session_hand_m")),
              f"today_screen={st['today_screen_m']}, today_hand={st['today_hand_m']}")

    # 10. 跨天清零
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock(datetime(2026, 12, 10, 23, 59, 50))
        pts = [(0, 0)] + [(10 * i, 0) for i in range(1, 11)]
        tk = _build(dict(base), pts, clock, td)
        _feed(tk, clock, len(pts))
        tk._finalize_segment()
        tk._write_summary()
        before = tk.snapshot()["today_screen_m"]
        clock.advance(20)
        tk._pos_provider = FakeCursor([(100, 0)])
        tk.tick()
        after = tk.snapshot()
        check("跨零点今日累计归零", before > 0 and after["today_screen_m"] == 0,
              f"{before * 100:.2f}cm -> {after['today_screen_m']}")
        check("跨天日期已切换", after["date"] == "2026-12-11", after["date"])

        with open(os.path.join(td, "daily_summary.csv"), "r",
                  encoding="utf-8-sig", newline="") as f:
            days = [r["date"] for r in csv.DictReader(f)]
        check("前一天已归档进汇总", "2026-12-10" in days, str(days))

    # 11. 暂停
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        pts = [(0, 0)] + [(10 * i, 0) for i in range(1, 11)]
        tk = _build(dict(base), pts, clock, td)
        tk.toggle_pause()
        _feed(tk, clock, len(pts))
        tk._finalize_segment()
        check("暂停时不记录", tk.snapshot()["today_screen_m"] == 0)

    # 12. 屏幕尺寸异常处理
    bad = ScreenMetrics(0, 0, 2560, 1440, "broken")
    check("无效屏幕尺寸时行程为 0", not bad.valid and bad.px_to_meters(1000) == 0)

    fallback_w = int(2560 / 96 * 25.4)
    fb = ScreenMetrics(fallback_w, int(1440 / 96 * 25.4), 2560, 1440, "fallback")
    check("96DPI 回退 px/mm ≈ 3.7795",
          abs(fb.px_per_mm - 96 / 25.4) < 0.01, f"{fb.px_per_mm:.4f}")

    # 13. 显示格式化
    check("格式化 厘米/米/公里",
          fmt_m(0.5) == "50 厘米" and fmt_m(16.07) == "16.1 米" and fmt_m(1234) == "1.23 公里",
          f"{fmt_m(0.5)} | {fmt_m(16.07)} | {fmt_m(1234)}")

    # 14. DPI 换算自洽
    hm1600 = HandModel({"mouse_dpi": 1600})
    check("1600 DPI: 1600 counts = 1 英寸",
          abs(hm1600.units_to_meters(1600) - 0.0254) < 1e-9,
          f"{hm1600.units_to_meters(1600) * 100:.3f} cm")

    # 15. today 与 session 同步
    with tempfile.TemporaryDirectory() as td:
        clock = FakeClock()
        pts = [(0, 0)] + [(10 * i, 0) for i in range(1, 11)]
        tk = _build(dict(base), pts, clock, td)
        _feed(tk, clock, len(pts))
        tk._finalize_segment()
        s = tk.snapshot()
        check("today 与 session 同步累加",
              abs(s["today_screen_m"] - s["session_screen_m"]) < 1e-9
              and abs(s["today_hand_m"] - s["session_hand_m"]) < 1e-9,
              f"screen {s['today_screen_m']:.4f}/{s['session_screen_m']:.4f}")

    total = len(results)
    passed = sum(1 for _, ok, _ in results if ok)
    print("=" * 60)
    print(f"测试结果: {passed}/{total} 通过")
    if passed != total:
        print("失败项:")
        for name, ok, detail in results:
            if not ok:
                print(f"  - {name}  ({detail})")
    return 0 if passed == total else 1


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as exc:
            print(f"[warn] 配置读取失败, 使用默认值: {exc}")
    else:
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return cfg


def probe() -> int:
    """只读探测: 屏幕尺寸与光标坐标, 不写入, 不移动。"""
    enable_dpi_awareness()
    cfg = load_config()
    screen = detect_screen(cfg)
    hm = HandModel(cfg)
    p1 = read_cursor()
    time.sleep(0.2)
    p2 = read_cursor()
    print(f"屏幕     : {screen.describe()}")
    print(f"手部模型 : {hm.describe()}")
    print(f"光标     : {p1} -> {p2}")
    if screen.valid:
        print(f"换算示例 : 一个屏幕宽度 = {screen.px_to_meters(screen.width_px):.3f} 米")
    print(f"手部示例 : 10000 counts = {hm.units_to_meters(10000) * 100:.1f} 厘米")
    return 0 if p1 else 1


def rawcheck() -> int:
    """检查 Raw Input 是否可注册, 以及虚拟设备过滤是否生效。"""
    enable_dpi_awareness()
    src = RawInputSource()
    ok = src.start()
    print(f"Raw Input 启动 : {'成功' if ok else '失败'}")
    if src.error:
        print(f"错误           : {src.error}")
    print(f"真实鼠标设备   : {len(src.allowed_devices)} 个")
    print(f"过滤虚拟设备   : {len(src.filtered_devices)} 个")
    for name in src.filtered_devices:
        print(f"  [过滤] {name}")
    time.sleep(2.0)
    print(f"2 秒累计 counts: {src.take():.0f}  (不动鼠标应为 0)")
    return 0 if ok else 1


def main() -> None:
    ap = argparse.ArgumentParser(description="鼠标移动距离记录器")
    ap.add_argument("--test", action="store_true", help="离线自测, 不触碰真实鼠标")
    ap.add_argument("--probe", action="store_true", help="只读探测屏幕与光标")
    ap.add_argument("--rawcheck", action="store_true", help="检查 Raw Input 与设备过滤")
    args = ap.parse_args()

    if args.test:
        sys.exit(run_tests())
    if args.probe:
        sys.exit(probe())
    if args.rawcheck:
        sys.exit(rawcheck())

    enable_dpi_awareness()
    cfg = load_config()

    raw = None
    if cfg.get("high_precision"):
        raw = RawInputSource()
        if not raw.start():
            print(f"[warn] Raw Input 启动失败({raw.error}), 退回 DPI 估算")
            raw = None

    tracker = MouseTracker(cfg, raw_source=raw)
    run_tray(tracker, cfg)


if __name__ == "__main__":
    main()
