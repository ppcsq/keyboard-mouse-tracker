# -*- coding: utf-8 -*-
"""分桶图表报告（CR-005）。

职责：
    读 data/ 里已落盘的四个 CSV，生成一份**单文件 HTML**，把 96 个 15 分钟桶
    画成三分面柱状图：键盘按键次数 / 鼠标点击次数 / 鼠标位移米数。

硬约束：
    - **不采集、不写 data/**，纯读。可以在托盘运行时同时跑。
    - **不联网**：不引 CDN、不写 <script>。图表是手写 SVG，悬停提示用 <title>。
    - **不 import 模块代码**：只按 CSV 列名读，模块改内部结构不影响本文件
      （列名变了会读不到，但不会崩）。
    - **不 import platform_win**：米数由日表的 screen_m / move_px 反算比例。

口径（与 CR-004 / CR-005 / CR-009 一致）：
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
WORK_WINDOW_TEXT = "%02d:00–%02d:00" % (WORK_START_HOUR, WORK_END_HOUR)

KEYBOARD_DAILY = "keyboard_daily.csv"
KEYBOARD_BUCKETS = "keyboard_buckets.csv"
MOUSE_DAILY = "mouse_daily.csv"
MOUSE_BUCKETS = "mouse_buckets.csv"

# 三个面的配色（浅色 / 深色各一套；报告是独立文件，自带主题，不用宿主变量）
THEME_LIGHT = {
    "bg": "#ffffff", "fg": "#1a1c22", "muted": "#6b7280", "border": "#e5e7eb",
    "card": "#f6f7f9", "s1": "#3b82f6", "s2": "#14b8a6", "s6": "#f59e0b",
}
THEME_DARK = {
    "bg": "#16181d", "fg": "#e8eaed", "muted": "#9aa0aa", "border": "#2c3038",
    "card": "#1e2128", "s1": "#60a5fa", "s2": "#2dd4bf", "s6": "#fbbf24",
}

W = 900
LEFT = 62
RIGHT = 22
PLOT_W = W - LEFT - RIGHT
PANEL_H = 96
PANEL_GAP = 44
TOP = 30
XAXIS_H = 46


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
                     "buckets": {}},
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


def _panels(day):
    """三个面的数据。返回 [(标题, 单位, 颜色键, {桶号: 值}), ...]。"""
    keyboard = {i: v for i, v in day["keyboard"]["buckets"].items() if v > 0}
    clicks = {i: s["click"] for i, s in day["mouse"]["buckets"].items() if s["click"] > 0}
    meters = {}
    for i, slot in day["mouse"]["buckets"].items():
        if slot["px"] <= 0.0:
            continue
        value = move_meters(day, slot["px"])
        meters[i] = value if value is not None else slot["px"]
    unit = "米" if day["m_per_px"] is not None else "px"
    return [
        ("键盘 · 按键次数", "次", "s1", keyboard),
        ("鼠标 · 点击次数", "次", "s2", clicks),
        ("鼠标 · 位移", unit, "s6", meters),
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

    out = ['<svg viewBox="0 0 %d %d" width="100%%" role="img" '
           'xmlns="http://www.w3.org/2000/svg">' % (W, height)]
    out.append('<title>%s 分桶图表</title>' % _esc(day["date"]))

    band = PLOT_W / float(count)
    bar_w = min(max(1.0, band * 0.78), 56.0)   # 上限防「只有 1 个桶」时画成一根巨柱
    inset = (band - bar_w) / 2.0

    for order, (title, unit, color, data) in enumerate(panels):
        top = TOP + order * (PANEL_H + PANEL_GAP)
        base = top + PANEL_H
        peak = _nice_max(max(data.values()) if data else 0.0)

        out.append('<text x="%d" y="%d" class="pt" fill="var(--fg)">%s（%s）</text>'
                   % (LEFT, top - 10, _esc(title), _esc(unit)))
        out.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--border)" '
                   'stroke-width="0.5"/>' % (LEFT, base, W - RIGHT, base))
        out.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--border)" '
                   'stroke-width="0.5" stroke-dasharray="3 3"/>'
                   % (LEFT, top, W - RIGHT, top))
        out.append('<text x="%d" y="%d" class="ax" fill="var(--muted)" '
                   'text-anchor="end" dominant-baseline="central">0</text>'
                   % (LEFT - 8, base))
        out.append('<text x="%d" y="%d" class="ax" fill="var(--muted)" '
                   'text-anchor="end" dominant-baseline="central">%s</text>'
                   % (LEFT - 8, top, _esc(_fmt_value(peak, unit))))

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
    start_text, end_text = window_labels(span)
    out.append('<text x="%d" y="%d" class="ax" fill="var(--muted)" '
               'text-anchor="end">%s</text>'
               % (W - RIGHT, axis_y + 36,
                  "%s – %s（%d 个桶）" % (start_text, end_text, count)))
    out.append('</svg>')
    return "".join(out)


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
_CSS = """
:root{--bg:%(bg)s;--fg:%(fg)s;--muted:%(muted)s;--border:%(border)s;--card:%(card)s;
--s1:%(s1)s;--s2:%(s2)s;--s6:%(s6)s}
*{box-sizing:border-box}
body{margin:0;padding:32px 24px 48px;background:var(--bg);color:var(--fg);
font:14px/1.6 -apple-system,'Segoe UI',system-ui,'Microsoft YaHei',sans-serif}
.wrap{max-width:980px;margin:0 auto}
h1{font-size:20px;font-weight:500;margin:0 0 4px}
.sub{color:var(--muted);font-size:13px;margin:0 0 24px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:28px}
.card{background:var(--card);border-radius:10px;padding:14px 16px}
.card .k{color:var(--muted);font-size:12px;margin-bottom:4px}
.card .v{font-size:22px;font-weight:500}
.card .n{color:var(--muted);font-size:12px;margin-top:2px}
svg{display:block}
.pt{font-size:13px;font-weight:500}
.pu{font-size:12px}
.ax{font-size:11px}
.empty{font-size:12px}
.notice{background:var(--card);border:0.5px solid var(--border);border-radius:10px;
padding:20px;color:var(--muted);font-size:13px}
code{font-family:ui-monospace,Consolas,monospace;background:var(--card);padding:1px 5px;border-radius:4px}
footer{margin-top:32px;color:var(--muted);font-size:12px;line-height:1.7}
"""


def _duration_text(bucket_count):
    minutes = bucket_count * BUCKET_MINUTES
    if minutes <= 0:
        return "0 分钟"
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return "%d 小时 %d 分" % (hours, rest)
    if hours:
        return "%d 小时" % hours
    return "%d 分钟" % rest


def _cards(day):
    keyboard = day["keyboard"]
    mouse = day["mouse"]
    span = trim_range(day)
    active = len(keyboard["buckets"])
    cards = []

    def add(key, value, note):
        cards.append('<div class="card"><div class="k">%s</div>'
                     '<div class="v">%s</div><div class="n">%s</div></div>'
                     % (key, value, note))

    total = keyboard["press_total"]
    add("键盘按键", "N/A" if total is None else "{:,.0f}".format(total),
        "首次 %s · 末次 %s" % (keyboard["first_key"] or "N/A", keyboard["last_key"] or "N/A"))
    clicks = mouse["click_total"]
    add("鼠标点击", "N/A" if clicks is None else "{:,.0f}".format(clicks),
        "首次移动 %s" % (mouse["first_move"] or "N/A"))
    meters = mouse["screen_m"]
    add("光标行程", "N/A" if meters is None else "%.1f 米" % meters,
        "手部距离为估算，仅供参考")
    if span is None:
        add("分桶", "未开启", "config.json → global.bucket_enabled")
    else:
        add("活跃时长", _duration_text(active),
            "%d / 96 个桶有按键" % active)
    return "".join(cards)


def render_html(day):
    light = _CSS % THEME_LIGHT
    dark = _CSS % THEME_DARK
    span = trim_range(day)
    if span is None:
        subtitle = "分桶未开启或当日无事件"
    else:
        start_text, end_text = window_labels(span)
        subtitle = ("横轴基准 %s，事件超出则自动扩展，两端对齐整点；"
                    "当前 %s – %s，共 %d 个 15 分钟桶，空白处无事件" % (
                        WORK_WINDOW_TEXT, start_text, end_text,
                        span[1] - span[0] + 1))
    return (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>input-tracker %s</title>"
        "<style>%s</style>"
        "<style media=\"(prefers-color-scheme: dark)\">%s</style>"
        "</head><body><div class=\"wrap\">"
        "<h1>输入行为 · %s</h1><p class=\"sub\">%s</p>"
        "<div class=\"cards\">%s</div>"
        "%s"
        "<footer>数据来自本机 <code>data/</code>，不含内容、不含键序、不上传。<br>"
        "15 分钟桶属于作息指纹（隐私等级：中），默认关闭，由你显式开启。</footer>"
        "</div></body></html>\n"
        % (_esc(day["date"]), light, dark, _esc(day["date"]), _esc(subtitle),
           _cards(day), build_chart_svg(day))
    )


def write_report(data_dir, date, out_dir):
    """生成报告并返回路径。不写 data/，不联网。"""
    day = load_day(data_dir, date)
    html = render_html(day)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "report-%s.html" % date)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)
    return path
