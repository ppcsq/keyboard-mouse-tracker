# -*- coding: utf-8 -*-
"""mouse 模块纯计算逻辑（对应 docs/20-mouse.md §3.2 / §3.3 / §3.5 / §4）。

单一事实来源:
    移动：只有 screen_px 与 segments 是事实；screen_m / hand_m 由换算函数在落盘与
          snapshot 时现算（"派生但冻结"——每行用它自己那天的屏幕与 DPI 算，不回算历史）。
    点击：五键次数与 double 是事实；total 只在 snapshot 里现算，不入库。
    滚轮与 hand_counts 在 poll 模式**未采集**，一律 None / 空串，禁止写 0。

硬约束:
    - 不 import 任何 Win32 绑定，不读文件，不取系统时间（时间由参数传入）
    - 段切分、跳变过滤、抖动丢弃的数值行为与 legacy/mouse_tracker_v0.py 完全一致：
      gap_ms=300 切段、max_jump_px=2500 不计距离、min_segment_px=3 视为抖动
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

HAND_MODE_ESTIMATE = "estimate"
HAND_MODE_COUNTS = "counts"


# --------------------------------------------------------------------------
# 移动：段切分（§3.2）
# --------------------------------------------------------------------------
def new_move():
    """移动累计 + 段运行时状态。

    前 5 个键是落盘/展示字段；后 3 个是每帧要用的运行时量，**不落盘**。
    `seg` 只存在于内存：结算后立即丢弃，不留明细（与 legacy 一致）。
    """
    return {
        "screen_px": 0.0,
        "hand_counts": None,      # 未采集；深度学习/原始 counts 模式才填
        "segments": 0,
        "first_move": None,       # datetime
        "last_move": None,        # datetime
        # -- 运行时（不落盘）--
        "seg": None,              # {"start": datetime, "end": datetime, "px": float}
        "last_pos": None,         # 上一帧光标坐标 (x, y)
        "last_move_ts": None,     # 上一帧计入距离的单调时间戳
    }


def finalize_segment(move, min_segment_px=3.0):
    """结算当前段：段内累计 < min_segment_px 视为抖动，整段不入账。

    返回是否入账。数值行为与 legacy `_finalize_segment()` 一致。
    """
    seg = move["seg"]
    move["seg"] = None
    if seg is None:
        return False
    px = seg["px"]
    if px < min_segment_px:
        return False
    move["screen_px"] += px
    move["segments"] += 1
    if move["first_move"] is None:
        move["first_move"] = seg["start"]
    move["last_move"] = seg["end"]
    return True


def apply_move(move, pos, mono_ts, wall_ts, gap_s=0.3,
               max_jump_px=2500.0, min_segment_px=3.0):
    """处理一帧光标位置。原地更新 move，返回本帧是否计入距离。

    - 首帧（last_pos 为 None）只记录位置，不产生距离
    - 位移 > max_jump_px：视为瞬移，**不计距离**，但 last_pos 已更新，且当前段结束
    - 与上一计入帧的间隔 > gap_s：结束当前段，开始新段
    `pos is None`（GetCursorPos 失败）由调用方处理，不进本函数。
    """
    prev = move["last_pos"]
    move["last_pos"] = (pos[0], pos[1])
    if prev is None:
        return False

    dx = pos[0] - prev[0]
    dy = pos[1] - prev[1]
    if dx == 0 and dy == 0:
        return False

    step = math.hypot(dx, dy)
    if step > max_jump_px:
        finalize_segment(move, min_segment_px)
        return False

    seg = move["seg"]
    last_ts = move["last_move_ts"]
    if seg is not None and last_ts is not None and (mono_ts - last_ts) > gap_s:
        finalize_segment(move, min_segment_px)
        seg = move["seg"]

    if seg is None:
        seg = {"start": wall_ts, "end": wall_ts, "px": 0.0}
        move["seg"] = seg
    seg["px"] += step
    seg["end"] = wall_ts
    move["last_move_ts"] = mono_ts
    return True


def drop_position(move):
    """光标读取失败：跳过本帧并把 last_pos 置空。

    与 legacy 一致（`self._last_pos = None`）。若保留旧坐标，恢复瞬间会算出一大段
    假位移（用户锁屏期间动过鼠标）；置空后恢复的第一帧只记录位置。
    """
    move["last_pos"] = None


# --------------------------------------------------------------------------
# 点击：上升沿 + 双击状态机（§3.3）
# --------------------------------------------------------------------------
def new_click():
    return {
        "counts": {name: 0 for name in CLICK_KEYS},
        "double": 0,
        "wheel": None,            # poll 模式未采集，恒 None
        "first_click": None,      # datetime
        "last_click": None,       # datetime
        # -- 双击配对状态（不落盘）--
        "armed": {name: False for name in CLICK_KEYS},
        "last_down": {name: None for name in CLICK_KEYS},
    }


def rising_edges(prev_states, curr_states):
    """上升沿：上一帧未按下 -> 本帧按下。返回按键下标列表（纯比较，无系统调用）。"""
    return [i for i, down in enumerate(curr_states) if down and not prev_states[i]]


def apply_clicks(click, indexes, mono_ts, wall_ts, window_s):
    """记一次（或多次）按下。只维护内存计数，返回本次命中的键名列表。

    双击状态机（`armed`）保证**三击只计 1 次 double**：
        第 1 击：armed=False -> armed=True
        第 2 击：armed=True 且间隔在窗口内 -> double+1，armed=False
        第 3 击：armed=False -> armed=True（不再 +1）
    """
    hit = []
    for idx in indexes:
        name = CLICK_KEYS[idx]
        click["counts"][name] += 1
        hit.append(name)
        if click["first_click"] is None:
            click["first_click"] = wall_ts
        click["last_click"] = wall_ts

        last = click["last_down"].get(name)
        if click["armed"].get(name) and last is not None and \
                0.0 <= (mono_ts - last) < window_s:
            click["double"] += 1
            click["armed"][name] = False
        else:
            click["armed"][name] = True
        click["last_down"][name] = mono_ts
    return hit


# --------------------------------------------------------------------------
# 换算（§3.5，与 legacy 完全一致）
# --------------------------------------------------------------------------
def screen_meters(screen_px, mm_per_px):
    """屏幕行程（米）。mm_per_px 来自 platform_win.screen.ScreenInfo。"""
    return float(screen_px) * float(mm_per_px) / 1000.0


def hand_meters_estimate(screen_px, mouse_dpi, pointer_scale=1.0):
    """估算模式手部距离：screen_px * 2.54 / (dpi * scale) / 100。

    等价于 legacy 的 px * 0.0254 / dpi（scale=1 时）。
    """
    dpi = float(mouse_dpi) if float(mouse_dpi or 0) > 0 else FALLBACK_DPI
    scale = float(pointer_scale) if float(pointer_scale or 0) > 0 else 1.0
    return float(screen_px) * 2.54 / (dpi * scale) / 100.0


def hand_meters_counts(hand_counts, mouse_dpi):
    """高精度模式手部距离：counts * 0.0254 / dpi。"""
    if hand_counts is None:
        return None
    dpi = float(mouse_dpi) if float(mouse_dpi or 0) > 0 else FALLBACK_DPI
    return float(hand_counts) * 0.0254 / dpi


def click_total(click):
    """五键之和（派生值，只出现在 snapshot，不入库）。"""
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


def move_view(move, mm_per_px, mouse_dpi, pointer_scale, hand_mode):
    """snapshot.today.move / session.move（§6）。"""
    px = float(move["screen_px"])
    if hand_mode == HAND_MODE_COUNTS:
        hand_m = hand_meters_counts(move["hand_counts"], mouse_dpi)
    else:
        hand_m = hand_meters_estimate(px, mouse_dpi, pointer_scale)
    return {
        "screen_px": round(px, 1),
        "screen_m": round(screen_meters(px, mm_per_px), 3),
        "hand_m": None if hand_m is None else round(hand_m, 3),
        "hand_mode": hand_mode,
        "segments": int(move["segments"]),
    }


def click_view(click):
    """snapshot.today.click / session.click（§6）。wheel 未采集 -> None。"""
    view = {name: int(click["counts"][name]) for name in CLICK_KEYS}
    view["double"] = int(click["double"])
    view["wheel"] = None if click["wheel"] is None else int(click["wheel"])
    view["total"] = click_total(click)
    return view


def move_payload(move):
    """写入 state.json 的 move 段（§4.2）。hand_counts 未采集写 None，不写 0。"""
    counts = move["hand_counts"]
    return {
        "screen_px": round(float(move["screen_px"]), 3),
        "hand_counts": None if counts is None else round(float(counts), 3),
        "segments": int(move["segments"]),
        "first_move": hms(move["first_move"]),
        "last_move": hms(move["last_move"]),
    }


def click_payload(click):
    payload = {name: int(click["counts"][name]) for name in CLICK_KEYS}
    payload["double"] = int(click["double"])
    payload["wheel"] = None if click["wheel"] is None else int(click["wheel"])
    payload["first_click"] = hms(click["first_click"])
    payload["last_click"] = hms(click["last_click"])
    return payload


def move_from_payload(payload):
    move = new_move()
    if not payload:
        return move
    move["screen_px"] = float(payload.get("screen_px") or 0.0)
    counts = payload.get("hand_counts")
    move["hand_counts"] = None if counts in (None, "") else float(counts)
    move["segments"] = int(payload.get("segments") or 0)
    return move


def click_from_payload(payload):
    click = new_click()
    if not payload:
        return click
    for name in CLICK_KEYS:
        click["counts"][name] = int(payload.get(name) or 0)
    click["double"] = int(payload.get("double") or 0)
    wheel = payload.get("wheel")
    click["wheel"] = None if wheel in (None, "") else int(wheel)
    return click


# --------------------------------------------------------------------------
# 重启继承（§4.2 末段）：逐项相加，未采集项不参与
# --------------------------------------------------------------------------
def merge_move(base, extra):
    """把 extra 并入 base（原地）。hand_counts 为 None 的一侧不参与累加。"""
    base["screen_px"] += float(extra.get("screen_px") or 0.0)
    base["segments"] += int(extra.get("segments") or 0)
    if extra.get("hand_counts") is not None:
        if base["hand_counts"] is None:
            base["hand_counts"] = float(extra["hand_counts"])
        else:
            base["hand_counts"] += float(extra["hand_counts"])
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
    base["double"] += int(extra.get("double") or 0)
    first = extra.get("first_click")
    last = extra.get("last_click")
    if first is not None and (base["first_click"] is None or first < base["first_click"]):
        base["first_click"] = first
    if last is not None and (base["last_click"] is None or last > base["last_click"]):
        base["last_click"] = last
    return base


def reset_move(move):
    """跨天清零：保留 last_pos（避免新一天第一帧算假位移），其余归零。"""
    last_pos = move["last_pos"]
    move.clear()
    move.update(new_move())
    move["last_pos"] = last_pos
    return move


def reset_click(click):
    """跨天清零：双击配对状态一并清空，避免跨零点凑成一次双击。"""
    click.clear()
    click.update(new_click())
    return click


def is_empty(move, click):
    """空日判定（§8）：当日 screen_px == 0 且无点击 -> 不产生任何行。"""
    if click is None:
        return float(move["screen_px"]) <= 0.0
    return float(move["screen_px"]) <= 0.0 and click_total(click) <= 0


def has_activity(move, click):
    """今日是否有任何可入账的动作（用于"启动即落盘"的取舍）。"""
    if move is not None and float(move["screen_px"]) > 0.0:
        return True
    if click is not None and click_total(click) > 0:
        return True
    return False
