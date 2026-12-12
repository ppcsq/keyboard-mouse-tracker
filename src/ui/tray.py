# -*- coding: utf-8 -*-
"""托盘 UI。只做渲染，不认识任何模块字段。

provider() 返回：
    {"tooltip": str, "sections": [{"title", "lines", "state"}], "paused": bool,
     "settings": [{"key", "label", "type", "value"}]}
"""

import threading

try:
    import pystray
    from PIL import Image, ImageDraw
except ImportError as exc:                    # 依赖缺失时由 main 决定是否无托盘运行
    pystray = None
    Image = ImageDraw = None
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None

ICON_SIZE = 64


def available():
    return pystray is not None


def import_error():
    return _IMPORT_ERROR


def _make_icon(paused=False):
    """画键盘 + 鼠标两件设备。托盘只显示 16×16，所以画形态差异而非细节。"""
    img = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    body = (150, 150, 158, 255) if paused else (240, 244, 250, 255)
    edge = (60, 62, 70, 255)

    # 键盘：宽扁外框 + 3×3 键帽（缩到 16px 时读作"一片格子的方块"）
    draw.rounded_rectangle([2, 14, 38, 50], radius=4, fill=body, outline=edge, width=3)
    for y in (20, 29, 38):
        for i in range(3):
            x = 8 + i * 10
            draw.rounded_rectangle([x, y, x + 7, y + 5], radius=1, fill=edge)

    # 鼠标：竖长圆角 + 中缝（一眼区别于左边的宽扁块）
    draw.rounded_rectangle([44, 18, 60, 46], radius=8, fill=body, outline=edge, width=3)
    draw.line([(52, 22), (52, 31)], fill=edge, width=3)

    if paused:
        # 暂停态：右下角画一条斜杠，一眼可辨"没在记录"
        draw.line([(8, 8), (56, 56)], fill=(220, 60, 60, 255), width=6)
    return img


def _signature(model):
    """把展示模型压成可比较的签名，用于跳过无变化的重绘。"""
    sections = tuple(
        (s.get("title") or "", tuple(s.get("lines") or []), s.get("state"))
        for s in (model.get("sections") or ())
    )
    settings = tuple((s.get("key"), s.get("value"))
                     for s in (model.get("settings") or ()))
    return (model.get("tooltip"), bool(model.get("paused")), sections, settings)


class TrayApp:
    """pystray 封装。run() 阻塞主线程，这是 pystray 的硬性要求（架构 §4）。"""

    def __init__(self, provider, actions, title="Input Tracker", logger=None):
        if pystray is None:
            raise RuntimeError("pystray 不可用: %r" % (_IMPORT_ERROR,))
        self._provider = provider
        self._actions = actions or {}
        self._title = title
        self._logger = logger
        self._paused = False
        self._icon = None
        self._last_signature = None
        self._last_paused = None
        self._lock = threading.RLock()

    # -- 生命周期 --------------------------------------------------------
    def run(self):
        model = self._safe_model()
        self._icon = pystray.Icon(
            "keyboard-mouse-tracker",
            _make_icon(model.get("paused", False)),
            model.get("tooltip", self._title),
            menu=self._build_menu(model),
        )
        self._icon.run()          # 阻塞

    def stop(self):
        icon = self._icon
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass

    # -- 刷新 ------------------------------------------------------------
    def refresh(self):
        """由 ticker 每 2s 调用。内容没变就直接返回——重建菜单要重画 HICON。"""
        icon = self._icon
        if icon is None:
            return
        model = self._safe_model()
        signature = _signature(model)
        if signature == self._last_signature:
            return
        self._last_signature = signature
        try:
            with self._lock:
                icon.title = model.get("tooltip", self._title)
                icon.menu = self._build_menu(model)
                icon.update_menu()
                paused = bool(model.get("paused"))
                if paused != self._last_paused:
                    self._last_paused = paused
                    icon.icon = _make_icon(paused)
        except Exception as exc:
            self._last_signature = None        # 下次重试
            if self._logger is not None:
                self._logger.debug("托盘刷新失败: %r", exc)

    def _safe_model(self):
        try:
            model = self._provider() or {}
        except Exception as exc:
            if self._logger is not None:
                self._logger.warning("provider 失败: %r", exc)
            model = {}
        return model

    # -- 菜单 ------------------------------------------------------------
    def _build_menu(self, model):
        items = []
        for section in model.get("sections") or []:
            title = section.get("title") or ""
            state = section.get("state")
            if state in ("degraded", "error"):
                title = "%s [!%s]" % (title, state)
            items.append(pystray.MenuItem(title, None, enabled=False))
            for line in section.get("lines") or []:
                items.append(pystray.MenuItem(line, None, enabled=False))
            items.append(pystray.Menu.SEPARATOR)

        items.append(pystray.MenuItem("查看图表", self._on_report))
        items.append(pystray.MenuItem("打开数据目录", self._on_open_dir))
        items.append(pystray.MenuItem("诊断信息", self._on_diagnostics))

        settings = [self._render_setting(spec) for spec in (model.get("settings") or [])]
        if settings:
            items.extend(settings)
            items.append(pystray.Menu.SEPARATOR)

        paused = bool(model.get("paused"))
        items.append(pystray.MenuItem("继续记录" if paused else "暂停记录",
                                      self._on_toggle_pause))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("退出", self._on_quit))
        return pystray.Menu(*items)

    # -- 回调（pystray 在自己的线程里调用，必须快速返回）-----------------
    def _render_setting(self, spec):
        """按 type 渲染设置项。本文件不认识任何字段名，只认 label/type/value。"""
        label = spec.get("label") or spec.get("key") or ""
        key = spec.get("key")
        if spec.get("type") == "bool":
            current = bool(spec.get("value"))
            return pystray.MenuItem(
                label,
                lambda icon, item: self._on_setting(key, not current),
                checked=lambda item: current,
            )
        return pystray.MenuItem("%s（不支持的类型）" % label, None, enabled=False)

    def _on_setting(self, key, value):
        fn = self._actions.get("set_setting")
        if fn:
            try:
                fn(key, value)
            except Exception as exc:
                if self._logger is not None:
                    self._logger.warning("设置 %s 失败: %r", key, exc)
        self.refresh()                    # 重建菜单，勾选状态跟着变

    def _on_open_dir(self, icon=None, item=None):
        fn = self._actions.get("open_dir")
        if fn:
            try:
                fn()
            except Exception as exc:
                if self._logger is not None:
                    self._logger.warning("打开目录失败: %r", exc)

    def _on_report(self, icon=None, item=None):
        fn = self._actions.get("report")
        if fn:
            try:
                fn()
            except Exception as exc:
                if self._logger is not None:
                    self._logger.warning("生成图表失败: %r", exc)

    def _on_diagnostics(self, icon=None, item=None):
        fn = self._actions.get("diagnostics")
        if fn:
            try:
                fn()
            except Exception as exc:
                if self._logger is not None:
                    self._logger.warning("生成诊断信息失败: %r", exc)

    def _on_toggle_pause(self, icon=None, item=None):
        desired = not self._paused
        fn = self._actions.get("pause" if desired else "resume")
        if fn:
            try:
                fn()
                self._paused = desired
            except Exception as exc:
                if self._logger is not None:
                    self._logger.warning("切换暂停失败: %r", exc)
        self.refresh()

    def _on_quit(self, icon=None, item=None):
        if self._logger is not None:
            self._logger.info("托盘：点了退出")
        fn = self._actions.get("quit")
        if fn:
            try:
                fn()
            except Exception:
                pass
        self.stop()
