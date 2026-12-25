# -*- coding: utf-8 -*-
"""剪贴板内容的跨机传输 —— **TCP**, 512KB 分块, 照搬 Deskflow 的 StreamChunker。

## 为什么是 TCP(这是 Deskflow 的成熟做法, 我们之前走错了)

Deskflow 的剪贴板走它那条 **TCP 客户端流**, 分块参数在
`src/lib/deskflow/StreamChunker.cpp`:

    static const size_t g_chunkSize = 512 * 1024;   // 512 KB
    ClipboardChunk: id(1) | sequence(4) | mark(1) | data
    mark: DataStart(1)(里面是总长度) / DataChunk(2) / DataEnd(3)

顺序、可靠性、流控全由 TCP 保证, 所以它**不需要**序号、重传、位图、限速。

我们原来的剪贴板走 UDP + 1000 字节分块 + 逐字节位图, 那是为小文本设计的。
一旦要传图片(裸 DIB, 4K 截图 ≈ 33MB)和文件(几百 MB), UDP 这条路必然崩:
几十万个包、丢一个整份作废、接收端还要一字节一位图的缓冲。

所以这里照 Deskflow 换成 TCP, 并把它那套 start/data/end 拆帧方式扩展到文件。

## 帧格式

    magic "CB" | kind(1) | len(u32 LE) | payload

    kind  1 CLIP_START   payload = 剪贴板内容总长(u64)
          2 CLIP_DATA    原始字节(每帧 ≤ 512KB)
          3 CLIP_END
          4 FILE_START   payload = u16 序号 + u64 字节数
          5 FILE_DATA    原始字节(每帧 ≤ 512KB)
          6 FILE_END
          7 DONE
          8 ACK          payload = u8 结果 + 说明文本

一条连接承载**一次复制**的全过程: 先剪贴板内容(含文件清单), 再逐个文件。
文件清单在剪贴板内容的 `files` 格式里(JSON: 相对路径 + 字节数), 所以接收端
在收到第一个 FILE_START 之前就知道该生成哪些文件名。
"""
from __future__ import annotations

import ctypes
import io
import os
import shutil
import socket
import struct
import threading
import uuid
import time
from ctypes import wintypes

from . import clipboard as cb
from .protocol import CLIPBOARD_PORT
from .transport import _BoundThread

MAGIC = b"CB"
HDR = struct.Struct("<2s B I")
CHUNK = 512 * 1024            # 照搬 Deskflow 的 g_chunkSize

K_CLIP_START = 1
K_CLIP_DATA = 2
K_CLIP_END = 3
K_FILE_START = 4
K_FILE_DATA = 5
K_FILE_END = 6
K_DONE = 7
# 接收端专用: 对端在 K_DONE 之前断开(主动中止, 非协议错误)
ABORTED_NOTE = "对端中止传输(未完成)"
K_ACK = 8
# 0.5.16「粘贴才传」: 接收端粘贴时连回发送端, 用清单 id 来拉文件内容
K_PULL = 9

# 上限: 图片(裸 DIB)可以很大; 文件总量远大于剪贴板内容。两者都要有明确口径,
# 否则对端一个畸形头就能把磁盘/内存打爆。
MAX_CLIP_BYTES = 96 * 1024 * 1024        # 剪贴板内容(含清单)上限
MAX_FILE_BYTES = 64 * 1024 * 1024 * 1024  # 一次复制所有文件之和上限(用户实测 19.7GB 要能传)
MAX_FILES = 4000                         # 文件个数上限
CONNECT_TIMEOUT_S = 5.0
IO_TIMEOUT_S = 60.0
ACK_TIMEOUT_S = 300.0                    # 对端写盘可能很慢(2GB ≈ 20s, 留足)
KEEP_BATCHES = 30                        # 接收目录保留最近多少批


# --- 路径消毒(接收侧强制, 不能信对端) --------------------------------

_RESERVED = frozenset(
    "CON PRN AUX NUL COM1 COM2 COM3 COM4 COM5 COM6 COM7 COM8 COM9 "
    "LPT1 LPT2 LPT3 LPT4 LPT5 LPT6 LPT7 LPT8 LPT9".split())
MAX_DEPTH = 8
MAX_NAME_LEN = 200


_BAD_CHARS = frozenset('<>:"|?*')


def sanitize_name(raw: str) -> str:
    """压成安全的**文件名**(不含目录)。不可用时返回空串。"""
    if not raw:
        return ""
    s = str(raw).replace("\\", "/").rsplit("/", 1)[-1]
    # ★ 0.5.23: 去掉 Windows 非法字符 —— 之前允许 "C:evil.txt" 这种带盘符的名字,
    #   ntpath.join(batch_dir, "C:evil.txt") 会直接返回 "C:evil.txt"(逃出接收目录!);
    #   "foo:bar" 还会写 NTFS 备用数据流。结尾空格 Windows 也不允许。
    s = "".join(ch for ch in s if ch.isprintable() and ch not in _BAD_CHARS)
    # ★ 0.5.29: 只去**结尾**的点和空格(Windows 不允许结尾点/空格); 前导点是合法的
    #   —— .gitignore/.env/.ssh 之前被剥成 gitignore/env/ssh, 语义被改
    s = s.strip().rstrip(" .")
    if not s or not s.strip("."):
        return ""
    stem, dot, ext = s.partition(".")
    if stem.upper() in _RESERVED:
        s = "_" + s
    if len(s) > MAX_NAME_LEN:
        # ★ 0.5.27: 扩展名超长时旧公式 keep<=0 → 截完反而更长; 统一按
        #   "主体截断 + 扩展名也截断" 保证最终 <= MAX_NAME_LEN
        if dot and len(ext) < MAX_NAME_LEN - 8:
            keep = MAX_NAME_LEN - (len(ext) + 1)
            s = s[:max(1, keep)] + "." + ext
        else:
            s = s[:MAX_NAME_LEN]
    return s


def _safe_dest(batch_dir: str, rel: str) -> str | None:
    """把消毒后的相对路径拼到 batch_dir 下, 并确认没逃出该目录(防盘符/..)。"""
    if not rel:
        return None
    dest = os.path.abspath(os.path.join(batch_dir, *rel.split("/")))
    try:
        if os.path.commonpath([os.path.abspath(batch_dir), dest]) != \
                os.path.abspath(batch_dir):
            return None
    except ValueError:          # 不同盘符
        return None
    return dest


def sanitize_relpath(raw: str) -> str:
    """相对路径消毒成 ``a/b/c.txt``; 有任何一段不合法就整体拒收。"""
    if not raw:
        return ""
    s = str(raw).replace("\\", "/").strip("/")
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if not parts or len(parts) > MAX_DEPTH:
        return ""
    out = []
    for p in parts:
        if p == "..":
            return ""
        clean = sanitize_name(p)
        if not clean:
            return ""
        out.append(clean)
    return "/".join(out)


# --- 收集要发送的文件(展开目录) --------------------------------------

def collect_sources(paths: list[str]) -> tuple[list[dict], int, list[str]]:
    """把用户复制的路径展开成可发送条目 ``[{"name","size","src"}]``。

    目录**递归展开**: 复制一个文件夹到对面, 对面得到一个同名文件夹
    (相对路径保留)。返回 ``(entries, 总字节, 警告)``。
    """
    entries: list[dict] = []
    total = 0
    warnings: list[str] = []
    seen: set[str] = set()

    def _collides(cand: str) -> bool:
        """重名 或 前缀冲突(一个名字是另一个的父目录) → True。
        ★ 0.5.31: 复制同名文件 a 与同名目录 a(含 a/b) → 清单 ["a","a/b"] 接收端
          pull_files 先写文件 a 再 makedirs(a) → FileExistsError 整批失败。"""
        ln = cand.lower()
        if ln in seen:
            return True
        for s_ in seen:
            if ln.startswith(s_ + "/") or s_.startswith(ln + "/"):
                return True
        return False

    def add(rel: str, src: str, size: int) -> None:
        nonlocal total
        name = sanitize_relpath(rel)
        if not name:
            warnings.append(f"跳过非法路径: {rel!r}")
            return
        base = name
        i = 2
        while _collides(name):
            ln = name.lower()
            # 前缀冲突(新名字是已有目录的子路径 / 已有名字是本目录的前缀) → 重命名
            # 最外层目录段; 否则按文件名加后缀
            prefix_conflict = any(
                ((ln.startswith(s_ + "/") or s_.startswith(ln + "/"))
                 and ln != s_) for s_ in seen)
            if "/" in name and prefix_conflict:
                head, _, rest = base.partition("/")
                cand = f"{head} ({i})/{rest}"
            else:
                # ★ 0.5.27: 只对最后一段文件名加 " (i)", 不能把目录里的点当扩展名
                dp, _, fn = base.rpartition("/")
                stem, dot, ext = fn.rpartition(".")
                if dot and stem:
                    newfn = f"{stem} ({i}).{ext}"
                else:
                    # ★ 0.5.31: 点文件(.gitignore/.env)没有 stem —— 产生 " (2).gitignore"
                    #   (前导空格)接收端 sanitize_name 会把它 strip 成另一个名字撞车
                    newfn = f"{fn} ({i})"
                cand = f"{dp}/{newfn}" if dp else newfn
            if sanitize_relpath(cand) != cand:
                # ★ 0.5.33: 已达 200 字符上限的名字加 " (i)" 后会被接收端 sanitize_name
                #   截回原名 → 两个 idx 落同一 dest 互相覆盖。压缩主体长度让后缀是不动点。
                excess = max(1, len(cand) - MAX_NAME_LEN)
                if "/" in cand and prefix_conflict:
                    head, _, rest = base.partition("/")
                    nh = head[:max(1, len(head) - excess - 4)].rstrip(" .")
                    cand = f"{nh} ({i})/{rest}" if nh else ""
                else:
                    dp, _, fn = base.rpartition("/")
                    stem, dot, ext = fn.rpartition(".")
                    src_stem = stem if (dot and stem) else fn
                    nstem = src_stem[:max(1, len(src_stem) - excess - 4)].rstrip(" .")
                    if dot and stem:
                        newfn = f"{nstem} ({i}).{ext}"
                    else:
                        newfn = f"{nstem} ({i})"
                    cand = f"{dp}/{newfn}" if dp else newfn
            name = cand
            i += 1
            if i > 10000:
                warnings.append(f"重名过多: {rel!r}")
                return
        seen.add(name.lower())
        entries.append({"name": name, "size": int(size), "src": src})
        total += int(size)

    for p in paths:
        try:
            if os.path.isdir(p):
                root = os.path.basename(os.path.normpath(p)) or "folder"
                _isjunction = getattr(os.path, "isjunction", lambda _x: False)
                for dirpath, dirs, files in os.walk(p):
                    # ★ 0.5.30: Windows junction(如 Application Data 自指目录)不是
                    #   symlink, os.walk 会一直递归下去 → 死循环/爆内存。剪掉联接/链接;
                    #   并带上限提前止损
                    kept = []
                    for d in dirs:
                        dp = os.path.join(dirpath, d)
                        try:
                            if os.path.islink(dp) or _isjunction(dp):
                                warnings.append(f"跳过链接/联接目录: {dp}")
                                continue
                        except OSError:
                            continue
                        kept.append(d)
                    dirs[:] = kept
                    for fn in files:
                        full = os.path.join(dirpath, fn)
                        try:
                            rel = os.path.join(root, os.path.relpath(full, p))
                            add(rel, full, os.path.getsize(full))
                        except OSError as exc:
                            warnings.append(f"读不到 {full}: {exc}")
                        if len(entries) > MAX_FILES or total > MAX_FILE_BYTES:
                            warnings.append("已超过上限, 停止展开")
                            return entries, total, warnings
            elif os.path.isfile(p):
                add(os.path.basename(p), p, os.path.getsize(p))
            else:
                warnings.append(f"不存在: {p}")
        except OSError as exc:
            warnings.append(f"读不到 {p}: {exc}")
    return entries, total, warnings


# --- 帧读写 -----------------------------------------------------------

def pack_frame(kind: int, payload: bytes = b"") -> bytes:
    return HDR.pack(MAGIC, kind, len(payload)) + payload


def send_frame(sock: socket.socket, kind: int, payload: bytes = b"") -> None:
    sock.sendall(HDR.pack(MAGIC, kind, len(payload)) + payload)


def read_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    head = _recv_exact(sock, HDR.size)
    if head is None:
        return None
    magic, kind, n = HDR.unpack(head)
    # ★ 0.5.23: 合法帧最多 CHUNK(512KB)+ 小控制头 —— 之前允许到 16GB,
    #   一个畸形头就能让 _recv_exact 吃掉几 GB 内存(LAN 内也属于无谓风险)。
    if magic != MAGIC or n > CHUNK + 4096:
        return None
    body = _recv_exact(sock, n) if n else b""
    if body is None:
        return None
    return kind, body


def _read_frame_cancellable(sock: socket.socket, deadline: float,
                            cancel) -> tuple:
    """★ 0.5.31: 可取消 + 有截止时间的读一帧 —— 以前 push_clipboard 等 ACK 用
    read_frame + 300s 阻塞 timeout, stop()/cancel 完全不生效(要卡 5 分钟)。
    返回 ("frame", (kind, payload)) / ("timeout", None) / ("cancel", None) /
    ("eof", None)。超时/取消时**不丢**已收的字节(本函数自己攒完整帧)。"""
    def _recv_into(need: int, cur: bytearray) -> str:
        while len(cur) < need:
            if cancel is not None and cancel.is_set():
                return "cancel"
            rem = deadline - time.monotonic()
            if rem <= 0:
                return "timeout"
            sock.settimeout(min(0.5, rem))
            try:
                chunk = sock.recv(min(CHUNK, need - len(cur)))
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return "eof"
            if not chunk:
                return "eof"
            cur += chunk
        return "ok"

    head = bytearray()
    st = _recv_into(HDR.size, head)
    if st != "ok":
        return (st, None)
    magic, kind, n = HDR.unpack(bytes(head))
    if magic != MAGIC or n > CHUNK + 4096:
        return ("eof", None)
    body = bytearray()
    if n:
        st = _recv_into(n, body)
        if st != "ok":
            return (st, None)
    return ("frame", (kind, bytes(body)))


def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(min(CHUNK, n - len(buf)))
        except (socket.timeout, TimeoutError):
            return None
        except OSError:
            return None
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


# --- 接收目录 ---------------------------------------------------------

def default_recv_root() -> str:
    # 互传落盘目录跟着数据目录走: 打包 exe → <exe 目录>\data\received (不再占 C 盘)
    from .paths import data_dir
    return os.path.join(data_dir(), "received")


def _prune_batches(root: str, keep: int = KEEP_BATCHES) -> None:
    """只留最近 keep 批(更早的没人再粘贴了, 删掉免得磁盘无限涨)。"""
    try:
        names = sorted(n for n in os.listdir(root)
                       if os.path.isdir(os.path.join(root, n)))
    except OSError:
        return
    for n in (names[:-keep] if len(names) > keep else []):
        path = os.path.join(root, n)
        try:
            for dirpath, dirs, files in os.walk(path, topdown=False):
                for fn in files:
                    os.remove(os.path.join(dirpath, fn))
                for d in dirs:
                    os.rmdir(os.path.join(dirpath, d))
            os.rmdir(path)
        except OSError:
            pass


# --- 落位后清理 received 暂存(2026-12-17 用户要求) ----------------------
#
# 用户原话: "剪贴板传输的数据应该在落位后自行删除, 比如我从副机 copy 一个
# 视频到主机的桌面, 当视频落位桌面后, 就应该清理数据目录的传输残留。"
#
# 机制(见 clipboard.py 的「延迟渲染」):
#   * 接收端把文件写到 received\<批>\ 后, 用**延迟渲染**把 CF_HDROP 放上剪贴板
#     → 用户一粘贴, Explorer 来取文件列表 → 收到 WM_RENDERFORMAT
#     → 回调 rendered(paths) → 我们等 Explorer 拷完(文件不再被占用) → 删批次目录
#   * 剪贴板被别的程序替换/清空(WM_DESTROYCLIPBOARD) → cleared() → 没人再粘了
#     → 立刻删
#   * 启动时 _prune_batches(keep=30) 仍是兜底
#
# "拷完"怎么判: CreateFileW(独占, share=0) 探测 —— Explorer 拷贝时源文件被它
# 打开着, 独占打开会失败(ERROR_SHARING_VIOLATION=32); 打得到 = 已不再被占用。
# 大文件(拷贝要几十秒)能稳定抓到占用; 小文件拷贝太快抓不到 → 过了 grace 就删。

CLEANUP_GRACE_S = 30.0      # 没观察到占用时, 渲染后等多久才删(小文件兜底; 同名确认框/跨盘复制)
CLEANUP_POLL_S = 0.5        # 探测间隔
CLEANUP_IDLE_POLLS = 3      # 连续多少次探测"不忙"才算真拷完(0.5.27: 防多文件拷贝间隙误判)
CLEANUP_TIMEOUT_S = 3600.0  # 一直占用(超大文件)最多等多久, 超时不删

_PENDING_LOCK = threading.Lock()
_PENDING: dict = {}          # batch_dir -> {"paths": [...], "rendered": bool}

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.restype = ctypes.c_void_p
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                             ctypes.c_void_p]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]
_k32.CloseHandle.restype = wintypes.BOOL
_ERROR_SHARING_VIOLATION = 32


def register_pending_batch(batch_dir: str, paths: list) -> None:
    """登记一批已放上剪贴板的暂存文件(等粘贴落位后清)。"""
    with _PENDING_LOCK:
        _PENDING[batch_dir] = {"paths": list(paths), "rendered": False}


def _find_by_paths(paths: list) -> list:
    """按剪贴板里的路径找到对应的待清理批次。"""
    target = set(paths)
    with _PENDING_LOCK:
        return [(bd, dict(st)) for bd, st in _PENDING.items()
                if set(st["paths"]) == target]


def _is_file_busy(path: str) -> bool:
    """文件正被别的进程打开着吗(Explorer 拷贝中) —— 独占打开测试。"""
    h = _k32.CreateFileW(path, 0x80000000, 0, None, 3, 0x80, None)
    if h and h != ctypes.c_void_p(-1).value:
        _k32.CloseHandle(h)
        return False
    return ctypes.get_last_error() == _ERROR_SHARING_VIOLATION


def _rmtree_batch(batch_dir: str) -> bool:
    """已从跟踪表摘掉的批次 → 删目录。返回是否真的删干净了。"""
    try:
        shutil.rmtree(batch_dir, ignore_errors=False)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        print(f"[clip] 已清理暂存 {batch_dir}", flush=True)
    except Exception:  # noqa: BLE001
        pass
    return True


def _retry_delete(batch_dir: str, tries: int = 20) -> None:
    """rmtree 失败(文件仍被占用/权限) → 隔几秒重试, 直到删掉或放弃。"""
    for _ in range(tries):
        time.sleep(3.0)
        if _rmtree_batch(batch_dir):
            return


def _delete_batch(batch_dir: str, force: bool = False) -> None:
    """删批次目录并从跟踪表移除。

    ★ 0.5.21: 如果这一批**还在后台拉取**(pulling), 不能直接 rmtree ——
      Windows 上正在写的文件删不掉, 会留孤儿(还提前把跟踪表删了, 再没人管它)。
      改为置 cancel 标志, 让拉取线程自己退出后再删(见 _pull_worker)。
    """
    with _PENDING_LOCK:
        st = _PENDING.get(batch_dir)
        if st is not None and st.get("pulling") and not force:
            st["cancel"] = True
            ev = st.get("cancel_ev")
            if ev is not None:
                ev.set()          # 通知拉取线程退出(它退出后会 force 删)
            return
        _PENDING.pop(batch_dir, None)
    if not _rmtree_batch(batch_dir):
        # ★ 0.5.27: 删不掉(被占用)时别把跟踪项丢了就不管 —— 稍后重试
        threading.Thread(target=_retry_delete, args=(batch_dir,), daemon=True,
                         name="ClipDelRetry").start()


def _cleanup_after_copy(batch_dir: str, paths: list) -> None:
    """等文件拷完(不再被占用)后删批次目录。

    ★ 0.5.27: 必须**连续 CLEANUP_IDLE_POLLS 次**都不忙才算拷完 —— Explorer 逐个
      文件拷时中间可能有间隙, 以前一次不忙就 break 会把还没拷的文件删掉。
    """
    t0 = time.monotonic()
    saw_busy = False
    idle = 0
    while time.monotonic() - t0 < CLEANUP_TIMEOUT_S:
        busy = any(_is_file_busy(p) for p in paths if os.path.exists(p))
        if busy:
            saw_busy = True
            idle = 0
        else:
            idle += 1
            if idle >= CLEANUP_IDLE_POLLS and (
                    saw_busy or time.monotonic() - t0 > CLEANUP_GRACE_S):
                break
        time.sleep(CLEANUP_POLL_S)
    else:
        return                          # 超时仍在占用 → 不删
    _delete_batch(batch_dir)


def _on_files_marked(paths: list) -> None:
    """0.5.27: 交数据成功时**同步**(在 wndproc 线程里)打 rendered 标记 ——
    之后紧跟着的 cleared hook(异步线程)才不会看到 rendered=False 把正在拷的
    批次删掉。"""
    for batch_dir, st in _find_by_paths(paths):
        with _PENDING_LOCK:
            cur = _PENDING.get(batch_dir)
            if cur is not None:
                cur["rendered"] = True
        _disarm_autopaste(batch_dir)     # ★ 0.5.30: 已交付, 别再自动补发 Ctrl+V


def _on_files_rendered(paths: list) -> None:
    """有人粘贴了(延迟渲染被取走) → 等拷完就删这批暂存。"""
    try:
        print(f"[clip] 粘贴已取数据(rendered) {len(paths or [])} 条", flush=True)
    except Exception:  # noqa: BLE001
        pass
    for batch_dir, st in _find_by_paths(paths):
        with _PENDING_LOCK:
            cur = _PENDING.get(batch_dir)
            if cur is None:
                continue
            cur["rendered"] = True
            bpaths = list(cur["paths"])
        threading.Thread(target=_cleanup_after_copy,
                         args=(batch_dir, bpaths), daemon=True,
                         name="ClipCleanup").start()


def _on_files_cleared(paths=None) -> None:
    """剪贴板被换掉/清空 → 那批文件没人再粘了 → 立刻删。

    只删「被换掉的那批」(按 paths 对号); 已经粘贴过(rendered)的别抢 ——
    清理线程还在等 Explorer 拷完。
    """
    for batch_dir, st in _find_by_paths(paths or []):
        if st.get("rendered"):
            continue
        _disarm_autopaste(batch_dir)      # ★ 0.5.29: 剪贴板换掉了, 别还补发 Ctrl+V
        _delete_batch(batch_dir)


# --- 0.5.16「粘贴才传」: 复制只发清单, 粘贴时才拉文件 --------------------
#
# 用户 2026-12-17: "现在是复制一个文件的同时就开始直接传输么?" → 改成:
#   副机 Ctrl+C → 只发**清单**(几十字节, 带清单 id) → 主机把清单里的目标路径
#   (received\<批>\<相对路径>, 文件还不存在) 挂上剪贴板(延迟渲染) →
#   主机 Ctrl+V → WM_RENDERFORMAT → prepare hook → 连回发送端(K_PULL + id)
#   → 发送端按帧把文件发过来 → 写完 → 才把 HDROP 交给 Explorer。
# 大文件粘贴时 Explorer 会等(几秒~几十秒), 这是选定的代价。
#
# 发送端要留着清单→源文件的映射(_OUTGOING, 有界), 等对端来拉。

_PEER_HOST: str | None = None      # 对端地址(由 server/agent 设置)
_OUTGOING_LOCK = threading.Lock()
_OUTGOING: dict = {}               # fid -> entries(带 src)
_OUTGOING_MAX = 8                  # 只留最近 8 份清单


def set_peer_host(host: str | None) -> None:
    """登记对端地址(粘贴拉取时连它的 CLIPBOARD_PORT)。"""
    global _PEER_HOST
    _PEER_HOST = host


def register_outgoing(fid: str, entries: list) -> None:
    """记住这份清单的源文件, 等对端粘贴时来拉。"""
    if not fid:
        return
    with _OUTGOING_LOCK:
        _OUTGOING[fid] = list(entries)
        while len(_OUTGOING) > _OUTGOING_MAX:
            _OUTGOING.pop(next(iter(_OUTGOING)))


def lookup_outgoing(fid: str):
    with _OUTGOING_LOCK:
        return _OUTGOING.get(fid)


# --- "真粘贴"判定(0.5.19) -------------------------------------------------
#
# 用户要求: 只有真正触发粘贴(Ctrl+V, 或右键后点"粘贴")才显示传输窗口,
# 仅右键(菜单会读剪贴板 CF_HDROP)不显示 —— 即便传输已经在后台跑。
# 区分办法: 右键菜单的读紧跟在右键按下之后(实测几十 ms 内); 真粘贴要么是
# Ctrl+V(没有右键), 要么是菜单点"粘贴"(右键已过去 >1s)。
# 用一个 20ms 轮询 GetAsyncKeyState(VK_RBUTTON) 的小线程记右键时刻
# (server 有低级钩子但 agent 没有, 这里统一用轮询, 两边都能用)。

_RCLICK_POLL_S = 0.02       # 轮询按键状态的间隔
# ★ 0.5.24: 交互会话探针实测 —— **资源管理器在剪贴板一变就立刻(5ms 后)来读
#   CF_HDROP**(刷新"粘贴"命令状态), 新开一个资源管理器窗口时也会再读。
#   所以"不是右键菜单读就算粘贴"的老判据会把 Explorer 的窥屏读当成用户粘贴 →
#   收到清单后立刻自动拉文件、弹进度窗, 而且 0.5.22 的"粘贴阻塞等待"会把剪贴板
#   锁死在 explorer.exe 的那次读里 → 用户真正的 Ctrl+V 反而贴不出来。
#   现在只认两种真实手势:
#     * 最近 0.6s 内按过 Ctrl+V (或 Shift+Insert);
#     * 最近 0.35s 内点了左键, 且该左键前 3s 内有右键(右键菜单里点"粘贴")。
_VPASTE_WINDOW_S = 0.6
_LCLICK_PASTE_WINDOW_S = 0.35
_RCLICK_MENU_WINDOW_S = 6.0
# ★ 0.5.26: wndproc(WM_RENDERFORMAT) 里最多只能等这么久。实测(0.5.25 日志):
#   Explorer 的延迟渲染请求撑不住长等待 —— 19.7GB 拉了 378s, 回来调
#   SetClipboardData 时返回 0(set_ok=False), 因为 Explorer/系统早已放弃这次
#   取数据, 剪贴板也不在打开状态了。→ 只能先"短等", 等不到就放弃本次粘贴,
#   拉完以后自己补发一次 Ctrl+V(见 _arm_autopaste/_maybe_auto_paste)。
_RENDER_WAIT_MAX_S = 1.2
_autopaste = {"batch": None, "hwnd": 0, "until": 0.0}
_last_rclick = 0.0
_last_lclick = 0.0
_last_vpaste = 0.0
_rclick_started = False
# ★ 0.5.29: 右键按下那一刻左键是否已经按着(拖动/长按中的左键不是"点粘贴")
_rclick_lb_down = False
# 本进程注入(转发的键鼠)当前按住的键 vk 集合 —— 见 note_injected_key
_inj_down: set = set()
_INJ_LOCK = threading.Lock()


def note_injected_mouse(code: int, down: bool) -> None:
    """本进程注入(转发)的鼠标按键 → 给粘贴手势判定用 (0.5.25)。

    ★ 实测(交互会话探针): SendInput/keybd_event 注入的输入**不进**
      GetAsyncKeyState 的异步状态表(全 False) —— 光标在副机、键鼠从主机
      转发过来注入时, 轮询完全看不到右键/左键, 右键→粘贴 会被判成"没手势"
      (用户实测: 只有报错提示音, 没有传输)。所以注入路径必须自己报进来。
    """
    global _last_rclick, _last_lclick
    if not down:
        return
    t = time.monotonic()
    if int(code) == 2:          # 右键
        _last_rclick = t
        globals()["_rclick_lb_down"] = False   # 注入路径不知道本地左键态
    elif int(code) == 1:        # 左键
        _last_lclick = t


def note_injected_key(vk: int, down: bool) -> bool:
    """本进程注入(转发)的按键 → 记录 Ctrl+V / Shift+Insert 时刻。

    返回 True = **吞掉这次注入**(0.5.26: 数据还没就绪, 先别让 Explorer 粘贴
    失败, 等拉完自动补发一次 Ctrl+V)。
    """
    global _last_vpaste
    vk = int(vk)
    swallow = False
    with _INJ_LOCK:
        if down:
            _inj_down.add(vk)
            # ★ 0.5.30: 低级钩子转发来的是**左右具体 VK**(0xA2 左Ctrl / 0xA3 右Ctrl /
            #   0xA0 左Shift / 0xA1 右Shift), 0.5.29 只认 0x11/0x5B/0x10/0xA0 → 主机
            #   转发 Ctrl+V 时 `_inj_down` 里是 0xA2 → 吞键/补发从不触发
            # ★ 0.5.32: 0x5B/0x5C 是 Win 键, 不是 Ctrl —— Win+V(剪贴板历史)不能当 Ctrl+V 吞掉/补发
            if vk == 0x56 and (_inj_down & {0x11, 0xA2, 0xA3}):
                _last_vpaste = time.monotonic()
                swallow = _try_swallow_paste("Ctrl+V")
            elif vk == 0x2D and (_inj_down & {0x10, 0xA0, 0xA1}):
                _last_vpaste = time.monotonic()
                swallow = _try_swallow_paste("Shift+Insert")
        else:
            _inj_down.discard(vk)
    return swallow


def _try_swallow_paste(via: str) -> bool:
    """有未拉好的 lazy 批次 → 吞下这次粘贴按键, 拉完后自动补发。

    ★ 0.5.27: 只认**当前剪贴板上挂着的那一批**(按路径对号), 不再按插入顺序
      挑第一个 —— 以前可能拉到上一批的旧清单; 已经拉失败(failed)的批次也
      不再吞键(否则用户按 Ctrl+V 永远没反应)。
    """
    cur_paths = cb.pending_paths()
    if not cur_paths:
        return False
    targets = {str(p) for p in cur_paths}
    batch_dir = None
    start_thread = False
    # ★ 0.5.29: "检查状态 → 置 pulling → 起线程"必须在同一把锁里完成 —— 以前分
    #   两步, 之间后台线程可能刚好拉完/批次被清 → 键被吞了却没人补发
    with _PENDING_LOCK:
        for bd, st in _PENDING.items():
            try:
                if ({str(p) for p in (st.get("paths") or ())} != targets
                        or not st.get("lazy") or st.get("fetched")
                        or st.get("failed") or st.get("cancel")):
                    continue
            except Exception:  # noqa: BLE001
                continue
            batch_dir = bd
            if not st.get("pulling"):
                st["pulling"] = True
                st["failed"] = False
                st["cancel"] = False
                st.setdefault("cancel_ev", threading.Event()).clear()
                start_thread = True
            break
    if batch_dir is None:
        # ★ 0.5.28: 不再全表兜底扫描 —— 剪贴板已不是那批时乱吞 Ctrl+V(被吞的
        #   批次可能已取消/在删, 不会补发); 只认当前剪贴板挂着的批次
        return False
    _mark_paste()
    _arm_autopaste(batch_dir)
    if start_thread:
        threading.Thread(target=_pull_worker, args=(batch_dir,),
                         daemon=True, name="ClipPull").start()
    try:
        print(f"[clip] 收到 {via}(数据未就绪) → 先吞下, 拉完自动补发", flush=True)
    except Exception:  # noqa: BLE001
        pass
    return True


def _arm_autopaste(batch_dir: str | None = None) -> None:
    """记下"用户已经粘贴了, 但数据还没好": 拉完后自动补发一次 Ctrl+V。"""
    try:
        import ctypes
        hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        hwnd = 0
    _autopaste["batch"] = batch_dir
    _autopaste["hwnd"] = hwnd
    _autopaste["until"] = time.monotonic() + 3600.0


def _disarm_autopaste(batch_dir: str | None = None) -> None:
    """撤销挂起的自动补发(拉取失败/取消 → 别再乱补按 Ctrl+V)。"""
    if batch_dir is not None and _autopaste.get("batch") not in (None, batch_dir):
        return
    _autopaste["until"] = 0.0
    _autopaste["batch"] = None


def _maybe_auto_paste(batch_dir: str | None = None) -> None:
    """拉取完成后: 之前有过粘贴手势 → 前台窗口没变就补发一次 Ctrl+V。"""
    if _autopaste["until"] <= 0.0:
        return
    if time.monotonic() > _autopaste["until"]:
        # ★ 0.5.30: 1 小时有效期以前从没比较过 —— 挂起很久后仍会补发
        _disarm_autopaste()
        return
    if batch_dir is not None and _autopaste.get("batch") not in (None, batch_dir):
        return                              # ★ 0.5.27: 挂着的是别的批次
    # ★ 0.5.29: 拉完到补发之间批次可能已被取消 / 剪贴板已换成别的内容 →
    #   绝不能往当前应用补发 Ctrl+V(会把别的东西粘进去)
    bd = batch_dir if batch_dir is not None else _autopaste.get("batch")
    if bd is not None:
        with _PENDING_LOCK:
            st = _PENDING.get(bd)
            # ★ 0.5.30: 已 rendered(数据已交付 Explorer 正在粘贴) 就不能再补发,
            #   否则同一次粘贴被执行两次
            alive = bool(st is not None and st.get("fetched")
                         and not st.get("cancel") and not st.get("rendered")
                         and not st.get("in_prepare"))
            want = {str(x) for x in (st.get("paths") or ())} if st else set()
        cur = cb.pending_paths()
        # ★ 0.5.31: 有渲染窗口却已拿不到挂着的路径 = 剪贴板已被清/换掉(WM_DESTROYCLIPBOARD
        #   清了 _render_pending) → 不能补发 Ctrl+V(会粘成别的内容)。只有根本没有
        #   渲染窗口(测试环境)时 cur=None 才按"探不到"放行
        if cur is None:
            if getattr(cb, "_render_hwnd", None):
                _disarm_autopaste()
                return
        elif not cur or {str(x) for x in cur} != want:
            _disarm_autopaste()
            return
        if not alive:
            _disarm_autopaste()
            return
    _disarm_autopaste()
    try:
        import ctypes
        fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        return
    if _autopaste["hwnd"] and fg != _autopaste["hwnd"]:
        try:
            print("[clip] 自动粘贴跳过(前台窗口已变)", flush=True)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        from .input import InputInjector
        InputInjector.key(0x11, 0, True)      # Ctrl down
        InputInjector.key(0x56, 0, True)      # V down
        InputInjector.key(0x56, 0, False)
        InputInjector.key(0x11, 0, False)
        print("[clip] 已自动补发 Ctrl+V(数据已就绪)", flush=True)
    except Exception as exc:  # noqa: BLE001
        try:
            print(f"[clip] !! 自动粘贴失败: {exc}", flush=True)
        except Exception:  # noqa: BLE001
            pass


def _start_rclick_watcher() -> None:
    global _rclick_started
    if _rclick_started:
        return
    _rclick_started = True
    threading.Thread(target=_rclick_watch, daemon=True,
                     name="RClickWatch").start()


def _keys_now() -> tuple:
    """(右键, 左键, V, Insert, Ctrl, Shift) 当前是否按着 —— 失败全 False。

    ★ 必须"直接查当前状态": 轮询线程 20ms 一次, 而 Explorer 处理 Ctrl+V
    到读剪贴板只有几毫秒 —— 只靠轮询记录的时间戳会漏掉刚按下的那一下。
    """
    try:
        import ctypes
        u32 = ctypes.windll.user32
        g = u32.GetAsyncKeyState
        return (bool(g(0x02) & 0x8000),            # VK_RBUTTON
                bool(g(0x01) & 0x8000),            # VK_LBUTTON
                bool(g(0x56) & 0x8000),            # 'V'
                bool(g(0x2D) & 0x8000),            # VK_INSERT
                bool((g(0x11) | g(0xA2) | g(0xA3)) & 0x8000),  # Ctrl(不含 Win 0x5B/0x5C — Win+V 不是粘贴)
                bool((g(0x10) | g(0xA0) | g(0xA1)) & 0x8000))  # Shift
    except Exception:  # noqa: BLE001
        return (False, False, False, False, False, False)


def _rclick_watch() -> None:
    """轮询右键/左键/Ctrl+V/Shift+Insert 的按下时刻(给 _is_paste_gesture 用)。"""
    global _last_rclick, _last_lclick, _last_vpaste, _rclick_lb_down
    try:
        prev_r = prev_l = prev_v = prev_ins = False
        while True:
            time.sleep(_RCLICK_POLL_S)
            rb, lb, v, ins, ctrl, shift = _keys_now()
            t = time.monotonic()
            if rb and not prev_r:
                _last_rclick = t
                _rclick_lb_down = lb
            if lb and not prev_l:
                _last_lclick = t
            if v and not prev_v and ctrl:
                _last_vpaste = t
            if ins and not prev_ins and shift:
                _last_vpaste = t
            prev_r, prev_l, prev_v, prev_ins = rb, lb, v, ins
    except Exception:  # noqa: BLE001
        pass


def _is_paste_gesture() -> bool:
    """这次读 CF_HDROP 是不是用户真的在粘贴(0.5.24, 见上面的说明)。

    只认: 刚按过 Ctrl+V(或 Shift+Insert), 或 右键菜单里刚点了左键。
    资源管理器在剪贴板变化/新开窗口时的自动读不算。
    """
    now = time.monotonic()
    _rb, lb, v, ins, ctrl, shift = _keys_now()
    if (v and ctrl) or (ins and shift) or \
            (now - _last_vpaste) <= _VPASTE_WINDOW_S:
        return True
    if (now - _last_rclick) <= _RCLICK_MENU_WINDOW_S:
        # ★ 0.5.27: 左键必须在右键**之后**(先点左键再右键开会话菜单的那次读不算;
        #   Windows monotonic 粒度粗, 同一 tick 内先右键再左键会相等 → 用 >=)
        if _last_lclick >= _last_rclick and \
                (now - _last_lclick) <= _LCLICK_PASTE_WINDOW_S:
            return True
        # ★ 0.5.28: 左键此刻正按着 = 20ms 轮询还没采到这次按下(实时兜底)。
        # ★ 0.5.29: 但"右键那一刻左键就已按着"(拖动/长按)不算 —— 否则右键后
        #   6s 内的任何按住左键都会被当粘贴
        if lb and not _rclick_lb_down:
            return True
    return False


def _mark_paste() -> None:
    """确认是真粘贴 → 允许进度浮窗显示。"""
    with _PROGRESS_LOCK:
        _PROGRESS["show"] = True
        _PROGRESS["ts"] = time.time()


def register_lazy_batch(batch_dir: str, paths: list, fid: str,
                        peer: str | None, manifest: list) -> None:
    """登记一批"只有清单、文件还没到"的暂存(等粘贴时拉)。"""
    _start_rclick_watcher()
    with _PROGRESS_LOCK:
        _PROGRESS["show"] = False       # 新一轮: 先别显示浮窗(等真粘贴)
    with _PENDING_LOCK:
        _PENDING[batch_dir] = {"paths": list(paths), "rendered": False,
                               "lazy": True, "fid": fid, "peer": peer,
                               "manifest": list(manifest), "fetched": False,
                               "pulling": False}


# --- 传输进度(给 GUI 浮窗用; 0.5.17) ------------------------------------

_PROGRESS_LOCK = threading.Lock()
_PROGRESS: dict = {"active": False, "name": "", "done": 0, "total": 0,
                   "speed": 0.0, "state": "", "error": "", "ts": 0.0,
                   "show": False, "token": 0}
_prog_seq = 0


def transfer_progress() -> dict:
    """当前(或刚结束的)拉取进度 —— gui._tick_transfer 每 0.5s 读一次。"""
    with _PROGRESS_LOCK:
        return dict(_PROGRESS)


def _prog_start(name: str, total: int) -> int:
    """开一次新的进度(返回 token)。旧拉取线程的 update/end 凭 token 丢弃 ——
    0.5.21: 两个拉取可能前后脚(旧批被取消、新批开始), 不能互相覆盖进度。"""
    global _prog_seq
    with _PROGRESS_LOCK:
        _prog_seq += 1               # ★ 0.5.27: 自增与更新在同一把锁内
        tok = _prog_seq
        _PROGRESS.update(active=True, name=name, done=0, total=int(total),
                         speed=0.0, state="pulling", error="",
                         ts=time.time(), token=tok)
    return tok


def _prog_update(done: int, t0: float, token: int | None = None) -> None:
    with _PROGRESS_LOCK:
        if token is not None and _PROGRESS.get("token") != token:
            return
        dt = max(1e-6, time.monotonic() - t0)
        _PROGRESS["done"] = int(done)
        _PROGRESS["speed"] = done / dt / 1048576.0
        _PROGRESS["ts"] = time.time()


def _prog_end(ok: bool, err: str = "", token: int | None = None) -> None:
    with _PROGRESS_LOCK:
        if token is not None and _PROGRESS.get("token") != token:
            return
        _PROGRESS["active"] = False
        _PROGRESS["state"] = "done" if ok else "error"
        _PROGRESS["error"] = err
        _PROGRESS["ts"] = time.time()


def _wait_pull(batch_dir: str, timeout: float = 3600.0) -> bool:
    """等后台拉取结束(fetched)。True=数据已就绪可交 HDROP。"""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        with _PENDING_LOCK:
            st = _PENDING.get(batch_dir)
            if st is None:
                return False
            if st.get("fetched"):
                return True
            if not st.get("pulling"):
                return False
        time.sleep(0.05)
    return False


def _on_files_prepare(paths: list) -> bool:
    """WM_RENDERFORMAT 之前调: 非粘贴(右键菜单读)绝不阻塞; 真粘贴则等拉完再交数据。

    0.5.16 在这里同步拉文件: 只要有人读剪贴板(资源管理器右键菜单就会读),
    Explorer 的 UI 线程被 GetClipboardData 卡住十几秒 → 整个桌面"锁死"。
    现在(0.5.22):
      * 文件已就绪(fetched) → 返回 True(立刻交 HDROP);
      * 还没拉 + 不是粘贴(右键菜单读) → 起后台线程去拉, 本次返回 False → 拿到
        NULL, 不卡桌面(0.5.17 的修复保留);
      * 还没拉 + 是真粘贴(Ctrl+V / 右键后点粘贴) → 等后台拉完(进度浮窗显示)
        再返回 True 直接交 HDROP —— 一次粘贴就出文件(之前要按两次)。
    """
    batch = _find_by_paths(paths)
    if not batch:
        return True          # 不是我们跟踪的批次(文件早就在磁盘上) → 照常交数据
    if not any(st.get("lazy") and not st.get("fetched")
               for _bd, st in batch):
        for batch_dir, _st in batch:
            _disarm_autopaste(batch_dir)   # ★ 0.5.33: 本次已直接交付, 不再补发
        return True          # 已拉好 → 立刻交 HDROP
    if not _is_paste_gesture():
        # ★ 0.5.24: 不是用户粘贴(资源管理器窥屏读 / 右键菜单读) → 不给数据,
        #   **也不去拉**(以前这里会起后台线程把文件拉过来 → 一复制就传)。
        return False
    _mark_paste()                        # 真粘贴 → 允许显示进度浮窗
    for batch_dir, st in batch:
        if not st.get("lazy") or st.get("fetched"):
            continue
        # ★ 0.5.33: 本次粘贴进入同步等待即接管交付 —— 先撤销挂起的补发并标记 in_prepare,
        #   否则拉取恰在等待中完成时, worker 自动补发 Ctrl+V 与本次 HDROP 各贴一次(贴出两份)
        with _PENDING_LOCK:
            _st_cur = _PENDING.get(batch_dir)
            if _st_cur is not None:
                _st_cur["in_prepare"] = True
        _disarm_autopaste(batch_dir)
        try:
            _start_pull_async(batch_dir)
            # 真粘贴 → 稍等一下(拉完就能立刻交数据; 小文件一次粘贴就落位)
            ok_wait = _wait_pull(batch_dir, timeout=_RENDER_WAIT_MAX_S)
        finally:
            with _PENDING_LOCK:
                _st_cur = _PENDING.get(batch_dir)
                if _st_cur is not None:
                    _st_cur["in_prepare"] = False
        if not ok_wait:
            with _PENDING_LOCK:
                st2 = _PENDING.get(batch_dir) or {}
            if st2.get("fetched") and not st2.get("cancel"):
                # ★ 0.5.28: 刚好在超时边界拉完 —— 数据已就绪, 直接给(否则这次
                #   粘贴拿 NULL 且 worker 已经过了补发点 → 要再按一次)
                _disarm_autopaste(batch_dir)  # ★ 0.5.30: 这次已交付, 别又自动补按
                return True
            if st2.get("pulling") and not st2.get("cancel"):
                # ★ 0.5.26: 还在拉 → 别让 Explorer 干等(它等不了这么久,
                #   等久了回来 SetClipboardData 会失败) → 本次放弃, 拉完补发
                #   一次 Ctrl+V 自动粘贴。
                _arm_autopaste(batch_dir)
                try:
                    print("[clip] 拉取较慢 → 本次粘贴先放弃, 拉完自动补发 Ctrl+V",
                          flush=True)
                except Exception:  # noqa: BLE001
                    pass
            else:
                try:
                    print("[clip] 等待拉取失败/被取消 → 本次粘贴放弃", flush=True)
                except Exception:  # noqa: BLE001
                    pass
        if ok_wait:
            _disarm_autopaste(batch_dir)     # ★ 0.5.30: 数据已就绪并交付本次粘贴
        return ok_wait
    return True


def _start_pull_async(batch_dir: str) -> None:
    """起后台线程拉取(同一批只跑一个)。"""
    with _PENDING_LOCK:
        st = _PENDING.get(batch_dir)
        if st is None or st.get("pulling") or st.get("fetched"):
            return
        st["pulling"] = True
        st["failed"] = False
        st.setdefault("cancel_ev", threading.Event()).clear()
        st["cancel"] = False
    threading.Thread(target=_pull_worker, args=(batch_dir,),
                     daemon=True, name="ClipPull").start()


def _pull_worker(batch_dir: str) -> None:
    with _PENDING_LOCK:
        st = dict(_PENDING.get(batch_dir) or {})
    ok, msg = (False, "批次不存在")
    if st:
        try:
            ok, msg = _pull_batch(batch_dir, st)
        except Exception as exc:  # noqa: BLE001
            # ★ 0.5.23: 线程绝不能因未捕获异常直接死掉 —— 那会把 pulling 永远
            #   留在 True, 之后每次粘贴都在 _wait_pull 里干等(最长 1 小时)。
            ok, msg = False, f"拉取异常: {type(exc).__name__}: {exc}"
    with _PENDING_LOCK:
        cur = _PENDING.get(batch_dir)
        cancelled = bool(cur is not None and cur.get("cancel"))
        if cur is not None:
            cur["pulling"] = False
            if ok and not cancelled:
                cur["fetched"] = True
                cur["failed"] = False
            elif not cancelled:
                cur["failed"] = True      # ★ 0.5.27: 失败态 → 不再吞键/补发
    if ok and not cancelled:
        _maybe_auto_paste(batch_dir)  # ★ 0.5.26: 有挂起的粘贴手势 → 补发 Ctrl+V
    elif not cancelled:
        _disarm_autopaste(batch_dir)
    if cancelled:
        # 旧批被新清单顶掉了 → 现在文件句柄已关, 可以删干净。
        # ★ 0.5.23: 不能无条件 force 删 —— 若这一批刚好又被开始时拉取
        #   (pulling=True), 抢删会把别人正在写的目录删了。只在仍标着
        #   cancel 且没人在拉时才删。
        with _PENDING_LOCK:
            cur2 = _PENDING.get(batch_dir)
            do_del = bool(cur2 is not None and cur2.get("cancel")
                          and not cur2.get("pulling"))
            if do_del:
                _PENDING.pop(batch_dir, None)
        if do_del:
            if not _rmtree_batch(batch_dir):
                # ★ 0.5.29: 删不掉(文件被占用) → 起重试线程, 别留孤儿目录
                threading.Thread(target=_retry_delete, args=(batch_dir,),
                                 daemon=True, name="ClipRetryDel").start()
        return
    if not ok:
        try:
            print(f"[clip] !! 拉取失败: {msg}", flush=True)
        except Exception:  # noqa: BLE001
            pass


def _pull_batch(batch_dir: str, st: dict):
    peer = st.get("peer") or _PEER_HOST
    fid = st.get("fid") or ""
    manifest = st.get("manifest") or []
    if not peer:
        return False, "不知道对端地址"
    return pull_files(peer, CLIPBOARD_PORT, fid, manifest, batch_dir,
                      cancel=st.get("cancel_ev"))


def pull_files(host: str, port: int, fid: str, manifest: list,
               batch_dir: str, cancel=None) -> tuple:
    """粘贴时向发送端拉取这批文件(发送端见 ClipInbox._serve_pull)。

    cancel: threading.Event —— 置位则尽快中止(旧批被新清单顶掉时用)。
    """
    try:
        sock = socket.create_connection((host, port),
                                        timeout=CONNECT_TIMEOUT_S)
    except OSError as exc:
        return False, f"连不上 {host}:{port} ({exc})"
    total = sum(int(e.get("size", 0)) for e in manifest)
    if len(manifest) > MAX_FILES:
        try: sock.close()
        except OSError: pass
        return False, f"文件数过多({len(manifest)})"
    if total > MAX_FILE_BYTES:
        try: sock.close()
        except OSError: pass
        return False, f"文件总量过大({total} 字节)"
    if len(manifest) == 1:
        _pname = str(manifest[0].get("name") or "文件")
    else:
        _pname = f"{len(manifest)} 个文件"
    tok = _prog_start(_pname, total)
    try:
        print(f"[clip] 粘贴 → 向 {host} 拉取 {len(manifest)} 个文件"
              f"({total / 1048576:.1f} MB)…", flush=True)
    except Exception:  # noqa: BLE001
        pass
    t0 = time.monotonic()
    got = 0
    cur_fh = None
    cur_left = 0
    cur_idx = -1
    done_idx: set = set()          # 0.5.28: 收完的清单下标(重复 FILE_END 不重复计)
    seen_idx: set = set()          # ★ 0.5.31: 收到过 FILE_START 的下标(拒重复头)
    finished = 0                   # 完整收完(见过的 K_FILE_END)的文件数
    err = ""
    ok = False
    try:
        sock.settimeout(IO_TIMEOUT_S)
        send_frame(sock, K_PULL, str(fid).encode("utf-8"))
        os.makedirs(batch_dir, exist_ok=True)
        while True:
            if cancel is not None and cancel.is_set():
                err = "已取消(被新清单顶掉)"
                break
            fr = read_frame(sock)
            if fr is None:
                err = "对端断开"
                break
            kind, payload = fr
            if kind == K_FILE_START:
                if len(payload) < 10:          # 0.5.23: 畸形帧别抛 struct.error
                    err = "文件帧头部非法"
                    break
                idx, size = struct.unpack("<HQ", payload[:10])
                if idx >= len(manifest):
                    err = "文件帧头部非法"
                    break
                if idx in seen_idx:
                    # ★ 0.5.31: 与 _handle 同口径 —— 重复头会 open("wb") 截断已收文件
                    err = "重复的文件头"
                    break
                seen_idx.add(idx)
                _want = int(manifest[idx].get("size", 0) or 0)
                if int(size) != _want:
                    # ★ 0.5.28: 帧内长度必须与清单声明一致
                    err = "文件长度与清单不一致"
                    break
                rel = sanitize_relpath(manifest[idx].get("name", ""))
                if not rel:
                    err = f"非法路径 {manifest[idx].get('name')!r}"
                    break
                dest = _safe_dest(batch_dir, rel)
                if not dest:
                    err = f"非法路径 {manifest[idx].get('name')!r}"
                    break
                if cur_fh is not None:
                    err = "文件帧重叠(缺少 FILE_END)"
                    break
                os.makedirs(os.path.dirname(dest) or batch_dir,
                            exist_ok=True)
                try:
                    cur_fh = open(dest, "wb")
                except OSError as exc:
                    err = f"文件创建失败: {exc}"
                    break
                cur_left = int(size)
                cur_idx = idx
            elif kind == K_FILE_DATA:
                if cur_fh is None:
                    err = "文件数据先于头部"
                    break
                if cur_left <= 0 or len(payload) > cur_left:
                    err = "文件数据超出声明长度"
                    break
                try:
                    cur_fh.write(payload)
                except OSError as exc:
                    err = f"文件写入失败: {exc}"
                    break
                cur_left -= len(payload)
                got += len(payload)
                if got > MAX_FILE_BYTES:
                    err = "文件总量超限"
                    break
                _prog_update(got, t0, tok)
            elif kind == K_FILE_END:
                if cur_fh is None:
                    # ★ 0.5.28: 重复 FILE_END 会让 finished 虚增 → 缺文件的清单
                    #   也能过 K_DONE 校验
                    err = "意外的 FILE_END"
                    break
                cur_fh.close()
                cur_fh = None
                if cur_left > 0:
                    err = f"文件长度不足(差 {cur_left} 字节)"
                    break
                done_idx.add(cur_idx)
                finished = len(done_idx)
            elif kind == K_DONE:
                if cur_fh is not None:
                    # ★ 0.5.31: K_DONE 时还开着句柄 = 半截文件, 与 _handle 同口径
                    err = "文件帧未结束"
                    break
                if finished < len(manifest):
                    err = f"文件不完整(只收到 {finished}/{len(manifest)})"
                    break
                ok = True
                break
            elif kind == K_ACK:
                err = payload[1:].decode("utf-8", errors="replace") or "对端拒收"
                break
            else:
                err = f"意外的帧 {kind}"
                break
        if cur_fh is not None:
            try:
                cur_fh.close()
            except OSError:
                pass
            cur_fh = None
        try:
            send_frame(sock, K_ACK,
                       (b"\x01" if ok else b"\x00") +
                       (b"ok" if ok else err.encode("utf-8")[:200]))
        except OSError:
            pass
        dt = max(1e-6, time.monotonic() - t0)
        _prog_end(ok, "" if ok else err, tok)
        if ok:
            try:
                print(f"[clip] 拉取完成 {got / 1048576:.1f} MB 用时 {dt:.1f}s",
                      flush=True)
            except Exception:  # noqa: BLE001
                pass
        return ok, ("ok" if ok else err)
    except Exception as exc:  # noqa: BLE001  含 struct.error 等畸形帧
        _prog_end(False, str(exc), tok)
        return False, f"拉取中断: {exc}"
    finally:
        # ★ 0.5.23: 句柄必须在 finally 里关 —— 之前异常路径(磁盘满/畸形帧)
        #   会漏一个打开的文件句柄, Windows 上锁着文件, 之后 rmtree 删不掉。
        if cur_fh is not None:
            try:
                cur_fh.close()
            except OSError:
                pass
        try:
            sock.close()
        except OSError:
            pass


cb.set_files_hooks(rendered=_on_files_rendered, cleared=_on_files_cleared,
                   prepare=_on_files_prepare, mark=_on_files_marked)


# --- 接收 -------------------------------------------------------------

class ClipInbox(_BoundThread):
    """接收对端"复制"的内容: 剪贴板数据 + (可选)文件, 落盘后回调。

    回调 ``on_payload(payload)``: 与原来一样, payload 是 {fmt: bytes},
    交给 clipboard.apply() 写进本机剪贴板。文件落盘后额外回调一次
    ``{files: pack_paths(实际落盘路径)}``。
    """

    def __init__(self, port: int = CLIPBOARD_PORT, on_payload=None,
                 recv_root: str | None = None,
                 max_clip: int = MAX_CLIP_BYTES,
                 max_files: int = MAX_FILE_BYTES):
        super().__init__("ClipInbox", port, socket.SOCK_STREAM)
        self._on_payload = on_payload
        self.recv_root = recv_root or default_recv_root()
        self.max_clip = int(max_clip)
        self.max_files = int(max_files)
        self.stats = {"links": 0, "payloads": 0, "file_sets": 0,
                      "files": 0, "bytes": 0, "rejected": 0}
        self.last_error: str | None = None
        self.last_recv_dir: str | None = None

    def set_handler(self, fn) -> None:
        self._on_payload = fn

    def bind_now(self) -> None:
        super().bind_now()
        assert self._sock is not None
        if self.port == 0:
            self.port = self._sock.getsockname()[1]
        try:
            self._sock.listen(1)
        except OSError:
            pass

    def run(self) -> None:
        s = self._sock
        if s is None:
            return
        s.settimeout(0.5)
        try:
            os.makedirs(self.recv_root, exist_ok=True)
            _prune_batches(self.recv_root)
        except OSError:
            pass
        while not self._stop_ev.is_set():     # ★ 0.5.27: 基类属性已改名(不遮 Thread._stop)
            try:
                conn, _addr = s.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError as exc:
                # ★ 0.5.33: stop() 之外的瞬时 OSError(如排队连接被对端 RST 报 WSAECONNRESET)
                #   不能 break 打死监听线程 —— 线程死后 _clip_rx 非 None 永不重建, 剪贴板互传全静默失效
                if self._stop_ev.is_set():
                    break
                self.stats["accept_errors"] = self.stats.get("accept_errors", 0) + 1
                if self.stats["accept_errors"] <= 5 or self.stats["accept_errors"] % 100 == 0:
                    try:
                        print(f"[clip] !! 接收监听 accept 异常"
                              f"({self.stats['accept_errors']}): {exc}", flush=True)
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(0.05)
                continue
            self.stats["links"] += 1
            # ★ 0.5.28: 连接交给独立线程处理 —— K_PULL 的大文件发送可长达数分钟,
            #   以前在 accept 线程里同步跑, 期间别的剪贴板连接全部排队直到发送端
            #   等 ACK 超时(300s)。
            try:
                threading.Thread(target=self._serve_conn, args=(conn,),
                                 daemon=True, name="ClipInboxConn").start()
            except Exception as exc:  # noqa: BLE001
                self.stats["rejected"] += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                try:
                    conn.close()
                except OSError:
                    pass

    def _serve_conn(self, conn: socket.socket) -> None:
        """单条连接的完整处理(在独立线程里跑)。"""
        try:
            self._handle(conn)
        except Exception as exc:  # noqa: BLE001
            self.stats["rejected"] += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(IO_TIMEOUT_S)
        self.last_error = None          # ★ 0.5.27: 成功接收别留着上一轮的旧错误
        clip = bytearray()
        clip_total: int | None = None
        manifest: list[dict] = []
        doc = {"files": [], "total": 0, "id": ""}
        fid = ""
        # ★ 0.5.29: 加随机后缀 —— 同一毫秒并发两条连接会撞同一个目录
        batch_dir = os.path.join(
            self.recv_root,
            time.strftime("%Y%m%d-%H%M%S") +
            f"-{int(time.time() * 1000) % 1000:03d}-{uuid.uuid4().hex[:6]}")
        saved: list[str] = []
        total_written = 0
        cur_fh = None
        cur_left = 0
        cur_idx = -1
        seen_idx: set = set()          # ★ 0.5.29: 收到过 K_FILE_START 的下标
        seen_dest: set = set()         # ★ 0.5.33: 本批已占用的目标路径(防同路径覆盖)
        done_idx: set = set()          # ★ 0.5.29: 完整收完(K_FILE_END)的下标
        items_pending: dict = {}       # ★ 0.5.30: K_CLIP_END 的文本/图片, 等 K_DONE 一起写
        clip_total: int | None = None  # ★ 0.5.30: K_CLIP_START 声明的字节数
        ok = False
        try:
            while True:
                fr = read_frame(conn)
                if fr is None:
                    # ★ 没有 K_DONE 就断了 = 对端**主动中止**了本次传输
                    #   (典型原因: 源文件在采样之后被用户剪切/移走/删除)。
                    #   这是我们自己的正常退路, 不是协议错误 —— 记成信息,
                    #   不要用 "[clip] !!" 吓用户(2026-10-25)。
                    self.last_error = ABORTED_NOTE
                    break
                kind, payload = fr
                if kind == K_CLIP_START:
                    if len(payload) < 8:        # 0.5.23: 畸形帧
                        self.last_error = "剪贴板帧头部非法"
                        break
                    (clip_total,) = struct.unpack("<Q", payload[:8])
                    clip.clear()
                    if clip_total > self.max_clip:
                        self.stats["rejected"] += 1
                        self.last_error = f"剪贴板内容过大({clip_total})"
                        break
                elif kind == K_CLIP_DATA:
                    clip += payload
                    if len(clip) > self.max_clip:
                        self.last_error = "剪贴板内容超限"
                        break
                elif kind == K_CLIP_END:
                    items = cb.unmarshall(bytes(clip))
                    if not items:
                        self.last_error = "内容解码失败"
                        break
                    files_raw = items.pop(cb.FMT_FILES, b"")
                    if files_raw:
                        doc = cb.unpack_file_manifest(files_raw)
                        manifest = doc["files"]
                        fid = doc.get("id", "")
                        # ★ 0.5.28: 清单上限在**收到清单时**就卡(放在 K_CLIP_END
                        #   里: break 后统一走"发 ACK + _drain"的拒绝路径; 之前
                        #   放在尾部直接 send ACK 就 return, 跳过了 _drain →
                        #   对端未读数据触发 RST, ACK 被冲掉, 对端只看到"中断")
                        _mtotal = sum(int(e.get("size", 0) or 0)
                                      for e in manifest)
                        if len(manifest) > MAX_FILES or \
                                len(manifest) > int(self.max_files):
                            self.stats["rejected"] += 1
                            self.last_error = f"文件数过多({len(manifest)})"
                            break
                        _mlim = min(int(MAX_FILE_BYTES), int(self.max_files))
                        if _mtotal > _mlim:
                            self.stats["rejected"] += 1
                            self.last_error = f"文件总量过大({_mtotal} 字节)"
                            break
                    if clip_total is not None and len(clip) != clip_total:
                        # ★ 0.5.30: 声明长度必须与实收一致(截断/超发都拒)
                        self.last_error = (
                            f"剪贴板长度不符(声明 {clip_total} 实收 {len(clip)})")
                        break
                    if items:
                        print(f"[clip] 收到 {cb.describe(items)} / "
                              f"{len(clip)} 字节", flush=True)
                        # ★ 0.5.30: 先暂存 —— 文件路径在 K_DONE 才齐, 一起写一次
                        #   剪贴板(以前先写文本/图片, K_DONE 再 apply 文件会
                        #   EmptyClipboard 把前面的清掉)
                        items_pending = items
                elif kind == K_PULL:
                    # 对端粘贴时来拉文件(0.5.16「粘贴才传」) —— 发完即止
                    self._serve_pull(conn, payload)
                    return
                elif kind == K_FILE_START:
                    if len(payload) < 10:       # 0.5.23: 畸形帧别抛 struct.error
                        self.last_error = "文件帧头部非法"
                        break
                    idx, size = struct.unpack("<HQ", payload[:10])
                    if idx >= len(manifest) or size > self.max_files:
                        self.last_error = "文件帧头部非法"
                        break
                    if cur_fh is not None:
                        # 0.5.23: 上一个文件还没 K_FILE_END 就来了新头 →
                        # 直接覆盖会把旧句柄漏掉(锁着文件, 之后删不掉)
                        self.last_error = "文件帧重叠(缺少 FILE_END)"
                        break
                    if idx in seen_idx:
                        # ★ 0.5.29: 重复的文件头会把同一路径写两遍/计数虚增
                        self.last_error = "重复的文件头"
                        break
                    entry = manifest[idx]
                    try:
                        _want_sz = max(0, int(entry.get("size", 0) or 0))
                    except (TypeError, ValueError):
                        _want_sz = 0
                    if int(size) != _want_sz:
                        # ★ 0.5.29: 帧内长度必须与清单一致(与 pull_files 同口径)
                        self.last_error = "文件长度与清单不一致"
                        break
                    seen_idx.add(idx)
                    rel = sanitize_relpath(entry.get("name", ""))
                    if not rel:
                        self.stats["rejected"] += 1
                        self.last_error = f"非法路径 {entry.get('name')!r}"
                        break
                    os.makedirs(batch_dir, exist_ok=True)
                    dest = _safe_dest(batch_dir, rel)
                    if not dest:
                        self.stats["rejected"] += 1
                        self.last_error = f"非法路径 {entry.get('name')!r}"
                        break
                    _dn = os.path.normcase(dest)
                    if _dn in seen_dest:
                        self.stats["rejected"] += 1
                        self.last_error = f"清单目标路径重复: {rel}"
                        break
                    try:
                        os.makedirs(os.path.dirname(dest) or batch_dir,
                                    exist_ok=True)
                        if os.path.isdir(dest):
                            raise IsADirectoryError(dest)
                        cur_fh = open(dest, "wb")
                    except OSError as exc:
                        # ★ 0.5.33: 磁盘满/路径超长/文件与目录冲突 → 走统一 NACK + drain + 日志
                        self.last_error = f"文件创建失败: {exc}"
                        break
                    seen_dest.add(_dn)
                    cur_left = int(size)
                    cur_idx = idx
                    saved.append(dest)
                elif kind == K_FILE_DATA:
                    if cur_fh is None:
                        self.last_error = "文件数据先于头部"
                        break
                    # ★ 0.5.27: 与 pull_files 同口径 —— 声明长度之外的数据拒收
                    if cur_left <= 0 or len(payload) > cur_left:
                        self.last_error = "文件数据超出声明长度"
                        break
                    try:
                        cur_fh.write(payload)
                    except OSError as exc:
                        self.last_error = f"文件写入失败: {exc}"
                        break
                    cur_left -= len(payload)
                    total_written += len(payload)
                    if total_written > self.max_files:
                        self.last_error = "文件总量超限"
                        break
                elif kind == K_FILE_END:
                    if cur_fh is None:
                        # ★ 0.5.28: 重复/凭空 FILE_END 不能放过(否则协议状态被绕)
                        self.last_error = "意外的 FILE_END"
                        break
                    try:
                        cur_fh.close()
                    except OSError as exc:
                        cur_fh = None
                        self.last_error = f"文件落盘/关闭失败: {exc}"
                        break
                    cur_fh = None
                    if cur_left > 0:
                        self.last_error = f"文件长度不足(差 {cur_left} 字节)"
                        break
                    done_idx.add(cur_idx)
                elif kind == K_DONE:
                    # ★ 0.5.29: K_DONE 前必须没有半开句柄、且收到的文件数 == 清单
                    if cur_fh is not None:
                        self.last_error = "文件帧未结束"
                        break
                    if seen_idx and len(done_idx) != len(manifest):
                        self.last_error = (
                            f"文件数量与清单不一致({len(done_idx)}/{len(manifest)})")
                        break
                    ok = True
                    break
            if ok:
                # ★ ACK 放到落盘/登记/emit **之后** 再发: 对端收到 ACK 就返回,
                #   若先 ACK 再处理, 调用方立刻读 last_recv_dir / 回调时还没准备好
                #   (0.5.16 加懒加载时暴露的竞态, 老测试也偶发)。
                # ★ 0.5.30: 合并文本/图片与文件路径成**一次** apply, 并检查其
                #   返回值 —— apply 失败(剪贴板被占)不能 ACK 成功丢内容
                payload: dict = dict(items_pending)
                if saved:
                    self.stats["file_sets"] += 1
                    self.stats["files"] += len(saved)
                    self.stats["bytes"] += total_written
                    self.last_recv_dir = batch_dir
                    print(f"[clip] 收到 {len(saved)} 个文件"
                          f"({total_written} 字节) -> {batch_dir}",
                          flush=True)
                    # 先登记(等粘贴落位后清), 再 emit(emit 里会把路径放上剪贴板)
                    register_pending_batch(batch_dir, saved)
                    payload[cb.FMT_FILES] = cb.pack_paths(saved)
                elif manifest:
                    # ★ 0.5.16「粘贴才传」: 只来了清单 —— 把"将来会落地"的路径
                    #   挂上剪贴板(延迟渲染); 文件等用户粘贴时才去对端拉。
                    paths = []
                    for e in manifest:
                        rel = sanitize_relpath(e.get("name", ""))
                        if rel:
                            dest = _safe_dest(batch_dir, rel)
                            if dest:
                                paths.append(dest)
                    if paths:
                        self.stats["lazy_sets"] = \
                            self.stats.get("lazy_sets", 0) + 1
                        print(f"[clip] 收到清单 {len(paths)} 个文件"
                              f"({doc.get('total', 0)} 字节) — 粘贴时再拉取",
                              flush=True)
                        register_lazy_batch(batch_dir, paths, fid,
                                            _PEER_HOST, manifest)
                        payload[cb.FMT_FILES] = cb.pack_paths(paths)
                if payload:
                    if self._emit(payload) is False:
                        ok = False
                        self.last_error = "写入剪贴板失败(被别的程序占用)"
                    else:
                        self.stats["payloads"] += 1
            if ok:
                send_frame(conn, K_ACK, b"\x01" + b"ok")
            else:
                send_frame(conn, K_ACK, b"\x00" + (self.last_error or "失败")
                           .encode("utf-8")[:200])
                # ★ 拒收时对端可能还在灌数据。直接 close 会因为"接收缓冲里还有
                #   未读数据"而发 RST, 把刚发出去的 ACK 一起冲掉 —— 发送端只
                #   看到连接被重置, 日志里就成了含糊的"对端没有确认"(实测)。
                #   这里先短时间把对端数据读掉再关, 让 ACK 能正常送达。
                _drain(conn)
                if self.last_error == ABORTED_NOTE:
                    print(f"[clip] {self.last_error}（半截数据已丢弃）",
                          flush=True)
                elif self.last_error:
                    print(f"[clip] !! 接收失败: {self.last_error}", flush=True)
        finally:
            if cur_fh is not None:
                try:
                    cur_fh.close()
                except OSError:
                    pass
            if not ok:
                # ★ 0.5.23: 半截失败的批次没人登记(_PENDING 只收 ok 的), 之前就
                #   一直躺在 received\ 里直到重启 prune 才清。现在当场删掉。
                # ★ 0.5.29: 不再限定 saved 非空 —— open() 失败时目录已建但 saved
                #   为空, 以前会漏删空目录树
                # ★ 0.5.30: 已 register_* 后失败(emit 失败) → 一并撤掉登记
                try:
                    with _PENDING_LOCK:
                        _PENDING.pop(batch_dir, None)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    shutil.rmtree(batch_dir, ignore_errors=True)
                except OSError:
                    pass

    def _serve_pull(self, conn: socket.socket, payload: bytes) -> None:
        """对端粘贴时来拉文件(0.5.16) —— 把这份清单的源文件按帧发过去。"""
        fid = payload.decode("utf-8", errors="replace").strip()
        entries = lookup_outgoing(fid)
        if not entries:
            try:
                send_frame(conn, K_ACK,
                           b"\x00" + "清单已过期(请重新复制)".encode("utf-8"))
            except OSError:
                pass
            return
        total = sum(int(e.get("size", 0)) for e in entries)
        print(f"[clip] 对端粘贴 → 按需发送 {len(entries)} 个文件"
              f"({total / 1048576:.1f} MB)", flush=True)
        t0 = time.monotonic()
        sent = 0
        try:
            for idx, e in enumerate(entries):
                src = e.get("src")
                size = int(e.get("size", 0))
                if not src or not os.path.exists(src):
                    send_frame(conn, K_ACK,
                               b"\x00" + ("源文件已不存在(可能被移动或删除): "
                                            + str(e.get("name") or src))
                               .encode("utf-8")[:150])
                    return
                try:
                    fh = open_shared_read(src)
                except OSError as exc:
                    # ★ 0.5.29: 先打开再发 FILE_START —— 以前先发头、打开失败直接
                    #   断开, 对端已按头建了空文件, 错误也变成含糊的"对端断开"
                    send_frame(conn, K_ACK,
                               b"\x00" + ("无法读取源文件: " + str(exc))
                               .encode("utf-8")[:150])
                    return
                send_frame(conn, K_FILE_START, struct.pack("<HQ", idx, size))
                with fh:
                    left = size
                    while left > 0:
                        piece = fh.read(min(CHUNK, left))
                        if not piece:
                            break
                        send_frame(conn, K_FILE_DATA, piece)
                        left -= len(piece)
                        sent += len(piece)
                if left > 0:
                    send_frame(conn, K_ACK,
                               b"\x00" + "源文件读不满".encode("utf-8"))
                    return
                send_frame(conn, K_FILE_END)
            send_frame(conn, K_DONE)
            fr = read_frame(conn)
            ok = bool(fr and fr[0] == K_ACK and fr[1][:1] == b"\x01")
            dt = max(1e-6, time.monotonic() - t0)
            if ok:
                print(f"[clip] 按需发送完成 {sent / 1048576:.1f} MB "
                      f"用时 {dt:.1f}s", flush=True)
            else:
                print(f"[clip] !! 按需发送未确认({sent / 1048576:.1f} MB)",
                      flush=True)
        except OSError as exc:
            print(f"[clip] !! 按需发送中断: {exc}", flush=True)

    def _emit(self, payload: dict) -> bool:
        """调用上层写入剪贴板。返回 False = 明确失败(on_payload 返回 False 或抛
        异常); 返回非 False(含 None, 测试/无返回值回调) 视为成功。"""
        if self._on_payload is None or not payload:
            return True
        try:
            r = self._on_payload(payload)
        except Exception:  # noqa: BLE001
            return False
        return r is not False


# --- 发送 -------------------------------------------------------------

def _drain(conn: socket.socket, budget_s: float = 0.4,
           max_bytes: int = 8 << 20) -> None:
    """把对端还在发来的数据读掉一点, 避免 close 触发 RST 冲掉我们发出去的 ACK。"""
    deadline = time.monotonic() + budget_s
    total = 0
    try:
        conn.settimeout(0.05)
        while time.monotonic() < deadline and total < max_bytes:
            try:
                chunk = conn.recv(65536)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return
            if not chunk:
                return
            total += len(chunk)
    except OSError:
        pass


class ClipOutbox:
    """把"要发出去的内容"排队, 由**单一线程**串行发送。

    ★ 为什么要有队列: 复制文件可能是几百 MB, 绝不能占着剪贴板轮询线程;
      而两次复制若各起一个线程, 对端可能同时收到两份内容(剪贴板只该有一个
      当前值)。串行队列保证"后一次复制排在前一次之后", 语义干净。
    """

    def __init__(self, host: str, port: int = CLIPBOARD_PORT):
        self.host = host
        self.port = port
        self._q: list[tuple[bytes, list[dict]]] = []
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="ClipOutbox")
        self.sent = 0
        self.failed = 0
        self.last_error: str | None = None
        self.bytes_sent = 0
        self.cancelled = 0
        # ★ 在途传输的取消开关(见 push_clipboard 的 cancel 参数)
        self._cancel = threading.Event()
        self._busy = False
        # 进度节流状态
        self._prog_t = 0.0
        self._prog_last = -1.0
        self._t0 = 0.0

    def start(self) -> None:
        self._thread.start()

    def put(self, blob: bytes, entries: list[dict] | None = None) -> None:
        with self._lock:
            self._q.append((blob, entries or []))
        self._wake.set()

    def cancel_current(self) -> None:
        """中止**在途**那一份传输(排队中的不受影响)。"""
        self._cancel.set()

    def stop(self) -> None:
        # 停止服务时也中止在途传输 —— 否则一个 2GB 的传输会把线程占住,
        # 进程退出要等它, 用户以为"关不掉"。
        self._cancel.set()
        self._stop.set()
        self._wake.set()

    # -- 进度(节流: 最多 2 行/秒, 且进度至少变化 1%) --------------------
    def _on_progress(self, done: int, total: int) -> None:
        now = time.monotonic()
        frac = (done / total) if total > 0 else 0.0
        if frac >= 1.0:
            return                          # 收尾由 _log_done 统一打印
        # ★ 两个条件都必须满足才打印(时间 + 进度), 否则会把日志刷爆:
        #   实测"或"的写法在 1% 步进下每次都会通过 -> 一个 200MB 传输打几百行。
        if now - self._prog_t < 0.5:
            return
        if frac - self._prog_last < 0.01:
            return
        self._prog_t = now
        self._prog_last = frac
        speed = 0.0
        if self._t0 > 0 and now > self._t0:
            speed = done / (now - self._t0) / (1024 * 1024)
        print(f"[clip] 发送中 {frac * 100:.0f}% "
              f"({done / 1048576:.1f}/{total / 1048576:.1f} MB"
              + (f", {speed:.1f} MB/s" if speed > 0 else "") + ")",
              flush=True)

    def _log_done(self, ok: bool, sent: int, msg: str) -> None:
        dt = max(1e-6, time.monotonic() - self._t0) if self._t0 else 0.0
        mb = sent / 1048576
        if ok:
            speed = f", {mb / dt:.1f} MB/s" if dt > 0 else ""
            print(f"[clip] 已发送 {mb:.1f} MB 用时 {dt:.1f}s{speed}", flush=True)
        else:
            print(f"[clip] !! 发送未完成({mb:.1f} MB 已发): {msg}", flush=True)

    def stats(self) -> dict:
        """供 GUI 展示(状态窗口的"剪贴板"一行)。"""
        return {
            "sent": self.sent,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "bytes_sent": self.bytes_sent,
            "queued": len(self._q),
            "busy": self._busy,
            "last_error": self.last_error,
        }

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(0.5)
            self._wake.clear()
            while not self._stop.is_set():
                # ★ 0.5.30: 先清上一轮取消位再取任务 —— 以前 pop 之后才 clear,
                #   这中间 cancel_current() 置的位会被清掉(在途传输停不下来)
                self._cancel.clear()
                with self._lock:
                    if not self._q:
                        break
                    blob, entries = self._q.pop(0)
                if self._stop.is_set():
                    break                     # ★ 0.5.29: stop() 后别清 _cancel 接着发
                self._busy = True
                self._t0 = time.monotonic()
                self._prog_t = 0.0
                self._prog_last = -1.0
                try:
                    ok, sent, msg = push_clipboard(
                        self.host, self.port, blob, entries,
                        on_progress=self._on_progress, cancel=self._cancel)
                except Exception as exc:  # noqa: BLE001
                    # ★ 0.5.29: 未预期异常以前直接杀死发送线程(_busy 永 True, 队列
                    #   永久不消费)
                    ok, sent, msg = False, 0, f"{type(exc).__name__}: {exc}"
                # ★ 先更新计数再打日志: 日志里有 print + 浮点运算,
                #   放在计数前会让"接收端已收到 3 份"与"发送端 sent==3"
                #   之间多出一个窗口(测试里表现为偶发 2 == 3)。
                self._busy = False
                self.bytes_sent += sent
                if ok:
                    self.sent += 1
                elif msg == "已取消":
                    self.cancelled += 1
                else:
                    self.failed += 1
                    self.last_error = msg
                self._log_done(ok, sent, msg)


# FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
_FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
_GENERIC_READ = 0x80000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80


def open_shared_read(path: str):
    """以"读写删全共享"方式以二进制读打开文件。

    ★★★ 为什么不能用 `open()`(2026-10-25 用户实测报障):
      用户剪切文件、粘贴到本机另一个目录, 移动失败并提示文件被占用 ——
      而那是**纯本机操作**。原因是我们正在把该文件发给对端: Python 的
      `open()` 在 Windows 上共享 READ|WRITE 但**不共享 DELETE**, 而同卷
      移动就是 rename, 需要 DELETE 权限, 于是资源管理器被拒(WinError 32)。

      实测: 普通 open() 期间 os.replace -> PermissionError 32;
            全共享打开期间 os.replace -> 成功, 且移动后仍能从原句柄读完
            (句柄跟着文件走, 不因改名失效)。

    失败时退回普通 open(): 宁可短暂占用文件, 也不能让传输整个做不了。
    """
    if os.name != "nt":
        return open(path, "rb")
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        h = k32.CreateFileW(path, _GENERIC_READ, _FILE_SHARE_ALL, None,
                            _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
        invalid = wintypes.HANDLE(-1).value
        if not h or int(h) == int(invalid):
            return open(path, "rb")
        # open_osfhandle 接管句柄所有权: 关文件对象即关句柄, 不要重复 CloseHandle
        try:
            fd = msvcrt.open_osfhandle(int(h), os.O_RDONLY | os.O_BINARY)
        except OSError:
            # ★ 0.5.27: 接管失败 → 自己 CloseHandle, 别漏句柄
            k32.CloseHandle(h)
            return open(path, "rb")
        try:
            return io.open(fd, "rb", closefd=True)
        except Exception:  # noqa: BLE001
            # ★ 0.5.31: io.open 失败要把 fd 关掉(否则落到外层 except 回退普通 open 时
            #   fd 永远泄漏)
            try:
                os.close(fd)
            except OSError:
                pass
            return open(path, "rb")
    except Exception:  # noqa: BLE001
        return open(path, "rb")


def push_clipboard(host: str, port: int, blob: bytes,
                   entries: list[dict] | None = None,
                   timeout: float = ACK_TIMEOUT_S,
                   on_progress=None,
                   cancel: "threading.Event | None" = None) -> tuple[bool, int, str]:
    """把一份剪贴板内容(可选带文件)推给对端。返回 (成功, 发送字节, 说明)。

    on_progress(sent, total)  每传一段回调一次(由调用方自行节流/打印)
    cancel                    threading.Event, 置位后在下一个分块处中止
                              (返回 (False, 已发字节, "已取消"))

    ★ 为什么需要这两个参数(2026-10-23 审查项 #5): 传 200MB 文件时旧实现
      在整个过程中**一句话都不打印**, 用户完全不知道是在传、卡住了、还是
      根本失败了; 也无法中止 —— 只能杀进程。现在进度会进日志窗口,
      取消挂在"停止"上(停止服务即中止在途传输)。
    """
    entries = entries or []
    if not blob:
        return False, 0, "空内容"
    if len(blob) > MAX_CLIP_BYTES:
        return False, 0, f"内容过大({len(blob)} 字节)"
    total_files = sum(int(e.get("size", 0)) for e in entries)
    if total_files > MAX_FILE_BYTES:
        return False, 0, f"文件总量过大({total_files} 字节)"
    if len(entries) > MAX_FILES:
        return False, 0, f"文件数过多({len(entries)})"
    try:
        sock = socket.create_connection((host, port),
                                        timeout=CONNECT_TIMEOUT_S)
    except OSError as exc:
        return False, 0, f"连不上 {host}:{port} ({exc})"
    total = len(blob) + total_files

    def _tick() -> bool:
        """回调进度; 返回 True 表示调用方要求取消。"""
        if on_progress is not None:
            try:
                on_progress(sent, total)
            except Exception:              # noqa: BLE001
                pass
        return bool(cancel is not None and cancel.is_set())

    sent = 0
    try:
        sock.settimeout(IO_TIMEOUT_S)
        send_frame(sock, K_CLIP_START, struct.pack("<Q", len(blob)))
        for off in range(0, len(blob), CHUNK):
            if _tick():
                return False, sent, "已取消"
            piece = blob[off:off + CHUNK]
            send_frame(sock, K_CLIP_DATA, piece)
            sent += len(piece)
        send_frame(sock, K_CLIP_END)
        for idx, e in enumerate(entries):
            src = e.get("src")
            size = int(e.get("size", 0))
            if not src:
                return False, sent, f"缺少源路径: {e.get('name')}"
            if not os.path.exists(src):
                # 用户可能已经把这个文件移走/删掉了(剪切粘贴)。此时**不要**
                # 发半截: 直接整批失败并说清原因, 对端不会落地半个文件。
                return False, sent, (
                    f"源文件已不存在(可能被移动或删除): {e.get('name') or src}")
            try:
                fh = open_shared_read(src)
            except OSError as exc:
                # ★ 0.5.30: 先打开成功再发 FILE_START —— 以前先发头, 打开失败
                #   (独占锁/权限/变目录)时对端已按头建了空文件, 真实原因也丢了
                return False, sent, f"无法读取源文件: {exc}"
            send_frame(sock, K_FILE_START, struct.pack("<HQ", idx, size))
            # ★ 全共享打开: 传输期间用户仍可剪切/移动/删除这个文件
            with fh:
                left = size
                while left > 0:
                    if _tick():
                        return False, sent, "已取消"
                    piece = fh.read(min(CHUNK, left))
                    if not piece:
                        break
                    send_frame(sock, K_FILE_DATA, piece)
                    left -= len(piece)
                    sent += len(piece)
                if left > 0:
                    return False, sent, f"源文件读不满: {src}"
            send_frame(sock, K_FILE_END)
        send_frame(sock, K_DONE)
        _tick()                            # 100%: 让界面停在"已发完, 等确认"
        # ★ 0.5.31: 等 ACK 期间也要响应 cancel(停止服务/换 host) 与真正的超时区分
        _st, fr = _read_frame_cancellable(sock, time.monotonic() + timeout,
                                          cancel)
        if _st == "cancel":
            return False, sent, "已取消"
        if _st == "timeout":
            return False, sent, "等对端确认超时"
        if _st != "frame" or fr is None or fr[0] != K_ACK:
            return False, sent, "对端没有确认"
        ok = bool(fr[1][:1]) and fr[1][:1] == b"\x01"
        msg = fr[1][1:].decode("utf-8", errors="replace") or (
            "已送达" if ok else "对端拒收")
        return ok, sent, msg
    except OSError as exc:
        return False, sent, f"传输中断: {exc}"
    finally:
        try:
            sock.close()
        except OSError:
            pass
