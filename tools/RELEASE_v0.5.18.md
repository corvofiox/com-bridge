# Com Bridge v0.5.18

**传输进度浮窗打磨 + 每次重新复制都刷新传输清单。**

## 改动

1. **浮窗居中**：`TransferWindow._place` 改为屏幕中央（不再贴在鼠标旁边）。
2. **完成后右上角 ✕ 隐藏按钮**：传输完成（或失败）时窗口右上角出现 `✕`，
   点它立即隐藏；同一次结果不会再被弹出来（`dismissed_ts`），下次新传输照常显示。
3. **完成后自动消失更快**：完成 → 1.0s 后隐藏（原 2.5s）；失败 → 5.0s（留时间看原因）。
4. **每次重新复制都刷新传输清单**：去掉 `ClipboardSync._send_files` 的
   「名称+大小+mtime 摘要去重」—— 上一轮拉完/清理后对端剪贴板里的路径已作废，
   再复制同一个文件必须重发新清单（新 fid），否则对端一直拿着旧清单，粘贴失败。
   （清单只有几十字节，重发无成本。）

## 测试

- `tests/test_clipboard_sync.py`：`test_files_dedup_uses_mtime` 改为
  `test_files_recopied_resends_manifest`（重新复制必发新清单，且 fid 不同）。
- 全量：1027 passed / 1 skipped / 1 已知托盘环境失败。
