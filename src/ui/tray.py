# -*- coding: utf-8 -*-
"""托盘 UI（架构 §3：只读 snapshot，不做任何采集）。

职责边界：
    - 本文件**只做渲染**，不认识任何模块字段。
    - main 传入一个 provider()，返回统一文本模型；tray 渲染它。
      这样新增模块不需要改 UI，避免 UI 与模块耦合。

provider() 返回：
    {
      "tooltip": str,                         # 悬停提示，尽量短（Windows 约 127 字符上限）
      "sections": [                           # 顺序即展示顺序
          {"title": str, "lines": [str, ...], "state": "ok|degraded|disabled|error"},
      ],
      "paused": bool,
    }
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
    """运行时绘制图标，不依赖外部图片资源（分发时少一个易丢的文件）。

    画的是「键盘 + 鼠标」两件设备，不是鼠标指针——本程序同时采集两者，
    用一个光标箭头会被读成"只监控鼠标"。

    取舍：托盘实际显示 16×16，画布 64×64 缩到 1/4 后只剩轮廓。所以两件设备
    的**形态差异**比细节重要——键盘宽扁带格、鼠标竖长带中缝，缩小后仍能分出
    左宽右窄两块，不会糊成一团。键帽也只能画 3 行，再多就成一片深色。
    """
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
            "input-tracker",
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
        """由 main 的 ticker 周期调用。不得抛异常打断 ticker。

        仅在显示内容真正变化时才重建菜单与图标：pystray 在 Windows 上重建菜单
        要重新创建 HICON 并刷新弹出菜单，每 2 s 无条件重建会白白吃掉 CPU。
        数值不变时（例如长时间没按键）这里应直接返回。
        """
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
