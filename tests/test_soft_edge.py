"""软边(0.5.5): 双屏无重叠区段也能跨屏 —— soft_edge_target + agent 接线。

副机实测布局: 1920x1080 @(0,0) 主屏 + 2560x1600 @(1920,-290) 2K 屏。
两屏垂直重叠只 y∈[0,1079]; 2K 屏顶部 290px / 底部 230px 左侧没有屏,
Windows 把光标钳在 x=1920 —— 用户报「2K 屏靠上/靠下回不去主屏」。
软边: 贴边推、切向落在相邻屏之外时, 把 y 夹进相邻屏范围再滑过去。
"""

from __future__ import annotations

import inspect

from com_bridge import agent as agent_mod
from com_bridge.input import (ENTRY_JUMP_ZONE_PX, ScreenRect,
                              soft_edge_target)

LAPTOP = [ScreenRect(0, 0, 1920, 1080), ScreenRect(1920, -290, 4480, 1310)]
HOST = [ScreenRect(0, 0, 1920, 1080)]


class TestSoftEdgeTarget:
    def test_top_band_slides_to_main_top(self):
        """2K 屏顶部(y<0) 贴左缘往左推 -> 滑到主屏顶端(1907,0)。"""
        t = soft_edge_target(1920, -100, -5, 0, monitors=LAPTOP)
        assert t == (1920 - 1 - ENTRY_JUMP_ZONE_PX, 0), t

    def test_bottom_band_slides_to_main_bottom(self):
        """2K 屏底部(y>1079) 贴左缘往左推 -> 滑到主屏底端(1907,1079)。"""
        t = soft_edge_target(1920, 1200, -5, 0, monitors=LAPTOP)
        assert t == (1920 - 1 - ENTRY_JUMP_ZONE_PX, 1079), t

    def test_middle_band_untouched(self):
        """重叠带(y∈[0,1079]) 系统本来就能跨 -> 不干预。"""
        for y in (0, 500, 1079):
            assert soft_edge_target(1920, y, -5, 0, monitors=LAPTOP) is None

    def test_right_direction_main_to_2k_untouched(self):
        """主屏右缘往右: 2K 屏覆盖 y 全域 -> 不干预。"""
        assert soft_edge_target(1919, 500, 5, 0, monitors=LAPTOP) is None

    def test_moving_away_from_edge_untouched(self):
        """不在贴边推的情形一律不碰(往里走/其它方向)。"""
        assert soft_edge_target(1920, -100, 5, 0, monitors=LAPTOP) is None
        assert soft_edge_target(500, 500, -5, 0, monitors=LAPTOP) is None
        assert soft_edge_target(1920, -100, 0, 5, monitors=LAPTOP) is None

    def test_single_monitor_never_soft(self):
        """单屏机器: 没有相邻屏 -> 永远 None。"""
        for d in ((-5, 0), (5, 0), (0, -5), (0, 5)):
            assert soft_edge_target(0, 500, d[0], d[1], monitors=HOST) is None
            assert soft_edge_target(1919, 500, d[0], d[1], monitors=HOST) is None

    def test_vertical_soft_edge(self):
        """下邻屏只在右半边(x 不重叠): 从上屏底边往下推 -> x 夹进下屏范围。"""
        ms = [ScreenRect(0, 0, 1920, 1080), ScreenRect(1000, 1080, 2000, 2000)]
        t = soft_edge_target(100, 1079, 0, 5, monitors=ms)
        assert t == (1000, 1080 + ENTRY_JUMP_ZONE_PX), t
        assert soft_edge_target(1500, 1079, 0, 5, monitors=ms) is None


class TestAgentWiring:
    def test_method_exists(self):
        assert hasattr(agent_mod.Agent, "_soft_edge")
        src = inspect.getsource(agent_mod.Agent._soft_edge)
        assert "soft_edge_target" in src
        assert "move_absolute" in src

    def test_called_after_move_relative(self):
        src = inspect.getsource(agent_mod.Agent._on_input_event)
        assert "self._soft_edge(ev.a, ev.b)" in src
        assert src.index("inj.move_relative(ev.a, ev.b)") < \
            src.index("self._soft_edge(ev.a, ev.b)")

    def test_stats_counter(self):
        src = inspect.getsource(agent_mod.Agent._soft_edge)
        assert "soft_edges" in src
