# -*- coding: utf-8 -*-
"""底座离线测试：不触碰真实鼠标键盘，不写项目 data/。

覆盖：
    1. Config      默认值登记、用户键保留、损坏文件隔离、原子写
    2. EventBus    分发、异常隔离、topics 惰性建键（hook 误判的根因）
    3. Clock       假时钟推进与跨天
    4. Storage     CSV/JSON 往返、无 .tmp 残留
    5. Screen      换算正确性 + 异常值回退
    6. 模块适配    两个已交付模块能被底座装配、快照结构可读、hook 降级可观测
    7. UI 模型     main 能生成托盘文本模型，不依赖模块内部字段
"""

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from core import Clock, Config, EventBus, FakeClock, Storage, setup_logging   # noqa: E402
from core.errors import ConfigError, normalize_state, VALID_STATES           # noqa: E402
from platform_win.screen import ScreenInfo, probe                            # noqa: E402

import main as app_main                                                      # noqa: E402

LOGGER = setup_logging("error", None)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.td.name, "config.json")

    def tearDown(self):
        self.td.cleanup()

    def test_新鲜配置带全局默认值(self):
        cfg = Config.load(self.path, LOGGER)
        self.assertIn("sampling_hz", cfg.global_section)
        self.assertEqual(cfg.global_section["log_level"], "warn")

    def test_登记模块补齐缺失键且保留用户值(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"keyboard": {"poll_hz": 30, "mine": "keep"}}, fh)
        cfg = Config.load(self.path, LOGGER)
        section = cfg.register_module("keyboard", {"poll_hz": 50, "enabled": True})
        self.assertEqual(section["poll_hz"], 30)      # 用户值优先
        self.assertTrue(section["enabled"])           # 缺失键补齐
        self.assertEqual(section["mine"], "keep")     # 未知键保留
        self.assertTrue(cfg.save())
        with open(self.path, "r", encoding="utf-8") as fh:
            on_disk = json.load(fh)
        self.assertEqual(on_disk["keyboard"]["poll_hz"], 30)
        self.assertEqual(on_disk["keyboard"]["mine"], "keep")

    def test_全局开关不落进模块段落(self):
        """CR-004 §4.4：bucket_* 唯一来源是 global，模块段落里不得出现。"""
        cfg = Config.load(self.path, LOGGER)
        section = cfg.register_module("mouse", {"enabled": True,
                                               "bucket_enabled": False,
                                               "bucket_minutes": 15})
        self.assertFalse(section["bucket_enabled"], "默认值仍可读")
        cfg.save()
        with open(self.path, "r", encoding="utf-8") as fh:
            on_disk = json.load(fh)
        self.assertNotIn("bucket_enabled", on_disk["mouse"])
        self.assertNotIn("bucket_minutes", on_disk["mouse"])
        self.assertFalse(os.path.exists(self.path + ".tmp"))

    def test_损坏配置被隔离且不阻断启动(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{ 这不是合法 json")
        cfg = Config.load(self.path, LOGGER)
        self.assertEqual(cfg.global_section["sampling_hz"], 25)
        self.assertTrue(os.path.exists(self.path + ".bad"))

    def test_保留键不能当模块名(self):
        cfg = Config.load(self.path, LOGGER)
        with self.assertRaises(ConfigError):
            cfg.register_module("global", {"x": 1})

    def test_无变更时不写盘(self):
        cfg = Config.load(self.path, LOGGER)
        cfg.save(force=True)
        self.assertTrue(os.path.exists(self.path))
        self.assertFalse(cfg.save())                  # 无改动 -> False


class BusTests(unittest.TestCase):
    def test_分发与惰性建键(self):
        bus = EventBus()
        self.assertNotIn("key.press", bus.topics)      # 无订阅者即无主题
        got = []
        bus.subscribe("key.press", got.append)
        self.assertIn("key.press", bus.topics)
        self.assertEqual(bus.publish("key.press", {"vk": 65}), 1)
        self.assertEqual(got, [{"vk": 65}])

    def test_单个订阅者异常不影响其余(self):
        bus = EventBus()

        def boom(_payload):
            raise RuntimeError("订阅者炸了")

        got = []
        bus.subscribe("t", boom)
        bus.subscribe("t", got.append)
        self.assertEqual(bus.publish("t", 1), 1)       # 只有成功的那个计数
        self.assertEqual(got, [1])
        self.assertEqual(len(bus.errors), 1)

    def test_按handler退订的兜底写法(self):
        bus = EventBus()
        got = []
        handler = got.append
        bus.subscribe("t", handler)
        self.assertEqual(bus.unsubscribe(handler), 1)  # 模块兜底：只传 handler
        self.assertNotIn("t", bus.topics)

    def test_重复订阅同一handler只保留一份(self):
        bus = EventBus()
        handler = lambda _p: None
        bus.subscribe("t", handler)
        bus.subscribe("t", handler)
        self.assertEqual(bus.subscriber_count("t"), 1)


class ClockTests(unittest.TestCase):
    def test_假时钟同步推进(self):
        clock = FakeClock()
        start = clock.now()
        mono = clock.monotonic()
        clock.advance(90)
        self.assertEqual((clock.now() - start).total_seconds(), 90)
        self.assertEqual(clock.monotonic() - mono, 90)

    def test_跨天只挪墙钟(self):
        clock = FakeClock(datetime(2026, 12, 10, 23, 59, 0))
        mono = clock.monotonic()
        clock.set_now(datetime(2026, 12, 11, 0, 1, 0))
        self.assertEqual(clock.today(), "2026-12-11")
        self.assertEqual(clock.monotonic(), mono)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.storage = Storage(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_csv往返与命名约定(self):
        path = self.storage.daily_path("keyboard")
        self.assertTrue(path.endswith("keyboard_daily.csv"))
        self.storage.write_csv(path, ["schema_version", "date", "active_min"],
                               [{"schema_version": 1, "date": "2026-12-10", "active_min": 1.5}])
        rows = self.storage.read_csv(path)
        self.assertEqual(rows[0]["date"], "2026-12-10")
        self.assertFalse(os.path.exists(path + ".tmp"))

    def test_json往返(self):
        path = self.storage.state_path("mouse")
        self.storage.write_json(path, {"schema_version": 1, "date": "2026-12-10"})
        self.assertEqual(self.storage.read_json(path)["date"], "2026-12-10")
        self.assertIsNone(self.storage.read_json(os.path.join(self.td.name, "nope.json")))

    def test_取最近一天(self):
        path = self.storage.daily_path("x")
        self.storage.write_csv(path, ["date"], [{"date": "2026-12-09"}, {"date": "2026-12-11"}])
        self.assertEqual(self.storage.latest_row(path)["date"], "2026-12-11")


class ScreenTests(unittest.TestCase):
    def test_换算正确性(self):
        info = ScreenInfo(width_px=2560, height_px=1440, width_mm=600, height_mm=338,
                          virtual_width_px=2560, virtual_height_px=1440, monitors=1)
        self.assertAlmostEqual(info.mm_per_px, 600 / 2560, places=9)
        self.assertAlmostEqual(info.px_per_cm, 2560 / 60.0, places=6)
        self.assertAlmostEqual(info.one_screen_width_m, 0.6, places=9)
        self.assertAlmostEqual(info.cm_of_px(2560), 60.0, places=6)
        self.assertAlmostEqual(info.m_of_px(2560), 0.6, places=9)
        self.assertAlmostEqual(info.screens_of_px(5120), 2.0, places=9)
        self.assertAlmostEqual(info.diagonal_inch, 27.1, places=1)

    def test_实体探测可用且合理(self):
        info = probe()
        self.assertGreater(info.width_px, 0)
        self.assertGreater(info.width_mm, 0)
        self.assertGreater(info.mm_per_px, 0)
        if not info.estimated:
            self.assertTrue(100 <= info.width_mm <= 2500)

    def test_零宽不除零(self):
        info = ScreenInfo(0, 0, 0, 0, 0, 0, 1, estimated=True)
        self.assertGreater(info.mm_per_px, 0)
        self.assertEqual(info.screens_of_px(100), 0.0)


class ModuleAdapterTests(unittest.TestCase):
    """验证底座能把两个已交付模块装起来，且不读真实输入。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.td.cleanup()

    def _fake_reader(self, down):
        return lambda vk: vk in down

    def test_键盘计数与快照结构(self):
        from modules.keyboard.module import KeyboardModule
        clock = FakeClock()
        kb = KeyboardModule(cfg={"enabled": True, "mode": "poll", "poll_hz": 50},
                            bus=EventBus(), clock=clock, data_dir=self.td.name,
                            read_fn=self._fake_reader(set()))
        for _ in range(3):
            kb._press(0x41, clock.monotonic())
            clock.advance(1.0)
        kb._press(0x31, clock.monotonic())
        snap = kb.snapshot()
        self.assertEqual(snap["today"]["press_total"], 4)
        self.assertEqual(snap["today"]["alpha"], 3)
        self.assertEqual(snap["today"]["digit"], 1)
        self.assertEqual(snap["state"], "ok")
        self.assertNotIn("key_counts", snap["today"])   # 明细不进 snapshot

    def test_键盘hook模式无底座时降级(self):
        from modules.keyboard.module import KeyboardModule
        clock = FakeClock()
        bus = EventBus()                                # 只有总线，没有 HookHost
        kb = KeyboardModule(cfg={"enabled": True, "mode": "hook"},
                            bus=bus, clock=clock, data_dir=self.td.name,
                            read_fn=self._fake_reader(set()))
        kb.start()
        try:
            snap = kb.snapshot()
            self.assertEqual(snap["state"], "degraded")
            self.assertTrue(snap["error"])
            self.assertEqual(snap["mode"], "hook")      # 保留用户配置的模式
        finally:
            kb.stop()

    def test_鼠标模块装配与未采集语义(self):
        """装配层的职责是"接上了且字段对"，计数细节由 mouse 模块自己的 50 项用例守。"""
        from modules.mouse.module import MouseModule
        screen = ScreenInfo(width_px=2560, height_px=1440, width_mm=600, height_mm=340,
                            virtual_width_px=2560, virtual_height_px=1440, monitors=1)
        clock = FakeClock()
        m = MouseModule(cfg={"enabled": True}, bus=EventBus(), clock=clock,
                        data_dir=self.td.name, screen=screen)
        snap = m.snapshot()
        self.assertEqual(set(snap["today"]), {"move", "click"})
        self.assertEqual(set(snap["today"]["move"]),
                         {"move_px", "screen_m", "hand_m", "hand_mode", "buckets_active"})
        self.assertEqual(snap["today"]["move"]["hand_mode"], "estimate")
        self.assertIsNone(snap["today"]["move"]["buckets_active"], "分桶默认关 -> None")
        self.assertNotIn("wheel", snap["today"]["click"], "滚轮列已删（poll 采不到）")
        self.assertEqual(snap["mode"], "poll")
        self.assertEqual(snap["effective_mode"], "poll")


class MainAssemblyTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self.td.name, "config.json")

    def tearDown(self):
        self.td.cleanup()

    def test_装配与UI模型(self):
        cfg = Config.load(self.cfg_path, LOGGER)
        app = app_main.App(cfg, LOGGER, data_dir=self.td.name).build()
        self.assertIn("keyboard", app.modules)
        # mouse_click 已于 2026-12-11 归档，注册表里不得再出现（否则双份轮询 = 双倍计数）
        self.assertIn("mouse", app.modules)
        self.assertNotIn("mouse_click", app.modules)
        self.assertIn("鼠标", [s["title"] for s in app.ui_model()["sections"]])
        model = app.ui_model()
        self.assertIn("tooltip", model)
        self.assertTrue(model["sections"])
        for section in model["sections"]:
            self.assertTrue(section["title"])
            self.assertIn(section["state"], VALID_STATES)
            self.assertTrue(section["lines"])

    def test_两个模块都提供flush接口(self):
        """托盘「查看图表」前会调 flush()，缺了这个方法就只能看到 10 分钟前的数据。"""
        cfg = Config.load(self.cfg_path, LOGGER)
        app = app_main.App(cfg, LOGGER, data_dir=self.td.name).build()
        for name in ("mouse", "keyboard"):
            flush = getattr(app.modules[name], "flush", None)
            self.assertTrue(callable(flush), name)
        app.flush_modules()                              # 空日不得抛异常

    def test_跨天广播被发出(self):
        cfg = Config.load(self.cfg_path, LOGGER)
        app = app_main.App(cfg, LOGGER, data_dir=self.td.name).build()
        seen = []
        app.bus.subscribe("day.rollover", seen.append)
        self.assertFalse(app.check_rollover())          # 同一天不发
        app._day = "2026-12-09"
        self.assertTrue(app.check_rollover())
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], datetime)

    def test_缺失模块不阻断启动(self):
        """注册表里任一模块导入失败，其余模块仍须正常装配。"""
        cfg = Config.load(self.cfg_path, LOGGER)
        app = app_main.App(cfg, LOGGER, data_dir=self.td.name)
        original = app_main.MODULE_REGISTRY
        try:
            app_main.MODULE_REGISTRY = (("bogus", "modules.no_such_module", "NoSuch"),) + original
            app.build()
        finally:
            app_main.MODULE_REGISTRY = original

        self.assertIn("bogus", app.missing)
        self.assertIn("keyboard", app.modules)            # 缺失模块不阻断其余
        self.assertNotIn("bogus", app.modules)
        self.assertIn("mouse", app.modules)

    def test_状态收敛四态(self):
        self.assertEqual(normalize_state("degraded"), "degraded")
        self.assertEqual(normalize_state("bogus"), "ok")
        self.assertEqual(len(VALID_STATES), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
