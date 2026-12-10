# -*- coding: utf-8 -*-
"""屏幕物理度量（A 模块依赖，也是"米"这个单位的唯一依据）。

核心结论（已在 docs/10-mouse-move.md 论证）：
    每像素物理长度 = 屏幕物理宽度 / 水平分辨率
    该值由 GDI 直接给出，**不需要鼠标 DPI，也不需要用户标定**。

因此"光标在屏幕上划过的长度"是零配置、可复现的硬指标；
"手部移动距离"才需要 DPI，属估算（A 模块自行处理，不在本文件）。

异常兜底：部分虚拟显示器、远程桌面、驱动异常会让 HORZSIZE 返回 0 或明显错值
（常见是把逻辑 96 DPI 当物理尺寸，得出 508 mm）。此时标记 estimated=True 并
退化为"按 96 DPI 推算"，同时在 UI 标注"约"，绝不静默给出错误数字。
"""

from dataclasses import dataclass

from . import win32

MM_PER_INCH = 25.4
FALLBACK_DPI = 96.0

# 合理性区间：27 寸 16:9 屏宽约 600 mm；带鱼屏与竖屏也不出此范围
_MIN_MM = 100
_MAX_MM = 2500
_MIN_MM_PER_PX = 0.05          # 508 dpi，远超消费级
_MAX_MM_PER_PX = 0.60          # 42 dpi


@dataclass(frozen=True)
class ScreenInfo:
    width_px: int
    height_px: int
    width_mm: int
    height_mm: int
    virtual_width_px: int
    virtual_height_px: int
    monitors: int
    estimated: bool = False       # True 表示物理尺寸是推算值，不是 GDI 实测

    # -- 换算 ------------------------------------------------------------
    @property
    def mm_per_px(self):
        if self.width_px <= 0 or self.width_mm <= 0:
            return MM_PER_INCH / FALLBACK_DPI
        return float(self.width_mm) / float(self.width_px)

    @property
    def px_per_cm(self):
        mm = self.mm_per_px
        return 10.0 / mm if mm > 0 else 0.0

    @property
    def one_screen_width_m(self):
        """光标从最左划到最右一次，对应多少米。"""
        return self.width_mm / 1000.0

    @property
    def diagonal_inch(self):
        if self.width_mm <= 0 or self.height_mm <= 0:
            return 0.0
        return ((self.width_mm ** 2 + self.height_mm ** 2) ** 0.5) / MM_PER_INCH

    def cm_of_px(self, px):
        return float(px) * self.mm_per_px / 10.0

    def m_of_px(self, px):
        return float(px) * self.mm_per_px / 1000.0

    def screens_of_px(self, px):
        if self.width_px <= 0:
            return 0.0
        return float(px) / float(self.width_px)

    def describe(self):
        flag = "（推算值）" if self.estimated else "（GDI 实测）"
        return ("%d×%d px, %d×%d mm, %.1f 寸%s, %.4f mm/px"
                % (self.width_px, self.height_px, self.width_mm, self.height_mm,
                   self.diagonal_inch, flag, self.mm_per_px))


def probe():
    """读取主显示器物理尺寸。只读，不改变任何系统状态。"""
    win32.enable_dpi_awareness()

    width_px = win32.get_system_metrics(win32.SM_CXSCREEN)
    height_px = win32.get_system_metrics(win32.SM_CYSCREEN)
    width_mm = win32.get_device_caps(win32.HORZSIZE)
    height_mm = win32.get_device_caps(win32.VERTSIZE)
    v_width = win32.get_system_metrics(win32.SM_CXVIRTUALSCREEN)
    v_height = win32.get_system_metrics(win32.SM_CYVIRTUALSCREEN)
    monitors = win32.get_system_metrics(win32.SM_CMONITORS) or 1

    estimated = not _plausible(width_px, width_mm)
    if estimated:
        width_mm = _from_resolution(width_px)
        height_mm = _from_resolution(height_px)

    return ScreenInfo(
        width_px=width_px,
        height_px=height_px,
        width_mm=int(round(width_mm)),
        height_mm=int(round(height_mm)),
        virtual_width_px=v_width or width_px,
        virtual_height_px=v_height or height_px,
        monitors=int(monitors),
        estimated=estimated,
    )


def _plausible(width_px, width_mm):
    if width_px <= 0 or width_mm <= 0:
        return False
    if not (_MIN_MM <= width_mm <= _MAX_MM):
        return False
    ratio = float(width_mm) / float(width_px)
    return _MIN_MM_PER_PX <= ratio <= _MAX_MM_PER_PX


def _from_resolution(width_px):
    """按 96 DPI 推算物理宽度（兜底路径）。"""
    if width_px <= 0:
        return 0
    return int(round(width_px / FALLBACK_DPI * MM_PER_INCH))
