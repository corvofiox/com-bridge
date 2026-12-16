"""跨屏方位映射必须按「跨越边所在的那块显示器」算, 不能用虚拟桌面包围盒。

2026-12-16 用户报障: 从副机回到主机时, 鼠标指针的相对位置**有时**不正确。

真机布局(副机, GetSystemMetrics 实测):
    DISPLAY1 1920x1080 @ (0,   0)   ← 贴 left 边(回传边 / 进入边)
    DISPLAY4 2560x1600 @ (1920, -290)
    -> 虚拟桌面 4480x1600 @ (0, -290)

旧实现 `position_fraction` 拿包围盒高度 1600 当分母、top=-290 当原点:
    副机光标贴 left 边只能停在 y∈[0,1079] -> f 只能落在 [0.182, 0.856]
回主机(1920x1080)后 `fraction_to_pixel` 得到 y=196..925:
    屏顶(y=0)退出 -> 主机 18% 处;  屏底(y=1079)退出 -> 主机 86% 处
中间几乎一致, 越靠上下两端误差越大 —— 也就是"有时"不对。
去程对称: 主机 f=0.17 -> 副机 y=-14(左屏上边界之外, 光标被系统钳走)。

修法: position_fraction 用**光标所在那块屏**的切向长度; fraction_to_pixel
用**贴边那块屏**的长度还原(一条边有多块共占时按切向长度加权分摊)。
"""

from __future__ import annotations

import inspect

from com_bridge import input as input_mod
from com_bridge.input import (ENTRY_JUMP_ZONE_PX, ScreenRect,
                              fraction_to_pixel, position_fraction)

# 副机实际布局(2026-12-16 实测)
LAPTOP = [ScreenRect(0, 0, 1920, 1080), ScreenRect(1920, -290, 4480, 1310)]
# 主机: 单屏 1920x1080
HOST = [ScreenRect(0, 0, 1920, 1080)]


class TestMonitorSpanFraction:
    def test_return_fraction_covers_full_range_on_left_screen(self):
        """副机左边缘的 y=0 与 y=1079 必须映射到 f≈0 与 f≈1(不是 0.18..0.86)。"""
        top = position_fraction(0, 0, "right", monitors=LAPTOP)
        bot = position_fraction(0, 1079, "right", monitors=LAPTOP)
        assert top < 0.002, top
        assert bot > 0.998, bot

    def test_return_fraction_midpoint_is_half(self):
        mid = position_fraction(0, 540, "right", monitors=LAPTOP)
        assert abs(mid - 0.5) < 0.002, mid

    def test_return_mapping_roundtrip_across_machines(self):
        """副机 left 边任意 y -> f -> 主机 y: 两台都是 1080 高应 1:1。"""
        for y in (0, 100, 540, 900, 1079):
            f = position_fraction(0, y, "right", monitors=LAPTOP)
            _, yh = fraction_to_pixel(f, "right", monitors=HOST)
            assert yh == y, (y, f, yh)

    def test_fraction_uses_cursor_monitor_on_secondary_screen(self):
        """光标在右屏(2560x1600 @1920,-290)时按右屏自己的高度算, 不是包围盒。"""
        # 右屏顶部 y=-290 -> 0; 底部 y=1309 -> ~1
        f_top = position_fraction(2000, -290, "left", monitors=LAPTOP)
        f_bot = position_fraction(2000, 1309, "left", monitors=LAPTOP)
        assert abs(f_top) < 0.002 and abs(f_bot - 1.0) < 0.002, (f_top, f_bot)

    def test_entry_fraction_lands_on_left_screen_inside(self):
        """去程: 主机 50% 高度进入 -> 副机左屏 50%(y≈540), 不是 y≈510(-290+800)。"""
        x, y = fraction_to_pixel(0.5, "left", monitors=LAPTOP)
        assert x == ENTRY_JUMP_ZONE_PX
        assert y == 540, y

    def test_entry_never_lands_outside_left_screen(self):
        """f 从 0 到 1 的落点必须全在左屏(0..1079)内, 不能落在屏外/右屏。"""
        for f in (0.0, 0.05, 0.17, 0.25, 0.5, 0.75, 0.95, 1.0):
            x, y = fraction_to_pixel(f, "left", monitors=LAPTOP)
            assert 0 <= y <= 1079, (f, x, y)
        assert fraction_to_pixel(0.0, "left", monitors=LAPTOP)[1] == 0
        assert fraction_to_pixel(1.0, "left", monitors=LAPTOP)[1] == 1079

    def test_entry_roundtrip_host_to_laptop(self):
        """主机 y -> f -> 副机左屏 y: 两台都是 1080 高应 1:1(不再偏移)。"""
        for y in (0, 200, 540, 1000, 1079):
            f = position_fraction(1919, y, "right", monitors=HOST)
            _, yl = fraction_to_pixel(f, "left", monitors=LAPTOP)
            assert yl == y, (y, f, yl)

    def test_edge_monitor_ignores_non_touching_screen(self):
        """right 边在副机上属于右屏(2560x1600 @1920,-290): 右边缘还原在右屏。"""
        x, y = fraction_to_pixel(0.5, "right", monitors=LAPTOP)
        assert x == 4480 - 1 - ENTRY_JUMP_ZONE_PX
        assert y == -290 + 800, y


class TestMultiMonitorEdgeSpan:
    def test_stacked_edge_monitors_share_fraction_by_length(self):
        """同一条边被两块屏共占(上下叠放)时, 按切向长度加权分摊。"""
        ms = [ScreenRect(0, 0, 1920, 1080), ScreenRect(0, 1080, 1920, 3240)]
        # 总高 3240: f=0.25 -> 810 (上屏); f=0.75 -> 2430 (下屏)
        assert fraction_to_pixel(0.25, "left", monitors=ms)[1] == 810
        assert fraction_to_pixel(0.75, "left", monitors=ms)[1] == 2430

    def test_single_monitor_unchanged(self):
        """单屏机器: 行为与旧实现一致(y = int(f*height))。"""
        for f in (0.0, 0.25, 0.5, 0.75, 1.0):
            _, y = fraction_to_pixel(f, "right", monitors=HOST)
            assert y == min(1079, int(f * 1080)), (f, y)


class TestSourceGuard:
    def test_no_virtual_desktop_bbox_in_mapping(self):
        """源码锁: 两个映射函数不得再用 virtual_desktop() 的包围盒当分母。"""
        src1 = inspect.getsource(input_mod.position_fraction)
        src2 = inspect.getsource(input_mod.fraction_to_pixel)
        assert "virtual_desktop()" not in src1
        assert "virtual_desktop()" not in src2
        assert "_edge_monitors" in src2
        assert "monitors" in src1

    def test_monitor_helpers_exist(self):
        for name in ("_monitors_or_virtual", "_bounds_of", "_edge_monitors"):
            assert hasattr(input_mod, name), name


class TestRealLayoutMatchesLogs:
    """把真机日志里的数值钉成回归: 旧实现下 f 只能到 0.18~0.86。"""

    def test_old_bug_values_are_what_logs_showed(self):
        # 旧公式: (y - (-290)) / 1600
        old_top = (0 + 290) / 1600
        old_bot = (1079 + 290) / 1600
        assert abs(old_top - 0.182) < 0.001
        assert abs(old_bot - 0.856) < 0.001
        # 新公式必须给 0 与 ~1
        assert position_fraction(0, 0, "right", monitors=LAPTOP) < 0.002
        assert position_fraction(0, 1079, "right", monitors=LAPTOP) > 0.998
