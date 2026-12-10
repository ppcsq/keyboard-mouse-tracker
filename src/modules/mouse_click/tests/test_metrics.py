# -*- coding: utf-8 -*-
"""B 模块纯函数测试（docs/11-mouse-click.md §3、§4.2、§7）。

运行:
    python src/modules/mouse_click/tests/test_metrics.py

全部离线：不 import Win32、不触碰真实鼠标、不读文件、不取系统时间。
"""

import os
import sys
import unittest

_MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

import metrics  # noqa: E402

W = 0.5   # 双击窗口 500 ms


def clicks(counters, button="left", times=1, window=W):
    for i in range(times):
        metrics.apply_down(counters, button, float(i), window)
    return counters


class ClassifyTests(unittest.TestCase):
    def test_vk_to_button(self):
        self.assertEqual(metrics.classify_button(0x01), "left")
        self.assertEqual(metrics.classify_button(0x02), "right")
        self.assertEqual(metrics.classify_button(0x04), "middle")
        self.assertEqual(metrics.classify_button(0x05), "x1")
        self.assertEqual(metrics.classify_button(0x06), "x2")

    def test_name_to_button(self):
        self.assertEqual(metrics.classify_button("left"), "left")
        self.assertEqual(metrics.classify_button("VKM_RBUTTON"), "right")
        self.assertEqual(metrics.classify_button("XButton2"), "x2")

    def test_unknown_is_other(self):
        self.assertEqual(metrics.classify_button(0xFE), "other")
        self.assertEqual(metrics.classify_button(None), "other")

    def test_watched_vks_exact_five(self):
        self.assertEqual(metrics.watched_vks(), [0x01, 0x02, 0x04, 0x05, 0x06])


class CounterTests(unittest.TestCase):
    def test_basic_count(self):
        c = clicks(metrics.new_counters(), times=10)
        self.assertEqual(c["left"], 10)
        self.assertEqual(metrics.total_clicks(c), 10)

    def test_multi_button_independent(self):
        c = metrics.new_counters()
        for button, times in (("left", 5), ("right", 3), ("middle", 2)):
            for i in range(times):
                metrics.apply_down(c, button, 100.0 + i)   # 间隔稀疏，不触发双击
        self.assertEqual((c["left"], c["right"], c["middle"]), (5, 3, 2))
        self.assertEqual(metrics.total_clicks(c), 10)

    def test_up_events_not_counted(self):
        """up 不进入 apply_down：本次按下只计一次（§3.1 计数原则）。"""
        c = clicks(metrics.new_counters(), times=1)
        self.assertEqual(metrics.total_clicks(c), 1)

    def test_long_press_counts_once(self):
        """长按（同一次按下）只计 1 次，由调用方保证不重复投递。"""
        c = clicks(metrics.new_counters(), times=1)
        self.assertEqual(c["left"], 1)

    def test_wheel_initial_none(self):
        self.assertIsNone(metrics.new_counters()["wheel"])

    def test_wheel_accumulate_from_none(self):
        c = metrics.new_counters()
        metrics.apply_wheel(c, 3)
        self.assertEqual(c["wheel"], 3)
        metrics.apply_wheel(c, -1)
        self.assertEqual(c["wheel"], 2)

    def test_total_excludes_wheel(self):
        c = clicks(metrics.new_counters(), times=2, window=0.0)
        metrics.apply_wheel(c, 100)
        self.assertEqual(metrics.total_clicks(c), 2)

    def test_classify_other_ignored(self):
        c = metrics.new_counters()
        metrics.apply_down(c, 0xFE, 0.0)
        self.assertEqual(metrics.total_clicks(c), 0)


class DoubleClickTests(unittest.TestCase):
    def test_double_within_window(self):
        c = metrics.new_counters()
        metrics.apply_down(c, "left", 0.0, W)
        metrics.apply_down(c, "left", 0.3, W)
        self.assertEqual(c["double"], 1)
        self.assertEqual(c["left"], 2, "两次 down 仍各自计数")

    def test_double_out_of_window(self):
        c = metrics.new_counters()
        metrics.apply_down(c, "left", 0.0, W)
        metrics.apply_down(c, "left", 0.8, W)
        self.assertEqual(c["double"], 0)

    def test_triple_counted_once(self):
        c = metrics.new_counters()
        for ts in (0.0, 0.2, 0.4):
            metrics.apply_down(c, "left", ts, W)
        self.assertEqual(c["double"], 1, "三击只计 1 次 double")
        self.assertEqual(c["left"], 3)

    def test_different_buttons_do_not_pair(self):
        c = metrics.new_counters()
        metrics.apply_down(c, "left", 0.0, W)
        metrics.apply_down(c, "right", 0.2, W)
        self.assertEqual(c["double"], 0)

    def test_buttons_pair_independently(self):
        c = metrics.new_counters()
        metrics.apply_down(c, "left", 0.0, W)
        metrics.apply_down(c, "right", 0.1, W)
        metrics.apply_down(c, "right", 0.2, W)
        self.assertEqual(c["double"], 1)
        self.assertEqual((c["left"], c["right"]), (1, 2))

    def test_sequence_recovers_after_cooldown(self):
        c = metrics.new_counters()
        for ts in (0.0, 0.2, 0.4):            # 一个双击序列
            metrics.apply_down(c, "left", ts, W)
        metrics.apply_down(c, "left", 1.5, W)  # 冷却结束，重新开始
        metrics.apply_down(c, "left", 1.7, W)  # 第二次 -> 再产出 1 次
        self.assertEqual(c["double"], 2)

    def test_is_double_click_helper(self):
        self.assertTrue(metrics.is_double_click(0.0, W, W))
        self.assertFalse(metrics.is_double_click(0.0, W + 0.001, W))
        self.assertFalse(metrics.is_double_click(1.0, 0.5, W), "时间倒流不算双击")
        self.assertFalse(metrics.is_double_click(None, 0.5, W))

    def test_reset_clears_pairing(self):
        c = metrics.new_counters()
        metrics.apply_down(c, "left", 0.0, W)
        metrics.reset_counters(c)
        metrics.apply_down(c, "left", 0.1, W)   # 上一序列已被清空
        self.assertEqual(c["double"], 0)


class ViewTests(unittest.TestCase):
    def test_view_keys(self):
        view = metrics.counters_view(metrics.new_counters())
        self.assertEqual(set(view), {"left", "right", "middle", "x1", "x2",
                                     "double", "wheel", "total"})
        self.assertIsNone(view["wheel"], "wheel 未采集必须是 None，不是 0")

    def test_view_hides_double_state(self):
        c = metrics.new_counters()
        metrics.apply_down(c, "left", 0.0, W)
        self.assertNotIn("_dbl", metrics.counters_view(c))

    def test_payload_roundtrip(self):
        c = clicks(metrics.new_counters(), times=3, window=0.0)
        payload = metrics.counters_to_payload(c)
        restored = metrics.counters_from_payload(payload)
        self.assertEqual(restored["left"], 3)
        self.assertIsNone(restored["wheel"])

    def test_payload_empty_wheel_stays_none(self):
        restored = metrics.counters_from_payload({"left": 1, "wheel": ""})
        self.assertIsNone(restored["wheel"])

    def test_payload_numeric_wheel_restored(self):
        restored = metrics.counters_from_payload({"left": 1, "wheel": 42})
        self.assertEqual(restored["wheel"], 42)

    def test_merge_keeps_none_semantics(self):
        base = metrics.new_counters()
        extra = metrics.new_counters()
        extra["left"] = 5
        metrics.merge_counters(base, extra)
        self.assertEqual(base["left"], 5)
        self.assertIsNone(base["wheel"], "None + None 仍为 None，不得变 0")

    def test_reset_clears_all(self):
        c = clicks(metrics.new_counters(), times=4, window=0.0)
        metrics.reset_counters(c)
        self.assertEqual(metrics.total_clicks(c), 0)
        self.assertEqual(c["double"], 0)
        self.assertIsNone(c["wheel"])


class RisingEdgeTests(unittest.TestCase):
    def test_rising_edges(self):
        prev = {0x01: False, 0x02: True}
        curr = {0x01: True, 0x02: True}
        self.assertEqual(metrics.rising_edges(prev, curr), [0x01])

    def test_sustained_press_has_one_edge(self):
        prev = {0x01: True}
        curr = {0x01: True}
        self.assertEqual(metrics.rising_edges(prev, curr), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
