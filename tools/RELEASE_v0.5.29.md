# Com Bridge v0.5.29

**第三轮全量审查：每个审查分区从第 1 行完整重读（不看 diff、不带前两轮上下文）→ 修一批可确认的真实 BUG。**

## 剪贴板 / 文件传输

- **自写宽限期会吞掉用户的新复制**：`note_self_write()` 后 1.2s 内任何序列号都被当成"自己写的"提交丢弃；
  现在只忽略自己那一版（`_self_write_seq`），宽限期内用户新复制照常发送。
- **`_send_files()` 提前返回不提交 seq** → 空目录/全不可读/超 4000 个文件/超 64GB 时每 250ms 重扫整棵目录树并刷日志；
  `sample()` 也区分"打不开(重试)"与"打开了但没有支持的格式 → 提交 seq"（止住大 DIB 的 4Hz 重读）。
- **`sanitize_name()` 剥掉前导点**：`.gitignore`/`.env`/`.ssh` 被改名成 `gitignore`/`env`/`ssh`；只去结尾的点和空格。
- **`_try_swallow_paste()` 竞态**：检查状态与置 `pulling` 现在同一把锁内完成（不再吞键却没人拉/补发）。
- **自动补发防护**：`_maybe_auto_paste` 在补发 Ctrl+V 前确认批次仍已拉好未取消、剪贴板仍挂着该批路径；
  `_on_files_cleared` 会撤销挂起的补发。
- **接收状态机闭环**：`K_DONE` 必须无半开文件且收齐清单文件；拒绝重复文件头；`K_FILE_START` 的 size 必须与清单一致；
  `unpack_file_manifest` 负 size 归零；失败连接无条件删 `batch_dir`（含 open 失败留下的空目录树）。
- **`_serve_pull` 先打开源文件再发 FILE_START**（打开失败发明确 K_ACK，不留空文件）。
- **取消路径 rmtree 失败起重试线程**；`batch_dir` 加随机后缀（同毫秒并发不撞目录）；
  `ClipOutbox._run` 未预期异常不再杀死发送线程；stop 后不再 clear 取消标志继续发。

## 键盘钩子 / 输入 / 光标

- **逃生键（Ctrl+Alt+Esc）丢 KEY_UP**：`_key_queue.clear()` 移到 `_on_panic()` 之前 —— 否则 `set_relay(False)`
  刚补发的松开被立即清空，副机 Ctrl/Alt 永久卡住。
- `set_relay(False)` 补发记录带 `KEY_EXTENDED`（扩展键松开不再变成另一个键）。
- **键盘可达探针计数被鼠标抖动污染**：新增 `kbd_injected_passed`，`probe_keyboard_hook()` 只看它。
- 钩子 `_thread_id` 先建消息队列再发布；`stop()` 在安装前后都能停住。
- RawInput 监听器：初始化失败（CreateWindowEx/RegisterRawInputDevices）也会清理窗口类/窗口并 set `_ready`；
  独立的 `_stopped` 事件（stop 早于 run 不再丢）；注册 + 计数 与 计数 + 全局 REMOVE 放进**同一把锁**
  （旧监听器不会误注销新监听器的键盘注册）；`RIDEV_REMOVE` 的键盘清除只在无其他监听器时做；`_emit_key` 用 `now_us()`。
- 光标隐藏器：补 `GetForegroundWindow/SetForegroundWindow/SetWindowPos/...` 等 HWND 原型（x64 不截断）；
  刹车触发时立刻 `_do_show()` 释放捕获/收起透明窗；`WM_CAPTURECHANGED` 尊重刹车；跳过分支也起保活定时器；
  `_do_show` 幂等；`start()` 返回前确认窗口真的建好。

## 音频 / 传输

- **PCM 帧对齐**：`AudioBuffer.push` 与 `Renderer.write` 截掉非整帧残字节；`AudioReceiver` 校验声道数/位深/整帧对齐；
  `_on_peer_audio` 也校验 `channels` 与 `block_align`（对端声道数不同不再把 2ch 当 6ch 入队/让 reshape 抛错）。
- `LoopbackCapture.read` 的 COMError / ReleaseBuffer 失败会睡眠并限频记日志（不再空转）；
  `Renderer.write` 取到 buffer 后异常也先 `ReleaseBuffer`；`GetMixFormat` 的 WAVEFORMATEX 用 `CoTaskMemFree` 释放；
  `Resampler.process` 防呆 ratio；`pop_any` 旁路后清重采样残留（避免时间倒序咔哒）。
- Windows 单播 UDP：关闭 `SIO_UDP_CONNRESET`（收 ICMP 端口不可达后不再被 10054 打死接收线程）；
  `AudioReceiver`/`InputReceiver` 的接收与 `ControlServer` 的 accept 在非停止状态下的瞬时 OSError 不再退出线程（InputReceiver 退出前先 flush）。
- `AudioSender.send` 打包异常（不支持的采样率等）不再冒泡杀死采集线程；`BeaconListener.listen_once` 在超时内跳过
  无关广播（24800 端口与 Deskflow 共用）；`_serve` 握手余量里的完整行先处理再 recv；`InputSender.send_heartbeat` 走借用 socket。

## 主从状态机

- **控制权竞态**：`_acquire_control` 末尾复查 `edge.is_outside` / `_entry_blocked()`，否则立即收回控制；
  `_on_user_abort` 在 relay 仍开着时也强制释放（逃生键不再被卡死）。
- `_ensure_clipboard` 加锁（心跳线程与 ControlServer 线程并发不再把刚建好的 `_clip_rx` 覆盖成 None）；
  `caps` 非 dict 防护；`stop()` 先把 edge 复位、停 listener 再丢 `_hook`（避免回调 AttributeError）；`_start_mono` 以 `start()` 为准。
- agent：`start()` 握手返回/`_control` 赋值后检查 `_stop`（握手期间点停止不再产生僵尸角色）；重连循环去掉
  "顶部 5s + 再等 5s" 的双等待（回到 5s 重连一次）；`discover` 采用 beacon 里的 control port；
  测试音 `frames_sent` 按帧计；诊断单位 ms 修正；本地回传路径也置 `_host_has_control`。

## 界面 / 配置 / 其他

- 看门狗 stop 分支清 `_pending_role`；"等待主电脑"分支只在 `_pending_kind == "start"` 走到（取消中不被改回等待）；
  托盘图标没真正加上时丢弃 `_tray`（点 X 退化为真关闭）；提权重启前先 `single_instance.release()`；
  连接状态统一用 `_role_connected()`；状态/日志窗可见时也算焦点宽限；`_fmt_num` 捕 OverflowError；
  `_side_group` 拼写改 `_side_seg` 并校验；管理员权限开关的 import 移入 try；退出时也停 `_pending_role`。
- `StatusBadge.set_state` 缓存 (state,text) 不变不重建位图。
- `update_check.parse_version` 去掉整串回退（`nightly-20261218` 不再被当成比正式版大）；时钟回拨不再永远命中缓存。
- `JitterBufferController` PI 方向修正（稳态不再冲向上限，抖动抬下限）。
- `elevated` 源码兜底计划任务带 `-WorkingDirectory`（包父目录）；`gui_log` 环境变量非法值兜底、`install()` 幂等、时间戳单次取时。
- `paths.migrate_from_legacy` 用 `mkstemp`；`config.load` 加锁（与 save 的 os.replace 互斥）；`uidpi` 拒绝 nan/inf；
  `single_instance` 补 HWND 原型。

## 明确未改（记录在 TECHNICAL.md 决策 71）

Resampler 排空忽略 max_out（**0.5.22 既定设计**，test_resampler_backlog 锁定，回退）；CF_HTML 偏移重算、
MAX_TEXT LF/CRLF 口径、DIB V4/V5、修饰键快照松开、主题切换保留未保存输入、托盘等待态菜单、提权父超时。

## 测试

1067 passed / 1 skipped / 1 已知托盘环境项（SSH 会话无托盘）。新增 tests/test_review_fixes_0_5_29.py（6 项）。
