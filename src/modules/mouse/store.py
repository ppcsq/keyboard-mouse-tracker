# -*- coding: utf-8 -*-
"""mouse 模块落盘逻辑（对应 docs/20-mouse.md §4 / §8，CR-004 后的列集）。

三个文件、两种频率：
    data/mouse_daily.csv     一天一行，14 列（移动 + 点击合并），10 min + 跨天 + stop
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

# §2.1：14 列。顺序即文件列序。
DAILY_FIELDS = [
    "schema_version", "date",
    "move_px", "screen_m", "hand_m",
    "click_total", "click_left", "click_right", "click_middle", "click_x1", "click_x2",
    "click_double",
    "first_move", "last_move",
]

# §2.3：分桶表 5 列。
BUCKET_FIELDS = ["schema_version", "date", "bucket_start", "click_total", "move_px"]

BOOT_MATCH_S = 120        # 与 keyboard 一致：开机时间相差 120 s 内视为同一次开机

MOVE_COLUMNS = ("move_px", "screen_m", "hand_m", "first_move", "last_move")
CLICK_COLUMNS = ("click_total", "click_left", "click_right", "click_middle",
                 "click_x1", "click_x2", "click_double")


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
def build_row(day, move, click, mm_per_px, mouse_dpi, pointer_scale,
              move_on=True, click_on=True):
    """组装一天的 14 列。分项关闭的一侧整组写空。"""
    row = {name: "" for name in DAILY_FIELDS}
    row["schema_version"] = SCHEMA_VERSION
    row["date"] = day

    if move_on and move is not None:
        px = float(move["move_px"])
        row["move_px"] = fmt_px(px)
        row["screen_m"] = fmt_float(metrics.screen_meters(px, mm_per_px), 6)
        row["hand_m"] = fmt_float(
            metrics.hand_meters_estimate(px, mouse_dpi, pointer_scale), 6)
        row["first_move"] = metrics.hms(move["first_move"])
        row["last_move"] = metrics.hms(move["last_move"])

    if click_on and click is not None:
        counts = click["counts"]
        for name in metrics.CLICK_KEYS:
            row["click_" + name] = int(counts[name])
        row["click_total"] = int(metrics.click_total(click))
        row["click_double"] = int(click["double"])

    return row


def read_daily(storage):
    return storage.read_csv(daily_path(storage))


def upsert_daily(storage, row):
    """整表重写该日行（天数有限，代价可接受）；全表按 date 排序。"""
    path = daily_path(storage)
    rows = [r for r in read_daily(storage) if r.get("date") and r["date"] != row["date"]]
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


def save_state(storage, day, today, session, boot_ts, now_dt):
    """today/session 均为 {"move": 累计, "click": 累计} 的运行时对象。"""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "boot_ts": round(float(boot_ts), 3),
        "date": day,
        "today": {
            "move": metrics.move_payload(today["move"]),
            "click": metrics.click_payload(today["click"]),
        },
        "session": {
            "move": metrics.move_payload(session["move"]),
            "click": metrics.click_payload(session["click"]),
        },
        "saved_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
    }
    path = state_path(storage)
    storage.write_json(path, payload)
    return path


def inherit_rule(state, today_str, boot_ts):
    """哪两段可继承：(today, session)。

    today 要求日期相同；session 要求同一次开机（boot_ts 相差 < 120 s）。
    与 keyboard/store.inherit_rule 同构。
    """
    if not state:
        return False, False
    saved = state.get("boot_ts")
    same_boot = isinstance(saved, (int, float)) and abs(float(saved) - float(boot_ts)) < BOOT_MATCH_S
    return state.get("date") == today_str, same_boot


# --------------------------------------------------------------------------
# 反序列化（把 state.json 的 today/session 段还原成运行时对象）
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
