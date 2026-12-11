# -*- coding: utf-8 -*-
"""mouse 模块纯函数与落盘格式离线测试（docs/20-mouse.md 的纯计算部分）。

运行:
    python src/modules/mouse/tests/test_metrics.py

不读真实光标、不读真实按键、不落真实数据目录、不 sleep。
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
    """删段切分后的距离口径：逐帧累加 + 只保留跳变过滤（CR-004 §4.6）。"""

    def test_直线累加(self):
        # 100 步 × 4 px = 400 px（起点 0，末点 400）
        move = walk([(4 * i, 0) for i in range(101)])
        self.assertEqual(move["move_px"], 400.0)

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

    def test_抖动不再丢弃(self):
        # 删段切分后 <3 px 的位移也入账（口径变更，见 CR-004 §4.6）
        move = walk([(0, 0), (2, 0)])
        self.assertEqual(move["move_px"], 2.0)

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

    def test_跳变帧不刷新首末时间(self):
        move = metrics.new_move()
        metrics.apply_move(move, (0, 0), ts(0.0), 2500.0)
        metrics.apply_move(move, (4000, 0), ts(5.0), 2500.0)
        self.assertIsNone(move["last_move"])


class BucketTests(unittest.TestCase):
    """§3.1 桶号：本地时间 hour*60+minute // 15。"""

    def test_桶号与标签(self):
        self.assertEqual(metrics.bucket_of(datetime(2026, 12, 10, 23, 59, 59)), 95)
        self.assertEqual(metrics.bucket_label(95), "23:45")

    def test_零点归入0号桶(self):
        self.assertEqual(metrics.bucket_of(datetime(2026, 12, 11, 0, 0, 0)), 0)
        self.assertEqual(metrics.bucket_label(0), "00:00")

    def test_桶边界(self):
        self.assertEqual(metrics.bucket_label(metrics.bucket_of(datetime(2026, 12, 10, 9, 14, 59))), "09:00")
        self.assertEqual(metrics.bucket_label(metrics.bucket_of(datetime(2026, 12, 10, 9, 15, 0))), "09:15")

    def test_全天空桶数(self):
        self.assertEqual(metrics.BUCKETS_PER_DAY, 96)


class ClickTests(unittest.TestCase):
    """上升沿 + 双击状态机。"""

    def test_五键上升沿各计一次(self):
        click = metrics.new_click()
        prev = [False] * 5
        curr = [True] * 5
        edges = metrics.rising_edges(prev, curr)
        self.assertEqual(edges, [0, 1, 2, 3, 4])
        metrics.apply_clicks(click, edges, 0.0, 0.5)
        for name in metrics.CLICK_KEYS:
            self.assertEqual(click["counts"][name], 1)
        self.assertEqual(metrics.click_total(click), 5)

    def test_长按不重复(self):
        click = metrics.new_click()
        prev = [False] * 5
        frames = [[True] + [False] * 4] * 20      # 连续 20 帧按住左键
        for i, curr in enumerate(frames):
            edges = metrics.rising_edges(prev, curr)
            metrics.apply_clicks(click, edges, i * 0.031, 0.5)
            prev = curr
        self.assertEqual(click["counts"]["left"], 1)

    def test_双击判定(self):
        click = metrics.new_click()
        metrics.apply_clicks(click, [0], 0.0, 0.5)
        metrics.apply_clicks(click, [0], 0.2, 0.5)
        self.assertEqual(click["counts"]["left"], 2)
        self.assertEqual(click["double"], 1)
        self.assertEqual(metrics.click_total(click), 2)   # double 不算独立事件

    def test_三击只算一次(self):
        click = metrics.new_click()
        for moment in (0.0, 0.2, 0.4):
            metrics.apply_clicks(click, [0], moment, 0.5)
        self.assertEqual(click["counts"]["left"], 3)
        self.assertEqual(click["double"], 1)      # 不是 2

    def test_超出窗口不算双击(self):
        click = metrics.new_click()
        metrics.apply_clicks(click, [1], 0.0, 0.5)
        metrics.apply_clicks(click, [1], 0.9, 0.5)
        self.assertEqual(click["double"], 0)

    def test_四击算两次双击(self):
        click = metrics.new_click()
        for moment in (0.0, 0.2, 0.4, 0.6):
            metrics.apply_clicks(click, [2], moment, 0.5)
        self.assertEqual(click["double"], 2)


class ConversionTests(unittest.TestCase):
    """换算公式，与 legacy 一致。"""

    def test_屏幕换算(self):
        self.assertAlmostEqual(metrics.screen_meters(2560, MM_PER_PX), 0.6, places=9)
        self.assertAlmostEqual(metrics.screen_meters(0, MM_PER_PX), 0.0, places=9)

    def test_dpi估算(self):
        self.assertAlmostEqual(metrics.hand_meters_estimate(1600, 1000, 1.0),
                               0.04064, places=9)
        # pointer_scale=2 时减半
        self.assertAlmostEqual(metrics.hand_meters_estimate(1600, 1000, 2.0),
                               0.02032, places=9)

    def test_非法dpi不除零(self):
        self.assertGreater(metrics.hand_meters_estimate(100, 0), 0.0)
        self.assertGreater(metrics.hand_meters_estimate(100, -5, 0), 0.0)


class PayloadTests(unittest.TestCase):
    """§2.1 数据模型：14 列、click_total 派生、重启继承。"""

    def test_单表列完整(self):
        move = walk([(0, 0), (10, 0)])
        click = metrics.new_click()
        metrics.apply_clicks(click, [0], 0.0, 0.5)
        row = store.build_row("2026-12-10", move, click, MM_PER_PX, 1000, 1.0, True, True)
        self.assertEqual(len(store.DAILY_FIELDS), 14)
        self.assertEqual(list(row.keys()), store.DAILY_FIELDS)
        self.assertEqual(row["date"], "2026-12-10")
        self.assertEqual(row["move_px"], "10")
        self.assertAlmostEqual(float(row["screen_m"]), 10 * MM_PER_PX / 1000.0, places=6)
        self.assertAlmostEqual(float(row["hand_m"]),
                               metrics.hand_meters_estimate(10, 1000, 1.0), places=6)
        self.assertEqual(row["first_move"], "09:00:00")

    def test_click_total是五键之和且不含double(self):
        move = walk([(0, 0), (10, 0)])
        click = metrics.new_click()
        for moment in (0.0, 0.2, 0.4):            # 三击：left=3, double=1
            metrics.apply_clicks(click, [0], moment, 0.5)
        metrics.apply_clicks(click, [1], 0.5, 0.5)   # 右键 1
        row = store.build_row("2026-12-10", move, click, MM_PER_PX, 1000, 1.0, True, True)
        self.assertEqual(row["click_left"], 3)
        self.assertEqual(row["click_right"], 1)
        self.assertEqual(row["click_double"], 1)
        self.assertEqual(int(row["click_total"]), 4)  # 3+1，不含 double

    def test_分项关闭整组写空(self):
        move = walk([(0, 0), (10, 0)])
        click = metrics.new_click()
        metrics.apply_clicks(click, [0], 0.0, 0.5)
        row = store.build_row("2026-12-10", move, click, MM_PER_PX, 1000, 1.0, False, False)
        for column in store.MOVE_COLUMNS:
            self.assertEqual(row[column], "", "%s 应写空" % column)
        for column in store.CLICK_COLUMNS:
            self.assertEqual(row[column], "", "%s 应写空" % column)
        self.assertEqual(row["date"], "2026-12-10")

    def test_重启继承逐项相加(self):
        base = metrics.new_move()
        extra = metrics.move_from_payload({"move_px": 120.0,
                                           "first_move": "09:00:00",
                                           "last_move": "10:00:00"})
        extra["first_move"] = ts(0)
        extra["last_move"] = ts(3600)
        metrics.merge_move(base, extra)
        self.assertEqual(base["move_px"], 120.0)
        self.assertEqual(metrics.hms(base["last_move"]), "10:00:00")

        click = metrics.new_click()
        restored = metrics.click_from_payload({"left": 4, "right": 1, "middle": 0,
                                               "x1": 0, "x2": 0, "double": 2})
        metrics.merge_click(click, restored)
        self.assertEqual(click["counts"]["left"], 4)
        self.assertEqual(click["double"], 2)
        self.assertEqual(metrics.click_total(click), 5)

    def test_空日判定(self):
        move = metrics.new_move()
        click = metrics.new_click()
        self.assertTrue(metrics.is_empty(move, click))
        metrics.apply_clicks(click, [0], 0.0, 0.5)
        self.assertFalse(metrics.is_empty(move, click))

    def test_视图字段集合(self):
        move = walk([(0, 0), (100, 0)])
        view = metrics.move_view(move, MM_PER_PX, 1000, 1.0, 2)
        self.assertEqual(set(view), {"move_px", "screen_m", "hand_m",
                                     "hand_mode", "buckets_active"})
        self.assertEqual(view["buckets_active"], 2)
        self.assertEqual(metrics.move_view(move, MM_PER_PX, 1000, 1.0, None)["buckets_active"],
                         None)
        click = metrics.new_click()
        metrics.apply_clicks(click, [4], 0.0, 0.5)
        cview = metrics.click_view(click)
        self.assertEqual(set(cview), {"left", "right", "middle", "x1", "x2",
                                      "double", "total"})
        self.assertEqual(cview["total"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
