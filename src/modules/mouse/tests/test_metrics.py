# -*- coding: utf-8 -*-
"""mouse 模块纯函数与落盘格式离线测试（docs/20-mouse.md 的纯计算部分）。

运行:
    python src/modules/mouse/tests/test_metrics.py

不读真实光标、不读真实按键、不落真实数据目录、不 sleep。

只守会悄悄坏掉的东西：距离口径（逐帧累加）、跳变过滤、首帧只记位置、
光标失败后不产生假位移、首末时间口径、桶号、派生（click_total）、
分项关闭写空串（未采集≠0）、空日判定、未采集语义、换算、12 列契约。
直线累加、抖动、连击这类与 module 层重复或一眼可见的不测。
"""

import os
import sys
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


def walk(points, interval=0.031, move=None):
    """按固定间隔喂一串坐标，返回移动状态对象（距离逐帧即时入账）。"""
    move = move or metrics.new_move()
    for i, point in enumerate(points):
        metrics.apply_move(move, point, ts(i * interval), 2500.0)
    return move


class MoveDistanceTests(unittest.TestCase):
    """删段切分后的距离口径：逐帧累加 + 只保留跳变过滤。"""

    def test_按帧间欧氏距离累加而非直线距离(self):
        # 直角路径 (0,0)->(3,0)->(3,4)：帧间累计 7，起止直线 5
        move = walk([(0, 0), (3, 0), (3, 4)])
        self.assertAlmostEqual(move["move_px"], 7.0, places=6)

    def test_瞬移过滤_3000px不计距离(self):
        """关键回归：锁屏/UAC 恢复时的一次大跳变不得变成假位移。"""
        move = metrics.new_move()
        metrics.apply_move(move, (0, 0), ts(0.0), 2500.0)
        counted = metrics.apply_move(move, (3000, 0), ts(0.031), 2500.0)
        self.assertEqual(counted, 0.0)
        self.assertEqual(move["move_px"], 0.0)          # 距离不计
        self.assertEqual(move["last_pos"], (3000, 0))   # 但 last_pos 已更新
        self.assertIsNone(move["first_move"])
        # 跳变后从新位置继续正常累加
        metrics.apply_move(move, (3004, 0), ts(0.062), 2500.0)
        self.assertEqual(move["move_px"], 4.0)

    def test_首帧只记录位置(self):
        move = metrics.new_move()
        self.assertEqual(metrics.apply_move(move, (100, 100), ts(0.0), 2500.0), 0.0)
        self.assertEqual(move["move_px"], 0.0)
        self.assertEqual(move["last_pos"], (100, 100))
        self.assertIsNone(move["first_move"])

    def test_光标失败后不产生假位移(self):
        move = metrics.new_move()
        metrics.apply_move(move, (0, 0), ts(0.0), 2500.0)
        metrics.drop_position(move)
        metrics.apply_move(move, (900, 0), ts(0.5), 2500.0)
        self.assertEqual(move["move_px"], 0.0)
        self.assertIsNone(move["first_move"])

    def test_首末时间取已计入帧(self):
        move = walk([(0, 0), (10, 0), (20, 0)], interval=1.0)
        self.assertEqual(metrics.hms(move["first_move"]), "09:00:01")
        self.assertEqual(metrics.hms(move["last_move"]), "09:00:02")


class BucketTests(unittest.TestCase):
    """§3.1 桶号：本地时间 hour*60+minute // 15。"""

    def test_桶号与标签(self):
        self.assertEqual(metrics.bucket_of(datetime(2026, 12, 10, 23, 59, 59)), 95)
        self.assertEqual(metrics.bucket_label(95), "23:45")
        self.assertEqual(metrics.bucket_of(datetime(2026, 12, 11, 0, 0, 0)), 0)

    def test_桶边界(self):
        self.assertEqual(metrics.bucket_label(metrics.bucket_of(datetime(2026, 12, 10, 9, 14, 59))), "09:00")
        self.assertEqual(metrics.bucket_label(metrics.bucket_of(datetime(2026, 12, 10, 9, 15, 0))), "09:15")


class ConversionTests(unittest.TestCase):
    """换算公式：屏幕行程按 GDI 实测的 mm/px，不涉及 DPI。"""

    def test_屏幕换算(self):
        self.assertAlmostEqual(metrics.screen_meters(2560, MM_PER_PX), 0.6, places=9)
        self.assertAlmostEqual(metrics.screen_meters(0, MM_PER_PX), 0.0, places=9)

    def test_手部距离由counts换算(self):
        """1 英寸 = dpi 个 counts；1000 dpi 时 1 count = 0.0254 mm。"""
        self.assertAlmostEqual(metrics.counts_to_meters(1000, 1000), 0.0254, places=9)
        self.assertAlmostEqual(metrics.counts_to_meters(1000, 1600), 0.015875, places=9)
        self.assertAlmostEqual(metrics.counts_to_meters(0, 1000), 0.0, places=9)


class PayloadTests(unittest.TestCase):
    """§2.1 数据模型：13 列、click_total 派生、未采集写空串。"""

    def test_单表列完整(self):
        move = walk([(0, 0), (10, 0)])
        click = metrics.new_click()
        metrics.apply_clicks(click, [0])
        row = store.build_row("2026-12-10", move, click, MM_PER_PX,
                              hand_m=0.00254, move_on=True, click_on=True)
        self.assertEqual(len(store.DAILY_FIELDS), 13)
        self.assertEqual(list(row.keys()), store.DAILY_FIELDS)
        self.assertEqual(row["date"], "2026-12-10")
        self.assertEqual(row["move_px"], "10")
        self.assertAlmostEqual(float(row["screen_m"]), 10 * MM_PER_PX / 1000.0, places=6)
        self.assertAlmostEqual(float(row["hand_m"]), 0.00254, places=6)
        self.assertEqual(row["first_move"], "09:00:00")

    def test_手部未采集写空串(self):
        """开关关闭时 hand_m 必须是空串，不能是 0——0 会被读成"手没动"。"""
        move = walk([(0, 0), (10, 0)])
        row = store.build_row("2026-12-10", move, metrics.new_click(), MM_PER_PX,
                              hand_m=None)
        self.assertEqual(row["hand_m"], "")

    def test_click_total是五键之和(self):
        move = walk([(0, 0), (10, 0)])
        click = metrics.new_click()
        for _ in range(3):                        # 左键 3 次（连击不再额外统计）
            metrics.apply_clicks(click, [0])
        metrics.apply_clicks(click, [1])          # 右键 1
        row = store.build_row("2026-12-10", move, click, MM_PER_PX)
        self.assertEqual(row["click_left"], 3)
        self.assertEqual(row["click_right"], 1)
        self.assertEqual(int(row["click_total"]), 4)  # 3+1
        self.assertNotIn("click_double", row)

    def test_分项关闭整组写空(self):
        move = walk([(0, 0), (10, 0)])
        click = metrics.new_click()
        metrics.apply_clicks(click, [0])
        row = store.build_row("2026-12-10", move, click, MM_PER_PX,
                              move_on=False, click_on=False)
        for column in store.MOVE_COLUMNS:
            self.assertEqual(row[column], "", "%s 应写空" % column)
        for column in store.CLICK_COLUMNS:
            self.assertEqual(row[column], "", "%s 应写空" % column)
        self.assertEqual(row["date"], "2026-12-10")

    def test_空日判定(self):
        move = metrics.new_move()
        click = metrics.new_click()
        self.assertTrue(metrics.is_empty(move, click))
        metrics.apply_clicks(click, [0])
        self.assertFalse(metrics.is_empty(move, click))

    def test_视图字段集合(self):
        move = walk([(0, 0), (100, 0)])
        view = metrics.move_view(move, MM_PER_PX, 2)
        self.assertEqual(set(view), {"move_px", "screen_m", "buckets_active"})
        self.assertEqual(view["buckets_active"], 2)
        self.assertEqual(metrics.move_view(move, MM_PER_PX, None)["buckets_active"],
                         None)
        # 手部开启时才多出 hand_m：UI 靠"字段在不在"决定显示还是整段隐藏
        with_hand = metrics.move_view(move, MM_PER_PX, 2, hand_m=0.05)
        self.assertEqual(set(with_hand), {"move_px", "screen_m", "buckets_active", "hand_m"})
        self.assertAlmostEqual(with_hand["hand_m"], 0.05, places=6)
        click = metrics.new_click()
        metrics.apply_clicks(click, [4])
        cview = metrics.click_view(click)
        self.assertEqual(set(cview), {"left", "right", "middle", "x1", "x2", "total"})
        self.assertEqual(cview["total"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
