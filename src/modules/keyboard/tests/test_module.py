# -*- coding: utf-8 -*-
"""C 模块集成层离线测试：假 read_fn / 假 bus / 假时钟驱动 KeyboardModule。

运行:
    python src/modules/keyboard/tests/test_module.py

不装钩子、不调用真实 GetAsyncKeyState（read_fn 全部注入）。

只守会悄悄坏掉的东西：热路径无 I/O、落盘分级、落盘失败暴露与自愈、
空日不写、未收录 VK 不置 dirty、跨天清零与不继承、重启逐键相加、
分桶只写非零桶 / 跨天不串 / 重启不丢 / 之和一致、hook 降级仍采样。
配置项集合、快照字段、hook 各分支、stop 耗时这类一眼可见或走不到的不测。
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

import module as kb_module  # noqa: E402
import store    # noqa: E402


class FakeBus:
    def __init__(self):
        self.topics = {}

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

    # -- 模式 ------------------------------------------------------------
    def test_poller_rising_edge(self):
        """长按 20 帧只计 1 次；松开再按才计第 2 次。"""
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

    def test_hook_mode_without_hookhost_is_degraded(self):
        """§5.2：degraded 必须同时满足"仍工作 + error 非空且写明代价 + mode 保留 hook"。"""
        mod = kb_module.KeyboardModule(cfg={"mode": "hook"}, bus=FakeBus(), clock=self.clock,
                                       data_dir=self.dir, read_fn=self.kbd.read,
                                       platform_ctx=None)
        mod.start()
        try:
            snap = mod.snapshot()
            self.assertEqual(snap["state"], "degraded")
            self.assertTrue(snap["error"])
            self.assertIn("漏检", snap["error"])
            self.assertIn("注入", snap["error"])
            # 仍在工作（回退 poll，不能停采）—— 断言必须落在"真的在计数"上
            self.assertIsNotNone(mod._poller, "degraded 也必须继续采集")
            before = mod.snapshot()["today"]["press_total"]
            self.kbd.press(0x41)
            mod._poller.scan_once([False] * len(mod._poller._watched))
            self.assertGreater(mod.snapshot()["today"]["press_total"], before,
                               "降级后必须真的在采样计数，不是只留了个线程对象")
            # mode 保留用户配置值，effective_mode 才是生效值
            self.assertEqual(snap["mode"], "hook")
            self.assertEqual(snap["effective_mode"], "poll")
        finally:
            mod.stop()

    def test_modifier_counted_once(self):
        """一次左 Shift 只计 1：通用键 0x10 已移出白名单。"""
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

    def test_numpad_operators_are_counted(self):
        """小键盘的五个运算符必须落盘成 Num* / Num+ / Num- / Num. / Num/。

        白名单原先只取 range(0x60, 0x6A)（正好停在 Num9），运算符全被截掉，
        报表上只能画虚线框。这条守的是"名单漏了"——把它补回来后如果又有人
        收缩区间，这里会红，而不是等一整天数据都没有才发现。
        """
        for vk in (0x6A, 0x6B, 0x6D, 0x6E, 0x6F):
            self.mod._press(vk, ts=0.0)
        self.mod.save_tables(force=True); self.mod.save_state_only()

        keys = store.keys_of_date(store.keys_path(self.dir), "2026-12-10")
        self.assertEqual(keys, {"Num*": 1, "Num+": 1, "Num-": 1,
                                "Num.": 1, "Num/": 1})

    def test_empty_day_writes_nothing(self):
        """当日未按键 → 四个文件都不写。"""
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
    """15 分钟分桶。"""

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
