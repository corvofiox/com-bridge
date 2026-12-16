# -*- coding: utf-8 -*-
"""★★★ 回归: 音频水位与重采样器积压。

## 用户报告(2026-10-19)
1. "水位延迟会随着时间逐渐增加, 一直加到上限就不往上走了"
2. "音频同步每隔一段时间就会出现持续的杂音, 杂音持续一小段时间后就
   彻底消失, 再过一段时间又会出现一小段杂音, 如此往复"

## 根因一: 水位单调爬升(已修)
前馈 `ratio_ff = arrival_rate/48000` 测的是"agent 每秒发来多少帧",
而**消费速率由 WASAPI 设备时钟决定**, 两者可差 0.2~0.5%, 前馈看不见。
这个失配只能靠积分项吸收, 但原来积分权限被限死在 ±0.2%
(RATIO_TRIM_LIMIT=0.002) —— 一旦真实失配超过它, 积分饱和,
水位单向爬升直到 max_ms。
实测(tools/verify_watermark_fix.py, 消费慢 0.3%):
    ±0.2%: 水位 10→390ms 单调撞顶  (正是用户描述)
    ±1.0%: 水位稳定在 70ms 附近

## 根因二: 重采样器内部积压(已修)
`Resampler.process(max_out=...)` 在 max_out 长期小于可产出量时,
数据只能积压在内部缓冲(实测 20 秒涨到 14490 帧 ≈ 300ms)。积压使
每轮 np.concatenate 越来越慢 -> 渲染循环超时 -> WASAPI 欠载 ->
**成段杂音**; 消费追上后消失, 再积压再出现 —— 完全对应症状 2。
修法: 积压超过约 500ms 时强制回退(极端保护), 正常路径永不触发
(实测生产 budget 下内部积压只有 97 帧)。
"""
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import com_bridge.audio as audio_mod  # noqa: E402
from com_bridge.server import Server  # noqa: E402


def test_ratio_authority_is_bounded_and_clocked():
    """★ v0.5(决策 47) 之后: ratio 不再做水位纠偏, 只表示两路时钟速率比。

    旧控制器的积分权限 ±1%(RATIO_TRIM_LIMIT) 是"水位靠 ratio 拉回来"
    思路的产物 —— 日志显示正是它和单向 P/死区积分一起把环路踢成
    满量程振荡(ratio 0.985↔1.014, 水位 0↔192ms, 削波几百次/5s)。
    新结构: ratio = 到达帧率 / 设备消费帧率(两路都是 45s 长窗回归斜率),
    且限幅在 1±0.5%(只防测量异常); 水位另由 crossfade_drop 处理。
    """
    src = inspect.getsource(Server._render_loop)
    assert "ClockRateEstimator" in src, "速率估计必须用长窗回归估计器"
    assert "RATIO_TRIM_LIMIT" not in src, "不得再让 ratio 承担水位积分"
    assert "RATIO_P_MAX" not in src, "不得再有单向 P 项"
    assert "0.995" in src and "1.005" in src, "ratio 必须限幅 ±0.5%"
    assert "_render_rate" in src and "arrival_rate" in src


def test_level_hard_guard_exists():
    """必须有水位硬保护(逼近上限时主动弃帧)。"""
    assert hasattr(Server, "max_level_ms")
    src = inspect.getsource(Server.max_level_ms)
    assert "max_ms" in src
    # 阈值应低于 max_ms(留余量)
    assert "0.6" in src, "阈值必须低于 max_ms, 否则触顶后才救"


def test_trim_to_is_bounded_per_call():
    """★★★ trim_to 每次调用**必须限量**, 不能一次削到底。

    用户提供的决定性证据: "起初水位会持续增长到 390ms, 并在超过 300ms
    时出现爆音。后来限制它最多涨到 240ms, 然后超过 200ms 出现爆音。
    现在限制到不超过 85, 于是超过 80ms 出现爆音。"
    —— **爆音阈值始终紧跟水位上限**, 说明噪音来自"执行上限的机制"。

    旧实现一次 popleft 到底(几十毫秒硬切) -> 每次都是一次爆音。
    新实现每次最多丢 max_skip_ms(默认 2ms), 由渲染循环每轮调用,
    断口极小, 且持续小步压住水位。
    """
    assert hasattr(audio_mod.AlignedStreamBuffer, "trim_to")
    buf = audio_mod.AlignedStreamBuffer(
        channels=2, block_align=8, bits=32, rate=48000,
        name="t", target_ms=60.0, max_ms=10000.0)
    pcm = b"\x00" * (480 * 8)
    for _ in range(30):          # 300ms
        buf.push(0, pcm)
    before = buf.buffered_ms()
    dropped = buf.trim_to(60.0, max_skip_ms=2.0)
    after = buf.buffered_ms()
    assert dropped > 0, "应当丢弃了一些帧"
    assert after < before, "水位应当下降"
    # ★ 核心断言: 单次丢弃量受限(2ms ≈ 96 帧), 不能是"削到 60ms"
    assert dropped <= 48 * 2 + 8, (
        f"单次丢弃 {dropped} 帧超过 2ms 上限 —— 会硬切产生爆音"
    )
    assert after > 100, (
        f"单次调用后水位应仍然较高(逐步下滑), 实际 {after}ms "
        f"— 一次削到底就是旧 bug")


def test_trim_to_repeated_calls_converge():
    """多次调用应逐步把水位压到目标附近(而不是永远压不下来)。"""
    buf = audio_mod.AlignedStreamBuffer(
        channels=2, block_align=8, bits=32, rate=48000,
        name="t2", target_ms=60.0, max_ms=10000.0)
    pcm = b"\x00" * (480 * 8)
    for _ in range(30):          # 300ms
        buf.push(0, pcm)
    for _ in range(200):         # 足够多轮(渲染循环每秒数百轮)
        buf.trim_to(60.0, max_skip_ms=2.0)
        if buf.buffered_ms() <= 61.0:
            break
    assert buf.buffered_ms() <= 62.0, (
        f"多轮后水位应接近目标, 实际 {buf.buffered_ms():.1f}ms")


def test_resampler_backlog_guard():
    """★ 重采样器必须有积压保护(否则内部缓冲无界增长 -> 周期性杂音)。"""
    src = inspect.getsource(audio_mod.Resampler.process)
    assert "MAX_BACKLOG" in src, "必须限制内部积压"
    import re
    m = re.search(r"MAX_BACKLOG = (\d+)", src)
    assert m, "阈值应为字面量"
    val = int(m.group(1))
    # 48000Hz 下 500ms = 24000 帧; 允许 300~800ms 的合理区间
    assert 14400 <= val <= 38400, f"积压阈值 {val} 帧不合理"


def test_backlog_guard_runs_before_index_math():
    """★★ 保护必须在**计算索引之前**(否则会 IndexError, 实测踩到)。"""
    src = inspect.getsource(audio_mod.Resampler.process)
    i_guard = src.index("MAX_BACKLOG")
    i_idx = src.index("np.arange(out_n")
    assert i_guard < i_idx, (
        "积压裁剪必须在计算 i0 之前, 否则裁剪后索引越界")
