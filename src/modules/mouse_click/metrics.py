# -*- coding: utf-8 -*-
"""B 模块纯计算逻辑（对应 docs/11-mouse-click.md §3.1、§3.2、§4.2）。

硬约束:
    - 不 import 任何 Win32 绑定
    - 不读文件、不取系统时间（ts 由参数传入）
    - 不保留任何坐标信息

滚轮口径（§3.4）:
    poll 模式下 wheel 恒为 None（"未采集"），不得写 0。
    0 表示"采集到了，今天确实没滚"，None 表示"没采"，二者不可混用。
"""

# --------------------------------------------------------------------------
# 按键分类（§2.2 / §3.1）
# --------------------------------------------------------------------------
BUTTONS = ("left", "right", "middle", "x1", "x2")

VK_TO_BUTTON = {
    0x01: "left",
    0x02: "right",
    0x04: "middle",
    0x05: "x1",
    0x06: "x2",
}

# 允许 hook 模式传来的字符串名（架构 §5.2 ButtonEvent.button）
_NAME_TO_BUTTON = {
    "left": "left", "lbutton": "left", "vkm_lbutton": "left",
    "right": "right", "rbutton": "right", "vkm_rbutton": "right",
    "middle": "middle", "mbutton": "middle", "vkm_mbutton": "middle",
    "x1": "x1", "xbutton1": "x1", "vkm_xbutton1": "x1",
    "x2": "x2", "xbutton2": "x2", "vkm_xbutton2": "x2",
}

# 双击状态（§3.2）：_dbl[button] = ("wait", ts) 或 ("cool", until_ts)
_WAIT = "wait"
_COOL = "cool"


def watched_vks():
    """poll 模式需要轮询的 VK 白名单（§2.2，显式列出 5 个，不全扫）。"""
    return sorted(VK_TO_BUTTON)


def classify_button(source):
    """把 VK 码或键名归一为 "left"/"right"/"middle"/"x1"/"x2"/"other"。"""
    if isinstance(source, int):
        return VK_TO_BUTTON.get(source, "other")
    if isinstance(source, str):
        return _NAME_TO_BUTTON.get(source.strip().lower(), "other")
    return "other"


def rising_edges(prev_state, curr_state):
    """轮询模式的上升沿判定：上一帧未按下 → 本帧按下。

    prev_state / curr_state 为 {vk: bool}；不修改入参，返回新按下的 vk 列表。
    """
    pressed = []
    for vk, down in curr_state.items():
        if down and not prev_state.get(vk, False):
            pressed.append(vk)
    return pressed


# --------------------------------------------------------------------------
# 计数器（§4.1 today/session 结构）
# --------------------------------------------------------------------------
def new_counters():
    """全零计数器。apply_down 原地更新。

    wheel 初值为 None —— poll 模式"未采集"，不是 0（§3.4）。
    _dbl 为双击状态机，非持久化字段，counters_view / counters_to_payload 不导出。
    """
    counters = {name: 0 for name in BUTTONS}
    counters["double"] = 0
    counters["wheel"] = None
    counters["_dbl"] = {}
    return counters


def is_double_click(prev_ts, curr_ts, window_s):
    """两次 down 是否构成双击（间隔 <= 窗口，且时间不倒流）。"""
    if prev_ts is None or curr_ts is None:
        return False
    gap = curr_ts - prev_ts
    return 0.0 <= gap <= window_s


def apply_down(counters, button, ts, window_s=0.5):
    """记一次按下（原地更新，返回 None）。

    计数（§3.1）: 只有 down 计数，该次按下无论是否配对都 +1。
    双击（§3.2）: 状态机保证"一个双击序列只产出 1 次 double"，
        三击（@0/@200/@400）只计 1 次；不同按键各自独立配对。
    """
    name = classify_button(button)
    if name == "other":
        return None

    counters[name] = counters.get(name, 0) + 1
    _update_double(counters, name, ts, window_s)
    return None


def _update_double(counters, name, ts, window_s):
    states = counters.setdefault("_dbl", {})
    state = states.get(name)

    if state and state[0] == _COOL:
        if ts < state[1]:
            return                          # 双击已产出，本序列内不再配对
        state = None
        states[name] = None

    if state and state[0] == _WAIT:
        if is_double_click(state[1], ts, window_s):
            counters["double"] = counters.get("double", 0) + 1
            states[name] = (_COOL, ts + window_s)
            return
        # 超窗：本次按下重新开一个等待，不产出 double

    states[name] = (_WAIT, ts)


def apply_wheel(counters, steps):
    """记滚轮格数（仅 hook 模式可达；poll 模式不会调用）。

    从 None（未采集）进入有值状态时先归 0，之后才是真实累加。
    """
    if counters.get("wheel") is None:
        counters["wheel"] = 0
    counters["wheel"] += int(steps)
    return None


# --------------------------------------------------------------------------
# 视图与序列化（§4.1 / §6.2）
# --------------------------------------------------------------------------
def total_clicks(counters):
    return sum(int(counters.get(name, 0)) for name in BUTTONS)


def counters_view(counters):
    """转成 snapshot.today 结构。wheel 原样透传（poll 下为 None）。"""
    view = {name: int(counters.get(name, 0)) for name in BUTTONS}
    view["double"] = int(counters.get("double", 0))
    view["wheel"] = counters.get("wheel")
    view["total"] = total_clicks(counters)
    return view


def counters_to_payload(counters):
    """写入 state.json 的结构。wheel 为 None 时写 JSON null（§3.4）。"""
    return counters_view(counters)


def counters_from_payload(payload):
    counters = new_counters()
    if not payload:
        return counters
    for name in BUTTONS:
        counters[name] = int(payload.get(name, 0))
    counters["double"] = int(payload.get("double", 0))
    wheel = payload.get("wheel", None)
    counters["wheel"] = None if wheel in (None, "") else int(wheel)
    return counters


def merge_counters(base, extra):
    """累加（原地），用于重启继承。wheel 的 None 语义在合并时保持。"""
    if not extra:
        return base
    for name in BUTTONS:
        base[name] = int(base.get(name, 0)) + int(extra.get(name, 0))
    base["double"] = int(base.get("double", 0)) + int(extra.get("double", 0))
    values = [v for v in (base.get("wheel"), extra.get("wheel")) if v is not None]
    base["wheel"] = sum(int(v) for v in values) if values else None
    return base


def reset_counters(counters):
    """清零但保留对象标识；双击配对状态同时清空（跨天不跨日配对，§5）。"""
    counters.clear()
    counters.update(new_counters())
    return counters
