# -*- coding: utf-8 -*-
"""mouse 模块纯计算逻辑（对应 docs/20-mouse.md）。

单一事实来源:
    移动：move_px 是事实；screen_m 由换算函数在落盘与 snapshot 时现算
          （"派生但冻结"——每行用它自己那天的屏幕尺寸算，不回算历史）。
          不估算手部距离：DPI 系统不可查、指针加速是非线性的，估算值误差可达 ±50%，
          界面上多一个不可信的数字只是噪音。
    点击：五键次数是唯一事实；total 是五键之和，只在落盘与 snapshot 现算。
          **不区分单击/双击**（2026-12-11 用户裁定）：一次按下就是一次点击，
          Windows 语义上的双击只是两次相隔很短的按下，没有额外信息。
    分桶：15 分钟桶号由本地时间的 hour*60+minute 算（不用 timestamp()//900，非整
          15 分钟偏移的时区会错位）。与 keyboard 同算法，但**各自实现**，不跨模块 import。

硬约束:
    - 不 import 任何 Win32 绑定，不读文件，不取系统时间（时间由参数传入）
    - 距离逐帧累加，只保留跳变过滤：单帧位移 > max_jump_px 既不计距离也不计入桶
      （防锁屏/UAC 恢复时的假位移）
    - 本文件的所有函数都可在离线测试中直接调用，不依赖线程与落盘
"""

import math

# 五个鼠标按键（顺序与 MOUSE_VKS 严格一一对应，落盘列名同此顺序）
CLICK_KEYS = ("left", "right", "middle", "x1", "x2")
# 0x01 左 / 0x02 右 / 0x04 中 / 0x05 侧1 / 0x06 侧2
MOUSE_VKS = (0x01, 0x02, 0x04, 0x05, 0x06)

MM_PER_INCH = 25.4
INCH_MM = 25.4
FALLBACK_DPI = 1000.0                 # mouse_dpi 非法时的兜底
FALLBACK_MM_PER_PX = INCH_MM / 96.0   # ScreenInfo 不可用时的 96 DPI 兜底

BUCKET_MINUTES = 15
BUCKETS_PER_DAY = 24 * 60 // BUCKET_MINUTES      # 96


# --------------------------------------------------------------------------
# 移动：逐帧累加 + 跳变过滤
# --------------------------------------------------------------------------
def new_move():
    """移动累计。

    前 4 个键是落盘/展示字段；`last_pos` 是每帧要用的运行时量，**不落盘**。
    """
    return {
        "move_px": 0.0,
        "hand_counts": 0.0,       # Raw Input 硬件计数；未开启时恒为 0
        "first_move": None,       # datetime
        "last_move": None,        # datetime
        # -- 运行时（不落盘）--
        "last_pos": None,         # 上一帧光标坐标 (x, y)
    }


def apply_move(move, pos, wall_ts, max_jump_px=2500.0):
    """处理一帧光标位置，返回本帧计入的位移（px）；未计入返回 0.0。

    - 首帧（last_pos 为 None）只记录位置，不产生距离
    - 位移 > max_jump_px：视为瞬移，**既不计距离也不计入桶**，但 last_pos 已更新
    `pos is None`（GetCursorPos 失败）由调用方 drop_position 处理，不进本函数。
    """
    prev = move["last_pos"]
    move["last_pos"] = (pos[0], pos[1])
    if prev is None:
        return 0.0

    step = math.hypot(pos[0] - prev[0], pos[1] - prev[1])
    if step <= 0.0 or step > max_jump_px:
        return 0.0

    move["move_px"] += step
    if move["first_move"] is None:
        move["first_move"] = wall_ts
    move["last_move"] = wall_ts
    return step


def drop_position(move):
    """光标读取失败：跳过本帧并把 last_pos 置空。

    若保留旧坐标，恢复瞬间会算出一大段假位移（用户锁屏期间动过鼠标）；
    置空后恢复的第一帧只记录位置。
    """
    move["last_pos"] = None


# --------------------------------------------------------------------------
# 分桶（§3：15 分钟一格，0..95）
# --------------------------------------------------------------------------
def new_bucket():
    """一个桶的累加值。click_total 与 move_px 分别累加，互不影响。"""
    return {"click_total": 0, "move_px": 0.0}


def bucket_of(dt, minutes=BUCKET_MINUTES):
    """本地时间 -> 桶号。用 hour*60+minute，时区偏移非整 15 分钟也不会错位。"""
    return (dt.hour * 60 + dt.minute) // minutes


def bucket_label(index, minutes=BUCKET_MINUTES):
    """桶号 -> "HH:MM"（桶起点）。"""
    start = index * minutes
    return "%02d:%02d" % (start // 60, start % 60)


def bucket_index(label, minutes=BUCKET_MINUTES):
    """"HH:MM" -> 桶号；非法返回 None（重启读回分桶时用）。"""
    if not label:
        return None
    try:
        hh, mm = (int(x) for x in str(label).split(":"))
    except (ValueError, TypeError):
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return (hh * 60 + mm) // minutes


# --------------------------------------------------------------------------
# 点击：上升沿
# --------------------------------------------------------------------------
def new_click():
    """五键计数。不区分单击/双击，没有配对状态。"""
    return {"counts": {name: 0 for name in CLICK_KEYS}}


def rising_edges(prev_states, curr_states):
    """上升沿：上一帧未按下 -> 本帧按下。返回按键下标列表（纯比较，无系统调用）。"""
    return [i for i, down in enumerate(curr_states) if down and not prev_states[i]]


def apply_clicks(click, indexes):
    """记一次（或多次）按下。只维护内存计数，返回本次命中的键名列表。"""
    hit = []
    for idx in indexes:
        name = CLICK_KEYS[idx]
        click["counts"][name] += 1
        hit.append(name)
    return hit


# --------------------------------------------------------------------------
# 换算
# --------------------------------------------------------------------------
def screen_meters(move_px, mm_per_px):
    """屏幕行程（米）。mm_per_px 来自 platform_win.screen.ScreenInfo。"""
    return float(move_px) * float(mm_per_px) / 1000.0


def counts_to_meters(counts, mouse_dpi):
    """Raw Input 硬件位移 -> 手部行程（米）。1 英寸 = dpi 个 counts。

        meters = counts / dpi × 25.4 / 1000

    只服务 Raw Input 模式。手部距离不做估算：DPI 不可查、指针加速非线性，
    估算值误差可达 ±50%，不如不给。
    """
    dpi = float(mouse_dpi) if float(mouse_dpi or 0) > 0 else FALLBACK_DPI
    return float(counts) / dpi * MM_PER_INCH / 1000.0


def click_total(click):
    """五键之和（派生值，不是独立事件）。"""
    return sum(int(v) for v in click["counts"].values())


# --------------------------------------------------------------------------
# 视图与载荷
# --------------------------------------------------------------------------
def hms(value):
    """datetime -> "HH:MM:SS"；None -> ""。只在落盘/snapshot 调用，热路径禁止。"""
    if value is None:
        return ""
    try:
        return value.strftime("%H:%M:%S")
    except (AttributeError, ValueError):
        return ""


def move_view(move, mm_per_px, buckets_active, hand_m=None):
    """snapshot.today.move。

    hand_m：手部行程（米）。None 表示**未采集**（Raw Input 未开启），此时该键
    不出现在字段集合里——UI 据此整段隐藏，而不是显示 0 或 "—"。
    buckets_active：分桶关时 None（未采集），开时是非零桶数（0 表示观测到 0）。
    """
    px = float(move["move_px"])
    view = {
        "move_px": round(px, 1),
        "screen_m": round(screen_meters(px, mm_per_px), 3),
        "buckets_active": buckets_active,
    }
    if hand_m is not None:
        view["hand_m"] = round(float(hand_m), 3)
    return view


def click_view(click):
    """snapshot.today.click。"""
    view = {name: int(click["counts"][name]) for name in CLICK_KEYS}
    view["total"] = click_total(click)
    return view


def move_payload(move):
    """写入 state.json 的 move 段。"""
    return {
        "move_px": round(float(move["move_px"]), 3),
        "hand_counts": round(float(move["hand_counts"]), 3),
        "first_move": hms(move["first_move"]),
        "last_move": hms(move["last_move"]),
    }


def click_payload(click):
    return {name: int(click["counts"][name]) for name in CLICK_KEYS}


def move_from_payload(payload):
    move = new_move()
    if not payload:
        return move
    move["move_px"] = float(payload.get("move_px") or 0.0)
    move["hand_counts"] = float(payload.get("hand_counts") or 0.0)
    return move


def click_from_payload(payload):
    click = new_click()
    if not payload:
        return click
    for name in CLICK_KEYS:
        click["counts"][name] = int(payload.get(name) or 0)
    return click


# --------------------------------------------------------------------------
# 重启继承：逐项相加
# --------------------------------------------------------------------------
def merge_move(base, extra):
    """把 extra 并入 base（原地）。"""
    base["move_px"] += float(extra.get("move_px") or 0.0)
    base["hand_counts"] += float(extra.get("hand_counts") or 0.0)
    first = extra.get("first_move")
    last = extra.get("last_move")
    if first is not None and (base["first_move"] is None or first < base["first_move"]):
        base["first_move"] = first
    if last is not None and (base["last_move"] is None or last > base["last_move"]):
        base["last_move"] = last
    return base


def merge_click(base, extra):
    for name in CLICK_KEYS:
        base["counts"][name] += int(extra["counts"].get(name) or 0)
    return base


def reset_move(move):
    """跨天清零：保留 last_pos（避免新一天第一帧算假位移），其余归零。"""
    last_pos = move["last_pos"]
    move.clear()
    move.update(new_move())
    move["last_pos"] = last_pos
    return move


def reset_click(click):
    """跨天清零：五键计数归零。"""
    click.clear()
    click.update(new_click())
    return click


def is_empty(move, click):
    """空日判定：当日 move_px == 0 且无点击 -> 不产生任何行。"""
    if click is None:
        return float(move["move_px"]) <= 0.0
    return float(move["move_px"]) <= 0.0 and click_total(click) <= 0


def has_activity(move, click):
    """今日是否有任何可入账的动作（用于"启动即落盘"的取舍）。"""
    if move is not None and float(move["move_px"]) > 0.0:
        return True
    if click is not None and click_total(click) > 0:
        return True
    return False
