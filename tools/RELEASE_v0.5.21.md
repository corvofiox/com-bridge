# Com Bridge v0.5.21

**修：第一批还在后台拉取时 A 机又复制了一次 → 旧批取消并删干净（之前会留孤儿）。**

## 场景（用户问）

A 机复制 → B 机右键（后台开始拉）→ A 机再复制 → B 机粘贴。
第一次那批文件会被清理吗？

## 之前（0.5.20）的行为：**清不干净**

新清单到来 → `cb.apply` → `EmptyClipboard` → `WM_DESTROYCLIPBOARD` →
`_on_files_cleared(旧路径)` → `_delete_batch(旧批)` 直接 `shutil.rmtree` ——
但旧批的拉取线程还在写文件，Windows 上正在写的文件删不掉 →
**文件残留 + 跟踪表已把该批移除** → 再也没人管它（孤儿，直到下次启动 prune）。

## 修法

- `_delete_batch(batch, force=False)`：若该批 `pulling` 中 → 不打删，置 `cancel`
  并 `set()` 它的 `cancel_ev`（通知拉取线程）。
- `pull_files(..., cancel=None)`：每读一帧前检查 `cancel` → 中止（`已取消(被新清单顶掉)`）。
- `_pull_worker`：发现被 cancel → `_delete_batch(force=True)`（此时句柄已关，删得掉）。
- 进度加 `token`：被取消的旧拉取的 `_prog_update/_prog_end` 因 token 不匹配被丢弃，
  不会覆盖新拉取的进度。

## 测试

- `tests/test_clip_lazy.py::test_new_manifest_cancels_and_cleans_previous_pull`。
- 全量：1030 passed / 1 skipped / 1 已知托盘环境失败。
