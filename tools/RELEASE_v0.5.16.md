# Com Bridge v0.5.16

**「粘贴才传」：复制文件时只发清单（几十字节），对端按 Ctrl+V 那一刻才去拉文件内容。**

## 背景

用户反馈「现在是复制一个文件的同时就开始直接传输么？」—— 是。旧行为：副机 Ctrl+C
→ 立刻把整份文件（实测 366.7 MB / 7 秒）推给主机落盘；若最后没粘贴就白传。
用户选定改为「粘贴才传」。

## 实现（决策 60）

- **复制时**：`ClipboardSync._send_files` 生成清单 id（uuid），`register_outgoing(fid, entries)`
  记住源文件，只把清单（含 `id`）经 TCP 发过去 —— `push_clipboard` 不带 entries，不发文件。
- **接收端**：收到清单 → `register_lazy_batch(batch_dir, paths, fid, peer, manifest)`
  → 把「将来落地」的路径挂上剪贴板（仍是 0.5.15 的延迟渲染 CF_HDROP），文件此时**还不存在**。
- **粘贴时**：Explorer 来取 CF_HDROP → `WM_RENDERFORMAT` → 新增 **prepare hook**
  （`clipboard.py`: `set_files_hooks(prepare=…)`）→ `clip_transfer._on_files_prepare`
  → `pull_files(peer, CLIPBOARD_PORT, fid, manifest, batch_dir)`：连回发送端，
  发新帧 `K_PULL + fid` → 发送端 `ClipInbox._serve_pull` 按帧把文件发回来 → 落盘
  → 才 `_set_hdrop_locked` 交 HDROP 给 Explorer（大文件粘贴会等几秒~几十秒）。
- **失败**：拉取失败（清单过期/源文件已删/连不上）→ prepare 返回 False → 不给 HDROP，粘贴失败，
  日志 `[clip] !! 粘贴时拉取失败: …`；再次 Ctrl+V 会重试。
- 发送端清单表 `_OUTGOING` 只留最近 8 份（有界）。
- `server/agent._ensure_clipboard` 里 `set_peer_host(...)`（粘贴时连对端的 CLIPBOARD_PORT）。
- 兼容：旧版对端「清单+文件一起推」的 eager 路径原样保留（`saved` 非空走老分支）。
- 顺手修了 `_handle` 的竞态：ACK 改到落盘/登记/emit 之后再发（之前调用方拿到 ACK 时
  `last_recv_dir`/回调可能还没就绪）。

## 测试

- 新增 `tests/test_clip_lazy.py`（5 项）：清单带 id / 只发清单不落盘 / 粘贴时拉取还原 /
  拉取失败返回 False / 清单表有界。
- 全量：见下（1026 passed / 1 skipped / 1 已知托盘环境失败）。
