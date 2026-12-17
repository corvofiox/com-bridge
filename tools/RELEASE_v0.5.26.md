# Com Bridge v0.5.26

**慢传输不再让 Explorer 干等（等久了它放弃 → `set_ok=False`）；拉完后自动补发一次 Ctrl+V。**

## 日志证据（0.5.25，用户实测 19.7GB → 副机）

```
23:29:34.540  [clip] 粘贴 → 向 192.168.10.12 拉取 1 个文件(18797.6 MB)…
23:35:53.016  [clip] 拉取完成 18797.6 MB 用时 378.5s
23:35:53.065  [clip] render 交 HDROP: reader=explorer.exe(pid=8608) set_ok=False 用时=378.53s
```

在 `WM_RENDERFORMAT` 里阻塞 378 秒后，`SetClipboardData(CF_HDROP)` 返回 0：
Explorer/系统早已放弃这次延迟渲染请求（剪贴板也不再是打开状态）→ 内容交不出去 →
Explorer 的这次粘贴失败 → 用户得再按一次（第二次数据已 fetched，同步交数据就成功）。

## 改法

- wndproc 里的等待封顶 `_RENDER_WAIT_MAX_S = 1.2s`：等得到就正常交 HDROP；
  等不到（还在拉）→ 本次粘贴先放弃 + `_arm_autopaste()` 记下前台窗口。
- 拉取完成（`_pull_worker`）→ `_maybe_auto_paste()`：前台窗口没变就补发一次 Ctrl+V
  （此时 `fetched=True`，Explorer 读剪贴板会同步拿到 HDROP → 落位）。
- **注入（转发）的 Ctrl+V**：数据未就绪时 `note_injected_key()` 返回 True → `InputInjector.key`
  吞掉这次 V 按下（Explorer 收不到失败的粘贴、不响提示音），拉完由 `_maybe_auto_paste` 补发。
- `CLEANUP_GRACE_S` 8s → 15s：跨盘复制 / 同名确认对话框时别过早删掉 `received` 里的源文件。

## 测试

- `test_slow_pull_arms_autopaste_and_replays`、`test_injected_ctrl_v_swallowed_until_ready`；
- 全量 1045 passed / 1 skipped / 1 已知托盘环境失败。
