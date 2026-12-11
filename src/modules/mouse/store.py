# -*- coding: utf-8 -*-
"""mouse 模块落盘逻辑（对应 docs/20-mouse.md §3 / §7）。

三个文件、两种频率：
    data/mouse_daily.csv     一天一行，12 列（移动 + 点击合并），10 min + 跨天 + stop
    data/mouse_buckets.csv   15 分钟分桶，只写非零桶，整日块覆盖；默认关闭
    data/mouse_state.json    今日/本次开机累计，30 s + 跨天 + stop，不随历史增长

所有 I/O 都走 core/storage.Storage（内部已是 .tmp + os.replace 原子写），
本文件不自己写盘，也不在任何热路径上被调用。

分项开关关闭的一侧整组写空串。
"""

try:                       # 作为包被导入
    from . import metrics
except ImportError:        # 作为测试/独立文件被导入
    import metrics

SCHEMA_VERSION = 1
DAILY_NAME = "mouse_daily.csv"
BUCKET_NAME = "mouse_buckets.csv"
STATE_NAME = "mouse_state.json"

# §2.1：13 列。顺序即文件列序。
DAILY_FIELDS = [
    "schema_version", "date",
    "move_px", "screen_m", "hand_m",
    "click_total", "click_left", "click_right", "click_middle", "click_x1", "click_x2",
    "first_move", "last_move",
]

# §2.3：分桶表 5 列。
BUCKET_FIELDS = ["schema_version", "date", "bucket_start", "click_total", "move_px"]


MOVE_COLUMNS = ("move_px", "screen_m", "hand_m", "first_move", "last_move")
CLICK_COLUMNS = ("click_total", "click_left", "click_right", "click_middle",
                 "click_x1", "click_x2")


# --------------------------------------------------------------------------
# 路径（统一由 Storage 给，保证 data/<module>_* 命名约定）
# --------------------------------------------------------------------------
def daily_path(storage):
    return storage.daily_path("mouse")


def bucket_path(storage):
    return storage.path(BUCKET_NAME)


def state_path(storage):
    return storage.state_path("mouse")


# --------------------------------------------------------------------------
# 数字格式化（只在落盘时执行，可在热路径之外放心用字符串）
# --------------------------------------------------------------------------
def fmt_float(value, digits=3):
    """None -> 空串（未采集，绝不写 0）；浮点去尾零。"""
    if value is None:
        return ""
    text = ("%." + str(digits) + "f") % float(value)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def fmt_px(value):
    """像素：整数就写整数（示例 256000），否则保留 1 位小数。"""
    if value is None:
        return ""
    number = float(value)
    if number == int(number):
        return str(int(number))
    return "%.1f" % number


# --------------------------------------------------------------------------
# 每日表
# --------------------------------------------------------------------------
def build_row(day, move, click, mm_per_px, hand_m=None, move_on=True, click_on=True):
    """组装一天的 13 列。分项关闭的一侧整组写空。

    `hand_m` 为 None 表示手部距离**未采集**（Raw Input 未开启）→ 该列写空串。
    传 0.0 与传 None 是两件事：0 是"手确实没动"，空是"没采"。
    """
    row = {name: "" for name in DAILY_FIELDS}
    row["schema_version"] = SCHEMA_VERSION
    row["date"] = day

    if move_on and move is not None:
        px = float(move["move_px"])
        row["move_px"] = fmt_px(px)
        row["screen_m"] = fmt_float(metrics.screen_meters(px, mm_per_px), 6)
        row["first_move"] = metrics.hms(move["first_move"])
        row["last_move"] = metrics.hms(move["last_move"])
        if hand_m is not None:
            row["hand_m"] = fmt_float(hand_m, 6)

    if click_on and click is not None:
        counts = click["counts"]
        for name in metrics.CLICK_KEYS:
            row["click_" + name] = int(counts[name])
        row["click_total"] = int(metrics.click_total(click))

    return row


def read_daily(storage):
    return storage.read_csv(daily_path(storage))


def upsert_daily(storage, row):
    """整表重写该日行（天数有限，代价可接受）；全表按 date 排序。

    存在日期的行**一律按当前 `DAILY_FIELDS` 重新裁剪**再写。旧文件多出来的列
    （如已废弃的 `hand_m`）若不裁掉，`DictWriter` 会因多余键抛 ValueError，
    表现为落盘静默失败、界面数字不再更新。
    """
    path = daily_path(storage)
    rows = [{field: r.get(field, "") for field in DAILY_FIELDS}
            for r in read_daily(storage)
            if r.get("date") and r["date"] != row["date"]]
    rows.append({field: row.get(field, "") for field in DAILY_FIELDS})
    rows.sort(key=lambda r: r.get("date", ""))
    storage.write_csv(path, DAILY_FIELDS, rows)
    return path


def daily_has_date(storage, day):
    return any(r.get("date") == day for r in read_daily(storage))


# --------------------------------------------------------------------------
# 分桶表（§3.2：只写非零桶，整日块覆盖该 date 的所有行）
# --------------------------------------------------------------------------
def read_buckets(storage):
    return storage.read_csv(bucket_path(storage))


def load_today_buckets(storage, day, minutes=metrics.BUCKET_MINUTES):
    """读回该日已落盘的桶，返回 {桶号: {"click_total": int, "move_px": float}}。

    重启继承用：进程内 `_buckets` 从空开始，而 `upsert_buckets` 是**整日块覆盖**，
    不先把已落盘的行读回来，第一次 flush 就会把当天此前的桶全部抹掉。
    """
    result = {}
    for row in read_buckets(storage):
        if row.get("date") != day:
            continue
        index = metrics.bucket_index(row.get("bucket_start"), minutes)
        if index is None:
            continue
        try:
            clicks = int(float(row.get("click_total") or 0))
            px = float(row.get("move_px") or 0.0)
        except (TypeError, ValueError):
            continue
        if clicks <= 0 and px <= 0.0:
            continue
        slot = result.setdefault(index, metrics.new_bucket())
        slot["click_total"] += clicks
        slot["move_px"] += px
    return result


def upsert_buckets(storage, day, buckets, minutes=metrics.BUCKET_MINUTES):
    """buckets: {桶号: {"click_total": int, "move_px": float}}。

    覆盖该 date 的全部桶行（其他日期不动），按 bucket_start 升序。
    全零桶不写：夜间不产生行，UI 画曲线时按 96 格补零。
    """
    path = bucket_path(storage)
    rows = [r for r in read_buckets(storage) if r.get("date") and r["date"] != day]
    for index in sorted(buckets):
        slot = buckets[index]
        clicks = int(slot["click_total"])
        px = float(slot["move_px"])
        if clicks <= 0 and px <= 0.0:
            continue
        rows.append({
            "schema_version": SCHEMA_VERSION,
            "date": day,
            "bucket_start": metrics.bucket_label(index, minutes),
            "click_total": clicks,
            "move_px": fmt_px(px),
        })
    rows.sort(key=lambda r: (r.get("date", ""), r.get("bucket_start", "")))
    storage.write_csv(path, BUCKET_FIELDS, rows)
    return path


# --------------------------------------------------------------------------
# 状态 JSON
# --------------------------------------------------------------------------
def load_state(storage):
    data = storage.read_json(state_path(storage))
    return data if isinstance(data, dict) else None


def save_state(storage, day, today, now_dt):
    """today 为 {"move": 累计, "click": 累计} 的运行时对象。

    只按日统计：**没有 session 段、没有 boot_ts**（2026-12-11 去掉"本次开机"）。
    """
    payload = {
        "schema_version": SCHEMA_VERSION,
        "date": day,
        "today": {
            "move": metrics.move_payload(today["move"]),
            "click": metrics.click_payload(today["click"]),
        },
        "saved_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
    }
    path = state_path(storage)
    storage.write_json(path, payload)
    return path


def inherit_today(state, today_str):
    """state 里的计数能否继承到今日（只按日期判断）。与 keyboard/store.inherit_today 同构。"""
    if not state:
        return False
    return state.get("date") == today_str


# --------------------------------------------------------------------------
# 反序列化（把 state.json 的 today 段还原成运行时对象）
# --------------------------------------------------------------------------
def restore_pair(state_section, now_dt):
    """{"move": {...}, "click": {...}} -> (move, click) 运行时对象。"""
    section = state_section or {}
    move = metrics.move_from_payload(section.get("move"))
    click = metrics.click_from_payload(section.get("click"))
    move["first_move"] = parse_hms((section.get("move") or {}).get("first_move"), now_dt)
    move["last_move"] = parse_hms((section.get("move") or {}).get("last_move"), now_dt)
    return move, click


def parse_hms(text, day_dt):
    """ "HH:MM:SS" -> datetime（落在 day_dt 那一天）。空/非法 -> None。"""
    if not text:
        return None
    try:
        hh, mm, ss = (int(x) for x in str(text).split(":"))
    except (ValueError, TypeError):
        return None
    return day_dt.replace(hour=hh, minute=mm, second=ss, microsecond=0)
