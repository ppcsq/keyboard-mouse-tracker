# -*- coding: utf-8 -*-
"""B 模块落盘逻辑（对应 docs/11-mouse-click.md §6）。

文件（仅本模块读写）:
    data/mouse_click_daily.csv   每日一行聚合
    data/mouse_click_state.json  今日/本次开机累计，用于重启继承

滚轮口径（§3.4）:
    wheel 为 None 时 CSV 写空字符串、state 写 JSON null，**绝不写 0**。
    若发现本模块在 poll 模式下产出 "0"，属数据污染缺陷。

写入:
    - 先写 .tmp 再 os.replace 原子替换
    - 只在落盘时机（30 s / 跨天 / stop / 首启）调用，绝不在点击热路径内
"""

import csv
import ctypes
import json
import os
import time
from datetime import datetime

SCHEMA_VERSION = 1
DAILY_NAME = "mouse_click_daily.csv"
STATE_NAME = "mouse_click_state.json"

# 与 §6.1 完全一致
DAILY_FIELDS = [
    "schema_version", "date",
    "left", "right", "middle", "x1", "x2",
    "double", "wheel", "total",
    "first_click", "last_click",
]

BOOT_MATCH_S = 120


def daily_path(data_dir):
    return os.path.join(data_dir, DAILY_NAME)


def state_path(data_dir):
    return os.path.join(data_dir, STATE_NAME)


# --------------------------------------------------------------------------
# 时间
# --------------------------------------------------------------------------
def boot_timestamp():
    """本次开机的墙钟时间戳。取不到则退化为当前时间。"""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        return time.time() - kernel32.GetTickCount64() / 1000.0
    except Exception:
        return time.time()


def hms(dt):
    return dt.strftime("%H:%M:%S") if dt else ""


def stamp(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------
def wheel_cell(value):
    """None -> 空字符串（未采集）；有值 -> 整数。禁止把 None 写成 0。"""
    return "" if value is None else int(value)


def build_row(counters, day, first_click_dt, last_click_dt):
    """内存计数器 -> 一行 CSV。"""
    row = {
        "schema_version": SCHEMA_VERSION,
        "date": day,
        "double": int(counters.get("double", 0)),
        "wheel": wheel_cell(counters.get("wheel")),
        "total": sum(int(counters.get(name, 0))
                     for name in ("left", "right", "middle", "x1", "x2")),
        "first_click": hms(first_click_dt),
        "last_click": hms(last_click_dt),
    }
    for name in ("left", "right", "middle", "x1", "x2"):
        row[name] = int(counters.get(name, 0))
    return row


def read_daily(path):
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    except (FileNotFoundError, OSError, csv.Error):
        return []


def upsert_daily(path, row):
    """按 date upsert；整文件重写（天数有限）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    rows = [r for r in read_daily(path) if r.get("date") and r["date"] != row["date"]]
    rows.append({field: row.get(field, "") for field in DAILY_FIELDS})
    rows.sort(key=lambda r: r.get("date", ""))

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=DAILY_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------
# 状态 JSON
# --------------------------------------------------------------------------
def load_state(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (FileNotFoundError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_state(path, today_payload, session_payload, day, first_click, last_click,
               dedup_hit=None, extra=None):
    """写状态。dedup_hit 在 poll 模式为 None（无去重机制 = 未采集）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "boot_ts": round(boot_timestamp(), 3),
        "date": day,
        "today": dict(today_payload or {}),
        "session": dict(session_payload or {}),
        "first_click": hms(first_click),
        "last_click": hms(last_click),
        "dedup_hit": None if dedup_hit is None else int(dedup_hit),
        "saved_at": stamp(datetime.now()),
    }
    if extra:
        payload.update(extra)

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def inherit_rule(state, today_str, boot_ts=None):
    """哪些段可继承: (inherit_today, inherit_session)。"""
    if not state:
        return False, False
    boot_ts = boot_timestamp() if boot_ts is None else boot_ts
    saved = state.get("boot_ts")
    same_boot = isinstance(saved, (int, float)) and abs(saved - boot_ts) < BOOT_MATCH_S
    return state.get("date") == today_str, same_boot
