# -*- coding: utf-8 -*-
"""C 模块纯计算逻辑（对应 docs/12-keyboard.md §3、§4、§5.3）。

单一事实来源:
    计数只存在于 key_counts（键名 -> 次数）。
    press_total 与 9 个类别一律由 derived_totals() 现算，不存储、不缓存。

硬约束:
    - 不 import 任何 Win32 绑定
    - 不读文件、不取系统时间（时间由参数 ts 传入）
    - vk 在 key_name() 内转成键名后即丢弃（隐私边界 §1.2）
"""

from collections import deque

CATEGORIES = ("alpha", "digit", "numpad", "punct", "modifier",
              "function", "navigation", "system", "other")

KPM_WINDOW_S = 60.0

# --------------------------------------------------------------------------
# 键名表（VK -> 键名）。未收录的 VK 返回 None，即不采集
# --------------------------------------------------------------------------
_NAMED_VKS = {
    # 编辑 / 空白
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x1B: "Esc", 0x20: "Space",
    # 修饰键：只收左右专用键（0xA0-0xA5）
    # 通用键 0x10/0x11/0x12 与专用键在 Windows 上同一帧同时置位，收进来会把
    # 一次物理按下记成两次（CR-keyboard-002 裁决 2，白名单 114 → 111）
    0xA0: "LShift", 0xA1: "RShift", 0xA2: "LCtrl", 0xA3: "RCtrl", 0xA4: "LAlt", 0xA5: "RAlt",
    0x5B: "LWin", 0x5C: "RWin",
    # 导航
    0x25: "Left", 0x26: "Up", 0x27: "Right", 0x28: "Down",
    0x21: "PgUp", 0x22: "PgDn", 0x23: "End", 0x24: "Home",
    0x2D: "Ins", 0x2E: "Del",
    # 系统
    0x14: "Caps", 0x90: "Num", 0x91: "Scroll", 0x13: "Pause", 0x2C: "PrtSc",
    0x5D: "Menu",
    # 标点
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/", 0xC0: "`",
    0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'", 0xDF: "OEM_8",
}

_PUNCT_NAMES = {";", "=", ",", "-", ".", "/", "`", "[", "\\", "]", "'", "OEM_8",
                "Space", "Enter", "Tab", "Backspace", "Esc"}
# 含已停采的通用键 Shift/Ctrl/Alt：历史 CSV 里可能已有这些键名，分类映射必须保留，
# 否则旧数据会掉进 other（不迁移数据，只保证旧行仍可归类）
_MODIFIER_NAMES = {"Shift", "Ctrl", "Alt", "LShift", "RShift", "LCtrl",
                   "RCtrl", "LAlt", "RAlt", "LWin", "RWin"}
_NAV_NAMES = {"Left", "Right", "Up", "Down", "Home", "End", "PgUp", "PgDn",
              "Ins", "Del", "Menu"}
_SYSTEM_NAMES = {"Caps", "Num", "Scroll", "Pause", "PrtSc"}


def key_name(vk):
    """VK -> 键名；未收录返回 None。调用方拿到键名后不得再持有 vk。"""
    if 0x41 <= vk <= 0x5A:
        return chr(vk)                      # 大写，不区分 Shift 状态
    if 0x30 <= vk <= 0x39:
        return chr(vk)
    if 0x60 <= vk <= 0x69:
        return "Num%d" % (vk - 0x60)
    if 0x70 <= vk <= 0x87:
        return "F%d" % (vk - 0x6F)
    return _NAMED_VKS.get(vk)


def category_of(key):
    """键名 -> 类别。纯映射：改这里即可重算历史，不涉及数据迁移。"""
    if len(key) == 1:
        if key.isalpha():
            return "alpha"
        if key.isdigit():
            return "digit"
    if key.startswith("Num") and key[3:].isdigit():
        return "numpad"
    if key.startswith("F") and key[1:].isdigit():
        return "function"
    if key in _PUNCT_NAMES:
        return "punct"
    if key in _MODIFIER_NAMES:
        return "modifier"
    if key in _NAV_NAMES:
        return "navigation"
    if key in _SYSTEM_NAMES:
        return "system"
    return "other"


def watched_vks():
    """轮询白名单：显式 111 个，不退化成 0-255 全扫（§5.1、§3.4）。

    26 alpha + 10 digit + 10 numpad + 24 function + 17 标点/编辑
    + 8 修饰（左右专用 + Win）+ 11 导航（含 Menu）+ 5 系统 = 111

    原则：数字跟随键集，不得为了凑数裁掉真实按键。键名必须两两唯一，
    否则两个 VK 会合并成一行（0xC0 与 0xDF 曾同时映射为 "`"）。
    通用修饰键 0x10/0x11/0x12 已移除，见 `_NAMED_VKS` 注释。
    """
    vks = set(range(0x41, 0x5B)) | set(range(0x30, 0x3A)) | set(range(0x60, 0x6A)) | set(range(0x70, 0x88))
    vks |= set(_NAMED_VKS)
    return sorted(vks)


# --------------------------------------------------------------------------
# 计数器（§5.3）
# --------------------------------------------------------------------------
def new_counters():
    """{"key_counts": {}, "active_seconds": 0.0, "peak_kpm": 0, "last_ts": None}"""
    return {"key_counts": {}, "active_seconds": 0.0, "peak_kpm": 0, "last_ts": None}


def new_kpm_queue():
    return deque()


def apply_press(counters, vk, ts, active_gap_s=60.0, kpm_queue=None, track_kpm=True):
    """记一次按下。只维护 key_counts / 活跃时长 / KPM 队列，不维护总数与类别。"""
    name = key_name(vk)
    if name is None:
        return None

    counts = counters["key_counts"]
    counts[name] = counts.get(name, 0) + 1

    last = counters["last_ts"]
    if last is not None:
        gap = ts - last
        if gap > 0:
            counters["active_seconds"] += min(gap, active_gap_s)
    counters["last_ts"] = ts

    if track_kpm and kpm_queue is not None:
        kpm_queue.append(ts)
        while kpm_queue and ts - kpm_queue[0] > KPM_WINDOW_S:
            kpm_queue.popleft()
        if len(kpm_queue) > counters["peak_kpm"]:
            counters["peak_kpm"] = len(kpm_queue)
    return name


def derived_totals(key_counts):
    """派生 press_total 与 9 个类别（§3.2）。禁止把结果写入任何文件。"""
    totals = {name: 0 for name in CATEGORIES}
    total = 0
    for key, count in key_counts.items():
        if count <= 0:
            continue
        total += count
        totals[category_of(key)] += count
    totals["press_total"] = total
    return totals


def merge_key_counts(base, extra):
    """逐键相加（重启继承）。原地更新并返回 base。"""
    for key, count in (extra or {}).items():
        if count > 0:
            base[key] = base.get(key, 0) + int(count)
    return base


def rising_edges(prev_state, curr_state):
    """轮询上升沿判定：上一帧未按下 -> 本帧按下。纯函数，可离线验证。

    `Poller.scan_once` 为了热路径零分配把同样的判定内联了（数组下标比较），
    本函数保留为等价的可读实现与离线基准，两者结果必须一致。
    """
    return [vk for vk, down in curr_state.items() if down and not prev_state.get(vk, False)]


def counters_view(counters):
    """snapshot.today 结构（§5.2）：派生字段 + 节奏指标。"""
    view = derived_totals(counters["key_counts"])
    view["active_min"] = round(float(counters["active_seconds"]) / 60.0, 1)
    view["peak_kpm"] = int(counters["peak_kpm"])
    return view


def reset_counters(counters):
    """清零但保留对象标识。"""
    counters.clear()
    counters.update(new_counters())
    return counters


def counters_to_payload(counters):
    """写入 state.json 的 today/session 段（§6.3）：只有 key_counts 与节奏指标。"""
    return {
        "key_counts": {k: int(v) for k, v in sorted(counters["key_counts"].items()) if v > 0},
        "active_seconds": round(float(counters["active_seconds"]), 1),
        "peak_kpm": int(counters["peak_kpm"]),
    }


def counters_from_payload(payload):
    counters = new_counters()
    if not payload:
        return counters
    merge_key_counts(counters["key_counts"], payload.get("key_counts") or {})
    counters["active_seconds"] = float(payload.get("active_seconds", 0.0))
    counters["peak_kpm"] = int(payload.get("peak_kpm", 0))
    return counters
