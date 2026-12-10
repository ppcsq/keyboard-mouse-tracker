# -*- coding: utf-8 -*-
"""B 模块集成层离线测试：假 read_fn / 假 bus / 假时钟驱动 MouseClickModule。

运行:
    python src/modules/mouse_click/tests/test_module.py

不装钩子、不调用真实 GetAsyncKeyState（read_fn 全部注入）。
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta

_MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

import module as mc_module  # noqa: E402
import store    # noqa: E402

WINDOW_MS = 500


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


class FakeClock:
    def __init__(self, start):
        self.dt = start

    def now(self):
        return self.dt


class FakeMouse:
    """可编程的按键状态，模拟 GetAsyncKeyState。"""

    def __init__(self):
        self.down = set()

    def press(self, vk):
        self.down.add(vk)

    def release(self, vk):
        self.down.discard(vk)

    def read(self, vk):
        return vk in self.down


def button_event(button="left", action="down", injected=False, ts=0.0):
    return {"button": button, "action": action, "injected": injected, "ts": ts}


class ModuleTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mctest_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bus = FakeBus()
        self.clock = FakeClock(datetime(2026, 12, 10, 9, 0, 0))
        self.mouse = FakeMouse()
        self.mod = self.make_module()
        self.mod.start()

    def make_module(self, **cfg):
        cfg.setdefault("double_click_window_ms", WINDOW_MS)
        return mc_module.MouseClickModule(cfg=cfg, bus=self.bus, clock=self.clock,
                                          data_dir=self.dir, read_fn=self.mouse.read)

    def tearDown(self):
        if self.mod is not None:
            self.mod.stop()

    # -- 接口 ------------------------------------------------------------
    def test_module_interface(self):
        self.assertEqual(self.mod.name, "mouse_click")
        cfg = self.mod.default_config()
        for field in ("enabled", "mode", "poll_hz", "count_injected",
                      "double_click_window_ms", "track_wheel", "flush_interval_s"):
            self.assertIn(field, cfg, field)
        self.assertEqual(cfg["mode"], "poll", "默认必须是轮询模式（§2.3）")
        self.assertFalse(cfg["track_wheel"], "poll 下滚轮不可采，默认不开启")
        for attr in ("start", "stop", "snapshot", "on_rollover"):
            self.assertTrue(hasattr(self.mod, attr), attr)

    def test_drag_keys_removed(self):
        """评审裁定：拖拽指标与两个配置键一并删除（与 §1.2 隐私红线冲突）。"""
        cfg = self.mod.default_config()
        self.assertNotIn("track_drag", cfg)
        self.assertNotIn("drag_threshold_px", cfg)

    def test_poll_installs_no_hook(self):
        self.assertEqual(self.mod.mode, "poll")
        self.assertFalse(hasattr(self.mod, "_hook"))
        self.assertEqual(self.bus.count("mouse.button"), 0, "轮询模式不得订阅钩子事件")

    def test_poll_subscribes_day_rollover(self):
        """P1-2：跨天订阅与采集模式解耦，poll 模式也必须订阅（架构 §5.1）。"""
        self.assertEqual(self.bus.count("day.rollover"), 1)

    def test_stop_unsubscribes_all_topics(self):
        self.mod.stop()
        self.assertEqual(self.bus.count("day.rollover"), 0)
        self.assertEqual(self.bus.count("mouse.button"), 0)
        self.mod = None

    def test_stop_idempotent(self):
        self.mod.stop()
        self.mod.stop()
        self.mod = None

    def test_stop_really_stops_poller(self):
        """回归：stop 必须真正停掉 poll_click 线程，不能靠 join 超时。"""
        import threading
        import time

        began = time.monotonic()
        self.mod.stop()
        elapsed = time.monotonic() - began
        self.mod = None
        self.assertLess(elapsed, 1.0, "stop 不应等待 join 超时")
        self.assertFalse([t for t in threading.enumerate()
                          if t.name == "poll_click" and t.is_alive()],
                         "poll_click 线程应已退出")

    # -- 计数 ------------------------------------------------------------
    def test_clicks_counted(self):
        for ts in (0.0, 5.0, 10.0):
            self.mod._click(0x01, ts)
        snap = self.mod.snapshot()
        self.assertEqual(snap["today"]["left"], 3)
        self.assertEqual(snap["today"]["total"], 3)

    def test_multi_button(self):
        self.mod._click(0x01, 0.0)
        self.mod._click(0x02, 5.0)
        self.mod._click(0x02, 10.0)
        self.mod._click(0x04, 15.0)
        today = self.mod.snapshot()["today"]
        self.assertEqual((today["left"], today["right"], today["middle"]), (1, 2, 1))
        self.assertEqual(today["total"], 4)

    def test_double_counted(self):
        self.mod._click(0x01, 0.0)
        self.mod._click(0x01, 0.3)
        today = self.mod.snapshot()["today"]
        self.assertEqual(today["double"], 1)
        self.assertEqual(today["left"], 2)

    def test_snapshot_shape(self):
        self.mod._click(0x01, 0.0)
        snap = self.mod.snapshot()
        expected = {"left", "right", "middle", "x1", "x2", "double", "wheel", "total"}
        self.assertEqual(set(snap["today"]), expected)
        self.assertEqual(set(snap["session"]), expected)
        self.assertEqual(set(snap), {"today", "session", "first_click", "last_click",
                                     "mode", "state", "error"})
        self.assertEqual(snap["mode"], "poll")
        self.assertEqual(snap["state"], "ok")
        self.assertRegex(snap["first_click"], r"^\d{2}:\d{2}:\d{2}$")

    def test_wheel_is_none_not_zero(self):
        """§3.4 / §9.3：poll 模式 wheel 必须是 None，出现 0 即不合格。"""
        self.mod._click(0x01, 0.0)
        snap = self.mod.snapshot()
        self.assertIsNone(snap["today"]["wheel"])
        self.assertIsNone(snap["session"]["wheel"])
        self.assertIsNot(snap["today"]["wheel"], 0)

    def test_disabled_module_counts_nothing(self):
        mod = self.make_module(enabled=False)
        mod.start()
        try:
            mod._click(0x01, 0.0)
            self.assertEqual(mod.snapshot()["state"], "disabled")
            self.assertEqual(mod.snapshot()["today"]["total"], 0)
        finally:
            mod.stop()

    def test_disabled_writes_no_files(self):
        """P1-1：未采集不得留下全 0 行（§3.0 通用原则）。"""
        data_dir = os.path.join(self.dir, "disabled")
        mod = mc_module.MouseClickModule(cfg={"enabled": False, "double_click_window_ms": WINDOW_MS},
                                         bus=FakeBus(), clock=self.clock, data_dir=data_dir,
                                         read_fn=self.mouse.read)
        mod.start()
        try:
            mod._click(0x01, 0.0)
            self.assertIsNone(mod.save(force=True), "禁用模块 save 必须空操作")
            self.assertFalse(os.path.exists(store.daily_path(data_dir)), "不得产出 CSV")
            self.assertFalse(os.path.exists(store.state_path(data_dir)), "不得产出 state")
        finally:
            mod.stop()
        self.assertFalse(os.path.exists(store.daily_path(data_dir)))

    # -- poll：上升沿 ----------------------------------------------------
    def test_poller_counts_one_per_physical_click(self):
        emitted = []
        poller = mc_module.Poller(lambda vk, ts: emitted.append(vk), hz=50,
                                  watched=[0x01], read_fn=self.mouse.read)
        prev = {0x01: False}
        for _ in range(20):                     # 按住 20 帧
            self.mouse.press(0x01)
            prev = poller.scan_once(prev)
        self.mouse.release(0x01)
        prev = poller.scan_once(prev)
        self.mouse.press(0x01)                  # 抬起后再按，应再计一次
        poller.scan_once(prev)
        self.assertEqual(emitted, [0x01, 0x01])

    def test_poller_counts_quick_reclick(self):
        """§7：按下→抬起→按下（相邻 30 ms 级）应计 2 次。"""
        emitted = []
        poller = mc_module.Poller(lambda vk, ts: emitted.append(vk), hz=50,
                                  watched=[0x01], read_fn=self.mouse.read)
        prev = {0x01: False}
        self.mouse.press(0x01)
        prev = poller.scan_once(prev)
        self.mouse.release(0x01)
        prev = poller.scan_once(prev)
        self.mouse.press(0x01)
        poller.scan_once(prev)
        self.assertEqual(len(emitted), 2)

    def test_poller_uses_expected_thread_name(self):
        self.assertEqual(mc_module.Poller(lambda *a: None, read_fn=self.mouse.read).name,
                         "poll_click")

    def test_poller_surfaces_error_and_exits(self):
        """建议 1：采样异常必须上报并退出，不得静默空转。"""

        def boom(vk):
            raise RuntimeError("read failed")

        errors = []
        poller = mc_module.Poller(lambda *a: None, watched=[0x01], read_fn=boom,
                                  on_error=errors.append)
        poller.run()                          # 抛错即 return，不会死循环
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)

    def test_module_state_error_after_poller_failure(self):
        def boom(vk):
            raise RuntimeError("read failed")

        mod = mc_module.MouseClickModule(cfg={"double_click_window_ms": WINDOW_MS},
                                         bus=FakeBus(), clock=self.clock,
                                         data_dir=os.path.join(self.dir, "err"),
                                         read_fn=boom)
        mod.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and mod.snapshot()["state"] != "error":
                time.sleep(0.02)
            snap = mod.snapshot()
            self.assertEqual(snap["state"], "error", "采集停了不得仍报 ok")
            self.assertIn("read failed", snap["error"])
        finally:
            mod.stop()

    # -- hook 降级（§2.3 / §9.8）----------------------------------------
    def test_hook_degrades_without_hookhost(self):
        bus = FakeBus()
        mod = mc_module.MouseClickModule(cfg={"mode": "hook", "double_click_window_ms": WINDOW_MS},
                                         bus=bus, clock=self.clock, data_dir=self.dir,
                                         read_fn=self.mouse.read)
        mod.start()
        try:
            snap = mod.snapshot()
            self.assertEqual(snap["mode"], "poll", "无底座必须降级")
            self.assertEqual(snap["state"], "degraded")
            self.assertIn("降级", snap["error"])
            self.assertIn("HookHost", snap["error"])
            self.assertEqual(bus.count("mouse.button"), 0, "降级后不得订阅钩子事件")
            mod._click(0x02, 0.0)               # 降级后仍要正常统计
            self.assertEqual(mod.snapshot()["today"]["right"], 1)
        finally:
            mod.stop()

    def test_hook_used_when_hookhost_present(self):
        bus = FakeBus()
        mod = mc_module.MouseClickModule(cfg={"mode": "hook", "double_click_window_ms": WINDOW_MS},
                                         bus=bus, clock=self.clock, data_dir=self.dir,
                                         platform_ctx={"hookhost": object()},
                                         read_fn=self.mouse.read)
        mod.start()
        try:
            self.assertEqual(mod.snapshot()["mode"], "hook")
            self.assertEqual(bus.count("mouse.button"), 1)

            for _ in range(5):                  # 重复 down 去重 -> 只计 1
                bus.publish("mouse.button", button_event("left"))
            self.assertEqual(mod.snapshot()["today"]["left"], 1)

            bus.publish("mouse.button", button_event("left", action="up"))
            bus.publish("mouse.button", button_event("left"))
            self.assertEqual(mod.snapshot()["today"]["left"], 2)

            for _ in range(3):                  # 注入默认丢弃
                bus.publish("mouse.button", button_event("right", injected=True))
            self.assertEqual(mod.snapshot()["today"]["right"], 0)
        finally:
            mod.stop()
        self.assertEqual(bus.count("mouse.button"), 0, "stop 后必须退订")

    def test_hook_counts_injected_when_enabled(self):
        bus = FakeBus()
        mod = mc_module.MouseClickModule(cfg={"mode": "hook", "count_injected": True,
                                              "double_click_window_ms": WINDOW_MS},
                                         bus=bus, clock=self.clock, data_dir=self.dir,
                                         platform_ctx={"hookhost": object()},
                                         read_fn=self.mouse.read)
        mod.start()
        try:
            for _ in range(2):
                bus.publish("mouse.button", button_event("right", injected=True))
                bus.publish("mouse.button", button_event("right", injected=True, action="up"))
            self.assertEqual(mod.snapshot()["today"]["right"], 2)
        finally:
            mod.stop()

    def test_up_event_not_counted(self):
        bus = FakeBus()
        mod = mc_module.MouseClickModule(cfg={"mode": "hook", "double_click_window_ms": WINDOW_MS},
                                         bus=bus, clock=self.clock, data_dir=self.dir,
                                         platform_ctx={"hookhost": object()},
                                         read_fn=self.mouse.read)
        mod.start()
        try:
            for _ in range(10):
                bus.publish("mouse.button", button_event("left", action="up"))
            self.assertEqual(mod.snapshot()["today"]["total"], 0)
        finally:
            mod.stop()

    # -- 落盘 ------------------------------------------------------------
    def test_save_writes_csv_and_state(self):
        self.mod._click(0x01, 0.0)
        self.mod._click(0x01, 5.0)
        row = self.mod.save(force=True)
        self.assertEqual(row["date"], "2026-12-10")
        self.assertEqual(int(row["total"]), 2)

        rows = store.read_daily(store.daily_path(self.dir))
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0]["left"]), 2)
        self.assertTrue(os.path.exists(store.state_path(self.dir)))

    def test_csv_columns_match_spec(self):
        self.mod._click(0x01, 0.0)
        self.mod.save(force=True)
        rows = store.read_daily(store.daily_path(self.dir))
        self.assertEqual(list(rows[0].keys()), store.DAILY_FIELDS)
        self.assertEqual(store.DAILY_FIELDS,
                         ["schema_version", "date", "left", "right", "middle", "x1", "x2",
                          "double", "wheel", "total", "first_click", "last_click"])

    def test_csv_wheel_empty_in_poll_mode(self):
        """§7 / §9.3：wheel 列必须是空字符串，不是 0。"""
        self.mod._click(0x01, 0.0)
        self.mod.save(force=True)
        rows = store.read_daily(store.daily_path(self.dir))
        self.assertEqual(rows[0]["wheel"], "")
        self.assertNotEqual(rows[0]["wheel"], "0")

    def test_state_json_wheel_null(self):
        self.mod._click(0x01, 0.0)
        self.mod.save(force=True)
        state = store.load_state(store.state_path(self.dir))
        self.assertIsNone(state["today"]["wheel"])
        self.assertIsNone(state["session"]["wheel"])
        self.assertIsNone(state["dedup_hit"], "poll 无去重机制，应为未采集")
        self.assertEqual(state["schema_version"], 1)
        self.assertEqual(state["mode"], "poll")

    def test_no_disk_io_on_click_path(self):
        self.mod.save(force=True)
        before = os.stat(store.daily_path(self.dir)).st_mtime_ns
        for _ in range(50):
            self.mod._click(0x01, 0.0)
        after = os.stat(store.daily_path(self.dir)).st_mtime_ns
        self.assertEqual(before, after, "落盘只允许发生在定时器/stop/跨天")

    # -- 跨天与继承 ------------------------------------------------------
    def test_rollover_resets_today_keeps_session(self):
        self.mod._click(0x01, 0.0)
        self.mod.save(force=True)

        self.clock.dt += timedelta(days=1)
        self.mod.on_rollover(self.clock.now())

        snap = self.mod.snapshot()
        self.assertEqual(snap["today"]["total"], 0)
        self.assertEqual(snap["session"]["total"], 1)

        rows = store.read_daily(store.daily_path(self.dir))
        self.assertEqual(rows[0]["date"], "2026-12-10")
        self.assertEqual(int(rows[0]["total"]), 1)

    def test_rollover_event_via_bus(self):
        """P1-2：poll 模式也应响应 bus 的 day.rollover。"""
        self.mod._click(0x01, 0.0)
        self.bus.publish("day.rollover", datetime(2026, 12, 11, 0, 0, 5))
        snap = self.mod.snapshot()
        self.assertEqual(snap["today"]["total"], 0)
        self.assertEqual(snap["session"]["total"], 1)

    def test_rollover_clears_double_pairing(self):
        """§5：跨天不跨日配对。"""
        self.mod._click(0x01, 0.0)
        self.clock.dt += timedelta(days=1)
        self.mod.on_rollover(self.clock.now())
        self.mod._click(0x01, 0.1)               # 与昨日的 down 间隔 < 窗口
        self.assertEqual(self.mod.snapshot()["today"]["double"], 0)

    def test_maybe_rollover(self):
        self.clock.dt += timedelta(days=1, seconds=1)
        self.assertTrue(self.mod.maybe_rollover())
        self.assertFalse(self.mod.maybe_rollover())

    def test_restart_inherits_today(self):
        self.mod._click(0x02, 0.0)
        self.mod.stop()

        again = self.make_module()
        again.start()
        try:
            self.assertEqual(again.snapshot()["today"]["right"], 1)
        finally:
            again.stop()
        self.mod = None

    def test_restart_same_process_no_double_count(self):
        """P0-1 回归：stop() → start() 不得重复累加。

        CSV 是 upsert 覆盖写，一旦翻倍即不可逆；触发路径是暂停/恢复、配置热重载。
        """
        for ts in (0.0, 5.0, 10.0):
            self.mod._click(0x01, ts)
        self.mod.save(force=True)
        before_snap = self.mod.snapshot()
        row_before = store.read_daily(store.daily_path(self.dir))[0]

        self.mod.stop()
        self.mod.start()

        after_snap = self.mod.snapshot()
        self.assertEqual(after_snap["today"]["left"], 3, "stop→start 不得翻倍")
        self.assertEqual(after_snap["today"], before_snap["today"], "today 全字段不变")
        self.assertEqual(after_snap["session"], before_snap["session"], "session 全字段不变")

        self.mod.save(force=True)
        row_after = store.read_daily(store.daily_path(self.dir))[0]
        self.assertEqual(row_after, row_before, "CSV 不得被重写放大")

    def test_restart_no_duplicate_subscription(self):
        self.mod.stop()
        self.mod.start()
        self.assertEqual(self.bus.count("day.rollover"), 1, "重复 start 不得叠加订阅")

    def test_other_day_not_inherited(self):
        self.mod._click(0x02, 0.0)
        self.mod.stop()

        other = FakeClock(datetime(2026, 12, 11, 9, 0, 0))
        again = mc_module.MouseClickModule(cfg={"double_click_window_ms": WINDOW_MS},
                                           bus=FakeBus(), clock=other, data_dir=self.dir,
                                           read_fn=self.mouse.read)
        again.start()
        try:
            self.assertEqual(again.snapshot()["today"]["total"], 0)
        finally:
            again.stop()
        self.mod = None


if __name__ == "__main__":
    unittest.main(verbosity=2)
