# Com Bridge v0.5.15

**互传文件落位（粘贴）后自动清理 `received\` 暂存残留。**

## 背景

用户要求：从副机 copy 一个视频到主机桌面，**粘贴落位后**就该把 `data\received\`
里的传输残留删掉（此前只有「保留最近 30 批」的启动时兜底，且 10 月那批 9.9GB
视频一直躺在里面）。

## 实现（决策 59）

Windows 没有「粘贴完成」的通知，唯一可靠信号是**剪贴板延迟渲染**：

- 接收端把文件写到 `received\<批>\` 后，不再直接把 CF_HDROP 数据塞进剪贴板，
  而是 `SetClipboardData(CF_HDROP, NULL)` 延迟渲染 + 一个隐藏消息窗口当剪贴板
  owner（`clipboard.py`: `_ensure_render_window` / `_render_wndproc`）。
- 用户一粘贴，Explorer 来 `GetClipboardData(CF_HDROP)` → 系统给我们
  `WM_RENDERFORMAT` → 立即交出真正的 HDROP，并回调 `rendered(paths)`。
- `clip_transfer.py` 的清理：
  - `rendered` → 起线程等「文件不再被占用」（`CreateFileW` 独占探测；Explorer
    拷贝大文件时源文件被它开着，独占打开失败 = 还在拷）→ 拷完 → 删批次目录；
    小文件拷贝太快抓不到占用 → 8 s grace 后删。
  - `WM_DESTROYCLIPBOARD`（剪贴板被别的程序换掉）→ `cleared` → 没人再粘了 → 立刻删。
  - 启动时 `_prune_batches(keep=30)` 仍是兜底。
- 窗口建不起来/延迟渲染失败 → 自动退回旧的「立即写入」，功能不受影响。

## 测试

- 新增 `tests/test_clip_cleanup.py`（4 项）：rendered 后删批次 / cleared 立刻删 /
  hook 前不删 / 文件占用探测。
- 全量：1021 passed / 1 skipped / 1 已知环境性托盘失败（`test_tray_reports_icon_status`）。
- 主机真机验证：apply(files) → `Get-Clipboard -Format FileDropList` 触发渲染 →
  路径可取 → 清理按预期发生。
