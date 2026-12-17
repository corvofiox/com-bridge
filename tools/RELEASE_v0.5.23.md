# Com Bridge v0.5.23

**全量审查修复（26 处）—— 剪贴板管线 / 控制通道 / GUI 轮询 / 配置 / 日志 / 音频。**

## 剪贴板互传（clip_transfer / clipboard_sync）

1. `_pull_worker` 未捕获异常（如 `struct.error`）会让 `pulling` 永远 True，之后每次粘贴
   在 `_wait_pull` 里干等（最长 1 小时）→ try/except 兜底 + `pull_files` 捕获 `Exception`
   保证 `_prog_end` 必被调。
2. `pull_files` 收到 <10 字节的 `K_FILE_START` 畸形帧 → 先判长度（原来抛 struct.error）。
3. `K_FILE_DATA` 超过声明长度不拒 → 加 `cur_left` 守卫（`_handle` 同步）。
4. `pull_files` 的 `cur_fh` 不在 finally 关 → 磁盘满/畸形帧时漏句柄锁着文件。
5. `pull_files` 缺边界：manifest 个数/总量上限、`got` 上限、`K_DONE` 前要求全部文件收齐。
6. `_pull_worker` 被取消后无条件 `force` 删除 → 改为只在仍标着 cancel 且没人在拉时才删。
7. `sanitize_name` 允许 `:` 等非法字符（`C:evil.txt` 拼路径会逃出接收目录）→ 过滤
   `<>:"|?*` + 结尾空格，并新增 `_safe_dest()` 校验目标仍在 batch_dir 内。
8. `read_frame` 单帧上限从 16GB 收到 `CHUNK+4096`（合法帧最大 512KB）。
9. `ClipInbox._handle`：`K_CLIP_START`/`K_FILE_START` 长度守卫；重叠 `K_FILE_START` 拒收
   （否则漏句柄）；失败的半截批次当场 rmtree（之前一直躺在 received\ 直到重启 prune）。
10. `clipboard_sync`：读不到内容（剪贴板被占）时不再提交 seq，下轮重试；`_last_hash`
    改为发送成功后才记（回调抛异常后同内容还能重试）。

## 控制通道 / 钩子（transport / hook）

11. `ControlClient.connect()` 必须真的收到 `HELLOACK` 才算连上（EOF/别的服务回一行乱码
    之前也 return True）；畸形 `HELLOACK`（非数字 minor）不再抛 ValueError；失败关 socket。
12. `ControlServer` 新连接先清上一会话的 `client_caps/client_shape/client_clock/negotiated_minor`
    （之前 accept 时 `on_client` 会用上一台机器的 caps 建转发目标）。
13. `Beacon.from_json` 防御非对象 JSON / 非数字 port（24800 端口与 Deskflow 共用）。
14. `BeaconAdvertiser.stop()` 后线程不再解引用 `self._sock=None`。
15. `AudioReceiver._track_seq`：迟到的旧包按乱序计（不改 last_seq、不算丢包、不算重启），
    发送端重启检测保留。
16. `LowLevelHook._reinstall`：只装上一半（或异常）时把已装的钩子卸掉，不留半个活钩子。

## GUI / 配置 / 日志 / 音频

17. `gui._poll` 用 try/finally 包住（`_poll_body`）：原来任何异常都会让 500ms 轮询链断掉，
    日志/状态/看门狗/传输浮窗全停摆。
18. 新增 `_put_log()`（非阻塞）：主线程用阻塞 `put()` 到有界队列 → 队列满即死锁。
19. `_on_autostart_switch` 的工作线程加 try/except（原来抛异常会让 `_elev_toggling`
    永远 True，开关按不动）。
20. `_on_start` 启动中防重入（`_pending_role`）+ 延迟目标必须有限正数；`_fmt_num` 防 nan/inf。
21. `started`/`error` 分支清 `_stop_thread`（启动期间点过停止后，原来再也停不掉）。
22. `_start_update_check` 用 `_post_ui` 投递（不再从后台线程直接 `root.after`）。
23. `config`：`load` 拒绝 NaN/Infinity/bool 浮点；`save` 用 `allow_nan=False`；读改写加锁。
24. `paths`：`data_dir()` 结果按 key 缓存（原来每次调用都做写测试，并发 os.remove 会
    误判不可写而掉回 C 盘）；`migrate_from_legacy` 改原子 replace。
25. `gui_log`：`_live_path` 在 dup2 之后才设（之前启动轮转会 ftruncate 调用方 stdout）；
    `_TimestampedStream` / `_TeeStdout` 的缓冲加锁（多线程 print 不再串行）。
26. `audio`：`LoopbackRenderer.write` 守 `_ac is None`（stop 后并发）；`_pending` 有上限；
    `AlignedStreamBuffer.pop_any` 对 `max_frames<=0` 不再 IndexError。

## 测试

- 新增 `tests/test_review_fixes_0_5_23.py`（10 项回归锁）+ `test_clip_lazy.py` 2 项 +
  `test_paths_data_dir.py` 1 项（缓存）。
- 全量：1043 passed / 1 skipped / 1 已知托盘环境失败。
