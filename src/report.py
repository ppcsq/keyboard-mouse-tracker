# -*- coding: utf-8 -*-
"""分桶图表报告。

职责：
    读 data/ 里已落盘的五个 CSV，生成一份**单文件 HTML**：15 分钟桶的三分面
    柱状图（键盘按键 / 鼠标点击 / 光标位移），以及下方的键盘键位热力图。

硬约束：
    - **不采集、不写 data/**，纯读。可以在托盘运行时同时跑。
    - **不联网**：不引 CDN、不写 <script>。图表是手写 SVG，悬停提示用 <title>。
    - **不 import 模块代码**：只按 CSV 列名读，模块改内部结构不影响本文件
      （列名变了会读不到，但不会崩）。
    - **不 import platform_win**：米数由日表的 screen_m / move_px 反算比例。
    - **正文只有日期与图**：口径说明、隐私声明、活跃时长卡片都撤掉，
      日报每天看，重复的话就是噪音。

口径：
    - 横轴基准窗口 08:00–18:00。实际首末事件超出时向两侧扩展，**始终包含基准窗口**
      ——这样同一天的图不会因为少一次点击就整体缩放，跨日比对也有共同刻度。
    - **横轴两端必须落在整点上**：起点向下取整到整点，终点向上取整到整点。
      例：末桶是 18:30 那一格（覆盖到 18:45）-> 轴画到 19:00，而不是 18:45。
    - 空桶不画 0 柱，留空白（未采集 ≠ 观测到 0）。
    - 分桶关时没有 *_buckets.csv，图表区显示提示，日汇总照常显示。
"""

import csv
import math
import os

BUCKET_MINUTES = 15
BUCKETS_PER_HOUR = 60 // BUCKET_MINUTES          # 4
BUCKETS_PER_DAY = 24 * 60 // BUCKET_MINUTES      # 96

# 横轴基准窗口：08:00–18:00（桶号 32..71，共 40 个桶）。
# 08:00 是上班时间，18:00 是下班时间——两者都是整点，且跨度足以覆盖 8 小时工作
# 加午休。窗口只保证"至少画到这里"，事件超出会扩展。
WORK_START_HOUR = 8
WORK_END_HOUR = 18
WORK_START_BUCKET = WORK_START_HOUR * 60 // BUCKET_MINUTES      # 32
WORK_END_BUCKET = WORK_END_HOUR * 60 // BUCKET_MINUTES - 1      # 71
WORK_BUCKETS = WORK_END_BUCKET - WORK_START_BUCKET + 1          # 40

KEYBOARD_DAILY = "keyboard_daily.csv"
KEYBOARD_BUCKETS = "keyboard_buckets.csv"
KEYBOARD_KEYS = "keyboard_keys.csv"
MOUSE_DAILY = "mouse_daily.csv"
MOUSE_BUCKETS = "mouse_buckets.csv"

# 输出文件名固定，每次覆盖。日报一天看一次，按日命名会让 reports/ 逐日膨胀，
# 且历史渲染结果本就可由 data/ 里的 CSV 重算，没有留档价值。
REPORT_NAME = "report.html"

# 三个面的配色（浅色 / 深色各一套；报告是独立文件，自带主题，不用宿主变量）
THEME_LIGHT = {
    "bg": "#ffffff", "fg": "#1a1c22", "muted": "#6b7280", "border": "#e5e7eb",
    # axis 比 border 重一档：轴线是读图定位用的，1.24:1 太淡（1.85:1）
    "axis": "#b8bfc9",
    "card": "#f6f7f9", "s1": "#3b82f6", "s2": "#14b8a6", "s6": "#f59e0b",
}
THEME_DARK = {
    "bg": "#16181d", "fg": "#e8eaed", "muted": "#9aa0aa", "border": "#2c3038",
    "axis": "#454d5a",
    "card": "#1e2128", "s1": "#60a5fa", "s2": "#2dd4bf", "s6": "#fbbf24",
}

W = 1560
LEFT = 62
RIGHT = 22
PLOT_W = W - LEFT - RIGHT
PANEL_H = 128
PANEL_GAP = 70      # 面板间距：要容下上一面的「0」与下一面的标题
TOP = 42          # 顶部留白要容下「标题 + 峰值刻度」两层，否则首面标题会被裁掉
XAXIS_H = 32          # 刻度线改向上后，下方只剩一行文字


# --------------------------------------------------------------------------
# 读取
# --------------------------------------------------------------------------
def _read_rows(path):
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    except (FileNotFoundError, OSError, csv.Error):
        return []


def _to_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_int(value, default=0):
    number = _to_float(value)
    return default if number is None else int(number)


def index_to_label(index):
    """桶号 -> "HH:MM"。"""
    minutes = index * BUCKET_MINUTES
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def label_to_index(label):
    """"HH:MM" -> 桶号。非法返回 None。"""
    try:
        hour, minute = str(label).split(":")[:2]
        index = (int(hour) * 60 + int(minute)) // BUCKET_MINUTES
    except (AttributeError, ValueError):
        return None
    return index if 0 <= index < BUCKETS_PER_DAY else None


def load_day(data_dir, date):
    """读该日全部分桶与日汇总。缺文件不报错，对应字段给空值。"""
    day = {
        "date": date,
        "keyboard": {"press_total": None, "first_key": None, "last_key": None,
                     "buckets": {}, "keys": {}},
        "mouse": {"click_total": None, "move_px": None, "screen_m": None,
                  "first_move": None, "last_move": None, "buckets": {}},
        "has_buckets": False,
        "m_per_px": None,
    }

    for row in _read_rows(os.path.join(data_dir, KEYBOARD_DAILY)):
        if row.get("date") != date:
            continue
        day["keyboard"]["press_total"] = _to_int(row.get("press_total"), None)
        day["keyboard"]["first_key"] = row.get("first_key") or None
        day["keyboard"]["last_key"] = row.get("last_key") or None

    for row in _read_rows(os.path.join(data_dir, KEYBOARD_BUCKETS)):
        if row.get("date") != date:
            continue
        index = label_to_index(row.get("bucket_start"))
        count = _to_int(row.get("key_press"))
        if index is not None and count > 0:
            day["keyboard"]["buckets"][index] = count

    # 逐键明细：键位热力图的唯一来源。同一键可能出现在多行（历史合并过），累加。
    for row in _read_rows(os.path.join(data_dir, KEYBOARD_KEYS)):
        if row.get("date") != date:
            continue
        name = (row.get("key") or "").strip()
        count = _to_int(row.get("count"))
        if name and count > 0:
            keys = day["keyboard"]["keys"]
            keys[name] = keys.get(name, 0) + count

    for row in _read_rows(os.path.join(data_dir, MOUSE_DAILY)):
        if row.get("date") != date:
            continue
        day["mouse"]["click_total"] = _to_int(row.get("click_total"), None)
        day["mouse"]["move_px"] = _to_float(row.get("move_px"))
        day["mouse"]["screen_m"] = _to_float(row.get("screen_m"))
        day["mouse"]["first_move"] = row.get("first_move") or None
        day["mouse"]["last_move"] = row.get("last_move") or None

    for row in _read_rows(os.path.join(data_dir, MOUSE_BUCKETS)):
        if row.get("date") != date:
            continue
        index = label_to_index(row.get("bucket_start"))
        if index is None:
            continue
        clicks = _to_int(row.get("click_total"))
        px = _to_float(row.get("move_px"), 0.0) or 0.0
        if clicks > 0 or px > 0.0:
            day["mouse"]["buckets"][index] = {"click": clicks, "px": px}

    day["has_buckets"] = bool(day["keyboard"]["buckets"] or day["mouse"]["buckets"])

    # 米/px 由日表反算，不依赖 platform_win；算不出时位移面退回 px
    total_px = day["mouse"]["move_px"]
    total_m = day["mouse"]["screen_m"]
    if total_px and total_m and total_px > 0:
        day["m_per_px"] = total_m / total_px

    # 日汇总缺失但分桶有值时，用分桶求和兜底（只是展示，不写回任何文件）
    if day["keyboard"]["press_total"] is None and day["keyboard"]["buckets"]:
        day["keyboard"]["press_total"] = sum(day["keyboard"]["buckets"].values())
    if day["mouse"]["click_total"] is None and day["mouse"]["buckets"]:
        day["mouse"]["click_total"] = sum(s["click"] for s in day["mouse"]["buckets"].values())
    return day


def minutes_label(minutes):
    """分钟数 -> "HH:MM"。24:00 保留为 "24:00"（轴右端可能就是它）。"""
    return "%02d:%02d" % divmod(int(minutes), 60)


def _floor_hour(bucket):
    """桶号 -> 它所在整点的桶号（向下取整）。例：26（06:30）-> 24（06:00）。"""
    return (bucket // BUCKETS_PER_HOUR) * BUCKETS_PER_HOUR


def _ceil_hour_end(bucket):
    """桶号 -> 覆盖它所需的整点边界桶号（不含，向上取整）。

    例：74（18:30，覆盖到 18:45）-> 76（19:00）；71（17:45，覆盖到 18:00）-> 72。
    """
    return ((bucket + BUCKETS_PER_HOUR) // BUCKETS_PER_HOUR) * BUCKETS_PER_HOUR


def trim_range(day):
    """横轴区间 [first, last]（桶号，两端都对齐到整点）。无事件返回 None。

    基准窗口 08:00–18:00，取 `min(基准起点, 首个事件所在整点)` 与
    `max(基准终点, 末个事件所需整点边界 - 1)`，因此：
        - 事件全在 08:00–18:00 内 -> 恰 40 个桶，图不随事件多少变形
        - 事件超出任一侧 -> 该侧扩到整点处，另一侧仍是基准边界
        - 事件完全落在基准之外（如凌晨）-> 窗口跨过基准，事件仍在图内
    不变量：`first % 4 == 0` 且 `(last + 1) % 4 == 0`，即轴两端都是整点。
    """
    indexes = set(day["keyboard"]["buckets"])
    indexes.update(i for i, slot in day["mouse"]["buckets"].items()
                   if slot["click"] > 0 or slot["px"] > 0.0)
    if not indexes:
        return None
    first = min(WORK_START_BUCKET, _floor_hour(min(indexes)))
    last = max(WORK_END_BUCKET, _ceil_hour_end(max(indexes)) - 1)
    return first, last


def window_labels(span):
    """区间 -> ("08:00", "18:00")：两端真实时刻（整点）。"""
    return minutes_label(span[0] * BUCKET_MINUTES), \
        minutes_label((span[1] + 1) * BUCKET_MINUTES)


def move_meters(day, px):
    """分桶位移 -> 米；比例未知时返回 None（调用方退回 px）。"""
    scale = day["m_per_px"]
    return None if scale is None else px * scale


# --------------------------------------------------------------------------
# 绘图
# --------------------------------------------------------------------------
def _nice_max(value):
    if not value or value <= 0:
        return 1.0
    exp = math.floor(math.log10(value))
    base = 10.0 ** exp
    for step in (1.0, 2.0, 2.5, 5.0, 10.0):
        if value <= step * base:
            return step * base
    return 10.0 * base


def _fmt_value(value, unit):
    if unit == "米":
        return "%.2f" % value
    return "{:,.0f}".format(value)


def _tick_hours(hours, max_labels=13):
    """横轴刻度（相对小时数，0..hours）。步长取 1 小时；超过 13 个刻度时取 2 小时。

    两端必须有标签：末个刻度不是 hours 时补一个，这样轴右端一定写着真实时刻。
    """
    step = 1 if hours + 1 <= max_labels else 2
    ticks = list(range(0, hours + 1, step))
    if ticks[-1] != hours:
        ticks.append(hours)
    return ticks


def _esc(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _meter_unit(day):
    """位移面的单位：能反算出米/px 就用米，否则退回 px。"""
    return "米" if day["m_per_px"] is not None else "px"


def _meter_total(day):
    return day["mouse"]["screen_m"] if _meter_unit(day) == "米" else day["mouse"]["move_px"]


def _value_text(value, unit):
    """带单位的值文本。None -> 「—」（未采集，不写 0）。"""
    if value is None:
        return "—"
    if unit == "米":
        return "%.1f 米" % float(value)
    if unit == "px":
        return "{:,.0f} px".format(float(value))
    if unit == "次":
        return "{:,.0f} 次".format(float(value))
    return "{:,.0f}".format(float(value))


def _title_total(value, unit):
    """拼进面板标题的日总量后缀。None -> 空串（未采集，标题只留面名）。"""
    return "" if value is None else " · " + _value_text(value, unit)


def _panels(day):
    """三个面的数据。返回 [(标题, 单位, 颜色键, {桶号: 值}), ...]。

    标题直接带日总量与单位（「键盘按键 · 12,830 次」）：总量与分布同一行读，
    不用在卡片和柱子之间来回对照。
    """
    keyboard = {i: v for i, v in day["keyboard"]["buckets"].items() if v > 0}
    clicks = {i: s["click"] for i, s in day["mouse"]["buckets"].items() if s["click"] > 0}
    meters = {}
    for i, slot in day["mouse"]["buckets"].items():
        if slot["px"] <= 0.0:
            continue
        value = move_meters(day, slot["px"])
        meters[i] = value if value is not None else slot["px"]
    unit = _meter_unit(day)
    return [
        ("键盘按键" + _title_total(day["keyboard"]["press_total"], "次"),
         "次", "s1", keyboard),
        ("鼠标点击" + _title_total(day["mouse"]["click_total"], "次"),
         "次", "s2", clicks),
        ("光标位移" + _title_total(_meter_total(day), unit),
         unit, "s6", meters),
    ]

def build_chart_svg(day):
    """三分面共享横轴柱状图。无分桶数据时返回提示块。"""
    span = trim_range(day)
    if span is None:
        return ('<div class="notice">该日没有分桶数据。'
                '分桶默认关闭，需要在 <code>config.json</code> 的 '
                '<code>global.bucket_enabled</code> 打开后重启才会记录。</div>')

    first, last = span
    count = last - first + 1
    panels = _panels(day)
    height = TOP + len(panels) * PANEL_H + (len(panels) - 1) * PANEL_GAP + XAXIS_H

    out = ['<svg class="kb" viewBox="0 0 %d %d" width="100%%" role="img" '
           'xmlns="http://www.w3.org/2000/svg">' % (W, height)]
    out.append('<title>%s 分桶图表</title>' % _esc(day["date"]))

    band = PLOT_W / float(count)
    bar_w = min(max(1.0, band * 0.78), 56.0)   # 上限防「只有 1 个桶」时画成一根巨柱
    inset = (band - bar_w) / 2.0

    for order, (title, unit, color, data) in enumerate(panels):
        top = TOP + order * (PANEL_H + PANEL_GAP)
        base = top + PANEL_H
        peak = _nice_max(max(data.values()) if data else 0.0)

        # 标题离面板再让开一点：峰值刻度就在顶线上，原来只差 4px
        out.append('<text x="%d" y="%d" class="pt" fill="var(--fg)">%s</text>'
                   % (LEFT, top - 22, _esc(title)))
        out.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--axis)" '
                   'stroke-width="1"/>' % (LEFT, base, W - RIGHT, base))
        # 刻度线按最小粒度画：每个 15 分钟桶边界一条，从基线向上探进绘图区。
        # 三个面板各画各的——它们共享同一条时间轴，只有最下面一面有刻度时，
        # 上面两面的柱子读不出落点。
        # 向上而非向下：刻度与柱身同侧，看着像尺子；也不贯成网格线，柱高本身
        # 已说明量级。落点是桶边界，正好在两根柱子的间隙正中（柱子两侧各留
        # 0.11 band），竖线不会压在柱身上。整点 7px、其余 4px，用长短分主次，
        # 不靠加粗——1px 的线再加粗就糊了。
        for index in range(count + 1):
            cx = LEFT + index * band
            length = 7 if index % BUCKETS_PER_HOUR == 0 else 4
            out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" '
                       'stroke="var(--axis)" stroke-width="1"/>'
                       % (cx, base, cx, base - length))
        out.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--axis)" '
                   'stroke-width="1" stroke-dasharray="3 3"/>'
                   % (LEFT, top, W - RIGHT, top))
        # 两个刻度都落在自己的线**上方**（baseline 而非居中）：
        # 居中对齐时半个字压在基线上，看着像贴着线、也离下一面标题更近
        out.append('<text x="%d" y="%d" class="ax" fill="var(--muted)" '
                   'text-anchor="end">0</text>' % (LEFT - 12, base - 5))
        out.append('<text x="%d" y="%d" class="ax" fill="var(--muted)" '
                   'text-anchor="end">%s</text>'
                   % (LEFT - 12, top - 5, _esc(_fmt_value(peak, unit))))

        if not data:
            out.append('<text x="%d" y="%d" class="empty" fill="var(--muted)" '
                       'dominant-baseline="central">无事件</text>'
                       % (LEFT + 8, top + PANEL_H / 2.0))
            continue

        for index in sorted(data):
            value = data[index]
            bar_h = PANEL_H * (value / peak)
            x = LEFT + (index - first) * band + inset
            y = base - bar_h
            end_minutes = min((index + 1) * BUCKET_MINUTES, 24 * 60)
            tip = "%s–%02d:%02d · %s %s" % (
                index_to_label(index), end_minutes // 60, end_minutes % 60,
                _fmt_value(value, unit), unit)
            out.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" '
                       'fill="var(--%s)"><title>%s</title></rect>'
                       % (x, y, bar_w, bar_h, color, _esc(tip)))

    axis_y = TOP + len(panels) * PANEL_H + (len(panels) - 1) * PANEL_GAP
    # 刻度画在整点的桶边界上（不是桶中心），两端正好是轴的左右边缘
    hours = count // BUCKETS_PER_HOUR
    base_hour = first * BUCKET_MINUTES // 60
    for offset in _tick_hours(hours):
        cx = LEFT + offset * BUCKETS_PER_HOUR * band
        out.append('<text x="%.1f" y="%d" class="ax" fill="var(--muted)" '
                   'text-anchor="middle">%s</text>'
                   % (cx, axis_y + 18, minutes_label((base_hour + offset) * 60)))
    out.append('</svg>')
    return "".join(out)


# --------------------------------------------------------------------------
# 键盘键位热力图（104 键 ANSI 布局）
# --------------------------------------------------------------------------
# 每格：(标签, 数据键名, x, y, w, h)。单位是 1u（一个标准键宽），y 从 0 起。
# 数据键名为 None 表示该物理键**采不到**：画虚框并说明原因，不按 0 处理。
# 「采不到」与「没按」必须看得出来，否则你会以为那天没碰过小键盘。
KB_UNITS = 23          # 主键区 15u + 间隔 0.5 + 导航 3u + 间隔 0.5 + 小键盘 4u
KB_ROWS = 6            # 功能行 + 5 行主键区
KB_PAD = 2             # 键位图铺满整张画布，只留 2px；不迁就柱状图的左留白
KB_OPACITY = (0.15, 0.32, 0.52, 0.75)

_KEY_CELLS = (
    # -- 功能行（y=0）：Esc + F1–F12 按 4 个一组，组间空 0.5u。
    # F1 起于 2u、正对数字「2」的列；F12 右边缘落在 15u，与主键区右边缘
    # （Backspace 右侧）对齐——两点都是真键盘的样子。
    ("Esc", "Esc", 0, 0, 1, 1),
    ("F1", "F1", 2, 0, 1, 1), ("F2", "F2", 3, 0, 1, 1),
    ("F3", "F3", 4, 0, 1, 1), ("F4", "F4", 5, 0, 1, 1),
    ("F5", "F5", 6.5, 0, 1, 1), ("F6", "F6", 7.5, 0, 1, 1),
    ("F7", "F7", 8.5, 0, 1, 1), ("F8", "F8", 9.5, 0, 1, 1),
    ("F9", "F9", 11, 0, 1, 1), ("F10", "F10", 12, 0, 1, 1),
    ("F11", "F11", 13, 0, 1, 1), ("F12", "F12", 14, 0, 1, 1),
    ("PrtSc", "PrtSc", 15.5, 0, 1, 1), ("Scroll", "Scroll", 16.5, 0, 1, 1),
    ("Pause", "Pause", 17.5, 0, 1, 1),
    # -- 数字行（y=1）--
    ("`", "`", 0, 1, 1, 1),
    ("1", "1", 1, 1, 1, 1), ("2", "2", 2, 1, 1, 1), ("3", "3", 3, 1, 1, 1),
    ("4", "4", 4, 1, 1, 1), ("5", "5", 5, 1, 1, 1), ("6", "6", 6, 1, 1, 1),
    ("7", "7", 7, 1, 1, 1), ("8", "8", 8, 1, 1, 1), ("9", "9", 9, 1, 1, 1),
    ("0", "0", 10, 1, 1, 1), ("-", "-", 11, 1, 1, 1), ("=", "=", 12, 1, 1, 1),
    ("Backspace", "Backspace", 13, 1, 2, 1),
    # -- 上排（y=2）--
    ("Tab", "Tab", 0, 2, 1.5, 1),
    ("Q", "Q", 1.5, 2, 1, 1), ("W", "W", 2.5, 2, 1, 1), ("E", "E", 3.5, 2, 1, 1),
    ("R", "R", 4.5, 2, 1, 1), ("T", "T", 5.5, 2, 1, 1), ("Y", "Y", 6.5, 2, 1, 1),
    ("U", "U", 7.5, 2, 1, 1), ("I", "I", 8.5, 2, 1, 1), ("O", "O", 9.5, 2, 1, 1),
    ("P", "P", 10.5, 2, 1, 1), ("[", "[", 11.5, 2, 1, 1), ("]", "]", 12.5, 2, 1, 1),
    ("\\", "\\", 13.5, 2, 1.5, 1),
    # -- 中排（y=3）--
    ("Caps", "Caps", 0, 3, 1.75, 1),
    ("A", "A", 1.75, 3, 1, 1), ("S", "S", 2.75, 3, 1, 1), ("D", "D", 3.75, 3, 1, 1),
    ("F", "F", 4.75, 3, 1, 1), ("G", "G", 5.75, 3, 1, 1), ("H", "H", 6.75, 3, 1, 1),
    ("J", "J", 7.75, 3, 1, 1), ("K", "K", 8.75, 3, 1, 1), ("L", "L", 9.75, 3, 1, 1),
    (";", ";", 10.75, 3, 1, 1), ("'", "'", 11.75, 3, 1, 1),
    ("Enter", "Enter", 12.75, 3, 2.25, 1),
    # -- 下排（y=4）--
    ("LShift", "LShift", 0, 4, 2.25, 1),
    ("Z", "Z", 2.25, 4, 1, 1), ("X", "X", 3.25, 4, 1, 1), ("C", "C", 4.25, 4, 1, 1),
    ("V", "V", 5.25, 4, 1, 1), ("B", "B", 6.25, 4, 1, 1), ("N", "N", 7.25, 4, 1, 1),
    ("M", "M", 8.25, 4, 1, 1), (",", ",", 9.25, 4, 1, 1), (".", ".", 10.25, 4, 1, 1),
    ("/", "/", 11.25, 4, 1, 1),
    ("RShift", "RShift", 12.25, 4, 2.75, 1),
    # -- 底排（y=5）--
    ("LCtrl", "LCtrl", 0, 5, 1.25, 1), ("LWin", "LWin", 1.25, 5, 1.25, 1),
    ("LAlt", "LAlt", 2.5, 5, 1.25, 1), ("Space", "Space", 3.75, 5, 6.25, 1),
    ("RAlt", "RAlt", 10, 5, 1.25, 1), ("RWin", "RWin", 11.25, 5, 1.25, 1),
    ("Menu", "Menu", 12.5, 5, 1.25, 1), ("RCtrl", "RCtrl", 13.75, 5, 1.25, 1),
    # -- 导航簇 --
    ("Ins", "Ins", 15.5, 1, 1, 1), ("Home", "Home", 16.5, 1, 1, 1),
    ("PgUp", "PgUp", 17.5, 1, 1, 1),
    ("Del", "Del", 15.5, 2, 1, 1), ("End", "End", 16.5, 2, 1, 1),
    ("PgDn", "PgDn", 17.5, 2, 1, 1),
    ("↑", "Up", 16.5, 4, 1, 1),
    ("←", "Left", 15.5, 5, 1, 1), ("↓", "Down", 16.5, 5, 1, 1),
    ("→", "Right", 17.5, 5, 1, 1),
    # -- 小键盘（x=19，占 y=1..5，与主键区五行等高）。--
    # 注意：小键盘的 Num 行与「数字行」同高（y=1），不是与功能行同高。
    # 只剩 Enter 采不到：与主 Enter 共用 VK 0x0D，系统层面分不出是哪个。
    ("Num", "Num", 19, 1, 1, 1), ("/", "Num/", 20, 1, 1, 1),
    ("*", "Num*", 21, 1, 1, 1), ("-", "Num-", 22, 1, 1, 1),
    ("7", "Num7", 19, 2, 1, 1), ("8", "Num8", 20, 2, 1, 1),
    ("9", "Num9", 21, 2, 1, 1), ("+", "Num+", 22, 2, 1, 2),
    ("4", "Num4", 19, 3, 1, 1), ("5", "Num5", 20, 3, 1, 1),
    ("6", "Num6", 21, 3, 1, 1),
    ("1", "Num1", 19, 4, 1, 1), ("2", "Num2", 20, 4, 1, 1),
    ("3", "Num3", 21, 4, 1, 1), ("Enter", None, 22, 4, 1, 2),
    ("0", "Num0", 19, 5, 2, 1), (".", "Num.", 21, 5, 1, 1),
)

# 采不到的格子的说明（按 标签+x+y 定位，因为同名的 "/" 与 "." 各出现两次）
_KB_NOTES = {
    ("Enter", 22, 4): "小键盘 Enter：与主 Enter 共用 VK 0x0D，系统层面无法区分",
}

# 布局里出现过的键名集合：用于找出「数据里有、布局上没有」的键
_KB_NAMES = frozenset(name for _, name, _, _, _, _ in _KEY_CELLS if name)


def _kb_thresholds(peak):
    """色阶分界：按当日峰值的 5% / 20% / 50% 取整，去掉过小与重复的值。

    用相对峰值而不是固定次数：每天按键量差一个量级，固定阈值会让低强度日
    整片发灰、高强度日整片发红。图例把实际区间写出来，补偿这种相对性。
    """
    if peak <= 0:
        return []
    steps = []
    for ratio in (0.05, 0.20, 0.50):
        step = int(math.ceil(peak * ratio))
        if step >= 2 and (not steps or step > steps[-1]):
            steps.append(step)
    return steps


def _kb_ranges(steps):
    """分界值 -> 图例区间 [(下界, 上界或 None)]，从 1 覆盖到无穷。"""
    out, low = [], 1
    for step in steps:
        out.append((low, step - 1))
        low = step
    out.append((low, None))
    return out


def _kb_level(count, steps):
    """次数 -> 档位下标（0 是「没按」，1 起是四档色阶）。"""
    level = 0
    for step in steps:
        if count >= step:
            level += 1
    return min(level, len(KB_OPACITY) - 1)


def _kb_range_label(low, high):
    if high is None:
        return "≥%d" % low
    if high <= low:
        return "%d" % low
    return "%d–%d" % (low, high)


def build_keyboard_svg(keys):
    """104 键键位热力图。keys: {键名: 次数}。无逐键数据时返回提示块。

    与分桶柱状图**互不依赖**：分桶关掉时柱状图是提示块，键位图照常出，
    因为它读的是 keyboard_keys.csv，与 bucket_enabled 无关。
    """
    counts = {name: int(v) for name, v in (keys or {}).items() if int(v) > 0}
    if not counts:
        return ('<div class="notice">该日没有逐键数据'
                '（<code>keyboard_keys.csv</code> 里没有这一天的记录）。</div>')

    steps = _kb_thresholds(max(counts.values()))
    # 铺满整张画布：键盘不迁就柱状图的 62px 左留白，那 62px 是给纵轴刻度的
    u = (W - 2.0 * KB_PAD) / float(KB_UNITS)
    height = int(round(KB_ROWS * u + 52))

    out = ['<svg class="kb" viewBox="0 0 %d %d" width="100%%" role="img" '
           'xmlns="http://www.w3.org/2000/svg">' % (W, height)]
    out.append('<title>键盘键位热力图</title>')

    for label, name, cx, cy, cw, ch in _KEY_CELLS:
        x, y = KB_PAD + cx * u + 1.0, cy * u + 1.0
        w, h = cw * u - 2.0, ch * u - 2.0
        rect = ('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="3"'
                % (x, y, w, h))
        if name is None:
            note = _KB_NOTES.get((label, cx, cy), "该键不在采集白名单")
            # 虚框取 --muted 70%：--border 只有 1.24:1，虚线段几乎融进背景；
            # --axis 的 1.85:1 在纯白底上仍然偏淡。70% 的 --muted 约 3.5:1，
            # 一眼能看出边界，但虚线样式仍与实线键帽区分得开
            out.append(rect + ' fill="none" stroke="var(--muted)" '
                       'stroke-opacity="0.7" stroke-width="1.6" '
                       'stroke-dasharray="4 3">'
                       '<title>%s</title></rect>' % _esc(note))
            cls = "cap cap-off"
        else:
            count = counts.get(name, 0)
            if count > 0:
                level = _kb_level(count, steps)
                out.append(rect + ' fill="var(--s1)" fill-opacity="%s">'
                           '<title>%s · %d 次</title></rect>'
                           % (KB_OPACITY[level], _esc(label), count))
            else:
                # 未按的键：--card 与背景太接近，单靠 --border 几乎看不见，
                # 用 --muted 半透明描边把键帽轮廓提出来
                out.append(rect + ' fill="var(--card)" stroke="var(--muted)" '
                           'stroke-opacity="0.6" stroke-width="1.6">'
                           '<title>%s · 未按</title></rect>'
                           % _esc(label))
            cls = "cap"
        out.append('<text x="%.1f" y="%.1f" class="%s" fill="var(--fg)" '
                   'text-anchor="middle" dominant-baseline="central">%s</text>'
                   % (x + w / 2.0, y + h / 2.0, cls, _esc(label)))

    # 图例：每档标出实际次数区间。相对峰值分档不加说明会误导。
    legend_y = KB_ROWS * u + 22
    cursor = KB_PAD
    for index, (low, high) in enumerate(_kb_ranges(steps)):
        out.append('<rect x="%.1f" y="%.1f" width="12" height="12" rx="2" '
                   'fill="var(--s1)" fill-opacity="%s"/>'
                   % (cursor, legend_y, KB_OPACITY[index]))
        text = _kb_range_label(low, high)
        out.append('<text x="%.1f" y="%.1f" class="ax" fill="var(--muted)" '
                   'dominant-baseline="central">%s</text>'
                   % (cursor + 17, legend_y + 6, _esc(text)))
        cursor += 17 + 9 * len(text) + 26
    out.append('<text x="%.1f" y="%.1f" class="ax" fill="var(--muted)" '
               'dominant-baseline="central">次 · 虚线框＝采不到</text>'
               % (cursor, legend_y + 6))

    # 布局外的键：数据里有、104 布局上没有。不列出来就会静默丢掉。
    extra = sorted((k for k in counts if k not in _KB_NAMES),
                   key=lambda k: -counts[k])
    if extra:
        text = "、".join("%s %d" % (k, counts[k]) for k in extra[:8])
        if len(extra) > 8:
            text += " 等 %d 个" % len(extra)
        out.append('<text x="%d" y="%d" class="cap-off" fill="var(--muted)">'
                   '布局外：%s</text>' % (KB_PAD, int(legend_y + 28), _esc(text)))

    out.append('</svg>')
    return "".join(out)


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
_SW_ACTIVE = "color:var(--fg);border-color:var(--muted);background:var(--card)"

_CSS = """
:root{--bg:%(bg)s;--fg:%(fg)s;--muted:%(muted)s;--border:%(border)s;--card:%(card)s;
--axis:%(axis)s;--s1:%(s1)s;--s2:%(s2)s;--s6:%(s6)s}
*{box-sizing:border-box}
body{margin:0;background:var(--bg)}
/* 背景与内边距放在 .wrap：手动切主题时改的是 .wrap 上的变量，
   页面底色必须跟着 .wrap 走，否则强制深色时四周会露出 body 的浅色 */
.wrap{background:var(--bg);color:var(--fg);min-height:100vh;padding:28px 24px 36px;
font:14px/1.5 -apple-system,'Segoe UI',system-ui,'Microsoft YaHei',sans-serif}
.inner{max-width:1560px;margin:0 auto}
/* 标题居中、并与图表拉开：26px 时首面标题几乎贴着日期，两层文字黏在一起 */
h1{font-size:24px;font-weight:500;text-align:center;margin:0 0 46px}
/* 主题开关：radio + 兄弟选择器，零 JS。input 必须是 .wrap 的前置兄弟，
   否则 #th-dark:checked ~ .wrap 选不中，切换会静默失效 */
.th{position:absolute;width:0;height:0;opacity:0;pointer-events:none}
.sw{display:flex;gap:6px;justify-content:flex-end;margin:0 0 12px}
.sw label{font-size:13px;line-height:1.7;padding:1px 12px;border-radius:999px;
border:1px solid var(--border);color:var(--muted);cursor:pointer;
user-select:none;-webkit-user-select:none}
.sw label:hover{color:var(--fg);border-color:var(--muted)}
/* 未手动选择时，按系统偏好点亮对应那颗 */
@media (prefers-color-scheme: light){ body:not(:has(.th:checked)) .sw label[for="th-light"]{%(active)s} }
@media (prefers-color-scheme: dark){ body:not(:has(.th:checked)) .sw label[for="th-dark"]{%(active)s} }
svg{display:block}
.pt{font-size:16px;font-weight:500}
.ax{font-size:15px}
.empty{font-size:15px}
.notice{color:var(--muted);font-size:15px;padding:16px 0}
/* 文字不接收鼠标事件：SVG 里 <text> 会拦截指针，命中不了下面的键帽 rect，
   于是悬停到键帽文字上只会显示 <svg> 根节点的标题（图名），而不是该键的次数。
   pointer-events:none 让事件穿透到 rect，整块键帽的提示才一致。 */
.kb text{pointer-events:none}
.cap{font-size:15px}
.cap-off{font-size:12px}
/* 键盘图紧接柱状图，两者之间只靠这一处间距；原来由 h2 的 margin 提供 */
.kb{display:block;margin-top:64px}
/* 图注：放图下方、居中、用 --muted。图上方的标题会被误读成"下一节的开头"，
   放下方才是"这张图叫什么"；弱化颜色让它不与图争视线 */
.fig{font-size:15px;color:var(--muted);text-align:center;margin:14px 0 0}
code{font-family:ui-monospace,Consolas,monospace;background:var(--card);padding:1px 5px;border-radius:4px}
"""


def _theme_vars(theme):
    """把一套主题压成 CSS 变量声明（供手动切换用）。"""
    keys = ("bg", "fg", "muted", "border", "axis", "card", "s1", "s2", "s6")
    return ";".join("--%s:%s" % (k, theme[k]) for k in keys)


_SWITCH_CSS = """
#th-light:checked ~ .wrap{%s}
#th-dark:checked ~ .wrap{%s}
#th-light:checked ~ .wrap .sw label[for="th-light"],
#th-dark:checked ~ .wrap .sw label[for="th-dark"]{%s}
"""


def render_html(day):
    """日期 + 图 + 主题开关。日总量在图的面板标题里，规则与隐私声明不进日报。

    主题切换是纯 CSS：`<input type=radio>` 与 `.wrap` 为兄弟节点，靠
    `#th-dark:checked ~ .wrap` 换掉整套变量。没有 JS，所以**选择不持久化**——
    重新生成或刷新后回到跟随系统。
    """
    light = dict(THEME_LIGHT, active=_SW_ACTIVE)
    dark = dict(THEME_DARK, active=_SW_ACTIVE)
    return (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta http-equiv=\"Cache-Control\" content=\"no-store\">"
        "<title>%s</title>"
        "<style>%s</style>"
        "<style media=\"(prefers-color-scheme: dark)\">%s</style>"
        "<style>%s</style>"
        "</head><body>"
        "<input class=\"th\" type=\"radio\" name=\"th\" id=\"th-light\">"
        "<input class=\"th\" type=\"radio\" name=\"th\" id=\"th-dark\">"
        "<div class=\"wrap\">"
        "<div class=\"sw\"><label for=\"th-light\">浅色</label>"
        "<label for=\"th-dark\">深色</label></div>"
        "<div class=\"inner\">"
        "<h1>%s</h1>"
        "%s"
        "<div class=\"fig\">分时段统计</div>"
        "%s"
        "<div class=\"fig\">键盘键位热力图</div>"
        "</div></div></body></html>\n"
        % (_esc(day["date"]), _CSS % light, _CSS % dark,
           _SWITCH_CSS % (_theme_vars(THEME_LIGHT), _theme_vars(THEME_DARK),
                          _SW_ACTIVE),
           _esc(day["date"]), build_chart_svg(day),
           build_keyboard_svg(day["keyboard"]["keys"]))
    )


def write_report(data_dir, date, out_dir):
    """生成报告并返回路径。不写 data/，不联网。

    固定写 `<out_dir>/report.html`，覆盖上一次：目录里永远只有这一份，
    看哪天的图由 `date` 决定（标题里写着日期）。不留历史。

    先写 `.tmp` 再 `os.replace` 原子换入：上一次打开的报告页可能仍被浏览器
    持有读句柄，直接原地覆写会读到半截内容。`os.replace` 在目标被占用时
    会失败，此时退回原地覆写（此时浏览器已读完，内容长度变化无副作用）。
    """
    day = load_day(data_dir, date)
    html = render_html(day)
    os.makedirs(out_dir, exist_ok=True)

    path = os.path.join(out_dir, REPORT_NAME)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(html)
        try:
            os.replace(tmp, path)
        except OSError:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(html)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path
