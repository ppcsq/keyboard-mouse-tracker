# -*- coding: utf-8 -*-
"""分桶图表报告测试（CR-005）。不碰真实输入，只读临时目录里的假 CSV。

覆盖：
    1. 桶号与标签互转（含 23:45 边界、非法输入）
    2. 横轴裁剪：只取 [首个有事件桶, 最后有事件桶]，空桶不参与
    3. 米/px 由日表反算；算不出时位移面退回 px
    4. 三分面各自柱数 == 各自非零桶数
    5. 分桶关（无 buckets 文件）时给提示块，不画空图
    6. 生成的 HTML 不含任何外链（离线）
"""

import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import report                                                                  # noqa: E402

KB_DAILY = """schema_version,date,press_total,first_key,last_key
1,2026-12-11,1200,09:02:11,21:51:03
"""
KB_BUCKETS = """schema_version,date,bucket_start,key_press
1,2026-12-11,09:00,400
1,2026-12-11,09:15,600
1,2026-12-11,21:45,200
"""
MS_DAILY = """schema_version,date,move_px,screen_m,hand_m,click_total,click_left,click_right,click_middle,click_x1,click_x2,first_move,last_move
1,2026-12-11,10000,2.5,0.6,30,20,10,0,0,0,09:02:11,21:51:03
"""
MS_BUCKETS = """schema_version,date,bucket_start,click_total,move_px
1,2026-12-11,09:00,10,4000
1,2026-12-11,10:00,20,6000
"""


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = self.td.name

    def tearDown(self):
        self.td.cleanup()

    def _write(self, name, text):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as fh:
            fh.write(text)

    def _full(self):
        self._write("keyboard_daily.csv", KB_DAILY)
        self._write("keyboard_buckets.csv", KB_BUCKETS)
        self._write("mouse_daily.csv", MS_DAILY)
        self._write("mouse_buckets.csv", MS_BUCKETS)

    # -- 标签 ------------------------------------------------------------
    def test_桶号与标签互转(self):
        self.assertEqual(report.index_to_label(0), "00:00")
        self.assertEqual(report.index_to_label(95), "23:45")
        self.assertEqual(report.label_to_index("09:15"), 37)
        self.assertEqual(report.label_to_index("23:45"), 95)

    def test_非法标签返回None(self):
        for bad in ("", "abc", "25:00", None, "9"):
            self.assertIsNone(report.label_to_index(bad), bad)

    # -- 读取与裁剪 ------------------------------------------------------
    def test_读取只取指定日期(self):
        self._full()
        self._write("keyboard_buckets.csv", KB_BUCKETS + "1,2026-12-10,09:00,999\n")
        day = report.load_day(self.dir, "2026-12-11")
        self.assertEqual(sum(day["keyboard"]["buckets"].values()), 1200)
        self.assertNotIn(999, day["keyboard"]["buckets"].values())

    def test_横轴基准窗口是8点到16点(self):
        """事件全落在 08:00–16:00 内时，横轴恰为 32 个桶，不随事件多少收缩。"""
        self._write("keyboard_buckets.csv",
                    "schema_version,date,bucket_start,key_press\n"
                    "1,2026-12-11,09:00,400\n1,2026-12-11,14:30,300\n")
        day = report.load_day(self.dir, "2026-12-11")
        self.assertEqual(report.trim_range(day), (32, 63))     # 08:00 – 15:45
        self.assertEqual(report.WORK_BUCKETS, 32)

    def test_横轴超出基准时向两侧扩展(self):
        self._full()                                            # 09:00 与 21:45
        day = report.load_day(self.dir, "2026-12-11")
        self.assertEqual(report.trim_range(day), (32, 87))      # 仍从 08:00 起，右端扩到 21:45

    def test_横轴早于8点时左端扩展(self):
        self._write("keyboard_buckets.csv",
                    "schema_version,date,bucket_start,key_press\n"
                    "1,2026-12-11,06:30,50\n")
        day = report.load_day(self.dir, "2026-12-11")
        self.assertEqual(report.trim_range(day), (26, 63))      # 06:30 – 15:45

    def test_横轴凌晨事件仍在窗口内(self):
        """事件全在基准之外时，窗口必须跨过基准把事件包进来，不能裁掉。"""
        self._write("keyboard_buckets.csv",
                    "schema_version,date,bucket_start,key_press\n"
                    "1,2026-12-11,02:00,50\n1,2026-12-11,02:30,20\n")
        day = report.load_day(self.dir, "2026-12-11")
        first, last = report.trim_range(day)
        self.assertLessEqual(first, 8)                          # 02:00 的桶号
        self.assertEqual(last, 63)
        self.assertIn(8, range(first, last + 1))

    def test_无分桶时裁剪为空(self):
        self._write("keyboard_daily.csv", KB_DAILY)
        day = report.load_day(self.dir, "2026-12-11")
        self.assertIsNone(report.trim_range(day))

    def test_米每像素由日表反算(self):
        self._full()
        day = report.load_day(self.dir, "2026-12-11")
        self.assertAlmostEqual(day["m_per_px"], 2.5 / 10000, places=12)
        self.assertAlmostEqual(report.move_meters(day, 4000), 1.0, places=9)

    def test_日表缺失时用分桶求和兜底(self):
        self._write("keyboard_buckets.csv", KB_BUCKETS)
        day = report.load_day(self.dir, "2026-12-11")
        self.assertEqual(day["keyboard"]["press_total"], 1200)

    # -- 绘图 ------------------------------------------------------------
    def test_三个面各自柱数等于非零桶数(self):
        self._full()
        svg = report.build_chart_svg(report.load_day(self.dir, "2026-12-11"))
        self.assertEqual(len(re.findall(r'fill="var\(--s1\)"', svg)), 3)
        self.assertEqual(len(re.findall(r'fill="var\(--s2\)"', svg)), 2)
        self.assertEqual(len(re.findall(r'fill="var\(--s6\)"', svg)), 2)

    def test_每根柱带悬停提示(self):
        self._full()
        svg = report.build_chart_svg(report.load_day(self.dir, "2026-12-11"))
        self.assertIn("<title>09:00–09:15 · 400 次</title>", svg)

    def test_位移面无比例时退回px(self):
        self._write("mouse_buckets.csv", MS_BUCKETS)
        svg = report.build_chart_svg(report.load_day(self.dir, "2026-12-11"))
        self.assertIn("鼠标 · 位移（px）", svg)

    def test_分桶关时给提示不画图(self):
        self._write("keyboard_daily.csv", KB_DAILY)
        svg = report.build_chart_svg(report.load_day(self.dir, "2026-12-11"))
        self.assertNotIn("<svg", svg)
        self.assertIn("bucket_enabled", svg)

    def test_某一面无事件时标注无事件(self):
        self._write("keyboard_buckets.csv", KB_BUCKETS)
        svg = report.build_chart_svg(report.load_day(self.dir, "2026-12-11"))
        self.assertEqual(svg.count("无事件"), 2)

    # -- HTML ------------------------------------------------------------
    def test_报告离线无外链(self):
        """不引 CDN、不写脚本、不加载任何外部资源。

        注意 xmlns="http://www.w3.org/2000/svg" 是命名空间标识，不是网络请求，
        所以只检查真正会发请求的写法。
        """
        self._full()
        html = report.render_html(report.load_day(self.dir, "2026-12-11"))
        for pattern in ("<script", "@import", "src=\"http", "href=\"http", "url(http"):
            self.assertNotIn(pattern, html, pattern)

    def test_写报告返回路径且可复读(self):
        self._full()
        path = report.write_report(self.dir, "2026-12-11", os.path.join(self.dir, "out"))
        self.assertTrue(os.path.isfile(path))
        with open(path, "r", encoding="utf-8") as fh:
            self.assertIn("输入行为", fh.read())

    def test_无数据日不崩(self):
        path = report.write_report(self.dir, "2026-12-11", os.path.join(self.dir, "out"))
        self.assertTrue(os.path.isfile(path))


if __name__ == "__main__":
    unittest.main()
