# -*- coding: utf-8 -*-
"""C 模块离线测试：纯计算 + 存储（对应 docs/12-keyboard.md §7 修订表）。

运行:
    python src/modules/keyboard/tests/test_metrics.py

不装钩子、不轮询真实键盘、不 sleep。

只守会悄悄坏掉的东西：键名映射与唯一性、类别派生一致性、桶号与累加、
逐键相加（重启不翻倍）、列契约、零桶不落盘、坏文件容忍、隐私不落 VK。
配置项集合、排序、单键计数这类一眼可见的不测。
"""

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime

_MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

import metrics  # noqa: E402
import store    # noqa: E402


class KeyNameTests(unittest.TestCase):
    def test_vk_to_name(self):
        self.assertEqual(metrics.key_name(0x41), "A")
        self.assertEqual(metrics.key_name(0x31), "1")
        self.assertEqual(metrics.key_name(0x70), "F1")
        self.assertEqual(metrics.key_name(0x60), "Num0")
        self.assertEqual(metrics.key_name(0x20), "Space")
        self.assertIsNone(metrics.key_name(0xFE), "未收录的 VK 必须返回 None")

    def test_watched_vks_is_116(self):
        vks = metrics.watched_vks()
        self.assertEqual(len(vks), 116, "白名单应为 116 个 VK")
        self.assertEqual(len(vks), len(set(vks)))
        self.assertNotIn(0xFE, vks)
        self.assertIn(0x5D, vks, "Menu 是真实按键，不得为凑数裁掉")
        for vk in (0x10, 0x11, 0x12):
            self.assertNotIn(vk, vks, "通用修饰键与左右专用键双计，必须移出白名单")
            self.assertIsNone(metrics.key_name(vk), "通用修饰键不得再有键名")
        for vk in (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
            self.assertIn(vk, vks, "左右专用修饰键必须保留")
        # 小键盘运算符：原先 name 只取 range(0x60, 0x6A)（正好停在 Num9），
        # 五个运算符被截掉，图上只能画虚线框。它们不是采不到。
        for vk in (0x6A, 0x6B, 0x6D, 0x6E, 0x6F):
            self.assertIn(vk, vks, "小键盘运算符必须采集")
        self.assertNotIn(0x6C, vks, "VK_SEPARATOR 在 104 布局上没有对应键")

    def test_小键盘键名不与主键区重名(self):
        """0x6D/0x6E/0x6F 与主键区 0xBD/0xBE/0xBF 是同一个符号。

        若都叫 "-" / "." / "/"，两个 VK 会合并成一行：图上看着正常，
        次数却是两键之和。必须加 Num 前缀。
        """
        pairs = [(0x6A, "Num*"), (0x6B, "Num+"), (0x6D, "Num-"),
                 (0x6E, "Num."), (0x6F, "Num/")]
        for vk, expected in pairs:
            self.assertEqual(metrics.key_name(vk), expected)
            self.assertEqual(metrics.category_of(expected), "numpad")
        self.assertEqual(metrics.key_name(0x6F), "Num/",
                         "0x6F 落在 F 区（0x70 起算）之外，不得变成 F0")
        for main_vk, num_vk in ((0xBD, 0x6D), (0xBE, 0x6E), (0xBF, 0x6F)):
            self.assertNotEqual(metrics.key_name(main_vk), metrics.key_name(num_vk))
        self.assertEqual(metrics.category_of(metrics.key_name(0x90)), "system",
                         "NumLock 的键名就是 Num，不能因为前缀相同被归进 numpad")

    def test_key_names_are_unique(self):
        """116 个 VK 必须产生同样多的键名，否则两键次数会被合并。"""
        vks = metrics.watched_vks()
        names = [metrics.key_name(vk) for vk in vks]
        self.assertNotIn(None, names, "白名单里的 VK 都必须有键名")
        self.assertEqual(len(set(names)), len(vks),
                         "存在重名键：%s" % [n for n in set(names) if names.count(n) > 1])


class CategoryTests(unittest.TestCase):
    def test_category_of_names(self):
        cases = {"A": "alpha", "1": "digit", "F1": "function", "Shift": "modifier",
                 "Left": "navigation", "Space": "punct", "Num0": "numpad",
                 "Caps": "system", "OEM_8": "punct", "Menu": "navigation",
                 "Weird": "other"}
        for key, expected in cases.items():
            self.assertEqual(metrics.category_of(key), expected, key)

    def test_category_of_all_watched_names(self):
        """白名单里每个键名都必须能归入 9 类之一，不允许掉进 other。"""
        for vk in metrics.watched_vks():
            name = metrics.key_name(vk)
            self.assertIsNotNone(name, "0x%02X 有白名单但无键名" % vk)
            self.assertIn(metrics.category_of(name), metrics.CATEGORIES)


class CounterTests(unittest.TestCase):
    def test_derived_consistency(self):
        """派生一致性：九类之和必须等于 press_total，否则报表数字对不上。"""
        c = metrics.new_counters()
        for i in range(100):
            metrics.apply_press(c, 0x41, ts=float(i))
        totals = metrics.derived_totals(c["key_counts"])
        self.assertEqual(totals["press_total"], 100)
        self.assertEqual(totals["alpha"], 100)
        self.assertEqual(sum(totals[name] for name in metrics.CATEGORIES), 100)

    def test_counters_have_no_redundant_fields(self):
        c = metrics.new_counters()
        self.assertEqual(set(c), {"key_counts"})
        metrics.apply_press(c, 0x41, ts=0.0)
        self.assertEqual(set(c), {"key_counts"},
                         "不得出现 press_total、类别、活跃时长或峰值字段")

    def test_merge_key_counts_adds_per_key(self):
        base = {"A": 3, "Space": 2}
        metrics.merge_key_counts(base, {"A": 4, "B": 1})
        self.assertEqual(base, {"A": 7, "Space": 2, "B": 1}, "必须逐键相加而不是覆盖")

    def test_payload_roundtrip(self):
        c = metrics.new_counters()
        metrics.apply_press(c, 0x31, ts=0.0)
        metrics.apply_press(c, 0x31, ts=5.0)
        payload = metrics.counters_to_payload(c)
        self.assertEqual(set(payload), {"key_counts"})

        restored = metrics.counters_from_payload(payload)
        self.assertEqual(restored["key_counts"], {"1": 2})


class BucketTests(unittest.TestCase):
    """桶号与标签。"""

    def test_bucket_of(self):
        self.assertEqual(metrics.bucket_of(datetime(2026, 12, 10, 0, 0)), 0)
        self.assertEqual(metrics.bucket_of(datetime(2026, 12, 10, 9, 14)), 36)
        self.assertEqual(metrics.bucket_of(datetime(2026, 12, 10, 9, 15)), 37)
        self.assertEqual(metrics.bucket_of(datetime(2026, 12, 10, 23, 59, 59)), 95)

    def test_bump_bucket_accumulates(self):
        buckets = {}
        dt = datetime(2026, 12, 10, 9, 5)
        self.assertEqual(metrics.bump_bucket(buckets, dt), 36)
        metrics.bump_bucket(buckets, dt, 4)
        self.assertEqual(buckets, {36: 5})
        self.assertEqual(set(buckets), {36}, "不同桶不得混算")


class RisingEdgeTests(unittest.TestCase):
    def test_twenty_frames_one_press(self):
        prev = {0x41: False}
        emitted = []
        for _ in range(20):
            curr = {0x41: True}
            emitted.extend(metrics.rising_edges(prev, curr))
            prev = curr
        self.assertEqual(emitted, [0x41])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="kbtest_")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_keys_upsert_replaces_day_block(self):
        """整日块覆盖：同日重写必须整段替换，不能留下旧的键行。"""
        path = store.keys_path(self.dir)
        store.upsert_keys(path, "2026-12-10", {"A": 3, "B": 1})
        store.upsert_keys(path, "2026-12-10", {"A": 9})
        self.assertEqual(store.keys_of_date(path, "2026-12-10"), {"A": 9})

    def test_daily_header_is_five_columns(self):
        path = store.daily_path(self.dir)
        c = metrics.new_counters()
        metrics.apply_press(c, 0x41, ts=0.0)
        store.upsert_daily(path, store.build_daily_row(c, "2026-12-10", None, None))
        with open(path, encoding="utf-8-sig") as fh:
            header = fh.readline().strip()
        self.assertEqual(header, "schema_version,date,press_total,first_key,last_key")
        for banned in ("alpha", "punct", "keys", "count"):
            self.assertNotIn(banned, header)

    def test_daily_press_total_derived_from_key_counts(self):
        c = metrics.new_counters()
        for vk in (0x41, 0x41, 0x31):
            metrics.apply_press(c, vk, ts=0.0)
        row = store.build_daily_row(c, "2026-12-10", None, None)
        self.assertEqual(row["press_total"], 3, "press_total 必须等于 key_counts 之和")

    def test_buckets_header_and_zero_filter(self):
        path = store.buckets_path(self.dir)
        store.upsert_buckets(path, "2026-12-10", {"09:00": 5, "09:15": 0, "09:30": -1})
        with open(path, encoding="utf-8-sig") as fh:
            header = fh.readline().strip()
        self.assertEqual(header, "schema_version,date,bucket_start,key_press")
        rows = store.read_buckets(path)
        self.assertEqual([(r["bucket_start"], int(r["key_press"])) for r in rows],
                         [("09:00", 5)], "零与负数桶不得落盘")

    def test_broken_files_tolerated(self):
        keys = store.keys_path(self.dir)
        with open(keys, "w", encoding="utf-8") as fh:
            fh.write("junk\n1,2")
        self.assertIsInstance(store.read_keys(keys), list)
        state = store.state_path(self.dir)
        with open(state, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        self.assertIsNone(store.load_state(state))


class PrivacyTests(unittest.TestCase):
    """VK 数值不落盘：两个文件的 key 列只允许出现键名。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="kbtest_")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_no_vk_numbers_in_files(self):
        c = metrics.new_counters()
        for i in range(1000):
            metrics.apply_press(c, 0x41 + (i % 26), ts=float(i) * 0.1)
            metrics.apply_press(c, 0x30 + (i % 10), ts=float(i) * 0.1 + 0.01)

        store.upsert_keys(store.keys_path(self.dir), "2026-12-10", c["key_counts"])
        store.upsert_daily(store.daily_path(self.dir),
                           store.build_daily_row(c, "2026-12-10", None, None))

        rows = store.read_keys(store.keys_path(self.dir))
        self.assertTrue(rows)
        for row in rows:
            self.assertFalse(re.fullmatch(r"\d{2,3}", row["key"]),
                             "键名列出现 VK 数值: %s" % row["key"])
            self.assertIn(metrics.category_of(row["key"]), metrics.CATEGORIES,
                          "键名必须是可归类的名字: %s" % row["key"])

        # 表头只允许出现约定字段，不允许出现 vk 之类列
        headers = []
        for path in (store.keys_path(self.dir), store.daily_path(self.dir)):
            with open(path, encoding="utf-8-sig") as fh:
                headers.extend(fh.readline().strip().split(","))
        self.assertNotIn("vk", headers)
        self.assertNotIn("vk_code", headers)

    def test_json_payload_has_no_vk(self):
        """payload 里只许有键名：键集固定且逐个不是 VK 数值。"""
        c = metrics.new_counters()
        for vk in (0x41, 0x30, 0x70, 0x60, 0x20, 0xA0):
            metrics.apply_press(c, vk, ts=0.0)
        payload = metrics.counters_to_payload(c)
        self.assertEqual(set(payload["key_counts"]),
                         {"A", "0", "F1", "Num0", "Space", "LShift"})
        for key in payload["key_counts"]:
            self.assertFalse(re.fullmatch(r"\d{2,3}", key), "键名不得是 VK 数值: %s" % key)
        self.assertNotIn("vk", json.dumps(payload, ensure_ascii=False).lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
