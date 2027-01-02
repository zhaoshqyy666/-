#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从钉钉云文档同步销售数据 -> 清洗 -> 合并去重 -> 聚合 -> data/dataset.json

两个数据源（互补，按优先级去重）:
  1) 社团综合数据库（0820版）  axls 在线表格 375MB，通过 sheet export 导出 xlsx，
     工作表「销售数据明细」= 2026 年 1 月起日级明细 —— 优先级高
  2) 社区团购2025年销售明细   普通 xlsx，直接下载 —— 2025 全年

同一月份若两个源都有，只取优先级高的源，避免重复计数。

用法:
  python scripts/sync.py                # 下载/导出 + 重建 dataset.json
  python scripts/sync.py --no-download   # 只用本地副本
"""
from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import winenv  # noqa: E402  子进程静默参数（见 no_window_kwargs）

DATA_DIR = ROOT / "data"
CONFIG_DIR = ROOT / "config"
LOG_DIR = ROOT / "logs"
for d in (DATA_DIR, CONFIG_DIR, LOG_DIR):
    d.mkdir(parents=True, exist_ok=True)

LOG_FILE = LOG_DIR / "sync.log"
BJ_TZ = timezone(timedelta(hours=8))


def now_bj() -> datetime:
    """统一的北京时间（naive）：Actions 运行机是 UTC，本机是 CST，所有比较/落盘时间
    都必须走同一个时钟，否则「快照是否晚于文档最后编辑」这类判断会在云端偏 8 小时。"""
    return datetime.now(BJ_TZ).replace(tzinfo=None)


# priority 越小越优先；同一月份冲突时只保留高优先级源
SOURCES = [
    {
        "key": "database",
        "name": "社团综合数据库（0820版）",
        "node": "amweZ92PV6vrjEj7fqk6PeP9VxEKBD6p",
        "method": "export",           # axls 在线表格 -> 导出 xlsx
        "file": "社团综合数据库.xlsx",
        "sheet": "销售数据明细",
        "priority": 1,
    },
    {
        "key": "detail2025",
        "name": "社区团购2025年销售明细",
        "node": "Obva6QBXJwDplKoMU7YzNq0n8n4qY5Pr",
        "method": "download",         # 普通文件 -> 直接下载
        "file": "社区团购2025年销售明细.xlsx",
        "sheet": None,
        "priority": 2,
    },
]


def log(msg: str) -> None:
    line = f"[{now_bj():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def dws_exe() -> str:
    env_pick = os.environ.get("DWS_EXE")
    if env_pick and Path(env_pick).exists():
        return env_pick
    for cand in ("dws.cmd", "dws"):
        p = shutil.which(cand)
        if p:
            return p
    for p in (
        # 2026-11-26：执行端由 pythonw（Startup）拉起时 PATH 不含 node CLI 目录，
        # shutil.which 全部落空 → 子进程 FileNotFoundError → 主库缺失 → 残缺数据集。
        # 这里补上 WorkBuddy 自带的 node CLI 目录，作为与 PATH 无关的兜底。
        Path(os.environ.get("USERPROFILE", "C:/Users/Me"))
        / ".workbuddy" / "binaries" / "node" / "cli-connector-packages" / "dws.cmd",
        Path(os.environ.get("APPDATA", "")) / "npm" / "dws.cmd",
        Path("C:/Program Files/nodejs/dws.cmd"),
        Path("C:/Program Files (x86)/nodejs/dws.cmd"),
    ):
        if p.exists():
            return str(p)
    return "dws"


def _cmdline_safe(s: str) -> str:
    """cmd.exe 按 ANSI 代码页构造命令行，遇到无法编码的字符会抛 UnicodeEncodeError。

    2026-11-26：`'gbk' codec can't encode character '\\ufffd'` 直接让整个导出流程崩掉；
    这种字符本身已经是上游解码失败的产物，丢掉比崩掉好。
    """
    try:
        s.encode("gbk")
        return s
    except UnicodeEncodeError:
        return s.encode("gbk", "ignore").decode("gbk")


def run_dws(args: list[str], timeout: int = 600) -> tuple[int, str]:
    # Windows 下 dws 是 .cmd 批处理，实参最终由 cmd.exe 解析：URL 里的 & 会被当成命令分隔符
    # （2026-11-21 踩到：spreadsheetv2 链接被截断成 "dentryKey' 不是内部或外部命令"）。
    # 含 cmd 元字符的实参统一加双引号并走 shell，保证整串 URL 作为一个参数传入。
    need_shell = os.name == "nt" and any(
        any(c in a for c in "&|<>^") for a in args)
    try:
        if need_shell:
            quoted = " ".join(f'"{a}"' for a in [dws_exe(), *args])
            r = subprocess.run(
                _cmdline_safe(quoted), capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, shell=True,
                **winenv.no_window_kwargs(),
            )
        else:
            r = subprocess.run(
                [dws_exe(), *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, shell=False,
                **winenv.no_window_kwargs(),
            )
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:  # noqa: BLE001
        return -1, f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------- 导出快照新鲜度校验
# 钉钉「sheet export」是「提交导出任务 → 轮询 → 下载」三步，服务端会按文档 ID
# 缓存复用已完成的导出任务结果：同一文档在缓存有效期内（实测约 40 分钟）反复提交，
# 返回的都是同一个 jobId 与同一份旧快照，**文档改动也不会让缓存失效**。
# 2026-11-16 事故：源表 10:30 写入 11-13~11-15 共约 2200 行，10:41 导出仍拿到
# 10:16 的快照（缺 11-15 全部数据），看板长期少算。
# 因此每次导出后必须校验快照生成时间，落后于文档最后编辑时间即判定为历史缓存。
SNAP_MAX_AGE_MIN = int(os.environ.get("SYNC_SNAP_MAX_AGE_MIN", "45") or 45)
SNAP_RETRIES = int(os.environ.get("SYNC_SNAP_RETRIES", "3") or 3)
SNAP_RETRY_WAIT = [90, 180, 300]
# 服务端导出任务缓存的存活时长（实测约 40–43 分钟）；若距离过期很近，就原地等它过期再导一次
SNAP_CACHE_TTL_MIN = int(os.environ.get("SYNC_SNAP_CACHE_TTL_MIN", "40") or 40)
SNAP_WAIT_MAX_SEC = int(os.environ.get("SYNC_SNAP_WAIT_MAX_SEC", "300") or 300)
# 内容门禁重试：只差 1 天时等一会儿再刷（运营常在早上补录前一天数据）
CONTENT_RETRIES = int(os.environ.get("SYNC_CONTENT_RETRIES", "3") or 3)
CONTENT_RETRY_WAIT = [120, 240, 360]
# 门禁总等待上限（秒）。2026-11-22 事故：源表只差 1 天，门禁按 [120,240,360] 连等
# 12 分钟，自动化会话在第 4 分钟被回收（退出码 1073807364 = 进程被外部终止）。
# 整条链路必须能在一次会话内跑完，所以把「等源表补录」的总时长封顶。
CONTENT_WAIT_BUDGET_SEC = int(os.environ.get("SYNC_CONTENT_WAIT_BUDGET_SEC", "180") or 180)
WAIT_FOR_YESTERDAY = (os.environ.get("SYNC_WAIT_FOR_YESTERDAY", "1").strip()
                      not in ("0", "false", "no", ""))

# ------------------------------------------------------------ 导出任务复用检测（2026-11-17）
# 钉钉 sheet export 会按文档 ID 复用「已完成」的导出任务，且**不感知表格内容变化**：
# 2026-11-17 实测用户 10:18 后补填了 11-16 那批行的「渠道」「月份」两列并新增 8 行，
# 但反复导出返回的仍是同一个 jobId 33011208225、同一份 10:18 快照（渠道/月份两列为空、
# 少 8 行），看板因此把 436 行落到「未知渠道」，而表格里明明写着「多多买菜」。
# drive 的 modifyTime 对在线表格(axls)的单元格编辑并不更新（一直停在 09:33:05），
# 所以「快照时间 vs modifyTime」这套校验完全失效，不能作为新鲜度判据。
#
# 可靠信号：把每次原表导出返回的 jobId 记盘，本次与上次相同 => 服务端复用了缓存，
# 快照一定不是最新的。此时把文档复制成一个全新 node（新 node 没有导出缓存）再导出，
# 能拿到真正最新的完整快照；用完立即把副本删进回收站。
JOB_MARK_FILE = LOG_DIR / "export_jobs.json"


def parse_job_id(out: str) -> str | None:
    m = re.search(r'"jobId"\s*:\s*"?(\d+)"?', out)
    return m.group(1) if m else None


def load_job_marks() -> dict:
    try:
        return json.loads(JOB_MARK_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_job_mark(node: str, job_id: str) -> None:
    marks = load_job_marks()
    marks[node] = {"job_id": job_id, "at": f"{now_bj():%Y-%m-%d %H:%M:%S}"}
    try:
        JOB_MARK_FILE.write_text(
            json.dumps(marks, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log(f"记录导出 jobId 失败：{e}")


# --------------------------------------------------- 内容指纹（2026-11-20 根治缓存误判）
# 事故复盘：2026-11-20 用户上午 09:18 前已把 11-19 的 418 行录入源表，但
#   09:04 的导出任务被服务端缓存复用（jobId 32795675947 全天不变）；
#   走「复制新文档强制刷新」后虽拿到新 jobId（32806403723），**内容仍是 09:04 那份快照**
#   —— 副本是从源表同一份陈旧物化快照复制的，所以复制刷新并不能绕过内容陈旧。
#   而副本的 docProps/core.xml 时间是「复制时间」，导致「快照时间 vs 文档编辑时间」校验误判为新鲜。
# 结论：判断新鲜度必须看**内容**，不能看时间戳。用导出文件主工作表 XML 的 sha1 做指纹，
#   与上次抓取比对：文档编辑时间晚于上次抓取、指纹却完全没变 → 高度可疑，必须重试。
CONTENT_MARK_FILE = LOG_DIR / "export_content.json"


def xlsx_content_sig(path: Path) -> tuple[str, int] | None:
    """导出文件内容指纹（主工作表 XML 的 sha1 + 行数），毫秒级，不装载整本工作簿。"""
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.startswith("xl/worksheets/sheet")]
            if not names:
                return None
            target = "xl/worksheets/sheet1.xml"
            if target not in names:
                target = sorted(names)[0]
            data = z.read(target)
        return hashlib.sha1(data).hexdigest(), data.count(b"<row ")
    except Exception:  # noqa: BLE001
        return None


def load_content_marks() -> dict:
    try:
        return json.loads(CONTENT_MARK_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_content_mark(node: str, sig: tuple[str, int], job_id: str | None) -> None:
    marks = load_content_marks()
    marks[node] = {"sig": sig[0], "rows": sig[1], "job_id": job_id,
                   "at": f"{now_bj():%Y-%m-%d %H:%M:%S}"}
    try:
        CONTENT_MARK_FILE.write_text(
            json.dumps(marks, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log(f"记录导出内容指纹失败：{e}")


def export_via_copy(node: str, target: Path) -> tuple[int, str, str | None]:
    """复制成一份新文档再导出，绕过服务端导出任务缓存；用完删除副本。"""
    code, out = run_dws(["drive", "copy", "--node", node, "-f", "json", "-y"], timeout=900)
    if code != 0:
        return code, f"复制文档失败：{out[-300:]}", None
    m = re.search(r'"nodeId"\s*:\s*"([A-Za-z0-9]+)"', out)
    if not m:
        return -1, "复制结果中未解析到新 nodeId", None
    new_node = m.group(1)
    log(f"已复制为新文档 {new_node}（无导出缓存），改用它重新导出")
    try:
        code2, out2 = run_dws(
            ["sheet", "export", "--node", new_node, "--output", str(target)], timeout=1800)
        return code2, out2, parse_job_id(out2)
    finally:
        dc, dout = run_dws(
            ["drive", "delete", "--node", new_node, "-y", "-f", "json"], timeout=300)
        if dc == 0:
            log(f"临时副本 {new_node} 已删除")
        else:
            log(f"⚠ 临时副本 {new_node} 删除失败，需手动清理：{dout[-160:]}")


# ------------------------------------------------- 导出通道：node 形式会命中永不失效的旧任务
# 2026-11-21 事故（用户反馈「11-20 明明有数据却抓不到」）：
#   `sheet export --node <uuid>` 从 11-20 17:06 到 11-21 15:47 一直返回同一个 jobId
#   33028233869，成品（OSS 路径里的毫秒时间戳）恒为 11-20 17:06，内容停在 11-19；
#   复制新文档后重导，成品时间变成了 11-21 14:55:46（确实重渲染了），但内容与旧成品
#   逐字节相同 —— 说明副本读到的是同一份陈旧物化状态，**复制并不是独立快照**。
#   改用文档的 spreadsheetv2 链接（带 docId/dentryKey）导出，立刻产生新 jobId
#   33144112798、成品 16:07:37，11-20 的 419 行全部拿到。
# 结论：导出任务缓存按「文档标识形式」缓存且 TTL 极长；node 形式不可信。
# 现行策略：优先用 spreadsheetv2 链接导出，其次退回 node；并用成品时间判快照年龄，
#          超过 ARTIFACT_STALE_MIN 分钟就判为通道卡住（channel_frozen），不再谎报
#          「源表未录入」。

DOC_URL_MARK = LOG_DIR / "doc_urls.json"
ARTIFACT_STALE_MIN = int(os.environ.get("SYNC_ARTIFACT_STALE_MIN", "90") or 90)

# 「死命令」：绝不使用历史快照。判据不能只看「最大销售日到没到截止日」——
# 2026-11-25 事故：11-24 只抓 7 行（小象超市 4 + 招商 3），主力渠道多多买菜 0 行，
# 而 11-20~11-23 每天 405~419 行；最大销售日「到了」，旧门禁因此判 fresh 并发布，
# 而运营 09:14 已录入的明细根本没进快照。所以必须再加两道内容判据：
#   ① 截止日行数相对近期中位数塌陷（默认 <45% 视为没抓全）
#   ② 截止日缺少近期的主力渠道（某渠道近期日均占比 ≥15%，当天却缺失/极少）
DAY_ROW_RATIO = float(os.environ.get("SYNC_DAY_ROW_RATIO", "0.45") or 0.45)
DOMINANT_CH_SHARE = float(os.environ.get("SYNC_DOMINANT_CH_SHARE", "0.15") or 0.15)
# 渠道级断崖判据（2026-12-05 快乐猴事故）：上月主力渠道本月骤降为零时要求强制重导。
CH_REG_MIN_SALES = float(os.environ.get("SYNC_CH_REG_MIN_SALES", "10000") or 10000)
CH_REG_RATIO = float(os.environ.get("SYNC_CH_REG_RATIO", "0.05") or 0.05)
CH_REG_AGE_MIN = float(os.environ.get("SYNC_CH_REG_AGE_MIN", "30") or 30)
# 渠道列漏填回填（见 _fill_blank_channel）：窗口月数 + 主渠道占比下限
CH_FILL_WINDOW = int(os.environ.get("SYNC_CH_FILL_WINDOW", "3") or 3)
CH_FILL_MIN_SHARE = float(os.environ.get("SYNC_CH_FILL_MIN_SHARE", "0.9") or 0.9)
# 「最后一天没抓全」时的额外等待预算：2026-11-25 实测 11:35 的刷新拿到 166,055 行（旧），
# 11:38 的第二次刷新就拿到 166,466 行（含 11-24 多多买菜 411 行）——平台物化状态会在
# 几分钟内翻转，所以两次一致绝不能当作「源表没录」收工，必须再多等几轮强制重导。
PARTIAL_WAIT_BUDGET_SEC = int(os.environ.get("SYNC_PARTIAL_WAIT_BUDGET_SEC", "420") or 420)


def load_doc_urls() -> dict:
    try:
        return json.loads(DOC_URL_MARK.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_doc_url(node: str, url: str) -> None:
    d = load_doc_urls()
    d[node] = {"url": url, "at": now_bj().isoformat(timespec="seconds")}
    try:
        DOC_URL_MARK.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log(f"记录文档链接失败：{e}")


def _find_doc_url(obj, node: str):
    if isinstance(obj, dict):
        if obj.get("nodeId") == node and obj.get("docUrl"):
            return obj["docUrl"]
        for v in obj.values():
            r = _find_doc_url(v, node)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_doc_url(v, node)
            if r:
                return r
    return None


def _minimal_doc_url(url: str) -> str:
    """把 +recent 返回的长链接压成导出可用的最小形式（只保留 docId / dentryKey）。"""
    try:
        from urllib.parse import parse_qs, urlparse
        u = urlparse(url)
        q = parse_qs(u.query)
        seg = [s for s in u.path.split("/") if s]
        dentry = (q.get("dentryKey") or [""])[0] or (seg[1] if len(seg) > 1 else "")
        doc_id = (q.get("docId") or q.get("docKey") or [""])[0]
        if not doc_id or not dentry:
            return url
        return f"https://alidocs.dingtalk.com/spreadsheetv2/{dentry}/edit?docId={doc_id}&dentryKey={dentry}"
    except Exception:  # noqa: BLE001
        return url


def resolve_doc_url(node: str) -> str | None:
    """取该文档的 spreadsheetv2 链接（带 docId/dentryKey），用于绕开陈旧的导出任务缓存。"""
    mark = load_doc_urls().get(node) or {}
    cached = mark.get("url") if isinstance(mark, dict) else None
    if cached:
        try:
            age_h = (now_bj() - datetime.fromisoformat(mark.get("at", ""))).total_seconds() / 3600
            if age_h < 24:
                return cached
        except (ValueError, TypeError):
            pass
    code, out = run_dws(["drive", "+recent", "-f", "json"], timeout=180)
    if code == 0:
        try:
            data = json.loads(out[out.find("{"):])
            url = _find_doc_url(data, node)
        except Exception:  # noqa: BLE001
            url = None
        if url:
            url = _minimal_doc_url(url)
            save_doc_url(node, url)
            return url
    return cached


def artifact_time(out: str):
    """导出成品的生成时间：OSS 下载路径里带 13 位毫秒时间戳（/tempres/xlsx/<docId>/<hash>/<ms>/）。"""
    m = re.search(r"/tempres/[^/]+/[^/]+/[^/]+/(\d{13})/", out or "")
    if not m:
        return None
    try:
        return datetime.fromtimestamp(int(m.group(1)) / 1000, tz=BJ_TZ).replace(tzinfo=None)
    except (ValueError, OSError):
        return None


def _bust_url(url: str) -> str:
    """给导出目标追加一次性参数，强制换一个导出缓存键。

    2026-11-26 事故（20.5 小时）：源表里 11-25 的 412 行（多多买菜 403 + 小象 9）明明存在
    （文档行号 166,854~166,876），但 doc-url / node 两种形式从 11-25 14:40 到 11-26 11:16
    反复导出都只给 166,471 行、11-25 仅 9 行——jobId 是新的、成品时间也是新的，内容却逐字节
    不变（服务端按请求标识命中同一份陈旧物化快照；`drive copy` 复制的是同一份物化状态，所以
    复制刷新也无效）。改成每次带 `&_t=<毫秒>` 后立刻拿到 166,876 行。
    """
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}_t={int(time.time() * 1000)}"


def export_best(src: dict, dest: Path) -> tuple[int, str, str | None, str, object]:
    """按「成品时间」挑最可信的导出：先 spreadsheetv2 链接（带缓存绕过参数），再退回 node uuid。

    成品新鲜（≤ ARTIFACT_STALE_MIN 分钟）就停止；两种形式都旧则用最后一次成功的结果，
    并由调用方按 artifact_age 判为通道卡住。
    """
    forms: list[tuple[str, str]] = []
    url = resolve_doc_url(src["node"])
    if url:
        forms.append(("doc-url", _bust_url(url)))
    forms.append(("node", src["node"]))
    best = None
    for name, target in forms:
        code, out = run_dws(
            ["sheet", "export", "--node", target, "--output", str(dest)], timeout=900)
        ok = code == 0 and dest.exists() and dest.stat().st_size > 50_000
        if not ok:
            log(f"[{src['key']}] 导出形式 {name} 失败：{(out or '')[-160:]}")
            continue
        job, art = parse_job_id(out), artifact_time(out)
        age = (now_bj() - art).total_seconds() / 60 if art else None
        log(f"[{src['key']}] 导出形式 {name}：jobId {job or '?'}，成品 "
            + (f"{art:%Y-%m-%d %H:%M:%S}（{age:.0f} 分钟前）" if art else "时间未知"))
        best = (code, out, job, name, art)
        if age is not None and age <= ARTIFACT_STALE_MIN:
            break
        if age is not None:
            log(f"[{src['key']}] ⚠ {name} 形式的成品已有 {age:.0f} 分钟，换用另一种形式重导")
    if best is None:
        return -1, "所有导出形式均失败", None, "none", None
    return best


def doc_modify_time(node: str):
    """钉钉文档最后一次编辑时间（北京时间 naive）。取不到返回 None。"""
    code, out = run_dws(["drive", "+info", "--node", node, "-f", "json"], timeout=120)
    if code != 0:
        return None
    m = re.search(r'"modifyTime"\s*:\s*(\d{10,})', out)
    if not m:
        return None
    try:
        return datetime.fromtimestamp(int(m.group(1)) / 1000, tz=BJ_TZ).replace(tzinfo=None)
    except (ValueError, OSError):
        return None


def xlsx_snapshot_time(path: Path):
    """导出文件内记录的快照生成时间（docProps/core.xml 的 dcterms:modified）。

    钉钉把北京时间直接写成 `...Z`（实测本机 23:06 导出的文件写着 23:06:30Z），
    所以这里原样当作北京时间 naive 返回，绝不能再当 UTC 解析/比较。
    """
    try:
        with zipfile.ZipFile(path) as z:
            core = z.read("docProps/core.xml").decode("utf-8", "ignore")
        m = re.search(r"<dcterms:modified[^>]*>([^<]+)</dcterms:modified>", core)
        if not m:
            return None
        s = m.group(1).strip().rstrip("Z")
        return datetime.fromisoformat(s.replace("/", "-"))
    except Exception:  # noqa: BLE001
        return None


def _snap_fresh_min(snap) -> float | None:
    """xlsx 快照时间（北京时间 naive）与当前时刻相差的分钟数。"""
    if not snap:
        return None
    return abs((now_bj() - snap).total_seconds()) / 60


def _mark_fresh_artifact(status: dict, target: Path) -> None:
    """副本重导成功后把成品时间对齐到新快照（避免下游还把首轮旧成品当现状）。"""
    snap = xlsx_snapshot_time(target)
    if snap:
        status["snapshot_time"] = snap.strftime("%Y-%m-%d %H:%M:%S")
        status["artifact_time"] = status["snapshot_time"]
        age = _snap_fresh_min(snap)
        if age is not None:
            status["artifact_age_min"] = round(age, 1)


def snapshot_issue(path: Path, doc_mod):
    """返回快照过期原因；None 表示快照新鲜、可信。"""
    snap = xlsx_snapshot_time(path)
    if snap is None:
        return None  # 读不到快照时间就不阻断，只记录
    if doc_mod is not None:
        # 语义判定：快照生成时间早于文档最后编辑 → 快照里缺最新写入的数据
        if (doc_mod - snap).total_seconds() > 120:
            return (f"文档最后编辑 {doc_mod:%m-%d %H:%M:%S} 晚于快照 {snap:%m-%d %H:%M:%S}，"
                    f"快照不含最新改动")
        return None
    # 拿不到文档编辑时间时退化为时限判定（缓存任务才有明显陈旧）
    age_min = (now_bj() - snap).total_seconds() / 60
    if age_min > SNAP_MAX_AGE_MIN:
        return f"快照生成于 {snap:%m-%d %H:%M:%S}，距今 {age_min:.0f} 分钟，疑似历史缓存"
    return None


def fetch_source(src: dict) -> dict:
    """下载或导出单个数据源。失败时若本地有旧副本则沿用。"""
    target = DATA_DIR / src["file"]
    status = {"key": src["key"], "name": src["name"], "ok": False, "file": str(target)}

    bak = target.with_suffix(target.suffix + ".old")
    if target.exists():
        target.replace(bak)

    if src["method"] == "export":
        doc_mod = doc_modify_time(src["node"])
        status["doc_modify_time"] = doc_mod.strftime("%Y-%m-%d %H:%M:%S") if doc_mod else None
        issue = None
        total = max(1, SNAP_RETRIES + 1)
        code, out = -1, ""
        copy_done = False

        def _try_copy(tag: str, force: bool = False) -> bool:
            """复制新文档并重导；成功返回 True（同时刷新 status 里的快照/时间）。"""
            nonlocal code, out, issue, copy_done
            if copy_done and not force:
                return False
            copy_done = True
            log(f"[{src['key']}] {tag}")
            c2, o2, j2 = export_via_copy(src["node"], target)
            if not (c2 == 0 and target.exists() and target.stat().st_size > 50_000):
                log(f"[{src['key']}] ⚠ 复制刷新失败：{str(o2)[-200:]}")
                return False
            code, out = c2, o2
            status["refreshed_by_copy"] = True
            if j2:
                status["export_job_id"] = j2
            _mark_fresh_artifact(status, target)
            snap2 = xlsx_snapshot_time(target)
            status["snapshot_time"] = snap2.strftime("%Y-%m-%d %H:%M:%S") if snap2 else None
            issue = snapshot_issue(target, doc_mod)
            log(f"[{src['key']}] 副本刷新成功，新 jobId {j2 or '?'}，"
                f"快照 {status.get('snapshot_time') or '未知'}"
                + ("" if issue is None else f"（仍过期：{issue}）"))
            return True

        for i in range(total):
            code, out, best_job, form, art = export_best(src, target)
            status["export_form"] = form
            if art:
                status["artifact_time"] = art.strftime("%Y-%m-%d %H:%M:%S")
                status["artifact_age_min"] = round(
                    (now_bj() - art).total_seconds() / 60, 1)
            if not (code == 0 and target.exists() and target.stat().st_size > 50_000):
                break
            base_job = best_job or parse_job_id(out)
            status["export_job_id"] = base_job
            if base_job:
                save_job_mark(src["node"], base_job)
            snap = xlsx_snapshot_time(target)
            status["snapshot_time"] = snap.strftime("%Y-%m-%d %H:%M:%S") if snap else None
            issue = snapshot_issue(target, doc_mod)
            if issue is None:
                log(f"[{src['key']}] 导出快照校验通过：快照 {status['snapshot_time']}，"
                    f"文档最后编辑 {status['doc_modify_time'] or '未知'}")
                break

            # 快照早于文档最后编辑：node/doc-url 的导出任务缓存可能长期不换，
            # 等它自然过期没有意义 —— 直接复制新文档强制刷新一次。
            if not copy_done:
                _try_copy(f"⚠ 导出快照过期（{issue}）：直接复制新文档强制刷新")
                if issue is None:
                    log(f"[{src['key']}] 导出快照校验通过：快照 {status['snapshot_time']}，"
                        f"文档最后编辑 {status['doc_modify_time'] or '未知'}")
                    break
            if i < total - 1:
                wait = SNAP_RETRY_WAIT[min(i, len(SNAP_RETRY_WAIT) - 1)]
                log(f"[{src['key']}] ⚠ 导出快照仍过期（{issue}），{wait} 秒后重试第 {i + 2}/{total} 次")
                time.sleep(wait)
        if issue:
            # 距缓存过期不足 5 分钟时，原地等它过期再导一次，避免整个任务白跑
            snap = xlsx_snapshot_time(target)
            if snap is not None and doc_mod is not None:
                remain = (snap + timedelta(minutes=SNAP_CACHE_TTL_MIN)
                          - now_bj()).total_seconds()
                if 0 < remain <= SNAP_WAIT_MAX_SEC:
                    wait = int(remain) + 20
                    log(f"[{src['key']}] 服务端导出缓存约 {wait} 秒后过期，等待后重新导出一次")
                    time.sleep(wait)
                    code, out, _bj, _fm, _art = export_best(src, target)
                    if code == 0 and target.exists() and target.stat().st_size > 50_000:
                        snap2 = xlsx_snapshot_time(target)
                        status["snapshot_time"] = snap2.strftime("%Y-%m-%d %H:%M:%S") if snap2 else None
                        issue = snapshot_issue(target, doc_mod)
                        if issue is None:
                            log(f"[{src['key']}] 导出快照校验通过：快照 {status['snapshot_time']}")
        if issue:
            status["stale_export"] = True
            status["snapshot_issue"] = issue
            log(f"[{src['key']}] ❌ 仍为历史缓存快照：{issue}")
    else:
        code, out = run_dws([
            "drive", "download", "--node", src["node"], "--output", str(target),
            "--overwrite", "-f", "json",
        ], timeout=900)

    ok = code == 0 and target.exists() and target.stat().st_size > 50_000
    if ok:
        size = target.stat().st_size
        status.update(ok=True, size=size)
        log(f"[{src['key']}] 获取成功 {src['file']} ({size/1024/1024:.2f} MB)")
        # 内容指纹：与上次抓取比对，用于识别「时间戳看着新鲜、内容其实是旧快照」的缓存
        sig = xlsx_content_sig(target)
        if sig:
            prev_mark = load_content_marks().get(src["node"]) or {}
            prev_sig = prev_mark.get("sig")
            status["content_sig"] = sig[0][:12]
            status["content_rows"] = sig[1]
            status["content_unchanged"] = bool(prev_sig and prev_sig == sig[0])
            if status["content_unchanged"]:
                log(f"[{src['key']}] 内容指纹与上次抓取（{prev_mark.get('at', '?')}）完全相同："
                    f"导出内容没有任何变化")
            save_content_mark(src["node"], sig, status.get("export_job_id"))
        if bak.exists():
            bak.unlink()
    else:
        status["error"] = (out or "").strip()[:400]
        log(f"[{src['key']}] 获取失败: {status['error'][:240]}")
        if bak.exists():
            bak.replace(target)
            status.update(ok=True, stale=True, size=target.stat().st_size)
            log(f"[{src['key']}] 沿用上一版本地副本")
    return status


# ---------------------------------------------------------------- 清洗
def clean_text(v) -> str:
    if v is None:
        return ""
    s = str(v).strip().replace("\u3000", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s)


def to_num(v) -> float:
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").replace("¥", "").replace("￥", "").strip()
    try:
        return float(s)
    except ValueError:
        return 0.0


def parse_ym(year_val, month_val, day_val=None) -> str | None:
    """统一成 YYYY-MM。月份单元格可能是 '2026年1月' / datetime / '2026-01'。

    2026-11-17 修复：源表存在「月份列为空、但销售日期填了完整日期」的行
    （如 11-16 的 436 行），此前仅靠月份列解析会整行跳过，导致整天数据丢失。
    月份解析不出时，回退从 day_val（销售日期）推导年月。
    """
    if isinstance(month_val, (datetime, date)):
        return f"{month_val.year:04d}-{month_val.month:02d}"
    # 2026-12-11 修复：月份列被录成 Excel 序列号（46357.0 = 2026-12-01）时必须先还原，
    # 否则 "46357" 会被正则切成 年=6357/月=0 → 月越界 → 整行丢弃。
    _sd = _serial_date(month_val)
    if _sd is not None:
        return f"{_sd.year:04d}-{_sd.month:02d}"
    y = None
    m = None
    s = clean_text(month_val)
    if s:
        mm = re.search(r"(\d{4})\s*[年\-/.]\s*(\d{1,2})", s)
        if mm:
            y, m = int(mm.group(1)), int(mm.group(2))
        else:
            mm = re.search(r"(\d{1,2})\s*月", s)
            if mm:
                m = int(mm.group(1))
    if y is None:
        yy = re.search(r"(\d{4})", clean_text(year_val))
        if yy:
            y = int(yy.group(1))
    # 回退：月份列（及年份列）都取不到时，从「销售日期」推导年月
    if y is None or m is None:
        if isinstance(day_val, (datetime, date)):
            y = day_val.year if y is None else y
            m = day_val.month if m is None else m
        elif _serial_date(day_val) is not None:
            _sd = _serial_date(day_val)
            y = _sd.year if y is None else y
            m = _sd.month if m is None else m
        else:
            ds = clean_text(day_val)
            dm = re.search(r"(\d{4})\s*[-/.年]\s*(\d{1,2})", ds)
            if dm:
                y = int(dm.group(1)) if y is None else y
                m = int(dm.group(2)) if m is None else m
    if y is None or m is None or not (1 <= m <= 12):
        return None
    return f"{y:04d}-{m:02d}"


_EXCEL_EPOCH = date(1899, 12, 30)      # Excel 日期序列号基准
_SERIAL_LO, _SERIAL_HI = 43831, 49673   # 2020-01-01 ~ 2035-12-31，超出即不认


def _serial_date(v):
    """把 Excel 日期序列号（46357 / "46357.0"）还原成日期，其它返回 None。

    2026-12-11 事故：源表 12 月新增行的「月份」「销售日期」被整列录成序列号数字，
    parse_ym 拿 "46357.0" 按「四位年-月」正则切分，会切成 年=4635、月=7 → 月越界返回 None
    → 整行按无效跳过（3,767 行 = 12-01~12-09 全部），症状是「12 月每天只剩 2~24 行、
    总额比前一天少 100 多万」。
    """
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        n = int(v)
        if _SERIAL_LO <= n <= _SERIAL_HI:
            return _EXCEL_EPOCH + timedelta(days=n)
        return None
    s = clean_text(v)
    if re.fullmatch(r"\d{5}(\.0+)?", s):
        n = int(float(s))
        if _SERIAL_LO <= n <= _SERIAL_HI:
            return _EXCEL_EPOCH + timedelta(days=n)
    return None

# 「销售日期」的常见写法：2026-12-07 / 2026/12/7 / 2026年12月7日 / 12-07 / 12/7 / 7日 / 7
_RE_DAY_FULL = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_RE_DAY_CN = re.compile(r"\b(\d{1,2})\s*日")
_RE_DAY_MD = re.compile(r"\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?\s*")
_RE_DAY_BARE = re.compile(r"\s*(\d{1,2})\s*")


def day_ok(v) -> bool:
    """「销售日期」能否解析出具体日号（统计「按 1 号计」的行数用）。"""
    if isinstance(v, (datetime, date)):
        return True
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        n = int(v)
        return (1 <= n <= 31) or (_SERIAL_LO <= n <= _SERIAL_HI)
    s = clean_text(v)
    if not s:
        return False
    if _serial_date(s) is not None:   # 序列号字符串 "46357.0" 也算有具体日号
        return True
    m = _RE_DAY_BARE.fullmatch(s)
    if m:
        return 1 <= int(m.group(1)) <= 31
    if _RE_DAY_FULL.search(s) or _RE_DAY_CN.search(s):
        return True
    return bool(_RE_DAY_MD.fullmatch(s))


def parse_day(v) -> int:
    """取「销售日期」的日号；缺失或无法解析时按 1 号（往小取，不影响「截止日」口径）。

    2026-12-08 事故：运营新录入的 439 行「销售日期」只填了日号或写了「12-07」，
    旧实现只认「2026-12-07」与「7日」两种写法，其余全部落回 1 号 ——
    结果 12-07 仍只有 2 行，内容门禁判「最后一天没抓全」，点了更新也永远出不来板。
    这里补齐：裸数字 7 / 月-日 12-07 / Excel 日期序列号。
    """
    if isinstance(v, (datetime, date)):
        return v.day
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        n = int(v)
        if 1 <= n <= 31:
            return n
        if _SERIAL_LO <= n <= _SERIAL_HI:
            return (_EXCEL_EPOCH + timedelta(days=n)).day
        return 1
    s = clean_text(v)
    if _serial_date(s) is not None:   # 序列号字符串 "46357.0"
        return _serial_date(s).day
    m = _RE_DAY_FULL.search(s)
    if m:
        d = int(m.group(3))
        if 1 <= d <= 31:
            return d
    m = _RE_DAY_CN.search(s)
    if m and 1 <= int(m.group(1)) <= 31:
        return int(m.group(1))
    m = _RE_DAY_MD.fullmatch(s)
    if m:
        d = int(m.group(2))
        if 1 <= d <= 31:
            return d
    m = _RE_DAY_BARE.fullmatch(s)
    if m and 1 <= int(m.group(1)) <= 31:
        return int(m.group(1))
    return 1


COLMAP = {
    "渠道": "ch", "年份": "year", "月份": "month", "销售日期": "day", "负责人": "owner",
    "省份": "prov", "仓组": "wh", "物料编码": "sku", "通用名称": "item", "品类": "cat",
    "销量": "vol", "销售额": "sales",
}
# 东家改表头是常事（2026-12-05：云端导出整列「省份」表头消失，100% 行落进「未标注」）。
# 同义列名一并认，避免改一个字就整页区域结论失效。
COL_ALIAS = {
    "省": "prov", "省区": "prov", "所属省份": "prov", "地区": "prov", "区域省份": "prov",
    "责任人": "owner", "负责人员": "owner",
    "品名": "item", "产品名称": "item", "规格名称": "item",
    "品类名称": "cat", "分类": "cat", "分类名称": "cat", "类目": "cat", "大类": "cat",
    "销售金额": "sales", "金额": "sales",
    "数量": "vol", "销售数量": "vol",
    "仓库组": "wh", "仓组名称": "wh",
    "年月": "month",
}

# 省份 -> 大区（导航栏「区域」筛选用；源表无区域列，按省份归集）
REGION_ORDER = ["华东", "华北", "华中", "华南", "西南", "西北", "东北", "其他"]
REGION_OF_PROV = {
    # 华东
    "上海": "华东", "江苏": "华东", "浙江": "华东", "安徽": "华东",
    "福建": "华东", "江西": "华东", "山东": "华东",
    # 华北
    "北京": "华北", "天津": "华北", "河北": "华北", "山西": "华北", "内蒙古": "华北",
    # 华中
    "河南": "华中", "湖北": "华中", "湖南": "华中",
    # 华南
    "广东": "华南", "广州": "华南", "广西": "华南", "海南": "华南",
    # 西南
    "重庆": "西南", "四川": "西南", "贵州": "西南", "云南": "西南", "西藏": "西南",
    # 西北
    "陕西": "西北", "甘肃": "西北", "青海": "西北", "宁夏": "西北", "新疆": "西北",
    # 东北
    "辽宁": "东北", "吉林": "东北", "黑龙江": "东北",
}


def region_of(prov: str) -> str:
    return REGION_OF_PROV.get(clean_text(prov), "其他")



def iter_sheet_rows(path: Path, sheet_name: str | None):
    """逐行读取工作表，返回 (迭代器, 实际工作表名)。

    优先用 python-calamine（Rust 解析，16 万行约 0.5 秒）；未安装时回退 openpyxl
    （同样数据约 190 秒）。2026-11-23 修复：读表占了整条链路 4 分钟，自动化会话
    容易被中途回收，必须把这段压到秒级。
    """
    try:
        from python_calamine import CalamineWorkbook
    except ImportError:
        CalamineWorkbook = None  # type: ignore[assignment]

    if CalamineWorkbook is not None:
        wb = CalamineWorkbook.from_path(str(path))
        names = list(wb.sheet_names)
        name = sheet_name or names[0]
        if name not in names:
            raise RuntimeError(f"{path.name} 中找不到工作表「{name}」，现有：{names}")
        sh = wb.get_sheet_by_name(name)
        return (row for row in sh.iter_rows()), name

    import openpyxl

    wb2 = openpyxl.load_workbook(path, read_only=True, data_only=True)
    name = sheet_name or wb2.sheetnames[0]
    if name not in wb2.sheetnames:
        raise RuntimeError(f"{path.name} 中找不到工作表「{name}」，现有：{wb2.sheetnames}")
    ws = wb2[name]
    try:
        ws.reset_dimensions()   # 钉钉导出文件的 <dimension> 常为 A1:A1，必须重置
    except Exception:  # noqa: BLE001
        pass

    def _gen():
        try:
            for raw in ws.iter_rows(values_only=True):
                yield list(raw)
        finally:
            wb2.close()

    return _gen(), name


def _fill_blank_channel(rows: list[dict], blank_ch: list[tuple[int, str, str, str]],
                        ch_src: list[tuple[str, str, str, str]]) -> int:
    """渠道列漏填回填（2026-12-01 新增）。

    源表的录入习惯是「先录销售行、后补渠道/月份两列」：2026-11-17 缺 436 行的两列、
    2026-11-30 缺 426 行（当天 448 行里 426 行的「渠道」「月份」全空）。月份列已由
    parse_ym 从销售日期回退，渠道列空则会让这 426 行落进「未知渠道」，把主力渠道
    多多买菜误判成缺失 —— 内容门禁于是报「缺主力渠道」→ 整天不出板，与「旧快照」同罚。

    回填规则（宁缺勿错，只改标签、不动金额/销量）：
      - 用同一次导出中最近 CH_FILL_WINDOW 个月、渠道非空的行，建 (省份,物料编码)→渠道分布；
      - 仅当该组合历史渠道高度集中（主渠道占比 ≥ CH_FILL_MIN_SHARE）且样本 ≥2 才回填；
      - 其余保留「未知渠道」，门禁继续如实报缺。
    返回回填笔数。
    """
    if not blank_ch:
        return 0
    yms = sorted({r["ym"] for r in rows})
    window = set(yms[-CH_FILL_WINDOW:])
    hist: dict[tuple[str, str], Counter] = {}
    for ym, prov, sku, ch in ch_src:
        if ym not in window:
            continue
        hist.setdefault((prov, sku), Counter())[ch] += 1

    filled = 0
    detail: Counter = Counter()
    for i, prov, sku, _ym in blank_ch:
        c = hist.get((prov, sku))
        if not c:
            continue
        total = sum(c.values())
        ch, n = c.most_common(1)[0]
        if total < 2 or n / total < CH_FILL_MIN_SHARE:
            continue
        rows[i]["ch"] = ch
        rows[i]["ch_filled"] = True
        filled += 1
        detail[ch] += 1
    if filled:
        log("渠道列漏填回填 %d 行：%s（依据同源近 %d 个月的 (省份,物料编码)→渠道，"
            "主渠道占比≥%.0f%%）"
            % (filled, "、".join(f"{k} {v} 行" for k, v in detail.most_common(5)),
               CH_FILL_WINDOW, CH_FILL_MIN_SHARE * 100))
    rest = len(blank_ch) - filled
    if rest > 0:
        log("渠道列为空且无法高置信回填：%d 行（保留「未知渠道」，门禁按缺失处理）" % rest)
    return filled


def load_source(src: dict) -> tuple[list[dict], dict]:
    path = DATA_DIR / src["file"]
    it, sheet_name = iter_sheet_rows(path, src.get("sheet"))
    idx = None
    for _ in range(8):
        row = next(it, None)
        if row is None:
            break
        names = [clean_text(c) for c in row]
        mapping = {(COLMAP.get(n) or COL_ALIAS.get(n)): i
                   for i, n in enumerate(names) if (COLMAP.get(n) or COL_ALIAS.get(n))}
        if "ch" in mapping and "month" in mapping and "sales" in mapping:
            idx = mapping
            break
    if idx is None:
        raise RuntimeError(f"{src['file']} 未找到表头（需含 渠道/月份/销售额）")
    prov_fallback = False
    if "cat" not in idx:
        # 2027-01-02：源表把「品类」列改名为「分类」，别名表未认 → 2026 全部落「未分类」。
        log(f"[{src.get('key', '?')}] ⚠ 未匹配「品类/分类」列，表头实际为："
            + " | ".join(names[:18] or ["<空>"]) + "；品类将全部记为「未分类」")
    if "prov" not in idx:
        # 表头少了「省份」时把实际表头打出来，省得靠猜：是改名了还是整列被删
        log(f"[{src.get('key', '?')}] ⚠ 未匹配「省份」列，表头实际为："
            + " | ".join(names[:18] or ["<空>"]))
        # 位置兜底：源表结构固定为 … 负责人 | 省份 | 仓组 …
        # 2026-12-05 实测就是「省份」这格表头文字被清空（数据还在），
        # 不改源表也能救回来；数据若也空了，列检查会继续报 100% 未标注。
        # 但兜底是「应急」不是「常态」：必须在页面留痕并开 Issue，
        # 否则下次源表插/删一列就会静默错位，省份与区域结论全错而无告警。
        if "owner" in idx and "wh" in idx and idx["wh"] == idx["owner"] + 2:
            cand = idx["owner"] + 1
            if cand < len(names) and not names[cand]:
                idx["prov"] = cand
                prov_fallback = True
                log(f"[{src.get('key', '?')}] 表头「省份」为空，已按位置（负责人后一列）取用"
                    "（应急兜底，请尽快恢复源表表头）")

    rows: list[dict] = []
    skipped = 0
    # 「销售日期」解析不出日号的行：会被按 1 号计入 → 日序列失真、门禁失明，必须留痕
    day_miss_n = 0
    day_miss_s: dict[str, int] = {}
    # 渠道列为空的行：(rows 下标, 省份, 物料编码, ym)，循环结束后统一回填
    blank_ch: list[tuple[int, str, str, str]] = []
    # 渠道非空行的 (ym, 省份, 物料编码, 渠道)，用于给上面那些行找归属
    ch_src: list[tuple[str, str, str, str]] = []
    for raw in it:
        if raw is None:
            continue
        if all(v is None or clean_text(v) == "" for v in raw):
            continue
        if idx["sales"] >= len(raw):
            skipped += 1
            continue
        day_raw = raw[idx["day"]] if "day" in idx and idx["day"] < len(raw) else None
        ym = parse_ym(raw[idx["year"]] if "year" in idx and idx["year"] < len(raw) else None,
                      raw[idx["month"]] if idx["month"] < len(raw) else None,
                      day_raw)
        if not ym:
            skipped += 1
            continue

        def g(k):
            i = idx.get(k)
            return raw[i] if i is not None and i < len(raw) else None

        ch_text = _merge_ch(clean_text(g("ch")))
        d_num = parse_day(day_raw)
        if not day_ok(day_raw):
            day_miss_n += 1
            if len(day_miss_s) < 10:
                _k = clean_text(day_raw)[:16] or "<空>"
                day_miss_s[_k] = day_miss_s.get(_k, 0) + 1
        rows.append({
            "ym": ym,
            "d": d_num,
            "ch": ch_text or "未知渠道",
            "owner": clean_text(g("owner")) or "未分配",
            "prov": clean_text(g("prov")) or "未标注",
            "cat": clean_text(g("cat")) or "未分类",
            "item": clean_text(g("item")) or "未命名品项",
            "sales": to_num(g("sales")),
            "vol": to_num(g("vol")),
        })
        if ch_text:
            ch_src.append((ym, clean_text(g("prov")), clean_text(g("sku")), ch_text))
        else:
            blank_ch.append((len(rows) - 1, clean_text(g("prov")), clean_text(g("sku")), ym))

    filled = _fill_blank_channel(rows, blank_ch, ch_src)
    return rows, {"rows": len(rows), "skipped": skipped, "sheet": sheet_name,
                  "ch_filled": filled, "has_prov": "prov" in idx,
                  "prov_fallback": prov_fallback,
                  "day_fallback": day_miss_n, "day_fallback_samples": day_miss_s}


def merge_by_priority(loaded: list[tuple[dict, list[dict]]]) -> tuple[list[dict], dict]:
    """同一月份只取优先级最高的源，避免重复计数。"""
    loaded = sorted(loaded, key=lambda x: x[0]["priority"])
    owned: dict[str, str] = {}
    for src, rows in loaded:
        for m in {r["ym"] for r in rows}:
            owned.setdefault(m, src["key"])
    merged, dropped = [], {}
    for src, rows in loaded:
        keep = [r for r in rows if owned.get(r["ym"]) == src["key"]]
        dropped[src["key"]] = len(rows) - len(keep)
        merged.extend(keep)
    return merged, {"dropped": dropped, "month_owner": owned}


# ---------------------------------------------------------------- 聚合
# 维度顺序：区域(rg)放最后，前 6 个维度与旧版一致，方便兼容
ORDER = ("ym", "ch", "owner", "prov", "cat", "item", "rg")
I_SALES, I_VOL = len(ORDER), len(ORDER) + 1


def _dim_sort(name: str, vals) -> list:
    if name == "rg":
        return sorted(vals, key=lambda v: REGION_ORDER.index(v) if v in REGION_ORDER else 99)
    return sorted(vals)


def aggregate(rows: list[dict]) -> dict:
    agg: dict[tuple, list[float]] = {}
    for r in rows:
        k = (r["ym"], r["ch"], r["owner"], r["prov"], r["cat"], r["item"], region_of(r["prov"]))
        cur = agg.get(k)
        if cur is None:
            agg[k] = [r["sales"], r["vol"]]
        else:
            cur[0] += r["sales"]
            cur[1] += r["vol"]

    order = ORDER
    keys = list(agg.keys())
    dims = {name: _dim_sort(name, {k[i] for k in keys}) for i, name in enumerate(order)}
    index = {name: {v: i for i, v in enumerate(dims[name])} for name in order}

    encoded = []
    for k, (s, v) in agg.items():
        rec = [index[name][val] for name, val in zip(order, k)]
        rec.append(round(s, 2))
        rec.append(round(v, 3))
        encoded.append(rec)
    encoded.sort(key=lambda r: tuple(r[:len(order)]))
    return {"dims": dims, "rows": encoded, "order": list(order), "index": index}


def month_slice(rows: list[dict], ym: str, cut_day: int, days_in_month: int,
                index: dict) -> tuple[list, str, int, int]:
    """把某月截到 1..cut_day，返回 (编码行, mode, 该月有数据天数, 1..cut_day 覆盖天数)。

    - 该月基本每天都有记录（dense）且 1..cut_day 全覆盖 → mode=daily，只取 1..cut_day 的日汇总；
    - 否则（周度/抽查式记录，如 2025 年 1–11 月）→ mode=prorate，返回整月行，
      由前端按 cut_day / 该月天数 等比折算。
    """
    days = sorted({r["d"] for r in rows if r["ym"] == ym})
    covered = [d for d in days if d <= cut_day]
    dense = len(days) >= max(25, days_in_month - 3)
    daily_ok = bool(days) and dense and len(covered) >= cut_day

    sums: dict[tuple, list[float]] = {}
    for r in rows:
        if r["ym"] != ym:
            continue
        if daily_ok and r["d"] > cut_day:
            continue
        k = (r["ym"], r["ch"], r["owner"], r["prov"], r["cat"], r["item"], region_of(r["prov"]))
        cur = sums.get(k)
        if cur is None:
            sums[k] = [r["sales"], r["vol"]]
        else:
            cur[0] += r["sales"]
            cur[1] += r["vol"]

    encoded = []
    for k, (s, v) in sums.items():
        rec = [index[n][val] for n, val in zip(ORDER, k)]
        rec.append(round(s, 2))
        rec.append(round(v, 3))
        encoded.append(rec)
    encoded.sort(key=lambda r: tuple(r[:len(ORDER)]))
    return encoded, ("daily" if daily_ok else "prorate"), len(days), len(covered)


def build_cut(rows: list[dict], dims: dict, index: dict) -> dict:
    """「按日对齐」数据块，同比与环比都用它。

    用户要求：对比时一律按当前月所在日维度截断——
    - 同比：最新数据到 11-02 就比去年 11-01~11-02；
    - 环比：本月（截止 2 日）比上月 1~2 日，不拿整月和半个月比。
    """
    import calendar

    yms = sorted({r["ym"] for r in rows})
    if not yms:
        return {}
    cut_ym = yms[-1]
    cy, cm = int(cut_ym[:4]), int(cut_ym[5:7])
    cut_day = max((r["d"] for r in rows if r["ym"] == cut_ym), default=1)
    ly_ym = f"{cy - 1}-{cm:02d}"
    days_in_month = calendar.monthrange(cy, cm)[1]

    ly_rows, ly_mode, ly_days, ly_cov = month_slice(rows, ly_ym, cut_day, days_in_month, index)

    # ---- 环比基准：最新月「前移 n 个月」的那个月也要截到相同日号 ----
    # 用户选 11 月（n=1）→ 比 10 月 1–2 日；选 10+11 月（n=2）→ 比 8 月全月 + 9 月 1–2 日。
    # 所以前 11 个月各备一份截断数据，前端按窗口长度挑对应那份。
    prev_cuts: dict[str, dict] = {}
    ty, tm = cy, cm
    for n in range(1, 12):
        tm -= 1
        if tm <= 0:
            tm += 12
            ty -= 1
        ym = f"{ty:04d}-{tm:02d}"
        dim = calendar.monthrange(ty, tm)[1]
        d = min(cut_day, dim)
        rws, mo, nd, cov = month_slice(rows, ym, d, dim, index)
        if not rws:            # 该月没有数据（跨到更早年份）就跳过
            continue
        prev_cuts[ym] = {"mode": mo, "day": d, "daysInMonth": dim,
                         "days": nd, "covered": cov, "rows": rws}

    prev_ym = f"{cy if cm > 1 else cy - 1:04d}-{cm - 1 if cm > 1 else 12:02d}"
    prev1 = prev_cuts.get(prev_ym) or {}

    return {
        "ym": cut_ym, "ly": ly_ym, "day": cut_day,
        "daysInMonth": days_in_month,
        "mode": ly_mode,
        "lyDays": ly_days, "lyCovered": ly_cov,
        "rows": ly_rows,
        "prev": prev_ym, "prevMode": prev1.get("mode"), "prevDay": prev1.get("day"),
        "prevDaysInMonth": prev1.get("daysInMonth"), "prevDays": prev1.get("days"),
        "prevCovered": prev1.get("covered"),
        "prevCuts": prev_cuts,
    }


# ---------------------------------------------------------------- 数据截止日
def resolve_cutoff(text: str | None = None) -> date:
    """数据截止日：默认「运行日 - 1 天」（即只算到昨天）。

    源表（钉钉在线表格）常已提前录入当天乃至之后几天的排期 / 预售数据，
    这类记录的销售日期晚于昨天，不能计入当期累计与同期对比，必须剔除。
    需要补历史时可用 --cutoff YYYY-MM-DD 或环境变量 SYNC_CUTOFF_DATE 覆盖。
    """
    raw = (text or os.environ.get("SYNC_CUTOFF_DATE", "") or "").strip()
    if raw:
        return datetime.strptime(raw[:10], "%Y-%m-%d").date()
    # 必须按北京时间判「今天」：Actions 运行机是 UTC，若用 date.today()，
    # 北京时间 00:00–08:00 之间手动触发会把截止日算成前前一天（比应得少一天），
    # 表现为「点了更新但数据日期没变」。cron(02:00 UTC)=北京 10:00 不受影响，
    # 但页面按钮随时可能被点，故固定 UTC+8。
    biz_today = datetime.now(timezone(timedelta(hours=8))).date()
    return biz_today - timedelta(days=1)


def row_date(r: dict) -> date | None:
    """把 (年月, 日号) 还原成具体日期；日号越界时夹到该月最后一天。"""
    try:
        y, m = int(r["ym"][:4]), int(r["ym"][5:7])
        last = calendar.monthrange(y, m)[1]
        d = min(max(int(r.get("d") or 1), 1), last)
        return date(y, m, d)
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------- 内容门禁（唯一可信的地面真值）
# 2026-11-20 事故：09:04 的导出看似「新鲜」（快照时间 09:04:32，晚于文档 modifyTime），
# 但内容里最新销售日只到 11-18，而源表当天已录入 11-19；14:22 重跑才补上 418 行。
# 说明 jobId 比对（换新 job 也可能给旧内容）与「快照时间 vs modifyTime」两套判据都可能失灵：
#   - modifyTime 不随在线表格(axls)的单元格编辑更新；
#   - 服务端可能返回「新 jobId + 旧内容」的快照。
# 唯一可信的地面真值 = 导出内容本身：数据里的最大销售日期（+行数）。
# 规则：导出后先看内容是否已到「截止日」；不到就复制新文档强制重导（副本无导出缓存），
#      直接采用刷新后的快照；若两次独立快照仍停在同一天，才判定是源表未录入（非缓存）。
# 次数与等待复用上面的 CONTENT_RETRIES / CONTENT_RETRY_WAIT（默认 3 次、120/240/360 秒）。


def source_max_date(rows: list[dict], cutoff: date | None = None) -> date | None:
    """数据里的最大销售日期。

    传入 cutoff 时只统计 ≤ cutoff 的行：源表常提前录入未来几天的排期，
    直接取全表最大值会被未来日期误导（2026-11-20 实测表内已有 11-25 的排期行），
    那样「内容是否到截止日」就永远判不出来。
    """
    md: date | None = None
    for r in rows:
        rd = row_date(r)
        if rd is None:
            continue
        if cutoff is not None and rd > cutoff:
            continue
        if md is None or rd > md:
            md = rd
    return md


def missing_days_in_month(rows: list[dict], cutoff: date) -> list[int]:
    """本月 1 日–截止日之间，整天没有任何记录的日期号（源表漏录整天时用它兜底）。

    2026-11-13~15 就出现过：数据能到 11-16，但中间三天整天空缺，只看「最大日期」发现不了。
    """
    ym = cutoff.strftime("%Y-%m")
    present = set()
    for r in rows:
        rd = row_date(r)
        if rd is not None and rd <= cutoff and rd.strftime("%Y-%m") == ym:
            present.add(rd.day)
    return [d for d in range(1, cutoff.day + 1) if d not in present]


def day_profile(rows: list[dict], cutoff: date) -> dict:
    """按销售日（≤截止日）统计行数与渠道构成，用于识别「最后一天只录了部分渠道」。"""
    prof: dict = {}
    for r in rows:
        rd = row_date(r)
        if rd is None or rd > cutoff:
            continue
        d = prof.setdefault(rd, {"rows": 0, "ch": {}})
        d["rows"] += 1
        ch = str(r.get("ch") or "")
        d["ch"][ch] = d["ch"].get(ch, 0) + 1
    return prof


def log_day_diag(key: str, rows: list[dict], stats: dict, cutoff: date) -> None:
    """把「最近 8 天各多少行 / 截止日渠道构成 / 销售日期解析失败行数」打进日志。

    2026-12-08 事故排查用：只报「截止日 2 行」看不出到底是源表没录、
    还是录了但日期列写法变了导致整批落到 1 号。三条并排看，一次就能定性。
    """
    prof = day_profile(rows, cutoff)
    recent = [d for d in sorted(prof) if d <= cutoff][-8:]
    if recent:
        log(f"[{key}] 最近 {len(recent)} 天行数：" + "  ".join(
            f"{d:%m-%d}={prof[d]['rows']}" for d in recent))
    last = prof.get(cutoff)
    if last:
        mix = sorted(last["ch"].items(), key=lambda kv: -kv[1])[:6]
        log(f"[{key}] 截止日 {cutoff:%m-%d} 渠道构成：" + "，".join(
            f"{(c or '空')} {n} 行" for c, n in mix) + f"（共 {last['rows']} 行）")
    n = int((stats or {}).get("day_fallback") or 0)
    if n:
        samp = (stats or {}).get("day_fallback_samples") or {}
        log(f"[{key}] ⚠「销售日期」为空或写法不认识 {n:,} 行：这些行会被按 1 号计入，"
            f"日序列与内容门禁都会失真；原始值：" + "，".join(f"{k}×{v}" for k, v in samp.items()))


def partial_day_issue(rows: list[dict], cutoff: date) -> dict | None:
    """最后一天「没抓全」判定：行数塌陷 or 主力渠道缺失。返回详情，None 表示正常。

    只看最大销售日到没到截止日是不够的（2026-11-25：11-24 到了但只有 7 行）。
    这里用「近期正常日的中位数」做基线，两个口径任一命中即判没抓全：
      - 行数 < 中位数 × DAY_ROW_RATIO
      - 某主力渠道（近期日均行数 ≥ 中位数 × DOMINANT_CH_SHARE）当天缺失或不足其日均 25%

    2026-12-17 补盲区：以前只在 cutoff 当天有记录时才检查，若 cutoff（12-16）尚无记录、
    实际最新一天（12-15）只录了 12 行，prof.get(cutoff) 为空直接 return None，门禁便漏放。
    现在 cutoff 当天无记录时改查实际最新销售日 max(prof)，max_date 本身塌陷同样判出。
    """
    prof = day_profile(rows, cutoff)
    if not prof:
        return None
    target = cutoff if cutoff in prof else max(prof)
    today = prof.get(target)
    if not today:
        return None
    prior_days = [d for d in sorted(prof) if d < target and prof[d]["rows"] >= 50][-7:]
    if len(prior_days) < 3:
        return None
    counts = sorted(prof[d]["rows"] for d in prior_days)
    med = counts[len(counts) // 2]
    if med < 100:
        return None

    cnt = today["rows"]
    ratio = cnt / med
    # 主力渠道基线：近 7 天各渠道日均行数
    ch_base: dict[str, float] = {}
    for ch in {c for d in prior_days for c in prof[d]["ch"]}:
        ch_base[ch] = sum(prof[d]["ch"].get(ch, 0) for d in prior_days) / len(prior_days)
    missing: list[str] = []
    for ch, base in sorted(ch_base.items(), key=lambda kv: -kv[1]):
        if base < max(3, med * DOMINANT_CH_SHARE):
            continue
        if today["ch"].get(ch, 0) < base * 0.25:
            missing.append(ch)

    if ratio >= DAY_ROW_RATIO and not missing:
        return None
    # 2026-12-19：把当天实际销售额/渠道与「上一完整日」一起带出来，状态文件/页面才能
    # 一句话说清「12-18 只录到小象超市 3 行 8,617.5 元、缺多多买菜；看板保持 12-17」。
    day_sales = 0.0
    day_ch: dict[str, float] = {}
    for r in rows:
        if row_date(r) == target:
            s_ = float(r.get("sales") or 0)
            day_sales += s_
            c_ = str(r.get("ch") or "") or "未知渠道"
            day_ch[c_] = day_ch.get(c_, 0.0) + s_
    return {
        "date": target.isoformat(),
        "rows": cnt,
        "sales": round(day_sales, 2),
        "channels": [{"ch": k, "sales": round(v, 2)} for k, v in
                     sorted(day_ch.items(), key=lambda kv: -kv[1])],
        "median": med,
        "ratio": round(ratio, 3),
        "missing_channels": missing,
        "last_complete_date": prior_days[-1].isoformat() if prior_days else None,
        "window": [d.isoformat() for d in prior_days],
        "reason": (
            f"最新销售日 {target} 仅 {cnt} 行，近 {len(prior_days)} 天中位数 {med} 行"
            f"（{ratio:.0%}）"
            + (f"；缺主力渠道 {','.join(missing)}" if missing else "")
            + (f"；截止日 {cutoff} 尚无记录" if target != cutoff else "")
        ),
    }


def channel_regression_issue(rows: list[dict], cutoff: date) -> dict | None:
    """渠道级断崖判定：上月有稳定销售的渠道，本月至今骤降为零/接近零。

    2026-12-05 快乐猴事故：11 月 41,826 元、12 月整月 0 行，看板却判 fresh 直接发布。
    旧门禁只查「截止日行数中位数」，12 月每天仅 7–81 行（med<100 直接 return None），
    既不查历史日、也不查渠道维度，导致整条渠道消失都发现不了。

    判据（2026-12-07 改为同期基线）：
      - 基线 = 上月 1 日–同一日（与当期天数对齐），各渠道销售额与行数；
        旧实现用「上月整月」比「本月前 N 天」，月初必然把正常节奏判成断崖
        （12 月 6 日：闪购 201,612→4,060 即被误报），白跑一次强制重导；
      - 当期 = 本月 1 日–截止日，各渠道销售额与行数；
      - 主力渠道 = 同期基线销售额 ≥ CH_REG_MIN_SALES 且行数 ≥ 3；
      - 断崖 = 当期销售额 < 同期基线 × CH_REG_RATIO（默认 5%）。
    返回命中详情或 None。调用方据此触发强制重导；两份独立快照都断崖才判源表真没录。
    """
    ym = cutoff.strftime("%Y-%m")
    if cutoff.month == 1:
        prev_ym = f"{cutoff.year - 1}-12"
    else:
        prev_ym = f"{cutoff.year}-{cutoff.month - 1:02d}"
    prev: dict[str, list[float]] = {}
    cur: dict[str, list[float]] = {}
    for r in rows:
        rd = row_date(r)
        if rd is None or rd > cutoff:
            continue
        ch = str(r.get("ch") or "") or "未知渠道"
        sales = float(r.get("sales") or 0)
        rym = str(r.get("ym") or "")
        if rym == prev_ym:
            # 与当期天数对齐：只取上月 1 日–同一日，避免「整月 vs 前 N 天」的月初误报
            if rd.day > cutoff.day:
                continue
            bucket = prev
        elif rym == ym:
            bucket = cur
        else:
            continue
        v = bucket.setdefault(ch, [0.0, 0.0])
        v[0] += sales
        v[1] += 1
    dropped = []
    for ch, (ps, pc) in prev.items():
        if ps < CH_REG_MIN_SALES or pc < 3:
            continue
        cs = cur.get(ch, [0.0, 0.0])[0]
        if cs < ps * CH_REG_RATIO:
            dropped.append({"ch": ch, "prev_sales": round(ps, 2),
                            "cur_sales": round(cs, 2)})
    if not dropped:
        return None
    dropped.sort(key=lambda x: -x["prev_sales"])
    return {"cutoff": cutoff.isoformat(), "prev_ym": prev_ym, "cur_ym": ym,
            "dropped": dropped[:8],
            "reason": "主力渠道断崖：" + "、".join(
                f"{d['ch']} {d['prev_sales']:,.0f}→{d['cur_sales']:,.0f}元"
                for d in dropped[:3])}


def _parse_ts(v) -> datetime | None:
    """解析状态里记录的时间字符串（'%Y-%m-%d %H:%M:%S'）。"""
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(str(v).strip(), fmt)
        except ValueError:
            continue
    return None


def enforce_content_freshness(loaded: list[tuple[dict, list[dict]]],
                              statuses: list[dict], cutoff: date,
                              *, force_copy: bool = False) -> tuple[
        list[tuple[dict, list[dict]]], dict]:
    """按内容判定导出是否真到最新，不到就复制新文档强制重导。

    判据（两面都要满足）：
      1) 本月 1 日–截止日之间没有整天缺记录；
      2) 内容里的最大销售日（只算 ≤ 截止日的行，避开未来排期）已达到截止日。
    不满足 → 复制成新文档（无导出缓存）重新导出并采用；两份独立快照结论一致才判定
    「源表确实没录入」，此时不再等待（只差 1 天时会再等几轮，等运营补录）。
    force_copy=True 无条件先刷一次（追求绝对新鲜，多花 1-2 分钟）。
    返回 (loaded, checks)；checks 会写进 dataset.meta.sources[*].content_check 留痕。
    """
    st_by_key = {s.get("key"): s for s in statuses}
    checks: dict[str, dict] = {}
    out: list[tuple[dict, list[dict]]] = []

    for src, rows in loaded:
        key = src["key"]
        st = st_by_key.get(key) or {}
        if src.get("method") != "export":
            out.append((src, rows))
            continue

        md = source_max_date(rows, cutoff)
        gaps = missing_days_in_month(rows, cutoff)
        part = partial_day_issue(rows, cutoff)
        reg = channel_regression_issue(rows, cutoff)
        if reg:
            log(f"[{key}] 渠道级断崖：{reg['reason']}")
        chk = {"cutoff": cutoff.isoformat(),
               "max_date": md.isoformat() if md else None,
               "rows": len(rows), "refreshed": 0, "missing_days": gaps,
               "partial_day": part, "channel_regression": reg}
        first = True
        budget = CONTENT_WAIT_BUDGET_SEC
        t_loop = time.monotonic()
        # 2026-12-19：首轮导出成品的真实时间（钉钉物化时间）与文档最后保存时间。
        # 目的：识别「源表已保存新版本，但钉钉导出卡在旧物化」——此时把 300 秒预算等完
        # 没有任何意义（页面表现为一直卡在第 9 步）。文档改动已过 20 分钟还刷不出来，
        # 只再试 1 次副本重导就收工并给出明确结论。
        art0 = _parse_ts(st.get("artifact_time"))
        doc_mod0 = _parse_ts(st.get("doc_modify_time"))
        edit_age_min = ((now_bj() - doc_mod0).total_seconds() / 60) if doc_mod0 else None
        export_stuck_edit = bool(
            art0 and doc_mod0 and (doc_mod0 - art0) > timedelta(minutes=2)
            and edit_age_min is not None and edit_age_min > 20)

        def _elapsed() -> float:
            """从进入门禁循环起的墙钟耗时。

            旧实现只累计 sleep 秒数，把「复制新文档 + 重导 + 重读」的 40–60 秒算作 0，
            于是预算 120 秒实际跑了 300 秒 —— 用户看到的就是进度条卡在第 8 步五分钟。
            """
            return time.monotonic() - t_loop

        def _wait(sec: float, nth: int) -> bool:
            """在总预算内等待；返回 False 表示预算用完，不再等。"""
            left = budget - _elapsed()
            if left < 10:
                return False
            s = min(sec, left)
            log(f"[{key}] 等待 {s:.0f} 秒后重试（第 {nth} 次，已用 {_elapsed():.0f}/{budget} 秒，含重导耗时）")
            time.sleep(s)
            return True

        while True:
            # 渠道断崖只在「导出成品偏旧」时才强制重导：成品很新还断崖 = 源表真没录，
            # 避免每月初主力渠道尚未录入就盲重导浪费 1-2 分钟（2026-12-05 教训）。
            reg_stale = bool(reg) and (st.get("artifact_age_min") or 0) > CH_REG_AGE_MIN
            need = (force_copy and first) or md is None or md < cutoff or bool(gaps) \
                or bool(part) or reg_stale
            if not need:
                chk.setdefault("verdict", "fresh")
                break
            if chk["refreshed"] >= max(1, CONTENT_RETRIES):
                chk.setdefault("verdict",
                               "lag_unverified" if chk["refreshed"] == 0 else "source_lag_partial")
                break

            reason = ""
            if md is None:
                reason = "内容里没有可解析日期"
            elif md < cutoff:
                reason = f"最新销售日 {md} 比截止日 {cutoff} 少 {(cutoff - md).days} 天"
                if part:
                    reason += f"；且 {part['reason']}"
            elif gaps:
                reason = f"{cutoff:%Y-%m} 缺 {','.join(map(str, gaps))} 日整天记录"
            elif part:
                reason = f"最后一天没抓全：{part['reason']}"
            else:
                reason = f"渠道级断崖（成品 {st.get('artifact_age_min')} 分钟前）：{reg['reason']}"
            log(f"[{key}] 内容门禁：{reason} → 复制新文档强制重导（第 {chk['refreshed'] + 1} 次）")

            before_md, before_gaps = md, list(gaps)
            # 先走「换缓存键重导」（export_best 自带 &_t=，不碰源表、最快）。
            # 2026-12-04 实测：钉钉对 _t= 缓存键并不买账，doc-url/node 都返回同一份
            # 11 小时前的成品；而复制新文档后重导立刻拿到 09:36 的新快照（含 12-03 数据）。
            # 因此只要成品时间超过阈值，就主动走副本重导，不再依赖 jobId 复用检测
            # （job mark 每次部署会重置，检测不到复用就会一直拿旧快照）。
            code, msg, job, form, art = export_best(src, DATA_DIR / src["file"])
            art_age = ((now_bj() - art).total_seconds() / 60) if art else None
            used_copy = False
            if code != 0:
                log(f"[{key}] 换缓存键重导失败，改用复制新文档：{str(msg)[-160:]}")
                code2, msg2, job2 = export_via_copy(src["node"], DATA_DIR / src["file"])
                if code2 == 0:
                    code, msg, job = code2, msg2, job2
                    used_copy = True
            elif art_age is not None and art_age > ARTIFACT_STALE_MIN:
                log(f"[{key}] 换缓存键重导仍拿到 {art_age:.0f} 分钟前的旧成品"
                    + (f"（{art:%Y-%m-%d %H:%M:%S}）" if art else "")
                    + "，直接复制新文档强制刷新")
                code2, msg2, job2 = export_via_copy(src["node"], DATA_DIR / src["file"])
                if code2 == 0:
                    log(f"[{key}] 副本重导成功，新 jobId {job2 or '?'}")
                    code, msg, job = code2, msg2, job2
                    used_copy = True
                else:
                    log(f"[{key}] ⚠ 副本重导失败：{str(msg2)[-160:]}")
            if code != 0:
                log(f"[{key}] 复制刷新失败，沿用本次导出：{str(msg)[-200:]}")
                chk.setdefault("verdict", "refresh_failed")
                break
            try:
                new_rows, _st2 = load_source(src)
            except Exception as e:  # noqa: BLE001
                log(f"[{key}] 刷新后读取失败：{e}")
                chk.setdefault("verdict", "refresh_read_failed")
                break

            md2 = source_max_date(new_rows, cutoff)
            gaps2 = missing_days_in_month(new_rows, cutoff)
            part2 = partial_day_issue(new_rows, cutoff)
            reg2 = channel_regression_issue(new_rows, cutoff)
            chk["refreshed"] += 1
            log(f"[{key}] 刷新后：最新销售日 {md2 or '—'}，{len(new_rows):,} 行"
                f"（原 {len(rows):,} 行）"
                + (f"；仍缺 {','.join(map(str, gaps2))} 日" if gaps2 else "")
                + (f"；{part2['reason']}" if part2 else "")
                + (f"；{reg2['reason']}" if reg2 else ""))

            log_day_diag(key, new_rows, _st2 if isinstance(_st2, dict) else {}, cutoff)
            # 副本刷新后把解析统计写回 status：否则 meta.per_source 一直留着首轮旧快照的行数
            if isinstance(_st2, dict):
                for _k in ("rows", "skipped", "sheet", "ch_filled", "has_prov",
                           "prov_fallback", "day_fallback", "day_fallback_samples"):
                    if _k in _st2:
                        st[_k] = _st2[_k]
            # 副本是在原快照之后复制的，内容不会更旧 → 直接采用，并同步状态留痕
            before_part, before_reg = part, reg
            rows, md, gaps, part, reg = new_rows, md2, gaps2, part2, reg2
            st["refreshed_by_copy"] = True
            if job:
                st["export_job_id"] = job
            snap = xlsx_snapshot_time(DATA_DIR / src["file"])
            if snap:
                st["snapshot_time"] = snap.strftime("%Y-%m-%d %H:%M:%S")
                # 强制重导已经换了新快照：更新成品时间，避免后续日志/留痕还拿首轮旧成品的时间
                st["artifact_time"] = st["snapshot_time"]
                st["artifact_age_min"] = 0.0
            p = DATA_DIR / src["file"]
            if p.exists():
                st["size"] = p.stat().st_size
            # 本轮是否拿到了「刚生成的新快照」：副本导出成功且成品时间就是刚才。
            # 新快照内容仍和首轮一致 => 钉钉源表当前版本里就只有这些数据（不是导出缓存卡住）。
            copy_age = _snap_fresh_min(snap)
            copy_fresh = bool(used_copy and copy_age is not None and copy_age < 15)
            first = False

            if md2 is None:
                chk.setdefault("verdict", "refresh_empty")
                break

            def _reg_sig(x):
                return tuple((d["ch"], d["prev_sales"], d["cur_sales"])
                             for d in (x or {}).get("dropped", []))

            unchanged = (md2 == before_md and gaps2 == before_gaps
                         and (part2 or {}).get("date") == (before_part or {}).get("date")
                         and (part2 or {}).get("rows") == (before_part or {}).get("rows")
                         and (part2 or {}).get("missing_channels") == (before_part or {}).get("missing_channels")
                         and _reg_sig(reg2) == _reg_sig(before_reg))
            if unchanged:
                # 最后一天依然没抓全：两份快照一致只说明「同一份物化状态」，
                # 不能据此断言源表没录（2026-11-25 运营 09:14 已录入却抓不到）→ 判快照不可用
                if part2:
                    chk.setdefault("verdict", "partial_day_unresolved")
                    if copy_fresh:
                        # 副本重导得到全新快照（成品时间=刚才），内容仍不完整：
                        # 可能是钉钉物化尚未刷新到最新（2026-12-19 实测 23:17 仍只有 3 行、
                        # 23:29 才变成 444 行），也可能源表当天本来还没录全。措辞不能咬死是
                        # 「源表没录」，也不能把半截快照发出去；直接收工，稍后重试。
                        chk["source_incomplete"] = True
                        ch_txt2 = "、".join(
                            f"{c['ch']} {c['sales']:,.0f} 元" for c in (part2.get("channels") or [])[:4])
                        log(f"[{key}] 副本实时重导已拿到全新快照（{st.get('snapshot_time')}），"
                            f"但 {part2['date']} 仍只有 {part2['rows']} 行（{ch_txt2 or '—'}）："
                            f"钉钉当前可导出的内容尚不完整（源表未录全或物化尚未刷新），本轮不再空等")
                        break
                    log(f"[{key}] 两次快照的最后一天都只有 {part2['rows']} 行"
                        f"（中位数 {part2['median']}）：导出通道给的是旧物化快照，不可用于构建/发布")
                    # 2026-12-19：源表在文档里已保存新版本（如 12-19 09:43 version 3609），
                    # 但钉钉导出始终停在 12-18 21:54 的旧物化（五次导出+两次副本逐字节相同）。
                    # 文档改动都过去 20 分钟以上了，再等 90 秒×N 轮也是白等——直接收工并写明原因。
                    if export_stuck_edit and chk["refreshed"] >= 1:
                        chk["export_stuck"] = True
                        log(f"[{key}] 源表文档在 {doc_mod0:%m-%d %H:%M} 已保存新版本，但导出成品一直停在 "
                            f"{art0:%m-%d %H:%M}（保存已过 {edit_age_min:.0f} 分钟、强制重导 "
                            f"{chk['refreshed']} 次内容不变）：判定钉钉导出物化卡在旧版本，不再空等")
                        break
                    # 2026-11-25 实测：11:35 的刷新拿到 166,055 行，11:38 的第二次刷新就拿到
                    # 166,466 行（11-24 多多买菜 411 行）。平台物化状态会在几分钟内翻转，
                    # 所以不能「两次一致」就收工，必须在预算内继续等待 + 强制重导。
                    if (chk["refreshed"] < max(1, CONTENT_RETRIES)
                            and _elapsed() < PARTIAL_WAIT_BUDGET_SEC):
                        w = min(90.0, PARTIAL_WAIT_BUDGET_SEC - _elapsed())
                        log(f"[{key}] 等待 {w:.0f} 秒后再强制重导"
                            f"（已用 {_elapsed():.0f}/{PARTIAL_WAIT_BUDGET_SEC} 秒，含重导耗时）")
                        time.sleep(w)
                        continue
                    break
                if copy_fresh and md2 is not None and (md2 < cutoff or gaps2):
                    # 区分两种「没到截止日」：
                    #  ① 本月中间有整天缺口（如已有 12-18 却缺 12-15）→ 源表确实漏录，拒绝出板；
                    #  ② 只是最新完整日之后的日子还没录（截止日默认＝昨天，早上常还没录完）→
                    #     内容本身完整可用，按源表最新可用日（max_date）出板，页面照实标注滞后天数。
                    _cut_ym = cutoff.strftime("%Y-%m")
                    _internal = ([d for d in gaps2 if d <= md2.day]
                                 if md2.strftime("%Y-%m") == _cut_ym else [])
                    if _internal:
                        chk["source_incomplete"] = True
                        chk["verdict"] = "missing_days_unresolved"
                        chk["internal_gaps"] = _internal
                        log(f"[{key}] 副本实时重导已拿到全新快照（{st.get('snapshot_time')}），但本月中间缺 "
                            f"{','.join(map(str, _internal))} 日整天记录：拒绝出板（等源表补录/物化刷新）")
                        break
                    chk["verdict"] = "source_lag_confirmed"
                    log(f"[{key}] 副本实时重导已拿到全新快照（{st.get('snapshot_time')}），最新完整销售日 "
                        f"{md2} 早于截止日 {cutoff}：" + "原因是截止日数据尚未录入/物化；"
                        "内容完整可用，按源表最新可用日出板（页面标注滞后天数，后续自动重试）")
                    break
                # 2026-12-17：内容其实已经完整（到截止日、无整天缺、最后一天不少）时，
                # unchanged 只因渠道断崖告警在重导后仍在。这里必须直接判 channel_regression_warn
                # 并收工，不能继续落到下方「两份快照一致 → 源表未录入」分支：gap_now=0 会被误写成
                # source_lag_confirmed，日志出现「最新销售日=截止日却称源表尚未录入」的自相矛盾。
                if md2 is not None and md2 >= cutoff and not gaps2:
                    if reg2 and _reg_sig(reg2) == _reg_sig(before_reg):
                        chk.setdefault("verdict", "channel_regression_warn")
                        log(f"[{key}] 内容已到截止日 {cutoff} 且完整，强制重导后仍只有渠道断崖告警"
                            f"（{reg2['reason']}）→ 告警留痕，照常出板")
                    else:
                        chk.setdefault("verdict", "refreshed_fresh")
                    break
                # 2026-11-21 教训：副本与旧成品逐字节相同也可能是「同一份陈旧物化状态」，
                # 够不够新要看成品时间。但成品旧有两种完全不同的成因，必须分开：
                #   a) 源表在成品之后还有编辑 → 成品缺改动 → 导出通道卡住（channel_frozen）
                #   b) 源表最后编辑早于成品   → 成品已含源表全部改动 → 是源表没录（source_lag）
                # 2026-11-28 实例：成品 11-27 09:54:38，文档最后编辑 11-27 09:36:39，
                #   成品比编辑还新 18 分钟，却被判成 channel_frozen，白等 4 轮。
                art_age = st.get("artifact_age_min")
                if art_age is not None and art_age > ARTIFACT_STALE_MIN:
                    doc_mod = _parse_ts(st.get("doc_modify_time"))
                    art = _parse_ts(st.get("artifact_time"))
                    chk["doc_last_edit"] = st.get("doc_modify_time")
                    # 2026-12-05 快乐猴事故：modifyTime 不随在线表格单元格编辑更新，
                    # 「成品晚于 modifyTime」不能证明成品含全部改动。若同时命中渠道级断崖，
                    # 两份快照都缺主力渠道 → 判导出通道卡住（旧物化），拒绝出板等缓存刷新。
                    if reg2 and _reg_sig(reg2) == _reg_sig(before_reg):
                        # 不阻断出板：真实业务归零（小象划归山东）与导出滞后都会命中断崖，
                        # 无法自动区分；这里只告警留痕，靠「每次抓取都强制重导」抢新物化。
                        chk.setdefault("verdict", "channel_regression_warn")
                        log(f"[{key}] 两次快照都断崖（{reg2['reason']}）→ 已强制重导仍缺，"
                            f"告警留痕但照常出板（modifyTime 对单元格编辑不敏感，不作证据）")
                        break
                    if doc_mod and art and art >= doc_mod - timedelta(seconds=120):
                        chk.setdefault("verdict", "source_lag_confirmed")
                        log(f"[{key}] 成品 {art:%m-%d %H:%M:%S} 不早于源表最后编辑 "
                            f"{doc_mod:%m-%d %H:%M:%S} → 快照已含源表全部改动；"
                            f"内容停在 {md2} 说明源表尚未录入 {cutoff}（不是通道问题）")
                    else:
                        chk.setdefault("verdict", "channel_frozen")
                        log(f"[{key}] 导出成品已是 {art_age:.0f} 分钟前的旧物，内容停在 {md2}；"
                            + (f"源表在成品之后仍有编辑（文档 {doc_mod:%m-%d %H:%M:%S} 晚于"
                               f"成品 {art:%m-%d %H:%M:%S}） → 成品缺这批改动，判定导出通道卡住"
                               if (doc_mod and art) else
                               "复制也拿到同一份物化状态 → 判定导出通道卡住")
                            + "（需人工另存副本或从钉钉界面重新导出）")
                    break
                # 原任务 + 新副本两份独立快照结论一致 → 不是缓存问题
                gap_now = (cutoff - md2).days if md2 else None
                # 2026-12-14 事故：源表 10:04 刚录完、10:05 点按钮，导出还是 02:10 的快照
                # （副本重导也没换内容），而当时「缺整天」还会走 else 立刻判 day_gap_confirmed，
                # 页面显示成功、数据一动不动 —— 等于白点一次。
                # 判定「缺整天」和「只差 1 天」本质是同一件事：源表可能刚录完、钉钉还没重新物化。
                # 所以两种都进等待重导，只有预算用完才下结论。
                if (gap_now is not None and 0 < gap_now <= 2
                        and chk["refreshed"] < max(1, CONTENT_RETRIES)):
                    wait = CONTENT_RETRY_WAIT[min(chk["refreshed"] - 1,
                                                  len(CONTENT_RETRY_WAIT) - 1)]
                    log(f"[{key}] 两份快照都停在 {md2}（缺 {gap_now} 天"
                        + (f"，含整天缺 {','.join(map(str, gaps2))} 日" if gaps2 else "")
                        + "）：源表可能刚录完、钉钉还没重新物化，先等再重导")
                    if not _wait(wait, chk["refreshed"] + 1):
                        chk.setdefault("verdict", "source_lag_confirmed")
                        log(f"[{key}] 等待预算 {budget} 秒已用完，判定源表尚未录入，"
                            f"先出看板（数据到 {md2}）")
                        break
                    continue
                chk.setdefault("verdict",
                               "day_gap_confirmed" if gaps2 else "source_lag_confirmed")
                log(f"[{key}] 两份独立快照结论一致（最新销售日 {md2}"
                    + (f"，缺 {','.join(map(str, gaps2))} 日" if gaps2 else "")
                    + "），判定源表本身未录入，不是导出缓存问题")
                break

            # 渠道断崖未修复：即使最大日期到了、没有整天缺失，也不能判 fresh 放行。
            # 快乐猴 12 月整月 0 元就是这种情况——旧逻辑在这里直接 refreshed_fresh 发布。
            if reg2 and _reg_sig(reg2) == _reg_sig(before_reg):
                chk.setdefault("verdict", "channel_regression_warn")
                log(f"[{key}] 强制重导后渠道断崖仍在（{reg2['reason']}）→ 导出通道给的是旧物化，"
                    f"告警留痕但照常出板")
                break
            if md2 >= cutoff and not gaps2:
                chk.setdefault("verdict", "refreshed_fresh")
                break
            if chk["refreshed"] >= max(1, CONTENT_RETRIES):
                chk.setdefault("verdict", "source_lag_partial")
                break
            wait = CONTENT_RETRY_WAIT[min(chk["refreshed"] - 1, len(CONTENT_RETRY_WAIT) - 1)]
            if not _wait(wait, chk["refreshed"] + 1):
                chk.setdefault("verdict", "source_lag_partial")
                log(f"[{key}] 等待预算 {budget} 秒已用完，先按当前内容出看板")
                break

        chk["max_date"] = md.isoformat() if md else None
        chk["rows"] = len(rows)
        chk["missing_days"] = gaps
        chk["partial_day"] = part
        chk["channel_regression"] = reg
        chk["doc_last_edit"] = st.get("doc_modify_time")
        chk["artifact_time"] = (art0.strftime("%Y-%m-%d %H:%M:%S")
                                if art0 else st.get("artifact_time"))
        chk["export_stuck"] = bool(chk.get("export_stuck"))
        if part:
            chk["verdict_before_partial"] = chk.get("verdict")
            chk["verdict"] = "partial_day_unresolved"
            if chk.get("source_incomplete"):
                log(f"[{key}] ⚠ 最后一天仍不完整：{part['reason']} → 已实时重导核对最新快照，"
                    f"钉钉当前可导出内容确实只有这些行（源表未录全或物化未刷新），拒绝发布半截数据")
            else:
                log(f"[{key}] ⚠ 最后一天仍不完整：{part['reason']} → 判定导出给的是旧物化快照，"
                    f"拒绝用它构建看板（绝不发历史快照）")
        st["content_check"] = chk
        checks[key] = chk
        out.append((src, rows))

    return out, checks


def drop_after_cutoff(loaded: list[tuple[dict, list[dict]]],
                      cutoff: date) -> tuple[list[tuple[dict, list[dict]]], dict, date | None]:
    """剔除销售日期晚于截止日的记录，返回 (保留后的数据源, 剔除统计, 保留数据中的最大日期)。"""
    out, info = [], {}
    max_d: date | None = None
    for src, rows in loaded:
        keep = []
        n_drop, s_drop = 0, 0.0
        for r in rows:
            rd = row_date(r)
            if rd is not None and rd > cutoff:
                n_drop += 1
                s_drop += r["sales"]
                continue
            keep.append(r)
            if rd is not None and (max_d is None or rd > max_d):
                max_d = rd
        info[src["key"]] = {"name": src["name"], "dropped": n_drop,
                            "dropped_sales": round(s_drop, 2), "kept": len(keep)}
        out.append((src, keep))
    return out, info, max_d


# 渠道曾改名：同一业务线在不同年份用了不同平台名，取数时统一为同一个渠道名
# 招商（2026 综合数据库里叫法） -> 闪购特渠（2025 表里叫法，作为统一名称）
# 2026-12-14：快乐猴 -> 快乐猴超市。明细里一直写「快乐猴」，目标表写「快乐猴超市」，
# 两套名字并存会让该渠道的达成率永远对不上（显示 0%），图例里还可能裂成两项。
# 统一取「快乐猴超市」；源表若已改成快乐猴超市，这里是幂等的，不会出现双重前缀。
CH_MERGE = {
    "招商": "闪购特渠",
    "快乐猴": "快乐猴超市",
}

# 目标表里的平台名与明细里的渠道名不一致时，在此归一（与 CH_MERGE 保持同一张口径）
CH_ALIAS = {
    "招商": "闪购特渠",
    "快乐猴": "快乐猴超市",
}

# 目标配置里的负责人占位符，视作「未指定负责人」
OWNER_BLANK = {"/", "-", "—", "无", "不限"}


def _norm_ch(v: str) -> str:
    v = clean_text(v)
    return CH_ALIAS.get(v, v)


def _merge_ch(v: str) -> str:
    return CH_MERGE.get(v, v)


def _norm_owner(v: str) -> str:
    v = clean_text(v)
    return "" if v in OWNER_BLANK else v


def load_targets() -> dict:
    """读取 config/targets.csv -> {"monthly": {ym: [[渠道,负责人,目标], ...]},
                                    "annual": [[渠道,负责人,年份,年度目标], ...]}

    列：月份, 渠道, 负责人, 月度目标, 年度目标
    - 负责人可留空（渠道级目标）
    - 年度目标留空时按月度目标 ×12 推算
    """
    import csv as _csv

    path = CONFIG_DIR / "targets.csv"
    out: dict = {"monthly": {}, "annual": []}
    if not path.exists():
        return out
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in _csv.DictReader(f):
                ym_raw = clean_text(row.get("月份") or row.get("年月") or "")
                ch = _norm_ch(row.get("渠道") or "")
                ow = _norm_owner(row.get("负责人") or row.get("责任人") or "")
                raw_m = row.get("月度目标") or row.get("目标销售额") or row.get("目标") or ""
                raw_a = row.get("年度目标") or ""
                val = to_num(raw_m)
                aval = to_num(raw_a)
                has_m = clean_text(raw_m) != ""
                has_a = clean_text(raw_a) != ""
                if not ch and not ow:
                    continue
                m = re.match(r"(\d{4})\s*-\s*(\d{1,2})", ym_raw)
                if not m:
                    continue
                year = f"{int(m.group(1)):04d}"
                key = f"{year}-{int(m.group(2)):02d}"
                if has_m:
                    out["monthly"].setdefault(key, []).append([ch, ow, val])
                annual = aval if has_a else (val * 12 if has_m else 0)
                if (has_m or has_a) and not any(
                        a[0] == ch and a[1] == ow and a[2] == year for a in out["annual"]):
                    out["annual"].append([ch, ow, year, annual])
    except Exception as e:  # noqa: BLE001
        log(f"读取目标配置失败：{e}")
    return out


def freshness_suspect(cutoff: date, max_d, stat: dict, prev_meta: dict):
    """（已停用，保留仅作历史参考）旧的「内容指纹未变 + 文档被编辑过」启发式判断。

    2026-11-20 起改由 enforce_content_freshness() 用「内容里的最大销售日期」直接判定，
    并在不达标时复制新文档强制重导，比这个启发式可靠（它无法处理「新 jobId + 旧内容」）。
    """
    return None


def emit_status(state: str, verdict: str, summary: str, **extra) -> None:
    """写出本次同步结论 logs/last_update.json（工作流随后写到 gh-pages 根，页面直接读）。

    2026-12-19：此前门禁拦下后页面只显示「第 9 步卡住 + 更新未完成」，看不出真实原因
    （当天是钉钉导出停在 12-18 21:54 旧物化，导出里 12-18 只有小象超市 3 行）。
    """
    data = {
        "at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "run_id": os.environ.get("GITHUB_RUN_ID") or "",
        "event": os.environ.get("GITHUB_EVENT_NAME") or "",
        "state": state, "verdict": verdict or "", "summary": summary or "",
    }
    for k, v in extra.items():
        if v is not None:
            data[k] = v
    try:
        (LOG_DIR / "last_update.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log(f"写 last_update.json 失败：{e}")


def _cst_hm(v) -> str:
    """把 sync 记录的时间串格式化成 mm-dd HH:MM（全链路统一北京时间）。"""
    t = _parse_ts(v)
    if not t:
        return "—"
    return t.strftime("%m-%d %H:%M")


def _blocked_summary(db_chk: dict, partial: dict, db_status: dict) -> str:
    """把门禁拒绝原因翻成一句人话（页面直接显示）。"""
    cut = str(db_chk.get("cutoff") or "")
    p = partial or {}
    lcd = p.get("last_complete_date") or db_chk.get("max_date") or "上一完整日"
    if p:
        ch_txt = "、".join(f"{c['ch']} {c['sales']:,.0f} 元"
                           for c in (p.get("channels") or [])[:4])
        head = (f"源表 {p.get('date')} 只录到 {p.get('rows')} 行"
                + (f"（{ch_txt}）" if ch_txt else ""))
        if p.get("missing_channels"):
            head += f"，缺主力渠道 {'、'.join(p['missing_channels'])}"
        if db_chk.get("source_incomplete"):
            snap_hm = str(db_status.get("snapshot_time") or "")[11:16]
            head += (f"。已用钉钉实时重导核对（最新快照 {snap_hm or '刚刚'}）："
                     f"「销售数据明细」和「日销售」汇总里 {p.get('date')} 目前仍只有这些，"
                     f"可能是钉钉导出/物化尚未刷新到最新，或源表当天其余渠道还没录完")
            return (head + f"。看板保持截至 {lcd}（上一完整日），不会发布半截数据；"
                    f"待源表补录/钉钉刷新后，再点「检查更新」或等自动任务即可更新")
        if db_chk.get("export_stuck"):
            head += (f"。源表在 {_cst_hm(db_status.get('doc_modify_time'))} 已保存新版本，"
                     f"但钉钉导出成品一直停在 {_cst_hm(db_chk.get('artifact_time'))}，"
                     f"强制重导 {db_chk.get('refreshed') or 0} 次内容都不变（钉钉导出卡在旧物化）")
        else:
            head += "，当天数据还没录全"
        return (head + f"。看板保持截至 {lcd}（上一完整日），不会发布半截数据；"
                f"钉钉导出/源表补齐后，下一次点击或自动运行即可更新")
    verdict = db_chk.get("verdict") or ""
    md = db_chk.get("max_date") or "—"
    gaps = db_chk.get("missing_days") or []
    if db_chk.get("source_incomplete") or db_chk.get("export_stuck"):
        snap_hm = str(db_status.get("snapshot_time") or "")[11:16]
        why = (f"源表本月缺 {'、'.join(map(str, gaps))} 日整天记录" if gaps
               else f"源表最新只到 {md}，尚未录入/刷新到截止日 {cut}")
        return (f"{why}（已实时重导核对，最新快照 {snap_hm or '刚刚'}）。"
                f"看板保持截至 {md}，不会发布未录全的数据；"
                f"待源表补录或钉钉刷新后，再点「检查更新」或等自动任务即可")
    return (f"源表内容暂未达到截止日：最新销售日 {md}，截止日 {cut}"
            f"（已强制重导 {db_chk.get('refreshed') or 0} 次）。"
            f"看板保持上一版，稍后会自动重试")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-download", action="store_true")
    ap.add_argument("--cutoff", default=None, metavar="YYYY-MM-DD",
                    help="数据截止日（含），默认＝运行日的前一天")
    ap.add_argument("--allow-stale-export", action="store_true",
                    help="允许使用过期的导出快照（默认拒绝，避免拿历史缓存当最新数据）")
    ap.add_argument("--force-copy-export", action="store_true",
                    help="无条件先复制文档再导出，彻底绕开导出缓存（最保险，多花 1-2 分钟）")
    ap.add_argument("--allow-partial-day", action="store_true",
                    help="允许在「最后一天没抓全」时仍然构建（默认拒绝：宁可不出板，也不发历史快照）")
    args = ap.parse_args()

    log("=" * 62)
    log("开始同步销售数据")

    statuses = []
    if args.no_download:
        for src in SOURCES:
            p = DATA_DIR / src["file"]
            statuses.append({"key": src["key"], "name": src["name"], "ok": p.exists(),
                             "file": str(p), "size": p.stat().st_size if p.exists() else 0})
    else:
        for src in SOURCES:
            try:
                statuses.append(fetch_source(src))
            except Exception as e:  # noqa: BLE001
                log(f"[{src['key']}] 异常: {e}")
                statuses.append({"key": src["key"], "name": src["name"], "ok": False, "error": str(e)})

    # 【硬门禁】导出快照过期 → 拒绝用它构建看板，避免把历史缓存当最新数据发出去
    stale_srcs = [s for s in statuses if s.get("stale_export")]
    if stale_srcs and not args.allow_stale_export:
        for s in stale_srcs:
            log(f"[{s['key']}] 导出快照过期：{s.get('snapshot_issue')}")
        log("已中止同步：导出拿到的是历史缓存快照，不构建、不发布，线上保留上一版。")
        log("原因：钉钉 sheet export 会复用同一文档已完成的导出任务（实测约 40 分钟），"
            "文档改动不会使其失效。")
        log("处理：等 15–45 分钟让缓存过期后重跑；确需强制使用当前快照可加 --allow-stale-export。")
        _s0 = stale_srcs[0]
        emit_status("blocked", "stale_export",
                    f"导出快照过期：{_s0.get('snapshot_issue') or '快照早于文档最后编辑'}；"
                    "看板保持上一版，稍后会自动重试",
                    doc_last_edit=_s0.get("doc_modify_time"),
                    artifact_time=_s0.get("artifact_time"))
        return 6

    def load_state():
        loaded = []
        per_source = {}
        missing: list[str] = []
        for src in SOURCES:
            if not (DATA_DIR / src["file"]).exists():
                log(f"[{src['key']}] 无本地文件，跳过")
                missing.append(src["name"])
                continue
            try:
                rows, st = load_source(src)
                loaded.append((src, rows))
                per_source[src["key"]] = {**st, "name": src["name"]}
                log(f"[{src['key']}] 读取 {st['rows']} 行（跳过 {st['skipped']}"
                    + (f"，渠道回填 {st['ch_filled']} 行" if st.get("ch_filled") else "")
                    + ("" if st.get("has_prov", True) else "，⚠ 表头无「省份」列")
                    + "）")
            except Exception as e:  # noqa: BLE001
                log(f"[{src['key']}] 读取失败: {e}")
                per_source[src["key"]] = {"rows": 0, "name": src["name"], "error": str(e)}
                missing.append(src["name"])

        if missing:
            # 2026-11-26 事故：dbws 环境缺 PATH 导致主库下载失败，脚本却拿 2025 明细
            # 继续合成，写出「20,811 行 / 只到 2025-12」的残缺数据集并覆盖 dataset.json。
            # 两个源缺一不可（2025 明细补的是 2025 年按周记账的渠道），缺了就绝不构建。
            log(f"【中止】必需源表不可用：{'、'.join(missing)}")
            log("缺源表只能合成残缺数据集（会丢掉整年数据），不构建、不发布，线上保留上一版。")
            return None

        if not loaded:
            return None
        cutoff = resolve_cutoff(args.cutoff)
        # 抓取后先自报「每天多少行、截止日哪些渠道、日期列有没有解析失败」，
        # 门禁拦下时不必再猜是源表没录还是解析错位。
        for src, rows in loaded:
            log_day_diag(src["key"], rows, per_source.get(src["key"]) or {}, cutoff)

        # 【内容门禁】以导出内容的「最大销售日期」为地面真值：没到截止日就复制新文档重导。
        # 这是唯一能同时防住「jobId 复用」和「新 jobId + 旧内容」两种缓存陷阱的判据。
        checks: dict = {}
        if not args.no_download:
            loaded, checks = enforce_content_freshness(
                loaded, statuses, cutoff, force_copy=args.force_copy_export)
            for k, c in checks.items():
                log(f"[{k}] 内容门禁 {c['verdict']}：最新销售日 {c['max_date'] or '—'} / "
                    f"截止日 {c['cutoff']} / {c['rows']:,} 行 / 强制刷新 {c['refreshed']} 次")
        else:
            log("--no-download：跳过内容门禁（使用本地副本）")

        loaded2, fut_info, max_d = drop_after_cutoff(loaded, cutoff)
        n_drop = sum(v["dropped"] for v in fut_info.values())
        s_drop = sum(v["dropped_sales"] for v in fut_info.values())
        log(f"数据截止日 {cutoff}（默认＝运行日的前一天）；"
            f"剔除源表中晚于该日的记录 {n_drop:,} 行 / {s_drop:,.2f} 元；"
            f"保留数据最大日期 {max_d or '—'}")
        merged, minfo = merge_by_priority(loaded2)
        log(f"合并后 {len(merged)} 行（同月去重丢弃 {minfo['dropped']}）")
        return {"loaded": loaded2, "per_source": per_source, "cutoff": cutoff,
                "fut_info": fut_info, "n_drop": n_drop, "s_drop": s_drop,
                "max_d": max_d, "merged": merged, "minfo": minfo, "checks": checks}

    state = load_state()
    if state is None:
        log("没有任何可用数据源，终止")
        return 2
    if not state["merged"]:
        log("合并结果为空，终止")
        return 3

    # 【死命令·硬门禁】导出内容不可信 = 旧物化快照 → 不构建、不发布、不 bump 版本。
    # 2026-11-25：11-24 只 7 行（缺多多买菜 400+ 行），运营 09:14 已录入，
    # 而旧门禁只看「最大销售日到没到截止日」，判 fresh 后照常发布 → 线上长期是旧照。
    # 2026-12-04：channel_frozen（成品 12-03 22:30、源表 12-04 08:58 仍有编辑）
    # 只被写成 content_watch.suspect 警告，sync 仍返回 0 → 云端照常 build + bump 版本，
    # 页面时间戳变新而数据停在 12-02。所有 suspect verdict 必须一并阻断。
    BAD_FRESH_VERDICTS = {
        "partial_day_unresolved", "channel_frozen", "refresh_failed",
        "refresh_read_failed", "refresh_empty", "lag_unverified",
        "source_lag_partial", "missing_days_unresolved",
    }
    bad_fresh = [(k, c) for k, c in (state.get("checks") or {}).items()
                 if c.get("verdict") in BAD_FRESH_VERDICTS]
    if bad_fresh and not args.allow_partial_day:
        for k, c in bad_fresh:
            v = c.get("verdict")
            if v == "partial_day_unresolved":
                pd = c.get("partial_day") or {}
                log(f"[{k}] 【拒绝发布】最后一天没抓全：{pd.get('reason', '')}")
            else:
                log(f"[{k}] 【拒绝发布】导出内容不可信（{v}）：最新销售日 "
                    f"{c.get('max_date') or '—'}，截止日 {c.get('cutoff')}，"
                    f"强制刷新 {c.get('refreshed')} 次")
        # 2026-12-08 事故：439 行 12-07 数据被写进源表，但「销售日期」只填了日号，
        # 解析器全部按 1 号计入 → 12-07 只剩 2 行 → 门禁永久拒发，点按钮永远卡住。
        # 把「日期解析失败行数」直接写在拒绝理由里，下次一眼看出不是源表没录。
        fb = sum(int((v or {}).get("day_fallback") or 0) for v in state["per_source"].values())
        if fb:
            log(f"⚠ 另有 {fb:,} 行「销售日期」解析不出日号（已按 1 号计入）："
                "这些行很可能就是缺的那一天的数据，请检查源表日期列的写法"
                "（可写 2026-12-07 / 12-07 / 7 日 / 7）")
        db_c = (state.get("checks") or {}).get("database") or {}
        if db_c.get("source_incomplete"):
            log("已中止：已实时重导核对最新快照，钉钉当前可导出内容仍不完整"
                "（源表未录全或钉钉物化尚未刷新）；版本号保持不变，页面不会误报「数据已更新」。")
            log("处理：待源表补录/钉钉刷新后再点「检查更新」或等自动任务；"
                "确认要强行使用当前快照可加 --allow-partial-day。")
        elif db_c.get("export_stuck"):
            log("已中止：源表已保存新版本但钉钉导出仍停在旧物化，绝不拿历史快照出板；"
                "版本号保持不变，页面不会误报「数据已更新」。")
            log("处理：等钉钉导出物化刷新后重跑；确认要强行使用当前快照可加 --allow-partial-day。")
        else:
            log("已中止：导出内容不可信，绝不拿历史快照出板；"
                "版本号保持不变，页面不会误报「数据已更新」。")
            log("处理：等钉钉导出缓存刷新后重跑；"
                "确认要强行使用当前快照可加 --allow-partial-day。")
        db_s = next((x for x in statuses if x.get("key") == "database"), {})
        _part = db_c.get("partial_day") or {}
        emit_status("blocked", db_c.get("verdict") or "blocked",
                    _blocked_summary(db_c, _part, db_s),
                    cutoff=str(db_c.get("cutoff") or ""),
                    max_date=db_c.get("max_date"),
                    doc_last_edit=db_c.get("doc_last_edit") or db_s.get("doc_modify_time"),
                    artifact_time=db_c.get("artifact_time") or db_s.get("artifact_time"),
                    refreshed=db_c.get("refreshed"),
                    export_stuck=bool(db_c.get("export_stuck")),
                    source_incomplete=bool(db_c.get("source_incomplete")),
                    snapshot_time=db_s.get("snapshot_time"),
                    partial_day=_part or None,
                    last_complete_date=_part.get("last_complete_date"),
                    missing_days=db_c.get("missing_days") or None)
        return 6

    # 【内容新鲜度留痕】判定已在 load_state() 的内容门禁里完成（复制新文档强制重导），
    # 这里只把结论映射成看板要的 content_watch 字段。
    prev_meta = {}
    try:
        prev_meta = (json.loads((DATA_DIR / "dataset.json").read_text(encoding="utf-8"))
                     .get("meta") or {})
    except Exception:  # noqa: BLE001
        prev_meta = {}
    db_status = next((s for s in statuses if s.get("key") == "database"), {})
    db_chk = (state.get("checks") or {}).get("database") or {}
    content_watch = {
        "suspect": False, "attempts": int(db_chk.get("refreshed") or 0), "reason": None,
        "prev_max_date": (prev_meta.get("cutoff") or {}).get("max_date"),
        "content_unchanged": bool(db_status.get("content_unchanged")),
        "verdict": db_chk.get("verdict"),
        "content_max_date": db_chk.get("max_date"),
        "export_form": db_status.get("export_form"),
        "artifact_time": db_status.get("artifact_time"),
        "artifact_age_min": db_status.get("artifact_age_min"),
        "doc_last_edit": db_status.get("doc_modify_time"),
        "channel_regression": db_chk.get("channel_regression"),
    }
    # 只有「刷了还是拿不到 / 刷新失败」才算可疑；两份独立快照一致说明源表确实没录，不算抓取问题。
    # channel_regression_warn 单独处理：它只是某渠道较上月同期骤降的业务告警（如淘宝农场源表
    # 11-15 起未录），内容已到截止日且完整；若置 suspect=True，build_dashboard 会挂出
    # 「本次抓取可能未取到源表最新数据 / 本页可能缺少最近一两天」的假警报。
    if db_chk.get("verdict") in ("lag_unverified", "refresh_failed", "refresh_read_failed",
                                 "refresh_empty", "source_lag_partial", "channel_frozen",
                                 "partial_day_unresolved", "missing_days_unresolved"):
        content_watch["suspect"] = True
        content_watch["partial_day"] = db_chk.get("partial_day")
        # 2026-12-14：内容明明已经到截止日（12-13），这里却照模板写「未达截止日」，
        # 日志自相矛盾。按实际到没到分开说，只有真的落后才提「未达」。
        _md, _cut = db_chk.get("max_date"), db_chk.get("cutoff")
        _head = (f"导出内容最新销售日 {_md or '—'}，已到截止日 {_cut}"
                 if _md and _cut and str(_md) >= str(_cut) else
                 f"导出内容最新销售日 {_md or '—'}，未达截止日 {_cut}")
        content_watch["reason"] = (
            f"{_head}；已复制新文档强制重导 {db_chk.get('refreshed')} 次，"
            f"结论 {db_chk.get('verdict')}"
            + (f"；导出成品时间 {content_watch.get('artifact_time')}"
               f"（{content_watch.get('artifact_age_min')} 分钟前），疑似导出通道卡在旧物化状态"
               if db_chk.get("verdict") == "channel_frozen" else ""))
        log(f"⚠ [database] 内容门禁未通过：{content_watch['reason']}")
    elif db_chk.get("verdict") == "channel_regression_warn":
        _reg_r = ((db_chk.get("channel_regression") or {}).get("reason") or "")
        log(f"[database] 内容门禁：渠道级断崖告警（{_reg_r}）；内容已到截止日且完整，"
            "仅告警留痕、照常出板（不置 suspect）")
    elif db_chk.get("verdict") == "missing_days_unresolved":
        content_watch["missing_days"] = db_chk.get("internal_gaps") or db_chk.get("missing_days")
        log(f"[database] 内容门禁：本月中间缺整天记录 {content_watch['missing_days']}，"
            f"拒绝出板（等源表补录/物化刷新）")
    elif db_chk.get("verdict") == "source_lag_confirmed":
        log(f"[database] 内容门禁：源表尚未录入 {db_chk.get('cutoff')}"
            f"（最新完整销售日 {db_chk.get('max_date')}；导出成品 "
            f"{content_watch.get('artifact_time') or '—'} 已包含最新改动 → 非导出通道问题）；"
            f"按最新可用日出板，页面会标注滞后天数")
    elif db_chk.get("verdict") == "day_gap_confirmed":
        content_watch["missing_days"] = db_chk.get("missing_days")
        log(f"[database] 内容门禁：本月仍有整天缺记录 {db_chk.get('missing_days')}，"
            f"两份独立快照一致，判定源表本身未录入（非缓存问题）")

    loaded = state["loaded"]
    per_source = state["per_source"]
    cutoff = state["cutoff"]
    fut_info = state["fut_info"]
    n_drop = state["n_drop"]
    s_drop = state["s_drop"]
    max_d = state["max_d"]
    merged = state["merged"]
    minfo = state["minfo"]

    agg = aggregate(merged)
    cut = build_cut(merged, agg["dims"], agg["index"])
    years = sorted({ym[:4] for ym in agg["dims"]["ym"]})
    targets = load_targets()
    total_sales = sum(r[I_SALES] for r in agg["rows"])
    total_vol = sum(r[I_VOL] for r in agg["rows"])
    months = agg["dims"]["ym"]
    log(f"聚合 {len(agg['rows'])} 条 / 覆盖 {months[0]}~{months[-1]} / 销售额 {total_sales:,.2f}")

    # —— 关键列完整性（2026-12-05 事故）——
    # 某次云端导出缺「省份」列，100% 的行落进「未标注」，页面照常出，
    # 但省份/区域结论全错（「增量由 未标注 拉动」这种话被当成事实发出去）。
    # 统计当期三列的兜底占比：超阈值就置标记，页面挂红条，并写 warning。
    cur_ym = months[-1]
    dims_ = agg["dims"]

    def _blank_share(pos, dim, label):
        tot = 0.0
        bad = 0.0
        for r in agg["rows"]:
            if dims_["ym"][r[0]] != cur_ym:
                continue
            tot += r[I_SALES]
            if dims_[dim][r[pos]] == label:
                bad += r[I_SALES]
        return (bad / tot) if tot else 0.0

    sh_prov = _blank_share(3, "prov", "未标注")
    sh_owner = _blank_share(2, "owner", "未分配")
    sh_ch = _blank_share(1, "ch", "未知渠道")
    log(f"[列检查] {cur_ym} 省份未标注 {sh_prov*100:.1f}% / 责任人未分配 {sh_owner*100:.1f}%"
        f" / 渠道未知 {sh_ch*100:.1f}%")
    # 当月渠道覆盖：只有两三个渠道有数＝本月还没录全（不是渠道停供）。
    # 这个标记决定文案说「停供」还是「本期无数据」——2026-12-05 顾沁源事件就是
    # 把「12 月小象超市还没录」写成了「停供 / 已移交」。
    def _ch_cnt(ym):
        return len({dims_["ch"][r[1]] for r in agg["rows"] if dims_["ym"][r[0]] == ym})

    ch_cur = _ch_cnt(cur_ym)
    ch_prev = _ch_cnt(months[-2]) if len(months) > 1 else ch_cur
    month_partial = ch_cur < max(2, ch_prev * 0.6)
    log(f"[列检查] {cur_ym} 渠道覆盖 {ch_cur} 个（上月 {ch_prev} 个）"
        + ("，本月尚未录全，渠道归因按「本期无数据」表述" if month_partial else ""))
    prov_missing = sh_prov > 0.15
    # 表头缺失但靠位置兜底成功时 prov_missing 会是 0，静默无痕；
    # 这里单独留痕，页面挂黄色提示条并在发布后开 Issue，提醒尽快修源表表头。
    prov_fallback = any(bool((v or {}).get("prov_fallback")) for v in per_source.values())
    if prov_fallback and not prov_missing:
        log("[列检查] ⚠ 源表「省份」表头为空，已按列位置兜底；数据本身可用，但结构变化会导致静默错位")
    if prov_missing:
        log(f"[列检查] ⚠ 省份列空值占 {sh_prov*100:.1f}%（>15%）：源表「省份」列疑似缺失或被清空，"
            "省份/区域结论不可用，页面会挂红色提示条")

    # 数据内容版本：只哈希「会影响页面数字」的语义字段，不含任何时间戳。
    # 发布去重与页面「数据变更」标识都用它，重跑但数据没变时版本号不变。
    data_ver = hashlib.sha256(json.dumps({
        "rows": agg["rows"],
        "dims": agg["dims"],
        "cut": ({k: cut.get(k) for k in ("ym", "ly", "day", "daysInMonth", "mode",
                                        "prev", "prevDay", "prevDaysInMonth")}
                if cut else None),
        "targets": targets,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:10]
    log(f"[数据版本] {data_ver}")
    if cut:
        log(f"同期日口径：{cut['ym']} 截止 {cut['day']} 日；同比对比 {cut['ly']} "
            f"（mode={cut['mode']}，去年该月有 {cut['lyDays']} 天记录）")
        log("环比按日对齐：已为前 "
            f"{len(cut.get('prevCuts') or {})} 个月备好 1–{cut['day']} 日截断数据"
            f"（单月环比＝{cut['prev']}，mode={cut['prevMode']}）")

    dataset = {
        "meta": {
            # 统一北京时间：Actions 跑在 UTC，若用它，「更新于」会比实际早 8 小时，
            # 早上打开会以为昨晚 22 点才更新过一次
            "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
            "sources": statuses,
            "source_freshness": [
                {
                    "key": s.get("key"),
                    "snapshot_time": s.get("snapshot_time"),
                    "doc_modify_time": s.get("doc_modify_time"),
                    "stale_snapshot": bool(s.get("stale_export")),
                    "issue": s.get("snapshot_issue"),
                }
                for s in statuses
            ],
            "per_source": per_source,
            "content_watch": content_watch,
            "month_owner": minfo["month_owner"],
            "rows_raw": len(merged),
            "data_ver": data_ver,
            "columns": {
                "cur_ym": cur_ym,
                "prov_blank_share": round(sh_prov, 4),
                "owner_blank_share": round(sh_owner, 4),
                "ch_blank_share": round(sh_ch, 4),
                "prov_missing": prov_missing,
                "prov_fallback": prov_fallback,
                "ch_cur": ch_cur,
                "ch_prev": ch_prev,
                "month_partial": month_partial,
            },
            "rows_agg": len(agg["rows"]),
            "years": years,
            "months": months,
            "total_sales": round(total_sales, 2),
            "total_vol": round(total_vol, 2),
            "cutoff": {
                "date": cutoff.isoformat(),
                "policy": "运行日 - 1 天（只统计到昨天）",
                "max_date": max_d.isoformat() if max_d else None,
                "lag_days": ((cutoff - max_d).days if max_d else None),
                "dropped_rows": n_drop,
                "dropped_sales": round(s_drop, 2),
                "per_source": fut_info,
            },
            "cut": ({k: cut[k] for k in ("ym", "ly", "day", "daysInMonth", "mode", "lyDays", "lyCovered",
                                         "prev", "prevMode", "prevDay", "prevDaysInMonth",
                                         "prevDays", "prevCovered")}
                    if cut else None),
        },
        "dims": agg["dims"],
        "rows": agg["rows"],
        "cut": cut,
        "targets": targets,
    }
    out = DATA_DIR / "dataset.json"
    out.write_text(json.dumps(dataset, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"写出 {out} ({out.stat().st_size/1024:.0f} KB)")

    import csv as _csv
    csv_path = DATA_DIR / "清洗后明细.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = _csv.writer(f)
        w.writerow(["年月", "渠道", "负责人", "省份", "品类", "品项", "区域", "销售额", "销量"])
        d = agg["dims"]
        for r in agg["rows"]:
            w.writerow([d["ym"][r[0]], d["ch"][r[1]], d["owner"][r[2]],
                        d["prov"][r[3]], d["cat"][r[4]], d["item"][r[5]],
                        d["rg"][r[6]], r[I_SALES], r[I_VOL]])
    log(f"写出 {csv_path}")
    db_c_end = (state.get("checks") or {}).get("database") or {}
    _d_ym = agg["dims"]["ym"]
    _m_sales = sum(r[I_SALES] for r in agg["rows"] if _d_ym[r[0]] == cur_ym)
    _lag_note = ""
    if max_d and max_d < cutoff:
        _lag_note = (f"；{cutoff.isoformat()} 源表尚未录入/刷新（滞后 {(cutoff - max_d).days} 天），"
                     f"后续自动重试补齐")
    emit_status("ok", db_c_end.get("verdict") or "fresh",
                f"数据已更新至 {max_d.isoformat() if max_d else '—'}"
                f"（{int(cur_ym[5:7])}月销售额 {_m_sales/1e4:,.1f} 万元，"
                f"源表合并明细 {len(merged):,} 行{_lag_note}）",
                cutoff=cutoff.isoformat(),
                max_date=max_d.isoformat() if max_d else None,
                doc_last_edit=db_c_end.get("doc_last_edit") or db_status.get("doc_modify_time"),
                artifact_time=db_c_end.get("artifact_time") or db_status.get("artifact_time"),
                data_ver=data_ver, rows_raw=len(merged), total_sales=round(total_sales, 2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        log("同步失败:\n" + traceback.format_exc())
        emit_status("error", "exception",
                    "同步脚本异常：" + traceback.format_exc().strip().splitlines()[-1][:200])
        sys.exit(1)
        sys.exit(1)
