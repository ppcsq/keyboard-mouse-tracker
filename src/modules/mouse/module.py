# -*- coding: utf-8 -*-
"""mouse 模块：鼠标移动 + 鼠标点击（对应 docs/20-mouse.md，合并 mouse_move 与 mouse_click）。

结构与职责（§3.1）:
    一个 Poller 线程（名 `poll_mouse`），每帧按顺序做三件事：
        1. GetCursorPos                -> 移动分支（1 次系统调用）
        2. GetAsyncKeyState × 5        -> 点击分支（5 次系统调用）
        3. 分发到两个独立分支，各自 try/except（§7 失败隔离）
    每帧只允许这 6 次输入系统调用；帧内**不做磁盘 I/O、不做日志格式化、不拼字符串**。
    字符串只出现在落盘与 snapshot 路径上。

失败隔离（§7）:
    move 与 click 各自维护 state/error，聚合 state 取较严重者。
    移动分支抛异常时点击照常计数——这是合并唯一的真实技术风险。

未采集不等于 0（§5）:
    分项开关关闭的一侧整组写空，snapshot 对应段返回 None。

落盘分级（§8）:
    mouse_state.json  30 s + 跨天 + stop；mouse_daily.csv  10 min + 跨天 + stop；
    mouse_buckets.csv 与 daily 同频（默认关闭，开启时只写非零桶）；
    空日（move_px==0 且无点击）三个文件都不写。
"""

import os
import threading
import time
from datetime import datetime

try:                       # 作为包被导入（main 走这条）
    from . import metrics, store
except ImportError:        # 作为独立文件被导入（测试场景）
    import metrics
    import store

try:
    from platform_win import win32
except ImportError:        # 测试只把模块目录加进 sys.path 时
    win32 = None

try:
    from core.storage import Storage as _CoreStorage
except ImportError:
    _CoreStorage = None

DEFAULT_STATE_FLUSH_S = 30.0      # §8：state.json 30 s
DEFAULT_TABLE_FLUSH_S = 600.0     # §8：daily.csv 10 min

RAWINPUT_DEFERRED = (
    "high_precision 已开启但 Raw Input 不可用；位移仍按 GetCursorPos 计，"
    "手部距离不统计"
)


def _project_data_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.abspath(os.path.join(here, os.pardir, os.pardir, os.pardir))
    return os.path.join(root, "data")


# --------------------------------------------------------------------------
# 采集线程
# --------------------------------------------------------------------------
class Poller(threading.Thread):
    """按固定频率调用 Scan()。标称 poll_hz=50，受系统定时器精度限制实际约 32 Hz。

    线程本身**不得因异常退出**（§7）：scan_once 内部已按分支隔离，这里再兜一层，
    保证任何未预料的异常都不会让采集静默停止（错误由 on_error 上报到模块状态）。
    """

    def __init__(self, scan, hz=50, stop_evt=None, on_error=None):
        super().__init__(name="poll_mouse", daemon=True)
        self._scan = scan
        self._interval = 1.0 / max(1.0, float(hz))
        self._stop_evt = stop_evt or threading.Event()
        self._on_error = on_error

    def run(self):
        while not self._stop_evt.is_set():
            try:
                self._scan()
            except Exception as exc:          # 兜底：不退出，只上报
                if self._on_error is not None:
                    self._on_error(exc)
            self._stop_evt.wait(self._interval)


# --------------------------------------------------------------------------
# 模块
# --------------------------------------------------------------------------
class MouseModule:
    name = "mouse"

    @staticmethod
    def default_config():
        return {
            "enabled": True,
            "move_enabled": True,          # 分项开关：可只关移动
            "click_enabled": True,         # 分项开关：可只关点击（隐私）
            "poll_hz": 50,                 # 标称；实际约 32 Hz（架构 §4）
            "max_jump_px": 2500,           # 单帧位移上限：超过视为瞬移，不计距离
            "high_precision": False,       # 开启才统计手部距离（依赖 Raw Input）
            "mouse_dpi": 1000,             # 手部距离换算依据，按实际鼠标填
            "bucket_enabled": False,       # 15 分钟分桶（默认关：作息指纹）
            "bucket_minutes": 15,
            "flush_state_s": DEFAULT_STATE_FLUSH_S,
            "flush_table_s": DEFAULT_TABLE_FLUSH_S,
        }
        # 落盘频率是用户可调项（§5 列出 flush_state_s / flush_table_s），
        # 另有两个同名构造参数仅供测试注入。

    def __init__(self, cfg=None, bus=None, clock=None, storage=None, platform_ctx=None,
                 data_dir=None, now_fn=None, cursor_fn=None, key_state_fn=None,
                 screen=None, mono_fn=None,
                 state_flush_s=None, table_flush_s=None):
        self.cfg = dict(self.default_config())
        self.cfg.update(cfg or {})
        self.bus = bus
        self.clock = clock
        self.platform_ctx = platform_ctx

        self.data_dir = data_dir or _project_data_dir()
        self.storage = storage if storage is not None else self._make_storage(self.data_dir)

        self._now = now_fn or self._clock_now
        self._mono = mono_fn or self._clock_mono
        # 两个可注入的采集源：默认取 platform_win.win32（真实系统调用）
        self._read_cursor = cursor_fn or (win32.get_cursor_pos if win32 else _no_cursor)
        self._read_key = key_state_fn or (win32.get_async_key_state if win32 else _no_key)

        self._screen = self._resolve_screen(screen)
        self._mm_per_px = (self._screen.mm_per_px if self._screen is not None
                           else metrics.FALLBACK_MM_PER_PX)
        self._dpi = float(self.cfg.get("mouse_dpi") or metrics.FALLBACK_DPI)
        self._hand_on = bool(self.cfg.get("high_precision", False))
        self._raw = None                    # 平台给的 take() 源，start() 时确认

        enabled = bool(self.cfg.get("enabled", True))
        self._move_on = enabled and bool(self.cfg.get("move_enabled", True))
        self._click_on = enabled and bool(self.cfg.get("click_enabled", True))

        self._max_jump = float(self.cfg.get("max_jump_px", 2500))
        self._bucket_on = bool(self.cfg.get("bucket_enabled", False))
        self._bucket_minutes = max(1, int(self.cfg.get("bucket_minutes",
                                                      metrics.BUCKET_MINUTES)))
        self._state_interval = max(1.0, float(
            state_flush_s if state_flush_s is not None else self.cfg.get("flush_state_s", 30)))
        self._table_interval = max(1.0, float(
            table_flush_s if table_flush_s is not None else self.cfg.get("flush_table_s", 600)))

        self._lock = threading.RLock()
        self._today = {"move": metrics.new_move(), "click": metrics.new_click()}
        # 15 分钟分桶：{桶号: {"click_total": int, "move_px": float}}，跨天清空。
        # 桶不落 state.json：开关关闭时它根本不存在，开启时按日整块覆盖。
        self._buckets = {}
        self._buckets_dirty = False
        # 按键状态双缓冲（不落盘）：热路径每帧原地覆写 cur，与 prev 交换后比上升沿
        self._states_cur = [0] * len(metrics.MOUSE_VKS)
        self._states_prev = [0] * len(metrics.MOUSE_VKS)

        now = self._now()
        self._day = now.strftime("%Y-%m-%d")
        self._day_key = (now.year, now.month, now.day)

        self._move_base = "ok" if self._move_on else "disabled"
        self._click_base = "ok" if self._click_on else "disabled"
        self._move_state = self._move_base
        self._click_state = self._click_base
        self._move_error = None
        self._click_error = None
        self._move_degrade = None      # 降级原因（不是异常，不随成功帧清除）
        self._click_degrade = None
        self._move_fails = 0
        self._click_fails = 0
        self._fatal = None                 # 落盘等模块级失败

        self._dirty = False
        self._poller = None
        self._subscribed = {}
        self._stop_evt = threading.Event()
        mono_now = self._mono()
        self._next_state = mono_now + self._state_interval
        self._next_table = mono_now + self._table_interval
        self._started = False
        self._stopped = False

    # -- 只读属性 --------------------------------------------------------
    @property
    def mode(self):
        """合并后取消 hook 模式（§6）：配置与生效模式恒为 poll。"""
        return "poll"

    @property
    def effective_mode(self):
        return "poll"

    # -- 生命周期 --------------------------------------------------------
    def start(self):
        if self._started:
            return
        self._started = True
        self._stopped = False
        if not self.cfg.get("enabled", True):
            self._move_state = self._click_state = "disabled"
            return
        try:
            try:
                self._restore()            # 状态文件损坏不得阻断采集
            except Exception as exc:
                self._fail(exc)
            self._degrade_if_needed()
            self._stop_evt.clear()
            self._subscribe()
            self._poller = Poller(self.scan_once, hz=self.cfg.get("poll_hz", 50),
                                  stop_evt=self._stop_evt, on_error=self._fail)
            self._poller.start()
            now = self._mono()
            self._next_state = now + self._state_interval
            self._next_table = now + self._table_interval
            # 首启即落盘；空日不产生任何文件（§8）
            self._flush_state(force=True)
            self._flush_table(force=True)
            self._flush_buckets(force=True)
        except Exception as exc:           # 采集失败不拖垮整个进程
            self._fail(exc)

    def stop(self):
        """幂等：第二次调用不重复落盘、不重复累加（§9 用例）。"""
        if self._stopped and not self._started:
            return
        self._stop_evt.set()
        if self._poller is not None:
            self._poller.join(2.0)
            self._poller = None
        self._unsubscribe()
        try:
            if self.cfg.get("enabled", True):
                self._flush_state(force=True)
                self._flush_table(force=True)
                self._flush_buckets(force=True)
        except Exception as exc:
            self._fail(exc)
        self._started = False
        self._stopped = True

    # -- 采集（热路径）---------------------------------------------------
    def scan_once(self):
        """一帧采样。帧内只做内存操作：无 I/O、无日志、无字符串拼接。"""
        wall = self._now()
        if (wall.year, wall.month, wall.day) != self._day_key:
            # 跨天先结算（与 legacy tick() 同序），保证零点后的第一帧计入新的一天
            try:
                self.on_rollover(wall)
            except Exception as exc:
                self._fail(exc)
            wall = self._now()
        mono = self._mono()
        bucket = metrics.bucket_of(wall, self._bucket_minutes) if self._bucket_on else -1

        # Raw Input 硬件位移：无论是否入账都要取走，否则会跨帧积压。
        # take() 内部只有一次加锁 + 清零，无 I/O，热路径可用。
        if self._raw is not None:
            try:
                counts = self._raw.take()
            except Exception:
                counts = 0.0
            if counts > 0.0 and self._move_on:
                self._today["move"]["hand_counts"] += counts
                self._dirty = True

        if self._move_on:
            try:
                self._scan_move(wall, bucket)
            except Exception as exc:       # 移动失败：只影响移动
                self._move_fails += 1
                self._move_state = "error"
                self._move_error = str(exc)
                # 异常帧的坐标不可信：不清 last_pos，恢复帧会把异常期间用户挪过的
                # 那段位移一次性算进来（跳变过滤只兜 >2500 px 的情况，兜不住全部）
                metrics.drop_position(self._today["move"])
            else:
                self._move_fails = 0
                self._recover("move")

        if self._click_on:
            try:
                self._scan_click(bucket)
            except Exception as exc:       # 点击失败：不影响移动
                self._click_fails += 1
                self._click_state = "error"
                self._click_error = str(exc)
            else:
                self._click_fails = 0
                self._recover("click")

        # 定时落盘调度：未到期时只做两次浮点比较，不进 _after_frame()
        if mono >= self._next_state or mono >= self._next_table:
            self._after_frame(mono)

    def _scan_move(self, wall, bucket):
        """移动分支：1 次 GetCursorPos + 纯计算。异常由 scan_once 捕获。"""
        pos = self._read_cursor()
        if pos is None:
            # 失败本帧跳过，且不能让恢复时算出一大段假位移
            metrics.drop_position(self._today["move"])
            return
        jump = self._max_jump
        today = self._today["move"]
        with self._lock:
            dist = metrics.apply_move(today, pos, wall, jump)
            if dist > 0.0 and self._bucket_on:
                self._bump_move(bucket, dist)
        if dist > 0.0:
            self._dirty = True

    def _scan_click(self, bucket):
        """点击分支：5 次 GetAsyncKeyState + 纯比较。异常由 scan_once 捕获。

        状态用两个预分配缓冲 ping-pong：每帧原地写 cur，算完上升沿再与 prev 交换。
        热路径因此没有列表分配、也没有 bool() 包装（0x8000 的整数直接当真值用）。
        """
        read = self._read_key
        cur = self._states_cur
        prev = self._states_prev
        for index, vk in enumerate(metrics.MOUSE_VKS):
            cur[index] = read(vk) & 0x8000
        edges = metrics.rising_edges(prev, cur)
        self._states_cur, self._states_prev = prev, cur
        if not edges:
            return
        today = self._today["click"]
        with self._lock:
            hit = metrics.apply_clicks(today, edges)
            if self._bucket_on:
                self._bump_click(bucket, len(hit))
        self._dirty = True

    def _bump_move(self, bucket, dist):
        """本帧位移累加到当前桶（调用方已持锁）。"""
        slot = self._buckets.get(bucket)
        if slot is None:
            slot = metrics.new_bucket()
            self._buckets[bucket] = slot
        slot["move_px"] += dist
        self._buckets_dirty = True

    def _bump_click(self, bucket, count):
        """本帧点击累加到当前桶（调用方已持锁）。一次按下就是一格，不做单击/双击区分。"""
        slot = self._buckets.get(bucket)
        if slot is None:
            slot = metrics.new_bucket()
            self._buckets[bucket] = slot
        slot["click_total"] += count
        self._buckets_dirty = True

    def _recover(self, branch):
        """该分支本帧成功：把 error 状态收回基线，并清掉异常文字。

        降级原因（degraded）单独存放，不因一次成功就消失——它是配置导致的持续状态。
        """
        if branch == "move":
            if self._move_state == "error":
                self._move_state = self._move_base
            if self._move_fails == 0:
                self._move_error = None
        else:
            if self._click_state == "error":
                self._click_state = self._click_base
            if self._click_fails == 0:
                self._click_error = None

    # -- 跨天 ------------------------------------------------------------
    def on_rollover(self, date):
        """跨天结算：先 flush 旧日的表与桶，再清零今日（只按日统计，无 session）。"""
        moment = date if isinstance(date, datetime) else datetime.combine(date, datetime.min.time())
        with self._lock:
            self._flush_state(force=True)
            self._flush_table(force=True)
            self._flush_buckets(force=True)       # 旧日的桶全部落盘后才清空
            self._day = moment.strftime("%Y-%m-%d")
            self._day_key = (moment.year, moment.month, moment.day)
            metrics.reset_move(self._today["move"])
            metrics.reset_click(self._today["click"])
            self._buckets.clear()
            self._buckets_dirty = False
            self._dirty = False
        # 新的一天从空开始：不写任何行，等首次动作（§8 空日不写）

    # -- 落盘（分级，§8）------------------------------------------------
    def _has_activity(self):
        move = self._today["move"] if self._move_on else None
        click = self._today["click"] if self._click_on else None
        return metrics.has_activity(move, click)

    def _flush_state(self, force=False):
        """只写 state.json：~800 B，不随历史增长。空日不写。"""
        if not self._has_activity():
            return None
        with self._lock:
            store.save_state(self.storage, self._day, self._today, self._now())
            self._fatal = None
        return store.state_path(self.storage)

    def _flush_table(self, force=False):
        """写 daily.csv：整表重写，10 min 一次；无新增动作时不重写。"""
        if not self._has_activity():
            return None
        if not force and not self._dirty:
            return None
        with self._lock:
            hand_m = None
            if self._raw is not None and self._move_on:
                hand_m = metrics.counts_to_meters(
                    self._today["move"]["hand_counts"], self._dpi)
            row = store.build_row(self._day, self._today["move"], self._today["click"],
                                  self._mm_per_px, hand_m,
                                  self._move_on, self._click_on)
            store.upsert_daily(self.storage, row)
            self._dirty = False
            self._fatal = None
        return row

    def _flush_buckets(self, force=False):
        """写 buckets.csv：整日块覆盖，与 daily 同频。分桶关或全天空桶时不写。"""
        if not self._bucket_on:
            return None
        if not force and not self._buckets_dirty:
            return None
        with self._lock:
            if not self._buckets:
                return None
            store.upsert_buckets(self.storage, self._day, self._buckets,
                                 self._bucket_minutes)
            self._buckets_dirty = False
            self._fatal = None
        return store.bucket_path(self.storage)

    def flush(self):
        """立即把内存计数落盘，不等 10 min 定时器。

        供托盘「查看图表」这类"我现在就要看"的场景调用：报告是纯读文件的，
        不先落盘就会看到最多 10 分钟前的数据。空日不写任何文件。
        """
        self._flush_state(force=True)
        self._flush_table(force=True)
        return self._flush_buckets(force=True)

    def _after_frame(self, mono):
        """定时落盘调度。热路径只到第一行的两次浮点比较。"""
        if mono < self._next_state and mono < self._next_table:
            return
        if mono >= self._next_state:
            self._next_state = mono + self._state_interval
            try:
                self._flush_state()
            except Exception as exc:
                self._fail(exc)
        if mono >= self._next_table:
            self._next_table = mono + self._table_interval
            try:
                self._flush_table()
                self._flush_buckets()
            except Exception as exc:
                self._fail(exc)

    # -- 展示 ------------------------------------------------------------
    def snapshot(self):
        """架构 §6.2 四字段 + 嵌套 today + 两项首末次时间（移动）。

        只按日统计，**没有"本次开机"累计**（2026-12-11 用户裁定：去掉 session）。
        """
        with self._lock:
            move_on = self._move_on
            click_on = self._click_on
            today = {
                "move": self._move_view(self._today["move"]) if move_on else None,
                "click": metrics.click_view(self._today["click"]) if click_on else None,
            }
            state, error = self._aggregate()
            return {
                "today": today,
                "first_move": metrics.hms(self._today["move"]["first_move"]) if move_on else None,
                "last_move": metrics.hms(self._today["move"]["last_move"]) if move_on else None,
                "mode": "poll",
                "effective_mode": "poll",
                "state": state,
                "error": error,
                "move_state": self._move_state,
                "click_state": self._click_state,
            }

    def _move_view(self, move):
        hand_m = None
        if self._raw is not None and self._move_on:
            hand_m = metrics.counts_to_meters(move.get("hand_counts") or 0.0, self._dpi)
        return metrics.move_view(move, self._mm_per_px, self._buckets_active(), hand_m)

    def apply_bucket(self, enabled, minutes=None):
        """中途切换分时段统计：开启从此刻记，关闭前把已累计的桶落盘。

        keyboard 用 property 每次读 cfg，天然支持中途切换；本模块把开关缓存成
        `_bucket_on`（热路径少一次字典查找），因此必须显式重算。
        暂停中调用也安全：只改状态，不启动采集。
        """
        enabled = bool(enabled)
        if minutes is not None:
            self._bucket_minutes = max(1, int(minutes))
        self.cfg["bucket_enabled"] = enabled
        if minutes is not None:
            self.cfg["bucket_minutes"] = self._bucket_minutes
        if enabled == self._bucket_on:
            return
        if not enabled:
            with self._lock:
                try:
                    self._flush_buckets(force=True)   # 先落盘，再停累加
                except Exception:
                    pass
                # 内存里的桶**不清**：`upsert_buckets` 是整日块覆盖，
                # 清掉后再开启会把当天此前的桶整块抹掉（与 CR-008 同一类坑）。
        self._bucket_on = enabled

    def _buckets_active(self):
        """当日非零桶数。分桶关 -> None（未采集）；开且无事件 -> 0（观测到 0）。"""
        if not self._bucket_on:
            return None
        return sum(1 for slot in self._buckets.values()
                   if slot["click_total"] > 0 or slot["move_px"] > 0.0)

    def _aggregate(self):
        """聚合状态：任一 error -> error；任一 degraded -> degraded；否则 ok（§7）。"""
        if not self.cfg.get("enabled", True):
            return "disabled", None
        if not self._move_on and not self._click_on:
            return "disabled", None
        states = []
        if self._move_on:
            states.append(self._move_state)
        if self._click_on:
            states.append(self._click_state)
        if self._fatal:
            return "error", self._fatal
        if "error" in states:
            state = "error"
        elif "degraded" in states:
            state = "degraded"
        else:
            state = "ok"
        parts = []
        if self._move_on:
            reason = self._move_error or self._move_degrade
            if reason:
                parts.append(str(reason))
        if self._click_on:
            reason = self._click_error or self._click_degrade
            if reason:
                parts.append(str(reason))
        return state, ("；".join(parts) if parts else None)

    def _aggregate_state(self):
        return self._aggregate()[0]

    # -- 内部 ------------------------------------------------------------
    def _restore(self):
        """从 state.json 恢复累计。**幂等**：pause/resume 不得重复累加。

        先清零再按继承规则回填（与 keyboard/mouse_click 同法），语义等价于
        "以 state.json 为准"。
        """
        with self._lock:
            metrics.reset_move(self._today["move"])
            metrics.reset_click(self._today["click"])
            self._dirty = False

        state = store.load_state(self.storage)
        now = self._now()
        self._day = now.strftime("%Y-%m-%d")
        self._day_key = (now.year, now.month, now.day)
        if not state:
            return
        if store.inherit_today(state, self._day):
            move, click = store.restore_pair(state.get("today"), now)
            metrics.merge_move(self._today["move"], move)
            metrics.merge_click(self._today["click"], click)
            self._restore_buckets()

    def _restore_buckets(self):
        """把该日已落盘的分桶读回内存（2026-12-11 修）。

        没有这一步，`upsert_buckets` 的"整日块覆盖"会在进程重启后的第一次
        flush 里把当天此前的桶全部抹掉——日表总量是继承来的，桶却从 0 开始，
        图表会静默少画大半天。
        """
        if not self._bucket_on:
            return
        try:
            loaded = store.load_today_buckets(self.storage, self._day,
                                              self._bucket_minutes)
        except Exception:
            return                      # 桶文件坏了不阻断采集，最多少画几格
        if loaded:
            self._buckets.clear()
            self._buckets.update(loaded)
            self._buckets_dirty = False

    def _degrade_if_needed(self):
        """开启手部距离需要 Raw Input；拿不到就地关闭并标 degraded，不崩不停。

        两种情况要分开：
          - **能力缺失**（平台没给源）：永久关闭 `_hand_on`，标 degraded
          - **源存在但未启动**（暂停态启动）：不降级也不接管，下次 start 重试
        混为一谈会让"暂停启动→恢复"之后手部距离永久失效。
        """
        if not self._hand_on:
            return

        ctx = self.platform_ctx
        if ctx is None:
            provider = None
        elif isinstance(ctx, dict):
            provider = ctx.get("rawinput")
        else:
            provider = getattr(ctx, "rawinput", None)

        if provider is None or not callable(getattr(provider, "take", None)):
            self._hand_on = False
            self._raw = None
            self._move_base = "degraded"
            if self._move_on and self._move_state != "error":
                self._move_state = "degraded"
            self._move_degrade = RAWINPUT_DEFERRED
            return

        if not getattr(provider, "started", True):
            self._raw = None
            return

        self._raw = provider
        try:
            provider.take()            # 丢弃启动前积压：暂停期间手没在"工作"
        except Exception:
            pass

    def _resolve_screen(self, screen):
        if screen is not None:
            return screen
        ctx = self.platform_ctx
        provided = getattr(ctx, "screen", None) if ctx is not None else None
        if isinstance(ctx, dict):
            provided = ctx.get("screen")
        if provided is not None:
            return provided
        try:
            from platform_win.screen import probe
            return probe()
        except Exception:
            return None

    def _make_storage(self, data_dir):
        if _CoreStorage is None:
            raise RuntimeError("core.storage 不可用：请显式注入 storage")
        return _CoreStorage(data_dir)

    def _fail(self, exc):
        """模块级失败出口（落盘/线程兜底）：状态置 error，原因可读。"""
        self._fatal = str(exc)

    def _subscribe(self):
        if self.bus is None:
            return
        try:
            self.bus.subscribe("day.rollover", self._on_rollover_event)
            self._subscribed["day.rollover"] = self._on_rollover_event
        except Exception:
            pass                          # 跨天事件可选：模块自带兜底自检

    def _unsubscribe(self):
        if self.bus is None:
            return
        for topic, handler in list(self._subscribed.items()):
            try:
                self.bus.unsubscribe(topic, handler)
            except Exception:
                pass
            self._subscribed.pop(topic, None)

    def _on_rollover_event(self, date):
        self.on_rollover(date)

    def _clock_now(self):
        clock = self.clock
        if clock is not None:
            fn = getattr(clock, "now", None)
            if callable(fn):
                value = fn()
                if isinstance(value, datetime):
                    return value
        return datetime.now()

    def _clock_mono(self):
        clock = self.clock
        if clock is not None:
            fn = getattr(clock, "monotonic", None)
            if callable(fn):
                return float(fn())
        return time.monotonic()


def _no_cursor():
    return None


def _no_key(_vk):
    return 0
