# -*- coding: utf-8 -*-
"""Raw Input 累加口径测试。

只守会**悄悄错**的东西：虚拟设备混进来、绝对坐标被当位移——两者都会让
手部距离虚高而界面照常显示"正常"。
线程与窗口生命周期不在这里重造：注册失败会打印在 `--rawinput` 上，一眼可见。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from platform_win import rawinput                       # noqa: E402
from platform_win.win32 import IS_WINDOWS               # noqa: E402


@unittest.skipUnless(IS_WINDOWS, "RAWINPUT 结构只在 Windows 上有定义")
class AccumulateTests(unittest.TestCase):
    def _source(self, allowed=None):
        src = rawinput.RawInputSource()
        src.allowed_devices = set(allowed or ())
        return src

    def _raw(self, dx=0, dy=0, device=0x1234, dw_type=None, flags=0):
        raw = rawinput.RAWINPUT()
        raw.header.dwType = rawinput.RIM_TYPEMOUSE if dw_type is None else dw_type
        raw.header.hDevice = device
        raw.mouse.usFlags = flags
        raw.mouse.lLastX = dx
        raw.mouse.lLastY = dy
        return raw

    def test_欧氏长度累加(self):
        src = self._source()
        src._accumulate(self._raw(3, 4))
        self.assertAlmostEqual(src.take(), 5.0, places=6)
        self.assertEqual(src.take(), 0.0, "take 必须清零")

    def test_绝对坐标不计位移(self):
        """MOUSE_MOVE_ABSOLUTE 下 lLastX/Y 是屏幕上的绝对位置，累加会爆表。"""
        src = self._source()
        src._accumulate(self._raw(1920, 1080, flags=0x01))
        self.assertEqual(src.take(), 0.0)

    def test_白名单外设备丢弃(self):
        """虚拟 HID 总线会报"没动鼠标但距离增长"，必须按设备句柄拦掉。"""
        src = self._source(allowed=[0xAAAA])
        src._accumulate(self._raw(100, 0, device=0xBBBB))
        self.assertEqual(src.take(), 0.0)
        src._accumulate(self._raw(100, 0, device=0xAAAA))
        self.assertAlmostEqual(src.take(), 100.0, places=6)

    def test_非鼠标类型丢弃(self):
        src = self._source()
        src._accumulate(self._raw(50, 50, dw_type=1))
        self.assertEqual(src.take(), 0.0)

    def test_零位移不累加(self):
        src = self._source()
        src._accumulate(self._raw(0, 0))
        self.assertEqual(src.take(), 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
