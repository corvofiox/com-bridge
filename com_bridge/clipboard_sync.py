# -*- coding: utf-8 -*-
"""剪贴板变化检测 —— 只负责"本机复制了什么", 传输交给 clip_transfer.py。

## 分工(与 Deskflow 一致)
* **检测**: 轮询 `GetClipboardSequenceNumber()`, 变了才去读内容 ——
  比轮询内容便宜得多(`IClipboard::Time` / `MSWindowsClipboard::getTime`)。
* **防回环**: Deskflow 用**所有权标记**(`"Deskflow Ownership"` 格式)判断
  "这份内容是不是我自己写进去的"。照搬: 我们写剪贴板时带
  `"Com Bridge Ownership"`, 采样前先查它(见 `clipboard.is_owned_by_us`)。
  这比"写完后 1.2 秒内不采样"的时间窗可靠得多 —— 尤其对**文件**:
  落盘 + 设剪贴板可能几百毫秒, 时间窗早就过期了。
  (时间窗仍然保留, 用来吸收"标记被别的程序清掉"的极端情况。)
* **去重**: 与上次发出的内容哈希相同就跳过(用户可能重复复制同一份)。

## 传输
* 文本/HTML/图片 -> `cb.marshall()` 打包 -> `ClipOutbox.put(blob)` (TCP);
* 文件 -> 展开成条目 -> 清单放进剪贴板内容的 `files` 格式 ->
  同一连接上继续传文件内容。
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid

from . import clipboard as cb

# 轮询间隔: 剪贴板变化检测很便宜(只读序列号), 但也别太频繁
POLL_INTERVAL_S = 0.25
# 自己写入后忽略变化的兜底时间窗(主要防环手段是所有权标记, 见文件头)
SELF_WRITE_GRACE_S = 1.2


class ClipboardSync:
    """采集侧: 监听本机剪贴板变化, 交给回调发送。

    on_copy(blob: bytes)      文本/HTML/图片(已 marshall)
    on_files(blob, entries)   文件: 剪贴板内容(带 files 清单) + 待传条目
    """

    def __init__(self, on_copy, enabled: bool = True, on_files=None):
        self._on_copy = on_copy
        self._on_files = on_files
        self._enabled = enabled
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_seq = 0
        self._last_hash = b""
        self._last_files_hash = b""
        self._self_write_until = 0.0
        self._self_write_seq = -1
        self.stats = {"sent": 0, "files_sent": 0, "skipped_self": 0,
                      "skipped_same": 0, "skipped_big": 0, "errors": 0}

    # -- 生命周期 ----------------------------------------------------

    def start(self) -> None:
        self._stop.clear()                 # ★ 0.5.31: stop 后重新 start 线程立刻退出的问题
        self._last_seq = cb.sequence_number()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="ClipboardSync")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def note_self_write(self) -> None:
        """自己刚写过剪贴板: 不要把它当成"用户复制"。"""
        self._self_write_until = time.monotonic() + SELF_WRITE_GRACE_S
        # ★ 0.5.32: 远端 push 写进来后 "_last_hash"(上次本机发出的内容哈希)必须作废 ——
        #   否则 A(本机发)→B(对端发)→用户再复制 A 时 h==_last_hash 被 skipped_same
        #   吞掉, A 永远不再发给对端(两台剪贴板停在 B)
        self._last_hash = b""
        sq = None
        fn = getattr(cb, "last_apply_seq", None)
        if fn is not None:
            # ★ 0.5.32: 用 apply 持有剪贴板期间捕获的 seq —— 释放后再读可能已被用户的
            #   同时复制推进, 那样会把那份用户复制误当成自己写的而永久跳过
            try:
                sq = fn()
            except Exception:  # noqa: BLE001
                sq = None
        if sq is None:
            sq = cb.sequence_number()
        self._self_write_seq = sq
        self._last_seq = sq

    # -- 主循环 ------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception:  # noqa: BLE001
                self.stats["errors"] = self.stats.get("errors", 0) + 1
            self._stop.wait(POLL_INTERVAL_S)

    def _poll_once(self) -> None:
        if not self._enabled:
            return
        seq = cb.sequence_number()
        if seq == self._last_seq:
            return
        # ★ 防回环(第一道, Deskflow 的所有权标记): 是我们写的就整轮跳过
        if cb.is_owned_by_us():
            self._last_seq = seq
            self._last_hash = b""      # ★ 0.5.32: 剪贴板已是别处写入的内容 → 哈希作废
            self.stats["skipped_self"] = \
                self.stats.get("skipped_self", 0) + 1
            return
        # 第二道兜底: 时间窗(标记可能被别的程序清掉)
        # ★ 0.5.29: 只忽略自己刚写的那一版(seq == _self_write_seq)。以前宽限期内
        #   任何 seq 都直接提交掉 → 用户在对端粘贴后 1.2s 内复制的新内容被永久丢弃
        if time.monotonic() < self._self_write_until:
            if seq == self._self_write_seq:
                self._last_seq = seq
                self.stats["skipped_self"] = \
                    self.stats.get("skipped_self", 0) + 1
                return

        # -- 文件优先: 复制文件时剪贴板里往往还带着路径文本, 混发没意义 --
        if self._on_files is not None:
            paths = cb.sample_files()
            if paths is None:
                return          # ★ 0.5.30: 剪贴板打不开 → 下轮重试, 别提交 seq
            if paths:
                # ★ 0.5.28: seq 等回调成功后再提交(见下); 失败留待下一轮重试
                self._send_files(paths, seq)
                return

        payload = cb.sample()
        if payload is None:
            # ★ 0.5.23: 打不开剪贴板(被别的程序占着)时**不提交 seq** —— 下一轮重试。
            return
        if not payload:
            # ★ 0.5.29: 打开成功但内容不支持/为空 → 提交 seq, 别 4Hz 反复读大 DIB
            self._last_seq = seq
            self._last_hash = b""     # ★ 0.5.32: 剪贴板换了内容(只是不支持) → 哈希作废
            return
        if sum(len(v) for v in payload.values()) > cb.MAX_PAYLOAD:
            self._last_seq = seq          # 明确跳过(过大) → 提交 seq, 别反复读
            self._last_hash = b""         # ★ 0.5.32: 同上
            self.stats["skipped_big"] = self.stats.get("skipped_big", 0) + 1
            return
        blob = cb.marshall(payload)
        if not blob:
            self._last_seq = seq
            return
        h = hashlib.sha1(blob).digest()
        if h == self._last_hash:
            self._last_seq = seq
            self.stats["skipped_same"] = \
                self.stats.get("skipped_same", 0) + 1
            return
        # ★ 0.5.29: 采样到现在之间剪贴板若已被改动(对端 apply 刚写进来/用户又复制)
        #   或已变成我们自己的内容 → 别发这份陈旧内容, 留待下一轮按新状态处理
        if cb.is_owned_by_us():
            # 采样到现在剪贴板已变成我们自己的内容(对端 apply 刚写进来) → 别回发
            return
        try:
            print(f"[clip] 发送 {cb.describe(payload)} / "
                  f"{len(blob)} 字节", flush=True)
            self._on_copy(blob)
            # ★ 0.5.23: 发送成功后才记哈希 —— 之前先记后发, 回调抛异常时
            #   这份内容再也不会重发(下次同内容被 skipped_same 丢掉)。
            self._last_hash = h
            self._last_seq = seq          # ★ 0.5.28: seq 也成功后才提交, 失败可重试
            self.stats["sent"] = self.stats.get("sent", 0) + 1
        except Exception:  # noqa: BLE001
            self.stats["errors"] = self.stats.get("errors", 0) + 1

    def _send_files(self, paths: list[str], seq: int | None = None) -> None:
        from .clip_transfer import (MAX_FILES, MAX_FILE_BYTES,
                                    collect_sources)
        entries, total, warnings = collect_sources(paths)
        if warnings:
            # 只打前几条: 整目录只有一个不可读文件时不要刷屏
            print(f"[clip] 文件清单警告 {len(warnings)} 条: "
                  f"{'; '.join(warnings[:3])}", flush=True)
        if not entries:
            # ★ 0.5.29: 终态(空目录/全不可读)也提交 seq —— 否则 4Hz 反复 os.walk
            if seq is not None:
                self._last_seq = seq
            return
        # ★ 0.5.27: 复制阶段就卡上限 —— 以前只在粘贴拉取时才报"文件过多/过大",
        #   复制时看起来成功, 对端却挂着永远拉不下来的清单。
        # ★ 0.5.29: 超限是终态 → 提交 seq, 别每 250ms 重扫整棵目录树刷日志
        if len(entries) > MAX_FILES:
            print(f"[clip] !! 文件数过多({len(entries)} > {MAX_FILES})，本次不发送",
                  flush=True)
            if seq is not None:
                self._last_seq = seq
            return
        if total > MAX_FILE_BYTES:
            print(f"[clip] !! 文件总量过大({total} 字节)，本次不发送",
                  flush=True)
            if seq is not None:
                self._last_seq = seq
            return
        # ★ 0.5.18: 不再按内容摘要去重 —— 用户要求"每次重新复制都要重新刷新
        #   传输清单"。上一轮拉完/清理后, 对端剪贴板里的路径已经作废; 再复制
        #   同一个文件必须重发新清单(新 fid), 否则对端一直拿着旧清单。
        #   (清单只有几十字节, 重发无成本)
        # ★ 0.5.16「粘贴才传」: 复制时只发**清单**(带 id), 文件内容等对端
        #   粘贴(WM_RENDERFORMAT)时凭 id 来拉 —— 见 clip_transfer.pull_files。
        fid = uuid.uuid4().hex[:12]
        from .clip_transfer import register_outgoing
        register_outgoing(fid, entries)
        manifest = cb.pack_file_manifest(entries, fid=fid)
        blob = cb.marshall({cb.FMT_FILES: manifest})
        if not blob:
            if seq is not None:
                self._last_seq = seq
            return
        # ★ 0.5.31: 大目录 collect_sources 可能耗时数秒 —— 期间对端 push(apply)或
        #   用户又复制 → 别把陈旧清单发出去覆盖对端新内容, 也不提交 seq
        if cb.is_owned_by_us():
            return
        try:
            self._on_files(blob, entries)
            # ★ 0.5.27: 发过文件后清掉文本去重哈希 —— 否则"文本A → 文件 → 文本A"
            #   时第三份文本会因为 h == _last_hash 被当成重复丢掉
            self._last_hash = b""
            if seq is not None:
                self._last_seq = seq        # ★ 0.5.28: 成功后才提交 seq
            self.stats["files_sent"] = self.stats.get("files_sent", 0) + 1
            print(f"[clip] 复制了 {len(entries)} 个文件({total} 字节) -> 已发清单"
                  f"(粘贴时再传)", flush=True)
        except Exception:  # noqa: BLE001
            self.stats["errors"] = self.stats.get("errors", 0) + 1
