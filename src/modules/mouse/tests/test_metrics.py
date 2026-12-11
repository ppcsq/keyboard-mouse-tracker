# -*- coding: utf-8 -*-
"""mouse 模块纯函数与落盘格式离线测试（docs/20-mouse.md §9 的纯计算部分）。

运行:
    python src/modules/mouse/tests/test_metrics.py

不读真实光标、不读真实按键、不落真实数据目录、不 sleep。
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

import metrics   # noqa: E402
import store     # noqa: E402

T0 = datetime(2026, 12, 10, 9, 0, 0)
MM_PER_PX = 600.0 / 2560.0       # 2560 px 宽、600 mm 的屏


def ts(seconds):
    return T0 + timedelta(seconds=seconds)


def walk(points, interval=0.031, move=None, gap_s=0.3):
    """按固定间隔喂一串坐标，返回移动状态对象。"""
    move = move or metrics.new_move()
    for i, point in enumerate(points):
        moment = i * interval
        metrics.apply_move(move, point, moment, ts(moment), gap_s, 2500.0, 3.0)
    return move


class MoveSegmentTests(unittest.TestCase):
    """§3.2 段切分：数值行为必须与 legacy 一致，不得"优化"。"""

    def test_直线累加(self):
        # 100 步 × 4 px = 400 px（起点 0，末点 400）
        move = walk([(4 * i, 0) for i in range(101)])
        metrics.finalize_segment(move, 3.0)
        self.assertEqual(move["screen_px"], 400.0)
        self.assertEqual(move["segments"], 1)

    def test_停顿切段(self):
        move = metrics.new_move()
        points = [(0, 0), (10, 0), (20, 0)]        # 0 / 0.031 / 0.062
        for i, point in enumerate(points):
            metrics.apply_move(move, point, i * 0.031, ts(i * 0.031), 0.3, 2500.0, 3.0)
        # 停顿 600 ms 后继续移动
        metrics.apply_move(move, (30, 0), 0.7, ts(0.7), 0.3, 2500.0, 3.0)
        metrics.apply_move(move, (40, 0), 0.731, ts(0.731), 0.3, 2500.0, 3.0)
        metrics.finalize_segment(move, 3.0)
        self.assertEqual(move["segments"], 2)
        self.assertEqual(move["screen_px"], 40.0)

    def test_瞬移过滤(self):
        move = metrics.new_move()
        metrics.apply_move(move, (0, 0), 0.0, ts(0.0), 0.3, 2500.0, 3.0)
        metrics.apply_move(move, (3000, 0), 0.031, ts(0.031), 0.3, 2500.0, 3.0)
        self.assertEqual(move["screen_px"], 0.0)        # 距离不计
        self.assertEqual(move["last_pos"], (3000, 0))   # last_pos 已更新
        # 瞬移后从新位置继续正常累加
        metrics.apply_move(move, (3004, 0), 0.062, ts(0.062), 0.3, 2500.0, 3.0)
        metrics.finalize_segment(move, 3.0)
        self.assertEqual(move["screen_px"], 4.0)

    def test_抖动丢弃(self):
        move = metrics.new_move()
        metrics.apply_move(move, (0, 0), 0.0, ts(0.0), 0.3, 2500.0, 3.0)
        metrics.apply_move(move, (2, 0), 0.031, ts(0.031), 0.3, 2500.0, 3.0)
        self.assertFalse(metrics.finalize_segment(move, 3.0))
        self.assertEqual(move["screen_px"], 0.0)
        self.assertEqual(move["segments"], 0)

    def test_按帧间欧氏距离累加而非直线距离(self):
        # 直角路径 (0,0)->(3,0)->(3,4)：帧间累计 7，起止直线 5
        move = walk([(0, 0), (3, 0), (3, 4)])
        metrics.finalize_segment(move, 3.0)
        self.assertAlmostEqual(move["screen_px"], 7.0, places=6)

    def test_光标失败后不产生假位移(self):
        move = metrics.new_move()
        metrics.apply_move(move, (0, 0), 0.0, ts(0.0), 0.3, 2500.0, 3.0)
        metrics.drop_position(move)
        metrics.apply_move(move, (900, 0), 0.5, ts(0.5), 0.3, 2500.0, 3.0)
        metrics.finalize_segment(move, 3.0)
        self.assertEqual(move["screen_px"], 0.0)
        self.assertEqual(move["segments"], 0)

    def test_段首末时间取已入账段(self):
        move = walk([(0, 0), (10, 0)])
        metrics.finalize_segment(move, 3.0)
        self.assertEqual(metrics.hms(move["first_move"]), "09:00:00")
        self.assertEqual(metrics.hms(move["last_move"]), "09:00:00")
        move2 = walk([(0, 0), (2, 0)])          # 抖动段不入账，不得留下时间
        metrics.finalize_segment(move2, 3.0)
        self.assertIsNone(move2["first_move"])


class ClickTests(unittest.TestCase):
    """§3.3 上升沿 + 双击状态机。"""

    def test_五键上升沿各计一次(self):
        click = metrics.new_click()
        prev = [False] * 5
        curr = [True] * 5
        edges = metrics.rising_edges(prev, curr)
        self.assertEqual(edges, [0, 1, 2, 3, 4])
        metrics.apply_clicks(click, edges, 0.0, ts(0.0), 0.5)
        for name in metrics.CLICK_KEYS:
            self.assertEqual(click["counts"][name], 1)
        self.assertEqual(metrics.click_total(click), 5)

    def test_长按不重复(self):
        click = metrics.new_click()
        prev = [False] * 5
        frames = [[True] + [False] * 4] * 20      # 连续 20 帧按住左键
        for i, curr in enumerate(frames):
            edges = metrics.rising_edges(prev, curr)
            metrics.apply_clicks(click, edges, i * 0.031, ts(i * 0.031), 0.5)
            prev = curr
        self.assertEqual(click["counts"]["left"], 1)

    def test_双击判定(self):
        click = metrics.new_click()
        metrics.apply_clicks(click, [0], 0.0, ts(0.0), 0.5)
        metrics.apply_clicks(click, [0], 0.2, ts(0.2), 0.5)
        self.assertEqual(click["counts"]["left"], 2)
        self.assertEqual(click["double"], 1)

    def test_三击只算一次(self):
        click = metrics.new_click()
        for i, moment in enumerate((0.0, 0.2, 0.4)):
            metrics.apply_clicks(click, [0], moment, ts(moment), 0.5)
        self.assertEqual(click["counts"]["left"], 3)
        self.assertEqual(click["double"], 1)      # 不是 2

    def test_超出窗口不算双击(self):
        click = metrics.new_click()
        metrics.apply_clicks(click, [1], 0.0, ts(0.0), 0.5)
        metrics.apply_clicks(click, [1], 0.9, ts(0.9), 0.5)
        self.assertEqual(click["double"], 0)

    def test_四击算两次双击(self):
        click = metrics.new_click()
        for i, moment in enumerate((0.0, 0.2, 0.4, 0.6)):
            metrics.apply_clicks(click, [2], moment, ts(moment), 0.5)
        self.assertEqual(click["double"], 2)


class ConversionTests(unittest.TestCase):
    """§3.5 换算公式，与 legacy 一致。"""

    def test_屏幕换算(self):
        self.assertAlmostEqual(metrics.screen_meters(2560, MM_PER_PX), 0.6, places=9)
        self.assertAlmostEqual(metrics.screen_meters(0, MM_PER_PX), 0.0, places=9)

    def test_dpi估算(self):
        self.assertAlmostEqual(metrics.hand_meters_estimate(1600, 1000, 1.0),
                               0.04064, places=9)
        # pointer_scale=2 时减半
        self.assertAlmostEqual(metrics.hand_meters_estimate(1600, 1000, 2.0),
                               0.02032, places=9)

    def test_高精度换算(self):
        self.assertAlmostEqual(metrics.hand_meters_counts(1000, 1000), 0.0254, places=9)
        self.assertIsNone(metrics.hand_meters_counts(None, 1000))

    def test_非法dpi不除零(self):
        self.assertGreater(metrics.hand_meters_estimate(100, 0), 0.0)
        self.assertGreater(metrics.hand_meters_estimate(100, -5, 0), 0.0)


class PayloadTests(unittest.TestCase):
    """§4 数据模型：19 列、未采集记空、重启继承。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mouse-metrics-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_单表列完整(self):
        move = walk([(0, 0), (10, 0)])
        metrics.finalize_segment(move, 3.0)
        click = metrics.new_click()
        metrics.apply_clicks(click, [0], 0.0, ts(0.0), 0.5)
        row = store.build_row("2026-12-10", move, click, MM_PER_PX, 1000, 1.0,
                              metrics.HAND_MODE_ESTIMATE, True, True)
        self.assertEqual(len(store.DAILY_FIELDS), 19)
        self.assertEqual(list(row.keys()), store.DAILY_FIELDS)
        self.assertEqual(row["date"], "2026-12-10")
        self.assertEqual(row["screen_px"], "10")
        self.assertAlmostEqual(float(row["screen_m"]), 10 * MM_PER_PX / 1000.0, places=6)
        self.assertEqual(row["first_move"], "09:00:00")

    def test_未采集记空(self):
        move = walk([(0, 0), (10, 0)])
        metrics.finalize_segment(move, 3.0)
        click = metrics.new_click()
        row = store.build_row("2026-12-10", move, click, MM_PER_PX, 1000, 1.0,
                              metrics.HAND_MODE_ESTIMATE, True, True)
        self.assertEqual(row["hand_counts"], "")     # 不是 0
        self.assertEqual(row["click_wheel"], "")     # poll 取不到滚轮
        payload = metrics.move_payload(move)
        self.assertIsNone(payload["hand_counts"])
        self.assertIsNone(metrics.click_payload(click)["wheel"])

    def test_分项关闭整组写空(self):
        move = walk([(0, 0), (10, 0)])
        metrics.finalize_segment(move, 3.0)
        click = metrics.new_click()
        metrics.apply_clicks(click, [0], 0.0, ts(0.0), 0.5)
        row = store.build_row("2026-12-10", move, click, MM_PER_PX, 1000, 1.0,
                              metrics.HAND_MODE_ESTIMATE, False, False)
        for column in store.MOVE_COLUMNS:
            self.assertEqual(row[column], "", "%s 应写空" % column)
        for column in store.CLICK_COLUMNS:
            self.assertEqual(row[column], "", "%s 应写空" % column)
        self.assertEqual(row["date"], "2026-12-10")

    def test_重启继承逐项相加(self):
        base = metrics.new_move()
        extra = metrics.move_from_payload({"screen_px": 120.0, "hand_counts": None,
                                           "segments": 3, "first_move": "09:00:00",
                                           "last_move": "10:00:00"})
        extra["first_move"] = ts(0)
        extra["last_move"] = ts(3600)
        metrics.merge_move(base, extra)
        self.assertEqual(base["screen_px"], 120.0)
        self.assertEqual(base["segments"], 3)
        self.assertIsNone(base["hand_counts"])        # null 不参与累加

        click = metrics.new_click()
        restored = metrics.click_from_payload({"left": 4, "right": 1, "middle": 0,
                                               "x1": 0, "x2": 0, "double": 2, "wheel": None})
        metrics.merge_click(click, restored)
        self.assertEqual(click["counts"]["left"], 4)
        self.assertEqual(click["double"], 2)
        self.assertIsNone(click["wheel"])

    def test_空日判定(self):
        move = metrics.new_move()
        click = metrics.new_click()
        self.assertTrue(metrics.is_empty(move, click))
        metrics.apply_clicks(click, [0], 0.0, ts(0.0), 0.5)
        self.assertFalse(metrics.is_empty(move, click))

    def test_视图不含运行时字段(self):
        move = walk([(0, 0), (100, 0)])
        metrics.finalize_segment(move, 3.0)
        view = metrics.move_view(move, MM_PER_PX, 1000, 1.0, metrics.HAND_MODE_ESTIMATE)
        self.assertEqual(set(view), {"screen_px", "screen_m", "hand_m", "hand_mode", "segments"})
        click = metrics.new_click()
        metrics.apply_clicks(click, [4], 0.0, ts(0.0), 0.5)
        cview = metrics.click_view(click)
        self.assertEqual(set(cview), {"left", "right", "middle", "x1", "x2",
                                      "double", "wheel", "total"})
        self.assertEqual(cview["total"], 1)
        self.assertIsNone(cview["wheel"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
