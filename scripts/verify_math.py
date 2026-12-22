#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""看板数据口径体检：把所有「加起来必须相等」的关系逐条算一遍。

设计原则：**只信恒等式，不信实现**。
  1. 源数据层：行数/年份/月度合计/目标表自洽；
  2. 口径层：同一笔钱从渠道、省份、品类、品项、责任人五个方向加总必须相等；
     同比增减从省份、品项两个方向加总必须等于头部同比；
  3. 页面层：把 HTML 里真实渲染出来的数字抓回来验算（含 03/05 矩阵的行列平）。

任何一条不成立就打印 FAIL 并退出码 1。报告写到 logs/math_audit.txt。

用法：
  python scripts/verify_math.py            # 全量
  python scripts/verify_math.py --quick    # 只验主流筛选组合
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_dashboard as B  # noqa: E402

OUT = ROOT / "logs" / "math_audit.txt"
_YEAR = "2026"
# 金额单位：元。渲染层四舍五入到 0.1 万，页面校验用 ROUND_TOL；口径层必须严格相等。
TOL = 0.51
ROUND_TOL = 1200.0

lines: list[str] = []
fails: list[str] = []


def say(msg: str = "") -> None:
    lines.append(msg)
    print(msg)


def chk(ok: bool, name: str, detail: str = "") -> bool:
    if ok:
        say(f"  PASS  {name}" + (f"  {detail}" if detail else ""))
    else:
        say(f"  FAIL  {name}  {detail}")
        fails.append(f"{name} {detail}")
    return ok


def near(a: float | None, b: float | None, tol: float = TOL) -> bool:
    if a is None or b is None:
        return a is b
    return abs(float(a) - float(b)) <= tol


def wan(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v / 1e4:,.1f}万"


# ------------------------------------------------------------------ 1 源数据
def section_source(ds: dict) -> None:
    rows = ds["_rows"]
    say("=" * 78)
    say("1 源数据层")
    say("=" * 78)
    say(f"明细（已按 月×渠道×责任人×省×品类×品项 汇总）行数：{len(rows):,}；"
        f"原始编码行 {len(ds['rows']):,}")

    by_year: dict[str, float] = {}
    by_month: dict[str, float] = {}
    neg = zero = 0
    for r in rows:
        by_year[r["ym"][:4]] = by_year.get(r["ym"][:4], 0.0) + r["s"]
        by_month[r["ym"]] = by_month.get(r["ym"], 0.0) + r["s"]
        if r["s"] < 0:
            neg += 1
        elif r["s"] == 0:
            zero += 1
    for y in sorted(by_year):
        months = sorted(m for m in by_month if m.startswith(y))
        say(f"  {y} 年合计 {wan(by_year[y])}，{len(months)} 个月"
            f"（{months[0]} … {months[-1]}）")
    say(f"  负销售额行 {neg} 行（退货，正常）；0 元行 {zero} 行")

    cur_months = sorted((m, v) for m, v in by_month.items() if m.startswith(_YEAR + "-"))
    say("  本年逐月：" + "  ".join(f"{m[5:]}月 {v / 1e4:.1f}" for m, v in cur_months))

    # 截止日必须落在最后一个月内，且数据集里不应该有超过截止月的月份
    cut = ds["_cut"]
    last_ym = cur_months[-1][0]
    chk(last_ym <= cut.get("ym", "9999-12"),
        "数据未超过截止月", f"最后月 {last_ym} / 截止 {cut.get('ym')}")
    chk(cut.get("day", 0) > 0, "截止日已写入 meta",
        f"{cut.get('ym')} 第 {cut.get('day')} 天，去年同期口径 {cut.get('ly')} ({cut.get('mode')})")

    # 目标表自洽：12 个月目标之和应等于年度目标
    tg = ds["targets"]
    annual = sum(r[3] for r in tg.get("annual") or [] if r[2] == _YEAR)
    monthly = sum(v for k, arr in (tg.get("monthly") or {}).items()
                  if k.startswith(_YEAR + "-") for _c, _o, v in arr)
    chk(near(annual, monthly, 1.0), "年度目标 = 12 个月目标之和",
        f"年度 {wan(annual)} / 月度合计 {wan(monthly)}")

    # 口径回归：非连续月份不能把「跨度整段」当上一期；历史年份的 12 月不能被今年的截止日判成进行中
    chk(B.prev_window([3, 7]) == [(0, 2), (0, 6)],
        "非连续月份环比窗口逐月回看", str(B.prev_window([3, 7])))
    chk(B.prev_window([9, 10]) == [(0, 7), (0, 8)],
        "连续月份环比窗口整体前移", str(B.prev_window([9, 10])))
    chk(B.prev_window([10, 12]) == [(0, 9), (0, 11)],
        "隔月勾选环比窗口", str(B.prev_window([10, 12])))
    _py = str(int(_YEAR) - 1)
    if any(r["ym"].startswith(_py + "-") for r in ds["_rows"]):
        _kp = B.compute_kpi(ds["_rows"], ds["targets"], _py, [max(
            int(ym[5:7]) for ym in ds["dims"]["ym"] if ym.startswith(_py + "-"))],
            None, None, ly_rows=ds["_ly_rows"], cut=ds["_cut"])
        chk(_kp.get("partial") is None, "历史年份最新月不按今年截止日判进行中",
            f"partial={(_kp.get('partial') or {}).get('m')}")
        _a25 = B.attr_data(ds["_rows"], ds["_ly_rows"], _py, [12], None, None, None,
                           basis="yoy", pm_rows=B.pm_rows_for(ds["_rows"], ds["_cut"], [12]),
                           cut=ds["_cut"])
        chk(_a25.get("hasBase") is False and not _a25.get("prov"),
            "缺上年基数时不做假同比归因", f"hasBase={_a25.get('hasBase')}")
    latest_m = int(cur_months[-1][0][5:7]) if cur_months else 12
    if latest_m == 12:
        _full = list(range(1, latest_m + 1))
        _kf = B.compute_kpi(ds["_rows"], ds["targets"], _YEAR, _full, None, None,
                            ly_rows=ds["_ly_rows"], cut=ds["_cut"],
                            pm_rows=B.pm_rows_for(ds["_rows"], ds["_cut"], _full))
        if _kf.get("momRate") is not None and _kf.get("yoyRate") is not None:
            chk(near(_kf["momRate"], _kf["yoyRate"], 1e-9),
                "全年窗口环比按同期日对齐（应等于同比）",
                f"mom={_kf['momRate']:.4%} yoy={_kf['yoyRate']:.4%}")

    # 2026 可比口径：只剔除 2025 年及以前停售的渠道；本年才停售的京东拼拼/知花知果保留在可比口径
    if _YEAR == "2026" and latest_m:
        _km = list(range(1, latest_m + 1))
        _kex = B.compute_kpi(ds["_rows"], ds["targets"], _YEAR, _km, None, None,
                             ly_rows=ds["_ly_rows"], cut=ds["_cut"],
                             pm_rows=B.pm_rows_for(ds["_rows"], ds["_cut"], _km))
        _ex = _kex.get("ex") or {}
        chk(set(_ex.get("channels") or []) == {"美团优选", "淘宝买菜"},
            "2026 可比口径只剔除 2025 年及以前停售渠道",
            "剔除 " + "、".join(_ex.get("channels") or []))
        chk({"京东拼拼", "知花知果"} <= set(_ex.get("kept") or []),
            "本年才停售渠道保留在可比口径（计入同比）",
            "保留 " + "、".join(_ex.get("kept") or []))
        _ly_win = B.month_map(B.filter_rows(ds["_ly_rows"], str(int(_YEAR) - 1), None, None))
        _all_last = sum(_ly_win.get(B.month_key(int(_YEAR) - 1, k), 0.0) for k in _km)
        _closed_last = 0.0
        for _c in (_ex.get("channels") or []):
            _mc = B.month_map(B.filter_rows(ds["_ly_rows"], str(int(_YEAR) - 1), [_c], None))
            _closed_last += sum(_mc.get(B.month_key(int(_YEAR) - 1, k), 0.0) for k in _km)
        chk(near(_ex.get("accLast") or 0.0, _all_last - _closed_last),
            "可比口径同期 = 全量同期 − 剔除渠道同期",
            f"{wan(_ex.get('accLast'))} vs {wan(_all_last - _closed_last)}")

    # (渠道, 省份) → 责任人：多人共用时要靠占比拆分同期，这里列清楚
    scope_multi = 0
    for _k, slot in B._LY_SCOPE.items():
        if len(slot) > 1:
            scope_multi += 1
    say(f"  当期 (渠道×省份) 组合 {len(B._LY_SCOPE)} 个，其中多人共用 {scope_multi} 个"
        f"（同期按当期占比拆行）")


# ------------------------------------------------------------------ 2 口径层
def group(rows, year: str, months: set[int], key: str, chs, ows, provs) -> dict:
    """完全独立的按维度分组求和：不经过 build_dashboard 的任何聚合函数。"""
    out: dict[str, float] = {}
    for r in rows:
        if not r["ym"].startswith(year + "-"):
            continue
        if int(r["ym"][5:7]) not in months:
            continue
        if chs and r["ch"] not in chs:
            continue
        if ows and r["ow"] not in ows:
            continue
        if provs and r.get("pv") not in provs:
            continue
        out[r[key]] = out.get(r[key], 0.0) + r["s"]
    return out


def section_logic(ds: dict, combos: list[dict]) -> None:
    rows, ly, cut, tg = ds["_rows"], ds["_ly_rows"], ds["_cut"], ds["targets"]
    say("")
    say("=" * 78)
    say("2 口径层（逐维度分组独立重算，必须与看板取数逐项相等）")
    say("=" * 78)

    for c in combos:
        months, chs, ows, provs = c["months"], c["chs"], c["ows"], c["provs"]
        sel = set(months)
        pm = B.pm_rows_for(rows, cut, sorted(months))
        k = B.compute_kpi(rows, tg, _YEAR, months, chs, ows, ly_rows=ly, provs=provs,
                          pm_rows=pm, cut=cut)
        say("")
        say(f"【{c['label']}】本期 {wan(k['curM'])} / 同期 {wan(k['lastY'])} / "
            f"同比 {wan(k['yoyDiff'])}（{(k['yoyRate'] or 0) * 100:+.1f}%）")

        # 头部合计 = 原始行直接求和（最硬的一条）
        raw_cur = sum(group(rows, _YEAR, sel, "ch", chs, ows, provs).values())
        raw_last = sum(group(ly, str(int(_YEAR) - 1), sel, "ch", chs, ows, provs).values())
        chk(near(raw_cur, k["curM"]), "头部本期 = 原始行求和", wan(raw_cur))
        chk(near(raw_last, k["lastY"]), "头部同期 = 原始行求和", wan(raw_last))

        # 五个维度：逐 key 与独立分组结果比对（能抓出「少算一个维度值」这类静默丢失）
        for key, nm in (("ch", "渠道"), ("pv", "省份"), ("ca", "品类"),
                        ("it", "品项"), ("ow", "责任人")):
            arr, tot = B.dim_series(rows, _YEAR, months, chs, ows, key,
                                    ly_rows=ly, provs=provs, pm_rows=pm, cut=cut)
            got_cur = {x["name"]: x["s"] for x in arr}
            want_cur = group(rows, _YEAR, sel, key, chs, ows, provs)
            diff = [(n, want_cur.get(n, 0.0) - got_cur.get(n, 0.0))
                    for n in set(got_cur) | set(want_cur)
                    if abs(want_cur.get(n, 0.0) - got_cur.get(n, 0.0)) > TOL]
            chk(not diff, f"{nm} 逐项 = 独立分组（本期）",
                f"{len(want_cur)} 项" + (f"，差异 {diff[:3]}" if diff else ""))
            chk(near(sum(got_cur.values()), tot), f"{nm} 合计字段 = 明细之和", wan(tot))

            got_last = {x["name"]: x["last"] for x in arr}
            want_last = group(ly, str(int(_YEAR) - 1), sel, key, chs, ows, provs)
            # 分布表只列「本期有销售」的维度值；去年同期有、今年为 0 的（停售渠道 / 下架品项 /
            # 已移交的人）由 vanished_series 补成 gone 行。所以这里先只比对本期出现过的 key，
            # 再用「同期总额 − 表内同期 = gone 行」验完整。
            diff = [(n, v - got_last.get(n, 0.0)) for n, v in want_last.items()
                    if n in want_cur and abs(v - got_last.get(n, 0.0)) > TOL]
            chk(not diff, f"{nm} 逐项 = 独立分组（同期）",
                f"{len(want_cur)} 项" + (f"，差异 {diff[:3]}" if diff else ""))
            van = B.vanished_series(rows, ly, _YEAR, months, chs, ows, key,
                                    provs=provs)
            tail = sum(v for n, v in want_last.items() if n not in want_cur)
            chk(near(sum(x["last"] for x in van), tail),
                f"{nm} 停售/移交项合计 = 同期漏出额",
                f"{wan(sum(x['last'] for x in van))} vs {wan(tail)}")

            # 环比：上期窗口的取数一律来自 pm_rows（含跨年时落在去年、以及按日截断）
            want_prev: dict[str, float] = {}
            for is_py, m in B.prev_window(sorted(months)):
                yy = str(int(_YEAR) - 1) if is_py else _YEAR
                for n, v in group(pm, yy, {m}, key, chs, ows, provs).items():
                    want_prev[n] = want_prev.get(n, 0.0) + v
            got_prev = {x["name"]: x["prev"] for x in arr}
            diff = [(n, v - got_prev.get(n, 0.0)) for n, v in want_prev.items()
                    if n in want_cur and abs(v - got_prev.get(n, 0.0)) > max(TOL, 1.0)]
            chk(not diff, f"{nm} 逐项 = 独立分组（上期）",
                "" if not diff else f"差异 {diff[:3]}")

        # 05 归因：省份、品项的增减额加总必须等于头部同比/环比增减
        for basis in ("yoy", "mom"):
            a = B.attr_data(rows, ly, _YEAR, months, chs, ows, provs, basis=basis,
                            pm_rows=pm, cut=cut)
            want = k["yoyDiff"] if basis == "yoy" else k["momDiff"]
            if want is None:
                continue
            tag = "同比" if basis == "yoy" else "环比"
            for dim, nm in (("prov", "省份"), ("item", "品项")):
                got = sum(r["diff"] for r in a[dim])
                chk(near(got, want), f"05 {nm}增减合计 = 头部{tag}增减",
                    f"{wan(got)} vs {wan(want)}")
            chk(near(a["total"]["diff"], want), f"05 总增减 = 头部{tag}增减",
                f"{wan(a['total']['diff'])}")
            chk(near(a["total"]["cur"], k["curM"]), f"05 本期合计（{tag}口径）",
                wan(a["total"]["cur"]))

        # 责任人卡：在岗 + 已移交 必须等于总额
        series, _ = B.owner_series(rows, tg, _YEAR, months, chs, ows, ly_rows=ly,
                                   provs=provs, cut=cut)
        live = [r for r in series if not r.get("gone")]
        gone = [r for r in series if r.get("gone")]
        chk(near(sum(r["s"] for r in series), k["curM"]), "责任人卡本期合计 = 头部本期",
            wan(sum(r["s"] for r in series)))
        chk(near(sum(r["last"] for r in series), k["lastY"]), "责任人卡同期合计 = 头部同期",
            wan(sum(r["last"] for r in series)))
        if not chs and not ows and not provs:
            chk(near(sum(r["tgt"] for r in live) + sum(r["tgt"] for r in gone),
                     k["tgtM"] or 0.0), "责任人目标合计 = 总目标", wan(k["tgtM"]))

        # 派生指标公式
        if k["tgtM"]:
            chk(near(k["rateM"] * k["tgtM"], k["curM"], 1.0), "月度达成率 = 本期 ÷ 目标")
        if k["tgtYear"]:
            chk(near(k["accRate"] * k["tgtYear"], k["acc"], 1.0), "累计达成率 = 累计 ÷ 年度目标")
        if k["lastY"]:
            chk(near(k["yoyRate"], (k["curM"] - k["lastY"]) / k["lastY"], 1e-9), "同比率公式")
            chk(near(k["yoyDiff"], k["curM"] - k["lastY"]), "同比增减 = 本期 − 同期")
        if k["prevM"]:
            chk(near(k["momRate"], (k["curM"] - k["prevM"]) / k["prevM"], 1e-9), "环比率公式")
        # 累计口径：累计 = 1..maxM 逐月之和
        acc_manual = sum(B.month_map(B.filter_rows(rows, _YEAR, chs, ows, provs=provs))
                         .get(B.month_key(int(_YEAR), m), 0.0)
                         for m in range(1, k["maxM"] + 1))
        chk(near(acc_manual, k["acc"]), "累计 = 1 月至所选月逐月相加", wan(k["acc"]))

        # 可比口径：comparable = 全量 − 停售渠道
        ex = k["ex"]
        chk(near(ex["acc"] + ex["closedCur"], k["acc"]), "可比口径本期 + 停售渠道 = 全量本期",
            f"{wan(ex['acc'])} + {wan(ex['closedCur'])}")
        chk(near(ex["accLast"] + ex["closedLast"], k["accLast"] or 0.0),
            "可比口径同期 + 停售渠道 = 全量同期",
            f"{wan(ex['accLast'])} + {wan(ex['closedLast'])}")
        if _YEAR == "2026":
            chk(not (set(ex.get("channels") or []) & {"京东拼拼", "知花知果"}),
                "本年才停售渠道不剔除（京东拼拼/知花知果保留可比）",
                "剔除 " + "、".join(ex.get("channels") or []))


# ------------------------------------------------------------------ 3 页面层
CELL_RE = re.compile(r"^(▲|▼)?\s*([\d,]+(?:\.\d+)?)\s*(万)?$")


def cell_num(txt: str) -> float | None:
    t = txt.replace("\u2212", "-").strip()
    if t in ("—", "-", "", "0"):
        return 0.0
    m = CELL_RE.match(t)
    if not m:
        return None
    v = float(m.group(2).replace(",", ""))
    if m.group(3):
        v *= 1e4
    return -v if m.group(1) == "▼" else v


def parse_heat_tables(html: str) -> list[dict]:
    out = []
    for m in re.finditer(r'<table class="heat[^"]*"[\s\S]*?</table>', html):
        tbl = m.group(0)
        trs = re.findall(r"<tr[\s\S]*?</tr>", tbl)
        grid = []
        for tr in trs:
            cells = re.findall(r"<t[hd][^>]*>([\s\S]*?)</t[hd]>", tr)
            grid.append([re.sub(r"<[^>]+>", "", c).strip() for c in cells])
        if len(grid) >= 2:
            out.append({"html": tbl, "grid": grid})
    return out


def section_page(ds: dict, html_path: Path | None = None) -> None:
    path = html_path or (ROOT / "site" / "index.html")
    html = path.read_text(encoding="utf-8")
    rows, ly, cut, tg = ds["_rows"], ds["_ly_rows"], ds["_cut"], ds["targets"]
    say("")
    say("=" * 78)
    say("3 页面层（验算 HTML 里真实渲染出的数字）")
    say("=" * 78)

    # 头部 KPI 数字
    m = re.search(r'<div class="k-value">([\d,.]+万)</div><div class="k-sub">¥([\d,]+)</div>', html)
    m2 = re.search(r'去年同期 <b>([\d,.]+万)</b>', html)
    m3 = re.search(r'<div class="k-value (?:up|down|flat)">([+\-−][\d,.]+万)</div>', html)
    k = B.compute_kpi(rows, tg, _YEAR, [max(x for x in range(1, 13)
                                         if any(r["ym"] == f"{_YEAR}-{x:02d}" for r in rows))],
                      None, None, ly_rows=ly, cut=cut)
    if m:
        shown = float(m.group(1).replace(",", "").replace("万", "")) * 1e4
        chk(near(shown, k["curM"], ROUND_TOL), "页面 月度销售额 = 计算值",
            f"{m.group(1)} vs {wan(k['curM'])}")
        chk(near(float(m.group(2).replace(",", "")), k["curM"], 1.0), "页面 ¥ 精确金额 = 计算值")
    if m2:
        shown = float(m2.group(1).replace(",", "").replace("万", "")) * 1e4
        chk(near(shown, k["lastY"], ROUND_TOL), "页面 去年同期 = 计算值",
            f"{m2.group(1)} vs {wan(k['lastY'])}")

    # 01 摘要文字里的百分比/金额必须与计算值一致（表达层也校验，避免「数字对、句子错」）
    def num(txt: str) -> float:
        t = txt.replace(",", "").replace("万", "").replace("%", "").replace("−", "-")
        return float(t) * (1e4 if "万" in txt else 1)

    for label, pat, want_pct, want_amt in (
        ("01 摘要 环比", r'环比 <b[^>]*>([+\-−][\d.]+%)</b>（([+\-−][\d,.]+万)）',
         k["momRate"], k["momDiff"]),
        ("01 摘要 同比", r'同比 <b[^>]*>([+\-−][\d.]+%)</b>（([+\-−][\d,.]+万)）',
         k["yoyRate"], k["yoyDiff"]),
    ):
        mm = re.search(pat, html)
        if mm and want_pct is not None:
            chk(near(num(mm.group(1)), want_pct * 100, 0.06), f"{label} 百分比",
                f"{mm.group(1)} vs {want_pct * 100:.1f}%")
            if want_amt is not None:
                chk(near(num(mm.group(2)), want_amt, 1200), f"{label} 金额",
                    f"{mm.group(2)} vs {wan(want_amt)}")

    mm = re.search(r'累计同比 <b[^>]*>([+\-−][\d.]+%)</b>（([+\-−][\d,.]+万)）', html)
    if mm and k["accRateYoY"] is not None:
        chk(near(num(mm.group(1)), k["accRateYoY"] * 100, 0.06), "01 摘要 累计同比百分比",
            f"{mm.group(1)} vs {k['accRateYoY'] * 100:.1f}%")
        chk(near(num(mm.group(2)), k["accDiff"], 1200), "01 摘要 累计同比金额",
            f"{mm.group(2)} vs {wan(k['accDiff'])}")

    # 02 日节奏：源表逐日明细（1..截止日）相加 = 头部本期（两个数据源必须对得上）
    # 验 HTML 时必须用页面载荷里自带的 daily（同一次构建），不能读本机磁盘上的 xlsx —— 本机
    # 可能是上一轮/旧快照，会把 12-17 的 307.1 万当成 12-18 的 321.1 万误报。
    dl = ds.get("daily") or B.daily_series(_YEAR, cut.get("ym"))
    if dl:
        upto = int(cut.get("day") or 0)
        v = sum(dl["day"].get(str(d), 0.0) for d in range(1, upto + 1))
        chk(near(v, k["curM"], 5000), f"02 日节奏 1–{upto} 日合计 = 头部本期",
            f"{wan(v)} vs {wan(k['curM'])}")

    # 03 / 05 矩阵：行内加总 = 合计列，列内加总 = 合计行，总计 = 头部同比增减
    tables = parse_heat_tables(re.sub(r"<script[\s\S]*?</script>", "", html))
    say(f"  找到热力表 {len(tables)} 张")
    for idx, t in enumerate(tables, 1):
        grid = t["grid"]
        head = grid[0]
        body = grid[1:]
        if not body or "合计" not in head[-1]:
            continue
        total_idx = len(head) - 1
        # 找「合计」行（最后一行的首列常为合计/总计）
        total_row = None
        for r in body:
            if r and r[0] in ("合计", "总计", "全部"):
                total_row = r
        data_rows = [r for r in body if r is not total_row]
        bad = 0
        for r in data_rows:
            cells = [cell_num(x) for x in r[1:]]
            if any(v is None for v in cells):
                bad += 1
                continue
            s = sum(cells[:-1])
            if abs(s - cells[-1]) > 500 * (len(cells) - 1) + 600:
                chk(False, f"表{idx} 行「{r[0]}」加总 = 行合计",
                    f"{s / 1e4:.1f} vs {cells[-1] / 1e4:.1f}")
                bad += 1
        if total_row:
            ncol = len(total_row) - 1
            for c in range(1, ncol):
                col = [cell_num(r[c]) for r in data_rows if c < len(r)]
                if any(v is None for v in col):
                    continue
                s = sum(col)
                tv = cell_num(total_row[c])
                if tv is None:
                    continue
                if abs(s - tv) > 500 * len(col) + 600:
                    chk(False, f"表{idx} 列「{head[c]}」加总 = 合计行",
                        f"{s / 1e4:.1f} vs {tv / 1e4:.1f}")
                    bad += 1
            grand = cell_num(total_row[-1])
            if grand is not None:
                chk(near(grand, k["yoyDiff"], 500 * ncol + 600),
                    f"表{idx} 总计 = 头部同比增减", f"{wan(grand)} vs {wan(k['yoyDiff'])}")
        if bad == 0:
            chk(True, f"表{idx} 行列平（{len(data_rows)} 行 × {len(head) - 2} 列）")

    # 责任人卡：卡片上的钱加起来 = 头部本期
    nums = [float(x.replace(",", "").replace("万", "")) * 1e4
            for x in re.findall(r'<div class="pval">([\d,.]+万)</div>', html)]
    if nums:
        chk(near(sum(nums), k["curM"], 2000), "责任人卡金额合计 = 头部本期",
            f"{wan(sum(nums))} vs {wan(k['curM'])}")
    mp = re.search(r'class="people-sum">合计 <b>([\d,.]+万)</b> · 目标 <b>([\d,.]+万)</b>'
                   r' · 达成 <b[^>]*>([\d.]+%)</b>', html)
    if mp and nums:
        total_shown = float(mp.group(1).replace(",", "").replace("万", "")) * 1e4
        tgt_shown = float(mp.group(2).replace(",", "").replace("万", "")) * 1e4
        rate_shown = float(mp.group(3).rstrip("%"))
        chk(near(total_shown, sum(nums), 2000), "责任人卡 合计 = 各卡相加", wan(total_shown))
        chk(near(rate_shown, total_shown / tgt_shown * 100, 0.15),
            "责任人卡 总达成率 = 合计 ÷ 目标合计",
            f"{rate_shown}% vs {total_shown / tgt_shown * 100:.1f}%")

    # 分布表（渠道 / 品类 / 省份 / 品项）：表内金额相加 = 卡片合计 = 头部本期
    body = re.sub(r"<script[\s\S]*?</script>", "", html)
    say("  分布表：")
    cur_cards = 0
    for chunk in re.split(r'<div class="card dist-card"', body)[1:]:
        title = re.search(r"<h3>([^<]+)</h3>", chunk)
        tot = re.search(r'<span class="sum">合计 <b>([\d,.]+万)</b>', chunk)
        if not (title and tot):
            continue
        amts = [float(x.replace(",", "")) for x in
                re.findall(r'class="dist-row" title="[^"]*?¥([\d,]+)', chunk)]
        label = title.group(1)
        shown = float(tot.group(1).replace(",", "").replace("万", "")) * 1e4
        if not amts:
            continue
        cur_cards += 1
        chk(near(sum(amts), shown, max(2000.0, 0.001 * shown)),
            f"{label}：表内金额相加 = 合计", f"{wan(sum(amts))} vs {wan(shown)}")
        chk(near(shown, k["curM"], max(2000.0, 0.001 * shown)),
            f"{label}：合计 = 头部本期", wan(shown))

    # 04 的省份 / 品项表（普通 table）：销售额列相加 = 卡片合计
    say("  04 明细表：")
    for m_tbl in re.finditer(r'合计 <b>([\d,.]+万)</b>[\s\S]{0,400}?<table>([\s\S]*?)</table>', body):
        shown = float(m_tbl.group(1).replace(",", "").replace("万", "")) * 1e4
        tbl = m_tbl.group(2)
        ths = [re.sub(r"<[^>]+>", "", c).strip()
               for c in re.findall(r"<th[^>]*>([\s\S]*?)</th>", tbl)]
        if "销售额" not in ths:
            continue
        ci = ths.index("销售额")
        trs = re.findall(r"<tr>([\s\S]*?)</tr>", tbl)[1:]
        vals = []
        n_wan = 0          # 「万」单位的行数：每行按 0.1 万显示，四舍五入误差可达 ±500 元
        for tr in trs:
            tds = re.findall(r"<td[^>]*>([\s\S]*?)</td>", tr)
            if len(tds) <= ci:
                continue
            txt = re.sub(r"<[^>]+>", "", tds[ci]).strip()
            mm = re.match(r"^([\d,.]+)(万)?$", txt)
            if mm:
                v = float(mm.group(1).replace(",", ""))
                if mm.group(2):
                    vals.append(v * 1e4)
                    n_wan += 1
                else:
                    vals.append(v)
        if vals:
            # 容差要覆盖「显示精度」：万单位行每行 ±500 元，30 行曾累积 2,000 元误差被判 FAIL
            # （84.0万 vs 84.2万）。按万单位行数放宽，既不为噪声告警，也能抓住万元级真实差错。
            tol = max(2000.0, 0.001 * shown, 500.0 * n_wan)
            chk(near(sum(vals), shown, tol),
                f"04 表（{len(vals)} 行）：销售额列相加 = 合计",
                f"{wan(sum(vals))} vs {wan(shown)}")
            chk(near(shown, k["curM"], max(2000.0, 0.001 * shown)),
                "04 表：合计 = 头部本期", wan(shown))

    # 05 归因表：正增 + 负减 = 合计；且与计算出的 grossUp / grossDown 一致
    a = B.attr_data(rows, ly, _YEAR, [k["maxM"]], None, None, None,
                    basis="yoy", cut=cut)
    for m_sum in re.finditer(r'合计 <b[^>]*>([+\-]?[\d,.]+万)</b><i class="sum-sub">'
                             r'正增 ([\d,.]+万) · 负减 ([\d,.]+万)</i>', body):
        total = float(m_sum.group(1).replace(",", "").replace("万", "")) * 1e4
        up = float(m_sum.group(2).replace(",", "").replace("万", "")) * 1e4
        dn = float(m_sum.group(3).replace(",", "").replace("万", "")) * 1e4
        chk(near(up - dn, total, 3000), "05 表：正增 − 负减 = 合计",
            f"{wan(up)} − {wan(dn)} vs {wan(total)}")
        chk(near(up, a["total"]["grossUp"], 3000), "05 表：正增合计 = 计算值", wan(a["total"]["grossUp"]))
        chk(near(-dn, a["total"]["grossDown"], 3000), "05 表：负减合计 = 计算值",
            f"{wan(-dn)} vs {wan(a['total']['grossDown'])}")


def ds_from_html(path: Path) -> dict | None:
    """直接从页面内联的 __INLINE_D__ 取数据集：验算的必须就是这页展示的那份数据，
    不能拿本地 data/dataset.json（可能落后一整天）去对线上 HTML。"""
    try:
        s = path.read_text(encoding="utf-8")
    except OSError:
        return None
    i = s.find("window.__INLINE_D__")
    if i < 0:
        return None
    j = s.find("{", i)
    if j < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(s[j:])
    except ValueError:
        return None
    tmp = ROOT / "tmp" / "_verify_payload.json"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return B.load_dataset(tmp)


def main() -> int:
    global _YEAR
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--html", default="", help="要验算的 HTML 路径，默认 site/index.html")
    ap.add_argument("--dataset", default="", help="指定 dataset.json（默认优先从 HTML 内联数据还原）")
    a = ap.parse_args()

    html_path = Path(a.html) if a.html else (ROOT / "site" / "index.html")
    ds = None
    if a.dataset:
        ds = B.load_dataset(Path(a.dataset))
    elif html_path.exists():
        ds = ds_from_html(html_path)
    if ds is None:
        ds = B.load_dataset()
        html_path = None
    _YEAR = str(max(ym[:4] for ym in ds["dims"]["ym"]))
    latest_m = max(int(ym[5:7]) for ym in ds["dims"]["ym"] if ym.startswith(_YEAR + "-"))
    full = list(range(1, latest_m + 1))
    section_source(ds)

    combos = [
        {"label": "全部 · 最新月", "months": [latest_m], "chs": None, "ows": None, "provs": None},
        {"label": f"全部 · 1–{latest_m} 月", "months": full, "chs": None,
         "ows": None, "provs": None},
        {"label": "多多买菜 · 最新月", "months": [latest_m], "chs": ["多多买菜"], "ows": None,
         "provs": None},
        {"label": f"山东省 · 1–{latest_m} 月", "months": full, "chs": None, "ows": None,
         "provs": ["山东"]},
    ]
    if not a.quick:
        owners = sorted({r["ow"] for r in ds["_rows"] if r["ym"].startswith(_YEAR + "-")})
        for ow in owners:
            combos.append({"label": f"{ow} · 最新月", "months": [latest_m], "chs": None,
                           "ows": [ow], "provs": None})
            combos.append({"label": f"{ow} · 1–{latest_m} 月", "months": full,
                           "chs": None, "ows": [ow], "provs": None})
        combos.append({"label": "马寒 + 河北 · 最新月", "months": [latest_m], "chs": None,
                       "ows": ["马寒"], "provs": ["河北"]})
        combos.append({"label": "非连续月份 3、7 月", "months": [3, 7], "chs": None,
                       "ows": None, "provs": None})

    section_logic(ds, combos)
    section_page(ds, html_path if html_path and html_path.exists() else (Path(a.html) if a.html else None))

    say("")
    say("=" * 78)
    if fails:
        say(f"结论：{len(fails)} 项不通过")
        for f in fails[:30]:
            say("  · " + f)
    else:
        say("结论：全部通过（口径层严格相等，页面层按 0.1 万取整容差）")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
