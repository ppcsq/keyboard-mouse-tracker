# -*- coding: utf-8 -*-
"""input-tracker 唯一入口（架构 §2、§4、§10）。

职责：
    1. 装配：日志、配置、事件总线、时钟、存储、平台上下文
    2. 加载模块：按注册表惰性导入，缺失的模块跳过并告警，不得阻断启动
    3. 生命周期：start / stop / 暂停 / 恢复 / 跨天广播
    4. 托盘：把各模块 snapshot 转成统一文本模型交给 ui/tray.py

命令行：
    python main.py              # 托盘常驻（正常使用）
    python main.py --probe      # 只读体检：屏幕尺寸、配置、模块可用性
    python main.py --test       # 离线测试（不触碰真实输入）
    python main.py --once       # 启动后打印一次 snapshot 即退出（会写 data/）
    python main.py --report     # 生成当日分桶图表报告（纯读，不采集）
    python main.py --no-tray    # 无界面运行，Ctrl+C 退出
"""

import argparse
import ctypes
import importlib
import os
import sys
import threading
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

ROOT = os.path.dirname(HERE)
DATA_DIR = os.path.join(ROOT, "data")
LOG_DIR = os.path.join(ROOT, "logs")
CONFIG_PATH = os.path.join(ROOT, "config.json")
REPORTS_DIR = os.path.join(ROOT, "reports")

from core import (Clock, Config, EventBus, Storage, setup_logging)         # noqa: E402
from core.errors import normalize_state                                     # noqa: E402
from platform_win import PlatformContext, probe_screen                      # noqa: E402

# 模块注册表：新增模块只改这里，main 与 UI 不改
# 鼠标只有一个实现（mouse，移动 + 点击合并）。旧的 mouse_click 已于 2026-12-11 归档，
# 代码保留在 src/modules/mouse_click/ 但不再加载——两套同时跑会各轮询一遍鼠标按键。
MODULE_REGISTRY = (
    ("mouse", "modules.mouse.module", "MouseModule"),
    ("keyboard", "modules.keyboard.module", "KeyboardModule"),
)

TICK_INTERVAL_S = 2.0          # 一次 tick 做：跨天检查 + 托盘刷新
MUTEX_NAME = "Local\\input-tracker-singleton"


# --------------------------------------------------------------------------
# 格式化（UI 只接收文本，不认识模块字段）
# --------------------------------------------------------------------------
def _say(text):
    """pythonw 下 sys.stdout 为 None，print 会抛 AttributeError 直接弄死进程。"""
    stream = getattr(sys, "stdout", None)
    if stream is not None:
        try:
            print(text)
        except OSError:
            pass


def _num(value):
    """千分位；None 原样返回，UI 据此显示"未采集"。"""
    if value is None:
        return "N/A"
    try:
        return "{:,.0f}".format(float(value))
    except (TypeError, ValueError):
        return str(value)


def _m(value):
    if value is None:
        return "N/A"
    try:
        return "%.1f 米" % float(value)
    except (TypeError, ValueError):
        return str(value)


def _section(title, lines, state):
    return {"title": title, "lines": lines, "state": normalize_state(state)}


def _fmt_mouse(snap):
    """合并后的 mouse 模块（移动 + 点击），对应 docs/20-mouse.md §6。

    只按日统计：不再有「本次开机」段，也不显示「活跃」（2026-12-11 用户裁定）。
    """
    today = snap.get("today") or {}
    move = today.get("move")
    click = today.get("click")

    lines = []
    if move:
        hand = move.get("hand_m")
        if hand is None:
            lines.append("今日 光标行程 %s" % _m(move.get("screen_m")))
        else:
            lines.append("今日 光标行程 %s · 手部 %s"
                         % (_m(move.get("screen_m")), _m(hand)))
    else:
        lines.append("今日 光标行程 未采集")

    if click:
        lines.append("今日 点击 %s 次（左 %s / 右 %s / 中 %s）"
                     % (_num(click.get("total")), _num(click.get("left")),
                        _num(click.get("right")), _num(click.get("middle"))))
    else:
        lines.append("今日 点击 未采集")

    detail = []
    if snap.get("move_state") not in (None, "ok"):
        detail.append("移动 " + str(snap.get("move_state")))
    if snap.get("click_state") not in (None, "ok"):
        detail.append("点击 " + str(snap.get("click_state")))
    if snap.get("state") in ("degraded", "error"):
        detail.append("状态 " + str(snap.get("state")))
    if detail and snap.get("error"):
        lines.append(" · ".join(detail) + "：" + str(snap.get("error")))
    return _section("鼠标", lines, snap.get("state"))


def _fmt_keyboard(snap):
    today = snap.get("today") or {}
    lines = ["今日 按键 %s 次" % _num(today.get("press_total"))]
    if snap.get("state") in ("degraded", "error") and snap.get("error"):
        lines.append("状态 %s：%s" % (snap.get("state"), snap.get("error")))
    return _section("键盘", lines, snap.get("state"))


FORMATTERS = {
    "mouse": _fmt_mouse,
    "keyboard": _fmt_keyboard,
}


# --------------------------------------------------------------------------
# 应用
# --------------------------------------------------------------------------
class App:
    def __init__(self, config, logger, data_dir=DATA_DIR):
        self.cfg = config
        self.logger = logger
        self.data_dir = data_dir
        self.storage = Storage(data_dir)
        self.clock = Clock()
        self.bus = EventBus(logger=logger)
        self.screen = probe_screen()
        self.platform_ctx = PlatformContext(screen=self.screen)
        self.rawinput = None               # high_precision 开启时才建，见 build()

        self.modules = {}
        self.missing = []
        self._order = []
        self._lock = threading.RLock()
        self._paused = bool(config.global_section.get("paused"))
        self._day = self.clock.today()
        self._stop_evt = threading.Event()
        self._ticker = None
        self._tray = None
        self._started = False

    # -- 装配 ------------------------------------------------------------
    def build(self):
        self.storage.ensure()
        for name, module_path, class_name in MODULE_REGISTRY:
            try:
                module = importlib.import_module(module_path)
                cls = getattr(module, class_name)
            except Exception as exc:
                self.missing.append(name)
                self.logger.warning("模块 %s 未就绪，已跳过: %r", name, exc)
                continue

            defaults = cls.default_config()
            section = self.cfg.register_module(name, defaults)
            # 分时段统计是全局开关：注入到模块 cfg，但不写回 config.json
            # （模块仍只读自己的 section，config.json 里只有 global 一份开关）
            module_cfg = dict(section)
            for key in ("bucket_enabled", "bucket_minutes"):
                if key in self.cfg.global_section:
                    module_cfg[key] = self.cfg.global_section[key]
            try:
                instance = cls(cfg=module_cfg, bus=self.bus, clock=self.clock,
                               storage=self.storage, platform_ctx=self.platform_ctx,
                               data_dir=self.data_dir)
            except Exception as exc:
                self.missing.append(name)
                self.logger.error("模块 %s 构造失败: %r", name, exc)
                continue

            self.modules[name] = instance
            self._order.append(name)
            self.logger.info("模块 %s 已装配（%s）", name, self._describe_defaults(section))

        # 手部距离依赖 Raw Input：只在 mouse.high_precision 开启时建，注入平台上下文。
        # 模块只读 platform_ctx.rawinput，符合"模块不得自行安装钩子"的约束。
        if self.cfg.section("mouse").get("high_precision", False):
            from platform_win import RawInputSource
            self.rawinput = RawInputSource()
            self.platform_ctx.rawinput = self.rawinput
        return self

    def _describe_defaults(self, section):
        return "mode=%s" % section.get("mode", "-") if "mode" in section else "默认配置"

    # -- 生命周期 --------------------------------------------------------
    def start(self):
        with self._lock:
            if self._started:
                return
            self._started = True
            if self.rawinput is not None and not self._paused:
                if not self.rawinput.start():
                    self.logger.warning("Raw Input 未就绪（%s），手部距离不统计",
                                        self.rawinput.error)
            for name in self._order:
                if self._paused:
                    break
                try:
                    self.modules[name].start()
                except Exception as exc:
                    self.logger.error("模块 %s 启动失败: %r", name, exc)
            self._day = self.clock.today()

    def stop(self):
        with self._lock:
            self._stop_evt.set()
            for name in reversed(self._order):
                try:
                    self.modules[name].stop()
                except Exception as exc:
                    self.logger.error("模块 %s 停止失败: %r", name, exc)
            if self._ticker is not None:
                self._ticker.join(3.0)
                self._ticker = None
            if self.rawinput is not None:
                self.rawinput.stop()
            self._started = False

    def pause(self):
        """暂停=真正停采集（不再读键盘状态），不是隐藏 UI。"""
        with self._lock:
            if self._paused:
                return
            for name in reversed(self._order):
                try:
                    self.modules[name].stop()
                except Exception as exc:
                    self.logger.error("模块 %s 暂停失败: %r", name, exc)
            self._paused = True
        self.cfg.set_global("paused", True)
        _safe_save(self.cfg, self.logger)

    def resume(self):
        with self._lock:
            if not self._paused:
                return
            if self.rawinput is not None and not self.rawinput.started:
                # 暂停态启动时跳过了 rawinput，恢复时补上；失败由模块自行降级
                self.rawinput.start()
            for name in self._order:
                try:
                    self.modules[name].start()
                except Exception as exc:
                    self.logger.error("模块 %s 恢复失败: %r", name, exc)
            self._paused = False
        self.cfg.set_global("paused", False)
        _safe_save(self.cfg, self.logger)

    @property
    def paused(self):
        return self._paused

    # -- 跨天 ------------------------------------------------------------
    def check_rollover(self):
        """发布 day.rollover。模块自身也有兜底自检，这里是精确入口。"""
        today = self.clock.today()
        if today == self._day:
            return False
        previous = self._day
        self._day = today
        self.logger.info("跨天：%s -> %s", previous, today)
        self.bus.publish("day.rollover", self.clock.now())
        return True

    # -- 展示 ------------------------------------------------------------
    def snapshot_all(self):
        out = {}
        for name in self._order:
            try:
                out[name] = self.modules[name].snapshot()
            except Exception as exc:
                self.logger.error("模块 %s snapshot 失败: %r", name, exc)
                out[name] = {"state": "error", "error": repr(exc)}
        return out

    def ui_model(self):
        """转成 tray 需要的纯文本模型。"""
        snapshot = self.snapshot_all()
        sections = []
        for name in self._order:
            formatter = FORMATTERS.get(name)
            snap = snapshot.get(name) or {}
            if formatter is None:
                sections.append(_section(name, ["（无展示格式）"], snap.get("state")))
                continue
            if self._paused:
                snap = dict(snap)
                snap["state"] = "disabled"
            sections.append(formatter(snap))
        return {
            "tooltip": self._tooltip(snapshot),
            "sections": sections,
            "paused": self._paused,
            "settings": self.settings_model(),
        }

    # -- 设置 ------------------------------------------------------------
    def settings_model(self):
        """托盘可操作的配置项。tray **只按 type 渲染**，不认识任何字段名。

        新增一项只改这里：bool -> 勾选菜单；choice -> 单选子菜单。
        """
        return [
            {"key": "global.bucket_enabled",
             "label": "分时段统计",
             "type": "bool",
             "value": bool(self.cfg.global_section.get("bucket_enabled", False))},
        ]

    def set_setting(self, key, value):
        """托盘回调入口。白名单分发，未知键直接拒绝。"""
        if key == "global.bucket_enabled":
            self.set_bucket_enabled(value)
            return
        raise KeyError("未知设置项: %s" % key)

    def set_bucket_enabled(self, enabled):
        """切换分时段统计：写配置 + 让已装配模块立即生效。

        不重启模块：两个模块都支持中途切换（keyboard 用 property 每次读 cfg，
        mouse 用 `apply_bucket` 重算缓存）。暂停中只写配置，恢复后自然生效。
        """
        enabled = bool(enabled)
        self.cfg.set_global("bucket_enabled", enabled)
        _safe_save(self.cfg, self.logger)
        minutes = self.cfg.global_section.get("bucket_minutes", 15)
        for name in self._order:
            apply_bucket = getattr(self.modules[name], "apply_bucket", None)
            if not callable(apply_bucket):
                continue
            try:
                apply_bucket(enabled, minutes)
            except Exception as exc:
                self.logger.warning("模块 %s 切换分桶失败: %r", name, exc)
        self.logger.info("分时段统计：%s", "开" if enabled else "关")

    def _tooltip(self, snapshot):
        bits = []
        if self._paused:
            bits.append("已暂停")
        kb = (snapshot.get("keyboard") or {}).get("today") or {}
        if kb:
            bits.append("键 %s" % _num(kb.get("press_total")))

        mouse = (snapshot.get("mouse") or {}).get("today") or {}
        if mouse:
            move = mouse.get("move") or {}
            click = mouse.get("click") or {}
            if move:
                bits.append("移 %s" % _m(move.get("screen_m")))
            if click:
                bits.append("点 %s" % _num(click.get("total")))
        if not bits:
            return "input-tracker"
        text = " · ".join(bits)
        return text[:120]

    # -- ticker ----------------------------------------------------------
    def start_ticker(self):
        if self._ticker is not None:
            return
        self._stop_evt.clear()
        self._ticker = threading.Thread(target=self._tick_loop, name="ticker", daemon=True)
        self._ticker.start()

    def _tick_loop(self):
        while not self._stop_evt.wait(TICK_INTERVAL_S):
            try:
                self.check_rollover()
            except Exception as exc:
                self.logger.error("跨天检查失败: %r", exc)
            if self._tray is not None:
                self._tray.refresh()

    # -- 托盘 ------------------------------------------------------------
    def run_tray(self):
        from ui import tray as tray_mod
        actions = {
            "open_dir": self.open_data_dir,
            "report": self.open_report,
            "set_setting": self.set_setting,
            "pause": self.pause,
            "resume": self.resume,
            "quit": self.stop,
        }
        self._tray = tray_mod.TrayApp(self.ui_model, actions, logger=self.logger)
        self.start_ticker()
        self._tray.run()

    def run_headless(self):
        self.start_ticker()
        try:
            while not self._stop_evt.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass

    def open_data_dir(self):
        if sys.platform == "win32":
            os.startfile(self.data_dir)          # noqa: S606
        else:
            self.logger.info("数据目录: %s", self.data_dir)

    # -- 图表 ------------------------------------------------------------
    def flush_modules(self):
        """让各模块立刻落盘。模块没实现 flush() 就跳过，不得阻断。"""
        for name in self._order:
            module = self.modules.get(name)
            flush = getattr(module, "flush", None)
            if not callable(flush):
                continue
            try:
                flush()
            except Exception as exc:
                self.logger.warning("模块 %s 落盘失败: %r", name, exc)

    def open_report(self):
        """生成当日分桶图表并用默认浏览器打开。纯读 data/，不采集。"""
        import report as report_mod
        self.flush_modules()                     # 否则最多看到 10 分钟前的数据
        day = self.clock.today()
        path = report_mod.write_report(self.data_dir, day, REPORTS_DIR)
        self.logger.info("图表报告: %s", path)
        if sys.platform == "win32":
            try:
                os.startfile(path)               # noqa: S606
            except OSError as exc:
                self.logger.warning("打开浏览器失败（%r），报告在 %s", exc, path)
        return path


def _safe_save(config, logger):
    try:
        config.save()
    except Exception as exc:
        logger.warning("配置写回失败: %r", exc)


# --------------------------------------------------------------------------
# 单实例
# --------------------------------------------------------------------------
def acquire_single_instance():
    """同名互斥体。重复启动会导致双倍计数，必须拦下。"""
    if sys.platform != "win32":
        return None
    try:
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return None
        if ctypes.windll.kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
            ctypes.windll.kernel32.CloseHandle(handle)
            return False
        return handle
    except Exception:
        return None


def release_single_instance(handle):
    if handle:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------
def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="input-tracker 输入行为统计")
    parser.add_argument("--probe", action="store_true", help="只读体检，不采集不写盘")
    parser.add_argument("--test", action="store_true", help="离线测试，不触碰真实输入")
    parser.add_argument("--once", action="store_true", help="启动并打印一次后退出")
    parser.add_argument("--report", nargs="?", const="", default=None, metavar="DATE",
                        help="生成分桶图表报告（默认今天，可指定 YYYY-MM-DD）")
    parser.add_argument("--rawinput", nargs="?", const="10", default=None,
                        metavar="SECONDS",
                        help="Raw Input 诊断：采集并打印 counts 与设备清单后退出")
    parser.add_argument("--no-tray", action="store_true", help="无界面运行")
    parser.add_argument("--config", default=CONFIG_PATH, help="配置文件路径")
    parser.add_argument("--verbose", action="store_true", help="输出 debug 日志")
    return parser.parse_args(argv)


def _as_number(value):
    """CSV 单元格 -> 数字；空串 / None / 非法 -> None（未采集不是 0）。"""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _bucket_consistency(storage, day):
    """分桶之和 vs 日表总量，返回 (已核对的面, [(面, 桶和, 日表值)])。

    分桶默认关，没有 *_buckets.csv 不是错误，只报"未核对"。
    只读，不改任何文件。
    """
    def rows(name):
        return [r for r in storage.read_csv(storage.path(name)) if r.get("date") == day]

    def daily_total(name, column):
        for row in rows(name):
            return _as_number(row.get(column))
        return None

    def bucket_sum(rows_, column):
        values = [_as_number(r.get(column)) for r in rows_]
        values = [v for v in values if v is not None]
        return sum(values) if values else None

    checked, problems = [], []

    def compare(face, buckets, daily_name, daily_column, column, tolerance):
        if not buckets:
            return
        checked.append(face)
        summed = bucket_sum(buckets, column)
        total = daily_total(daily_name, daily_column)
        if summed is None or total is None:
            return
        if abs(total - summed) > tolerance:
            problems.append((face, summed, total))

    compare("键盘按键", rows("keyboard_buckets.csv"),
            "keyboard_daily.csv", "press_total", "key_press", 0.0)

    mouse_buckets = rows("mouse_buckets.csv")
    compare("鼠标点击", mouse_buckets, "mouse_daily.csv", "click_total", "click_total", 0.0)
    compare("光标位移", mouse_buckets, "mouse_daily.csv", "move_px", "move_px", 0.5)

    return checked, problems


def cmd_probe(args, cfg, logger):
    app = App(cfg, logger).build()
    print("=" * 58)
    print("屏幕      :", app.screen.describe())
    print("虚拟桌面  : %d×%d, 显示器 %d 台"
          % (app.screen.virtual_width_px, app.screen.virtual_height_px,
             app.screen.monitors))
    print("换算      : %.2f px/cm, 一屏宽 %.3f 米"
          % (app.screen.px_per_cm, app.screen.one_screen_width_m))
    print("配置      :", cfg.path)
    print("数据目录  :", app.data_dir)
    print("已装配    :", ", ".join(app._order) or "（无）")
    if app.missing:
        print("未就绪    :", ", ".join(app.missing), "（对应模块尚未合入）")
    print("配置分段  :", ", ".join(sorted(k for k in cfg.raw if k != "schema_version")))
    print("平台能力  :", app.platform_ctx.describe()["hook_available"])
    high_precision = bool(cfg.section("mouse").get("high_precision", False))
    dpi = cfg.section("mouse").get("mouse_dpi", 1000)
    print("Raw Input :", ("已启用（手部距离按 dpi=%s 换算）" % dpi) if high_precision
          else "未启用（mouse.high_precision=false，不统计手部距离）")

    day = datetime.now().strftime("%Y-%m-%d")
    checked, problems = _bucket_consistency(app.storage, day)
    if not checked:
        print("分桶自检  : 未开启（%s 无分桶文件，不算错误）" % day)
    elif not problems:
        print("分桶自检  : %s 一致（%s）" % (day, " / ".join(checked)))
    else:
        for face, summed, total in problems:
            print("分桶自检  : %s 不一致 —— 桶和 %s ≠ 日表 %s（差 %+g）"
                  % (face, _fmt_number(summed), _fmt_number(total), summed - total))
        print("            ↑ 通常是重启前未读回已落盘的桶，见 docs/12-keyboard.md §6.3")

    print("=" * 58)
    return 1 if problems else 0


def cmd_rawinput(args):
    """Raw Input 诊断：启动采集、按秒打印 counts，结束打印设备清单。

    只读：不写 data/、不抢单实例互斥体、不影响正在运行的托盘。
    """
    from platform_win import RawInputSource

    try:
        duration = max(1.0, float(args.rawinput))
    except (TypeError, ValueError):
        print("秒数应为数字，收到：%r" % (args.rawinput,))
        return 1

    source = RawInputSource()
    if not source.start():
        print("Raw Input 启动失败：%s" % (source.error or "未知原因"))
        return 1

    desc = source.describe()
    print("Raw Input : 已就绪（允许设备 %d 个，过滤 %d 个）"
          % (desc["allowed"], len(desc["filtered"])))
    for name in desc["filtered"]:
        print("            已过滤：%s" % name)
    print("请持续移动鼠标 %d 秒……" % int(duration))

    total = 0.0
    deadline = time.time() + duration
    try:
        while time.time() < deadline:
            time.sleep(1.0)
            step = source.take()
            total += step
            print("  +%-9.0f 累计 %-10.0f counts" % (step, total))
    except KeyboardInterrupt:
        pass
    finally:
        source.stop()

    print("结束      : 累计 %.0f counts" % total)
    if total <= 0:
        print("            ↑ 未收到位移。若鼠标确实动过，说明设备被过滤了——"
              "把上面『已过滤』的名字贴出来，再判断要不要放宽 VIRTUAL_DEVICE_MARKERS")
        return 1
    return 0


def _fmt_number(value):
    return ("%.0f" % value) if float(value).is_integer() else ("%.1f" % value)


def cmd_test(logger):
    import unittest
    tests_dir = os.path.join(HERE, "tests")
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    loader = unittest.TestLoader()
    suite = loader.discover(tests_dir, pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def cmd_once(app, logger):
    app.start()
    time.sleep(1.0)
    snapshot = app.snapshot_all()
    print("=" * 58)
    for name in app._order:
        print("[%s]" % name)
        print(json_dumps(snapshot.get(name)))
    print("=" * 58)
    app.stop()
    return 0


def json_dumps(obj):
    import json
    try:
        return json.dumps(obj, ensure_ascii=False, indent=2)
    except TypeError:
        return repr(obj)


def cmd_report(args):
    """生成分桶图表报告。纯读 data/，不采集、不写盘、不抢单实例互斥体。"""
    import report as report_mod
    day = (args.report or "").strip() or datetime.now().strftime("%Y-%m-%d")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        print("日期格式应为 YYYY-MM-DD，收到：%r" % day)
        return 1
    path = report_mod.write_report(DATA_DIR, day, REPORTS_DIR)
    print("报告已生成：%s" % path)
    return 0


def main(argv=None):
    args = parse_args(argv)
    level = "debug" if args.verbose else None
    logger = setup_logging("debug" if args.verbose else "info", LOG_DIR)
    cfg = Config.load(args.config, logger)

    if args.test:
        return cmd_test(logger)

    if args.probe:
        return cmd_probe(args, cfg, logger)

    if args.report is not None:
        return cmd_report(args)

    if args.rawinput is not None:
        return cmd_rawinput(args)

    handle = None
    if cfg.global_section.get("single_instance", True) and not args.once:
        handle = acquire_single_instance()
        if handle is False:
            logger.warning("已有实例在运行，本次启动退出（避免双倍计数）")
            _say("input-tracker 已在运行。")
            return 2
    try:
        app = App(cfg, logger).build()
        _safe_save(cfg, logger)
        logger.info("启动：模块 %s，缺失 %s", app._order, app.missing)

        app.start()
        try:
            if args.once:
                return cmd_once(app, logger)
            from ui import tray as tray_mod
            if args.no_tray or not tray_mod.available():
                if not args.no_tray:
                    logger.warning("托盘不可用（%r），改为无界面运行", tray_mod.import_error())
                app.run_headless()
            else:
                app.run_tray()
        finally:
            app.stop()
        return 0
    finally:
        release_single_instance(handle)


def _enable_faulthandler():
    """原生崩溃（访问违例、GDI 句柄耗尽、DLL 卸载）不走 excepthook。

    只有 faulthandler 能在进程被内核干掉前把各线程栈写出来，否则又是"什么都没发生"。
    返回的文件对象必须一直持有，被 GC 回收就等于关掉了。
    """
    import faulthandler
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        handle = open(os.path.join(LOG_DIR, "crash.log"), "a",
                      encoding="utf-8", buffering=1)
    except OSError:
        return None
    try:
        faulthandler.enable(file=handle, all_threads=True)
    except (AttributeError, ValueError):
        return handle
    return handle


_CRASH_HANDLE = None


def _run():
    """pythonw 没有控制台，未捕获异常会让进程静默消失、日志里一个字都没有。

    所以入口必须自己兜住：主线程异常、子线程异常、原生崩溃，全部落盘。
    """
    global _CRASH_HANDLE
    _CRASH_HANDLE = _enable_faulthandler()
    logger = setup_logging("info", LOG_DIR)

    def on_uncaught(exc_type, exc, tb):
        logger.error("未捕获异常", exc_info=(exc_type, exc, tb))

    sys.excepthook = on_uncaught
    threading.excepthook = lambda a: on_uncaught(a.exc_type, a.exc_value, a.exc_traceback)
    try:
        return main()
    except SystemExit:
        raise
    except BaseException:
        logger.exception("主循环异常退出")
        return 1


if __name__ == "__main__":
    sys.exit(_run())
