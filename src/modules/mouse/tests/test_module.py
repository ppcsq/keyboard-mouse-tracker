# -*- coding: utf-8 -*-
"""mouse 模块装配与落盘离线测试（docs/20-mouse.md 的集成部分）。

运行:
    python src/modules/mouse/tests/test_module.py

全部走注入的假光标序列 + 假按键状态 + FakeClock：
不读真实光标、不读真实按键、不 sleep、毫秒内跑完数百秒。

只守会悄悄坏掉的东西：热路径调用次数与零落盘、注入隔离、跳变过滤、
异常帧丢 last_pos、失败隔离、落盘分级、空日不写、列契约、分项关闭写空、
跨天重置、重启继承、分桶列序 / 之和一致 / 重启不丢、高精度降级。
快照字段集合、直线累加、连击、start/stop 周期这类一眼可见或已被覆盖的不测。
"""

import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime

_MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC_DIR = os.path.dirname(os.path.dirname(_MODULE_DIR))
for _path in (_MODULE_DIR, _SRC_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import module as mouse_module          # noqa: E402
import store                           # noqa: E402
from core.clock import FakeClock       # noqa: E402
from core.storage import Storage       # noqa: E402
from platform_win.screen import ScreenInfo   # noqa: E402

SCREEN = ScreenInfo(width_px=2560, height_px=1440, width_mm=600, height_mm=340,
                    virtual_width_px=2560, virtual_height_px=1440, monitors=1)
START = datetime(2026, 12, 10, 9, 0, 0)


class FakeCursor:
    """按调用次序返回坐标；用尽后停在最后一个（模拟"不动"）。"""

    def __init__(self, points=((0, 0),), error=None):
        self.points = list(points)
        self.calls = 0
        self.last = None
        self.error = error

    def __call__(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        index = min(self.calls - 1, len(self.points) - 1)
        point = self.points[index] if self.points else None
        if point is not None:
            self.last = point
        return point


class FakeKeys:
    """假按键状态：down 集合可随时修改，返回 0x8000 表示按下。"""

    def __init__(self, down=()):
        self.down = set(down)
        self.calls = 0

    def __call__(self, vk):
        self.calls += 1
        return 0x8000 if vk in self.down else 0


class RecordingStorage(Storage):
    """记录写入次数，用于"落盘分级"与"热路径无 I/O"的断言。"""

    def __init__(self, data_dir):
        super().__init__(data_dir)
        self.csv_writes = 0
        self.json_writes = 0

    def write_csv(self, path, fields, rows):
        self.csv_writes += 1
        return super().write_csv(path, fields, rows)

    def write_json(self, path, payload):
        self.json_writes += 1
        return super().write_json(path, payload)


class ModuleTestBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mouse-mod-")
        self.storage = RecordingStorage(self.dir)
        self.clock = FakeClock(START)
        self.cursor = FakeCursor()
        self.keys = FakeKeys()
        self.module = None

    def tearDown(self):
        if self.module is not None:
            self.module.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    # -- 构造 ------------------------------------------------------------
    def build(self, cfg=None, cursor=None, keys=None, screen=SCREEN,
              state_flush_s=30.0, table_flush_s=600.0):
        self.cursor = cursor if cursor is not None else self.cursor
        self.keys = keys if keys is not None else self.keys
        section = {"poll_hz": 50}
        section.update(cfg or {})
        self.module = mouse_module.MouseModule(
            cfg=section, bus=None, clock=self.clock, storage=self.storage,
            platform_ctx=None, data_dir=self.dir,
            cursor_fn=self.cursor, key_state_fn=self.keys, screen=screen,
            state_flush_s=state_flush_s, table_flush_s=table_flush_s,
        )
        return self.module

    def frame(self, advance=0.031):
        self.clock.advance(advance)
        self.module.scan_once()

    def frames(self, count, advance=0.031):
        for _ in range(count):
            self.frame(advance)

    # -- 读盘 ------------------------------------------------------------
    def daily_rows(self):
        return self.storage.read_csv(store.daily_path(self.storage))

    def bucket_rows(self):
        return self.storage.read_csv(store.bucket_path(self.storage))

    def bucket_file(self):
        return store.bucket_path(self.storage)

    def state_json(self):
        return self.storage.read_json(store.state_path(self.storage))


class StructureTests(ModuleTestBase):
    def test_每帧只调六次系统函数(self):
        """热路径契约：1 次光标 + 5 次按键，帧内零落盘。"""
        m = self.build(cursor=FakeCursor([(0, 0), (4, 0), (8, 0)]))
        self.frames(10)
        self.assertEqual(self.cursor.calls, 10)          # 1 次/帧
        self.assertEqual(self.keys.calls, 10 * 5)        # 5 次/帧
        self.assertEqual(self.storage.csv_writes, 0)
        self.assertEqual(self.storage.json_writes, 0)
        self.assertEqual(m.snapshot()["state"], "ok")

    def test_真实平台绑定未被触达(self):
        """注入后一切采集都走假函数；若模块绕过注入直接调 win32，这里会炸。"""
        class BoomWin32:
            def __getattr__(self, name):
                def boom(*_args, **_kwargs):
                    raise AssertionError("真实 Win32 API 被调用: %s" % name)
                return boom

        origin = mouse_module.win32
        mouse_module.win32 = BoomWin32()
        try:
            m = self.build(cursor=FakeCursor([(0, 0), (40, 0)]), keys=FakeKeys([0x01]))
            self.frames(3)
            m.stop()
            snap = m.snapshot()
        finally:
            mouse_module.win32 = origin
        self.assertGreater(snap["today"]["move"]["move_px"], 0)
        self.assertEqual(snap["today"]["click"]["left"], 1)


class ClickAssemblyTests(ModuleTestBase):
    def test_侧键与中键分别计数(self):
        """五键映射：0x01/0x02/0x04/0x05/0x06 各归各位，不得串号。"""
        m = self.build()
        sequence = [{0x04}, set(), {0x05}, set(), {0x06}, set(), {0x02}, set()]
        for down in sequence:
            self.keys.down = down
            self.frame(0.2)
        click = m.snapshot()["today"]["click"]
        self.assertEqual(click["middle"], 1)
        self.assertEqual(click["x1"], 1)
        self.assertEqual(click["x2"], 1)
        self.assertEqual(click["right"], 1)


class MoveAssemblyTests(ModuleTestBase):
    def test_3000px跳变不计距离(self):
        """关键回归：锁屏/UAC 恢复时的一次大跳变不得变成假位移。

        删掉段切分后，跳变过滤是唯一防线：>max_jump_px 既不计距离也不计入桶。
        """
        m = self.build(cursor=FakeCursor([(0, 0), (3000, 0), (3004, 0)]))
        self.frame()
        self.frame()                    # 3000 px 跳变帧
        self.assertEqual(m.snapshot()["today"]["move"]["move_px"], 0.0)
        self.frame()                    # 跳变后从新位置继续
        m.stop()
        self.assertEqual(m.snapshot()["today"]["move"]["move_px"], 4.0)

    def test_移动分支抛异常后丢弃last_pos(self):
        """异常帧的位置不可信，必须丢 last_pos。

        不丢的话，恢复帧会把"异常期间用户挪过的那段位移"一次性算进来：
        这里恢复帧坐标已到 (2000, 0)，2000 < max_jump_px(2500)，跳变过滤兜不住，
        只有"清 last_pos"能让它归零。
        """
        cursor = FakeCursor([(0, 0), (0, 0), (2000, 0)])
        m = self.build(cursor=cursor)
        self.frame()                                   # last_pos = (0, 0)
        cursor.error = RuntimeError("boom")
        self.frame()                                   # 异常帧
        self.assertEqual(m.snapshot()["move_state"], "error")
        cursor.error = None
        self.frame()                                   # 恢复帧，坐标已跳到 (2000, 0)
        self.assertEqual(m.snapshot()["today"]["move"]["move_px"], 0.0)


class IsolationTests(ModuleTestBase):
    def test_失败隔离_移动抛异常点击仍计数(self):
        cursor = FakeCursor([(0, 0)], error=RuntimeError("boom"))
        m = self.build(cursor=cursor, keys=FakeKeys([0x01]))
        self.frame()
        snap = m.snapshot()
        self.assertEqual(snap["move_state"], "error")
        self.assertEqual(snap["click_state"], "ok")
        self.assertEqual(snap["state"], "error")
        self.assertTrue(snap["error"])
        self.assertEqual(snap["today"]["click"]["left"], 1)     # 点击照常
        # 移动恢复后状态收敛
        cursor.error = None
        self.frames(2)
        self.assertEqual(m.snapshot()["move_state"], "ok")
        self.assertEqual(m.snapshot()["state"], "ok")

    def test_失败隔离_点击抛异常移动仍计数(self):
        keys = FakeKeys([0x01])
        m = self.build(cursor=FakeCursor([(0, 0), (40, 0)]), keys=keys)

        def boom(_vk):
            raise RuntimeError("key boom")

        m._read_key = boom            # 直接替换注入点，模拟点击分支内部异常
        self.frames(2)
        snap = m.snapshot()
        self.assertEqual(snap["click_state"], "error")
        self.assertEqual(snap["move_state"], "ok")
        self.assertEqual(snap["state"], "error")
        self.assertGreater(snap["today"]["move"]["move_px"], 0)


class PersistenceTests(ModuleTestBase):
    def test_落盘分级_state多于表(self):
        m = self.build(cursor=FakeCursor([(i * 4, 0) for i in range(80)]))
        for _ in range(60):
            self.frame(30.0)          # 每帧跨 30 s
        self.assertGreater(self.storage.json_writes, 0)
        self.assertGreater(self.storage.csv_writes, 0)
        self.assertGreater(self.storage.json_writes, self.storage.csv_writes)
        self.assertIsNotNone(m.snapshot())

    def test_空日不写任何文件(self):
        m = self.build()              # 光标恒定、不按键
        self.frames(5)
        m.stop()
        self.assertEqual(self.storage.csv_writes, 0)
        self.assertEqual(self.storage.json_writes, 0)
        self.assertEqual(self.daily_rows(), [])
        self.assertIsNone(self.state_json())

    def test_单表列完整且换算一致(self):
        m = self.build(cursor=FakeCursor([(i * 4, 0) for i in range(51)]),
                       keys=FakeKeys())
        self.keys.down = {0x01}
        self.frames(51)
        m.stop()
        rows = self.daily_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(list(row.keys()), store.DAILY_FIELDS)
        self.assertEqual(len(row), 13)
        self.assertEqual(row["date"], "2026-12-10")
        px = float(row["move_px"])
        self.assertAlmostEqual(float(row["screen_m"]), px * 600 / 2560 / 1000, places=6)
        self.assertEqual(int(row["click_total"]), 1)
        self.assertEqual(int(row["click_left"]), 1)
        self.assertGreater(float(row["hand_m"]), 0)

    def test_分项开关_关移动(self):
        m = self.build(cfg={"move_enabled": False},
                       cursor=FakeCursor([(0, 0), (400, 0)]), keys=FakeKeys([0x01]))
        self.frames(2)
        snap = m.snapshot()
        self.assertIsNone(snap["today"]["move"])
        self.assertIsNone(snap["first_move"])
        self.assertEqual(snap["move_state"], "disabled")
        self.assertEqual(self.cursor.calls, 0)          # 关掉就不读光标
        m.stop()
        row = self.daily_rows()[0]
        for column in store.MOVE_COLUMNS:
            self.assertEqual(row[column], "")
        self.assertEqual(int(row["click_left"]), 1)

    def test_分项开关_关点击(self):
        m = self.build(cfg={"click_enabled": False},
                       cursor=FakeCursor([(0, 0), (40, 0)]), keys=FakeKeys([0x01]))
        self.frames(2)
        snap = m.snapshot()
        self.assertIsNone(snap["today"]["click"])
        self.assertEqual(snap["click_state"], "disabled")
        self.assertEqual(self.keys.calls, 0)            # 关掉就不读按键
        m.stop()
        row = self.daily_rows()[0]
        for column in store.CLICK_COLUMNS:
            self.assertEqual(row[column], "")
        self.assertGreater(float(row["move_px"]), 0)

    def test_跨天重置(self):
        m = self.build(cursor=FakeCursor([(i * 4, 0) for i in range(27)]))
        self.frames(26)                    # 100 px
        self.clock.set_now(datetime(2026, 12, 11, 0, 0, 1))
        self.frame()                       # 跨零点后的第一帧
        snap = m.snapshot()
        self.assertEqual(snap["today"]["move"]["move_px"], 4.0)       # 今日已清零后重算
        rows = {row["date"]: row for row in self.daily_rows()}
        self.assertIn("2026-12-10", rows)
        self.assertAlmostEqual(float(rows["2026-12-10"]["move_px"]), 100.0, places=6)
        self.assertNotIn("2026-12-11", rows)      # 新一天无动作前不写行

    def test_重启继承逐项相加(self):
        m = self.build(cursor=FakeCursor([(i * 4, 0) for i in range(31)]),
                       keys=FakeKeys([0x01]))
        self.frames(31)                    # 120 px, 1 次左键
        m.stop()

        # 同一开机、同一天：新实例继承
        second = mouse_module.MouseModule(
            cfg={"poll_hz": 50}, bus=None, clock=self.clock, storage=self.storage,
            platform_ctx=None, data_dir=self.dir,
            cursor_fn=FakeCursor([(1000, 0), (1004, 0)]), key_state_fn=FakeKeys(),
            screen=SCREEN,
        )
        second._restore()
        snap = second.snapshot()
        self.assertAlmostEqual(snap["today"]["move"]["move_px"], 120.0, places=6)
        self.assertEqual(snap["today"]["click"]["left"], 1)
        # 继续累加
        second.scan_once()
        second.scan_once()
        self.assertAlmostEqual(second.snapshot()["today"]["move"]["move_px"], 124.0, places=6)
        second.stop()


class BucketTests(ModuleTestBase):
    """§2.3 / §3：15 分钟分桶，默认关，只写非零桶，跨天先 flush 旧日再清空。"""

    def test_分桶_只写非零桶且列序正确(self):
        m = self.build(cfg={"bucket_enabled": True},
                       cursor=FakeCursor([(i * 4, 0) for i in range(11)]),
                       keys=FakeKeys([0x01]))
        self.frames(11)
        m.stop()
        rows = self.bucket_rows()
        self.assertEqual(list(rows[0].keys()), store.BUCKET_FIELDS)
        self.assertEqual(len(rows), 1)                 # 09:00 一个桶，其余 95 格不写
        self.assertEqual(rows[0]["bucket_start"], "09:00")
        self.assertEqual(rows[0]["date"], "2026-12-10")
        self.assertEqual(int(rows[0]["click_total"]), 1)
        self.assertEqual(float(rows[0]["move_px"]), 40.0)
        self.assertEqual(m.snapshot()["today"]["move"]["buckets_active"], 1)

    def test_分桶_之和与日累计一致(self):
        m = self.build(cfg={"bucket_enabled": True},
                       cursor=FakeCursor([(i * 4, 0) for i in range(41)]),
                       keys=FakeKeys())
        for _ in range(5):
            self.keys.down = {0x02}
            self.frame()
            self.keys.down = set()
            self.frame()
        m.stop()
        daily = self.daily_rows()[0]
        rows = self.bucket_rows()
        self.assertEqual(sum(int(r["click_total"]) for r in rows),
                         int(daily["click_total"]))
        self.assertAlmostEqual(sum(float(r["move_px"]) for r in rows),
                               float(daily["move_px"]), places=6)

    def test_分桶_重启不丢当天已落盘的桶(self):
        """回归：`upsert_buckets` 是整日块覆盖，重启后若不读回就会抹掉当天此前的桶。"""
        m = self.build(cfg={"bucket_enabled": True},
                       cursor=FakeCursor([(i * 4, 0) for i in range(41)]),
                       keys=FakeKeys([0x01]))
        self.frames(10)                                # 09:00 桶
        self.clock.advance(15 * 60)
        self.frame()                                   # 09:15 桶
        m.stop()
        self.assertEqual(len(self.bucket_rows()), 2)

        second = mouse_module.MouseModule(
            cfg={"bucket_enabled": True}, bus=None, clock=self.clock,
            storage=self.storage, platform_ctx=None, data_dir=self.dir,
            cursor_fn=FakeCursor([(2000, 0), (2004, 0)]), key_state_fn=FakeKeys(),
            screen=SCREEN,
        )
        second._restore()
        self.assertEqual(second.snapshot()["today"]["move"]["buckets_active"], 2,
                         "重启后已落盘的桶必须读回内存")
        self.clock.advance(15 * 60)
        second.scan_once()                             # 首帧只记位置
        second.scan_once()                             # 09:30 桶
        second.stop()

        starts = [r["bucket_start"] for r in self.bucket_rows()]
        self.assertEqual(starts, ["09:00", "09:15", "09:30"], "重启前的桶不得被抹掉")
        daily = self.daily_rows()[0]
        rows = self.bucket_rows()
        self.assertEqual(sum(int(r["click_total"]) for r in rows),
                         int(daily["click_total"]), "桶之和仍等于继承后的 click_total")
        self.assertAlmostEqual(sum(float(r["move_px"]) for r in rows),
                               float(daily["move_px"]), places=6)


class DegradeTests(ModuleTestBase):
    def test_高精度降级为估算(self):
        m = self.build(cfg={"high_precision": True},
                       cursor=FakeCursor([(0, 0), (1600, 0)]))
        m.start()
        try:
            self.frames(2)
        finally:
            m.stop()
        snap = m.snapshot()
        self.assertEqual(snap["move_state"], "degraded")
        self.assertEqual(snap["state"], "degraded")
        self.assertTrue(snap["error"])
        self.assertIn("rawinput", snap["error"])
        self.assertEqual(snap["today"]["move"]["hand_mode"], "estimate")
        self.assertAlmostEqual(snap["today"]["move"]["hand_m"],
                               1600 / 1000 * 0.0254, places=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
