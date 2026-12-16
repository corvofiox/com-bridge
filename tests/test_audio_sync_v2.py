# -*- coding: utf-8 -*-
"""★★★ 回归: v0.5 音频同步重做 (TECHNICAL.md 决策 47)。

## 背景(真机日志 2026-12-16, 0.4.13/0.4.14 桌面机 1 小时日志 600 条快照)

安静期: ratio 1.0000±0.0005, peer 水位 55-65ms, 削波/欠载计数冻结 —— 完美。
发作期(一次小扰动后): ratio 在 0.985 ↔ 1.01445 **满量程摆动**、peer 水位
15↔96↔15、削波 +435/5s、见底 195→256、渲染缓冲最低 20-25ms。持续几十秒
到几分钟才自己收敛 —— 正是用户说的"偶尔有点杂音, 过一会儿自动缓解"。

## 原因(代码层)

1. **一个 ratio 身兼三职**: 时钟速率差 / 水位纠偏 / 音高。控制律是拼装体:
   死区 15% 积分(±1% 权限, 无抗饱和) + 只在水位高才生效的单向 P(0.8%) +
   每轮硬切 trim(0.5ms) + slew×8。水位一高积分/P 就把它顶到限幅 → 抽干
   → 见底 → 再回补 → 再削: 限幅振荡。
2. **trim_to 是硬砍头**: 每次丢 24 帧都是波形断崖 → 数百次/5s = 可听沙沙。
3. **到达率前馈 = 4s 窗 + EWMA**: 窗口端点是"某一包的到达瞬间", 网络突发/
   丢包/窗口边界抖动直接进分母(实测读数 47516↔48092 = ±1%。
4. **agent 静音补包按 monotonic 的 30ms catch-up 大突发**:
   read 超时 30ms → 一次补 12 包(30ms) → 主机队列瞬间 +30ms 再加抽走;
   且时间轴用 monotonic 而非设备 QPC, 与真实采样时钟有漂移。
5. 时间戳体系在当前 FIFO 取数架构里半死: pop_aligned 的 horizon 是死变量,
   ts 只进统计/head_lag → 误触 pop_any 重同步; NTP offset 样本很脏
   (日志 offset跳变 37-51 次, 最大 117.8ms) 会把 ts 轴阶跃 20-40ms。

## v0.5 新结构

* **速率**(audio_sync.ClockRateEstimator): 到达帧率、设备消费帧率各自用
  45s 滚动窗口最小二乘斜率估计(残差 MAD 剔除 + 大断档清窗)。两路之比 =
  静态重采样比例, 0.5s 节拍慢速逼近, 限幅 ±0.5%。
* **水位**(server._render_loop): 带内不动; >1.5×目标才做一次
  `crossfade_drop`(≤8ms, 6ms 线性交叉淡化, 无采样台阶, 冷却 0.25s)。
* **agent 静音**: 设备 QPC 锚点(上一块末帧 qpc 终点) + 2.5ms 小包均匀补
  (短超时 2ms 轮询, 每轮 1-2 包), 不再 30ms 突发。
"""
import inspect
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

import com_bridge.agent as agent_mod  # noqa: E402
import com_bridge.audio as audio_mod  # noqa: E402
from com_bridge.audio_sync import ClockRateEstimator  # noqa: E402
from com_bridge.server import Server  # noqa: E402


# =====================================================================
# 1. ClockRateEstimator — 长窗回归
# =====================================================================

def _feed_stream(est, seconds, fps, t0=0.0, cum0=0.0, seed=1,
                 pkt_dt=0.0025, jitter_s=0.0015):
    """模拟 2.5ms 一个包, 到达时刻带随机(非负)排队抖动, 返回 (t, cum)。"""
    import random
    rnd = random.Random(seed)
    t = t0
    cum = cum0
    n = int(seconds / pkt_dt)
    for _ in range(n):
        cum += fps * pkt_dt
        delay = abs(rnd.gauss(0.0, jitter_s))
        est.note(t0 + (t - t0) + pkt_dt + delay, cum)
        t += pkt_dt
    return t, cum


def test_estimator_recovers_rate_with_jitter():
    """45s 长窗回归必须把 2.5ms 级到达抖动平均掉(误差 < 0.05%)。"""
    est = ClockRateEstimator(window_s=45.0)
    _feed_stream(est, 30.0, 48123.4)
    s = est.slope()
    assert s is not None
    assert abs(s - 48123.4) / 48123.4 < 5e-4, f"slope={s:.1f}"


def test_estimator_returns_none_before_enough_data():
    """样本/跨度不足时返回 None(调用方回退 ratio=1), 不吐噪声值。"""
    est = ClockRateEstimator(window_s=45.0, min_span_s=4.0)
    est.note(0.0, 0.0)
    assert est.slope() is None
    for i in range(1, 10):
        est.note(i * 0.25, i * 0.25 * 48000.0)  # 2.25s < 4s
    assert est.slope() is None


def test_estimator_clears_window_after_big_gap():
    """大断档(停顿/重连)之后旧样本必须清掉 —— 不能混进新斜率。"""
    est = ClockRateEstimator(window_s=45.0)
    _feed_stream(est, 20.0, 48000.0, t0=0.0)
    # 2 秒大断档后, 速率变成 48123 (换时钟/设备)
    _feed_stream(est, 20.0, 48123.4, t0=22.0,
                 cum0=20.0 * 48000.0)
    s = est.slope()
    assert s is not None, "断档后应能用新数据重新收敛"
    assert abs(s - 48123.4) / 48123.4 < 5e-4, (
        f"断档后斜率 {s:.1f} 被旧窗口污染")


def test_estimator_tolerates_small_out_of_order():
    """UDP 轻微乱序(< 1s)不得触发整窗重置。"""
    est = ClockRateEstimator(window_s=45.0)
    t, cum = _feed_stream(est, 20.0, 48000.0)
    s_before = est.slope()
    assert s_before is not None
    n_before = est.points
    # 一个迟到的近邻包(乱序 30ms 到, 计数也回退一包)
    est.note(t - 0.03, cum - 120.0)
    assert est.points >= n_before, "轻微乱序不应清空窗口"
    assert est.slope() is not None


def test_estimator_outlier_delay_does_not_bias_rate():
    """个别包被延迟(突发拥塞, 到达时刻 +300ms)不应把 45s 斜率带偏。"""
    est = ClockRateEstimator(window_s=45.0)
    t, cum = 0.0, 0.0
    for i in range(int(30.0 / 0.0025)):
        t += 0.0025
        cum += 120.0
        delay = 0.3 if 1000 <= i < 1005 else 0.0
        est.note(t + delay, cum)
    s = est.slope()
    assert s is not None
    assert abs(s - 48000.0) / 48000.0 < 5e-4, f"slope={s:.1f}"


def test_estimator_zero_span_does_not_crash():
    est = ClockRateEstimator(window_s=45.0)
    for _ in range(20):
        est.note(5.0, 100.0)     # 同一时刻堆点 -> den=0
    assert est.slope() is None


# =====================================================================
# 2. crossfade_drop — 交叉淡化滑窗丢弃(无采样台阶)
# =====================================================================

def _sine_stream(frames, freq=1234.0, rate=48000, amp=0.5, channels=2):
    t = np.arange(frames, dtype=np.float64) / rate
    x = (amp * np.sin(2.0 * np.pi * freq * t)).astype("<f4")
    if channels == 2:
        return np.stack([x, x], axis=1).astype("<f4")
    return x.reshape(-1, 1).astype("<f4")


def _fill_buf(buf, arr, chunk=480):
    blk = buf.block_align
    pcm = arr.tobytes()
    for i in range(0, len(arr), chunk):
        buf.push(i, pcm[i * blk:(i + chunk) * blk])


def _buf_frames(buf):
    raw = b"".join(p for _, p in buf._buf)
    return np.frombuffer(raw, dtype="<f4").reshape(-1, buf.channels).copy()


def test_crossfade_drop_removes_frames_without_step():
    """核心: 丢弃后波形必须连续(最大相邻步进 ≈ 原信号), 不是硬切断崖。"""
    rate = 48000
    frames = 4800                      # 100ms
    arr = _sine_stream(frames, freq=1234.0, rate=rate)
    buf = audio_mod.AlignedStreamBuffer(
        channels=2, block_align=8, bits=32, rate=rate,
        name="xf", target_ms=60.0, max_ms=10000.0)
    _fill_buf(buf, arr)

    drop = 240                         # 5ms
    xfade = 288                        # 6ms
    got = buf.crossfade_drop(drop, xfade)
    assert got == drop
    assert buf.dropped == drop
    assert buf._buffered_frames() == frames - drop

    out = _buf_frames(buf)[:, 0]
    # 连续性: 相邻样本差不应出现断崖。
    # 正常 1234Hz@0.5 的最快步进 ≈ 0.5*2π*1234/48000 ≈ 0.081;
    # 硬切 5ms = 0.17 周期 -> 相位差 ~60° -> 一步跳变 ~0.5。
    d = np.abs(np.diff(out))
    assert d.max() < 0.15, f"最大相邻步进 {d.max():.3f} 有断崖(硬切?!)"
    # 首尾不变: 淡化区两端与原信号对齐
    assert abs(float(out[0]) - float(arr[0, 0])) < 1e-6
    np.testing.assert_allclose(
        out[xfade:xfade + 8], arr[drop + xfade:drop + xfade + 8, 0],
        atol=1e-6)


def test_crossfade_drop_16bit_also_continuous():
    rate = 48000
    frames = 4800
    f = _sine_stream(frames, freq=1234.0, rate=rate)[:, 0]
    i16 = np.clip(f * 32767.0, -32768, 32767).astype("<i2")
    pcmi = np.stack([i16, i16], axis=1).astype("<i2")
    buf = audio_mod.AlignedStreamBuffer(
        channels=2, block_align=4, bits=16, rate=rate,
        name="xf16", target_ms=60.0, max_ms=10000.0)
    raw = pcmi.tobytes()
    for i in range(0, frames, 480):
        buf.push(i, raw[i * 4:(i + 480) * 4])
    assert buf.crossfade_drop(240, 288) == 240
    out = np.frombuffer(b"".join(p for _, p in buf._buf),
                        dtype="<i2").reshape(-1, 2)[:, 0].astype(np.float32)
    d = np.abs(np.diff(out)) / 32768.0
    assert d.max() < 0.15, f"16bit 最大步进 {d.max():.3f}"


def test_crossfade_drop_refuses_when_short():
    """数据不够(会伤到缓冲区)时什么都不做并返回 0。"""
    buf = audio_mod.AlignedStreamBuffer(
        channels=2, block_align=8, bits=32, rate=48000, name="short")
    _fill_buf(buf, _sine_stream(200))     # 200 帧
    before = buf._buffered_frames()
    assert buf.crossfade_drop(240, 288) == 0
    assert buf._buffered_frames() == before
    assert buf.dropped == 0


def test_crossfade_drop_handles_chunk_boundary():
    """跨 chunk 的丢弃(淡化区间落在两个包之间)也要正确。"""
    arr = _sine_stream(2400, freq=1234.0)
    buf = audio_mod.AlignedStreamBuffer(
        channels=2, block_align=8, bits=32, rate=48000, name="xfb")
    # 故意用 120 帧的小包(push 边界正好落在 drop/xfade 中间)
    _fill_buf(buf, arr, chunk=120)
    assert buf.crossfade_drop(240, 288) == 240
    assert buf._buffered_frames() == 2400 - 240
    out = _buf_frames(buf)[:, 0]
    assert np.abs(np.diff(out)).max() < 0.15


# =====================================================================
# 3. 源码守卫: 旧控制器必须真的没了, 新结构必须接上
# =====================================================================

def test_render_loop_uses_two_clock_rate_estimators():
    src = inspect.getsource(Server._render_loop)
    assert "ClockRateEstimator" in src
    assert "_render_rate" in src, "必须有设备消费速率估计器"
    assert "crossfade_drop" in src
    for dead in ("RATIO_P_MAX", "RATIO_KI_SLOW", "RATIO_DEADZONE",
                 "RATIO_TRIM_LIMIT", "RATIO_SLEW", "_ratio_integral",
                 "ratio_min", "ratio_max"):
        assert dead not in src, f"旧控制器残留: {dead}"


def test_render_loop_ratio_is_clamped_tight():
    """ratio 只做时钟速率比, 权限收窄到 ±0.5%(不再 ±1.5% 满量程摆动)。"""
    src = inspect.getsource(Server._render_loop)
    assert "0.995" in src and "1.005" in src
    assert "0.985" not in src, "旧 ±1.5% 满量程限幅必须移除"


def test_note_packet_feeds_long_window_estimator():
    src = inspect.getsource(audio_mod.AlignedStreamBuffer.note_packet)
    assert "_arrival_est" in src
    buf = audio_mod.AlignedStreamBuffer(
        channels=2, block_align=8, bits=32, rate=48000, name="np")
    assert isinstance(buf._arrival_est, ClockRateEstimator)
    assert buf._arrival_est.window_s >= 30.0, "到达率窗必须 >= 30s"


def test_agent_silence_pacing_uses_device_qpc():
    """agent 静音补包: 设备 QPC 锚点 + 小包均匀节奏, 不再 30ms 大突发。"""
    src = inspect.getsource(agent_mod.Agent._capture_loop)
    assert "perf_counter_ns" in src, "静音时长必须用 QPC 域时钟"
    assert "pkt_dur_us" in src, "必须按单包 2.5ms 步进"
    assert "timeout_s=0.002 if _in_sil" in src, "静音模式必须短超时轮询"
    assert "cap.rate // 4" not in src, "250ms catch-up 大突发必须移除"
    assert "_silence_anchor_qpc" in src


# =====================================================================
# 4. 设备时钟(IAudioClock) + 水位见底后的"攒回"模式 (0.5.1 补)
#    —— 真机 0.5.0 实测暴露: 速率对上后消费==到达, 一旦水位被异常
#    (agent 重启/长时间丢包)打到 0, 没有任何机制能把它加回来 → 水位
#    永久卡 0、欠载 200/s、见底涨个不停。实测有 IAudioClock 可取到设备
#    真实位置(384000 单位/s = 8×48k, 实际比名义慢 0.31%)。
# =====================================================================

def test_audio_clock_interface_declared():
    assert hasattr(audio_mod, "IAudioClock")
    assert hasattr(audio_mod, "IID_IAudioClock")
    names = []
    for m in audio_mod.IAudioClock._methods_:
        # comtypes COMMETHOD 的 name 在 m[1]
        names.append(getattr(m, "name", None) or (m[1] if len(m) > 1 else ""))
    joined = " ".join(str(n) for n in names)
    for want in ("GetFrequency", "GetPosition", "GetCharacteristics"):
        assert want in joined, f"IAudioClock 缺方法 {want}: {names}"


def test_renderer_probes_device_clock():
    src = inspect.getsource(audio_mod.LoopbackRenderer.start)
    assert "IAudioClock" in src
    assert "GetService" in src
    assert "GetFrequency" in src
    assert hasattr(audio_mod.LoopbackRenderer, "device_position")
    pos_src = inspect.getsource(audio_mod.LoopbackRenderer.device_position)
    assert "GetPosition" in pos_src
    assert "clk_freq" in pos_src


def test_render_loop_measures_device_rate_with_clock():
    """设备消费速率必须来自 IAudioClock 位置(独立于写入量), 有降级代理。"""
    src = inspect.getsource(Server._render_loop)
    assert "device_position" in src
    assert "clk_freq" in src
    assert "_devpos_last_pos" in src, "必须处理设备位置停滞(清窗)"
    assert "consumed = self._written_total - padding" in src, "必须有降级代理"


def test_render_loop_refills_when_level_drained():
    """水位见底(持续 0.3s < 0.3×目标)必须暂停消费攒回, 不能永久卡 0。"""
    src = inspect.getsource(Server._render_loop)
    assert "_refill" in src
    assert "_low_since" in src
    assert "攒回" in src
    # refill 时必须强制不消费(在 budget 计算之后)
    i_budget = src.index("budget = max(0, min(avail, render_target - padding))")
    i_refill = src.index("if self._refill:", i_budget)
    assert i_refill > i_budget


# =====================================================================
# 5. EnvelopeRateEstimator — 设备速率的分桶中位数 (0.5.2 补)
#    真机 0.5.1 实测: 全窗 OLS 斜率会被短停顿(欠载)拉低 → D 低估 →
#    ratio 偏高 → 消费更快 → 水位更低 → 更多停顿 (正反馈, 水位 15ms→0).
#    设备位置只在真正播放时前进, 停顿只会让观测速率**偏低** ——
#    用 4s 桶速率的中位数即可忽略少数停顿桶。
# =====================================================================

def test_envelope_estimator_recovers_rate_with_stalls():
    from com_bridge.audio_sync import EnvelopeRateEstimator
    est = EnvelopeRateEstimator(bucket_s=4.0, buckets=12)
    true_rate = 48000.0
    t = 0.0
    pos = 0.0
    while t < 120.0:
        prev = t
        t += 0.002
        # 每 13 秒来 0.15 秒"停走"(欠载): 时间照走, 位置不走
        stalled = (int(prev) % 13 == 5) and ((prev % 1.0) < 0.15)
        if not stalled:
            pos += true_rate * 0.002
        est.note(t, pos)
    s = est.slope()
    assert s is not None
    assert abs(s - true_rate) / true_rate < 1e-4, (
        f"分桶中位数应忽略停顿, 实得 {s:.1f}")


def test_envelope_estimator_none_until_enough_buckets():
    from com_bridge.audio_sync import EnvelopeRateEstimator
    est = EnvelopeRateEstimator(bucket_s=4.0, buckets=12, min_buckets=3)
    for i in range(1, 500):        # 0.002s 步进 → 只攒到 <1s, 不够 3 桶
        est.note(i * 0.002, i * 0.002 * 48000.0)
    assert est.slope() is None


def test_envelope_estimator_resets_on_huge_gap():
    from com_bridge.audio_sync import EnvelopeRateEstimator
    est = EnvelopeRateEstimator(bucket_s=4.0, buckets=12)
    for i in range(1, 100000):      # 200s @2ms
        est.note(i * 0.002, i * 0.002 * 48000.0)
    s1 = est.slope()
    assert s1 is not None and abs(s1 - 48000.0) < 1.0
    est.reset()
    assert est.slope() is None and est.points == 0


def test_render_loop_device_rate_uses_envelope_estimator():
    src = inspect.getsource(Server._render_loop)
    assert "EnvelopeRateEstimator" in src, "设备速率必须用分桶中位数(抗停顿)"
    assert "bucket_s" in src


# =====================================================================
# 6. 慢速水位置零(PI ±0.3%) + 攒回立即补静音 + 起播抹平保留两份缓冲 (0.5.3)
# =====================================================================

def test_level_trim_pi_converges_from_low_level():
    """慢速水位微调必须能把 30ms 收敛回 60ms 且不快 (权限/速率受限)。"""
    from com_bridge.audio_sync import level_trim_update
    level = 30.0
    target = 60.0
    trim = 0.0
    e_prev = 0.0
    for _ in range(600):            # 300s, dt=0.5s
        e = max(-0.5, min(0.5, (level - target) / target))
        trim = level_trim_update(trim, e_prev, e, 0.5)
        level += -1000.0 * trim * 0.5     # 速率= -1000*trim ms/s
        e_prev = e
        assert -0.003 <= trim <= 0.003
    assert abs(level - target) < 3.0, f"未收敛, level={level:.1f}"


def test_level_trim_is_bounded():
    from com_bridge.audio_sync import level_trim_update
    t = 0.0
    for _ in range(10000):
        t = level_trim_update(t, -0.5, -0.5, 0.5)
    assert t == -0.003
    for _ in range(10000):
        t = level_trim_update(t, 0.5, 0.5, 0.5)
    assert t == 0.003


def test_render_loop_has_slow_level_trim():
    src = inspect.getsource(Server._render_loop)
    assert "level_trim_update" in src
    assert "self._trim" in src


def test_refill_writes_silence_immediately():
    """攒回模式必须马上写静音维持设备 —— 否则 0.2s 内渲染缓冲被撸空,
    退出攒回时 budget 巨大把队列一次吸干 -> 0.37s 极限环(0.5.2 实测)."""
    src = inspect.getsource(Server._render_loop)
    assert "self._refill or time.monotonic() - empty_since > 0.2" in src


def test_prime_trim_target_keeps_jitter_plus_render_buffer():
    """起播抹平后队列要留 jitter + render_target(首写填满渲染缓冲后
    队列里恰好剩 jitter_ms) —— 否则首写就抽干队列."""
    src = inspect.getsource(Server._render_loop)
    assert "_ptgt" in src
    assert "render_target * 1000.0 / self._ren.rate" in src
