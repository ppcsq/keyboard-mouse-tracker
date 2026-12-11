# -*- coding: utf-8 -*-
"""C 模块落盘逻辑（对应 docs/12-keyboard.md §6）。

文件（仅本模块读写）:
    data/keyboard_keys.csv     单键明细长表（唯一事实来源）
    data/keyboard_daily.csv    基础层，一天一行（press_total 由明细现算）
    data/keyboard_buckets.csv  15 分钟分桶（可选层，默认关）
    data/keyboard_state.json   今日/本次开机累计，用于重启继承

写入:
    - 先写 .tmp 再 os.replace 原子替换
    - 只在落盘时机（30 s / 跨天 / stop）调用，绝不在按键热路径内
    - 当日 key_counts 为空时不写任何行（CR-001 §5 强制项）
"""

import csv
import ctypes
import json
import os
import time
from datetime import datetime

SCHEMA_VERSION = 1
KEYS_NAME = "keyboard_keys.csv"
DAILY_NAME = "keyboard_daily.csv"
BUCKETS_NAME = "keyboard_buckets.csv"
STATE_NAME = "keyboard_state.json"

KEYS_FIELDS = ["schema_version", "date", "key", "count"]
# §6.2 + CR-004 §2.1：基础层只留总数与作息；press_total 与 keys.csv 同一时刻现算
DAILY_FIELDS = ["schema_version", "date", "press_total", "first_key", "last_key"]
BUCKET_FIELDS = ["schema_version", "date", "bucket_start", "key_press"]

BOOT_MATCH_S = 120


def keys_path(data_dir):
    return os.path.join(data_dir, KEYS_NAME)


def daily_path(data_dir):
    return os.path.join(data_dir, DAILY_NAME)


def buckets_path(data_dir):
    return os.path.join(data_dir, BUCKETS_NAME)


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
# 单键明细（长表）
# --------------------------------------------------------------------------
def read_keys(path):
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    except (FileNotFoundError, OSError, csv.Error):
        return []


def _atomic_csv(path, fields, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)
    return path


def upsert_keys(path, date, key_counts):
    """整段替换该日所有行；全文件按 (date, key) 排序。"""
    rows = [r for r in read_keys(path) if r.get("date") and r["date"] != date]
    rows.extend(
        {"schema_version": SCHEMA_VERSION, "date": date, "key": key, "count": int(count)}
        for key, count in sorted(key_counts.items())
        if count > 0
    )
    rows.sort(key=lambda r: (r.get("date", ""), r.get("key", "")))
    return _atomic_csv(path, KEYS_FIELDS, rows)


def keys_of_date(path, date):
    """读回某一日的 {键名: 次数}。"""
    out = {}
    for row in read_keys(path):
        if row.get("date") != date:
            continue
        try:
            out[row["key"]] = out.get(row["key"], 0) + int(row["count"])
        except (KeyError, ValueError):
            continue
    return out


# --------------------------------------------------------------------------
# 基础层（一天一行）
# --------------------------------------------------------------------------
def build_daily_row(counters, day, first_key_dt, last_key_dt):
    """press_total 从 key_counts 现算，与 upsert_keys 同一次 flush 内取值，不会漂移。"""
    counts = counters["key_counts"]
    return {
        "schema_version": SCHEMA_VERSION,
        "date": day,
        "press_total": sum(int(v) for v in counts.values()),
        "first_key": hms(first_key_dt),
        "last_key": hms(last_key_dt),
    }


def read_daily(path):
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    except (FileNotFoundError, OSError, csv.Error):
        return []


def upsert_daily(path, row):
    rows = [r for r in read_daily(path) if r.get("date") and r["date"] != row["date"]]
    rows.append({field: row.get(field, "") for field in DAILY_FIELDS})
    rows.sort(key=lambda r: r.get("date", ""))
    return _atomic_csv(path, DAILY_FIELDS, rows)


# --------------------------------------------------------------------------
# 可选层：15 分钟分桶（CR-004 §3）
# --------------------------------------------------------------------------
def read_buckets(path):
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    except (FileNotFoundError, OSError, csv.Error):
        return []


def upsert_buckets(path, date, buckets):
    """整日块替换该 date 的所有桶行；只写非零桶，按 bucket_start 升序。

    `buckets` 是 {bucket_start("HH:MM"): 次数}，由 module 用
    metrics.bucket_label() 转换后传入（store 不依赖 metrics）。
    """
    rows = [r for r in read_buckets(path) if r.get("date") and r["date"] != date]
    for label, count in sorted(buckets.items()):
        count = int(count)
        if count <= 0:
            continue
        rows.append({"schema_version": SCHEMA_VERSION, "date": date,
                     "bucket_start": label, "key_press": count})
    rows.sort(key=lambda r: (r.get("date", ""), r.get("bucket_start", "")))
    return _atomic_csv(path, BUCKET_FIELDS, rows)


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


def save_state(path, today_payload, session_payload, day, first_key, last_key, extra=None,
               now_fn=None):
    """写 state.json。`now_fn` 用于注入时钟（默认取系统时间）。

    `saved_at` 必须可注入：否则落盘相关测试会变成时间竞态，
    且改系统时间时它会与 `date` 不一致（CR-keyboard-002 裁决 5）。
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    saved_at = now_fn() if now_fn is not None else datetime.now()
    payload = {
        "schema_version": SCHEMA_VERSION,
        "boot_ts": round(boot_timestamp(), 3),
        "date": day,
        "today": dict(today_payload or {}),
        "session": dict(session_payload or {}),
        "first_key": hms(first_key),
        "last_key": hms(last_key),
        "saved_at": stamp(saved_at),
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
