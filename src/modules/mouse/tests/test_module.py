# -*- coding: utf-8 -*-
"""mouse 模块装配与落盘离线测试（docs/20-mouse.md 的集成部分）。

运行:
    python src/modules/mouse/tests/test_module.py

全部走注入的假光标序列 + 假按键状态 + FakeClock：
不读真实光标、不读真实按键、不 sleep、毫秒内跑完数百秒。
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
    def test_snapshot四字段与嵌套结构(self):
        m = self.build(cursor=FakeCursor([(0, 0), (10, 0)]))
        self.frames(2)
        snap = m.snapshot()
        for field in ("mode", "effective_mode", "state", "error"):
            self.assertIn(field, snap)
        self.assertEqual(snap["mode"], "poll")
        self.assertEqual(snap["effective_mode"], "poll")
        self.assertEqual(snap["state"], "ok")
        self.assertIsNone(snap["error"])
        self.assertEqual(set(snap["today"]), {"move", "click"})
        self.assertNotIn("session", snap, "只按日统计，无本次开机段")
        self.assertEqual(set(snap["today"]["move"]),
                         {"move_px", "screen_m", "hand_m", "hand_mode", "buckets_active"})
        self.assertEqual(set(snap["today"]["click"]),
                         {"left", "right", "middle", "x1", "x2", "total"})
        self.assertEqual(snap["today"]["click"]["total"], 0)
        self.assertIsNone(snap["today"]["move"]["buckets_active"])   # 分桶关 -> None
        self.assertNotIn("first_click", snap)
        self.assertNotIn("last_click", snap)

    def test_每帧只调六次系统函数(self):
        m = self.build(cursor=FakeCursor([(0, 0), (4, 0), (8, 0)]))
        self.frames(10)
        self.assertEqual(self.cursor.calls, 10)          # 1 次/帧
        self.assertEqual(self.keys.calls, 10 * 5)        # 5 次/帧
        # 帧内零落盘（flush 未到期）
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

    def test_默认采集源取自平台模块(self):
        origin = mouse_module.win32
        self.assertIsNotNone(origin)
        m = mouse_module.MouseModule(cfg={"enabled": False}, clock=self.clock,
                                     storage=self.storage, data_dir=self.dir,
                                     screen=SCREEN,
                                     )
        self.assertIs(m._read_cursor, origin.get_cursor_pos)
        self.assertIs(m._read_key, origin.get_async_key_state)
        self.assertEqual(m.snapshot()["state"], "disabled")


class ClickAssemblyTests(ModuleTestBase):
    def test_五键上升沿各计一次(self):
        m = self.build(keys=FakeKeys([0x01, 0x02, 0x04, 0x05, 0x06]))
        self.frame()
        click = m.snapshot()["today"]["click"]
        for name in ("left", "right", "middle", "x1", "x2"):
            self.assertEqual(click[name], 1)
        self.assertEqual(click["total"], 5)

    def test_长按不重复(self):
        m = self.build(keys=FakeKeys([0x01]))
        self.frames(20)
        self.assertEqual(m.snapshot()["today"]["click"]["left"], 1)

    def test_连击按次数累计(self):
        """三击 = 3 次点击：不再有单击/双击区分（2026-12-11 裁定）。"""
        m = self.build()
        for _ in range(3):
            self.keys.down = {0x01}
            self.frame(0.1)
            self.keys.down = set()
            self.frame(0.1)
        click = m.snapshot()["today"]["click"]
        self.assertEqual(click["left"], 3)
        self.assertEqual(click["total"], 3)
        self.assertNotIn("double", click)

    def test_侧键与中键分别计数(self):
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
    def test_直线累加(self):
        points = [(4 * i, 0) for i in range(101)]
        m = self.build(cursor=FakeCursor(points))
        self.frames(len(points))
        m.stop()
        snap = m.snapshot()
        self.assertAlmostEqual(snap["today"]["move"]["move_px"], 400.0, places=6)
        self.assertAlmostEqual(snap["today"]["move"]["screen_m"], 400 * 600 / 2560 / 1000, places=3)

    def test_停顿不切段_距离照常累加(self):
        """删段切分后，停顿不再丢弃任何位移。"""
        m = self.build(cursor=FakeCursor([(0, 0), (20, 0), (40, 0)]))
        self.frame(0.031)
        self.frame(0.031)
        self.frame(0.8)                 # 停顿 800 ms（旧实现会在此切段）
        m.stop()
        self.assertEqual(m.snapshot()["today"]["move"]["move_px"], 40.0)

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

    def test_光标读取失败不产生假位移(self):
        cursor = FakeCursor([(0, 0), (0, 0)])
        m = self.build(cursor=cursor)
        self.frame()
        cursor.error = RuntimeError("GetCursorPos 失败")
        self.frame()
        self.assertEqual(m.snapshot()["move_state"], "error")   # 分支异常被隔离
        self.assertEqual(m.snapshot()["today"]["move"]["move_px"], 0.0)
        cursor.error = None
        for _ in range(3):
            self.frame()
        self.assertEqual(m.snapshot()["today"]["move"]["move_px"], 0.0)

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

    def test_光标签名为None时跳过(self):
        cursor = FakeCursor([(0, 0), None, (100, 0)])
        m = self.build(cursor=cursor)
        self.frames(3)
        self.assertEqual(m.snapshot()["today"]["move"]["move_px"], 0.0)
        self.assertEqual(m.snapshot()["state"], "ok")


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

    def test_state里只有新字段(self):
        m = self.build(cursor=FakeCursor([(0, 0), (8, 0)]))
        self.frames(2)
        m.stop()
        payload = self.state_json()
        self.assertEqual(set(payload["today"]["move"]),
                         {"move_px", "first_move", "last_move"})
        self.assertEqual(set(payload["today"]["click"]),
                         {"left", "right", "middle", "x1", "x2"})
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["date"], "2026-12-10")
        self.assertNotIn("session", payload, "只按日统计")
        self.assertIn("saved_at", payload)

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

    def test_幂等_stop两次不重复落盘(self):
        m = self.build(cursor=FakeCursor([(i * 4, 0) for i in range(11)]))
        self.frames(11)
        m.stop()
        csv_writes, json_writes = self.storage.csv_writes, self.storage.json_writes
        px = m.snapshot()["today"]["move"]["move_px"]
        m.stop()
        m.stop()
        self.assertEqual(self.storage.csv_writes, csv_writes)
        self.assertEqual(self.storage.json_writes, json_writes)
        self.assertEqual(m.snapshot()["today"]["move"]["move_px"], px)

    def test_启动与停止的完整周期(self):
        """start() 会起真实线程，但采集源全是假函数；这里只验证不崩、状态正常。"""
        m = self.build(cursor=FakeCursor([(0, 0)]))
        m.start()
        try:
            self.assertEqual(m.snapshot()["state"], "ok")
        finally:
            m.stop()
        self.assertEqual(m.snapshot()["mode"], "poll")


class BucketTests(ModuleTestBase):
    """§2.3 / §3：15 分钟分桶，默认关，只写非零桶，跨天先 flush 旧日再清空。"""

    def test_分桶_开关关闭时不产生文件(self):
        m = self.build(cursor=FakeCursor([(i * 4, 0) for i in range(11)]),
                       keys=FakeKeys([0x01]))
        self.frames(11)
        m.stop()
        self.assertFalse(os.path.exists(self.bucket_file()))
        self.assertIsNone(m.snapshot()["today"]["move"]["buckets_active"])

    def test_分桶_开关开且无事件时buckets_active为0(self):
        m = self.build(cfg={"bucket_enabled": True})
        self.frames(3)
        self.assertEqual(m.snapshot()["today"]["move"]["buckets_active"], 0)
        m.stop()
        self.assertFalse(os.path.exists(self.bucket_file()))   # 全零桶不写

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

    def test_分桶_位移与点击分别累加(self):
        m = self.build(cfg={"bucket_enabled": True},
                       cursor=FakeCursor([(i * 4, 0) for i in range(41)]),
                       keys=FakeKeys())
        self.frames(10)                                # 09:00 桶：36 px
        self.keys.down = {0x01}
        self.frame()                                   # 09:00 桶：+4 px、+1 次点击
        self.keys.down = set()
        self.frame(900.0)                              # 跳到 09:15 桶
        self.frame()                                   # 09:15 桶：+4 px
        m.stop()
        rows = {r["bucket_start"]: r for r in self.bucket_rows()}
        self.assertEqual(set(rows), {"09:00", "09:15"})
        self.assertEqual(float(rows["09:00"]["move_px"]), 40.0)
        self.assertEqual(int(rows["09:00"]["click_total"]), 1)
        self.assertEqual(float(rows["09:15"]["move_px"]), 8.0)
        self.assertEqual(int(rows["09:15"]["click_total"]), 0)
        self.assertEqual(m.snapshot()["today"]["move"]["buckets_active"], 2)

    def test_分桶边界_23点59分归入23点45桶(self):
        m = self.build(cfg={"bucket_enabled": True}, keys=FakeKeys([0x01]))
        self.clock.set_now(datetime(2026, 12, 10, 23, 59, 50))
        self.frame()
        m.stop()
        rows = self.bucket_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["bucket_start"], "23:45")
        self.assertEqual(rows[0]["date"], "2026-12-10")   # 不越到次日

    def test_分桶_跨天先flush旧日再清空(self):
        m = self.build(cfg={"bucket_enabled": True},
                       cursor=FakeCursor([(i * 4, 0) for i in range(41)]),
                       keys=FakeKeys([0x01]))
        self.frames(10)                                # 12-10 09:00 桶
        self.clock.set_now(datetime(2026, 12, 11, 0, 0, 1))
        self.frame()                                   # 跨天：先 flush 旧日，再记新日
        m.stop()
        rows = self.bucket_rows()
        by_date = {}
        for row in rows:
            by_date.setdefault(row["date"], []).append(row["bucket_start"])
        self.assertEqual(by_date["2026-12-10"], ["09:00"])
        self.assertEqual(by_date["2026-12-11"], ["00:00"])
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

    def test_降级后仍有数据(self):
        m = self.build(cfg={"high_precision": True},
                       cursor=FakeCursor([(i * 4, 0) for i in range(21)]))
        m.start()
        try:
            self.frames(21)
        finally:
            m.stop()
        rows = self.daily_rows()
        self.assertEqual(len(rows), 1)
        self.assertGreater(float(rows[0]["move_px"]), 0)
        self.assertEqual(m.snapshot()["today"]["move"]["hand_mode"], "estimate")


if __name__ == "__main__":
    unittest.main(verbosity=2)
