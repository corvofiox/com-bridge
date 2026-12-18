# Com Bridge v0.5.31

**第五轮全量审查：从零重读全部文件（不看 diff）→ 又清一批真实 BUG。**

## 高 / 中

- **自动补发把别人的内容粘进去**：Ctrl+V 触发慢拉取完成时剪贴板恰好被换掉/清掉（`WM_DESTROYCLIPBOARD` 把 `_render_pending` 置 None），`_maybe_auto_paste` 把"有渲染窗但无挂起路径"当成"探不到"放行 → 往当前前台窗口补发 Ctrl+V。现在一律 disarm。
- **重名改名撞车 / 文件与目录前缀冲突**：点文件重名产出 `" (2).gitignore"`（前导空格，接收端 strip 后可能与真实文件同名 → 覆盖）；同时复制文件 `a` 与目录 `a` 会生成 `["a","a/b"]`，接收端 `makedirs` 抛 `FileExistsError` 整批失败。现在点文件用 `.gitignore (2)`，前缀冲突重命名外层目录段。
- **`push_clipboard` 等 ACK 不能取消**：`read_frame` 阻塞 300s，stop/切换主机无效；且 `_recv_exact` 吞掉 `socket.timeout`，"等对端确认超时"永远报不出来。改为 `_read_frame_cancellable(deadline, cancel)`。
- **`pull_files` 重复文件头未拒、K_DONE 不查未关闭句柄** → 半截文件也被接受（`_handle` 早就对了）。
- **`apply()` 的 `FMT_FILES` 登记失败仍返回成功**（文本部分写了 → ACK 成功但剪贴板上根本没有 CF_HDROP）。
- **推送被延迟渲染拒**：接收端正 `WM_RENDERFORMAT` 持锁等拉取（最长 1.2s）期间对端新复制 → `apply` 只重试 96ms 就失败。改为 `apply(payload, timeout_s=1.5)`。
- **文件分支采样后不复核所有权**：大目录 `collect_sources` 数秒期间对端 push 进来，仍把旧清单发出去覆盖对端新剪贴板（文本分支早有复核，文件侧漏了）。
- **剪贴板同步 `stop()` 后 `start()` 立刻退出**（`_stop` 未清）。
- **停止时仍会交付按下事件**：`InputReceiver` 超时分支 `_flush()` 与 `recvfrom` 之后都不看 `_stop_ev` → 释放残留键之后又被注入 KEY_DOWN。`_flush`/`_push_incoming` 现在 stop 后丢弃整批；`select` 捕 `ValueError`。
- **`run()` 中建 socket 期间被 stop → 泄漏已绑定 socket**（三类接收/控制线程都补了复查关闭）；`BeaconAdvertiser.stop()` 的 `None.close` 竞态。
- **`GetMixFormat` 的 CoTaskMem 上轮声称修了但代码里没落地** → 这次真的是 `try/finally`。
- **钩子：拿锁后 relay 已被关 → 落到 `return 1` 把这次按键吞掉**（放行改 `CallNextHookEx`）；TAG 注入不再污染逃生键状态（保持判定在 TAG 前的源码顺序）。
- **光标刹车分支**：不再置 `_shown=True`/调 `ShowCursor(TRUE)`/起 timer（每轮净 +1 漂移，timer 起来就被 WM_TIMER 拆掉）；留 `_shown=False`，下次 `hide()` 重试。
- **输入**：WM_INPUT 后补 `DefWindowProcW`；绝对鼠标走 `MOUSE_VIRTUAL_DESKTOP` 时用虚拟桌面尺寸、保留小数余量、相对事件复位基准。
- **`Server.start()` 完全不看 `_stop`**：启动中停止会留下占着端口/钩子的僵尸；GUI worker 在 `role.start()` 后也查 `role._stop` 并报取消。`_resync_loop` 握手后查 `_stop`（不再把新连接挂进已停的 agent）。
- **`_snapshot_mods`**：`_release_stuck_inputs` 不清它；注入与登记不同锁；交还控制权时补释放残留**鼠标键**（服务端只补键盘 up）；本地回传边只在 `EV_MOUSE_MOVE_REL` 时判（贴边的点击/滚轮误触发回传）。
- **`_last_peer_heartbeat`** 在 `_ensure_input_tx` 所有分支重置（断线 >5s 重连后首次穿越立刻被判失联撤回）。
- **`_send_modifier_snapshot` 用 `GetKeyState`**（读的是 RawInput 线程队列）→ 改 `GetAsyncKeyState`。
- **`_is_lan_peer` 同 IP 返回 False** → 同 IP 不同端口的心跳会覆盖当前目标端口。
- **`Agent.stop()` 可重入**：并发 stop 会 `AttributeError` 中断清理；停止时 join `_input_rx`。
- **音频设备 start 异常**不再静默杀线程（记 stats + 日志）。
- **GUI**：`_on_start` 守卫挡任何 pending；摘要"已连接(握手中)"（以前"已连接 None"）；`config.role` 白名单；`_rebuild_ui` 捕所有异常记日志；托盘等待态也显示"停止服务"（能从托盘取消等待）。
- **杂项**：`task_exists` 0.35s 超时再试 2s；卸载管理员任务查自启状态返 None 时中止（不静默丢开机自启）；等待结果 25→45s；`_result_path` 用 `gettempdir` 绝对化；`_is_writable` 删临时文件失败不判不可写；`migrate_from_legacy` 写一次性标记（删新配置后旧配置不再复活）；日志快照尾部也过滤截断的 UTF-8。

## 测试

1081 passed / 1 skipped / 1 已知托盘环境项。新增 `tests/test_review_fixes_0_5_31.py`（7 项）。
