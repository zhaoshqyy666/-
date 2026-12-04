#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""子进程环境补全：Startup / pythonw 启动时 PATH 不含 dws 与 node。

2026-11-26 事故：执行端由 Startup（pythonw）拉起后，PATH 里没有 WorkBuddy 的
node CLI 目录，`dws` 找不到、`dws.cmd` 内部的 `node` 也找不到，导致主库抓取失败，
sync 只拿 2025 明细合成出「20,811 行 / 只到 2025-12」的残缺数据集并覆盖 dataset.json。

这里把三处目录固定补进 PATH（与怎么启动无关）：
  1. .workbuddy/binaries/node/cli-connector-packages  ← dws.cmd 所在
  2. .workbuddy/binaries/node                        ← 惯用位置
  3. .workbuddy/binaries/node/versions/<最高版本>/   ← node.exe 实际所在
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

IS_WIN = os.name == "nt"
# 2026-11-30：执行端是 pythonw（GUI 子系统，没有控制台）。它每 spawn 一个控制台程序
# （python.exe / cmd.exe 跑 dws.cmd / node.exe），Windows 就会**新开一个控制台窗口**；
# 因为父进程用 capture_output 把输出接走了，窗口里一片空白 —— 就是用户看到的
# 「点【数据更新】后一片黑窗不停闪」。一次抓取要调 dws 十几次，于是「频繁弹窗」。
# 修法：所有子进程一律带 CREATE_NO_WINDOW（+ SW_HIDE 兜底），从根上不再建窗口。
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200


def no_window_kwargs() -> dict:
    """给 subprocess.* 展开用的「静默」参数（非 Windows 返回空 dict）。

    用法：subprocess.run([...], capture_output=True, **winenv.no_window_kwargs())
    shell=True 时同样有效：隐藏的是 cmd.exe 那个控制台窗口。
    """
    if not IS_WIN:
        return {}
    si = None
    try:
        import subprocess

        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
    except Exception:  # noqa: BLE001
        si = None
    kw = {"creationflags": CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP}
    if si is not None:
        kw["startupinfo"] = si
    return kw


def pythonw() -> str:
    """同目录下的 pythonw.exe：GUI 子系统，自身不会开控制台。

    子进程即使漏了 creationflags，用 pythonw 也不会闪窗（双保险）。
    """
    if not IS_WIN:
        return sys.executable
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand) if cand.exists() else sys.executable


def _version_key(name: str) -> tuple:
    parts = []
    for piece in name.replace("-", ".").split("."):
        parts.append(int(piece) if piece.isdigit() else 0)
    return tuple(parts)


def node_dirs() -> list[Path]:
    base = (Path(os.environ.get("USERPROFILE", "C:/Users/Me"))
            / ".workbuddy" / "binaries" / "node")
    out = [base / "cli-connector-packages", base]
    versions = base / "versions"
    try:
        cands = [d for d in versions.iterdir() if (d / "node.exe").exists()]
    except OSError:
        cands = []
    # 高版本优先，避免用旧 node 跑新版 CLI
    for d in sorted(cands, key=lambda p: _version_key(p.name), reverse=True):
        out.append(d)
    return out


def child_env() -> dict:
    env = os.environ.copy()
    cur = env.get("PATH", "")
    # 云端 Linux：npm 装的 dws 在 <root>/node_modules/.bin/dws，加进 PATH
    if not IS_WIN:
        app_bin = Path(__file__).resolve().parent.parent / "node_modules" / ".bin"
        if app_bin.exists() and str(app_bin) not in cur:
            cur = f"{app_bin}:{cur}"
        env["PATH"] = cur
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return env
    low = cur.lower()
    for d in node_dirs():
        try:
            if d.exists() and str(d).lower() not in low:
                cur = f"{d};{cur}"
        except OSError:
            continue
    env["PATH"] = cur
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env
