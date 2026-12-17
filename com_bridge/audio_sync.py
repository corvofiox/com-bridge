# -*- coding: utf-8 -*-
"""音频同步的底层件 (v0.5 重做, 见 TECHNICAL.md 决策 47)。

## 为什么不再用"4 秒窗口计数 + EWMA"的水位控制器

旧实现(0.4.x)把三件事挤进了同一个 `ratio`:
  ① 两机设备时钟的速率差(该是长期稳定、ppm 级);
  ② 缓冲水位纠偏(需要几十毫秒内的大动作);
  ③ 重采样读速(直接就是音高)。

而且"纠偏"用的是 死区积分 + 单向 P + 每轮 0.5ms 硬切 trim 的拼装控制器。
真机日志(2026-12-16)显示: 一次小扰动之后 ratio 会在 0.985↔1.014 满量程
摆动、水位 0↔192ms、削波几百次/5s、渲染缓冲掉到 20ms —— 持续几十秒到
几分钟才自己收敛, 听感就是"偶尔杂音, 过一会儿好转"。

## 新结构(三件分开)

* **速率**(本模块): 到达帧率、设备消费帧率各用一个 **45s 滚动窗口的
  最小二乘斜率** 估计。到达抖动在斜率里被平均掉; 单次突发/丢包/窗口
  边界毛刺对 45s 的回归影响是 1/N 量级。两个速率之比 = 静态重采样比例,
  只在 0.5s 节拍上缓慢逼近(不追水位)。
* **水位**(server._render_loop): 带内不动; 超过 1.5×目标才做一次
  `crossfade_drop`(等功率交叉淡化滑窗, 丢 ≤8ms); 带内绝不调 ratio。
* **欠载**: 沿用 fade/静音逻辑。
"""
from __future__ import annotations

import threading


class ClockRateEstimator:
    """滚动窗口内的速率估计: 斜率 d(count)/dt (计数单位/秒)。

    用法:
        est = ClockRateEstimator(window_s=45.0)
        est.note(t_seconds, cumulative_count)      # 每次有进展就喂
        rate = est.slope()                          # 帧/秒, 样本不足时 None

    ★ 设计要点
      * 只按 `sample_every_s`(0.1s) 抽样, 一个窗口 ~450 个点, 无内存压力;
      * 用最小二乘斜率而不是"首尾相减": 单点到达抖动对斜率的影响被平均;
      * 残差用 MAD 剔除后再拟合一次(防止个别排队尖峰把斜率带偏);
      * 累计计数出现**大断档**(now-last > reset_gap_s: 停顿/重连/系统睡眠)
        时直接清窗 —— 断档两端的计数没有可比的时间基准。
    """

    def __init__(self, window_s: float = 45.0, sample_every_s: float = 0.1,
                 min_span_s: float = 4.0, reset_gap_s: float = 0.5,
                 max_points: int = 600):
        self.window_s = float(window_s)
        self.sample_every_s = float(sample_every_s)
        self.min_span_s = float(min_span_s)
        self.reset_gap_s = float(reset_gap_s)
        self.max_points = int(max_points)
        self._pts: list[tuple[float, float]] = []
        self._last_note_t: float | None = None
        self._last_sample_t: float | None = None
        self._cache: float | None = None
        self._dirty = True
        # note() 在接收线程/渲染循环, slope() 在渲染循环: 加锁保护窗口列表
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 写入

    def reset(self) -> None:
        with self._lock:
            self._pts.clear()
            self._last_note_t = None
            self._last_sample_t = None
            self._cache = None
            self._dirty = True

    def note(self, t: float, count: float) -> None:
        """喂一个 (时刻秒, 累计计数)。count 必须单调不减。"""
        with self._lock:
            self._note_locked(t, count)

    def _note_locked(self, t: float, count: float) -> None:
        if self._last_note_t is not None:
            if t < self._last_note_t - 1.0:
                # 时间大幅倒退(时钟重置/重连): 旧样本全部作废
                # ★ 0.5.27: 不能调 self.reset() —— 它要再拿同一把非重入锁 →
                #   note() 永久死锁(实测 note(100,..) 后 note(50,..) 永不返回)。
                self._pts.clear()
                self._last_note_t = None
                self._last_sample_t = None
                self._cache = None
                self._dirty = True
            elif t > self._last_note_t + self.reset_gap_s:
                # 大断档: 旧数据的"时间轴"断了, 清窗重新估
                self._pts.clear()
                self._last_sample_t = None
                self._cache = None
                self._dirty = True
        # 轻微乱序(t 比上一笔小不到 1s, UDP 偶发)不算断档, 不重置;
        # _last_note_t 取历史最大, 免得乱序样本把断档判据搞乱。
        if self._last_note_t is None or t > self._last_note_t:
            self._last_note_t = t
        if (self._last_sample_t is None
                or t - self._last_sample_t >= self.sample_every_s
                or not self._pts):
            self._pts.append((t, count))
            self._last_sample_t = t
            cutoff = t - self.window_s
            if self._pts and self._pts[0][0] < cutoff:
                i = 0
                n = len(self._pts)
                while i < n and self._pts[i][0] < cutoff:
                    i += 1
                del self._pts[:max(1, i)]
            if len(self._pts) > self.max_points:
                del self._pts[:len(self._pts) - self.max_points]
            self._dirty = True

    # ---------------------------------------------------------------- 读取

    @property
    def points(self) -> int:
        return len(self._pts)

    def span(self) -> float:
        if len(self._pts) < 2:
            return 0.0
        return self._pts[-1][0] - self._pts[0][0]

    def slope(self) -> float | None:
        """当前速率(计数/秒)。样本不足或跨度不足返回 None。"""
        with self._lock:
            return self._slope_locked()

    def _slope_locked(self) -> float | None:
        if not self._dirty and self._cache is not None:
            return self._cache
        pts = self._pts
        if len(pts) < 8:
            return None
        span = pts[-1][0] - pts[0][0]
        if span < self.min_span_s:
            return None
        s = _ols_slope(pts)
        if s is None:
            return None
        # 残差 MAD 剔除异常点后再拟合一次
        resid = [c - (s * t) for t, c in pts]
        med = _median(resid)
        dev = sorted(abs(r - med) for r in resid)
        mad = dev[len(dev) // 2]
        if mad > 0:
            limit = 3.0 * 1.4826 * mad
            kept = [(t, c) for (t, c), r in zip(pts, resid)
                    if abs(r - med) <= limit]
            if 8 <= len(kept) < len(pts):
                s2 = _ols_slope(kept)
                if s2 is not None:
                    s = s2
        self._cache = s
        self._dirty = False
        return s


def _ols_slope(pts: list[tuple[float, float]]) -> float | None:
    """最小二乘斜率 (Σ(t-t̄)(c-c̄) / Σ(t-t̄)²)。"""
    n = len(pts)
    if n < 2:
        return None
    mt = sum(t for t, _ in pts) / n
    mc = sum(c for _, c in pts) / n
    num = 0.0
    den = 0.0
    for t, c in pts:
        dt = t - mt
        num += dt * (c - mc)
        den += dt * dt
    if den <= 0.0:
        return None
    return num / den


def _median(xs: list[float]) -> float:
    if not xs:
        return 0.0
    ys = sorted(xs)
    n = len(ys)
    if n % 2:
        return ys[n // 2]
    return 0.5 * (ys[n // 2 - 1] + ys[n // 2])


class EnvelopeRateEstimator:
    """设备速率估计: 分桶速率的**中位数** — 对"位置停走"鲁棒。

    设备播放位置只在我们真正供数时前进。欠载、未起播、空档都会让位置
    "停走", 而且这种停顿只会把观测速率拉**低**。用全窗最小二乘斜率时,
    一个 50ms 的停顿就能把 45s 窗的速率拉低 ~0.1% —— 真机 0.5.1 踩到的
    正反馈: 水位偏低 → 偶发欠载 → 位置停顿 → D 低估 → ratio 偏高 →
    消费更快 → 水位更低 → 塌到 0。

    这里把 (t, 累计计数) 按 ~bucket_s 分桶, 每桶一个瞬时速率 Δcount/Δt,
    保留最近若干桶, 取**中位数** —— 停顿只污染少数桶, 中位数仍是干净速率。
    """

    def __init__(self, bucket_s: float = 4.0, buckets: int = 12,
                 min_buckets: int = 3, reset_gap_s: float = 0.5):
        self.bucket_s = float(bucket_s)
        self.buckets = int(buckets)
        self.min_buckets = int(min_buckets)
        self.reset_gap_s = float(reset_gap_s)
        self._lock = threading.Lock()
        self._rates: list[float] = []
        self._b_t: float | None = None
        self._b_c: float = 0.0
        self._last_note_t: float | None = None
        self._cache: float | None = None
        self._dirty = True

    def reset(self) -> None:
        with self._lock:
            self._rates.clear()
            self._b_t = None
            self._b_c = 0.0
            self._last_note_t = None
            self._cache = None
            self._dirty = True

    def note(self, t: float, count: float) -> None:
        with self._lock:
            if self._last_note_t is not None:
                if t < self._last_note_t - 1.0:
                    # 时间轴大幅倒退: 样本作废
                    # ★ 0.5.27: 连 _last_note_t 一起重置 —— 否则之后每笔都还满足
                    #   "倒退" 判据, 估计器要等到时间追上旧值才能恢复
                    self._rates.clear()
                    self._b_t = None
                    self._b_c = 0.0
                    self._last_note_t = None
                    self._cache = None
                    self._dirty = True
                elif t - self._last_note_t > self.reset_gap_s:
                    # 大断档: 跨断档的桶不可比 → 重开桶(旧桶仍是有效历史)
                    self._b_t = None
                    self._dirty = True
            if self._last_note_t is None or t > self._last_note_t:
                self._last_note_t = t
            if self._b_t is None:
                self._b_t = t
                self._b_c = count
                return
            dt = t - self._b_t
            if dt >= self.bucket_s:
                if dt > 0.0:
                    self._rates.append((count - self._b_c) / dt)
                    if len(self._rates) > self.buckets:
                        del self._rates[:len(self._rates) - self.buckets]
                self._b_t = t
                self._b_c = count
                self._dirty = True

    @property
    def points(self) -> int:
        return len(self._rates)

    def slope(self) -> float | None:
        with self._lock:
            if not self._dirty and self._cache is not None:
                return self._cache
            rs = self._rates
            if len(rs) < self.min_buckets:
                self._cache = None
                self._dirty = False
                return None
            s = sorted(rs)
            n = len(s)
            med = s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])
            self._cache = med
            self._dirty = False
            return med


def level_trim_update(trim: float, e_prev: float, e: float, dt: float,
                      kp: float = 1e-3, ki: float = 3e-5,
                      limit: float = 3e-3) -> float:
    """慢速水位微调(PI, 速度式). 返回新的 `trim`(乘到 ratio 上的分数偏移).

    旧控制器振荡的根源是"水位一偏就用大权限(i%-级)+硬切"快速回拉;
    这里只修**长期残差**: 权限 ±0.3%(≈±5 音分), 闭环时间常数几十秒。
    e = (level - target)/target, 已截断到 ±0.5。
    """
    trim = trim + ki * e * dt + kp * (e - e_prev)
    return max(-limit, min(limit, trim))
