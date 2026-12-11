# -*- coding: utf-8 -*-
"""键盘模块：按键计数、分类派生、15 分钟分桶（规格见 docs/12-keyboard.md）。

两种采集模式（§2）:
    poll（默认）: GetAsyncKeyState 定时轮询上升沿，**不安装任何钩子**，对杀软友好
    hook       : 订阅 HookHost 的 key.press 事件，零漏检、可过滤注入，但有被拦截风险

职责边界（架构文档 §3.1）:
    - 不调用 SetWindowsHookEx；钩子只存在于 platform/hookhost.py
    - 只读写 data/keyboard_keys.csv、data/keyboard_daily.csv、
      data/keyboard_buckets.csv、data/keyboard_state.json
    - 只读 config 的 keyboard 段
    - 按键热路径内不做磁盘 I/O、不做日志格式化

隐私（§1.2 修订版）:
    落盘只有键名与次数；vk 在 metrics.key_name() 内转成键名后即丢弃。
    不记录顺序、不记录时间戳、不做组合键识别。
    15 分钟分桶只存桶内按键总数，不与键名关联。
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

DEFAULT_STATE_FLUSH_S = 30.0     # §6.4: state.json 30 s
DEFAULT_TABLES_FLUSH_S = 600.0   # §6.4: keys.csv / daily.csv 10 min + 跨天 + stop
ROLLOVER_CHECK_S = 0.5           # 跨天检查门控（每帧 strftime 折合 0.09 个百分点）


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

    def __init__(self, emit, hz=50, watched=None, read_fn=None, stop_evt=None,
                 on_tick=None, on_error=None):
        super().__init__(name="poll_key", daemon=True)
        self._emit = emit
        self._read = read_fn or _async_key_state_reader()
        self._watched = tuple(watched or metrics.watched_vks())
        self._interval = 1.0 / max(1.0, float(hz))
        self._stop_evt = stop_evt or threading.Event()
        self._on_tick = on_tick
        self._on_error = on_error

    def run(self):
        """采样循环。任何异常都不得让线程退出。

        线程静默死亡比崩溃更糟：托盘会继续显示"正常"和最后一次的数值，
        用户以为在统计，实际已停。异常交给 on_error 变成 state=error。
        """
        size = len(self._watched)
        prev = [False] * size
        cur = [False] * size
        while not self._stop_evt.is_set():
            try:
                self.scan_once(prev, cur)
            except Exception as exc:           # noqa: BLE001 —— 线程兜底，必须最宽
                if self._on_error is not None:
                    self._on_error(exc)
            prev, cur = cur, prev              # ping-pong：热路径无列表分配
            self._stop_evt.wait(self._interval)

    def scan_once(self, prev, cur=None):
        """采样一帧，只在上升沿回调；返回本帧状态供下一帧比较。

        `cur` 传入时原地覆写（热路径零分配），不传则新建列表（离线单帧调用）。
        `on_tick` 把定时落盘折叠进采样线程（架构 §4：存储不单独占线程）。
        抽成独立方法，便于离线验证"连续 20 帧同一键 → 只计 1 次"。
        """
        if cur is None:
            cur = [False] * len(self._watched)
        read = self._read
        emit = self._emit
        watched = self._watched
        ts = None
        for index in range(len(watched)):
            down = read(watched[index])
            cur[index] = down
            if down and not prev[index]:
                if ts is None:                 # 同帧多个上升沿共用一个时间戳
                    ts = time.perf_counter()
                emit(watched[index], ts)
        if self._on_tick is not None:
            self._on_tick()
        return cur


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
            "bucket_enabled": False,     # 15 分钟分桶默认关（隐私：作息指纹）
            "bucket_minutes": 15,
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
        self.buckets_file = store.buckets_path(self.data_dir)
        self.state_file = store.state_path(self.data_dir)

        self._now = now_fn or self._clock_now
        self._mono = mono_fn or time.monotonic
        self._read_fn = read_fn
        self._state_interval = max(1.0, float(state_flush_s))
        self._tables_interval = max(1.0, float(tables_flush_s))

        self._lock = threading.RLock()
        self._today = metrics.new_counters()
        self._buckets = {}               # 今日 {桶号: 次数}，跨天清空
        self._down = set()
        self._day = self._now().strftime("%Y-%m-%d")
        self._first_key = None
        self._last_key = None
        self._dirty = False
        self._state = "ok"
        self._error = None
        # 错误恢复基线：error 是临时态，下一帧/下一次落盘成功就回落到基线
        self._base_state = "ok"
        self._base_error = None

        self._poller = None
        self._timer = None
        self._stop_evt = threading.Event()
        self._next_state = 0.0
        self._next_tables = 0.0
        self._next_rollover = 0.0
        self._started = False
        # 从磁盘继承只在本进程首次 start 发生一次
        self._restored = False

    @property
    def mode(self):
        return self.cfg.get("mode", "poll")

    @property
    def bucket_enabled(self):
        """每次读 cfg：允许中途开关（关闭即停累加、停落盘，历史桶不删）。"""
        return bool(self.cfg.get("bucket_enabled", False))

    @property
    def effective_mode(self):
        """实际生效的采集方式（架构 §6.2 强制字段）。

        `mode` 永远是配置值；本字段是"真正在跑什么"：
            disabled -> "none"（没采）
            degraded -> "poll"（要 hook，没 HookHost，已回退）
            其余     -> 与 mode 相同
        """
        if self._state == "disabled":
            return "none"
        if self._state == "degraded":
            return "poll"
        return self.mode

    # -- 生命周期 --------------------------------------------------------
    def start(self):
        """幂等启动。

        从磁盘继承**只在本进程首次 start** 发生一次：托盘"暂停/继续"是常规操作，
        每次 start 都重新合并 state.json 会把当日计数翻倍。
        恢复时若已跨天，走 on_rollover 结算旧日、清零今日。
        """
        if self._started:
            return
        self._started = True
        if not self.cfg.get("enabled", True):
            self._state = "disabled"
            return
        try:
            if self._restored:
                self.maybe_rollover()      # 同进程暂停后恢复：只补跨天，不碰磁盘继承
            else:
                self._restore()
                self._restored = True
            self._stop_evt.clear()
            if self.mode == "hook":
                self._start_hook()
            else:
                self._start_poller()
            # 首启即落盘（有按键时才有内容，见 §6.1/§6.3 空日不写）
            self.save_tables(force=True)
            self.save_state_only()
            now = self._mono()
            self._next_state = now + self._state_interval
            self._next_tables = now + self._tables_interval
            self._next_rollover = now + ROLLOVER_CHECK_S
        except Exception as exc:           # 采集失败不拖垮整个进程
            self._mark_error(exc)

    def _start_poller(self):
        self._poller = Poller(self._press, hz=self.cfg.get("poll_hz", 50),
                              read_fn=self._read_fn, stop_evt=self._stop_evt,
                              on_tick=self._tick, on_error=self._mark_error)
        self._poller.start()

    def _start_hook(self):
        """hook 模式：必须有 HookHost 提供 key.press，否则降级为 poll 并显式标记。"""
        if not self._hookhost_available():
            self._state = "degraded"
            self._base_state = "degraded"
            self._error = ("hook 模式需要 platform/hookhost 提供键盘事件源，"
                           "当前未检测到；已回退 poll 模式（可能漏检 < 20 ms 的极短按键，"
                           "且无法过滤软件注入）")
            self._base_error = self._error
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
            self.save_state_only()
        except Exception as exc:
            self._mark_error(exc)
        self._started = False

    # -- 事件入口 --------------------------------------------------------
    def _press(self, vk, ts):
        """一次物理按下。热路径：只做内存计数。

        未收录的 VK 不会进入 key_counts，因此也不置 first/last/dirty，
        也不进分桶（否则会写出"有时间、无键"的空日行）。
        """
        if not self.cfg.get("enabled", True):
            return
        with self._lock:
            name = metrics.apply_press(self._today, vk, ts)
            if name is None:
                return
            wall = self._now()            # 复用同一次取时间，不额外取钟
            if self.bucket_enabled:
                metrics.bump_bucket(self._buckets, wall)
            if self._first_key is None:
                self._first_key = wall
            self._last_key = wall
            self._dirty = True

    def _on_key_event(self, event):
        """hook 模式：订阅 key.press。自动重复用按键状态集合去除（§4.1）。

        TODO：`_down` 无超时清理。某键的 up 事件丢失时
        该键会一直不计，直到跨天或重启。hook 模式至今未启用（HookHost 未落地），
        清理逻辑无法验证，故先记录不实现。
        """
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
            self.save_tables(force=True)       # 旧的一天必须落表（§6.4 跨天），含全部桶
            self.save_state_only()
            self._day = date.strftime("%Y-%m-%d") if isinstance(date, datetime) else str(date)
            metrics.reset_counters(self._today)
            self._buckets.clear()              # 先落盘再清空，昨日桶绝不进今日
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
    def save_state_only(self):
        """只写 state.json：30 s 一次，~2 KB，不随历史增长。"""
        with self._lock:
            if not self._today["key_counts"]:
                return None                # 当日无按键：不产生该文件（§6.3）
            store.save_state(
                self.state_file,
                metrics.counters_to_payload(self._today),
                self._day, self._first_key, self._last_key,
                extra={"mode": self.mode, "state": self._state},
                now_fn=self._now,          # saved_at 必须走注入时钟（可离线固定）
            )
            return self.state_file

    def save_tables(self, force=False):
        """写 keys.csv / daily.csv / buckets.csv：10 min + 跨天 + stop（整段重写，代价高）。"""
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
            self._flush_buckets()          # 与基础层同一落盘时机（§3.2）
            return row

    def _flush_buckets(self):
        """只写非零桶，整日块覆盖。关闭开关时不产生任何 buckets 文件。"""
        if not self.bucket_enabled or not self._buckets:
            return None
        buckets = {metrics.bucket_label(index): count
                   for index, count in self._buckets.items() if count > 0}
        return store.upsert_buckets(self.buckets_file, self._day, buckets)

    def apply_bucket(self, enabled, minutes=None):
        """中途切换分时段统计。`bucket_enabled` 是 property，改 cfg 即生效。

        关闭前把已累计的桶落盘一次，再停累加——否则最后一段会静默丢失。
        """
        enabled = bool(enabled)
        if not enabled:
            try:
                self._flush_buckets()      # 此刻 property 仍为真，能写
            except Exception:
                pass
        self.cfg["bucket_enabled"] = enabled
        if minutes is not None:
            self.cfg["bucket_minutes"] = max(1, int(minutes))

    def flush(self):
        """立即把内存计数落盘，不等 10 min 定时器。

        供托盘「查看图表」这类"我现在就要看"的场景调用：报告是纯读文件的，
        不先落盘就会看到最多 10 分钟前的数据。空日不写任何文件（§6.1）。
        """
        self.save_state_only()
        return self.save_tables(force=True)

    def _flush_loop(self):
        while not self._stop_evt.wait(0.5):
            self._tick()

    def _tick(self):
        """定时落盘检查：state 与 tables 各按自己的周期（§6.4）。

        跨天检查按 ROLLOVER_CHECK_S 门控：每帧 `strftime` 折合约 0.09 个百分点，
        而日期只有落到落盘节拍上才有意义。
        异常一律转成 error，并在下一次成功时自动恢复（裁决 5）。
        """
        now = self._mono()
        try:
            if now >= self._next_rollover:
                self._next_rollover = now + ROLLOVER_CHECK_S
                if self.maybe_rollover():
                    return
            if now >= self._next_state:
                self._next_state = now + self._state_interval
                self.save_state_only()
            if now >= self._next_tables:
                self._next_tables = now + self._tables_interval
                self.save_tables()
        except Exception as exc:           # csv.Error 之类不得静默杀死线程
            self._mark_error(exc)
        else:
            self._recover()

    def _mark_error(self, exc):
        """统一错误出口：置 error，但不改变采集是否在跑（线程必须活着）。"""
        self._state = "error"
        self._error = str(exc)

    def _recover(self):
        """一次成功即把临时 error 收回基线，避免瞬时故障永久卡在 error。

        基线可能是 degraded：降级原因单独存在 _base_error，恢复时原样还原。
        """
        if self._state == "error":
            self._state = self._base_state
            self._error = self._base_error

    # -- 展示 ------------------------------------------------------------
    def snapshot(self):
        """结构严格对应 §5.2 + 架构 §6.2 的 effective_mode；总数与类别现算。

        只按日统计，**没有"本次开机"累计**（2026-12-11 用户裁定：去掉 session）。
        `buckets_active`：分桶关 -> None（未采集）；开且无事件 -> 0；开且有事件 -> 非零桶数。
        """
        with self._lock:
            today = metrics.counters_view(self._today)
            today["buckets_active"] = self._buckets_active(self._buckets)
            return {
                "today": today,
                "first_key": self._first_key.strftime("%H:%M:%S") if self._first_key else None,
                "last_key": self._last_key.strftime("%H:%M:%S") if self._last_key else None,
                "mode": self.mode,
                "effective_mode": self.effective_mode,
                "state": self._state,
                "error": self._error,
            }

    def _buckets_active(self, buckets):
        if not self.bucket_enabled:
            return None
        return len(buckets)

    # -- 内部 ------------------------------------------------------------
    def _restore(self):
        """从 state.json 继承（**只在本进程首次 start 调用**，）。

        跨日一律不继承 today：昨日计数绝不写进今日行（first/last 一并清空）。
        只按日统计，没有"本次开机"段可继承（2026-12-11 去掉 session）。
        """
        today_str = self._now().strftime("%Y-%m-%d")
        self._day = today_str
        state = store.load_state(self.state_file)
        if not state:
            return
        if store.inherit_today(state, today_str):
            self._adopt(metrics.counters_from_payload(state.get("today")), self._today)
            self._first_key = _parse_hms(state.get("first_key"), self._now())
            self._last_key = _parse_hms(state.get("last_key"), self._now())
            self._restore_buckets(today_str)
        else:
            # 同一进程内换新实例（暂停/恢复）时内存里可能还留着昨日的计数
            metrics.reset_counters(self._today)
            self._buckets.clear()
            self._first_key = None
            self._last_key = None
            self._down.clear()

    @staticmethod
    def _adopt(restored, target):
        """重启继承：逐键相加，不做类别层面合并（§6.3）。"""
        metrics.merge_key_counts(target["key_counts"], restored["key_counts"])

    def _restore_buckets(self, today_str):
        """把该日已落盘的分桶读回内存（2026-12-11 修）。

        没有这一步，`upsert_buckets` 的"整日块覆盖"会在进程重启后的第一次
        flush 里把当天此前的桶全部抹掉——日表总量是继承来的，桶却从 0 开始，
        图表会静默少画大半天。
        """
        if not self.bucket_enabled:
            return
        try:
            loaded = store.load_today_buckets(self.buckets_file, today_str,
                                              metrics.bucket_index)
        except Exception:
            return                      # 桶文件坏了不阻断采集，最多少画几格
        if loaded:
            self._buckets.clear()
            self._buckets.update(loaded)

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
