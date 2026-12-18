# Com Bridge v0.5.30

**第四轮全量审查：从零重读全部代码（不看 diff）→ 修一批真实 BUG。**

## 高 / 中

- **主机转发的左 Ctrl(0xA2)/右 Ctrl(0xA3)/Shift(0xA0/A1) 没被当作 Ctrl/Shift**：`note_injected_key` 与 `_keys_now` 只认通用 VK(0x11/0x5B/0x10/0xA0)，而低级钩子转发来的是具体左右 VK → 粘贴时吞键/自动补发不生效。
- **剪贴板写入合并与失败校验**：K_CLIP_END 的文本/图片暂存到 K_DONE 与文件路径**一次** apply（以前文件 apply 的 EmptyClipboard 会把刚写的文本/图片清掉）；apply 返回 False 不再 ACK 成功（回 0x00 原因、撤掉 `_PENDING` 登记并删目录）。`clip_total` 校验实收长度；清单上限用实例 `self.max_files`。
- **大文本被跳过却清空剪贴板**：`apply()` 以前先 `
→
` 再判 `MAX_TEXT`，换行多的 8–16MB 文本发送端通过、接收端超限跳过但剪贴板已被 EmptyClipboard → 改为按 LF 口径先判。
- **`note_self_write` 记的是写入前序列号**：0.5.29 的"宽限期只忽略自身 seq"实际是死代码 → 改到 `apply` 成功之后登记。
- **`_send_files` / `sample_files` 忙时把文件复制当空/文本**：`sample_files()` 打开失败改返回 None，轮询遇 None 重试不提交 seq；`_send_files` 空目录/超限等终态提交 seq（止住 4Hz 重扫）。
- **`push_clipboard` 先发 K_FILE_START 再开源文件** → 改为先打开，失败直接报真实原因。
- **接收端文件读取**：`collect_sources` 剪掉 Windows junction/符号链接目录并按上限早停（防自指目录递归爆炸）；`_maybe_auto_paste` 排除已 rendered 批次并尊重 1 小时有效期；交付成功即撤销挂起的自动补发；`ClipOutbox` 取消位清理挪到取任务之前。
- **`normalise_dib` 丢弃 BITMAPV4/V5 JUMP BI_BITFIELDS 位图** → 现在接受 `biSize>=52` 的合法头。
- **渲染写入异常语义**：`memmove` 失败用 `ReleaseBuffer(0,0)` 丢弃缓冲（不再把未初始化帧提交给设备）；`ReleaseBuffer` 失败只回填**未提交**的尾部（以前把已提交帧塞回 `_pending` 重复播）。`Resampler.process` ratio 夹到 [0.5, 2.0]；`GetMixFormat` 的 CoTaskMem 用 try/finally 释放；`JitterBufferController` 改位置式 PI（消除双重积分过冲）。
- **UDP/TCP 收尾**：`_recv_line` 遇 EOF 抛 ConnectionError（不再当空行让 `sync_clock` 假成功）；三类接收线程在 `stop()` 早于 `run()` 时不再私自重绑；`InputReceiver` 停止退出时丢弃未交付批（免得在释放残留键后又注入 down）；`client_caps` 必须 dict。
- **接键卡死竞态**：`set_relay(False)` 与回调"记录按下+入队"用 `_relay_lock` 互斥；`_relayed_down` 键改 `(vk, ext)`；worker 退出前 finally 排空队列（stop 时补发的 KEY_UP 不再丢）。
- **光标/刹车**：`_do_show` 仅当前台仍是 hider 才把焦点还给旧窗口（刹车时不会把全屏程序顶出黑屏）。
- **输入**：`_wnd_proc` 全兜异常 + 逐事件隔离（一个回调抛错不再丢同包 button-up）；`MOUSEEVENTF_ABSOLUTE` 设备（RDP/数位板/触屏）折算成相对位移（以前副机光标完全不动）；键盘 RawInput 注册失败回滚注销鼠标注册。
- **控制权状态机**：`_acquire_control` 在 hide 后再复查一次（隐藏与强制释放的竞态）；`_ensure_input_tx`/`_ensure_clipboard`/`_on_client_connect` 入口查 `_stop`；watchdog/session guard 提到剪贴板之前；新连接重置 `_last_peer_heartbeat`；心跳覆盖分支用最新地址重跑直连优先。
- **钩子重装阈值**：`_hook_reinstalls` 加 0.5s 限频 + 重装成功清零 + 新穿越清 `_pin_fallback`（以前 1000Hz 鼠标几个事件就永久退化到钉住模式）。
- **agent**：`_resync_loop` 去掉存活分支多余等待（回到 ~5s 重连）；`start()` 后半段多点 `_abort_if_stopped()`（握手后点停止不再留僵尸）；**EV_MOUSE_MODS 按完整状态同步**（下次快照缺位即松开 → Shift/Ctrl 不再卡在副机）；`stop()` 先停 `_input_rx` 再 join。
- **GUI/托盘**：`_init_tray` 成功后立刻 `_sync_tray(False)`（`TrayIcon.running` 的线程存活语义不再让菜单只显示“停止服务”）；看门狗超时补状态胶囊 idle + 托盘同步；静默启动但托盘失败时显示主窗口（不再无入口）；`_on_start` 守卫加 `_pending_kind=="start"`；collect_status 用局部 listener；worker 异常分支清 `_pending_role`;`done()` 自己 try import elevated；`_fmt_num` 对 ≥1e15 用 `:g`。
- **杂项**：`parse_version` 锚定 `v?x.y.z`（`v1.2.3rc1`/日期 tag 不再误判新版）；`task_exists` 超时/失败不再缓存成 False（三态）；提权重启源码分支带工作目录；源码计划任务改 `pythonw.exe`；结果轮询容错；`autostart` 源码兜底改绝对 `launch_gui.py`；`single_instance` 先 `SetLastError(0)`；日志快照按行/UTF-8 边界截断；`isatty` 容错；`config.save` 加锁；`COM_BRIDGE_DATA_DIR` 规范化；迁移改 `copyfile` 不带只读属性。

## 未改（已记录在 TECHNICAL.md 决策 72）

24-bit WASAPI 全链、音频诊断计数口径、ClockRateEstimator 读锁、UI 高 DPI 缩放/小屏夹取、运行中切角色、日志窗 pending 截断、主题切换保留未保存输入、提权到另一用户等。

## 测试

1074 passed / 1 skipped / 1 已知托盘环境项。新增 tests/test_review_fixes_0_5_30.py（7 项）。
