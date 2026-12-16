# Com Bridge v0.5.3

修 0.5.2 真机复查暴露的三处（音频同步细节）。

## 1. 慢速水位微调 PI（±0.3%，只收敛长期残差）

0.5.2 把 `ratio` 只当"时钟速率比"（正确），但扰动（如一次渲染线程停顿）
之后水位会停在上不沾天、下不着地的 25~47ms —— 既不到 60ms 目标，也不触发
"攒回"（阈值 21ms），就这么一直留着。

加一个很慢的水位 PI（`audio_sync.level_trim_update`）：

* `ratio = ratio_target × (1 + trim)`，`trim` 权限 **±0.3%**（≈±5 音分）；
* 速度式：`trim += ki×e×dt + kp×(e−e_prev)`，`kp=1e-3, ki=3e-5, dt=0.5s`；
* 30ms → 60ms 约 1 分钟、全程音高偏移 <0.1%（听不出）。
* 与旧控制器（P 0.8% + 积分 ±1% + 硬切）完全不是同一量级，不会振荡。

## 2. 攒回模式立即写静音（修 0.37s 极限环）

0.5.2 的攒回分支（`budget=0` 暂停消费）要等 `empty_since > 0.2s` 才写静音。
可水位 0→60ms 只要 60ms，静音还没来得及写，10ms 渲染缓冲已被撸空 → 退出
攒回后 `budget = target − padding` 巨大 → 把刚攒的 60ms 一次吸干 → 又见底
→ 又攒回：日志 37.025 / 37.087 / 37.461 / 37.523 反复，0.37s 一个循环。

修：`elif self._refill or time.monotonic() - empty_since > 0.2:` 立即补静音，
渲染缓冲全程保持 95ms。

## 3. 起播抹平目标 = jitter + render_target

0.5.2 的起播抹平只保留 60ms，而首笔写入要把 95ms 渲染缓冲填满 → 队列被一次
抽干（日志：开始渲染后 1.3s 就"水位见底"）。

修：抹平目标 = `jitter_ms + render_target`（≈155ms），首笔写满渲染缓冲后队列
里恰好剩 `jitter_ms`。

## 测试

`tests/test_audio_sync_v2.py` 新增第 6 节 5 项（level_trim_update 30ms→60ms
收敛 / ±0.3% 限幅 / `_render_loop` 用 level_trim_update / 攒回立即写静音 /
起播抹平含 render_target）。
