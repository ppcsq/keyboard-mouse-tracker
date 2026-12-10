# -*- coding: utf-8 -*-
"""B 模块：鼠标点击统计（对应 docs/11-mouse-click.md）。

采集模式（§2）:
    poll（默认，本次交付）: 50 Hz 轮询 GetAsyncKeyState(0x01/0x02/0x04/0x05/0x06) 取上升沿
    hook（接口预留）      : 订阅 HookHost 的 mouse.button，需 platform/hookhost.py

降级规则（§2.3）:
    cfg["mode"] == "hook" 且 HookHost 未落地时，自动降级为 poll：
        mode -> "poll"，state -> "degraded"，error 写明原因
    不得崩溃，也不得静默停止统计。

滚轮（§3.4）:
    poll 模式拿不到滚轮，snapshot.wheel 返回 None、CSV 写空值，**禁止写 0**。

职责边界（架构 §3.1）:
    - 不调用 SetWindowsHookEx；钩子只存在于 platform/hookhost.py
    - 只读写 data/mouse_click_daily.csv 与 data/mouse_click_state.json
    - 只读 config 的 mouse_click 段
    - 点击热路径内不做磁盘 I/O、不做日志格式化
"""

import ctypes
import os
import threading
import time
from datetime import datetime

try:                       # 作为包被导入
    from . import metrics, store
except ImportError:        # 作为独立文件被直接导入（测试场景）
    import metrics
    import store

DEFAULT_FLUSH_S = 30.0
DEFAULT_WINDOW_MS = 500
HOOK_UNAVAILABLE = "hook 模式不可用（HookHost 未落地），已降级为 poll"
HOOK_NO_BUS = "hook 模式不可用（缺少事件总线），已降级为 poll"


def _project_data_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.abspath(os.path.join(here, os.pardir, os.pardir, os.pardir))
    return os.path.join(root, "data")


def system_double_click_ms():
    """系统双击窗口（GetDoubleClickTime），取不到返回 500。"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetDoubleClickTime.restype = ctypes.c_uint
        value = int(user32.GetDoubleClickTime())
        return value if value > 0 else DEFAULT_WINDOW_MS
    except Exception:
        return DEFAULT_WINDOW_MS


# --------------------------------------------------------------------------
# poll：轮询
# --------------------------------------------------------------------------
def _async_key_state_reader():
    """返回 read_fn(vk) -> bool，最高位为 1 表示当前按下。"""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_int

    def read(vk):
        return (user32.GetAsyncKeyState(vk) & 0x8000) != 0

    return read


class Poller(threading.Thread):
    """按固定频率采样 5 个鼠标按键的 VK 状态，只在上升沿回调 emit(vk, ts)。

    采样异常必须回调 on_error 并退出，不得静默死掉（§2.3"不得静默停止统计"）。
    """

    def __init__(self, emit, hz=50, watched=None, read_fn=None, stop_evt=None,
                 on_error=None):
        super().__init__(name="poll_click", daemon=True)
        self._emit = emit
        self._read = read_fn or _async_key_state_reader()
        self._watched = list(watched or metrics.watched_vks())
        self._interval = 1.0 / max(1.0, float(hz))
        self._stop_evt = stop_evt or threading.Event()
        self._on_error = on_error

    def run(self):
        prev = {vk: False for vk in self._watched}
        while not self._stop_evt.is_set():
            try:
                prev = self.scan_once(prev)
            except Exception as exc:       # 采样失败：上报后退出，不空转
                if self._on_error is not None:
                    self._on_error(exc)
                return
            self._stop_evt.wait(self._interval)

    def scan_once(self, prev):
        """采样一帧，只在上升沿回调；返回本帧状态供下一帧比较。

        抽成独立方法，便于离线验证"连续 20 帧同一键 → 只计 1 次"。
        """
        current = {vk: bool(self._read(vk)) for vk in self._watched}
        ts = time.perf_counter()
        for vk in metrics.rising_edges(prev, current):
            self._emit(vk, ts)
        return current


# --------------------------------------------------------------------------
# hook：HookHost 可用性探测
# --------------------------------------------------------------------------
def find_hookhost(platform_ctx):
    """从 platform_ctx 取 HookHost。当前底座不存在，正常返回 None。"""
    if platform_ctx is None:
        return None
    if isinstance(platform_ctx, dict):
        return platform_ctx.get("hookhost")
    for attr in ("hookhost", "mouse_hook", "hooks"):
        obj = getattr(platform_ctx, attr, None)
        if obj is not None:
            return obj
    return None


# --------------------------------------------------------------------------
# 模块
# --------------------------------------------------------------------------
class MouseClickModule:
    name = "mouse_click"

    @staticmethod
    def default_config():
        return {
            "enabled": True,
            "mode": "poll",                # "poll" | "hook"（hook 无底座时自动降级）
            "poll_hz": 50,
            "count_injected": False,       # 仅 hook 有效；poll 无法识别注入
            "double_click_window_ms": 0,   # 0 = 跟随系统 GetDoubleClickTime
            "track_wheel": False,          # 预留，未生效：poll 采不到，hook 尚无 mouse.wheel 主题
            "flush_interval_s": DEFAULT_FLUSH_S,
        }

    def __init__(self, cfg=None, bus=None, clock=None, storage=None, platform_ctx=None,
                 data_dir=None, now_fn=None, read_fn=None, window_ms=None):
        self.cfg = dict(self.default_config())
        self.cfg.update(cfg or {})
        self.bus = bus
        self.clock = clock
        self.storage = storage
        self.platform_ctx = platform_ctx

        self.data_dir = data_dir or _project_data_dir()
        self.daily_file = store.daily_path(self.data_dir)
        self.state_file = store.state_path(self.data_dir)

        self._now = now_fn or self._clock_now
        self._read_fn = read_fn
        self._flush_interval = max(1.0, float(self.cfg.get("flush_interval_s", DEFAULT_FLUSH_S)))
        self._window_s = self._resolve_window(window_ms)

        self._lock = threading.RLock()
        self._today = metrics.new_counters()
        self._session = metrics.new_counters()
        self._day = self._now().strftime("%Y-%m-%d")
        self._first_click = None
        self._last_click = None
        self._dirty = False
        self._state = "ok"
        self._error = None

        self._requested_mode = str(self.cfg.get("mode", "poll")).lower()
        self._mode = "poll" if self._requested_mode != "hook" else "hook"
        self._down = set()                 # hook 模式：用于 down/up 配对
        self._subscribed = {}              # topic -> handler，保证退订只针对已订阅项
        self._poller = None
        self._timer = None
        self._stop_evt = threading.Event()
        self._started = False

    # -- 属性 ------------------------------------------------------------
    @property
    def mode(self):
        """生效模式（降级后为 poll）。"""
        return self._mode

    @property
    def configured_mode(self):
        return self._requested_mode

    @property
    def double_click_window_s(self):
        return self._window_s

    def _resolve_window(self, window_ms):
        if window_ms is not None:
            return max(0.0, float(window_ms) / 1000.0)
        raw = int(self.cfg.get("double_click_window_ms", 0) or 0)
        if raw > 0:
            return raw / 1000.0
        return system_double_click_ms() / 1000.0

    def _resolve_mode(self):
        """hook 无 HookHost 时降级为 poll，并记录原因（§2.3）。"""
        if self._requested_mode != "hook":
            self._mode = "poll"
            return
        if find_hookhost(self.platform_ctx) is None:
            self._mode = "poll"
            self._state = "degraded"
            self._error = HOOK_UNAVAILABLE
            return
        if self.bus is None:
            self._mode = "poll"
            self._state = "degraded"
            self._error = HOOK_NO_BUS
            return
        self._mode = "hook"

    # -- 生命周期 --------------------------------------------------------
    def start(self):
        if self._started:
            return
        self._started = True
        if not self.cfg.get("enabled", True):
            self._state = "disabled"
            return
        try:
            self._restore()
            self._resolve_mode()
            self._stop_evt.clear()
            # 跨天事件与采集模式无关，两种模式都必须订阅（架构 §5.1 订阅者清单）
            if self._mode == "hook":
                self._subscribe("mouse.button", self._on_button)
            self._subscribe("day.rollover", self._on_rollover_event)
            # hook 事件订阅成功才不需要轮询线程；降级或订阅失败都退回 poll
            hook_ready = self._mode == "hook" and "mouse.button" in self._subscribed
            if not hook_ready:
                if self._mode == "hook":     # 订阅失败 -> 降级，不得静默无采集
                    self._mode = "poll"
                    self._state = "degraded"
                    self._error = HOOK_NO_BUS
                self._poller = Poller(self._click, hz=self.cfg.get("poll_hz", 50),
                                      read_fn=self._read_fn, stop_evt=self._stop_evt,
                                      on_error=self._fail)
                self._poller.start()
            self._timer = threading.Thread(target=self._flush_loop, name="mc-flush", daemon=True)
            self._timer.start()
            self.save(force=True)          # 启动即写一次，UI 立刻有数可读
        except Exception as exc:           # 采集失败不拖垮整个进程
            self._state = "error"
            self._error = str(exc)

    def stop(self):
        if self._timer is not None:
            self._stop_evt.set()
            self._timer.join(2.0)
            self._timer = None
        if self._poller is not None:
            self._poller.join(2.0)
            self._poller = None
        self._unsubscribe()
        if self._state != "disabled":      # 禁用模块不落盘，避免留下"假 0"（§3.0）
            try:
                self.save(force=True)
            except Exception as exc:
                self._fail(exc)
        self._started = False

    # -- 事件入口（热路径：只做内存计数）--------------------------------
    def _click(self, button, ts):
        """一次物理按下。"""
        if not self.cfg.get("enabled", True):
            return
        name = metrics.classify_button(button)
        if name == "other":
            return
        wall = self._now()
        with self._lock:
            metrics.apply_down(self._today, name, ts, self._window_s)
            metrics.apply_down(self._session, name, ts, self._window_s)
            if self._first_click is None:
                self._first_click = wall
            self._last_click = wall
            self._dirty = True

    def _on_button(self, event):
        """hook 模式：订阅 mouse.button（接口预留，当前底座不可达）。"""
        action = _field(event, "action")
        button = metrics.classify_button(_field(event, "button"))
        if button == "other":
            return
        if action == "up":
            self._down.discard(button)
            return
        if action != "down":
            return
        if _field(event, "injected") and not self.cfg.get("count_injected", False):
            return
        if button in self._down:           # 同一按键的重复 down，去重
            return
        self._down.add(button)
        ts = _field(event, "ts")
        self._click(button, self._now().timestamp() if ts is None else ts)

    # -- 跨天 ------------------------------------------------------------
    def on_rollover(self, date):
        with self._lock:
            self._archive_locked()
            self._day = date.strftime("%Y-%m-%d") if isinstance(date, datetime) else str(date)
            metrics.reset_counters(self._today)      # 同时清空双击配对状态
            self._first_click = None
            self._last_click = None
            self._down.clear()
            self._dirty = False
        self.save(force=True)

    def maybe_rollover(self):
        """main 未发布 day.rollover 时由定时器兜底。"""
        now = self._now()
        if now.strftime("%Y-%m-%d") != self._day:
            self.on_rollover(now)
            return True
        return False

    # -- 落盘 ------------------------------------------------------------
    def save(self, force=False):
        if self._state == "disabled":      # 未采集不得留下全 0 行（§3.0 / §3.4）
            return None
        with self._lock:
            if not self._dirty and not force:
                return None
            row = store.build_row(self._today, self._day,
                                  self._first_click, self._last_click)
            store.upsert_daily(self.daily_file, row)
            store.save_state(
                self.state_file,
                metrics.counters_to_payload(self._today),
                metrics.counters_to_payload(self._session),
                self._day, self._first_click, self._last_click,
                dedup_hit=None,             # poll 无去重机制 = 未采集（§3.4 原则）
                extra={"mode": self._mode, "requested_mode": self._requested_mode,
                       "state": self._state},
            )
            self._dirty = False
            return row

    def _archive_locked(self):
        if metrics.total_clicks(self._today) <= 0:
            return
        row = store.build_row(self._today, self._day,
                              self._first_click, self._last_click)
        store.upsert_daily(self.daily_file, row)

    def _flush_loop(self):
        next_at = 0.0
        while not self._stop_evt.wait(0.5):
            if time.monotonic() < next_at:
                continue
            next_at = time.monotonic() + self._flush_interval
            try:
                if not self.maybe_rollover():
                    self.save()
            except Exception as exc:       # 落盘线程不得静默死亡（§2.3）
                self._fail(exc)

    # -- 展示 ------------------------------------------------------------
    def snapshot(self):
        """§4.1 结构。today/session.wheel 在 poll 模式下为 None，不是 0。"""
        with self._lock:
            return {
                "today": metrics.counters_view(self._today),
                "session": metrics.counters_view(self._session),
                "first_click": self._first_click.strftime("%H:%M:%S") if self._first_click else None,
                "last_click": self._last_click.strftime("%H:%M:%S") if self._last_click else None,
                "mode": self._mode,
                "state": self._state,
                "error": self._error,
            }

    # -- 内部 ------------------------------------------------------------
    def _restore(self):
        """从 state.json 恢复累计。**幂等**：同一进程内 stop() → start() 不得重复累加。

        `_restore()` 每次 start() 都会调用，而 stop() 后内存计数器仍保留原值。
        先清零再按继承规则回填，语义等价于"以 state.json 为准"，不会把上次内存值再加一遍。
        """
        metrics.reset_counters(self._today)
        metrics.reset_counters(self._session)
        self._first_click = None
        self._last_click = None
        self._dirty = False

        state = store.load_state(self.state_file)
        today_str = self._now().strftime("%Y-%m-%d")
        self._day = today_str
        if not state:
            return
        inherit_today, inherit_session = store.inherit_rule(state, today_str)
        if inherit_today:
            metrics.merge_counters(self._today,
                                   metrics.counters_from_payload(state.get("today")))
            self._first_click = _parse_hms(state.get("first_click"), self._now())
            self._last_click = _parse_hms(state.get("last_click"), self._now())
        if inherit_session:
            metrics.merge_counters(self._session,
                                   metrics.counters_from_payload(state.get("session")))

    def _on_rollover_event(self, date):
        self.on_rollover(date)

    def _subscribe(self, topic, handler):
        """订阅并登记；失败不抛出（降级由 start() 判定）。"""
        if self.bus is None or topic in self._subscribed:
            return
        try:
            self.bus.subscribe(topic, handler)
        except Exception as exc:
            self._fail(exc)
            return
        self._subscribed[topic] = handler

    def _unsubscribe(self):
        """只退订已登记的主题；不猜测 API，不吞掉真实错误。"""
        if self.bus is None:
            return
        for topic, handler in list(self._subscribed.items()):
            try:
                self.bus.unsubscribe(topic, handler)
                self._subscribed.pop(topic, None)
            except Exception as exc:
                self._fail(exc)

    def _fail(self, exc):
        """统一错误出口：任何采集/落盘异常都必须反映到 state，不得静默。"""
        self._state = "error"
        self._error = str(exc)

    def _clock_now(self):
        clock = self.clock
        if clock is not None:
            for attr in ("now", "wall"):
                fn = getattr(clock, attr, None)
                if callable(fn):
                    try:
                        value = fn()
                    except TypeError:
                        continue
                    if isinstance(value, datetime):
                        return value
        return datetime.now()


def _field(event, key, default=None):
    if isinstance(event, dict):
        return event.get(key, default)
    return getattr(event, key, default)


def _parse_hms(text, today):
    if not text:
        return None
    try:
        hh, mm, ss = (int(x) for x in str(text).split(":"))
    except (ValueError, TypeError):
        return None
    return today.replace(hour=hh, minute=mm, second=ss, microsecond=0)
