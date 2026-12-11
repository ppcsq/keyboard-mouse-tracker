# -*- coding: utf-8 -*-
"""分桶图表报告测试。不碰真实输入，只读临时目录里的假 CSV。

只守会悄悄坏掉的东西：
    1. 桶号与标签互转（23:45 边界）
    2. 读取只取指定日期，跨日不串
    3. 横轴：08:00–18:00 基准、超出向两侧扩展、两端对齐整点、凌晨事件不被裁掉
    4. 米/px 由日表反算；日表缺失时用分桶求和兜底
    5. 分桶关时给提示块，不画空图
    6. 生成的 HTML 不含任何外链（离线红线）
    7. 无数据日不崩

排版细节（标题文字、悬停提示、单位写法、柱数）不写断言：改一版打开
浏览器 0.5 秒就能看见，锁死字符串只会让每次微调都变红。
"""

import os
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
MS_DAILY = """schema_version,date,move_px,screen_m,click_total,click_left,click_right,click_middle,click_x1,click_x2,first_move,last_move
1,2026-12-11,10000,2.5,30,20,10,0,0,0,09:02:11,21:51:03
"""
MS_BUCKETS = """schema_version,date,bucket_start,click_total,move_px
1,2026-12-11,09:00,10,4000
1,2026-12-11,10:00,20,6000
"""
KB_KEYS = """schema_version,date,key,count
1,2026-12-11,A,120
1,2026-12-11,Space,300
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
        self.assertIsNone(report.label_to_index("abc"))

    # -- 读取与裁剪 ------------------------------------------------------
    def test_读取只取指定日期(self):
        self._full()
        self._write("keyboard_buckets.csv", KB_BUCKETS + "1,2026-12-10,09:00,999\n")
        day = report.load_day(self.dir, "2026-12-11")
        self.assertEqual(sum(day["keyboard"]["buckets"].values()), 1200)
        self.assertNotIn(999, day["keyboard"]["buckets"].values())

    def test_横轴基准窗口是8点到18点(self):
        """事件全落在 08:00–18:00 内时，横轴恰为 40 个桶，不随事件多少收缩。"""
        self._write("keyboard_buckets.csv",
                    "schema_version,date,bucket_start,key_press\n"
                    "1,2026-12-11,09:00,400\n1,2026-12-11,14:30,300\n")
        day = report.load_day(self.dir, "2026-12-11")
        self.assertEqual(report.trim_range(day), (32, 71))     # 08:00 – 18:00
        self.assertEqual(report.WORK_BUCKETS, 40)
        self.assertEqual(report.window_labels((32, 71)), ("08:00", "18:00"))

    def test_横轴超出基准时向两侧扩展(self):
        self._full()                                            # 09:00 与 21:45
        day = report.load_day(self.dir, "2026-12-11")
        self.assertEqual(report.trim_range(day), (32, 87))      # 08:00 – 22:00
        self.assertEqual(report.window_labels((32, 87)), ("08:00", "22:00"))

    def test_横轴两端都落在整点(self):
        """不变量：first 与 last+1 都是 4 的倍数，否则刻度标签会错位。"""
        for label in ("00:15", "02:00", "06:30", "09:00", "18:30", "23:45"):
            self._write("keyboard_buckets.csv",
                        "schema_version,date,bucket_start,key_press\n"
                        "1,2026-12-11,%s,10\n" % label)
            day = report.load_day(self.dir, "2026-12-11")
            first, last = report.trim_range(day)
            self.assertEqual(first % 4, 0, label)
            self.assertEqual((last + 1) % 4, 0, label)

    def test_横轴凌晨事件仍在窗口内(self):
        """事件全在基准之外时，窗口必须跨过基准把事件包进来，不能裁掉。"""
        self._write("keyboard_buckets.csv",
                    "schema_version,date,bucket_start,key_press\n"
                    "1,2026-12-11,02:00,50\n1,2026-12-11,02:30,20\n")
        day = report.load_day(self.dir, "2026-12-11")
        first, last = report.trim_range(day)
        self.assertEqual((first, last), (8, 71))                # 02:00 – 18:00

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
    def test_无分桶时给提示不画图(self):
        self._write("keyboard_daily.csv", KB_DAILY)
        svg = report.build_chart_svg(report.load_day(self.dir, "2026-12-11"))
        self.assertNotIn("<svg", svg)
        self.assertIn("该日没有分桶数据", svg)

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

    def test_无数据日不崩(self):
        path = report.write_report(self.dir, "2026-12-11", os.path.join(self.dir, "out"))
        self.assertTrue(os.path.isfile(path))

    def test_主题切换是纯CSS(self):
        """浅/深两档靠 radio + 兄弟选择器，不得引入 <script>。"""
        self._full()
        html = report.render_html(report.load_day(self.dir, "2026-12-11"))
        self.assertNotIn("<script", html)
        self.assertIn('type="radio"', html)
        self.assertIn("#th-light:checked ~ .wrap{", html)
        self.assertIn("#th-dark:checked ~ .wrap{", html)

    def test_主题开关必须是wrap的前置兄弟(self):
        """radio 一旦被挪进 .wrap 内部，兄弟选择器选不中，切换会静默失效。

        这类失效在页面上完全看不出来（点了没反应，控制台也不报错），只能靠结构断言。
        """
        self._full()
        html = report.render_html(report.load_day(self.dir, "2026-12-11"))
        self.assertLess(html.index('id="th-light"'), html.index('class="wrap"'))
        self.assertLess(html.index('id="th-dark"'), html.index('class="wrap"'))
        # 两个 radio 与 .wrap 之间不能闭合 body
        self.assertNotIn("</body>", html[:html.index('class="wrap"')])


class KeyboardTests(unittest.TestCase):
    """键位热力图：布局表的自洽性 + 数据与布局的对应关系。

    布局表是手写的 92 个坐标，错一个数字就是「那个键永远空白」或者
    「两个键叠在一起」——都是打开浏览器也看不出来的错，所以用结构化断言守。
    """

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.dir = self.td.name

    def tearDown(self):
        self.td.cleanup()

    def _write(self, name, text):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as fh:
            fh.write(text)

    def _quarters(self):
        """把每个键展开成 1/4 单位的方格：返回 {(qx, qy): 标签}。"""
        cells = {}
        for label, _name, x, y, w, h in report._KEY_CELLS:
            for qx in range(int(round(x * 4)), int(round((x + w) * 4))):
                for qy in range(int(round(y * 4)), int(round((y + h) * 4))):
                    cells.setdefault((qx, qy), []).append(label)
        return cells

    def test_键位不重叠(self):
        for (qx, qy), labels in self._quarters().items():
            self.assertEqual(len(labels), 1, "位置 (%.2fu, %.2fu) 被 %s 重叠"
                             % (qx / 4.0, qy / 4.0, labels))

    def test_主键区每行铺满15u(self):
        """主键区五行必须从 0 铺到 15u：有空洞说明某个键坐错了列。"""
        cells = {}
        for label, _name, x, y, w, h in report._KEY_CELLS:
            if x + w <= 15.0 and 1 <= y <= 5:
                for qx in range(int(round(x * 4)), int(round((x + w) * 4))):
                    cells[(qx, int(y))] = label
        for row in range(1, 6):
            for qx in range(60):                      # 15u = 60 个 1/4 格
                self.assertIn((qx, row), cells, "第 %d 行 x=%.2fu 是空的"
                              % (row, qx / 4.0))

    def test_布局内键名不重复(self):
        """同一键名出现两次，只会有一个格子拿到数，另一个永远空白。"""
        names = [name for _l, name, _x, _y, _w, _h in report._KEY_CELLS if name]
        self.assertEqual(len(names), len(set(names)))

    def test_功能行只有功能键(self):
        """y=0 只放 Esc / F1–F12 / PrtSc / Scroll / Pause。

        小键盘整块上移一行时，Num 与 `/ * -` 会跑到 y=0——图看着像对的，
        但 0 键会与 LShift 同高、右下角空出一块。这条守的就是这个。
        """
        labels = {label for label, _n, _x, y, _w, _h in report._KEY_CELLS if y == 0}
        expected = {"Esc", "PrtSc", "Scroll", "Pause"}
        expected |= {"F%d" % i for i in range(1, 13)}
        self.assertEqual(labels, expected)

    def test_功能行四组且右端对齐(self):
        """F1–F12 四个一组；F1 正对数字 2 的列；F12 右边缘落在 15u。

        15u 是主键区右边缘（Backspace 右侧）。这条守"功能行整体缩在中间"
        那类偏差——图的每一行对不齐时，缩略图上很难看出来。
        """
        fx = {label: (x, w) for label, _n, x, y, w, _h in report._KEY_CELLS
              if y == 0 and label.startswith("F")}
        self.assertEqual(len(fx), 12)
        self.assertEqual(fx["F1"][0], 2)                       # 正对数字 2
        self.assertEqual(fx["F12"][0] + fx["F12"][1], 15)      # 与主键区右边缘齐平
        for left, right in (("F1", "F2"), ("F2", "F3"), ("F3", "F4"),
                            ("F5", "F6"), ("F6", "F7"), ("F7", "F8"),
                            ("F9", "F10"), ("F10", "F11"), ("F11", "F12")):
            self.assertEqual(fx[right][0] - fx[left][0], 1,
                             "%s 与 %s 未紧邻" % (left, right))
        for left, right in (("F4", "F5"), ("F8", "F9")):
            gap = fx[right][0] - (fx[left][0] + fx[left][1])
            self.assertGreater(gap, 0.4, "%s 与 %s 之间应有组间距" % (left, right))

    def test_小键盘与主键区同高(self):
        """小键盘占 y=1..5：Num 行与数字行同高，0 与空格键同高。"""
        cells = [(y, h) for _l, _n, x, y, _w, h in report._KEY_CELLS if x >= 19]
        self.assertEqual(min(y for y, _h in cells), 1)
        self.assertEqual(max(y + h for y, h in cells), report.KB_ROWS)

    def test_逐键数据只取指定日期(self):
        self._write("keyboard_keys.csv",
                    "schema_version,date,key,count\n"
                    "1,2026-12-11,A,120\n1,2026-12-11,Space,300\n"
                    "1,2026-12-11,A,5\n1,2026-12-10,A,999\n")
        keys = report.load_day(self.dir, "2026-12-11")["keyboard"]["keys"]
        self.assertEqual(keys, {"A": 125, "Space": 300})   # 同日多行累加，跨日不串

    def test_布局外的键必须被列出来(self):
        """数据里有、104 布局上没有的键（如 OEM_8）不能静默丢。"""
        svg = report.build_keyboard_svg({"A": 10, "OEM_8": 3})
        self.assertIn("布局外", svg)
        self.assertIn("OEM_8 3", svg)

    def test_无逐键数据也画键盘(self):
        svg = report.build_keyboard_svg({})
        self.assertIn("<svg", svg)
        self.assertIn("未按", svg)
        self.assertNotIn("keyboard_keys.csv", svg)

    def test_色阶门槛递增(self):
        steps = report._kb_thresholds(1000)
        self.assertEqual(steps, sorted(set(steps)))
        self.assertTrue(all(step >= 2 for step in steps))
        self.assertEqual(report._kb_level(0, steps), 0)      # 0 次是「没按」，不占色阶
        self.assertEqual(report._kb_level(1000, steps), 3)   # 峰值落在最深一档
        self.assertLess(report._kb_level(1, steps),
                        report._kb_level(1000, steps))

    def test_分桶关不影响键位图(self):
        """键位图读 keyboard_keys.csv，与 bucket_enabled 无关。"""
        self._write("keyboard_daily.csv", KB_DAILY)
        self._write("keyboard_keys.csv", KB_KEYS)
        html = report.render_html(report.load_day(self.dir, "2026-12-11"))
        self.assertIn("键盘键位", html)
        self.assertIn("A · 120 次", html)                    # 悬停提示里有次数
        self.assertIn("该日没有分桶数据", html)                # 柱状图仍是提示块


if __name__ == "__main__":
    unittest.main()
