# -*- coding: utf-8 -*-
"""C 模块纯计算逻辑（对应 docs/12-keyboard.md §3、§4、§5.3）。

单一事实来源:
    计数只存在于 key_counts（键名 -> 次数）。
    press_total 与 9 个类别一律由 derived_totals() 现算，不存储、不缓存。
    15 分钟分桶只保存「桶号 -> 次数」，与键名明细互不关联。

硬约束:
    - 不 import 任何 Win32 绑定
    - 不读文件、不取系统时间（时间由参数传入）
    - vk 在 key_name() 内转成键名后即丢弃（隐私边界 §1.2）
"""

CATEGORIES = ("alpha", "digit", "numpad", "punct", "modifier",
              "function", "navigation", "system", "other")

BUCKET_MINUTES = 15

# --------------------------------------------------------------------------
# 键名表（VK -> 键名）。未收录的 VK 返回 None，即不采集
# --------------------------------------------------------------------------
# 小键盘：Num0–Num9 加五个运算符。原先只取了 range(0x60, 0x6A)，正好停在
# Num9，把挨着的加减乘除点截掉了——它们不是采不到，是名单漏了。
# 0x6C (VK_SEPARATOR) 不收：104 布局上没有这个键，主流键盘也不上报。
NUMPAD_VKS = frozenset(set(range(0x60, 0x70)) - {0x6C})

_NAMED_VKS = {
    # 小键盘运算符。必须带 Num 前缀：叫 "-" 会与主键区 0xBD 合并成一行，
    # 图上看着正常，次数却是两个键之和（0xC0 与 0xDF 曾同时映射为 "`"，
    # 同一类错误）。0x6F 尤其注意：key_name 里 F 区是 0x70 起算，
    # 0x6F 落在区间外才不会变成 "F0"。
    0x6A: "Num*", 0x6B: "Num+", 0x6D: "Num-", 0x6E: "Num.", 0x6F: "Num/",
    # 编辑 / 空白
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x1B: "Esc", 0x20: "Space",
    # 修饰键：只收左右专用键（0xA0-0xA5）
    # 通用键 0x10/0x11/0x12 与专用键在 Windows 上同一帧同时置位，收进来会把
    # 一次物理按下记成两次（通用键与左右专用键同时为真，白名单 111）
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
    if key.startswith("Num") and len(key) > 3:
        return "numpad"          # Num0–Num9 与 Num* Num+ Num- Num. Num/；"Num" 本身归 system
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

    26 alpha + 10 digit + 15 numpad + 24 function + 17 标点/编辑
    + 8 修饰（左右专用 + Win）+ 11 导航（含 Menu）+ 5 系统 = 116

    原则：数字跟随键集，不得为了凑数裁掉真实按键。键名必须两两唯一，
    否则两个 VK 会合并成一行（0xC0 与 0xDF 曾同时映射为 "`"）。
    通用修饰键 0x10/0x11/0x12 已移除，见 `_NAMED_VKS` 注释。
    """
    vks = set(range(0x41, 0x5B)) | set(range(0x30, 0x3A)) | set(range(0x70, 0x88))
    vks |= set(NUMPAD_VKS)
    vks |= set(_NAMED_VKS)
    return sorted(vks)


# --------------------------------------------------------------------------
# 计数器（§5.3）
# --------------------------------------------------------------------------
def new_counters():
    """{"key_counts": {}}。活跃时长与峰值不落盘，改由分桶派生。"""
    return {"key_counts": {}}


def apply_press(counters, vk, ts=None):
    """记一次按下。只维护 key_counts，不维护总数与类别。

    `ts` 已不参与任何指标（活跃时长与峰值已删除），
    保留形参只是让调用方签名不变；不得据此推断活跃时长。
    """
    name = key_name(vk)
    if name is None:
        return None

    counts = counters["key_counts"]
    counts[name] = counts.get(name, 0) + 1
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
    """snapshot.today 结构（§5.2）：只有派生字段。

    `buckets_active` 由 module 追加（它依赖开关与桶字典，不属于纯计数）。
    """
    return derived_totals(counters["key_counts"])


def reset_counters(counters):
    """清零但保留对象标识。"""
    counters.clear()
    counters.update(new_counters())
    return counters


def counters_to_payload(counters):
    """写入 state.json 的 today 段（§6.3）：只有 key_counts。"""
    return {
        "key_counts": {k: int(v) for k, v in sorted(counters["key_counts"].items()) if v > 0},
    }


def counters_from_payload(payload):
    counters = new_counters()
    if not payload:
        return counters
    merge_key_counts(counters["key_counts"], payload.get("key_counts") or {})
    return counters


# --------------------------------------------------------------------------
# 15 分钟分桶
# --------------------------------------------------------------------------
def bucket_of(dt):
    """本地时间 -> 桶号 0..95。

    用 hour*60+minute 而不是 timestamp()//900：后者在 UTC+5:45 这类
    非整 15 分钟偏移的时区会整体错位。
    """
    return (dt.hour * 60 + dt.minute) // BUCKET_MINUTES


def bucket_label(index):
    """桶号 -> "HH:MM"（00:00 / 00:15 / ... / 23:45）。"""
    return "%02d:%02d" % (index * BUCKET_MINUTES // 60, index * BUCKET_MINUTES % 60)


def bucket_index(label):
    """"HH:MM" -> 桶号；非法返回 None（重启读回分桶时用）。"""
    if not label:
        return None
    try:
        hh, mm = (int(x) for x in str(label).split(":"))
    except (ValueError, TypeError):
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return (hh * 60 + mm) // BUCKET_MINUTES


def bump_bucket(buckets, dt, n=1):
    """把一次事件累加到 dt 所属的桶，返回桶号。纯整数运算。"""
    index = bucket_of(dt)
    buckets[index] = buckets.get(index, 0) + n
    return index
