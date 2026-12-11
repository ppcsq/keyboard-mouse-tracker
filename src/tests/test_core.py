# -*- coding: utf-8 -*-
"""底座离线测试：不触碰真实鼠标键盘，不写项目 data/。

只守会悄悄坏掉的东西：
    1. 配置合并语义（用户值优先、补缺失键、保留未知键）
    2. 全局开关不得漏进模块段落（历史 bug）
    3. 损坏配置隔离，不阻断启动
    4. EventBus 惰性建键（hook 误判的根因）、订阅者异常隔离
    5. 跨天只挪墙钟，monotonic 不动
    6. CSV/JSON 往返、命名约定、无 .tmp 残留
    7. 屏幕换算
    8. 底座能装配模块、跨天广播、缺失模块不阻断

字段集合、默认值、实现细节不测。
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from core import Config, EventBus, FakeClock, Storage, setup_logging      # noqa: E402
from core.errors import VALID_STATES                                      # noqa: E402
from platform_win.screen import ScreenInfo                                # noqa: E402

import main as app_main                                                   # noqa: E402

LOGGER = setup_logging("error", None)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.td.name, "config.json")

    def tearDown(self):
        self.td.cleanup()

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
        """bucket_* 唯一来源是 global，模块段落里不得出现。"""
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


class ClockTests(unittest.TestCase):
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

    def test_分桶自检能发现不一致(self):
        """自检会误报"一致"就等于没有自检，所以这条必须测。

        分桶关（无 buckets 文件）时不得报错，只报"未核对"。
        """
        storage = Storage(self.td.name)
        day = "2026-12-11"

        # 无分桶文件 -> 什么都没核对
        checked, problems = app_main._bucket_consistency(storage, day)
        self.assertEqual((checked, problems), ([], []))

        kb_daily = storage.daily_path("keyboard")
        storage.write_csv(kb_daily, ["schema_version", "date", "press_total"],
                          [{"schema_version": 1, "date": day, "press_total": 393}])
        storage.write_csv(storage.path("keyboard_buckets.csv"),
                          ["schema_version", "date", "bucket_start", "key_press"],
                          [{"schema_version": 1, "date": day,
                            "bucket_start": "12:30", "key_press": 58}])

        checked, problems = app_main._bucket_consistency(storage, day)
        self.assertEqual(checked, ["键盘按键"])
        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0], ("键盘按键", 58.0, 393.0))

        # 补齐到一致 -> 无问题
        storage.write_csv(storage.path("keyboard_buckets.csv"),
                          ["schema_version", "date", "bucket_start", "key_press"],
                          [{"schema_version": 1, "date": day,
                            "bucket_start": "12:30", "key_press": 393}])
        checked, problems = app_main._bucket_consistency(storage, day)
        self.assertEqual(checked, ["键盘按键"])
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
