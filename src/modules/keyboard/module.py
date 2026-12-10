# -*- coding: utf-8 -*-
"""C 模块：键盘输入统计（对应 docs/12-keyboard.md 修订版 + CR-keyboard-001 §5）。

两种采集模式（§2）:
    poll（默认）: GetAsyncKeyState 定时轮询上升沿，**不安装任何钩子**，对杀软友好
    hook       : 订阅 HookHost 的 key.press 事件，零漏检、可过滤注入，但有被拦截风险

职责边界（架构文档 §3.1）:
    - 不调用 SetWindowsHookEx；钩子只存在于 platform/hookhost.py
    - 只读写 data/keyboard_keys.csv、data/keyboard_daily.csv、data/keyboard_state.json
    - 只读 config 的 keyboard 段
    - 按键热路径内不做磁盘 I/O、不做日志格式化

隐私（§1.2 修订版）:
    落盘只有键名与次数；vk 在 metrics.key_name() 内转成键名后即丢弃。
    不记录顺序、不记录时间戳、不做组合键识别。
"""

import ctypes
import os
import threading
import time
from collections import deque
from datetime import datetime

try:                       # 作为包被导入
    from . import metrics, store
except ImportError:        # 作为独立文件被直接导入（测试场景）
    import metrics
    import store

DEFAULT_STATE_FLUSH_S = 30.0     # §6.4: state.json 30 s
DEFAULT_TABLES_FLUSH_S = 600.0   # §6.4: keys.csv / daily.csv 10 min + 跨天 + stop


def _project_data_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.abspath(os.path.join(here, os.pardir, os.pardir, os.pardir))
    return os.path.join(root, "data")


# --------------------------------------------------------------------------
# 模式一：轮询
# --------------------------------------------------------------------------
def _async_key_state_reader():
    """返回 read_fn(vk) -> bool，最高位为 1 表示当前按下（§5.1 注）。"""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_int

    def read(vk):
        return (user32.GetAsyncKeyState(vk) & 0x8000) != 0

    return read


class Poller(threading.Thread):
    """按固定频率采样 VK 状态，只在上升沿回调 emit(vk, ts)。"""

    def __init__(self, emit, hz=50, watched=None, read_fn=None, stop_evt=None, on_tick=None):
        super().__init__(name="poll_key", daemon=True)
        self._emit = emit
        self._read = read_fn or _async_key_state_reader()
        self._watched = list(watched or metrics.watched_vks())
        self._interval = 1.0 / max(1.0, float(hz))
        self._stop_evt = stop_evt or threading.Event()
        self._on_tick = on_tick

    def run(self):
        prev = {vk: False for vk in self._watched}
        while not self._stop_evt.is_set():
            prev = self.scan_once(prev)
            self._stop_evt.wait(self._interval)

    def scan_once(self, prev):
        """采样一帧，只在上升沿回调；返回本帧状态供下一帧比较。

        `on_tick` 把定时落盘折叠进采样线程（架构 §4：存储不单独占线程）。
        抽成独立方法，便于离线验证"连续 20 帧同一键 → 只计 1 次"。
        """
        current = {vk: bool(self._read(vk)) for vk in self._watched}
        ts = time.perf_counter()
        for vk in metrics.rising_edges(prev, current):
            self._emit(vk, ts)
        if self._on_tick is not None:
            self._on_tick()
        return current


# --------------------------------------------------------------------------
# 模块
# --------------------------------------------------------------------------
class KeyboardModule:
    name = "keyboard"

    @staticmethod
    def default_config():
        return {
            "enabled": True,
            "mode": "poll",              # "poll" | "hook"
            "poll_hz": 50,
            "active_gap_s": 60,
            "track_kpm": True,
            "count_injected": False,     # 仅 hook 模式有效
        }
        # 注：没有"是否记录键名"的开关，记录每键次数是核心功能（§5）
        # 落盘频率不是用户可调项，见 §6.4 分级（构造函数参数仅用于测试注入）

    def __init__(self, cfg=None, bus=None, clock=None, storage=None, platform_ctx=None,
                 data_dir=None, now_fn=None, read_fn=None, mono_fn=None,
                 state_flush_s=DEFAULT_STATE_FLUSH_S, tables_flush_s=DEFAULT_TABLES_FLUSH_S):
        self.cfg = dict(self.default_config())
        self.cfg.update(cfg or {})
        self.bus = bus
        self.clock = clock
        self.storage = storage
        self.platform_ctx = platform_ctx

        self.data_dir = data_dir or _project_data_dir()
        self.keys_file = store.keys_path(self.data_dir)
        self.daily_file = store.daily_path(self.data_dir)
        self.state_file = store.state_path(self.data_dir)

        self._now = now_fn or self._clock_now
        self._mono = mono_fn or time.monotonic
        self._read_fn = read_fn
        self._active_gap = float(self.cfg.get("active_gap_s", 60.0))
        self._track_kpm = bool(self.cfg.get("track_kpm", True))
        self._state_interval = max(1.0, float(state_flush_s))
        self._tables_interval = max(1.0, float(tables_flush_s))

        self._lock = threading.RLock()
        self._today = metrics.new_counters()
        self._session = metrics.new_counters()
        self._kpm_today = deque()
        self._kpm_session = deque()
        self._down = set()
        self._day = self._now().strftime("%Y-%m-%d")
        self._first_key = None
        self._last_key = None
        self._dirty = False
        self._state = "ok"
        self._error = None

        self._poller = None
        self._timer = None
        self._stop_evt = threading.Event()
        self._next_state = 0.0
        self._next_tables = 0.0
        self._started = False

    @property
    def mode(self):
        return self.cfg.get("mode", "poll")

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
            self._stop_evt.clear()
            if self.mode == "hook":
                self._start_hook()
            else:
                self._start_poller()
            # 首启即落盘（有按键时才有内容，见 §6.1/§6.3 空日不写）
            self.save_tables(force=True)
            self.save_state_only(force=True)
            now = self._mono()
            self._next_state = now + self._state_interval
            self._next_tables = now + self._tables_interval
        except Exception as exc:           # 采集失败不拖垮整个进程
            self._state = "error"
            self._error = str(exc)

    def _start_poller(self):
        self._poller = Poller(self._press, hz=self.cfg.get("poll_hz", 50),
                              read_fn=self._read_fn, stop_evt=self._stop_evt,
                              on_tick=self._tick)
        self._poller.start()

    def _start_hook(self):
        """hook 模式：必须有 HookHost 提供 key.press，否则降级为 poll 并显式标记。"""
        if not self._hookhost_available():
            self._state = "degraded"
            self._error = ("hook 模式需要 platform/hookhost 提供键盘事件源，"
                           "当前未检测到；已回退 poll 模式（可能漏检 < 20 ms 的极短按键，"
                           "且无法过滤软件注入）")
            self._start_poller()
            return

        self.bus.subscribe("key.press", self._on_key_event)
        try:
            self.bus.subscribe("day.rollover", self._on_rollover_event)
        except Exception:
            pass
        # hook 模式没有采样线程，落盘需要自己的定时线程
        self._timer = threading.Thread(target=self._flush_loop, name="kb-flush", daemon=True)
        self._timer.start()

    def _hookhost_available(self):
        """判定 HookHost 是否真的存在。

        判定顺序（任一成立即可）:
            1. platform_ctx.hookhost 非空且未显式声明不可用
            2. platform_ctx.hooks_alive is True
            3. bus 具备 subscribe 且已声明支持 key.press（bus.topics 含该主题）
        仅"有 bus" 不足以证明有 HookHost —— 那正是之前静默降级的原因。
        """
        ctx = self.platform_ctx
        provider = getattr(ctx, "hookhost", None) if ctx is not None else None
        if provider is not None:
            return bool(getattr(provider, "available", True))
        if ctx is not None and getattr(ctx, "hooks_alive", None) is True:
            return True
        topics = getattr(self.bus, "topics", None)
        if isinstance(topics, dict) and "key.press" in topics:
            return True
        return False

    def stop(self):
        self._stop_evt.set()               # 必须先置位：轮询线程与定时线程共用该事件
        if self._timer is not None:
            self._timer.join(2.0)
            self._timer = None
        if self._poller is not None:
            self._poller.join(2.0)
            self._poller = None
        if self.bus is not None:
            self._unsubscribe()
        try:
            self.save_tables(force=True)       # stop 必须落表（§6.4）
            self.save_state_only(force=True)
        except Exception as exc:
            self._state = "error"
            self._error = str(exc)
        self._started = False

    # -- 事件入口 --------------------------------------------------------
    def _press(self, vk, ts):
        """一次物理按下。热路径：只做内存计数。

        未收录的 VK 不会进入 key_counts，因此也不置 first/last/dirty
        （否则会写出"有时间、无键"的空日行）。
        """
        if not self.cfg.get("enabled", True):
            return
        with self._lock:
            name = metrics.apply_press(self._today, vk, ts, self._active_gap,
                                       self._kpm_today, self._track_kpm)
            if name is None:
                return
            metrics.apply_press(self._session, vk, ts, self._active_gap,
                                self._kpm_session, self._track_kpm)
            wall = self._now()
            if self._first_key is None:
                self._first_key = wall
            self._last_key = wall
            self._dirty = True

    def _on_key_event(self, event):
        """hook 模式：订阅 key.press。自动重复用按键状态集合去除（§4.1）。"""
        action = _field(event, "action")
        vk = _field(event, "vk")
        if action == "up":
            self._down.discard(vk)
            return
        if action != "down" or vk is None:
            return
        if _field(event, "injected") and not self.cfg.get("count_injected", False):
            return
        if vk in self._down:
            return                            # 长按自动重复：只计首次 down（§4.1）
        self._down.add(vk)
        ts = _field(event, "ts")
        # 兜底必须与 poll 同源（perf_counter）；用 epoch 会与既有 last_ts 混算，活跃时长失真
        self._press(vk, time.perf_counter() if ts is None else ts)

    # -- 跨天 ------------------------------------------------------------
    def on_rollover(self, date):
        with self._lock:
            self.save_tables(force=True)       # 旧的一天必须落表（§6.4 跨天）
            self.save_state_only(force=True)
            self._day = date.strftime("%Y-%m-%d") if isinstance(date, datetime) else str(date)
            metrics.reset_counters(self._today)
            self._kpm_today.clear()
            self._first_key = None
            self._last_key = None
            self._down.clear()
            self._dirty = False
        # 新的一天从空开始：不写任何行，等首次按键（§6.1 空日不写行）

    def maybe_rollover(self):
        """main 未发布 day.rollover 时由定时器兜底。"""
        now = self._now()
        if now.strftime("%Y-%m-%d") != self._day:
            self.on_rollover(now)
            return True
        return False

    # -- 落盘（分级，§6.4）-----------------------------------------------
    def save_state_only(self, force=False):
        """只写 state.json：30 s 一次，~2 KB，不随历史增长。"""
        with self._lock:
            if not self._today["key_counts"]:
                return None                # 当日无按键：不产生该文件（§6.3）
            store.save_state(
                self.state_file,
                metrics.counters_to_payload(self._today),
                metrics.counters_to_payload(self._session),
                self._day, self._first_key, self._last_key,
                extra={"mode": self.mode, "state": self._state},
            )
            return self.state_file

    def save_tables(self, force=False):
        """写 keys.csv 与 daily.csv：10 min + 跨天 + stop（整段重写，代价高）。"""
        with self._lock:
            counts = self._today["key_counts"]
            if not counts:
                return None                # 当日无按键：不产生该文件（§6.1）
            if not force and not self._dirty:
                return None                # 无新增按键则不必重写整表
            store.upsert_keys(self.keys_file, self._day, counts)
            row = store.build_daily_row(self._today, self._day, self._first_key, self._last_key)
            store.upsert_daily(self.daily_file, row)
            self._dirty = False
            return row

    def _flush_loop(self):
        while not self._stop_evt.wait(0.5):
            self._tick()

    def _tick(self):
        """定时落盘检查：state 与 tables 各按自己的周期（§6.4）。"""
        now = self._mono()
        try:
            if self.maybe_rollover():
                return
            if now >= self._next_state:
                self._next_state = now + self._state_interval
                self.save_state_only()
            if now >= self._next_tables:
                self._next_tables = now + self._tables_interval
                self.save_tables()
        except OSError as exc:
            self._state = "error"
            self._error = str(exc)

    # -- 展示 ------------------------------------------------------------
    def snapshot(self):
        """结构严格对应 §5.2；总次数与类别由 derived_totals 现算。"""
        with self._lock:
            return {
                "today": metrics.counters_view(self._today),
                "session": metrics.counters_view(self._session),
                "first_key": self._first_key.strftime("%H:%M:%S") if self._first_key else None,
                "last_key": self._last_key.strftime("%H:%M:%S") if self._last_key else None,
                "mode": self.mode,
                "state": self._state,
                "error": self._error,
            }

    # -- 内部 ------------------------------------------------------------
    def _restore(self):
        state = store.load_state(self.state_file)
        today_str = self._now().strftime("%Y-%m-%d")
        self._day = today_str
        inherit_today, inherit_session = store.inherit_rule(state, today_str)
        if not state:
            return
        if inherit_today:
            self._adopt(metrics.counters_from_payload(state.get("today")), self._today)
            self._first_key = _parse_hms(state.get("first_key"), self._now())
            self._last_key = _parse_hms(state.get("last_key"), self._now())
        if inherit_session:
            self._adopt(metrics.counters_from_payload(state.get("session")), self._session)

    @staticmethod
    def _adopt(restored, target):
        """重启继承：逐键相加，不做类别层面合并（§6.3）。"""
        metrics.merge_key_counts(target["key_counts"], restored["key_counts"])
        target["active_seconds"] += restored["active_seconds"]
        target["peak_kpm"] = max(target["peak_kpm"], restored["peak_kpm"])

    def _on_rollover_event(self, date):
        self.on_rollover(date)

    def _unsubscribe(self):
        for topic, handler in (("key.press", self._on_key_event),
                               ("day.rollover", self._on_rollover_event)):
            try:
                self.bus.unsubscribe(topic, handler)
            except Exception:
                try:
                    self.bus.unsubscribe(handler)
                except Exception:
                    pass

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
