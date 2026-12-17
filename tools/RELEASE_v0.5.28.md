# Com Bridge v0.5.28

**第二轮交叉复审（审查 0.5.27 的 diff + 重读改动文件）→ 再修 14 处（多数是 0.5.27 的回归/失效）。**

## 高（0.5.27 引入的回归 / 修复失效）

- **KEY_UP 补发实际被丢弃**：`set_relay(False)` 补发的 KEY_UP 经 `_on_hook_key_event` →
  `_on_input_event` 时 `edge` 已 `reset()`（is_outside=False），被转发门槛丢掉 →
  "副机按键卡住"没修上。现在这种"补齐的松开"直接发 `_input_tx`，不看 is_outside。
- **主题切换后状态/日志窗口消失**：0.5.27 把包装对象置 None 后，恢复循环 `w.show()` 因
  `w is None` 永不执行。改为按名字重新 `_open_status_window()/_open_log_window()`。
- **`_is_paste_gesture()` 的 lb 实时兜底写坏**：`lb and _last_lclick >= _last_rclick` 在
  "右键菜单快速点左键、轮询还没采到"的竞态里恰好恒 False。恢复 `if lb: return True`。
- **看门狗超时和旧 worker 线程竞态**：超时复位后旧线程回来会清掉新启动的
  `_pending_role/_role`。加代次 `_role_gen`（worker/stopper 代次不符就不动 UI），超时时
  后台尽力 stop 旧角色。
- **`audio.write()` 吞 COMError 时丢掉已合并的 `_pending`**：异常分支把 pcm 存回 `_pending`
  （按 block_align 对齐上限），加 write_errors 计数 + 限频日志。
- **elevated 源码模式提权依赖 cwd**：`-m com_bridge.gui` 给子进程显式 `lpDirectory=包父目录`。

## 中

- `clipboard_sync`：`_last_seq` 在回调成功后才提交（失败可重试）；`_send_files` 带 seq。
- `clip_transfer`：
  - 清单超限（>4000 个 / >64GB）改在 K_CLIP_END 里 `break` → 统一走"发 ACK + _drain"的
    拒绝路径（之前直接 return 跳过 _drain，RST 会冲掉 ACK）；
  - `_try_swallow_paste` 去掉全表兜底扫描（只认当前剪贴板挂着的批次），并排除已 cancel；
  - `_on_files_prepare` 超时竞态：超时后再读一次，若刚好 fetched 就直接 return True；
  - `ClipInbox.run` 每条连接交给独立线程（K_PULL 大传输不再堵住 accept 队列）；
  - 接收端 K_FILE_END 要求有打开的句柄（重复 FILE_END 不再虚增计数）；pull_files 记录
    已完成下标集合；K_FILE_START 的 size 必须与清单一致。
- `clipboard`：WM_DESTROYCLIPBOARD 后清 `_render_pending`（`pending_paths()` 不再返回过期路径）。
- `input`：RawInput 清理用进程内引用计数 —— 只有最后一个监听器退出才 `RIDEV_REMOVE`
  （避免切换角色时把新监听器的注册一起注销）；DestroyWindow 声明 HWND 参数类型。
- `gui`：`_role_connected` 用真实连接状态（Server: `_ctrl.client_addr`；Agent: `_control._sock`
  还在且已对时）；等待主电脑时托盘传 `state="waiting"`（黄点）。
- `server`：心跳切换输入目标后也 `_ensure_clipboard(host)`。
- `hook`：`_kbd_proc` 回调里去掉 Lock（dict 单次 set/pop 原子），`set_relay(True)` 清残留表。
- `transport`：BeaconAdvertiser 启停竞态（先建局部 socket 再赋值，finally 兜底关闭）。
- `tools/` 两个验证脚本里 `_stop` → `_stop_ev`（改名后它们会 AttributeError）。

## 测试

- 新增 2 项：`test_gesture_lb_realtime_fallback`、`test_swallow_requires_current_clipboard_batch`；
  修 `test_injected_ctrl_v_swallowed_until_ready`（加 pending_paths stub）；
  `test_clock` 改增量判据（刚开机机器 perf_counter 只有几十秒）。
- 全量：1058 passed / 1 skipped / 1 已知托盘环境失败。
