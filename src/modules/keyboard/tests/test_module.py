# -*- coding: utf-8 -*-
"""C 模块集成层离线测试：假 read_fn / 假 bus / 假时钟驱动 KeyboardModule。

运行:
    python src/modules/keyboard/tests/test_module.py

不装钩子、不调用真实 GetAsyncKeyState（read_fn 全部注入）。
"""

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

_MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

import metrics  # noqa: E402
import module as kb_module  # noqa: E402
import store    # noqa: E402


class FakeBus:
    def __init__(self, topics=None):
        self.topics = {t: [] for t in (topics or [])}

    def subscribe(self, topic, handler):
        self.topics.setdefault(topic, []).append(handler)

    def unsubscribe(self, topic, handler):
        if handler in self.topics.get(topic, []):
            self.topics[topic].remove(handler)

    def publish(self, topic, event):
        for handler in list(self.topics.get(topic, [])):
            handler(event)

    def count(self, topic):
        return len(self.topics.get(topic, []))


class FakeHookHost:
    available = True


class FakePlatformCtx:
    def __init__(self, hookhost=None, hooks_alive=None):
        if hookhost is not None:
            self.hookhost = hookhost
        if hooks_alive is not None:
            self.hooks_alive = hooks_alive


class FakeClock:
    def __init__(self, start):
        self.dt = start

    def now(self):
        return self.dt


class FakeKeyboard:
    def __init__(self):
        self.down = set()

    def press(self, vk):
        self.down.add(vk)

    def release(self, vk):
        self.down.discard(vk)

    def read(self, vk):
        return vk in self.down


def key_event(vk, action="down", injected=False, ts=0.0):
    return {"vk": vk, "action": action, "injected": injected, "ts": ts}


class ModuleTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="kbtest_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bus = FakeBus()
        self.clock = FakeClock(datetime(2026, 12, 10, 9, 0, 0))
        self.kbd = FakeKeyboard()
        self.mod = self.make_module()
        self.mod.start()

    def make_module(self, **cfg):
        return kb_module.KeyboardModule(cfg=cfg, bus=self.bus, clock=self.clock,
                                        data_dir=self.dir, read_fn=self.kbd.read,
                                        platform_ctx=FakePlatformCtx(hookhost=FakeHookHost()))

    def tearDown(self):
        if self.mod is not None:
            self.mod.stop()

    # -- 接口与配置 ------------------------------------------------------
    def test_default_config(self):
        cfg = self.mod.default_config()
        self.assertEqual(cfg["mode"], "poll", "默认必须是轮询模式（§2.2）")
        self.assertNotIn("track_key_names", cfg, "该开关已删除（CR-001 §5）")
        self.assertEqual(set(cfg), {"enabled", "mode", "poll_hz", "bucket_enabled",
                                    "bucket_minutes", "count_injected"},
                         "配置项集合必须与 CR-004 §4.1 一致，旧开关不得残留")
        self.assertFalse(cfg["bucket_enabled"], "分桶默认关闭（隐私，CR-004 §8）")
        self.assertEqual(cfg["bucket_minutes"], 15)

    def test_poll_mode_has_no_hook_and_no_subscription(self):
        self.assertEqual(self.mod.mode, "poll")
        self.assertFalse(hasattr(self.mod, "_hook"))
        self.assertEqual(self.bus.count("key.press"), 0)

    def test_stop_is_idempotent_and_fast(self):
        import threading
        import time

        began = time.monotonic()
        self.mod.stop()
        self.mod.stop()
        self.mod = None
        self.assertLess(time.monotonic() - began, 1.0, "stop 不应等待 join 超时")
        self.assertFalse([t for t in threading.enumerate()
                          if t.name == "poll_key" and t.is_alive()])

    # -- 计数与派生 ------------------------------------------------------
    def test_press_counts_by_key(self):
        for _ in range(10):
            self.mod._press(0x41, ts=0.0)
        self.mod._press(0x20, ts=0.0)
        snap = self.mod.snapshot()
        self.assertEqual(snap["today"]["press_total"], 11)
        self.assertEqual(snap["today"]["alpha"], 10)
        self.assertEqual(snap["today"]["punct"], 1)

    def test_snapshot_matches_spec(self):
        self.mod._press(0x41, ts=0.0)
        snap = self.mod.snapshot()
        expected = {"press_total", *metrics.CATEGORIES, "buckets_active"}
        self.assertEqual(set(snap["today"]), expected)
        self.assertNotIn("session", snap, "只按日统计，无本次开机段")
        # 分桶关：未采集 -> None（架构 §3.0 语义）
        self.assertIsNone(snap["today"]["buckets_active"])
        # 架构 §6.2：mode / effective_mode / state / error 四字段齐全
        for field in ("first_key", "last_key", "mode", "effective_mode", "state", "error"):
            self.assertIn(field, snap)
        self.assertRegex(snap["first_key"], r"^\d{2}:\d{2}:\d{2}$")
        self.assertEqual(snap["effective_mode"], "poll")

    def test_snapshot_derives_from_key_counts(self):
        """派生一致性：snapshot 的总数与类别必须等于 key_counts 现算结果。"""
        for vk in (0x41, 0x41, 0x31, 0x70, 0x25):
            self.mod._press(vk, ts=0.0)
        today = self.mod.snapshot()["today"]
        derived = metrics.derived_totals(self.mod._today["key_counts"])
        self.assertEqual(today["press_total"], derived["press_total"])
        for name in metrics.CATEGORIES:
            self.assertEqual(today[name], derived[name])

    # -- 模式一 ----------------------------------------------------------
    def test_poller_rising_edge(self):
        emitted = []
        poller = kb_module.Poller(lambda vk, ts: emitted.append(vk), hz=50,
                                  watched=[0x41], read_fn=self.kbd.read)
        prev = [False]
        for _ in range(20):
            self.kbd.press(0x41)
            prev = poller.scan_once(prev)
        self.kbd.release(0x41)
        prev = poller.scan_once(prev)
        self.kbd.press(0x41)
        poller.scan_once(prev)
        self.assertEqual(emitted, [0x41, 0x41])

    # -- 模式二 ----------------------------------------------------------
    def _hook_module(self, **cfg):
        bus = FakeBus(topics=["key.press"])
        mod = kb_module.KeyboardModule(cfg=dict({"mode": "hook"}, **cfg), bus=bus,
                                       clock=self.clock, data_dir=self.dir,
                                       read_fn=self.kbd.read,
                                       platform_ctx=FakePlatformCtx(hookhost=FakeHookHost()))
        mod.start()
        return mod, bus

    def test_hook_mode_subscribes(self):
        mod, bus = self._hook_module()
        try:
            self.assertEqual(mod.snapshot()["state"], "ok")
            self.assertEqual(bus.count("key.press"), 1)
        finally:
            mod.stop()
        self.assertEqual(bus.count("key.press"), 0, "stop 后必须退订")

    def test_hook_mode_auto_repeat_filtered(self):
        mod, bus = self._hook_module()
        try:
            for _ in range(5):                 # down×5，无 up
                bus.publish("key.press", key_event(0x41))
            self.assertEqual(mod.snapshot()["today"]["press_total"], 1)

            bus.publish("key.press", key_event(0x41, action="up"))
            bus.publish("key.press", key_event(0x41))
            self.assertEqual(mod.snapshot()["today"]["press_total"], 2)
        finally:
            mod.stop()

    def test_hook_mode_injected_filtered(self):
        mod, bus = self._hook_module()
        try:
            for _ in range(3):
                bus.publish("key.press", key_event(0x42, injected=True))
            self.assertEqual(mod.snapshot()["today"]["press_total"], 0)
        finally:
            mod.stop()

    def test_hook_mode_counts_injected_when_enabled(self):
        mod, bus = self._hook_module(count_injected=True)
        try:
            for _ in range(2):
                bus.publish("key.press", key_event(0x42, injected=True))
                bus.publish("key.press", key_event(0x42, injected=True, action="up"))
            self.assertEqual(mod.snapshot()["today"]["press_total"], 2)
        finally:
            mod.stop()

    def test_hook_mode_missing_ts_is_tolerated(self):
        """事件 ts 为 None 时走 perf_counter 兜底，不得抛异常、计数照常。

        活跃时长已删（CR-004），ts 不再影响任何指标，这里只守不崩与计数。
        """
        mod, bus = self._hook_module()
        try:
            bus.publish("key.press", {"vk": 0x41, "action": "down", "injected": False, "ts": None})
            bus.publish("key.press", {"vk": 0x41, "action": "up", "injected": False, "ts": None})
            bus.publish("key.press", {"vk": 0x41, "action": "down", "injected": False, "ts": None})
            self.assertEqual(mod.snapshot()["today"]["press_total"], 2)
        finally:
            mod.stop()

    def test_hook_mode_without_hookhost_is_degraded(self):
        """§5.2：degraded 必须同时满足"仍工作 + error 非空且写明代价 + mode 保留 hook"。"""
        bus = FakeBus()
        mod = kb_module.KeyboardModule(cfg={"mode": "hook"}, bus=bus, clock=self.clock,
                                       data_dir=self.dir, read_fn=self.kbd.read,
                                       platform_ctx=None)
        mod.start()
        try:
            snap = mod.snapshot()
            # 1. 状态与原因
            self.assertEqual(snap["state"], "degraded")
            self.assertTrue(snap["error"])
            self.assertIn("漏检", snap["error"])
            self.assertIn("注入", snap["error"])
            # 2. 仍在工作（回退 poll，不能停采）—— 断言必须落在"真的在计数"上
            self.assertIsNotNone(mod._poller, "degraded 也必须继续采集")
            self.assertEqual(bus.count("key.press"), 0, "无 HookHost 时不应假装订阅成功")
            before = mod.snapshot()["today"]["press_total"]
            self.kbd.press(0x41)
            mod._poller.scan_once([False] * len(mod._poller._watched))
            self.assertGreater(mod.snapshot()["today"]["press_total"], before,
                               "降级后必须真的在采样计数，不是只留了个线程对象")
            # 3. mode 保留用户配置值，不得篡改为 poll；effective_mode 才是生效值
            self.assertEqual(snap["mode"], "hook")
            self.assertEqual(snap["effective_mode"], "poll")
        finally:
            mod.stop()

    def test_hook_available_via_hooks_alive(self):
        bus = FakeBus()
        mod = kb_module.KeyboardModule(cfg={"mode": "hook"}, bus=bus, clock=self.clock,
                                       data_dir=self.dir, read_fn=self.kbd.read,
                                       platform_ctx=FakePlatformCtx(hooks_alive=True))
        mod.start()
        try:
            self.assertEqual(mod.snapshot()["state"], "ok")
            self.assertIsNone(mod._poller, "有 HookHost 时不应启动 poll")
        finally:
            mod.stop()

    def test_disabled_state(self):
        mod = self.make_module(enabled=False)
        mod.start()
        try:
            mod._press(0x41, ts=0.0)
            self.assertEqual(mod.snapshot()["state"], "disabled")
            self.assertEqual(mod.snapshot()["effective_mode"], "none", "没采就没有生效模式")
            self.assertEqual(mod.snapshot()["today"]["press_total"], 0)
        finally:
            mod.stop()

    # -- 落盘 ------------------------------------------------------------
    def test_save_writes_three_files(self):
        self.mod._press(0x41, ts=0.0)
        self.mod._press(0x41, ts=10.0)
        self.mod._press(0x20, ts=20.0)
        self.mod.save_tables(force=True); self.mod.save_state_only()

        keys = store.keys_of_date(store.keys_path(self.dir), "2026-12-10")
        self.assertEqual(keys, {"A": 2, "Space": 1})

        rows = store.read_daily(store.daily_path(self.dir))
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0]["press_total"]), 3)
        self.assertEqual(set(rows[0]), set(store.DAILY_FIELDS), "daily 只许 5 列")

        state = store.load_state(store.state_path(self.dir))
        self.assertEqual(state["today"]["key_counts"], {"A": 2, "Space": 1})

    def test_empty_day_writes_nothing(self):
        """当日未按键 → 三个文件都不写该日期（CR-001 §5、§6.3）。"""
        self.mod.save_tables(force=True); self.mod.save_state_only()
        self.assertFalse(os.path.exists(store.keys_path(self.dir)), "不该生成 keys.csv")
        self.assertFalse(os.path.exists(store.daily_path(self.dir)), "不该生成 daily.csv")
        self.assertFalse(os.path.exists(store.state_path(self.dir)), "不该生成 state.json")
        self.assertFalse(os.path.exists(store.buckets_path(self.dir)), "不该生成 buckets.csv")

    def test_no_disk_io_on_press_path(self):
        self.mod._press(0x41, ts=0.0)
        self.mod.save_tables(force=True); self.mod.save_state_only()
        before = os.stat(store.keys_path(self.dir)).st_mtime_ns
        for _ in range(50):
            self.mod._press(0x41, ts=0.0)
        self.assertEqual(before, os.stat(store.keys_path(self.dir)).st_mtime_ns)

    def test_flush_is_tiered(self):
        """§6.4：state 30 s，keys/daily 10 min；30 s 时不得重写 keys.csv。"""

        class Mono:
            def __init__(self):
                self.t = 1000.0

            def __call__(self):
                return self.t

        mono = Mono()
        mod = kb_module.KeyboardModule(cfg={}, bus=FakeBus(), clock=self.clock,
                                       data_dir=self.dir, read_fn=self.kbd.read,
                                       mono_fn=mono, state_flush_s=30, tables_flush_s=600,
                                       platform_ctx=FakePlatformCtx(hookhost=FakeHookHost()))
        mod.start()
        try:
            mod._press(0x41, ts=0.0)
            mono.t += 31
            mod._tick()
            self.assertTrue(os.path.exists(store.state_path(self.dir)), "30 s 应写 state")
            self.assertFalse(os.path.exists(store.keys_path(self.dir)), "30 s 不得写 keys.csv")

            mono.t += 300                      # 累计 331 s < 600 s
            mod._tick()
            self.assertFalse(os.path.exists(store.keys_path(self.dir)))

            mono.t += 300                      # 累计 631 s >= 600 s
            mod._tick()
            self.assertTrue(os.path.exists(store.keys_path(self.dir)), "10 min 后应写 keys.csv")
            self.assertEqual(store.keys_of_date(store.keys_path(self.dir), "2026-12-10"), {"A": 1})
        finally:
            mod.stop()

    def test_default_flush_intervals(self):
        """默认常量必须被守护：改成 30/30 也全绿的话，分级就形同虚设。"""
        self.assertEqual(kb_module.DEFAULT_STATE_FLUSH_S, 30.0)
        self.assertEqual(kb_module.DEFAULT_TABLES_FLUSH_S, 600.0)
        self.assertEqual(kb_module.ROLLOVER_CHECK_S, 0.5)

    def test_save_error_marks_error_and_recovers(self):
        """落盘异常：置 error、线程不死；下一次成功必须回到基线（裁决 5）。"""

        class Mono:
            t = 1000.0

            def __call__(self):
                return self.t

        mono = Mono()
        mod = kb_module.KeyboardModule(cfg={}, bus=FakeBus(), clock=self.clock,
                                       data_dir=self.dir, read_fn=self.kbd.read,
                                       mono_fn=mono, state_flush_s=1, tables_flush_s=600,
                                       platform_ctx=FakePlatformCtx(hookhost=FakeHookHost()))
        mod._start_poller = lambda: None        # 只测落盘路径，不启线程
        mod.start()
        try:
            mod._press(0x41, ts=0.0)
            original = store.save_state

            def boom(*_args, **_kwargs):
                raise RuntimeError("disk on fire")   # 非 OSError，曾被静默吞掉

            store.save_state = boom
            try:
                mono.t += 2
                mod._tick()
            finally:
                store.save_state = original
            snap = mod.snapshot()
            self.assertEqual(snap["state"], "error", "落盘失败必须暴露成 error")
            self.assertIn("disk on fire", snap["error"])

            mono.t += 2
            mod._tick()
            self.assertEqual(mod.snapshot()["state"], "ok", "瞬时故障后必须能自愈")
            self.assertIsNone(mod.snapshot()["error"])
        finally:
            mod.stop()

    def test_modifier_counted_once(self):
        """一次左 Shift 只计 1：通用键 0x10 已移出白名单（CR-002 裁决 2）。"""
        self.mod._press(0xA0, ts=0.0)
        snap = self.mod.snapshot()["today"]
        self.assertEqual(self.mod._today["key_counts"], {"LShift": 1})
        self.assertEqual(snap["modifier"], 1)
        self.assertEqual(snap["press_total"], 1)
        self.assertNotIn("Shift", self.mod._today["key_counts"], "通用修饰键不得再计数")

    def test_unmapped_vk_touches_nothing(self):
        """未收录的 VK 不进表，也不得置 first/last/dirty（否则会写出空日行）。"""
        self.mod._press(0xFE, ts=0.0)
        snap = self.mod.snapshot()
        self.assertEqual(snap["today"]["press_total"], 0)
        self.assertIsNone(snap["first_key"])
        self.assertIsNone(snap["last_key"])
        self.assertFalse(self.mod._dirty)

    # -- 跨天与继承 ------------------------------------------------------
    def test_rollover_resets_today(self):
        self.mod._press(0x41, ts=0.0)
        self.mod.save_tables(force=True); self.mod.save_state_only()

        self.clock.dt += timedelta(days=1)
        self.mod.on_rollover(self.clock.now())

        snap = self.mod.snapshot()
        self.assertEqual(snap["today"]["press_total"], 0)
        self.assertEqual(store.keys_of_date(store.keys_path(self.dir), "2026-12-10"), {"A": 1})
        self.assertEqual([r["date"] for r in store.read_daily(store.daily_path(self.dir))],
                         ["2026-12-10"])

    def test_maybe_rollover(self):
        self.clock.dt += timedelta(days=1, seconds=1)
        self.assertTrue(self.mod.maybe_rollover())
        self.assertFalse(self.mod.maybe_rollover())

    def test_restart_merges_key_counts(self):
        self.mod._press(0x41, ts=0.0)
        self.mod._press(0x41, ts=1.0)
        self.mod.stop()

        again = self.make_module()
        again.start()
        try:
            self.assertEqual(again.snapshot()["today"]["press_total"], 2)
            again._press(0x41, ts=2.0)
            self.assertEqual(again.snapshot()["today"]["press_total"], 3, "逐键相加而非覆盖")
        finally:
            again.stop()
        self.mod = None

    def test_other_day_not_inherited(self):
        self.mod._press(0x31, ts=0.0)
        self.mod.stop()

        other = FakeClock(datetime(2026, 12, 11, 9, 0, 0))
        again = kb_module.KeyboardModule(cfg={}, bus=FakeBus(), clock=other,
                                         data_dir=self.dir, read_fn=self.kbd.read,
                                         platform_ctx=FakePlatformCtx(hookhost=FakeHookHost()))
        again.start()
        try:
            self.assertEqual(again.snapshot()["today"]["press_total"], 0)
        finally:
            again.stop()
        self.mod = None

    def test_resume_does_not_double_count(self):
        """P0 回归：暂停→恢复不得把当日计数翻倍（CR-keyboard-002 裁决 1）。"""
        for _ in range(10):
            self.mod._press(0x41, ts=0.0)
        self.mod.stop()
        self.mod.start()
        try:
            snap = self.mod.snapshot()
            self.assertEqual(snap["today"]["press_total"], 10, "恢复后当日仍是 10，不翻倍")
        finally:
            self.mod.stop()

    def test_cross_day_resume_resets_today(self):
        """P0 回归：暂停跨零点后恢复，今日清零，昨日数据只留在昨日行。"""
        self.clock.dt = datetime(2026, 12, 10, 23, 50, 0)
        for _ in range(6):
            self.mod._press(0x41, ts=0.0)
        self.mod.stop()

        self.clock.dt = datetime(2026, 12, 11, 0, 10, 0)
        self.mod.start()
        try:
            snap = self.mod.snapshot()
            self.assertEqual(snap["today"]["press_total"], 0, "跨日绝不继承昨日计数")
            self.assertIsNone(snap["first_key"], "first_key 不得停在昨天")
            self.assertIsNone(snap["last_key"])
            self.assertEqual(store.keys_of_date(store.keys_path(self.dir), "2026-12-11"), {},
                             "新的一天不得写出昨日键行")
            self.assertEqual(store.keys_of_date(store.keys_path(self.dir), "2026-12-10"),
                             {"A": 6}, "昨日行必须原样保留")
        finally:
            self.mod.stop()


class BucketTests(unittest.TestCase):
    """CR-004 §6：15 分钟分桶。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="kbbucket_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.clock = FakeClock(datetime(2026, 12, 10, 9, 0, 0))
        self.mod = None

    def make_module(self, **cfg):
        self.mod = kb_module.KeyboardModule(cfg=cfg, bus=FakeBus(), clock=self.clock,
                                            data_dir=self.dir, read_fn=lambda vk: False,
                                            platform_ctx=FakePlatformCtx(hookhost=FakeHookHost()))
        self.mod.start()
        self.addCleanup(self.mod.stop)
        return self.mod

    def read(self):
        rows = store.read_buckets(store.buckets_path(self.dir))
        return [(r["date"], r["bucket_start"], int(r["key_press"])) for r in rows]

    def test_分桶边界_23点59分归入23点45桶(self):
        mod = self.make_module(bucket_enabled=True)
        self.clock.dt = datetime(2026, 12, 10, 23, 59, 59)
        mod._press(0x41, ts=0.0)
        mod.save_tables(force=True)
        self.assertEqual(self.read(), [("2026-12-10", "23:45", 1)],
                         "23:59:59 必须留在当天 23:45 桶，不得越到次日")

    def test_分桶_开关关闭时不产生文件(self):
        mod = self.make_module()                     # 默认关
        mod._press(0x41, ts=0.0)
        mod.save_tables(force=True)
        self.assertFalse(os.path.exists(store.buckets_path(self.dir)),
                         "分桶关：不得产生任何 buckets 文件")
        self.assertIsNone(mod.snapshot()["today"]["buckets_active"])

    def test_分桶_只写非零桶(self):
        mod = self.make_module(bucket_enabled=True)
        self.clock.dt = datetime(2026, 12, 10, 9, 1, 0)
        mod._press(0x41, ts=0.0)
        self.clock.dt = datetime(2026, 12, 10, 9, 20, 0)
        mod._press(0x41, ts=0.0)
        mod.save_tables(force=True)
        self.assertEqual(self.read(), [("2026-12-10", "09:00", 1),
                                       ("2026-12-10", "09:15", 1)],
                         "全天空桶不得写成行")

    def test_分桶_跨天清空且不串日(self):
        mod = self.make_module(bucket_enabled=True)
        self.clock.dt = datetime(2026, 12, 10, 23, 50, 0)
        mod._press(0x41, ts=0.0)

        self.clock.dt = datetime(2026, 12, 11, 0, 5, 0)
        mod.on_rollover(self.clock.dt)
        self.assertEqual(mod.snapshot()["today"]["buckets_active"], 0, "跨天后今日桶必须清空")

        mod._press(0x41, ts=0.0)
        mod.save_tables(force=True)
        self.assertEqual(self.read(), [("2026-12-10", "23:45", 1),
                                       ("2026-12-11", "00:00", 1)],
                         "昨日桶先落盘，今日从 00:00 重新开始")

    def test_分桶_键盘计数之和等于press_total(self):
        mod = self.make_module(bucket_enabled=True)
        for minute, count in ((0, 3), (16, 2), (59, 4)):
            self.clock.dt = datetime(2026, 12, 10, 10, minute, 0)
            for _ in range(count):
                mod._press(0x41, ts=0.0)
        mod.save_tables(force=True)
        self.assertEqual(sum(row[2] for row in self.read()), 9)
        daily = store.read_daily(store.daily_path(self.dir))
        self.assertEqual(int(daily[0]["press_total"]), 9, "桶计数之和必须等于 press_total")

    def test_分桶_开关中途打开不回填(self):
        mod = self.make_module()
        mod._press(0x41, ts=0.0)                     # 09:00，此时关闭
        self.clock.dt = datetime(2026, 12, 10, 9, 20, 0)
        mod.cfg["bucket_enabled"] = True
        mod._press(0x41, ts=0.0)
        mod.save_tables(force=True)
        self.assertEqual(self.read(), [("2026-12-10", "09:15", 1)],
                         "打开前的按键不得回填")
        self.assertEqual(int(store.read_daily(store.daily_path(self.dir))[0]["press_total"]), 2)

    def test_分桶_快照活跃桶数(self):
        mod = self.make_module(bucket_enabled=True)
        self.assertEqual(mod.snapshot()["today"]["buckets_active"], 0,
                         "分桶开但当天无事件 -> 0（观测到 0）")
        mod._press(0x41, ts=0.0)
        self.clock.dt = datetime(2026, 12, 10, 9, 20, 0)
        mod._press(0x41, ts=0.0)
        snap = mod.snapshot()
        self.assertEqual(snap["today"]["buckets_active"], 2)

    def test_分桶_重启不丢当天已落盘的桶(self):
        """回归：`upsert_buckets` 是整日块覆盖，重启后若不读回就会抹掉当天此前的桶。"""
        mod = self.make_module(bucket_enabled=True)
        self.clock.dt = datetime(2026, 12, 10, 9, 1, 0)
        mod._press(0x41, ts=0.0)
        self.clock.dt = datetime(2026, 12, 10, 9, 20, 0)
        mod._press(0x41, ts=0.0)
        mod.save_tables(force=True)
        mod.stop()
        self.assertEqual(len(self.read()), 2)

        # 新进程：同一天、同一天已落盘两个桶
        second = kb_module.KeyboardModule(
            cfg={"bucket_enabled": True}, bus=FakeBus(), clock=self.clock,
            data_dir=self.dir, read_fn=lambda vk: False,
            platform_ctx=FakePlatformCtx(hookhost=FakeHookHost()))
        second.start()
        try:
            self.assertEqual(second.snapshot()["today"]["buckets_active"], 2,
                             "重启后已落盘的桶必须读回内存")
            self.clock.dt = datetime(2026, 12, 10, 9, 35, 0)
            second._press(0x41, ts=0.0)
            second.save_tables(force=True)
        finally:
            second.stop()
        self.assertEqual(self.read(), [("2026-12-10", "09:00", 1),
                                       ("2026-12-10", "09:15", 1),
                                       ("2026-12-10", "09:30", 1)],
                         "重启前的桶不得被抹掉")
        daily = store.read_daily(store.daily_path(self.dir))
        self.assertEqual(int(daily[0]["press_total"]),
                         sum(row[2] for row in self.read()),
                         "桶之和必须仍等于继承后的 press_total")

    def test_分桶_跨天不读回昨日桶(self):
        mod = self.make_module(bucket_enabled=True)
        self.clock.dt = datetime(2026, 12, 10, 23, 50, 0)
        mod._press(0x41, ts=0.0)
        mod.save_tables(force=True)
        mod.stop()

        self.clock.dt = datetime(2026, 12, 11, 0, 5, 0)
        second = kb_module.KeyboardModule(
            cfg={"bucket_enabled": True}, bus=FakeBus(), clock=self.clock,
            data_dir=self.dir, read_fn=lambda vk: False,
            platform_ctx=FakePlatformCtx(hookhost=FakeHookHost()))
        second.start()
        try:
            self.assertEqual(second.snapshot()["today"]["buckets_active"], 0,
                             "换日不继承：昨日桶绝不进今日")
        finally:
            second.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
