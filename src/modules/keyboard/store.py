# -*- coding: utf-8 -*-
"""C 模块落盘逻辑（对应 docs/12-keyboard.md §6）。

文件（仅本模块读写）:
    data/keyboard_keys.csv     单键明细长表（唯一事实来源）
    data/keyboard_daily.csv    基础层，一天一行（press_total 由明细现算）
    data/keyboard_buckets.csv  15 分钟分桶（可选层，默认关）
    data/keyboard_state.json   今日累计，用于重启继承（只按日，无"本次开机"）

写入:
    - 先写 .tmp 再 os.replace 原子替换
    - 只在落盘时机（30 s / 跨天 / stop）调用，绝不在按键热路径内
    - 当日 key_counts 为空时不写任何行（CR-001 §5 强制项）
"""

import csv
import json
import os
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


def load_today_buckets(path, date, to_index=None):
    """读回该日已落盘的桶，返回 {桶号: 次数}。

    重启继承用：进程内 `_buckets` 从空开始，而 `upsert_buckets` 是**整日块覆盖**，
    不先把已落盘的行读回来，第一次 flush 就会把当天此前的桶全部抹掉。
    标签 -> 桶号的换算由调用方传入（store 不依赖 metrics）。
    """
    if to_index is None:
        return {}
    result = {}
    for row in read_buckets(path):
        if row.get("date") != date:
            continue
        index = to_index(row.get("bucket_start"))
        if index is None:
            continue
        try:
            count = int(float(row.get("key_press") or 0))
        except (TypeError, ValueError):
            continue
        if count > 0:
            result[index] = result.get(index, 0) + count
    return result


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


def save_state(path, today_payload, day, first_key, last_key, extra=None, now_fn=None):
    """写 state.json。`now_fn` 用于注入时钟（默认取系统时间）。

    `saved_at` 必须可注入：否则落盘相关测试会变成时间竞态，
    且改系统时间时它会与 `date` 不一致（CR-keyboard-002 裁决 5）。

    只按日统计：**没有 session 段**（2026-12-11 去掉"本次开机"）。
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    saved_at = now_fn() if now_fn is not None else datetime.now()
    payload = {
        "schema_version": SCHEMA_VERSION,
        "date": day,
        "today": dict(today_payload or {}),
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


def inherit_today(state, today_str):
    """state 里的计数能否继承到今日（只按日期判断）。"""
    if not state:
        return False
    return state.get("date") == today_str
