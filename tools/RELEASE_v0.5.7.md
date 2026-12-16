# Com Bridge v0.5.7

修复：副机回主机时落点偶尔不对（例如从下方回程，指针出现在主机中间）。

## 根因

0.5.6 的诊断日志抓到实证：18 次回程里 10 次，`回程定位 -> (1907, 974)`
之后紧跟的 `回程位移 dx=-4 dy=0 光标=(1909, 539)` —— y 停在穿越入口
(539) 而不是落点 (974)。

`InputInjector.move_relative` 的实现是「get_cursor_pos() + delta → 绝对
注入」。回程定位的 move_absolute 刚排进系统输入队列（SendInput 异步），
紧接着的 move_relative 里 get_cursor_pos() 有时读到的还是**注入生效前**
的旧光标（穿越入口），算出的「旧位置 + delta」再绝对注入一次，把光标
从正确落点拽回入口高度。成功/失败各半，取决于队列处理与读的赛跑。

## 修法

`Server._on_return_event` 的 EV_MOUSE_RETURN 分支记下定位点 `_ret_place`
+ 时刻；新的 `Server._apply_return_move(dx, dy)` 在紧随(< 0.25s)时以
`_ret_place + (dx,dy)`（夹在虚拟桌面内）绝对注入并累加基准，**完全不
读光标**；过期 / 无基准退回原 `move_relative`。

## 日志

- `回程定位 -> (1907,974)`（不变）
- 紧随位移: `回程位移 dx=-4 dy=0 基准定位 -> (1903,974)`（新）
- 退回路径: `回程位移 dx=.. dy=.. 光标=(..)`（同 0.5.6）

## 测试

新增 `tests/test_return_move_base.py`：基准不读回（stale 读返回 1919,539
也不受影响）、基准累加与边界夹取、过期与无基准退回 move_relative。
