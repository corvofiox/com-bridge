# Com Bridge v0.4.14

把原来一体的「管理员自启」拆成 **「开机自启」** 和 **「管理员权限」** 两个独立
开关，自由组合。

## 为什么拆

0.4.12 的「管理员自启」=（登录自启 + 以管理员身份运行）捆在一起：开了它就会
自动关掉普通自启，而普通自启开着时又会被拒绝开 —— 用户没法单独要「管理员
权限但不要自启」或反过来。现在分成两项：

* **开机自启**：登录时自动启动（静默到托盘）。
* **管理员权限**：本程序以管理员身份运行（前台是任务管理器 / ThrottleStop 等
  提权窗口时，普通权限会被系统 UIPI 静默丢弃注入 → 鼠标失灵，需要同权限）。

| 开机自启 | 管理员权限 | 行为 |
|---|---|---|
| 关 | 关 | 手动启动，普通权限 |
| 开 | 关 | 登录后普通权限静默自启（HKCU Run） |
| 关 | 开 | 不自启；手动启动时弹一次 UAC 以管理员身份重启 |
| 开 | 开 | 登录后管理员权限静默自启（最高权限登录任务） |

## 实现

* 管理员权限 = 最高权限登录任务 `ComBridgeElevatedAutostart` 是否存在；
  开机自启 = 管理员权限开着时该任务的 **启用/禁用**（Enable-/Disable-ScheduledTask），
  否则是 HKCU Run 值在/不在。
* 切换管理员权限**不改**用户的自启选择：`_do_install_admin()` 先读 HKCU Run，
  开着 → 任务保持启用并删掉 Run 值（登录自启交给任务，天生管理员）；没开 →
  任务注册后立刻禁用（只要权限、不自启）。`_do_uninstall_admin()` 反之：任务
  启用着 → 卸载后恢复 HKCU Run 普通自启。
* 管理员权限开着而手动启动的进程不是管理员时（非 `--autostart`），
  `gui.main` 调 `elevated.relaunch_elevated()` 用一次 UAC 把自己以管理员身份
  拉起来，当前进程退出；登录自启那条路（任务拉起）不弹窗。
* `task_enabled()` 用 PowerShell 读 `State` 枚举名（与系统语言无关）。
* 顺手修：`tests/test_elevated.py::test_child_writes_result_file` 原本真的调用
  `_run_elevated_child("install")` —— 在提权 ssh 里跑测试会把系统上的真实任务
  重注册成源码兜底形态（`python -m com_bridge.gui --autostart`）；已改为
  monkeypatch，不再污染真实任务。
* autostart 模块不再"顺手清理"那个计划任务（它现在就是管理员权限本身），
  新增 `delete_run_value()` 只删 Run 值。

## 测试

新增 `tests/test_admin_permission_split.py`（10 项）；`tests/test_uipi.py` 的
管理员段按新模型改写。全量 **947 passed / 1 skipped** + 1 项环境性托盘失败
（SSH 非交互会话，与 HEAD 相同）。
