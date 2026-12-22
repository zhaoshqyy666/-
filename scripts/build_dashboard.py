#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""dataset.json -> output/看板.html

服务端先按默认口径（最新有数据月份 · 全渠道 · 全部责任人）预渲染完整页面，
保证无 JS 也能看到全部四个部分；页面加载后由前端脚本接管多选筛选。
"""
from __future__ import annotations

import base64
import calendar
import json
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
TPL_FILE = ROOT / "scripts" / "template.html"
OUT_FILE = ROOT / "output" / "看板.html"
SITE_DIR = ROOT / "site"          # 发布目录：index.html + version.txt

PALETTE = ["#2563EB", "#0EA5E9", "#14B8A6", "#F59E0B", "#8B5CF6", "#EC4899",
           "#10B981", "#6366F1", "#F97316", "#84CC16", "#64748B", "#0891B2", "#7C3AED"]

ALL_MONTHS = list(range(1, 13))
BJ_TZ = timezone(timedelta(hours=8))


def now_bj() -> datetime:
    """统一北京时间 naive：Actions runner 是 UTC，页面「未到期日期」不能按 UTC 算。"""
    return datetime.now(BJ_TZ).replace(tzinfo=None)


# ---------------------------------------------------------------- 格式化
def fmt_wan(v: float) -> str:
    v = v or 0
    a = abs(v)
    if a >= 1e8:
        return f"{v/1e8:.2f}亿"
    if a >= 1e4 or a == 0:
        return f"{v/1e4:.1f}万"
    return f"{v:.0f}"


def fmt_amt(v) -> str:
    """渠道/品项级金额：低于 1 万时补「元」，避免把 3092 读成 3092 万。"""
    t = fmt_wan(v)
    return t if (t.endswith("万") or t.endswith("亿")) else t + "元"


def fmt_wan_signed(v) -> str:
    if v is None:
        return "—"
    if abs(v) < 0.5:
        return "0"
    sign = "+" if v > 0 else ("-" if v < 0 else "")
    return sign + fmt_wan(abs(v))


def fmt_wan_f(v) -> str:
    """强制以「万」为单位，KPI 主值用，保证同卡片内单位一致。"""
    v = v or 0.0
    if abs(v) >= 1e8:
        return f"{v/1e8:.2f}亿"
    return f"{v/1e4:.1f}万"


def fmt_wan_signed_f(v) -> str:
    if v is None:
        return "—"
    if abs(v) < 500:
        return "0.0万"
    sign = "+" if v > 0 else ("-" if v < 0 else "")
    return sign + fmt_wan_f(abs(v))


def fmt_money(v) -> str:
    n = round(v or 0)
    return ("-¥" if n < 0 else "¥") + f"{abs(n):,}"


def fmt_pct(v) -> str:
    if v is None or not math.isfinite(v):
        return "—"
    return f"{v*100:.1f}%"


def fmt_pct_sign(v) -> str:
    if v is None or not math.isfinite(v):
        return "—"
    return ("+" if v > 0 else "") + f"{v*100:.1f}%"


def esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def pill(v, strong: bool = False) -> str:
    if v is None:
        return '<span class="pill na">—</span>'
    cls = "up" if v > 0 else ("down" if v < 0 else "na")
    # 批次3B：仅 |Δ|≥20% 或 TOP3 行保留浅底，其余只保留红/绿文字色（flat = 不铺底）
    flat = (v > 0 or v < 0) and (not strong) and abs(v) < 0.2
    return f'<span class="pill {cls}{" flat" if flat else ""}">{fmt_pct_sign(v)}</span>'


def pill_g(row, key: str, strong: bool = False) -> str:
    """带基数保护的同比/环比标签：基数太低时百分比没有意义（会冒出 +53778%）。"""
    rate = row.get(key)
    base = row.get("last" if key == "yoy" else "prev", 0) or 0
    cur = row.get("s") or 0
    lbl = "同比" if key == "yoy" else "环比"
    if rate is None:
        if key == "yoy" and cur > 0 and base == 0:
            return (f'<span class="pill up" data-tip="去年基期为 0，'
                    f'本期新增 {fmt_wan(cur)}">新增</span>')
        return '<span class="pill na">—</span>'
    if base < 10000:
        return (f'<span class="pill na" data-tip="{lbl}基数仅 {fmt_money(base)}，'
                f'真实{lbl} {fmt_pct_sign(rate)}">低基数</span>')
    # 悬停显示同比/环比两侧的销售额，便于核对百分比背后的绝对量
    cls = "up" if rate > 0 else ("down" if rate < 0 else "na")
    flat = (rate > 0 or rate < 0) and (not strong) and abs(rate) < 0.2
    cmp_lbl = "去年同期" if key == "yoy" else "上一期"
    tip = (f"{lbl}：本期 {fmt_wan(cur)}，{cmp_lbl} {fmt_wan(base)}，"
           f"增减 {fmt_wan_signed_f(cur - base)}（{fmt_pct_sign(rate)}）")
    return (f'<span class="pill {cls}{" flat" if flat else ""}" data-tip="{tip}">'
            f'{fmt_pct_sign(rate)}</span>')


def dir_cls(v) -> str:
    if v is None or not isinstance(v, (int, float)) or not math.isfinite(v):
        return ""
    return "up" if v > 0 else ("down" if v < 0 else "")


# ---------------------------------------------------------------- 数据
# 已关闭渠道 → 停售年份（业务口径）：同期可比口径只剔除「今年以前就已停售」的渠道。
# 今年才停售的渠道（2026 年的京东拼拼、知花知果）去年同期仍在正常经营，其减少是本年真实的
# 经营下滑，不能从 2026 年可比口径里剔除（2026-12-22 业务确认）。
CLOSED_CH_YEAR = {"美团优选": 2025, "淘宝买菜": 2025, "京东拼拼": 2026, "知花知果": 2026}
CLOSED_CH = ["美团优选", "淘宝买菜"]   # 已关闭渠道初始清单；其余按「窗口末月无销售、去年同期有销售」自动补位


# 品名归一：去掉规格（230g / 168g / 瓶 / 袋…）与「招牌」「原味」这类前缀，
# 用来识别「同一产品换规格」——只报单规格会把换代读成需求崩塌。
_SPEC_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:kg|KG|Kg|g|G|ml|mL|ML|L|l|袋|瓶|包|支|罐|盒|桶|片|枚)")


def spec_base(name: str) -> str:
    """'招牌香菇酱168g' / '香菇酱230g' / '香菇酱450g' → '香菇酱'。"""
    s = _SPEC_RE.sub("", str(name or ""))
    for junk in ("招牌", "原味", "（", "）", "(", ")"):
        s = s.replace(junk, "")
    s = re.sub(r"[\s/·,，、\-—]+", "", s)
    return s.strip()

# 责任人归并：源表里「赵世卿」名下的销售额并入「顾沁源」，页面不再出现该姓名。
# 在解码前改写编码行的负责人下标，dims 保留原样（只影响筛选项清单），
# 因此 dataset.json 不用重跑抓取也能生效，云端 payload 与本地构建完全一致。
OWNER_ALIAS = {"赵世卿": "顾沁源"}

# 「去年同期按当期归属重算责任人」的映射（{(渠道, 省份): {责任人: 当期销售额}}），
# load_dataset 时一次性建好；pm_rows_for 造环比数据时也要用同一份。
_LY_SCOPE: dict = {}
_LY_SCOPE_YEAR: str = ""

# 省份筛选器按拼音首字母排序（不依赖第三方库；源表省份都是简称）
PROV_PINYIN = {
    "北京": "beijing", "天津": "tianjin", "河北": "hebei", "山西": "shanxi",
    "内蒙古": "neimenggu", "辽宁": "liaoning", "吉林": "jilin", "黑龙江": "heilongjiang",
    "上海": "shanghai", "江苏": "jiangsu", "浙江": "zhejiang", "安徽": "anhui",
    "福建": "fujian", "江西": "jiangxi", "山东": "shandong", "河南": "henan",
    "湖北": "hubei", "湖南": "hunan", "广东": "guangdong", "广西": "guangxi",
    "海南": "hainan", "重庆": "chongqing", "四川": "sichuan", "贵州": "guizhou",
    "云南": "yunnan", "西藏": "xizang", "陕西": "shaanxi", "甘肃": "gansu",
    "青海": "qinghai", "宁夏": "ningxia", "新疆": "xinjiang", "台湾": "taiwan",
    "香港": "xianggang", "澳门": "aomen",
}
PROV_SUFFIXES = ("维吾尔自治区", "壮族自治区", "回族自治区", "特别行政区",
                 "自治区", "省", "市")


def prov_sort_key(name: str):
    """省份按拼音排序；非省份取值（全国、闪购特渠等）排在最后。"""
    n = str(name).strip()
    for suf in PROV_SUFFIXES:
        if n.endswith(suf) and len(n) > len(suf):
            n = n[:-len(suf)]
            break
    py = PROV_PINYIN.get(n)
    if py:
        return (0, py, str(name))
    return (1, str(name), str(name))


def decode_rows(raw, dims):
    """把编码行解成 dict；rg 在最后一位（旧数据没有 rg 时留空），销售额/销量固定在末尾两位。"""
    out = []
    for r in raw:
        out.append({
            "ym": dims["ym"][r[0]], "ch": dims["ch"][r[1]], "ow": dims["owner"][r[2]],
            "pv": dims["prov"][r[3]], "ca": dims["cat"][r[4]], "it": dims["item"][r[5]],
            "rg": (dims["rg"][r[6]] if len(r) >= 9 else ""),
            "s": r[-2], "v": r[-1],
        })
    return out


def merge_owner_alias(ds: dict) -> None:
    """把 OWNER_ALIAS 里的责任人并入目标责任人（就地改写编码行）。

    只改 rows / cut.rows / cut.prevCuts[*].rows 的负责人下标，
    dims["owner"] 保持原样，筛选项清单在 main() 里过滤，避免下标整体位移。
    """
    dims = ds.get("dims") or {}
    owners = dims.get("owner") or []
    idx = {n: i for i, n in enumerate(owners)}
    remap = {}
    for old, new in OWNER_ALIAS.items():
        if old in idx and new in idx and idx[old] != idx[new]:
            remap[idx[old]] = idx[new]
    if not remap:
        return

    def fix(arr):
        for r in arr or []:
            if len(r) > 2 and r[2] in remap:
                r[2] = remap[r[2]]

    fix(ds.get("rows"))
    cut = ds.get("cut") or {}
    fix(cut.get("rows"))
    for blk in (cut.get("prevCuts") or {}).values():
        fix(blk.get("rows"))


def owner_scope_map(rows):
    """当期「渠道 × 省份」归谁：返回 (最新年份, {(ch, pv): {责任人: 销售额}})。

    去年表里的责任人字段沿用**去年**的组织划分：2025 年没有马寒，他今年接的
    河北/山西/天津/北京/辽宁/吉林/黑龙江 去年记在赵世贤、高路云名下。
    所以「同比」不能按去年的责任人字段过滤（那样马寒全是「新增」），
    只能按「这个渠道×省份今年归谁」把去年的行改写成今年的归属人。
    """
    years = [r["ym"][:4] for r in rows]
    if not years:
        return "", {}
    cur = max(years)
    pre = cur + "-"
    scope: dict = {}
    for r in rows:
        if not r["ym"].startswith(pre):
            continue
        slot = scope.setdefault((r["ch"], r.get("pv")), {})
        slot[r["ow"]] = slot.get(r["ow"], 0.0) + r["s"]
    return cur, scope


def scope_ly_owner(rows, cur_year: str, scope: dict):
    """把「去年同期」行的责任人改写成**当期该渠道×省份的归属人**。

    同一组合当期由多人分担时（如 闪购特渠 / 全国），按当期销售额占比把该行拆成多行，
    拆完各人相加仍等于该组合原值——分人同期合计才能和总额对得上。
    当期没人接手的组合保留去年原责任人（渠道整体停售，仍属去年那个人的盘子）。
    """
    if not cur_year or not scope:
        return rows
    ly_year = str(int(cur_year) - 1)
    out = []
    for r in rows:
        if r["ym"][:4] != ly_year:
            out.append(r)
            continue
        slot = scope.get((r["ch"], r.get("pv")))
        if not slot:
            out.append(r)
            continue
        names = list(slot)
        if len(names) == 1:
            if names[0] == r["ow"]:
                out.append(r)
                continue
            d = dict(r)
            d["ow"] = names[0]
            out.append(d)
            continue
        tot = sum(slot.values())
        for ow in names:
            d = dict(r)
            d["ow"] = ow
            w = (slot[ow] / tot) if tot > 0 else 1.0 / len(names)
            d["s"] = r["s"] * w
            d["v"] = r["v"] * w
            out.append(d)
    return out


MONTH_PARTIAL = False   # 当月渠道未录全：文案把「停供」改成「本期无数据」


def load_dataset(path: Path | None = None) -> dict:
    global _LY_SCOPE, _LY_SCOPE_YEAR, MONTH_PARTIAL
    p = Path(path) if path else (DATA_DIR / "dataset.json")
    ds = json.loads(p.read_text(encoding="utf-8"))
    MONTH_PARTIAL = bool((ds.get("meta") or {}).get("columns", {}).get("month_partial"))
    merge_owner_alias(ds)
    dims = ds["dims"]
    ds["_rows"] = decode_rows(ds["rows"], dims)

    # 「同期日口径」：影响「对比去年同期」与「环比上一期」的取数
    cut = ds.get("cut") or {}
    if cut.get("rows"):
        cut["_rows"] = decode_rows(cut["rows"], dims)
    for ym, blk in (cut.get("prevCuts") or {}).items():
        if blk.get("rows"):
            blk["_rows"] = decode_rows(blk["rows"], dims)
    ds["_cut"] = cut
    _LY_SCOPE_YEAR, _LY_SCOPE = owner_scope_map(ds["_rows"])
    ds["_ly_rows"] = scope_ly_owner(aligned_ly_rows(ds["_rows"], cut),
                                    _LY_SCOPE_YEAR, _LY_SCOPE)
    return ds


def aligned_ly_rows(rows, cut: dict):
    """去年同期对齐口径（只用于「对比去年同期」，不影响当期展示）：

    - 去年该月有真实日级明细（mode=daily）→ 用 1..cut_day 的日汇总替换该月；
    - 去年该月是周度/抽查式记录（mode=prorate，如 2025 年 1–11 月）→
      按 cut_day / 该月天数 把整月等比折算，保证跨年可比。
    """
    if not cut or not cut.get("ly"):
        return rows
    ly, mode = cut["ly"], cut.get("mode")
    others = [r for r in rows if r["ym"] != ly]
    if mode == "daily" and cut.get("_rows"):
        return others + cut["_rows"]

    days_in_month = cut.get("daysInMonth") or 30
    k = (cut.get("day") or 0) / days_in_month
    if k <= 0:
        return rows
    scaled = []
    for r in rows:
        if r["ym"] != ly:
            continue
        d = dict(r)
        d["s"] = r["s"] * k
        d["v"] = r["v"] * k
        scaled.append(d)
    return others + scaled


def shift_ym(ym: str, n: int) -> str:
    """ym 前移 n 个月。"""
    y, m = int(ym[:4]), int(ym[5:7]) - n
    while m <= 0:
        m += 12
        y -= 1
    return f"{y:04d}-{m:02d}"


def pm_rows_for(rows, cut: dict, months):
    """环比对齐口径：把「与最新月同位置的那个月」截到相同日号，其余月份保持不变。

    例：最新数据到 2026-11-02
    - 选 11 月（窗口长 1）→ 10 月只取 1–2 日；
    - 选 10+11 月（窗口长 2）→ 9 月只取 1–2 日、8 月仍是全月，
      这样两期的「形状」一致，不会拿整月去比半个月。
    返回前统一把落在去年的月份按「当期渠道×省份归属人」改写——年度窗口的上一期
    整段都在去年，不改写的话选了责任人环比会全空（同比却有数，两栏自相矛盾）。
    """
    if not cut or not cut.get("ym"):
        return scope_ly_owner(rows, _LY_SCOPE_YEAR, _LY_SCOPE)
    sel = sorted(months) if months else list(ALL_MONTHS)
    ym = aligned_prev_ym(sel, cut)
    if not ym:
        return scope_ly_owner(rows, _LY_SCOPE_YEAR, _LY_SCOPE)
    blk = (cut.get("prevCuts") or {}).get(ym)
    # 全年 1–12 月窗口：上一期是去年 1–12 月，其中 12 月必须按今年截止日（18 日）同口径对齐，
    # 否则会拿今年 1–18 日的 12 月去比去年整月（全年环比 -10.1% vs 真实 -7.3%）。
    if not blk and ym == cut.get("ly") and cut.get("mode") == "daily" and cut.get("_rows"):
        others = [r for r in rows if r["ym"] != ym]
        return scope_ly_owner(others + [dict(r) for r in cut["_rows"]],
                              _LY_SCOPE_YEAR, _LY_SCOPE)
    if not blk:
        return scope_ly_owner(rows, _LY_SCOPE_YEAR, _LY_SCOPE)
    others = [r for r in rows if r["ym"] != ym]
    if blk.get("mode") == "daily" and blk.get("_rows"):
        return scope_ly_owner(others + blk["_rows"], _LY_SCOPE_YEAR, _LY_SCOPE)
    k = (blk.get("day") or 0) / (blk.get("daysInMonth") or 30)
    if k <= 0 or k >= 1:
        return scope_ly_owner(rows, _LY_SCOPE_YEAR, _LY_SCOPE)
    scaled = []
    for r in rows:
        if r["ym"] != ym:
            continue
        d = dict(r)
        d["s"] = r["s"] * k
        d["v"] = r["v"] * k
        scaled.append(d)
    return scope_ly_owner(others + scaled, _LY_SCOPE_YEAR, _LY_SCOPE)


def filter_rows(rows, year: str, chs=None, ows=None, ignore_ch: bool = False, provs=None):
    pre = year + "-"
    cs = None if ignore_ch else (set(chs) if chs else None)
    os_ = set(ows) if ows else None
    gs = set(provs) if provs else None
    out = []
    for r in rows:
        if not r["ym"].startswith(pre):
            continue
        if cs and r["ch"] not in cs:
            continue
        if os_ and r["ow"] not in os_:
            continue
        if gs and r.get("pv") not in gs:
            continue
        out.append(r)
    return out


def month_map(rows) -> dict:
    m = defaultdict(float)
    for r in rows:
        m[r["ym"]] += r["s"]
    return m


def month_key(y: int, m: int) -> str:
    return f"{y:04d}-{m:02d}"


# ---------------------------------------------------------------- 目标
def _match_target(rows, chs, ows):
    if not rows:
        return None
    cs = set(chs) if chs else None
    os_ = set(ows) if ows else None
    sel = [v for c, o, v in rows
           if (not cs or c in cs) and (not os_ or o in os_)]
    return sum(sel) if sel else None


def target_months(targets: dict, year: str, months, chs, ows):
    monthly = (targets or {}).get("monthly") or {}
    total, hit = 0.0, False
    for m in months:
        v = _match_target(monthly.get(f"{year}-{m:02d}") or [], chs, ows)
        if v is not None:
            total += v
            hit = True
    return total if hit else None


def target_year(targets: dict, year: str, chs, ows):
    annual = (targets or {}).get("annual") or []
    cs = set(chs) if chs else None
    os_ = set(ows) if ows else None
    sel = [r[3] for r in annual
           if r[2] == year and (not cs or r[0] in cs) and (not os_ or r[1] in os_)]
    return sum(sel) if sel else None


# ---------------------------------------------------------------- KPI
def is_contiguous_months(months) -> bool:
    ms = sorted(months) if months else []
    return all(ms[i + 1] == ms[i] + 1 for i in range(len(ms) - 1))


def prev_window(months) -> list[tuple[int, int]]:
    """上一期：连续区间＝整体前移等长月份；非连续勾选＝逐月回看一个月。

    连续：单月 -> 上月；全年 -> 上一年全年；9、10 月 -> 7、8 月。
    非连续（如只勾 3 月+7 月）不能拿「跨度 5 个月的整段」去和两个月比：
    旧实现会拼出 10、11、12、1、2 月合计，环比直接错成 2.5 倍。
    """
    ms = sorted(months) if months else []
    if not ms:
        return []
    if is_contiguous_months(ms):
        min_m, max_m = ms[0], ms[-1]
        n = max_m - min_m + 1
        out = []
        for i in range(n):
            m = min_m - n + i
            out.append((1, 12 + m) if m <= 0 else (0, m))
        return out
    return [(1, 12) if m == 1 else (0, m - 1) for m in ms]


def aligned_prev_ym(months, cut: dict | None) -> str | None:
    """环比按日截断要作用在哪个「上期月」上。

    连续窗口：cut.ym 整体前移窗口长度（如 10–12 月 → 9 月截到同一天）；
    非连续：只有勾了截止月本身，它的上月才需要截日（如 10、12 月 → 11 月）；
    都没涉及截止月时没有需要截日的月份 → None（上期整月都是完整月）。
    """
    if not cut or not cut.get("ym"):
        return None
    ms = sorted(months) if months else list(ALL_MONTHS)
    if not ms:
        return None
    cym = str(cut["ym"])
    if is_contiguous_months(ms):
        return shift_ym(cym, ms[-1] - ms[0] + 1)
    try:
        cm = int(cym[5:7])
    except (TypeError, ValueError):
        return None
    return shift_ym(cym, 1) if cm in ms else None


def period_pace(y: int, months, cut: dict | None) -> float | None:
    """所选月份的时间进度＝已过天数 / 自然天数；进行中的月份按数据截止日算。"""
    if not months:
        return None
    cy = (cut or {}).get("ym") or ""
    cday = (cut or {}).get("day")
    done = total = 0
    for m in months:
        dim = calendar.monthrange(y, m)[1]
        d = min(dim, int(cday)) if (cday and cy == f"{y}-{m:02d}") else dim
        done += d
        total += dim
    return (done / total) if total else None


def compute_kpi(rows, targets, year: str, months, chs, ows, ly_rows=None, provs=None,
                closed_ch=CLOSED_CH, pm_rows=None, cut=None) -> dict:
    y = int(year)
    ly_rows = ly_rows if ly_rows is not None else rows
    months = sorted(months) if months else list(ALL_MONTHS)
    pm_rows = pm_rows if pm_rows is not None else pm_rows_for(rows, cut or {}, months)
    max_m = months[-1]
    cur = month_map(filter_rows(rows, year, chs, ows, provs=provs))
    last = month_map(filter_rows(ly_rows, str(y - 1), chs, ows, provs=provs))
    pm_cur = month_map(filter_rows(pm_rows, year, chs, ows, provs=provs))
    pm_last = month_map(filter_rows(pm_rows, str(y - 1), chs, ows, provs=provs))
    has_last_slice = bool(last)

    cur_m = last_y = prev_m = 0.0
    for m in months:
        cur_m += cur.get(month_key(y, m), 0.0)
        last_y += last.get(month_key(y - 1, m), 0.0)
    pw = prev_window(months)
    for is_py, pm in pw:
        prev_m += (pm_last.get(month_key(y - 1, pm), 0.0) if is_py
                   else pm_cur.get(month_key(y, pm), 0.0))

    # 环比是否真的用了「按日对齐」的上一期（只有该月落在环比窗口里才生效）
    aligned_ym = aligned_prev_ym(months, cut) if (cut or {}).get("ym") else None
    mom_aligned = bool(aligned_ym) and any(
        (month_key(y - 1, pm) if is_py else month_key(y, pm)) == aligned_ym for is_py, pm in pw)
    mom_prev_day = None
    if mom_aligned:
        _blk = (cut.get("prevCuts") or {}).get(aligned_ym) or {}
        mom_prev_day = _blk.get("day") or (
            cut.get("day") if aligned_ym == cut.get("ly") and cut.get("mode") == "daily" else None)

    acc = sum(cur.get(month_key(y, k), 0.0) for k in range(1, max_m + 1))
    acc_last = sum(last.get(month_key(y - 1, k), 0.0) for k in range(1, max_m + 1))

    # ---- 可比口径：剔除已停售渠道后的累计同比 ----
    # 只剔除「今年以前就已停售」的渠道（CLOSED_CH_YEAR 里停售年份 < 本年）；
    # 今年才停售的渠道（2026 年的京东拼拼、知花知果）去年同期还在正常经营，
    # 其减少是本年真实的经营下滑，保留在可比口径里，不剔除。
    cs = set(chs) if chs else None
    closed = [c for c in (closed_ch or [])
              if (not cs or c in cs)
              and (CLOSED_CH_YEAR.get(c) is None or CLOSED_CH_YEAR[c] < y)]
    # 自动补位：窗口最后一个月已无销售、去年同期仍有销售的渠道＝本期已停售。
    # 以下情况不剔除、记入 kept（口径说明里注明仍计入可比）：
    #   ① 登记为「本年才停售」（停售年份 ≥ 本年，如 2026 年的京东拼拼、知花知果）；
    #   ② 今年仍有销售（年中才停售，今年销售额与去年同期都在可比口径内）。
    # 窗口最后一个月若尚未跑完（例：12-01 只有 1 天数据），不能拿「本月无销售」判停售——
    # 那会把只是还没开卖的渠道（闪购特渠、淘宝农场…）误判成已关闭，可比口径虚高。
    # 此时回退到上一个完整月做参照；前端 computeKPI 的 refM 与此逐字一致。
    ref_m = max_m
    if (cut and str(cut.get("ym") or "").startswith(f"{y}-") and cut.get("day")
            and cut.get("daysInMonth") and cut["day"] < cut["daysInMonth"] and max_m > 1):
        ref_m = max_m - 1
    ref_ym = month_key(y, ref_m)
    ch_cur_last, ch_last_win = defaultdict(float), defaultdict(float)
    cur_year_ch = set()
    for r in filter_rows(rows, year, None, ows, provs=provs):
        cur_year_ch.add(r["ch"])
        if r["ym"] == ref_ym:
            ch_cur_last[r["ch"]] += r["s"]
    for r in filter_rows(ly_rows, str(y - 1), None, ows, provs=provs):
        if 1 <= int(r["ym"][5:7]) <= ref_m:
            ch_last_win[r["ch"]] += r["s"]
    kept: list[str] = []
    for c, v in ch_last_win.items():
        if v > 0 and ch_cur_last.get(c, 0.0) <= 0 and c not in closed and (not cs or c in cs):
            _cy = CLOSED_CH_YEAR.get(c)
            if (_cy is not None and _cy >= y) or c in cur_year_ch:
                kept.append(c)
                continue
            closed.append(c)
    kept.sort(key=lambda c: (-ch_last_win.get(c, 0.0), c))

    cmap = month_map(filter_rows(rows, year, chs, ows, provs=provs))
    lmap = month_map(filter_rows(ly_rows, str(y - 1), chs, ows, provs=provs))
    closed_cur = month_map(filter_rows(rows, year, closed, ows, provs=provs)) if closed else {}
    closed_last = month_map(filter_rows(ly_rows, str(y - 1), closed, ows, provs=provs)) if closed else {}
    ex_acc = sum(cmap.get(month_key(y, k), 0.0) - closed_cur.get(month_key(y, k), 0.0)
                 for k in range(1, max_m + 1))
    ex_acc_last = sum(lmap.get(month_key(y - 1, k), 0.0) - closed_last.get(month_key(y - 1, k), 0.0)
                      for k in range(1, max_m + 1))
    closed_cur_acc = acc - ex_acc
    closed_last_acc = acc_last - ex_acc_last
    ex = {
        "acc": ex_acc, "accLast": ex_acc_last,
        "diff": ex_acc - ex_acc_last,
        "rate": ((ex_acc - ex_acc_last) / ex_acc_last) if ex_acc_last > 0 else None,
        "closedCur": closed_cur_acc, "closedLast": closed_last_acc,
        "channels": closed, "kept": kept,
    }
    # 月度（所选月份窗口）可比口径：首屏月度同比同样会被停售渠道拖住，
    # 只在年度给可比口径，读者会把「同比 +9.1%」当成存量增速，而存量其实 +20.2%
    _win = lambda mp: sum(mp.get(month_key(y, m), 0.0) for m in months)
    _win_last = lambda mp: sum(mp.get(month_key(y - 1, m), 0.0) for m in months)
    ex_m_cur = cur_m - (_win(closed_cur) if closed else 0.0)
    ex_m_last = last_y - (_win_last(closed_last) if closed else 0.0)
    ex_m = {"cur": ex_m_cur, "last": ex_m_last, "diff": ex_m_cur - ex_m_last,
            "rate": ((ex_m_cur - ex_m_last) / ex_m_last) if ex_m_last > 0 else None}

    tgt_m = target_months(targets, year, months, chs, ows)
    tgt_y = target_year(targets, year, chs, ows)

    # ---- 量价：销量（件）与均价，用于「同比增长来自量还是价」 ----
    sel_cur = {month_key(y, m) for m in months}
    sel_last = {month_key(y - 1, m) for m in months}
    cur_q = sum(r["v"] for r in filter_rows(rows, year, chs, ows, provs=provs)
                if r["ym"] in sel_cur)
    last_q = sum(r["v"] for r in filter_rows(ly_rows, str(y - 1), chs, ows, provs=provs)
                 if r["ym"] in sel_last)

    has_prev = prev_m > 0
    has_yoy = has_last_slice and last_y > 0

    # 当月只录到第 N 天时，任何「和整月比」的数字都会失真：
    # ① 达成率 18.8% 的分母是整月目标 450 万 → 要同时给「按进度折算目标」；
    # ② 「近 3 个月均值的 16%」是把 6 天和整月均值比 → 必须换成日均对日均。
    # 同比/环比本来就按同期日对齐（只比去年/上月 1–6 日），这两项不用改。
    latest_m = max((int(x[5:7]) for x in {r["ym"] for r in rows if r["ym"].startswith(year + "-")}),
                   default=None)
    partial = None
    cut_ym = str((cut or {}).get("ym") or "")
    if (latest_m and len(months) == 1 and months[0] == latest_m
            and cut_ym == month_key(y, months[0])):
        cur_v = cur.get(month_key(y, months[0]), 0.0)
        cur_day = int(cut["day"]) if (cut and cut.get("day")) else None
        dim = int(cut["daysInMonth"]) if (cut and cut.get("daysInMonth")) else None
        prv_m = [m for m in range(months[0] - 1, 0, -1)
                 if cur.get(month_key(y, m), 0.0) > 0][:3]
        prv_tot = [cur.get(month_key(y, m), 0.0) for m in prv_m]
        # 日均要用「各月自己的天数」折算，否则 30/31 天的月份会被拉平。
        # 口径与前端 computeKPI 逐字一致：近 N 个月总销售额 ÷ 这些月的总天数（加权），
        # 旧实现是「各月日均为 1 票做算术平均」，与前端加权结果会差几十元、两端口径不齐。
        prv_days = sum(calendar.monthrange(int(year), m)[1] for m in prv_m)
        cur_day_avg = (cur_v / cur_day) if cur_day else None
        avg_day = (sum(prv_tot) / prv_days) if prv_days else None
        in_progress = bool(cur_day and dim and cur_day < dim)
        # 触发条件：月份确实没跑完（按截止日判断），或日均明显低于近 3 个月（<60%）
        if in_progress or (avg_day and cur_day_avg and cur_day_avg < 0.6 * avg_day):
            partial = {
                "m": months[0], "cur": cur_v, "avg": (sum(prv_tot) / len(prv_tot)) if prv_tot else 0.0,
                "n": len(prv_tot), "day": cur_day, "days": dim,
                "curDay": cur_day_avg, "avgDay": avg_day, "inProgress": in_progress,
            }
    # 按进度折算的月度目标（整月目标 × 已过天数占比）：12 月 6/31 天 → 450 万 × 19.4% ≈ 87.1 万。
    # 首屏只给 18.8% 会被读成「本月崩了」，进度口径才看得出「其实基本同步」。
    _pacem = period_pace(y, months, cut)
    tgt_m_pace = (tgt_m * _pacem) if (tgt_m and _pacem and 0 < _pacem < 1) else None
    # 筛省份时目标仍为全国口径：头条不再报「达成率」，改报「占全国比重」，与首屏 KPI 卡一致。
    prov_scoped = bool(provs)
    nat_cur_m = None
    prov_share = None
    if prov_scoped:
        nat_map = month_map(filter_rows(rows, year, chs, ows))
        nat_cur_m = sum(nat_map.get(month_key(y, m), 0.0) for m in months)
        prov_share = (cur_m / nat_cur_m) if nat_cur_m > 0 else None
    return {
        "months": months, "maxM": max_m, "all": len(months) == 12,
        "provScoped": prov_scoped, "natCurM": nat_cur_m, "provShare": prov_share,
        "curM": cur_m, "prevM": prev_m, "lastY": last_y,
        "tgtM": tgt_m, "tgtYear": tgt_y,
        "tgtMPace": tgt_m_pace,
        "rateMPace": (cur_m / tgt_m_pace) if tgt_m_pace else None,
        "gapMPace": (cur_m - tgt_m_pace) if tgt_m_pace else None,
        "rateM": (cur_m / tgt_m) if (tgt_m and tgt_m > 0) else None,
        "momDiff": (cur_m - prev_m) if has_prev else None,
        "momRate": ((cur_m - prev_m) / prev_m) if has_prev else None,
        "momAligned": mom_aligned, "momPrevDay": mom_prev_day, "momPrevYm": aligned_ym,
        "yoyDiff": (cur_m - last_y) if has_yoy else None,
        "yoyRate": ((cur_m - last_y) / last_y) if has_yoy else None,
        "curQ": cur_q, "lastQ": last_q,
        "acc": acc,
        "accRate": (acc / tgt_y) if (tgt_y and tgt_y > 0) else None,
        "accLast": acc_last if has_last_slice else None,
        "accDiff": (acc - acc_last) if has_last_slice else None,
        "accRateYoY": ((acc - acc_last) / acc_last) if (has_last_slice and acc_last > 0) else None,
        # 累计口径的时间进度＝从 1 月到截止日的自然天数 / 全年天数，进行中月份按截止日算。
        # 注意不能用「当前所选月份」：单看 12 月时那是月度进度（6/31=19.4%），
        # 而 accRate 的分母是年度目标，两者必须同一个时间轴。
        # 旧实现 max_m/12 在 1–12 月恒为 100%，把「年度达成 106.9%」读成「全年已完成」。
        "pace": period_pace(y, list(range(1, max_m + 1)), cut),
        "paceM": period_pace(y, months, cut),
        "partial": partial,
        "ex": ex,
        "exM": ex_m,
        "hasLastBase": bool(len({r["ym"][:4] for r in ly_rows if r["ym"].startswith(str(y - 1) + "-")})),
        "hasLastSlice": has_last_slice,
    }


def period_label(months) -> str:
    months = sorted(months) if months else list(ALL_MONTHS)
    if len(months) == 12:
        return "全年"
    if len(months) == 1:
        return f"{months[0]}月"
    return f"{len(months)}个月合计"


def period_range(months) -> str:
    months = sorted(months) if months else list(ALL_MONTHS)
    if len(months) == 12:
        return "1–12月"
    if len(months) == 1:
        return f"{months[0]}月"
    return "、".join(str(m) for m in months) + "月"


# ---------------------------------------------------------------- 文字总结
def _dg(v) -> str:
    """给数字/文字加涨跌色（整段属性形式，用于 <b{_dg(x)}>）。"""
    if v is None:
        return ""
    cls = "up" if v > 0 else ("down" if v < 0 else "")
    return f' class="{cls}"' if cls else ""


def _cls(v) -> str:
    """只返回类名（用于 class="num{_cls(x)}"）。

    2026-11-28 修复：归因表曾把 _dg 的整段属性拼进 class，产出
    class="num class="up"" 这种非法结构，浏览器只保留第一个 class，
    首屏（无 JS/render 前）涨跌色整列丢失，js 重算后又变回有色——同一个表
    首屏与筛选后视觉不一致。需要「属性形式」用 _dg，需要「类名」用 _cls。
    """
    if v is None:
        return ""
    return " up" if v > 0 else (" down" if v < 0 else "")


def sum_box(lines, kicker: str = "本期摘要") -> str:
    """批次2：默认只显示前 2 段，其余收进 details；与 template.html 的 sumBox 逐字符镜像。"""
    clean = [t for t in lines if t]
    head, rest = clean[:2], clean[2:]
    body = "".join(f"<p>{t}</p>" for t in head)
    more = ""
    if rest:
        rb = "".join(f"<p>{t}</p>" for t in rest)
        more = (f'<details class="sum-more"><summary>展开全部 {len(rest)} 条</summary>'
                f'<div class="sum-bd">{rb}</div></details>')
    return (f'<div class="sec-sum"><div class="sum-hd">{kicker}</div>'
            f'<div class="sum-main"><div class="sum-bd">{body}</div>{more}</div></div>')


def s1_summary(k, year: str, months, cut=None, prov_note: bool = False,
               nat_cur: float = 0.0, nat_acc: float = 0.0) -> list[str]:
    """01 年度整体数据 —— 规模 / 达成 / 累计 / 可比口径。

    筛选省份/大区时目标仍是全国口径，摘要里不再写达成率，改写「占全国比重」，
    否则会出现「11 月目标达成 7.6%，尚差 415.9 万」这种必然被误读的句子。
    """
    pl = period_label(months)
    _ms = sorted(months) if months else list(ALL_MONTHS)
    tgt_name = "全年目标" if len(_ms) == 12 else ("整月目标" if len(_ms) == 1 else "区间目标")
    out = []

    seg = [f"{pl}销售额 <b>{fmt_wan(k['curM'])}</b>"]
    if k["momRate"] is not None:
        seg.append(f"环比 <b{_dg(k['momRate'])}>{fmt_pct_sign(k['momRate'])}</b>"
                   f"（{fmt_wan_signed_f(k['momDiff'])}）")
    if k["yoyRate"] is not None:
        seg.append(f"同比 <b{_dg(k['yoyRate'])}>{fmt_pct_sign(k['yoyRate'])}</b>"
                   f"（{fmt_wan_signed_f(k['yoyDiff'])}）")
        # 月度同比被停售渠道压着，只报一个 +9.1% 会被当成存量增速（存量其实 +18.6%）
        exm = k.get("exM") or {}
        if exm.get("rate") is not None and k["lastY"] and (k["lastY"] - exm["last"]) > 10000:
            seg.append(f"剔除停售渠道后 <b>{fmt_pct_sign(exm['rate'])}</b>")
    txt = "，".join(seg) + "。"
    if prov_note and nat_cur > 0:
        txt += (f"已筛省份，占全国{pl}销售额 <b>{k['curM'] / nat_cur * 100:.1f}%</b>"
                f"（全国 {fmt_wan(nat_cur)}）；目标为全国口径，本段不作达成比较。")
    elif k["rateM"] is not None:
        gap = k["curM"] - k["tgtM"]
        _rmp, _gmp, _tmp = k.get("rateMPace"), k.get("gapMPace"), k.get("tgtMPace")
        if _rmp is not None:
            # 当月没跑完时，唯一有意义的达成结论是「对着进度目标」：
            # 450 万整月目标 − 365.5 万缺口会被读成本月崩了，实际按 6/31 天折算只差 2.6 万。
            txt += (f"{pl}目标达成 <b>{fmt_pct(k['rateM'])}</b>（{tgt_name} {fmt_wan(k['tgtM'])}）；"
                    f"按时间进度折算，进度目标 {fmt_wan(_tmp)}，已完成 "
                    f"<b>{fmt_pct(_rmp)}</b>，"
                    f"{'超出' if _gmp >= 0 else '尚差'} <b>{fmt_wan(abs(_gmp))}</b>。")
        else:
            # 批次2：差额去掉红绿 class，让本段红绿强调不超过 2 个（环比 / 同比），其余走次级色
            txt += (f"{pl}目标达成 <b>{fmt_pct(k['rateM'])}</b>，"
                    f"{'超出' if gap >= 0 else '尚差'} <b>{fmt_wan(abs(gap))}</b>。")
    out.append(txt)

    seg2 = [f"1–{k['maxM']} 月累计 <b>{fmt_wan(k['acc'])}</b>"]
    if prov_note and nat_acc > 0:
        seg2.append(f"占全国累计 <b>{k['acc'] / nat_acc * 100:.1f}%</b>"
                    f"（全国 {fmt_wan(nat_acc)}）")
    elif k["accRate"] is not None:
        _pg = ((k["accRate"] - k["pace"]) * 100
               if (k.get("accRate") is not None and k.get("pace") is not None) else None)
        seg2.append(f"年度目标达成 <b>{fmt_pct(k['accRate'])}</b>（时间进度 {fmt_pct(k['pace'])}"
                    + (f"，{'领先' if _pg > 0 else '落后'} {abs(_pg):.1f} 个点"
                       if (_pg is not None and abs(_pg) >= 3) else "")
                    + "）")
    if k["accRateYoY"] is not None:
        seg2.append(f"累计同比 <b{_dg(k['accDiff'])}>{fmt_pct_sign(k['accRateYoY'])}</b>"
                    f"（{fmt_wan_signed_f(k['accDiff'])}）")
    out.append("，".join(seg2) + "。")

    ex = k.get("ex") or {}
    if ex.get("rate") is not None and ex.get("channels"):
        # 累计可比与「本月可比」必须分开说：2026-12 页面上并排列出
        # 「本月剔除停售 -11.1%」和「累计可比 +44.6%」，读者只会读成自相矛盾。
        # 两者其实都对——存量渠道年初在涨、单月已转跌，这正是最该讲清的落差。
        _mr = (k.get("exM") or {}).get("rate")
        if _mr is not None and len(months) == 1:
            _trend = ("存量渠道本月仍在增长" if _mr >= 0 else
                      ("存量渠道本月已转跌，累计增长来自年初" if ex["rate"] > 0
                       else "存量渠道本月继续下滑"))
            out.append(f"剔除已关闭渠道（{'、'.join(ex['channels'])}）后，累计可比同比 "
                       f"<b{_dg(ex['diff'])}>{fmt_pct_sign(ex['rate'])}</b>"
                       f"（{fmt_wan_signed_f(ex['diff'])}）；本月单月可比 "
                       f"<b{_dg(_mr)}>{fmt_pct_sign(_mr)}</b>，{_trend}。")
        else:
            out.append(f"剔除已关闭渠道（{'、'.join(ex['channels'])}）后，可比口径同比 "
                       f"<b{_dg(ex['diff'])}>{fmt_pct_sign(ex['rate'])}</b>，"
                       f"可比增长 {fmt_wan_signed_f(ex['diff'])}，这才是当前在售渠道的真实增速。")
    if k.get("partial"):
        p = k["partial"]
        # 口径红线：当月只录到第 N 天，绝不能用「6 天 ÷ 整月均值」得出 16% 这种数字，
        # 一律换成人均等的日均（本期日均 ÷ 近 N 个月日均），并给出按进度折算的达成率。
        _cd, _ad, _d, _ds = p.get("curDay"), p.get("avgDay"), p.get("day"), p.get("days")
        if _cd and _ad:
            out.append(f"注意：{p['m']} 月只录到 {_d} 日（{_d}/{_ds} 天），当前 "
                       f"{fmt_wan(p['cur'])} 折算日均 {fmt_wan(_cd)}；近 {p['n']} 个月日均 "
                       f"{fmt_wan(_ad)}，本期为 {_cd / _ad * 100:.0f}%。"
                       f"同比、环比均按「同日期」对齐（只比去年 / 上月的 1–{_d} 日），不受影响。")
        else:
            out.append(f"注意：{p['m']} 月数据可能尚未同步完整（仅为整月均值的 "
                       f"{p['cur'] / p['avg'] * 100:.0f}%），达成率会偏低，建议先看上一月。")
    return out


def s2_summary(totals, months, cut=None, k=None, year: str | None = None) -> list[str]:
    """02 销售走势 —— 峰值 / 谷值 / 最新月节奏。

    最新月通常只统计到月中，直接和整月比会得出「暴跌」的假象：
    峰谷比较只取完整月，最新月的节奏一律用按日对齐的环比（k.momRate）。
    """
    sel = sorted(months) if months else list(ALL_MONTHS)
    total_year = sum(totals)
    inprog = None
    # 只有「所选年份的截止月」才算进行中；2025-12 是完整历史月，不能被 2026-12 的
    # 截止日 18 号误判成「12 月仍在进行中」从峰谷比较里踢出去。
    if (cut and cut.get("ym") and cut.get("day") and cut.get("daysInMonth")
            and cut["day"] < cut["daysInMonth"]
            and (year is None or str(cut["ym"]).startswith(str(year) + "-"))):
        inprog = int(cut["ym"][5:7])
    present = [(i + 1, v) for i, v in enumerate(totals) if v > 0]
    if not present:
        return ["当前筛选条件下没有销售数据。"]

    pool = [(m, v) for m, v in present if m != inprog] or present
    out = []
    total_lbl = (f"年内累计（截至 {inprog} 月 {cut['day']} 日）" if inprog else "全年累计")
    if len(pool) >= 3:
        peak = max(pool, key=lambda x: x[1])
        low = min(pool, key=lambda x: x[1])
        txt = (f"{total_lbl} <b>{fmt_wan(total_year)}</b>，"
               f"{peak[0]} 月最高 <b>{fmt_wan(peak[1])}</b>（占 {peak[1] / total_year * 100:.0f}%），"
               f"{low[0]} 月最低 <b>{fmt_wan(low[1])}</b>")
        if low[1] > 0:
            # 「峰谷差 1.4 倍」会被读成「差 140%」，实际是峰值比谷值高 36%
            txt += f"，峰谷相差 {(peak[1] / low[1] - 1) * 100:.0f}%"
        txt += "。"
        if inprog:
            txt += f"（{inprog} 月仍在进行中，未参与峰谷比较）"
        out.append(txt)
    else:
        out.append(f"{total_lbl} <b>{fmt_wan(total_year)}</b>。")

    m = sel[-1]
    cur = totals[m - 1]
    sel_total = sum(totals[x - 1] for x in sel)
    # 只选一个月时，「区间合计」和「最新月」是同一个数，原来会写成
    # 「所选区间（11月）合计 457.9 万，最新 11 月 457.9 万」——同一句话里报两遍
    if len(sel) == 1:
        seg = [f"{m} 月 <b>{fmt_wan(cur)}</b>"]
    else:
        seg = [f"所选区间（{period_range(sel)}）合计 <b>{fmt_wan(sel_total)}</b>",
               f"最新 {m} 月 <b>{fmt_wan(cur)}</b>"]
    if k and k.get("momRate") is not None:
        lbl = "环比"
        if k.get("momAligned") and len(sel) == 1:
            lbl = f"环比（按日对齐，比较上月 1–{k['momPrevDay']} 日）"
        seg.append(f"{lbl} <b{_dg(k['momRate'])}>{fmt_pct_sign(k['momRate'])}</b>"
                   f"（{fmt_wan_signed_f(k['momDiff'])}）")
    elif m >= 2 and totals[m - 2] > 0:
        d = cur - totals[m - 2]
        seg.append(f"比 {m - 1} 月 "
                   f"<b{_dg(d)}>{fmt_pct_sign(d / totals[m - 2])}</b>（{fmt_wan_signed_f(d)}）")
    out.append("，".join(seg) + "。")

    comp = [x for x in sel if x != inprog and totals[x - 1] > 0]
    trio = comp[-3:]
    if len(trio) == 3:
        a, b, c = totals[trio[0] - 1], totals[trio[1] - 1], totals[trio[2] - 1]
        trend = "连续上行" if b > a and c > b else ("连续回落" if b < a and c < b else "高位震荡")
        tag = "近三个完整月" if inprog else "近三个月"
        parts = "、".join(f"{x} 月 {fmt_wan(totals[x - 1])}" for x in trio)
        out.append(f"{tag} {parts}，走势{trend}。")
    return out


def s3_summary(s_ch, t_ch, s_ca, t_ca, chs_filter) -> list[str]:
    """03 渠道 / 品类 —— 头部集中度、增长引擎、拖累项。"""
    out = []
    for label, series, scopes in (("渠道", s_ch, "全渠道"), ("品类", s_ca, "所选渠道")):
        if not series:
            continue
        top = series[0]
        # 渠道表的占比恒以全渠道为分母（该表不随渠道筛选缩小），写清分母避免被误读为「占所选渠道」
        seg = [f"{label}上 <b>{esc(top['name'])}</b> 以 <b>{fmt_wan(top['s'])}</b> 居首"
               f"（占{scopes} {fmt_pct(top['share'])}）"]
        # 已停售渠道本期销售额为 0，它的「同比 -32.4 万」必然排在最前；
        # 那是主动关停而不是经营下滑，把它当「下滑最多」会和下一段「已停售渠道合计拉低」自相矛盾。
        cand = [r for r in series if r.get("dYoy") is not None and not r.get("gone")]
        spec_note = ""
        if cand:
            best = max(cand, key=lambda r: r["dYoy"])
            worst = min(cand, key=lambda r: r["dYoy"])
            # 规格换代：同一品名的一升一降不能各报一半，否则会读成「230g 需求崩塌」。
            # 2026-12 实测：香菇酱 230g -21.4 万、招牌 168g +4.9 万，其实是同一条产品的换代；
            # 只报单规格会得出「主力品类腰斩」的错误结论，各规格合计才是真实经营结果。
            if label == "品类" and worst["dYoy"] < -10000:
                _bw = spec_base(worst["name"])
                grp = [r for r in cand if spec_base(r["name"]) == _bw]
                ups = [r for r in grp if r["dYoy"] > 10000 and r["name"] != worst["name"]]
                if _bw and len(grp) >= 2 and ups:
                    up = max(ups, key=lambda r: r["dYoy"])
                    gd = sum(r["dYoy"] for r in grp)
                    spec_note = (f"{esc(_bw)}换代：{esc(worst['name'])} "
                                 f"{fmt_wan_signed_f(worst['dYoy'])} 退出、{esc(up['name'])} "
                                 f"{fmt_wan_signed_f(up['dYoy'])} 承接，各规格合计 "
                                 f"{fmt_wan_signed_f(gd)}——是换代不是单一规格需求崩塌")
            # 小于 1 万的波动不写进摘要，否则会出现「下滑最多的是 淘宝农场 -0.4 万」
            if best["dYoy"] > 10000 and best["name"] != top["name"]:
                seg.append(f"同比增量最大的是 {esc(best['name'])}"
                           f"（{fmt_wan_signed_f(best['dYoy'])}）")
            if worst["dYoy"] < -10000 and not spec_note:
                seg.append(f"下滑最多的是 {esc(worst['name'])}"
                           f"（{fmt_wan_signed_f(worst['dYoy'])}）")
        if spec_note:
            seg.append(spec_note)
        out.append("，".join(seg) + "。")
    if s_ch:
        gone = [r for r in s_ch if r.get("gone")]
        if gone:
            gs = sum(r["dYoy"] for r in gone)
            gnames = "、".join(esc(r["name"]) for r in gone)
            # 本月渠道尚未录全时，把「本期 0」写成「已停售」会踩措辞红线：
            # 2026-12 小象超市上月还有 81.2 万，只是本月还没录，不是停售。
            if MONTH_PARTIAL:
                out.append(f"去年同期有销售、本期为 0 的渠道 {len(gone)} 个（{gnames}），"
                           f"合计拉低 {fmt_wan_signed_f(gs)}；本月渠道尚未录全，暂不判退出，"
                           f"该差额已计入表中各渠道同比，不是数据错误。")
            else:
                out.append(f"已停售渠道 {len(gone)} 个（{gnames}），"
                           f"合计拉低 {fmt_wan_signed_f(gs)}；"
                           f"这就是表中各渠道同比加总与总额同比之间的差额，不是数据错误。")
        top5 = sum(r["s"] for r in s_ch[:5])
        out.append(f"渠道结构：前 5 个渠道合计 {fmt_wan(top5)}，"
                   f"占全渠道 {fmt_pct(top5 / t_ch if t_ch else 0)}；"
                   f"头部集中度高意味着单渠道波动会直接放大到整体，需重点盯第一渠道的排期与库存。")
    return out


def s4_summary(s_pv, t_pv, s_it, t_it) -> list[str]:
    """04 省份 / 品项 —— 头部省份、增长/下滑省份、头部品项、增长品项。"""
    out = []
    if s_pv:
        top = s_pv[0]
        top5 = sum(r["s"] for r in s_pv[:5])
        if len(s_pv) > 5:
            head_txt = (f"省份上 <b>{esc(top['name'])}</b> 以 <b>{fmt_wan(top['s'])}</b> 居首"
                        f"（占 {fmt_pct(top['share'])}），前 5 省合计 {fmt_wan(top5)}、"
                        f"占 {fmt_pct(top5 / t_pv if t_pv else 0)}。")
        else:
            head_txt = (f"省份上 <b>{esc(top['name'])}</b> 以 <b>{fmt_wan(top['s'])}</b> 居首"
                        f"（占 {fmt_pct(top['share'])}），当前 {len(s_pv)} 个省合计 "
                        f"{fmt_wan(top5)}。")
        out.append(head_txt)
        cand = [r for r in s_pv if r.get("dYoy") is not None]
        if cand:
            best = max(cand, key=lambda r: r["dYoy"])
            worst = min(cand, key=lambda r: r["dYoy"])
            seg = []
            named = set()
            if best["dYoy"] > 0:
                seg.append(f"增长最多的是 {esc(best['name'])}（{fmt_wan_signed_f(best['dYoy'])}）")
                named.add(best["name"])
            if worst["dYoy"] < 0 and worst["name"] not in named:
                seg.append(f"下滑最多的是 {esc(worst['name'])}（{fmt_wan_signed_f(worst['dYoy'])}）")
                named.add(worst["name"])
            if seg:
                rest_rows = [r for r in cand if r["name"] not in named]
                txt = "，".join(seg)
                if rest_rows:
                    resid = sum(r["dYoy"] for r in rest_rows)
                    txt += f"；其余 {len(rest_rows)} 个省合计 {fmt_wan_signed_f(resid)}"
                out.append(txt + "。")
    if s_it:
        # 03 已报过「品类第一」，这里改报品项集中度，避免两处报同一个数字
        top5_it = sum(r["s"] for r in s_it[:5])
        sh5 = top5_it / t_it if t_it else 0
        if len(s_it) > 5:
            out.append(f"品项上 前 5 个品项合计 <b>{fmt_wan(top5_it)}</b>、占 {fmt_pct(sh5)}，"
                       f"其余 {len(s_it) - 5} 个品项贡献 {fmt_pct(1 - sh5)}。")
        else:
            out.append(f"品项上 共 {len(s_it)} 个品项，合计 <b>{fmt_wan(t_it)}</b>"
                       f"（前 {min(5, len(s_it))} 项占 {fmt_pct(sh5)}）。")
        cand = [r for r in s_it if r.get("dYoy") is not None]
        if cand:
            ups = sorted(cand, key=lambda r: -r["dYoy"])[:3]
            downs = sorted(cand, key=lambda r: r["dYoy"])[:2]
            up_txt = "、".join(f"{esc(r['name'])}（{fmt_wan_signed_f(r['dYoy'])}）"
                              for r in ups if r["dYoy"] > 0)
            dn_txt = "、".join(f"{esc(r['name'])}（{fmt_wan_signed_f(r['dYoy'])}）"
                              for r in downs if r["dYoy"] < 0)
            seg = []
            if up_txt:
                seg.append(f"增量前三：{up_txt}")
            if dn_txt:
                seg.append(f"拖累前二：{dn_txt}")
            if seg:
                out.append("；".join(seg) + "。")
    return out


# ---------------------------------------------------------------- P5 增长归因
def pair_map(rows, year: str, sel_months, chs, ows, provs, fields=("pv", "it"), target=None):
    """按 fields 汇总指定月份区间的销售额（默认 省份×品项，可加渠道）。"""
    pre = f"{year}-"
    cs = set(chs) if chs else None
    os_ = set(ows) if ows else None
    gs = set(provs) if provs else None
    sel = set(sel_months)
    out = target if target is not None else defaultdict(float)
    for r in rows:
        ym = r["ym"]
        if not ym.startswith(pre):
            continue
        if int(ym[5:7]) not in sel:
            continue
        if cs and r["ch"] not in cs:
            continue
        if os_ and r["ow"] not in os_:
            continue
        if gs and r["pv"] not in gs:
            continue
        out[tuple(r[f] for f in fields)] += r["s"]
    return out


def attr_data(rows, ly_rows, year, months, chs, ows, provs, basis="yoy",
              pm_rows=None, cut=None):
    """省份 × 品项 双向增长归因。

    统一用「增减额」而不是百分比分解，多品项相加恰好等于总增减，
    因此每个省份的贡献额加起来＝全省增量，不会出现百分比凑不满的问题。
    """
    months = sorted(months) if months else list(ALL_MONTHS)
    sel = set(months)

    # 一次扫描同时产出「省份×品项×渠道」，再在内存里折叠成三层视图：
    # 省份×品项（归因表）、省份×渠道（省份下滑归因）、品项×渠道（单品依赖归因）。
    # 多扫一遍的代价换来所有结论都能直接落到渠道，不用再写「需确认」。
    cur3 = pair_map(rows, year, sel, chs, ows, provs, fields=("pv", "it", "ch"))
    base3 = defaultdict(float)
    if basis == "mom":
        src = pm_rows if pm_rows is not None else rows
        for is_py, m in prev_window(months):
            y = str(int(year) - 1) if is_py else year
            pair_map(src, y, {m}, chs, ows, provs, fields=("pv", "it", "ch"), target=base3)
    else:
        ly = ly_rows if ly_rows is not None else rows
        pair_map(ly, str(int(year) - 1), sel, chs, ows, provs,
                 fields=("pv", "it", "ch"), target=base3)

    # 没有基期数据（如 2025 年没有 2024 年明细）：不能把「本期 − 0」当成同比增长，
    # 否则会把全年 6680 万全部画成「同比增量」并编出「增长由某省拉动」的假结论。
    if not base3:
        tot_c0 = sum(cur3.values())
        return {"basis": basis, "hasBase": False,
                "total": {"cur": tot_c0, "base": 0.0, "diff": 0.0, "rate": None,
                          "grossUp": 0.0, "grossDown": 0.0},
                "prov": [], "item": [], "cell": {},
                "prov_ch": {}, "item_ch": {}, "pi_ch": {}}

    cur, base = defaultdict(float), defaultdict(float)
    buckets = ({}, {}, {})          # 省份×渠道 / 品项×渠道 / (省份,品项)×渠道

    def bump(store: dict, key, ch: str, c: float, b: float):
        slot = store.setdefault(key, {})
        v = slot.setdefault(ch, [0.0, 0.0])
        v[0] += c
        v[1] += b

    for k in set(cur3) | set(base3):
        c, b = cur3.get(k, 0.0), base3.get(k, 0.0)
        pv, it, ch = k
        cur[(pv, it)] += c
        base[(pv, it)] += b
        bump(buckets[0], pv, ch, c, b)
        bump(buckets[1], it, ch, c, b)
        bump(buckets[2], f"{pv}\u0001{it}", ch, c, b)

    def ch_list(raw: dict) -> list:
        out = [{"ch": c, "cur": v[0], "base": v[1], "diff": v[0] - v[1]}
               for c, v in raw.items() if v[0] or v[1]]
        out.sort(key=lambda d: -d["diff"])
        return out

    prov_ch, item_ch, pi_ch = [{k2: ch_list(v) for k2, v in b.items()} for b in buckets]

    prov_cur, prov_base = defaultdict(float), defaultdict(float)
    item_cur, item_base = defaultdict(float), defaultdict(float)
    prov_items, item_provs = defaultdict(list), defaultdict(list)
    cell = {}
    for k in set(cur) | set(base):
        c, b = cur.get(k, 0.0), base.get(k, 0.0)
        d = c - b
        cell[k] = d
        pv, it = k
        prov_cur[pv] += c
        prov_base[pv] += b
        item_cur[it] += c
        item_base[it] += b
        if d:
            prov_items[pv].append((it, d))
            item_provs[it].append((pv, d))

    tot_c = sum(prov_cur.values())
    tot_b = sum(prov_base.values())
    tot_d = tot_c - tot_b

    # ---- 渠道注脚：(省,品项) 这一格的变动主要来自哪个渠道 ----------------
    # 「安徽 +18.9 万」如果只写品项名，会被读成「仲景香菇酱自己在长」，
    # 实际是闪购特渠新开 +18.4 万——一个要加投、一个要查产品，动作完全不同。
    def ch_note(d: dict) -> str:
        ch, cur, base, diff = d["ch"], d["cur"], d["base"], d["diff"]
        if base <= 0:
            return f"{ch} 新开"
        if cur <= 0:
            return f"{ch} {'本期无数据' if MONTH_PARTIAL else '停供'}"
        # 基期只有几千块时百分比会飙到 +900%，读起来像异常，实际就是「从无到有」
        if base < max(5000.0, cur * 0.25):
            return f"{ch} 新开"
        return f"{ch} {'缩量' if diff < 0 else '放量'} {abs(diff / base) * 100:.0f}%"

    pi_note = {}
    for _pv, _lst in prov_items.items():
        for _it, _dv in _lst:
            _ds = pi_ch.get(f"{_pv}\u0001{_it}") or []
            if not _ds:
                continue
            _main = max(_ds, key=lambda d: abs(d["diff"]))
            # 只有「这一个渠道就解释了该格大部分变动」才写；
            # 否则一行挂三个渠道名，读者反而找不到重点
            if abs(_main["diff"]) < max(10000.0, abs(_dv) * 0.5):
                continue
            pi_note[f"{_pv}\u0001{_it}"] = ch_note(_main)

    def build(cur_s, base_s, detail, n_up=5, n_dn=5, use_note=False):
        out = []
        for nm in cur_s:
            c, b = cur_s[nm], base_s.get(nm, 0.0)
            d = c - b
            pairs = sorted(detail.get(nm, []), key=lambda x: (-x[1], x[0]))
            all_up = [(n, v) for n, v in pairs if v > 0]
            all_dn = sorted([(n, v) for n, v in pairs if v < 0], key=lambda x: x[1])
            ups, downs = all_up[:n_up], all_dn[:n_dn]
            # 渠道注脚单独放一张表，不动 ups/downs 的元组结构——
            # 改成三元组会连累 attr_summary 等十几处解包。
            # 只给「增长第一名 / 下滑第一名」各挂一个：每个 chip 都挂会让桌面端
            # 每行只放得下一个 chip，表格高度接近翻倍。
            notes = {}
            if use_note and pi_note:
                for _lst in (ups, downs):
                    if not _lst:
                        continue
                    _top = max(_lst, key=lambda x: abs(x[1]))
                    # 省份行 nm=省/n=品项，品项行 nm=品项/n=省，两个方向查同一张表
                    _nt = (pi_note.get(f"{nm}\u0001{_top[0]}")
                           or pi_note.get(f"{_top[0]}\u0001{nm}"))
                    if _nt:
                        notes[_top[0]] = _nt
            # 被截掉的部分单独留合计：chips 上写「其余 N 项 ±X万」，
            # 读者拿它和行值一对就能算平，不用自己去猜差额去了哪
            out.append({
                "name": nm, "cur": c, "base": b, "diff": d,
                "rate": (d / b) if b > 0 else None,
                "contrib": None,
                "ups": ups, "downs": downs, "notes": notes,
                "restUp": [max(0, len(all_up) - len(ups)),
                           sum(v for _, v in all_up[len(ups):])],
                "restDn": [max(0, len(all_dn) - len(downs)),
                           sum(v for _, v in all_dn[len(downs):])],
                "n_up": len(all_up), "n_dn": len(all_dn),
            })
        out.sort(key=lambda r: (-abs(r["diff"]), r["name"]))
        return out

    prov_rows = build(prov_cur, prov_base, prov_items, use_note=True)
    # 品项表 chip 已经是省份、且 04 有「品项×渠道」，再挂渠道会把表格撑高一倍又不增信息
    item_rows = build(item_cur, item_base, item_provs)
    # 占比用「同向合计」做分母：增长项 ÷ 全部增长项、下滑项 ÷ 全部下滑项，
    # 否则总增减接近 0 时会出现 +253% 这种没法读的数
    for rows_ in (prov_rows, item_rows):
        gu = sum(r["diff"] for r in rows_ if r["diff"] > 0)
        gd = sum(r["diff"] for r in rows_ if r["diff"] < 0)
        for r in rows_:
            d = r["diff"]
            if d > 0 and gu:
                r["contrib"] = d / gu
            elif d < 0 and gd:
                r["contrib"] = d / gd

    return {
        "basis": basis,
        "hasBase": True,
        "total": {"cur": tot_c, "base": tot_b, "diff": tot_d,
                  "rate": (tot_d / tot_b) if tot_b > 0 else None,
                  "grossUp": sum(r["diff"] for r in prov_rows if r["diff"] > 0),
                  "grossDown": sum(r["diff"] for r in prov_rows if r["diff"] < 0)},
        "prov": prov_rows,
        "item": item_rows,
        "cell": cell,
        "prov_ch": prov_ch,
        "item_ch": item_ch,
        "pi_ch": pi_ch,
    }


def _chips(pairs, cls, empty="—", rest_n: int = 0, rest_sum: float = 0.0,
           notes=None) -> str:
    if not pairs and not rest_n:
        return f'<span class="at-none">{empty}</span>'
    # 每行最多 2 个 chip，其余折成「其余 N 项 ±X万」——原来的「+N」没人看得懂，
    # 而且 chips 加总必须能对上本行增减，否则读者会怀疑数据缺了一块
    MAX = 2
    head, tail = pairs[:MAX], pairs[MAX:]
    out = ""
    for n, v in head:
        # notes：渠道注脚（「闪购特渠 新开」）。没有它，「安徽 +18.9 万」会被
        # 读成本品项自己在长，而实际动作是「渠道新开，该加投」
        note = (notes or {}).get(n, "")
        out += (f'<span class="at-chip {cls}">{esc(n)}<b>{fmt_wan_signed_f(v)}</b>'
                + (f'<i class="at-ch">{esc(note)}</i>' if note else "")
                + '</span>')
    rest = len(tail) + int(rest_n or 0)
    if rest > 0:
        s = sum(v for _, v in tail) + (rest_sum or 0.0)
        # 「其余 N 项」是很多行真正的最大驱动（如山东 +21.8 万），底色保持中性灰
        # 表示「这是合计值」，但数字必须跟着涨跌染色，否则最大的一块看起来像脚注
        out += (f'<span class="at-chip more {cls}">其余 {rest} 项'
                f'<b>{fmt_wan_signed_f(s)}</b></span>')
    return out


def _short_item(name: str) -> str:
    s = name[2:] if name.startswith("仲景") else name
    for suf in ("/瓶", "/袋", "/包", "/盒"):
        s = s.replace(suf, "")
    return s if len(s) <= 11 else s[:10] + "…"


def _heat_style(v: float, mx: float, dim: bool = False) -> str:
    # |Δ| < 500 元的格子按 0 处理：否则会出现「▼0.0万」还带浅绿底的噪音格
    if abs(v) < 500 or not mx:
        return ""
    # 批次3B：alpha 0.08+0.55x → 0.12+0.60x，上限 0.72；与 template.html heatStyle 逐字符一致
    a = 0.12 + 0.60 * min(1.0, abs(v) / mx)
    if dim:
        # 停售行（本期已无销售）：保留色相说明方向，强度压到 40%。
        # 与行头灰字、行尾「停售」标记语义一致，不再让整列高饱和绿格盖过
        # 「在售渠道其实在涨、合计被停售行拉低」这个结论。
        a *= 0.40
    rgb = "226,61,61" if v > 0 else "18,161,80"
    return f"background:rgba({rgb},{a:.2f})"


def attr_summary(attr, months, basis="yoy") -> list[str]:
    tot = attr["total"]
    lbl = "同比" if basis == "yoy" else "环比"
    if not attr.get("hasBase", True):
        return [f"缺少上年同期数据，无法计算{lbl}归因（切换到有基期的月份或补齐历史数据后自动生效）。"]
    if not attr["prov"]:
        return ["当前筛选条件下没有可归因的数据。"]
    out = [f"本期合计{lbl} <b{_dg(tot['diff'])}>{fmt_wan_signed_f(tot['diff'])}</b>"
           f"（{fmt_pct_sign(tot['rate'])}）。"]

    provs = attr["prov"]
    ups = [r for r in provs if r["diff"] > 0][:3]
    if ups:
        txt = "、".join(f"{esc(r['name'])}（{fmt_wan_signed_f(r['diff'])}"
                       + (f"，占正向增量合计 {r['contrib'] * 100:.0f}%"
                          if r["contrib"] is not None and r["diff"] > 0 else "")
                       + "）" for r in ups)
        out.append(f"省份侧：{txt}贡献了主要增量。")
    dns = sorted(provs, key=lambda r: r["diff"])
    if dns and dns[0]["diff"] < 0:
        r = dns[0]
        behind = "、".join(f"{esc(n)} {fmt_wan_signed_f(v)}" for n, v in r["downs"][:2]) or "多点小幅下滑"
        if len(r["downs"]) > 2:
            rest = sum(v for _, v in r["downs"][2:])
            behind += f"，其余 {len(r['downs']) - 2} 项 {fmt_wan_signed_f(rest)}"
        ch = prov_channel_hint((attr.get("prov_ch") or {}).get(r["name"]))
        out.append(f"{esc(r['name'])} 是最大缺口（{fmt_wan_signed_f(r['diff'])}），"
                   f"主要拖累来自 {behind}" + (f"；渠道上 {ch}" if ch else "") + "。")

    items = attr["item"]
    item_diff = {r["name"]: r["diff"] for r in items}
    iups = [r for r in items if r["diff"] > 0][:2]
    if iups:
        txt = "；".join(f"{esc(r['name'])} {fmt_wan_signed_f(r['diff'])}"
                       + (f"（主要来自 {'、'.join(esc(n) for n, _ in r['ups'][:2])}）" if r["ups"] else "")
                       for r in iups)
        out.append(f"品项侧：{txt}。")
    idns = sorted(items, key=lambda r: r["diff"])
    if idns and idns[0]["diff"] < 0:
        r = idns[0]
        where = "、".join(f"{esc(n)} {fmt_wan_signed_f(v)}" for n, v in r["downs"][:2]) or "分散在多个省份"
        if len(r["downs"]) > 2:
            rest = sum(v for _, v in r["downs"][2:])
            where += f"，其余 {len(r['downs']) - 2} 省 {fmt_wan_signed_f(rest)}"
        out.append(f"{esc(r['name'])} 下滑最多（{fmt_wan_signed_f(r['diff'])}），集中在 {where}。")

    solo = [r for r in provs if r["diff"] > 0 and r["ups"] and r["ups"][0][1] / r["diff"] >= 0.6]
    if solo:
        r = solo[0]
        nm_item = r["ups"][0][0]
        story = solo_item_story(attr, r["name"], nm_item, r["diff"], item_diff.get(nm_item, 0.0))
        _up = r["ups"][0][1]
        # 单品增量超过本省净增（其余品项在跌）时，不能写「183% 由单一品项带来」——
        # 超过 100% 的占比没有含义，会被读成算错。改成「净增 X 全部来自该单品，其余合计 -Y」。
        if _up > r["diff"] * 1.0001:
            head = (f"增量集中：{esc(r['name'])} 净增 {fmt_wan(r['diff'])}，全靠单一品项 "
                    f"{esc(nm_item)} {fmt_wan_signed_f(_up)}，其余品项合计 "
                    f"{fmt_wan_signed_f(r['diff'] - _up)}。")
        else:
            head = (f"增量集中：{esc(r['name'])} 的增量 {fmt_wan(r['diff'])} 中，"
                    f"{_up / r['diff'] * 100:.0f}% 由单一品项 {esc(nm_item)} 带来。")
        out.insert(1, head + (story + "。" if story else ""))
    return out


def headline_conclusion(attr, months, basis, k) -> str:
    """风险优先：未达标先讲缺口与最大拖累；达标时给「谁拉动、谁拖累」的确定结论。
    与 template.html 的 headlineConclusion 同口径。"""
    if not attr.get("hasBase", True):
        return "缺少上年同期数据，暂无法做同比归因；可切换到有基期的月份查看环比。"
    provs = attr.get("prov") or []
    dn = min((r for r in provs if r["diff"] < 0), key=lambda r: r["diff"], default=None)
    tgt = k.get("tgtM")
    # 筛了省份/大区时目标仍是全国口径（目标表不含省份），拿省内额比全国目标会得出
    # 「山东较进度目标尚差 185.8 万」这种错误头条；改为只讲增量由谁拉动、最大拖累在哪。
    gap = (k["curM"] - tgt) if (tgt and k.get("rateM") is not None and not k.get("provScoped")) else None
    if gap is not None and gap < 0:
        # 当月没跑完时，「距月度目标还差 365.5 万」是拿 6 天比整月，必然吓人；
        # 有进度目标就改说「较进度目标」的差，整月缺口退到括号里做背景。
        if k.get("gapMPace") is not None:
            _p = k.get("partial") or {}
            _gd = k["gapMPace"]
            txt = (f'较进度目标{"超出" if _gd >= 0 else "尚差"} <b>{fmt_wan(abs(_gd))}</b>'
                   + (f'（已过 {_p.get("day")}/{_p.get("days")} 天，进度目标 '
                      f'{fmt_wan(k["tgtMPace"])}；{"全年目标" if len(sorted(months)) == 12 else ("整月目标" if len(sorted(months)) == 1 else "区间目标")} {fmt_wan(tgt)}）'
                      if _p.get("day") else ""))
        else:
            txt = f'距月度目标还差 <b>{fmt_wan(abs(gap))}</b>'
        if dn:
            txt += (f'，最大缺口在 <b>{esc(dn["name"])}</b>'
                    f'（<b class="down">{fmt_wan_signed_f(dn["diff"])}</b>')
            ch = prov_channel_hint((attr.get("prov_ch") or {}).get(dn["name"]))
            txt += f'，{ch}' if ch else ""
            txt += "）"
        return txt + "。"
    tot = attr.get("total") or {}
    ups = [r for r in provs if r["diff"] > 0][:2]
    parts = []
    if ups:
        parts.append("增量由 " + "、".join(
            f'<b>{esc(r["name"])}</b>（<b class="up">{fmt_wan_signed_f(r["diff"])}</b>）'
            for r in ups) + " 拉动")
    if dn:
        ch = prov_channel_hint((attr.get("prov_ch") or {}).get(dn["name"]))
        parts.append(f'最大拖累 <b>{esc(dn["name"])}</b>'
                     f'（<b class="down">{fmt_wan_signed_f(dn["diff"])}</b>'
                     + (f"，{ch}" if ch else "") + "）")
    return "；".join(parts) + "。" if parts else ""


def headline_html(k: dict, attr, months, basis: str = "yoy") -> str:
    """批次3C：首屏决策头条——三个本期数字 + 风险优先结论 + 看归因锚点。"""
    concl = headline_conclusion(attr, months, basis, k)
    if k.get("provScoped"):
        mid_i, mid_v = "占全国", fmt_pct(k.get("provShare"))
    else:
        mid_i = "达成率"
        mid_v = "—" if k.get("rateM") is None else fmt_pct(k["rateM"])
    yoy = "—" if k.get("yoyRate") is None else fmt_pct_sign(k["yoyRate"])
    return (
        '<div class="hl-nums">'
        f'<span class="hl-num"><i>本期销售额</i><b>{fmt_wan(k.get("curM") or 0)}</b></span>'
        f'<span class="hl-num"><i>{mid_i}</i><b>{mid_v}</b></span>'
        f'<span class="hl-num"><i>同比</i><b class="{dir_cls(k.get("yoyRate"))}">{yoy}</b></span>'
        '</div>'
        f'<div class="hl-line">{concl}</div>'
        '<a class="hl-go" href="#sec5">看归因 ↓</a>'
    )


# ---------------------------------------------------------------- 渠道归因
def _ch_phrase(d: dict) -> str:
    """单个渠道增减的确定说法：停供 / 缩量 x% / 放量 x% / 新开。"""
    ch, cur, base, diff = esc(d["ch"]), d["cur"], d["base"], d["diff"]
    if base > 0 and cur <= 0:
        word = "本期无数据" if MONTH_PARTIAL else "停供"
        return f"{ch} {word}（去年同期 {fmt_amt(base)} → 0）"
    if base > 0 and cur > 0:
        word = "缩量" if diff < 0 else "放量"
        return f"{ch} {word} {abs((cur - base) / base) * 100:.0f}%（{fmt_wan_signed_f(diff)}）"
    if cur > 0:
        return f"{ch} 新开 {fmt_wan(cur)}"
    return f"{ch} {fmt_wan_signed_f(diff)}"


def chan_mix(cur, ly, pv=None, it=None) -> list:
    """按渠道拆增减（cur/ly 为已过滤好的「本期 / 去年同口径」行），按增减额降序。

    有了它，省份或品项的下滑就能直接落到「哪个渠道停了、哪个渠道缩了几个点」，
    而不是留一句「需确认」让人去猜。
    """
    c, b = defaultdict(float), defaultdict(float)
    for r in cur:
        if (pv is not None and r["pv"] != pv) or (it is not None and r["it"] != it):
            continue
        c[r["ch"]] += r["s"]
    for r in ly:
        if (pv is not None and r["pv"] != pv) or (it is not None and r["it"] != it):
            continue
        b[r["ch"]] += r["s"]
    out = [{"ch": k, "cur": c.get(k, 0.0), "base": b.get(k, 0.0),
            "diff": c.get(k, 0.0) - b.get(k, 0.0)} for k in set(c) | set(b)]
    out.sort(key=lambda x: -x["diff"])
    return out


def chan_by_prov(cur, ly, ch) -> list:
    """某渠道分省增减（按增减额降序）：判断是「区域调整」还是「整体缩量」。"""
    c, b = defaultdict(float), defaultdict(float)
    for r in cur:
        if r["ch"] == ch:
            c[r["pv"]] += r["s"]
    for r in ly:
        if r["ch"] == ch:
            b[r["pv"]] += r["s"]
    out = [{"pv": k, "cur": c.get(k, 0.0), "base": b.get(k, 0.0),
            "diff": c.get(k, 0.0) - b.get(k, 0.0)} for k in set(c) | set(b)]
    out.sort(key=lambda x: -x["diff"])
    return out


def prov_channel_story(cur, ly, pname, prov_diff, nat_cur=None, nat_ly=None) -> str:
    """省份下滑的渠道归因：主因是谁、占缺口多少、谁在补、是区域调整还是真缩量。"""
    if prov_diff >= 0:
        return ""
    ds = chan_mix(cur, ly, pv=pname)
    if not ds:
        return ""
    dn = sorted([d for d in ds if d["diff"] < 0], key=lambda d: d["diff"])
    up = [d for d in ds if d["diff"] > 0]
    if not dn:
        return ""
    main = dn[0]
    s = "主因 " + _ch_phrase(main)
    share = main["diff"] / prov_diff
    if share >= 0.3:
        s += f"，占本省缺口 {share * 100:.0f}%"
    if len(dn) > 1 and dn[1]["diff"] / prov_diff >= 0.12:
        s += "；" + _ch_phrase(dn[1])
    up_sum = sum(d["diff"] for d in up)
    if up and abs(up_sum) / abs(prov_diff) >= 0.01:
        s += (f"；{'、'.join(esc(d['ch']) for d in up[:2])} 合计 "
              f"{fmt_wan_signed_f(up_sum)} 对冲")
    s += "。"

    # 结论：停供的钱是被别的省接走了，还是这个渠道整体在缩
    tot_now = sum(d["cur"] for d in ds) or 1.0
    live = [d for d in ds if d["cur"] / tot_now >= 0.05]
    nat = None
    if nat_cur is not None:
        nat = next((d for d in chan_mix(nat_cur, nat_ly or []) if d["ch"] == main["ch"]), None)
    exited = main["base"] > 0 and main["cur"] <= 0
    if exited and nat is not None:
        if nat["cur"] <= 0:
            s += ("该渠道本期全国均无记录；本月渠道尚未录全，暂不判退出" if MONTH_PARTIAL
                  else "该渠道本期全国均无记录，属整体退出")
        else:
            moved = [d for d in chan_by_prov(nat_cur, nat_ly or [], main["ch"])
                     if d["pv"] != pname and d["diff"] > 0][:2]
            s += f"该渠道整体没缩量（{fmt_wan_signed_f(nat['diff'])}）"
            if moved:
                s += "，同期在 " + "、".join(
                    f"{esc(d['pv'])} {fmt_wan_signed_f(d['diff'])}" for d in moved) + " 放量"
            s += "，属区域调整，不是本省需求下滑"
    else:
        if len(live) <= 1:
            s += f"本省只有 {esc(main['ch'])} 一个主力渠道，没有别的渠道可承接"
        # 与渠道自身的大盘比：是普遍性缩量，还是只有本省在逆势下滑
        if nat and nat["base"] > 0:
            nrate = nat["diff"] / nat["base"]
            if nrate > 0.02:
                s += f"；该渠道整体 {fmt_pct_sign(nrate)}，本省方向与之相反，不是渠道退出"
            elif nrate < -0.02:
                s += f"；该渠道整体 {fmt_pct_sign(nrate)}，属普遍性缩量，非本省独有"
    return s


def prov_channel_hint(dlist) -> str:
    """标题级渠道短语：小象超市停供 / 多多买菜缩量 29%（取缺口最大的那个渠道）。"""
    dn = sorted([d for d in (dlist or []) if d["diff"] < 0], key=lambda d: d["diff"])
    if not dn:
        return ""
    m = dn[0]
    if m["base"] > 0 and m["cur"] <= 0:
        return f"{esc(m['ch'])}{'本期无数据' if MONTH_PARTIAL else '停供'}"
    if m["base"] > 0:
        return f"{esc(m['ch'])}缩量{abs((m['cur'] - m['base']) / m['base']) * 100:.0f}%"
    return f"{esc(m['ch'])}减少"


def solo_item_story(attr, pname, item_nm, prov_diff, item_diff) -> str:
    """「某省增量靠单一品项」的确定结论：钱从哪个渠道来、老渠道塌了多少。

    依赖 attr["pi_ch"]（省份 × 品项 × 渠道 的增减），所以每句话都能落到渠道。
    """
    pds = (attr.get("prov_ch") or {}).get(pname) or []
    ids = (attr.get("pi_ch") or {}).get(f"{pname}\u0001{item_nm}") or []
    up = next((d for d in pds if d["diff"] > 0), None)
    parts = []
    if up and up["base"] <= 0:
        parts.append(f"增量全部来自 {esc(up['ch'])}（去年本省该渠道为 0，属新开渠道）")
    elif up:
        parts.append(f"增量主要来自 {esc(up['ch'])}（{fmt_wan(up['base'])} → {fmt_wan(up['cur'])}）")
    item_cur = sum(d["cur"] for d in ids) or 0.0
    top = max(ids, key=lambda d: d["cur"], default=None) if ids else None
    if top and item_cur > 0:
        parts.append(f"{esc(item_nm)} 本省 {fmt_wan(item_cur)} 有 "
                     f"{top['cur'] / item_cur * 100:.0f}% 走 {esc(top['ch'])}")
    neg = [d for d in ids if d["diff"] < 0]
    if neg:
        n0 = neg[0]
        parts.append(f"同品项在 {esc(n0['ch'])} 由 {fmt_amt(n0['base'])} 降到 {fmt_amt(n0['cur'])}")
    s = "；".join(parts)
    if not s:
        return ""
    if up and up["base"] <= 0 and item_diff < 0:
        s += (f"。<b>该品项全国口径</b> {fmt_wan_signed_f(item_diff)}，"
              "属渠道迁移（新渠道承接老渠道的量），不是新增需求")
    elif up and up["base"] <= 0:
        s += "。属新渠道铺货，与品项整体增长同向，不是原有渠道变强"
    elif up:
        other = sum(d["diff"] for d in pds if d is not up)
        s += (f"。本省其余渠道合计 {fmt_wan_signed_f(other)}，"
              "增量集中在这一个渠道，需盯该渠道排期")
    return s


# ---------------------------------------------------------------- 问题诊断引擎
def diagnose(rows, ly_rows, k, attr, cut, year, months, chs, ows, provs) -> list:
    """问题诊断：从数据里找出「值得管理者现在关注」的问题。

    返回 [{level, kind, title, fact, anchor}]，按严重度排序、最多 6 条。
    每条都必须可行动：说清是什么问题、有多大、该看哪里。
    """
    out = []
    y = int(year)
    mons = sorted(months) if months else [11]
    last_m = mons[-1]
    cm_set = {f"{year}-{m:02d}" for m in mons}
    lm_set = {f"{y-1}-{m:02d}" for m in mons}
    cset = set(chs) if chs else None
    oset = set(ows) if ows else None
    pset = set(provs) if provs else None

    def ok(r):
        if cset and r["ch"] not in cset:
            return False
        if oset and r["ow"] not in oset:
            return False
        if pset and r.get("pv") not in pset:
            return False
        return True

    cur = [r for r in rows if r["ym"] in cm_set and ok(r)]
    ly = [r for r in ly_rows if r["ym"] in lm_set and ok(r)]
    # 渠道归因要判断「这个渠道是整体缩量还是挪去了别的省」，所以另备一份不按省份过滤的口径
    nat_cur = [r for r in rows if r["ym"] in cm_set
               and (not cset or r["ch"] in cset) and (not oset or r["ow"] in oset)]
    nat_ly = [r for r in ly_rows if r["ym"] in lm_set
              and (not cset or r["ch"] in cset) and (not oset or r["ow"] in oset)]
    tot = sum(r["s"] for r in cur)
    totq = sum(r["v"] for r in cur)
    lt = sum(r["s"] for r in ly)
    ltq = sum(r["v"] for r in ly)
    if tot <= 0:
        return out

    # 「全国」是淘宝农场/闪购特渠/七鲜/京东拼拼的合法跨省口径，属真实数据，参与诊断；
    # 仅在文案上标注「全国口径」，避免读者误当成整体合计。
    prov_list = [r["name"] for r in (attr.get("prov") or [])][:16]
    # 省份显示名：只处理「全国」这个跨省口径的措辞。
    # 刻意命名为 pv_label 而不是 pn —— pn 太短，历史上曾被均价变量覆盖过一次（float not callable）。
    def pv_label(n):
        return "全国口径" if n == "全国" else n

    # R1 目标缺口（仅全国口径；筛省份时目标是全国目标，不能拿省内额去比）
    if (k.get("rateM") is not None and k.get("tgtM") and not k.get("provScoped")):
        gap = k["tgtM"] - k["curM"]
        _gap_pace = -(k["gapMPace"] or 0) if k.get("gapMPace") is not None else None
        if gap > 0 and gap / k["tgtM"] >= 0.02:
            dn0 = sorted([r for r in (attr.get("prov") or []) if r["diff"] < 0], key=lambda r: r["diff"])
            # 当月只录到第 N 天时，「距整月目标还差 365.5 万」不是可执行的缺口，
            # 真正要看的是「较进度目标差多少」（12-06 实测：整月口径 365.5 万，进度口径 2.6 万）。
            if _gap_pace is not None:
                _tgl = ("全年目标" if len(mons) == 12 else ("整月目标" if len(mons) == 1 else "区间目标"))
                fact = (f"达成 {fmt_pct(k['rateM'])}（{_tgl} {fmt_wan(k['tgtM'])}）；"
                        f"按时间进度折算的进度目标 {fmt_wan(k['tgtMPace']) }，"
                        f"{'超额' if _gap_pace <= 0 else '尚差'} {fmt_wan(abs(_gap_pace))}")
            else:
                _tgl = ("全年目标" if len(mons) == 12 else ("整月目标" if len(mons) == 1 else "区间目标"))
                fact = f"达成 {fmt_pct(k['rateM'])}，距{_tgl}还差 {fmt_wan(gap)}"
            if dn0:
                p0 = dn0[0]
                # 分母必须是「同比下滑总额」，不能是「目标缺口」：目标缺口＝目标−实际，
                # 与同比减少额不同源（目标高于去年时，即使同比不减，缺口依然存在）。
                # 旧写法 -p0.diff/gap 会把 7.3 万算成 365.8 万的 2%，读成「缺口的 2% 来自上海」，属错误归因。
                down_total = -sum(r["diff"] for r in dn0)
                pc = (-p0["diff"] / down_total * 100) if down_total > 0 else 0.0
                fact += (f"；最大拖累在 {esc(p0['name'])}（同比 {fmt_wan_signed_f(p0['diff'])}"
                         + (f"，占同比下滑 {pc:.0f}%）" if down_total > 0 else "）"))
            # 月初看「差 405.7 万」很像落后，其实要先对时间进度才有意义（12-05 复核）
            if k.get("paceM") is not None and k.get("rateM") is not None:
                pp_ = (k["rateM"] - k["paceM"]) * 100
                fact += (f"；时间进度 {fmt_pct(k['paceM'])}，"
                         + ("与进度基本同步" if abs(pp_) < 3 else f"{'领先' if pp_ > 0 else '落后'}进度 {abs(pp_):.1f} 个百分点"))
            out.append({"level": "high", "kind": "gap",
                        "title": (f"较进度目标尚差 {fmt_wan(abs(_gap_pace))}"
                                  if (_gap_pace is not None and _gap_pace > 0)
                                  else f"{'全年' if len(mons)==12 else ('本月' if len(mons)==1 else '区间')}目标尚差 {fmt_wan(gap)}"),
                        "fact": fact, "anchor": "#sec4"})

    # R2 进度落后（按日均推算月末；同样只适用于全国口径）
    if (k.get("rateM") is not None and k.get("paceM") is not None
            and not k.get("provScoped")):
        pp = (k["rateM"] - k["paceM"]) * 100
        if pp <= -8:
            proj = ""
            if cut and cut.get("day") and cut.get("daysInMonth") and k.get("tgtM"):
                d_now, d_all = cut["day"], cut["daysInMonth"]
                if 0 < d_now < d_all:
                    est = k["curM"] / d_now * d_all
                    proj = f"；按当前日均推算月末约 {fmt_wan(est)}（目标 {fmt_wan(k['tgtM'])}）"
            out.append({"level": "high" if pp <= -15 else "mid", "kind": "pace",
                        "title": f"销售进度落后时间进度 {abs(pp):.1f} 个点",
                        "fact": f"达成 {fmt_pct(k['rateM'])}，时间已过 {fmt_pct(k['paceM'])}{proj}",
                        "anchor": "#sec1"})

    # R3 连续下滑（近 3 个月同比均为负，区别于单月波动）
    streak_names = set()
    for pname in prov_list:
        rates = []
        for back in range(3):
            mm = last_m - back
            if mm < 1:
                break
            cm, lm = f"{year}-{mm:02d}", f"{y-1}-{mm:02d}"
            cs = sum(r["s"] for r in rows if r["ym"] == cm and r.get("pv") == pname
                     and (not cset or r["ch"] in cset) and (not oset or r["ow"] in oset))
            # 去年同月用 ly_rows（已按同期日折算、且责任人已改写为当期归属人），
            # 与前端 diagList 取 ROWS_LY 一致；这里再乘一次天数比例会重复折算。
            ls = sum(r["s"] for r in ly_rows if r["ym"] == lm and r.get("pv") == pname
                     and (not cset or r["ch"] in cset) and (not oset or r["ow"] in oset))
            if ls > 0:
                rates.append((mm, (cs - ls) / ls * 100))
        if len(rates) == 3 and all(v <= -15 for _, v in rates) and len(streak_names) < 2:
            streak_names.add(pname)
            seq = "、".join(f"{mm}月 {v:+.0f}%" for mm, v in reversed(rates))
            entry = next((r for r in (attr.get("prov") or []) if r["name"] == pname), None)
            story = prov_channel_story(cur, ly, pname, (entry or {}).get("diff", 0.0),
                                       nat_cur, nat_ly)
            out.append({"level": "high", "kind": "streak",
                        "title": f"{esc(pv_label(pname))} 已连续 3 个月同比下滑",
                        "fact": f"{seq}，不是单月波动。" + (story or "三个月渠道结构未变，属持续性缩量"),
                        "anchor": "#sec4"})

    # R4 均价下行（降价换量）
    # 注意：这里必须用 pnow / ply，不要复用省份显示函数的名字（曾用 pn，被这里覆盖成 float，R5 调用即崩）。
    # 与前端 diagList 的变量名保持逐字一致。
    if ltq > 0 and totq > 0:
        pnow, ply = tot / totq, lt / ltq
        dq = (totq - ltq) / ltq * 100
        dp = (pnow - ply) / ply * 100
        if dp <= -2 and dq >= 2:
            out.append({"level": "mid", "kind": "price",
                        "title": f"均价下滑 {abs(dp):.1f}%，靠走量撑销售额",
                        "fact": f"销量 {dq:+.1f}%，均价 {ply:.2f}→{pnow:.2f} 元/件（{dp:+.1f}%），增长由走量驱动",
                        "anchor": "#sec3"})

    # R5 省份大跌：直接落到渠道——谁停供、谁缩了几个点、谁在补，是区域调整还是真缩量
    dn_prov = sorted([r for r in (attr.get("prov") or [])
                      if r["diff"] < 0 and r["name"] not in streak_names],
                     key=lambda r: r["diff"])
    announced = 0
    for p in dn_prov:
        if announced >= 2 or -p["diff"] / tot < 0.02:
            break
        story = prov_channel_story(cur, ly, p["name"], p["diff"], nat_cur, nat_ly)
        if not story:
            behind = "、".join(f"{esc(n)} {fmt_wan_signed_f(v)}" for n, v in (p.get("downs") or [])[:2])
            story = (f"主要拖累 {behind}" if behind else "下滑分散在多个品项") + "，各渠道均未停供"
        out.append({"level": "mid", "kind": "drop",
                    "title": f"{esc(pv_label(p['name']))} 本月减少 {fmt_wan(abs(p['diff']))}",
                    "fact": story, "anchor": "#sec4"})
        announced += 1

    # R6 品项大跌
    dn_item = sorted([r for r in (attr.get("item") or []) if r["diff"] < 0], key=lambda r: r["diff"])
    if dn_item:
        it = dn_item[0]
        if -it["diff"] / tot >= 0.03:
            where = "、".join(f"{esc(n)} {fmt_wan_signed_f(v)}" for n, v in (it.get("downs") or [])[:2])
            out.append({"level": "mid", "kind": "item",
                        "title": f"{esc(it['name'])} 全国减少 {fmt_wan(abs(it['diff']))}",
                        "fact": (f"集中在 {where}" if where else "多个省份同步下滑"),
                        "anchor": "#sec5"})

    # R7 单点依赖：不仅说「集中在一个品项」，还要说清这笔钱从哪个渠道来、老渠道塌了多少
    item_diff = {r["name"]: r["diff"] for r in (attr.get("item") or [])}
    for p in (attr.get("prov") or []):
        if p["diff"] > 0 and p.get("ups"):
            share = p["ups"][0][1] / p["diff"]
            if share >= 0.6:
                nm = p["ups"][0][0]
                idf = item_diff.get(nm, 0.0)
                story = solo_item_story(attr, p["name"], nm, p["diff"], idf)
                head = (f"增量 {fmt_wan(p['diff'])} 全部来自 {esc(nm)}（{fmt_wan_signed_f(p['ups'][0][1])}）"
                        if share >= 1 else
                        f"增量 {share * 100:.0f}% 来自 {esc(nm)}（{fmt_wan_signed_f(p['ups'][0][1])}）")
                out.append({"level": "mid", "kind": "risk",
                            "title": f"{esc(p['name'])} 增量集中在单一品项",
                            "fact": (f"{head}。{story}" if story
                                     else f"{head}，增量押在单一品项，一旦断货即转负"),
                            "anchor": "#sec5"})
                break

    # R8 渠道断供：该渠道在别的省还在卖 = 区域退出；全国都没记录 = 整体退出
    cur_ch, ly_ch = {}, {}
    for r in cur:
        cur_ch[r["ch"]] = cur_ch.get(r["ch"], 0.0) + r["s"]
    for r in ly:
        ly_ch[r["ch"]] = ly_ch.get(r["ch"], 0.0) + r["s"]
    nat_ch = {}
    for r in nat_cur:
        nat_ch[r["ch"]] = nat_ch.get(r["ch"], 0.0) + r["s"]
    for ch_name, v in sorted(ly_ch.items(), key=lambda kv: -kv[1]):
        if ch_name in CLOSED_CH:
            continue
        if v > 0 and cur_ch.get(ch_name, 0) <= 0 and v / lt >= 0.01:
            if nat_ch.get(ch_name, 0) > 0:
                where = [d for d in chan_by_prov(nat_cur, nat_ly, ch_name) if d["cur"] > 0][:2]
                fact = (f"去年同期 {fmt_wan(v)}，本期为 0；该渠道整体仍在卖（{fmt_wan(nat_ch[ch_name])}）"
                        + ("，集中在 " + "、".join(f"{esc(d['pv'])} {fmt_wan(d['cur'])}" for d in where)
                           if where else "")
                        + "，属区域性退出")
            else:
                fact = f"去年同期 {fmt_wan(v)}，本期全国均无记录"
                fact += ("；本月渠道尚未录全，暂不判退出" if MONTH_PARTIAL else "，属整体退出")
            out.append({"level": "mid", "kind": "supply",
                        "title": f"{esc(ch_name)} 本期无销售记录",
                        "fact": fact, "anchor": "#sec3"})

    # R9 渠道集中度
    if cur_ch:
        top_ch, top_v = max(cur_ch.items(), key=lambda kv: kv[1])
        sh = top_v / tot
        if sh >= 0.7:
            out.append({"level": "low", "kind": "conc",
                        "title": f"{esc(top_ch)} 占全渠道 {sh * 100:.0f}%",
                        "fact": "单渠道集中度过高，该渠道排期或库存波动会直接放大到整体",
                        "anchor": "#sec3"})

    order = {"high": 0, "mid": 1, "low": 2}
    out.sort(key=lambda x: order.get(x["level"], 3))
    return out[:6]


def _diag_item(it: dict, lv_txt: dict) -> str:
    return (f'<a class="diag-item {it["level"]}" href="{it["anchor"]}">'
            f'<span class="diag-lv">{lv_txt.get(it["level"], "·")}</span>'
            f'<span class="diag-bd"><b>{it["title"]}</b><i>{it["fact"]}</i></span>'
            '<span class="diag-go">查看</span></a>')


def diagnose_html(issues: list, top: int = 3) -> str:
    """把诊断结果渲染成首屏「需要关注」卡片：默认 3 条，其余折叠，
    避免长清单把 KPI 卡挤出首屏。"""
    if not issues:
        return ('<div class="diag"><div class="diag-hd"><b>本期未发现显著异常</b>'
                '<span>各项指标均在常态区间</span></div></div>')
    lv_txt = {"high": "高", "mid": "中", "low": "低"}
    head = "".join(_diag_item(it, lv_txt) for it in issues[:top])
    rest = issues[top:]
    more = ""
    if rest:
        more = ('<details class="diag-more"><summary>展开其余 '
                f'{len(rest)} 项</summary>'
                + "".join(_diag_item(it, lv_txt) for it in rest) + '</details>')
    return ('<div class="diag"><div class="diag-hd">'
            f'<b>需要关注 {len(issues)} 项</b><span>按影响程度排序</span></div>'
            + head + more + '</div>')


def render_p5(attr, year: str, months, basis="yoy") -> str:
    basis_lbl = "同比" if basis == "yoy" else "环比"
    cmp_lbl = "去年同期" if basis == "yoy" else "上一期"

    def seg_btn(b, text):
        on_cls = ' class="on"' if b == basis else ''
        return (f'<button type="button" data-basis="{b}"'
                f'{on_cls}>{text}</button>')

    bar = ('<div class="at-bar">'
           '<span class="at-bar-t">增减拆解</span>'
           f'<div class="seg" id="attrSeg">{seg_btn("yoy", "同比")}{seg_btn("mom", "环比")}</div>'
           '<span class="at-bar-scope">仅影响本板块</span>'
           f'<span class="at-bar-note">对比{cmp_lbl}；本节按同比/环比拆解增减（不同于首屏的达成率缺口）；'
           '单位万元，正数＝增长、负数＝下滑；'
           '「增减占比」＝该行增减 ÷ 全部同向合计</span>'
           '<button type="button" class="foldbtn" id="p5Fold" aria-expanded="true">'
           '<i>▾</i><span>收起明细</span></button></div>')

    if not attr.get("hasBase", True):
        return (sum_box(attr_summary(attr, months, basis), "增长归因解读")
                + '<div class="card"><div class="at-bar"><span class="at-bar-t">增减拆解</span>'
                + f'<div class="seg" id="attrSeg">{seg_btn("yoy", "同比")}{seg_btn("mom", "环比")}</div>'
                + '</div><div class="dist-note">缺少上年同期明细，无法按省份 / 品项拆解'
                + f'{basis_lbl}增减（不会把本期销售额当成增量）。可切换到有基期的月份，或点「环比」查看月度变化。</div></div>')

    # ---- 归因表：正负分列 --------------------------------------------
    # 原来按增减额绝对值混排，「品项增长榜」第一名常常是最大跌幅的品项，标题与内容自相矛盾。
    # 现在拆成「▲ 增量 / ▼ 缺口」两段，且每行 chips 末位给出「其余 N 项 ±X万」，
    # 保证 chips 加总恒等于本行增减，读者不用自己补差额。
    def _rows_html(rows, gu, gd):
        """gu/gd＝同向合计（增长项之和 / 下滑项之和），用于生成占比的悬停说明。"""
        out = []
        for r in rows:
            ru = r.get("restUp") or [0, 0.0]
            rd = r.get("restDn") or [0, 0.0]
            chips = ""
            if r["ups"] or ru[0]:
                chips += _chips(r["ups"], "up", rest_n=ru[0], rest_sum=ru[1],
                                notes=r.get("notes"))
            if r["downs"] or rd[0]:
                chips += _chips(r["downs"], "dn", rest_n=rd[0], rest_sum=rd[1],
                                notes=r.get("notes"))
            if not chips:
                chips = '<span class="at-none">—</span>'
            # 占比方向跟着「本行增减」走：增长行＝占全部增量，下滑行＝占全部缺口。
            # 之前用 contrib 自身符号染色（负/负＝正）会让所有缺口行都变成红色高占比，
            # 红涨绿跌的语义直接反了。
            d = r["diff"]
            denom = gu if d > 0 else gd
            if r["contrib"] is None:
                contrib, ctip = "—", "无可比基数"
            else:
                contrib = f"{abs(r['contrib']) * 100:.1f}%"
                ctip = (f"该行{basis_lbl}{fmt_wan_signed_f(d)}，"
                        f"占全部{'增量' if d > 0 else '缺口'}合计 "
                        f"{fmt_wan_signed_f(denom)} 的 {abs(r['contrib']) * 100:.1f}%")
            out.append(
                f'<tr><td data-tip="{esc(r["name"])}">{esc(r["name"])}</td>'
                f'<td class="num">{fmt_amt(r["cur"])}</td>'
                f'<td class="num{_cls(d)}">{fmt_wan_signed_f(d)}</td>'
                f'<td class="num{_cls(d)}" data-tip="{esc(ctip)}">{contrib}</td>'
                f'<td class="at-cell">{chips}</td></tr>')
        return "".join(out)

    def _grp(text, total_n, shown, tone):
        return (f'<tr class="at-grp {tone}"><td colspan="5">'
                f'<span class="at-grp-t">{text}</span>'
                f'<span class="at-grp-n">共 {total_n} 个 · 列出 {shown} 个</span></td></tr>')

    def _split(rows, n_up, n_dn):
        ups = [r for r in rows if r["diff"] > 0][:n_up]
        dns = sorted([r for r in rows if r["diff"] < 0], key=lambda r: r["diff"])[:n_dn]
        return ups, dns

    pv_up, pv_dn = _split(attr["prov"], 5, 3)
    n_pv_up = sum(1 for r in attr["prov"] if r["diff"] > 0)
    n_pv_dn = sum(1 for r in attr["prov"] if r["diff"] < 0)
    gu_p = sum(r["diff"] for r in attr["prov"] if r["diff"] > 0) or 0.0
    gd_p = sum(r["diff"] for r in attr["prov"] if r["diff"] < 0) or 0.0
    pv_rows = []
    if pv_up:
        pv_rows.append(_grp("▲ 增量", n_pv_up, len(pv_up), "up"))
        pv_rows.append(_rows_html(pv_up, gu_p, gd_p))
    if pv_dn:
        pv_rows.append(_grp("▼ 缺口", n_pv_dn, len(pv_dn), "dn"))
        pv_rows.append(_rows_html(pv_dn, gu_p, gd_p))
    if not pv_rows:
        pv_rows = ['<tr><td colspan="5" class="empty">当前筛选条件下无数据</td></tr>']

    it_up, it_dn = _split(attr["item"], 6, 3)
    n_it_up = sum(1 for r in attr["item"] if r["diff"] > 0)
    n_it_dn = sum(1 for r in attr["item"] if r["diff"] < 0)
    gu_i = sum(r["diff"] for r in attr["item"] if r["diff"] > 0) or 0.0
    gd_i = sum(r["diff"] for r in attr["item"] if r["diff"] < 0) or 0.0
    it_rows = []
    if it_up:
        it_rows.append(_grp("▲ 增量", n_it_up, len(it_up), "up"))
        it_rows.append(_rows_html(it_up, gu_i, gd_i))
    if it_dn:
        it_rows.append(_grp("▼ 缺口", n_it_dn, len(it_dn), "dn"))
        it_rows.append(_rows_html(it_dn, gu_i, gd_i))
    if not it_rows:
        it_rows = ['<tr><td colspan="5" class="empty">当前筛选条件下无数据</td></tr>']

    _tot_cls = "up" if attr["total"]["diff"] > 0 else "down"
    _tot = fmt_wan_signed_f(attr["total"]["diff"])
    _share_tip = "增长行＝该行增减 ÷ 全部增量合计；下滑行＝该行缺口 ÷ 全部缺口合计"
    cards = ('<div class="two-col attr-col">'
             '<div class="card tbl-card"><div class="tbl-head"><h3>省份：谁带来增量、谁造成缺口</h3>'
             f'<span class="cnt">{len(attr["prov"])} 个省份</span>'
             f'<span class="sum">合计 <b class="{_tot_cls}">{_tot}</b>'
             f'<i class="sum-sub">正增 {fmt_wan(gu_p)} · 负减 {fmt_wan(abs(gd_p))}</i></span></div>'
             '<div class="tbl-scroll"><table><thead><tr><th>省份</th><th>本期</th>'
             f'<th>{basis_lbl}增减</th><th data-tip="{_share_tip}">增减占比</th>'
             '<th>拉动 ↑ / 拖累 ↓ 品项</th></tr></thead>'
             f'<tbody>{"".join(pv_rows)}</tbody></table></div>'
             '<div class="dist-note">增长与下滑分开列，各按增减额排序；'
             '「其余 N 项」＝该行未列出的项合计，所以每一行 chips 加总都等于本行增减额；'
             'chip 后的浅灰小字＝该品项在这一格的主要渠道变动（新开／停供／缩量 x%），'
             '只有该渠道解释了这格一半以上变动时才标；'
             '「增减占比」在增长行是占全部增量、在下滑行是占全部缺口（红＝拉动、绿＝拖累）。'
             '完整明细可点右上「导出 CSV」</div></div>'
             '<div class="card tbl-card"><div class="tbl-head"><h3>品项：谁带来增量、谁造成缺口</h3>'
             f'<span class="cnt">{len(attr["item"])} 个品项</span>'
             f'<span class="sum">归因口径 <b>{basis_lbl}</b>'
             f'<i class="sum-sub">正增 {fmt_wan(gu_i)} · 负减 {fmt_wan(abs(gd_i))}</i></span></div>'
             '<div class="tbl-scroll"><table><thead><tr><th>品项</th><th>本期</th>'
             f'<th>{basis_lbl}增减</th><th data-tip="{_share_tip}">增减占比</th>'
             '<th>主要来源 ↑ / 拖累 ↓ 省份</th></tr></thead>'
             f'<tbody>{"".join(it_rows)}</tbody></table></div>'
             '<div class="dist-note">增长与下滑分开列，各按增减额排序；'
             '「其余 N 项」＝该行未列出的项合计。完整明细可点右上「导出 CSV」</div></div>'
             '</div>')

    # ---- 热力矩阵（省份 × 品项）
    # 行/列都用「增减额 Top N ∪ 本期体量 Top 5」：大省/大单品若增减相互抵消，
    # 只按 |增减| 排序会完全隐形（广东 754 万曾整行缺席），补位后才看得到它的区域结构。
    # 另补「其余 N 项 / 其余 N 省 / 合计」三组，让每一行、每一列都能加总平掉——
    # 矩阵只展开十来个品项，没有合计列时山东行可见格合计 -10 万、真实 +87 万，
    # 横看会被读成「山东在下滑」。
    cell = attr["cell"]
    prov_diff = {r["name"]: r["diff"] for r in attr["prov"]}
    item_diff = {r["name"]: r["diff"] for r in attr["item"]}
    pv_rank = [r["name"] for r in attr["prov"][:10]]
    pv_cur5 = [r["name"] for r in sorted(attr["prov"], key=lambda r: -r["cur"])[:5]]
    pv_sel = pv_rank + [p for p in pv_cur5 if p not in set(pv_rank)]
    pv_extra = set(pv_sel) - set(pv_rank)
    pv_rest = [r["name"] for r in attr["prov"] if r["name"] not in set(pv_sel)]

    top8 = [r["name"] for r in attr["item"][:8]]
    _s8 = set(top8)
    extra = [r["name"] for r in sorted(attr["item"], key=lambda r: -r["cur"])[:5]
             if r["name"] not in _s8]
    it_sel = top8 + extra
    _ex = set(extra)
    it_rest = [r["name"] for r in attr["item"] if r["name"] not in set(it_sel)]

    def cv(p, it):
        return cell.get((p, it), 0.0)

    # 色阶基准只取「点名的品项×点名的省份」，其余/合计走中性底色，
    # 否则一个长尾合计就能把整张图的格子压成浅色。
    mx = max((abs(cv(p, it)) for p in pv_sel for it in it_sel), default=0.0)
    row_rest = {p: prov_diff.get(p, 0.0) - sum(cv(p, it) for it in it_sel) for p in pv_sel}
    col_rest = {it: item_diff.get(it, 0.0) - sum(cv(p, it) for p in pv_sel) for it in it_sel}
    grand = attr["total"]["diff"]
    shown_all = sum(cv(p, it) for p in pv_sel for it in it_sel)
    rest_rest = (grand - shown_all - sum(row_rest.values()) - sum(col_rest.values()))

    def heat_txt(v):
        if abs(v) < 500:
            return '<span class="heat-zero">—</span>'
        return ("▲" if v > 0 else "▼") + fmt_wan_f(abs(v))

    def num_txt(v):
        # 与可见格、与 03 的渠道×省份矩阵统一用 ▲▼：同一张表里
        # 一半 ▲13.1万、一半 +1.6万，读者会以为合计列是另一个指标
        if abs(v) < 500:
            return '<span class="heat-zero">—</span>'
        return ("▲" if v > 0 else "▼") + fmt_wan_f(abs(v))

    show_rest_col = bool(it_rest)          # 只剩一两个品项时不出「其余 0」
    rest_prov_total = grand - sum(prov_diff.get(p, 0.0) for p in pv_sel)

    head = ['<tr><th class="heat-corner">省份 ＼ 品项</th>']
    for it in it_sel:
        cls = ' class="heat-extra"' if it in _ex else ""
        note = "（按本期销售额补位，不计入色阶）" if it in _ex else ""
        head.append(f'<th{cls} data-tip="{esc(it)}{note}">{esc(_short_item(it))}</th>')
    if show_rest_col:
        head.append(f'<th class="heat-oth" data-tip="其余 {len(it_rest)} 个品项合计">'
                    f'其余 {len(it_rest)} 项</th>')
    head.append('<th class="heat-tot" data-tip="该省全部品项的本期−对比期增减">合计</th>')
    head.append('</tr>')

    body = []
    for p in pv_sel:
        cls = "heat-row heat-extra" if p in pv_extra else "heat-row"
        tip = f' data-tip="{esc(p)}（按本期销售额补位）"' if p in pv_extra else ""
        body.append(f'<tr><th class="{cls}"{tip}>{esc(p)}</th>')
        for it in it_sel:
            v = cv(p, it)
            body.append(f'<td style="{_heat_style(v, mx)}" '
                        f'data-tip="{esc(p)} · {esc(it)}：{fmt_money(v)}">{heat_txt(v)}</td>')
        if show_rest_col:
            body.append(f'<td class="heat-oth" data-tip="{esc(p)} 其余 {len(it_rest)} 个品项合计">'
                        f'{num_txt(row_rest[p])}</td>')
        body.append(f'<td class="heat-tot">{num_txt(prov_diff.get(p, 0.0))}</td></tr>')
    if pv_rest:
        body.append(f'<tr class="heat-sum"><th class="heat-row heat-oth">'
                    f'其余 {len(pv_rest)} 省</th>')
        for it in it_sel:
            body.append(f'<td class="heat-oth">{num_txt(col_rest[it])}</td>')
        if show_rest_col:
            body.append(f'<td class="heat-oth">{num_txt(rest_rest)}</td>')
        body.append(f'<td class="heat-tot">{num_txt(rest_prov_total)}</td></tr>')
    body.append('<tr class="heat-sum"><th class="heat-row">合计</th>')
    for it in it_sel:
        body.append(f'<td class="heat-tot">{num_txt(item_diff.get(it, 0.0))}</td>')
    if show_rest_col:
        body.append(f'<td class="heat-oth">'
                    f'{num_txt(grand - sum(item_diff.get(it, 0.0) for it in it_sel))}</td>')
    body.append(f'<td class="heat-tot"><b>{num_txt(grand)}</b></td></tr>')

    # 补位数量已经包含在 pv_sel / it_sel 里，标题要报「基础名次（补位 n）」，不能再各算一遍
    ex_note = (f"（补位 {len(extra)}）") if extra else ""
    pv_ex_note = (f"（补位 {len(pv_extra)}）") if pv_extra else ""
    cnt_txt = (f"{len(pv_sel) - len(pv_extra)} 省份{pv_ex_note}"
               f" × {len(it_sel) - len(extra)} 品项{ex_note}")
    # 批次3B：5 档色阶图例（与 template.html renderP5 逐字符一致）
    heat_legend = ('<div class="heat-legend"><span class="hl-t">增减（万元）</span>'
                   '<span class="hl-item"><i style="background:rgba(226,61,61,.72)"></i>强正</span>'
                   '<span class="hl-item"><i style="background:rgba(226,61,61,.48)"></i>中正</span>'
                   '<span class="hl-item"><i style="background:rgba(226,61,61,.24)"></i>弱正</span>'
                   '<span class="hl-item"><i style="background:#F2F4F7"></i>0</span>'
                   '<span class="hl-item"><i style="background:rgba(18,161,80,.24)"></i>弱负</span>'
                   '<span class="hl-item"><i style="background:rgba(18,161,80,.48)"></i>中负</span>'
                   '<span class="hl-item"><i style="background:rgba(18,161,80,.72)"></i>强负</span>'
                   + (('<span class="hl-item"><i class="hl-extra"></i>黄底虚线＝补位</span>') if (extra or pv_extra) else "")
                   + '<span class="hl-item"><i class="hl-oth"></i>灰底＝其余/合计（不计入色阶）</span>'
                   + f'<span class="hl-note">红涨绿跌 · ▲正 ▼负 · 色阶上限 ±{fmt_wan_f(mx)}</span></div>')
    heat = ('<div class="card heat-card"><div class="tbl-head"><h3>省份 × 品项 增长热力矩阵</h3>'
            f'<span class="cnt">{cnt_txt}</span>'
            f'<span class="sum">颜色深浅＝增减幅度，红涨绿跌</span></div>'
            + heat_legend +
            f'<div class="heat-box"><div class="heat-wrap"><table class="heat"><thead>{"".join(head)}</thead>'
            f'<tbody>{"".join(body)}</tbody></table></div></div>'
            '<div class="dist-note">横看一行＝这个省份靠哪些品项增长；竖看一列＝这个品项在哪些省份增长。'
            '数值为「本期 − ' + cmp_lbl + '」的销售额差额（万元；' + cmp_lbl + '已按同期日对齐，规则见页首完整性说明）；'
            '▲正 ▼负，「—」＝|差额| &lt; 0.05 万。'
            '行＝增减额前 10 名 + 本期体量前 5 名中未入榜的省份，列＝增减额前 8 名 + 本期体量前 5 名中未入榜的品项'
            '（补位项用黄底虚线下划线标出，不计入色阶）。'
            '「其余 N 项 / 其余 N 省 / 合计」把没展开的部分补齐，因此每行每列都能加总平掉：'
            '合计列＝该省全部品项增减、合计行＝该品项全部省份增减，与上方两张归因表同值；'
            '可见格之和与合计的差额就是「其余」那一列／行。</div></div>')

    return bar + cards + heat


# ---------------------------------------------------------------- 量价 / 责任人 / 大区
def price_breakdown(k: dict):
    """把「同比增减额」拆成量效应与价效应：ΔS = (Q−Q₀)·P₀ + Q·(P−P₀)。

    量效应＝按去年均价计的销量变化带来的钱；价效应＝今年销量下的单价变化带来的钱。
    两者之和恒等于 curM − lastY，可直接相加校验。
    """
    q, q0 = k.get("curQ") or 0, k.get("lastQ") or 0
    s, s0 = k.get("curM") or 0, k.get("lastY") or 0
    if q <= 0 or q0 <= 0 or s <= 0 or s0 <= 0:
        return None
    p, p0 = s / q, s0 / q0
    vol = (q - q0) * p0
    price = q * (p - p0)
    return {"q": q, "q0": q0, "p": p, "p0": p0, "vol": vol, "price": price,
            "diff": s - s0, "dQ": (q - q0) / q0, "dP": (p - p0) / p0}


def vp_strip(k: dict, label: str, cut: dict | None = None) -> str:
    """量价拆解（瀑布）：+量效应 → ±价效应 → =同比增减额。

    原来三段各自从零向右生长，只靠颜色区分正负，看着像可以直接相加的三条。
    改成瀑布：第二条从第一段的末端接出去，读者一眼能看出「先从 0 涨到 61.2，再回落到 38.1」。
    """
    vb = price_breakdown(k)
    if not vb:
        return ""
    vol, price, diff = vb["vol"], vb["price"], vb["diff"]
    span = max(abs(vol), abs(diff), abs(vol + price), 1.0)

    def bar(start: float, length: float, cls: str) -> str:
        left = max(0.0, min(100.0, start / span * 100))
        w = max(0.8, abs(length) / span * 100)
        w = max(0.8, min(w, 100.0 - left))
        return f'<b class="{cls}" style="left:{left:.2f}%;width:{w:.2f}%"></b>'

    def row(name: str, start: float, length: float, cls: str, txt: str, end: str = "") -> str:
        tip = f"{name} {txt}" + (f"　{end}" if end else "")
        return (f'<div class="vp-wf-row"><i>{name}</i>'
                f'<span class="vp-wf-track" title="{tip}">{bar(start, length, cls)}</span>'
                f'<em class="{cls}">{txt}</em></div>')

    rows = (row("量效应", 0.0, vol, "up" if vol >= 0 else "down", fmt_wan_signed_f(vol),
                f"销量 {vb['q0']:,.0f} → {vb['q']:,.0f} 件")
            + row("价效应", min(vol, vol + price), price,
                  "up" if price >= 0 else "down", fmt_wan_signed_f(price),
                  f"均价 {vb['p0']:.2f} → {vb['p']:.2f} 元/件")
            + row("合计", 0.0, diff, "tot", fmt_wan_signed_f(diff), "量效应＋价效应＝同比增减额"))

    verdict = ("量增价减：增长由销量驱动，均价回落" if vol > 0 > price
               else ("量价齐升" if vol > 0 and price > 0
                     else ("价增量减：销售额靠均价提升" if vol < 0 < price else "量价齐跌")))
    return ('<div class="vp">'
            f'<div class="vp-hd"><b>量价拆解</b><span>{esc(label)}同比</span>'
            f'<span class="vp-verdict">{verdict}</span></div>'
            f'<div class="vp-wf">{rows}</div>'
            + f'<div class="vp-side">销量 <b>{vb["q"]/1e4:.1f}</b> 万件 '
              f'<em class="{dir_cls(vb["dQ"])}">{fmt_pct_sign(vb["dQ"])}</em><br>'
              f'均价 <b>{vb["p"]:.2f}</b> 元/件 '
              f'<em class="{dir_cls(vb["dP"])}">{fmt_pct_sign(vb["dP"])}</em></div>'
            '</div>')


def target_by_owner(targets: dict, year: str, months, chs=None) -> dict:
    """按责任人汇总所选月份的目标（targets.csv 里本来就是「月份 × 渠道 × 负责人」粒度）。"""
    monthly = (targets or {}).get("monthly") or {}
    cs = set(chs) if chs else None
    out = defaultdict(float)
    for m in months:
        for row in monthly.get(f"{year}-{m:02d}") or []:
            ch, ow, v = row[0], row[1], row[2]
            if cs and ch not in cs:
                continue
            out[ow] += v
    return out


def owner_series(rows, targets, year, months, chs, ows, ly_rows=None, provs=None,
                 pm_rows=None, cut=None):
    arr, total = dim_series(rows, year, months, chs, ows, "ow", ly_rows=ly_rows,
                            provs=provs, pm_rows=pm_rows, cut=cut)
    tmap = target_by_owner(targets, year, months, chs)
    for r in arr:
        t = tmap.get(r["name"]) or 0.0
        r["tgt"] = t
        r["rate"] = (r["s"] / t) if t > 0 else None
    # 去年有、今年为 0 的责任人（离职 / 区域移交）：不补会让「N 人同比加总」比总额少一块，
    # 2026-11 差的 36.2 万全部落在代双双名下
    for g in vanished_series(rows, ly_rows if ly_rows is not None else rows,
                             year, months, chs, ows, "ow", provs=provs):
        # 目标照常取：本期 0 但配了目标的人（如 2026-12 顾沁源：渠道未录入）
        # 必须占一格 0 达成，不能当成「无目标」折进脚注
        g["tgt"] = tmap.get(g["name"]) or 0.0
        g["rate"] = (g["s"] / g["tgt"]) if g["tgt"] > 0 else None
        arr.append(g)
    return arr, total


def owner_zero_channel(rows, ly_rows, year: str, months) -> dict:
    """{责任人: (渠道, 去年同期金额)}：该渠道去年同窗口有货、本期为 0，且是他最大的这类渠道。

    用途：2026-12 顾沁源显示 -91.9%，读者会以为他业务崩了；实际是他主力的
    小象超市本期没有记录（去年 18.6 万 → 0）。只报百分比不报原因＝误导归因。
    """
    _y = int(year)
    cur_m = {month_key(_y, m) for m in months}
    last_m = {month_key(_y - 1, m) for m in months}
    cur, last = defaultdict(float), defaultdict(float)
    for r in rows:
        if r["ym"] in cur_m:
            cur[(r["ow"], r["ch"])] += r["s"]
    for r in ly_rows:
        if r["ym"] in last_m:
            last[(r["ow"], r["ch"])] += r["s"]
    out = {}
    for (ow, ch), v in last.items():
        if v <= 0 or cur.get((ow, ch), 0.0) > 0:
            continue
        if v > out.get(ow, ("", 0.0))[1]:
            out[ow] = (ch, v)
    return out


def people_strip(series, total: float, prov_note: bool = False,
                 has_last: bool = True, zero_ch: dict | None = None) -> str:
    """责任人达成条：一行看完「谁在扛、谁掉队」，目标来自 targets.csv。"""
    arr = [r for r in series if r["s"] > 0 or r["tgt"] > 0 or r.get("gone")]
    if not arr:
        return ""
    # 总账：达成率的分母是同一批人的目标合计，否则「5 个人各自 108%/105%…」加起来没有意义
    tgt_sum = sum(r["tgt"] for r in arr)
    rate_all = (total / tgt_sum) if tgt_sum > 0 else None
    # 已移交（去年有、今年 0）的人不占达成格：他们没有本期销售额、也没有目标，
    # 留一格「0（去年 36.2 万）」既浪费一列，又让 5 个在岗的人看起来像 6 个人在分目标。
    # 折成卡片底部一行脚注，同比缺口仍然交代清楚。
    # 「本期 0」不等于「已移交」：2026-12-05 用户纠正——顾沁源渠道正常，只是当月
    # 还没录入。判据改成「本期 0 且目标也为 0」才算离岗折进脚注；配了目标的人
    # 必须占一格（0 达成），否则读者会以为他不在岗、缺口无人负责。
    live = [r for r in arr if not (r.get("gone") and r["tgt"] <= 0)]
    muted = [r for r in arr if r.get("gone") and r["tgt"] <= 0]
    cells = []
    for r in live[:8]:
        rate = r["rate"]
        if prov_note:
            # 目标只配到「月份 × 渠道 × 责任人」、没有省份维度：省内额 ÷ 全国目标
            # 会被读成达成率（「江苏 7.6%」），所以整块让位，只留省内占比与同比。
            # 浏览器端会按「占其全国份额」重算（见 template.html ownerStrip）。
            tag = '<span class="p-tag na">—</span>'
            bar = ""
        elif rate is None:
            tag = '<span class="p-tag na">未配目标</span>'
            bar = ""
        else:
            tier = "ok" if rate >= 1 else ("warn" if rate >= 0.8 else "low")
            tag = f'<span class="p-tag {tier}">{rate * 100:.0f}%</span>'
            w = min(rate, 1) * 100
            bar = (f'<div class="p-bar"><i class="{tier}" style="width:{w:.1f}%"></i></div>')
        share = f'{r["share"] * 100:.1f}%'
        val = (f'<div class="pval">'
               f'{(fmt_money(r["s"]) if 0 < r["s"] < 10000 else fmt_wan(r["s"]))}</div>')
        if r["yoy"] is None and has_last:
            yoy_html = '<b class="up">新增</b>'
        else:
            yoy_html = (f'<b class="{dir_cls(r["yoy"])}">'
                        f'{fmt_pct_sign(r["yoy"])}</b>')
        meta = (f'<div class="pmeta">占{"省内 " if prov_note else " "}{share} · 同比 {yoy_html}'
                + ("" if prov_note else (f' · 目标 {fmt_wan(r["tgt"])}' if r["tgt"] > 0 else ""))
                + '</div>')
        # 同比大跌但主因是渠道当期没记录时，必须把原因贴在卡上，
        # 否则「顾沁源 -91.9%」会被读成个人业务崩盘（实际是小象超市本期无数据）。
        _zc = (zero_ch or {}).get(r["name"])
        if _zc and r["yoy"] is not None and r["yoy"] <= -0.3 and _zc[1] >= 10000:
            meta += (f'<div class="pnote">主因 {esc(_zc[0])} 本期无数据'
                     f'（去年同期 {fmt_wan(_zc[1])}）</div>')
        # 悬停给全量对照：卡片本身只放得下「占比 / 同比 / 目标」，
        # 但判断「是他今年做得好，还是去年基数低」需要去年同期与缺口两个数
        tip = (f'{r["name"]}：本期 {fmt_wan(r["s"])}'
               f'（占{"省内 " if prov_note else " "}{fmt_pct(r["share"])}）'
               f'　去年同期 {fmt_wan(r["last"])}')
        if r["yoy"] is not None:
            tip += f'（同比 {fmt_pct_sign(r["yoy"])}）'
        if not prov_note and r["tgt"] > 0:
            tip += (f'　目标 {fmt_wan(r["tgt"])}　达成 {fmt_pct(rate)}'
                    f'　差额 {fmt_wan_signed_f(r["s"] - r["tgt"])}')
        # 点击整格只看该责任人（再点一次取消）。首屏由 Python 预渲染，
        # 所以属性要跟 template.html 的 ownerStrip 逐项一致，否则 JS 接手后样式/交互会跳变。
        tip += f'　（点击只看 {r["name"]}）'
        cells.append(
            f'<div class="pcell" data-ow="{esc(r["name"])}" role="button" tabindex="0"'
            f' aria-pressed="false" aria-label="只看 {esc(r["name"])} 的数据，再点一次取消"'
            f' data-tip="{esc(tip)}">'
            f'<div class="pcell-top"><span class="pname">{esc(r["name"])}</span>{tag}</div>'
            + val + bar + meta + '</div>')
    foot = ""
    if muted:
        items = "".join(
            f'<span class="pf-i">{esc(g["name"])}'
            f'<i>去年 {fmt_wan(g["last"])} → 本期 0 · 同比 {fmt_wan_signed_f(g["dYoy"])}</i></span>'
            for g in muted)
        lost = sum(g["dYoy"] for g in muted)
        foot = ('<div class="people-foot"><span class="pf-k">本期无销售</span>' + items
                + f'<span class="pf-t">不占达成格；该 {fmt_wan_signed_f(lost)} 已计入全页同比</span></div>')
    sum_txt = f'合计 <b>{fmt_wan(total)}</b>'
    if prov_note:
        sum_txt += ' · 已筛省份，目标为全国口径'
    elif tgt_sum > 0:
        sum_txt += (f' · 目标 <b>{fmt_wan(tgt_sum)}</b> · 达成 '
                    f'<b class="{"up" if (rate_all or 0) >= 1 else "down"}">'
                    f'{fmt_pct(rate_all)}</b>')
    return ('<div class="people">'
            '<div class="people-hd"><b>责任人达成</b>'
            '<span>按销售额降序 · '
            + ('已筛省份 → 只显示省内占比与同比（目标为全国口径，不按省切分）'
               if prov_note else '目标口径＝月份 × 渠道 × 责任人')
            + ' · 点击责任人只看其数据（再点取消）' + '</span>'
            f'<span class="people-sum">{sum_txt}</span></div>'
            f'<div class="people-grid">{"".join(cells)}</div>' + foot + '</div>')


def region_prov_map(rows) -> dict:
    """省份 → 大区（取自源表 rg 列，不写死映射，源表调整后自动跟随）。"""
    out = {}
    for r in rows:
        if r.get("rg") and r.get("pv") and r["pv"] not in out:
            out[r["pv"]] = r["rg"]
    return out


def region_strip(series, total: float, label: str, prov_map: dict | None = None) -> str:
    """大区结构条：8 个大区的占比一次看完，并列出各自包含的省份。

    每个大区是一个按钮：点击后页面只看该大区（前端把省份筛选器切换成该大区的省份）。
    """
    arr = [r for r in series if r["s"] > 0]
    if not arr:
        return ""
    colors = ["#1E3A8A", "#1D4ED8", "#2563EB", "#3B82F6", "#60A5FA", "#93C5FD", "#BFDBFE", "#CBD5E1"]
    cmap = {r["name"]: colors[i % len(colors)] for i, r in enumerate(arr)}
    members = {}
    for pv, rg in (prov_map or {}).items():
        members.setdefault(rg, []).append(pv)
    for rg in members:
        members[rg].sort(key=prov_sort_key)

    segs = "".join(
        f'<i style="width:{max(r["share"] * 100, 0.4):.2f}%;background:{cmap[r["name"]]}" '
        f'title="{esc(r["name"])}：{fmt_wan(r["s"])}（{fmt_pct(r["share"])}）'
        f'　同比 {fmt_pct_sign(r["yoy"])}"></i>' for r in arr)
    cells = "".join(
        f'<button type="button" class="rg-cell" data-rg="{esc(r["name"])}" '
        f'aria-label="只看{esc(r["name"])}：{fmt_wan(r["s"])}，占比 {fmt_pct(r["share"])}" '
        f'title="点击只看{esc(r["name"])}（含 {(len(members.get(r["name"])) or 0)} 个省份）">'
        '<span class="rg-row">'
        f'<span class="rg-dot" style="background:{cmap[r["name"]]}"></span>'
        f'<span class="rg-nm">{esc(r["name"])}</span>'
        f'<b>{fmt_wan(r["s"])}</b>'
        f'<span class="rg-sh">{fmt_pct(r["share"])}</span>'
        f'{pill_g(r, "yoy", False)}</span>'
        f'<span class="rg-pv">{" · ".join(esc(p) for p in members.get(r["name"], [])) or "—"}</span>'
        '</button>' for r in arr)
    return ('<div class="card rg-card">'
            '<div class="tbl-head"><h3>大区结构</h3>'
            f'<span class="cnt">{len(arr)} 个大区 · {label}</span>'
            f'<span class="sum">合计 <b>{fmt_wan(total)}</b></span></div>'
            f'<div class="rg-bar">{segs}</div>'
            f'<div class="rg-grid">{cells}</div>'
            '<div class="dist-note">大区＝省份的上级归并（华东/华北/华中/华南/西南/西北/东北 + 其他），'
            '每条色带与下方色点一一对应，悬停可看数值；<b>点击大区只看该区</b>，再点一次取消。'
            '点选后本卡合计仍是全国口径，下方省份表只保留该区省份。</div></div>')


# ---------------------------------------------------------------- P1
def yoy_bridge(k: dict, year: str, months) -> str:
    """累计同比桥接：去年 → 停售渠道 → 存量渠道 → 今年。

    首屏同时摆着「累计同比 −526.7 万」和「可比口径 +1761.9 万」，
    不给出中间那一步（停售渠道去年还有 2,288.6 万），两个数字必然被读成互相矛盾。
    """
    ex = k.get("ex") or {}
    acc, acc_last = k.get("acc") or 0.0, k.get("accLast")
    if not acc_last or acc_last <= 0:
        return ""
    closed_delta = (ex.get("closedCur") or 0.0) - (ex.get("closedLast") or 0.0)
    stock_delta = ex.get("diff") or 0.0
    # 停售影响小于 1 万时这条桥没信息量，直接不出
    if abs(closed_delta) < 10000:
        return ""
    span = max(acc, acc_last, 1.0)

    def bar(start: float, length: float, cls: str) -> str:
        left = max(0.0, min(100.0, start / span * 100))
        w = max(0.8, abs(length) / span * 100)
        w = max(0.8, min(w, 100.0 - left))
        return f'<b class="{cls}" style="left:{left:.2f}%;width:{w:.2f}%"></b>'

    def row(name: str, start: float, length: float, cls: str, txt: str, tip: str = "") -> str:
        t = f"{name} {txt}" + (f"　{tip}" if tip else "")
        return (f'<div class="vp-wf-row"><i>{name}</i>'
                f'<span class="vp-wf-track" data-tip="{esc(t)}">{bar(start, length, cls)}</span>'
                f'<em class="{cls}">{txt}</em></div>')

    prev = acc_last
    rows = row("去年", 0.0, acc_last, "base", fmt_wan(acc_last),
               f"{int(year)-1} 年 1–{k['maxM']} 月")
    rows += row("停售", min(prev, prev + closed_delta), closed_delta,
                "down" if closed_delta < 0 else "up", fmt_wan_signed_f(closed_delta),
                "、".join(ex.get("channels") or []))
    prev += closed_delta
    rows += row("存量", min(prev, prev + stock_delta), stock_delta,
                "up" if stock_delta >= 0 else "down", fmt_wan_signed_f(stock_delta),
                "剔除停售渠道后的同比增减")
    rows += row("今年", 0.0, acc, "tot", fmt_wan(acc), f"{year} 年 1–{k['maxM']} 月")

    net = acc - acc_last
    verdict = ("存量在涨，被停售吃掉" if stock_delta > 0 > net
               else ("存量与停售同向增长" if stock_delta > 0 else "存量下滑，停售叠加拖累"))
    return ('<div class="vp wfb">'
            f'<div class="vp-hd"><b>累计同比桥接</b><span>1–{k["maxM"]} 月 · 万元</span>'
            f'<span class="vp-verdict">{verdict}</span></div>'
            f'<div class="vp-wf">{rows}</div>'
            f'<div class="vp-side">停售渠道 <b>{len(ex.get("channels") or [])}</b> 个<br>'
            f'净增减 <b class="{dir_cls(net)}">{fmt_wan_signed_f(net)}</b></div></div>')


def render_p1(k: dict, year: str, months, cut: dict | None = None,
              owners=None, owner_total: float = 0.0, prov_note: bool = False,
              bands=None, nat_cur: float = 0.0, nat_acc: float = 0.0,
              zero_ch: dict | None = None) -> str:
    pl = period_label(months)
    pr = period_range(months)
    _ms_p1 = sorted(months) if months else list(ALL_MONTHS)
    tgt_word = "全年目标" if len(_ms_p1) == 12 else ("月度目标" if len(_ms_p1) == 1 else "区间目标")
    rng = (f"{year} 年 · 全年" if k["all"]
           else (f"{year} 年 · {pr}合计" if len(k["months"]) > 1 else f"{year} 年 · {pr}"))
    no_target = k["tgtM"] is None
    # 筛了省份/大区时目标仍是全国口径，硬算达成率会出现「江苏 7.6%」这种必然被误读的数字，
    # 所以达成率卡整块换成「占全国比重」，目标类字段全部让位
    prov_share_m = (k["curM"] / nat_cur) if (prov_note and nat_cur > 0) else None
    prov_share_y = (k["acc"] / nat_acc) if (prov_note and nat_acc > 0) else None
    rate_cls = "" if k["rateM"] is None else ("ok" if k["rateM"] >= 1 else ("warn" if k["rateM"] >= 0.8 else "low"))
    rate_w = 0 if k["rateM"] is None else min(k["rateM"], 1) * 100
    acc_cls = "" if k["accRate"] is None else ("ok" if k["accRate"] >= 1 else ("warn" if k["accRate"] >= 0.8 else "low"))
    acc_w = 0 if k["accRate"] is None else min(k["accRate"], 1) * 100

    h = []

    # ============ 第一行：月度数据 ============
    # 恢复两排结构：月度 4 卡 + 年度 4 卡（年度模块是独立信息层，不能合并掉）
    h.append(f'<div class="kpi-row"><span class="tag">月度数据</span>'
             f'<span class="yr">{rng}</span></div>')
    h.append('<div class="kpi-grid">')

    # 1 销售额
    h.append(f'<div class="kpi"><div class="k-main"><div class="k-label">{pl}销售额</div>'
             f'<div class="k-value">{fmt_wan(k["curM"])}</div>'
             f'<div class="k-sub">{fmt_money(k["curM"])}</div>'
             '</div><div class="k-side">')
    if prov_share_m is not None:
        h.append(f'<span>全国 <b>{fmt_wan(nat_cur)}</b></span>'
                 f'<span>本省占比 <b>{fmt_pct(prov_share_m)}</b></span>')
    elif k["tgtM"]:
        if k.get("tgtMPace"):
            # 当月没跑完：拿 6 天去比 450 万整月目标，差额 -365.5 万会被读成「本月崩了」。
            # 改成同时给「进度目标」和「较进度目标的差」，这才是当月唯一可执行的结论。
            _p = k.get("partial") or {}
            _d = k["gapMPace"]
            h.append(f'<span>{tgt_word} <b>{fmt_wan(k["tgtM"])}</b></span>'
                     f'<span>进度目标 <b>{fmt_wan(k["tgtMPace"])}</b>'
                     + (f'（{_p.get("day")}/{_p.get("days")} 天）' if _p.get("day") else "")
                     + f'</span><span>较进度目标 <b class="{dir_cls(_d)}">{fmt_wan_signed_f(_d)}</b></span>')
        else:
            d = k["curM"] - k["tgtM"]
            h.append(f'<span>{tgt_word} <b>{fmt_wan(k["tgtM"])}</b></span>'
                     f'<span>差额 <b class="{dir_cls(d)}">{fmt_wan_signed_f(d)}</b></span>')
    else:
        h.append(f'<span><i class="pill na">未配置{tgt_word.replace("目标", "")}目标</i></span>')
    h.append('</div></div>')

    # 2 达成率（筛省份时改为「占全国比重」）
    h.append(f'<div class="kpi"><div class="k-main">'
             f'<div class="k-label">{pl}{"占全国比重" if prov_share_m is not None else "达成率"}</div>')
    if prov_share_m is not None:
        h.append(f'<div class="k-value">{fmt_pct(prov_share_m)}</div>'
                 f'<div class="progress"><i style="width:{min(prov_share_m, 1) * 100:.1f}%"></i></div>')
    elif k["rateM"] is None:
        h.append(f'<div class="k-value small">{"未设置" if no_target else "—"}</div>')
    else:
        h.append(f'<div class="k-value">{fmt_pct(k["rateM"])}</div>'
                 f'<div class="progress {rate_cls}"><i style="width:{rate_w:.1f}%"></i>'
                 + (f'<b class="pace" style="left:{min(k["paceM"], 1) * 100:.1f}%" '
                    f'data-tip="时间进度 {fmt_pct(k["paceM"])}（横线）"></b>'
                    if k.get("paceM") is not None else "")
                 + '</div>')
    h.append('</div><div class="k-side">')
    if prov_share_m is not None:
        if k.get("paceM") is not None:
            h.append(f'<span>时间进度 <b>{fmt_pct(k["paceM"])}</b></span>')
        h.append(f'<span>目标仅全国口径</span>')
    elif k["rateM"] is None:
        if no_target:
            txt = f"{year} 年未配置目标"
        else:
            txt = "目标为 0，无达成率" if k["tgtM"] == 0 else "无法计算"
        h.append(f'<span><i class="pill na">{txt}</i></span>')
    elif k.get("paceM") is None:
        d = k["curM"] - k["tgtM"]
        h.append(f'<span>目标 <b>{fmt_wan(k["tgtM"])}</b></span>'
                 f'<span>差额 <b class="{dir_cls(d)}">{fmt_wan_signed_f(d)}</b></span>')
    else:
        pp = (k["rateM"] - k["paceM"]) * 100
        h.append(f'<span>时间进度 <b>{fmt_pct(k["paceM"])}</b></span>')
        # 当月没跑完时，18.8% 这个绝对数会让人以为崩了；补一条「按进度折算」的同尺度结论
        if k.get("rateMPace") is not None:
            h.append(f'<span data-tip="{tgt_word} {fmt_wan(k["tgtM"])} × 时间进度 {fmt_pct(k["paceM"])}'
                     f' = 进度目标 {fmt_wan(k["tgtMPace"])}">按进度折算 '
                     f'<b>{fmt_pct(k["rateMPace"])}</b></span>')
        else:
            h.append(f'<span>{"领先" if pp >= 0 else "落后"}时间进度 <b>{abs(pp):.1f}pt</b></span>')
    h.append('</div></div>')

    # 3 环比增长额
    h.append(f'<div class="kpi"><div class="k-main"><div class="k-label">{pl}环比增长额</div>')
    if k["momDiff"] is None:
        h.append('<div class="k-value small">—</div>')
    else:
        h.append(f'<div class="k-value {dir_cls(k["momDiff"])}">{fmt_wan_signed_f(k["momDiff"])}</div>')
        if k.get("momAligned"):
            d = k["momPrevDay"]
            note = (f'环比按日对齐：比较上月 1–{d} 日（共 {d} 天）' if len(k["months"]) == 1
                    else f'环比按日对齐：上期 {k["momPrevYm"]} 只取 1–{d} 日，其余月份为整月')
            h.append(f'<div class="k-note">{note}</div>')
    h.append('</div><div class="k-side">')
    if k["momDiff"] is None:
        h.append('<span><i class="pill na">缺上期数据</i></span>')
    else:
        prev_lbl = (f'上期 1–{k["momPrevDay"]} 日'
                    if (k.get("momAligned") and len(k["months"]) == 1) else "上期")
        h.append(f'<span>环比 <b class="{dir_cls(k["momRate"])}">{fmt_pct_sign(k["momRate"])}</b></span>'
                 f'<span>{prev_lbl} <b>{fmt_wan(k["prevM"])}</b></span>')
    h.append('</div></div>')

    # 4 同比增长额
    h.append(f'<div class="kpi"><div class="k-main"><div class="k-label">{pl}同比增长额</div>')
    if k["yoyDiff"] is None:
        h.append('<div class="k-value small">—</div>')
    else:
        h.append(f'<div class="k-value {dir_cls(k["yoyDiff"])}">{fmt_wan_signed_f(k["yoyDiff"])}</div>')
    h.append('</div><div class="k-side">')
    if k["yoyDiff"] is None:
        h.append('<span><i class="pill na">缺去年数据</i></span>')
    else:
        h.append(f'<span>同比 <b class="{dir_cls(k["yoyRate"])}">{fmt_pct_sign(k["yoyRate"])}</b></span>'
                 f'<span>去年同期 <b>{fmt_wan(k["lastY"])}</b></span>')
        # 月度同比同样被停售渠道拖住：只写「+9.1%」会被读成存量增速（存量其实 +20.2%）
        exm = k.get("exM") or {}
        if exm.get("last") and (k["lastY"] - exm["last"]) > 10000 and exm.get("rate") is not None:
            gap = k["lastY"] - exm["last"]
            chs_txt = "、".join((k.get("ex") or {}).get("channels") or [])
            tip = f"剔除停售渠道（{chs_txt}，去年同期 {fmt_wan(gap)}，今年为 0）后的同比"
            h.append(f'<span data-tip="{esc(tip)}">'
                     f'可比 <b class="{dir_cls(exm["rate"])}">{fmt_pct_sign(exm["rate"])}</b></span>')
    h.append('</div></div>')

    # 量价拆解：紧贴月度行，直接回答「同比这 ±X 万里，量贡献多少、价贡献多少」
    h.append('</div>')
    h.append(vp_strip(k, pl, cut))
    # 价格带迁移：均价降 4.8% 到底是「全线降价」还是「贵的卖少了」，这一条直接分开
    h.append(band_strip(bands, "同比"))

    # ============ 第二行：年度数据 ============
    h.append(f'<div class="kpi-row yr-row"><span class="tag">年度数据</span>'
             f'<span class="yr">{year} 年 1–{k["maxM"]} 月累计</span></div>')
    h.append('<div class="kpi-grid year">')

    # 5 年度销售额
    h.append('<div class="kpi"><div class="k-main"><div class="k-label">年度销售额</div>'
             f'<div class="k-value">{fmt_wan(k["acc"])}</div>'
             f'<div class="k-sub">{fmt_money(k["acc"])}</div>'
             '</div><div class="k-side">')
    if prov_share_y is not None:
        h.append(f'<span>全国 <b>{fmt_wan(nat_acc)}</b></span>'
                 f'<span>占比 <b>{fmt_pct(prov_share_y)}</b></span>')
    elif k["tgtYear"]:
        gap = k["acc"] - k["tgtYear"]
        h.append(f'<span>年度目标 <b>{fmt_wan(k["tgtYear"])}</b></span>'
                 f'<span>差额 <b class="{dir_cls(gap)}">{fmt_wan_signed_f(gap)}</b></span>')
    else:
        h.append('<span><i class="pill na">未设置年度目标</i></span>')
    h.append('</div></div>')

    # 6 年度达成率（筛省份时改为「年度占全国比重」）
    h.append('<div class="kpi"><div class="k-main">'
             f'<div class="k-label">年度{"占全国比重" if prov_share_y is not None else "达成率"}</div>')
    if prov_share_y is not None:
        h.append(f'<div class="k-value">{fmt_pct(prov_share_y)}</div>'
                 f'<div class="progress"><i style="width:{min(prov_share_y, 1) * 100:.1f}%"></i></div>')
    elif k["accRate"] is None:
        txt = "年度目标为 0" if k["tgtYear"] == 0 else "未设置年度目标"
        h.append(f'<div class="k-value small">—</div>'
                 f'<div class="k-sub"><span class="pill na">{txt}</span></div>')
    else:
        h.append(f'<div class="k-value">{fmt_pct(k["accRate"])}</div>'
                 f'<div class="progress {acc_cls}"><i style="width:{acc_w:.1f}%"></i>'
                 + (f'<b class="pace" style="left:{min(k["pace"], 1) * 100:.1f}%" '
                    f'data-tip="时间进度 {fmt_pct(k["pace"])}（横线）"></b>'
                    if k.get("pace") is not None else "")
                 + '</div>')
    h.append('</div><div class="k-side">')
    if prov_share_y is not None:
        h.append(f'<span>累计销售 <b>{fmt_wan(k["acc"])}</b></span>'
                 f'<span>年度目标仅全国口径</span>')
    elif k["accRate"] is None:
        h.append(f'<span>年度销售额 <b>{fmt_wan(k["acc"])}</b></span>')
    elif k.get("pace") is None:
        h.append(f'<span>年度目标 <b>{fmt_wan(k["tgtYear"])}</b></span>')
    else:
        pp = (k["accRate"] - k["pace"]) * 100
        word = "领先" if pp >= 0 else "落后"
        h.append(f'<span>时间进度 <b>{fmt_pct(k["pace"])}</b></span>'
                 f'<span>{word}时间进度 <b>{abs(pp):.1f}pt</b></span>')
    h.append('</div></div>')

    # 7 累计同比增减额
    h.append('<div class="kpi"><div class="k-main"><div class="k-label">累计同比增减额</div>')
    if k["accLast"] is None or k["accDiff"] is None:
        h.append('<div class="k-value small">—</div>')
    else:
        h.append(f'<div class="k-value {dir_cls(k["accDiff"])}">{fmt_wan_signed_f(k["accDiff"])}</div>')
    # 注脚必须留在主区内（与其余卡同构），否则底栏虚线会被顶高
    if cut and cut.get("day"):
        d_in = cut.get("daysInMonth", 30)
        if cut.get("mode") == "prorate":
            h.append(f'<div class="k-note">同比按日对齐：本期只到 {cut["day"]} 日，'
                     f'去年该月无日级明细，按当月 {cut["day"]}/{d_in} 天折算</div>')
        else:
            h.append(f'<div class="k-note">同比按日对齐：比较 1–{cut["day"]} 日（共 {cut["day"]} 天）</div>')
    h.append('</div><div class="k-side">')
    if k["accLast"] is None:
        h.append(f'<span><i class="pill na">缺 {int(year)-1} 年数据</i></span>')
    else:
        h.append(f'<span>同比 <b class="{dir_cls(k["accRateYoY"])}">{fmt_pct_sign(k["accRateYoY"])}</b></span>'
                 f'<span>去年同期 <b>{fmt_wan(k["accLast"])}</b></span>')
    h.append('</div></div>')

    # 8 可比口径
    ex = k.get("ex") or {}
    h.append('<div class="kpi"><div class="k-main"><div class="k-label">可比口径增长额</div>')
    if ex.get("accLast") is None or not ex.get("accLast"):
        h.append('<div class="k-value small">—</div>')
    else:
        h.append(f'<div class="k-value {dir_cls(ex["diff"])}">{fmt_wan_signed_f(ex["diff"])}</div>')
    ch_list = ex.get("channels") or []
    _kept = ex.get("kept") or []
    # 只写数量＋首个渠道：卡片高度约 161px，把「本期仍含 5.9 万未计入」也塞进来会挤爆
    # （实测溢出到卡片外），差额去页脚口径说明里交代
    if ch_list:
        _note = f'已剔除关闭渠道 {len(ch_list)} 个' + (f'（{esc(ch_list[0])}等）' if len(ch_list) > 1 else f'（{esc(ch_list[0])}）')
        _tip = '已剔除：' + '、'.join(ch_list)
    else:
        _note = '所选范围无已关闭渠道'
        _tip = '所选渠道里没有已关闭渠道'
    if _kept:
        _tip += '；本年才停售仍计入可比：' + '、'.join(_kept)
    h.append(f'<div class="k-note" title="{esc(_tip)}">{_note}</div>'
             '</div><div class="k-side">')
    if ex.get("accLast"):
        h.append(f'<span>同比 <b class="{dir_cls(ex["rate"])}">{fmt_pct_sign(ex["rate"])}</b></span>'
                 f'<span>去年同期 <b>{fmt_wan(ex["accLast"])}</b></span>'
                 f'<span>可比本期 <b>{fmt_wan(ex["acc"])}</b></span>')
    else:
        h.append(f'<span><i class="pill na">缺 {int(year)-1} 年可比数据</i></span>')
    h.append('</div></div></div>')

    # 年度 4 卡与「可比口径」之间存在一步没说的话（停售渠道去年还有 X 万），补桥接条
    h.append(yoy_bridge(k, year, months))

    if prov_note:
        h.append('<div class="inline-tip"><b>当前只看了部分省份</b>：销售额、同比、量价拆解都按所选省份重算，'
                 '目标只配到「月份 × 渠道 × 责任人」，没有省份维度，所以<b>这两张卡已改为「占全国比重」</b>，'
                 '不再显示会被误读的达成率；同比、量价拆解与渠道结构都按所选省份重算。</div>')

    # 责任人达成：把「谁在扛、谁掉队」放在 01 底部，目标取自 targets.csv
    if owners:
        h.append(people_strip(owners, owner_total, prov_note,
                              has_last=bool(k.get("hasLastSlice")), zero_ch=zero_ch))

    if k.get("partial"):
        p = k["partial"]
        _cd, _ad, _d, _ds = p.get("curDay"), p.get("avgDay"), p.get("day"), p.get("days")
        _rmp, _tmp = k.get("rateMPace"), k.get("tgtMPace")
        if _cd and _ad:
            h.append(f'<div class="inline-tip"><b>{p["m"]} 月只录到 {_d} 日（{_d}/{_ds} 天）</b>：'
                     f'当前 {fmt_wan(p["cur"])}，<b>折算日均 {fmt_wan(_cd)}</b>；近 {p["n"]} 个月日均 '
                     f'{fmt_wan(_ad)}，本期为 <b>{_cd / _ad * 100:.0f}%</b>。'
                     + (f'按进度折算的月度目标是 {fmt_wan(_tmp)}，已完成 {fmt_pct(_rmp)}。'
                        if (_rmp is not None and _tmp) else '')
                     + f'<br>同比、环比均按<b>同日期口径</b>对齐：只比去年 / 上月的 1–{_d} 日，'
                       '不是拿 6 天去比整月，这两项可以直接看。</div>')
        else:
            h.append(f'<div class="inline-tip"><b>{p["m"]} 月数据可能尚未同步完整</b>：'
                     f'当前 {fmt_wan(p["cur"])}，仅为近 {p["n"]} 个月均值的 '
                     f'{p["cur"] / p["avg"] * 100:.0f}%，达成率会明显偏低。'
                     '同比、环比均已按「同期日口径」对齐，不受影响。</div>')

    return sum_box(s1_summary(k, year, months, cut, prov_note=prov_note,
                              nat_cur=nat_cur, nat_acc=nat_acc)) + "".join(h)


# ---------------------------------------------------------------- P2
def nice_scale(v: float):
    if v <= 0:
        return 1.0, 1
    target = v * 1.06
    best = None
    for e in range(-3, 10):
        base = 10.0 ** e
        for m in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8):
            step = m * base
            n = math.ceil(target / step)
            if n < 3 or n > 5:
                continue
            waste = (step * n) / target
            if waste > 1.35:
                continue
            if (best is None or waste < best[2] - 1e-9
                    or (abs(waste - best[2]) < 1e-9 and n > best[1])):
                best = (step * n, n, waste)
    if best:
        return best[0], best[1]
    return target, 4


def render_p2(rows, year: str, months, chs, ows, ch_order, ch_color, provs=None,
              cut=None, k=None, targets=None, daily=None) -> str:
    fr = filter_rows(rows, year, chs, ows, provs=provs)
    buckets = [dict() for _ in range(12)]
    for r in fr:
        mi = int(r["ym"][5:7]) - 1
        buckets[mi][r["ch"]] = buckets[mi].get(r["ch"], 0.0) + r["s"]

    present = [c for c in ch_order if any(c in o for o in buckets)]
    # 图例候选渠道不受「渠道筛选」影响：点了某渠道后图例仍列全部渠道，才能直接切走；
    # 年份/责任人/省份照旧生效。（与 template.html chartSVG 的 legendCH 逐字符镜像）
    legend_ch = present
    if chs:
        seen_ch: set = set()
        for r in filter_rows(rows, year, None, ows, provs=provs):
            if r["s"] > 0:
                seen_ch.add(r["ch"])
        legend_ch = [c for c in ch_order if c in seen_ch]
    totals = [sum(o.values()) for o in buckets]
    max_v, n_tick = nice_scale(max(max(totals) if totals else 0, 1))

    sel = sorted(months) if months else list(ALL_MONTHS)
    multi = len(sel) != 12
    # 进行中的月份（数据只到某一天）：整根柱比整月柱矮一截，不标注必然被读成「11 月掉下去了」
    live_m = 0
    if (cut and cut.get("ym") and cut.get("day") and cut.get("daysInMonth")
            and cut["day"] < cut["daysInMonth"] and str(cut["ym"]).startswith(f"{year}-")):
        live_m = int(cut["ym"][5:7])
    W, H, PL, PR, PT, PB = 1040, 390, 66, 18, 18, 42
    pw, ph = W - PL - PR, H - PT - PB
    band = pw / 12
    bar_w = min(52, band * 0.56)

    def yv(v):
        return PT + ph - (v / max_v) * ph

    s = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="1-12月分渠道销售额堆积柱状图">']
    for i in range(n_tick + 1):
        v = max_v * i / n_tick
        yy = yv(v)
        stroke = "#D9DFE9" if i == 0 else "#EFF2F7"
        s.append(f'<line x1="{PL}" y1="{yy:.1f}" x2="{W-PR}" y2="{yy:.1f}" stroke="{stroke}" stroke-width="1"/>')
        s.append(f'<text x="{PL-10}" y="{yy+3.5:.1f}" text-anchor="end" font-size="12" fill="#66738A">{fmt_wan(v)}</text>')

    labels = []          # 数值标签层：最后绘制，压在趋势线之上
    for i in range(12):
        cx = PL + band * i + band / 2
        o = buckets[i]
        acc = 0.0
        segs = []
        for c in present:
            v = o.get(c, 0.0)
            if v <= 0:
                continue
            y0, y1 = yv(acc), yv(acc + v)
            hh = max(2.0, y0 - y1)   # 批次3A：最小 2px，小段在堆积图里不消失
            rx = 2 if hh > 3 else 0
            # 只在「没选中某个月」时降透明度：选了月份时其他月已被 dim，选中月要保住高亮
            _op = ' opacity="0.72"' if ((i + 1) == live_m and not multi) else ""
            segs.append(
                f'<rect x="{cx-bar_w/2:.1f}" y="{y1:.1f}" width="{bar_w:.1f}" height="{hh:.1f}" '
                f'fill="{ch_color[c]}" stroke="#FFFFFF" stroke-width="1" rx="{rx}"{_op}>'
                f'<title>{i+1}月 · {esc(c)}：{fmt_money(v)}</title></rect>'
            )
            acc += v
        is_sel = multi and (i + 1) in sel
        dim = multi and not is_sel
        s.append(f'<g class="bar-g{" dim" if dim else ""}" data-m="{i+1}">')
        s.append(f'<rect x="{PL+band*i:.1f}" y="{PT}" width="{band:.1f}" height="{ph}" fill="transparent"/>')
        s.extend(segs)
        if totals[i] <= 0:
            # 批次3A：该月完全无数据时不留空柱，给弱色「无数据」提示
            s.append(f'<text x="{cx:.1f}" y="{PT+ph-8:.1f}" text-anchor="middle" font-size="11.5" fill="#8A93A3">无数据</text>')
        s.append(f'<text x="{cx:.1f}" y="{H-16}" text-anchor="middle" font-size="12" '
                 f'fill="{"#2563EB" if is_sel else "#6B7684"}" font-weight="{700 if is_sel else 400}">{i+1}月</text>')
        s.append('</g>')
        if totals[i] > 0:
            labels.append(f'<g class="bar-g{" dim" if dim else ""}" data-m="{i+1}">'
                          f'<text x="{cx:.1f}" y="{yv(totals[i])-6:.1f}" text-anchor="middle" font-size="11.5" '
                          'fill="#6B7684" stroke="#FFFFFF" stroke-width="2.4" stroke-linejoin="round" '
                          f'paint-order="stroke">{fmt_wan(totals[i])}'
                          f'{"*" if (i + 1) == live_m else ""}</text></g>')

    s.extend(labels)
    s.append('</svg>')

    legend = ('<button type="button" class="lg-all on" data-focus="">全渠道</button>'
              + "".join(
                  f'<button type="button" data-focus="{esc(c)}">'
                  f'<i style="background:{ch_color[c]}"></i>{esc(c)}</button>'
                  for c in legend_ch)
)
    total_year = sum(totals)

    return (sum_box(s2_summary(totals, months, cut, k, year=year), "走势解读")
            + '<div class="card chart-card">'
            '<div class="chart-top"><div>'
            f'<div style="font-size:13px;font-weight:650">{year} 年分渠道销售额走势</div>'
            f'<div style="font-size:11.5px;color:#66738A;margin-top:3px">全年累计 {fmt_wan(total_year)}'
            '　·　单位：万元　·　点击图例里的渠道名＝只看该渠道（下方各板块同步切换）</div>'
            f'</div><div class="legend">{legend}</div></div>'
            f'<div class="chart-box">{"".join(s)}</div>'
            + (f'<div class="chart-live">* {live_m} 月为进行中月份，仅统计 1–{cut["day"]} 日'
               f'（{cut["day"]}/{cut["daysInMonth"]} 天），柱高不可与整月柱直接比较</div>'
               if live_m else '')
            + '</div>'
            # 日节奏：源表有日级，但只有 cutoff 当月是完整的；筛了省份就没法拆，宁可不显示
            + ('' if provs else render_daily(daily, cut, chs=chs, targets=targets,
                                             ch_color=ch_color, months=months, year=year)))


# ---------------------------------------------------------------- 日销售节奏
_DAILY_CACHE: dict = {}


def daily_series(year: str, ym: str) -> dict | None:
    """抽 cutoff 当月的「日 × 渠道」销售额，供 02 的日节奏条使用。

    月粒度看不出「月末冲刺够不够」，而这个月又只有 1–26 日的数据，
    所以必须给出逐日曲线。源表本身带「销售日期」列，读一次 8.9MB 的 xlsx 约 2–3 秒；
    构建期算完塞进 payload，前端换筛选时不重算（该模块本身就是固定当月）。
    源表缺失或没装 calamine 时返回 None，页面自动隐藏这一块。
    """
    if not str(ym).startswith(str(year) + "-"):
        return None
    key = (str(year), str(ym))
    if key in _DAILY_CACHE:
        return _DAILY_CACHE[key]
    _DAILY_CACHE[key] = None
    p = ROOT / "data" / "社团综合数据库.xlsx"
    if not p.exists():
        return None
    try:
        from python_calamine import CalamineWorkbook
    except Exception:
        return None  # openpyxl 读 16 万行要 3 分钟，不能兜底
    try:
        ws = CalamineWorkbook.from_path(str(p)).get_sheet_by_name("销售数据明细")
        raw = ws.to_python()[1:]
    except Exception as e:
        print(f"[build] 日节奏读取失败，跳过：{type(e).__name__}: {e}")
        return None

    tag = f"{year}年{int(ym[5:7])}月"
    y_int, m_int = int(year), int(ym[5:7])
    day: dict[int, float] = {}
    day_ch: dict[int, dict[str, float]] = {}
    cnt: dict[int, int] = {}

    def _in_month(r) -> bool:
        """该行是否属于目标月。

        2026-12-01：源表存在「月份列为空、只有销售日期」的行（11-30 整天 426 行），
        只认月份列会把它们整段丢掉 —— 02 日节奏比头部本期少 18.1 万。
        月份列空时回退用销售日期判年月（与 sync.parse_ym 同口径）。
        """
        if str(r[1]) == tag:
            return True
        d0 = r[2]
        return (getattr(d0, "year", None) == y_int
                and getattr(d0, "month", None) == m_int)

    # 渠道列漏填时按 (省份, 物料编码) 的当月主渠道回填（与 sync._fill_blank_channel 同口径）
    hist: dict[tuple[str, str], dict[str, int]] = {}
    for r in raw:
        if not _in_month(r):
            continue
        ch0 = str(r[0] or "").strip()
        if not ch0:
            continue
        h = hist.setdefault((str(r[4] or "").strip(), str(r[6] or "").strip()), {})
        h[ch0] = h.get(ch0, 0) + 1

    def _ch_of(r) -> str:
        ch0 = str(r[0] or "").strip()
        if ch0:
            return ch0
        h = hist.get((str(r[4] or "").strip(), str(r[6] or "").strip()))
        if not h:
            return "未知渠道"
        total = sum(h.values())
        top = max(h, key=h.get)
        return top if total >= 2 and h[top] / total >= 0.9 else "未知渠道"

    for r in raw:
        # 列序：渠道 月份 销售日期 负责人 省份 仓组 物料编码 通用名称 品类 销量 销售额
        if not _in_month(r):
            continue
        d = r[2]
        # calamine 给的是 datetime.date / datetime.datetime，字符串或空值时跳过
        dd = int(getattr(d, "day", 0) or 0)
        if not dd:
            continue
        s = float(r[10] or 0)
        day[dd] = day.get(dd, 0.0) + s
        day_ch.setdefault(dd, {})
        ch = _ch_of(r)
        day_ch[dd][ch] = day_ch[dd].get(ch, 0.0) + s
        cnt[dd] = cnt.get(dd, 0) + 1
    if not day:
        return None

    out = {
        "ym": str(ym),
        "daysInMonth": calendar.monthrange(int(year), int(ym[5:7]))[1],
        "day": {str(k): v for k, v in sorted(day.items())},
        "dayCh": {str(k): v for k, v in sorted(day_ch.items())},
        "rows": {str(k): v for k, v in sorted(cnt.items())},
        "source_mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
    }
    _DAILY_CACHE[key] = out
    return out


def _nice_step(x: float) -> float:
    """把任意步长收成 1/2/3/4/5/6/8×10ⁿ，y 轴刻度才读得出来（5.8/11.6 这种没人能心算）。"""
    if x <= 0:
        return 1.0
    e = 10 ** math.floor(math.log10(x))
    for m in (1, 2, 3, 4, 5, 6, 8, 10):
        if x <= m * e + 1e-9:
            return m * e
    return 10 * e


def _fmt_tick(v: float) -> str:
    if v <= 0:
        return "0"
    return f"{v:.1f}".rstrip("0").rstrip(".") if v < 10 else f"{v:.0f}"


def render_daily(dl: dict | None, cut: dict | None, chs=None, targets=None,
                 ch_color=None, months=None, year: str | None = None) -> str:
    """02 下方的「当月销售节奏」条：逐日柱 + 日均线 + 目标日均线。

    只覆盖 cutoff 当月（其他月份没有完整的日级明细）。用户筛了渠道时，
    柱子和目标都按所选渠道重算；筛了省份则整体隐藏——源表日级无法按省拆分时
    强行缩放等于编数据，宁可不说。
    """
    if not dl or not cut:
        return ""
    ym = dl.get("ym") or ""
    if not ym:
        return ""
    cut_day = int(cut.get("day") or 0)
    if cut.get("ym") != ym or cut_day <= 0:
        return ""
    # 只有「这一年的这个月」才画日节奏：切到 2025 年时不能拿 2026-12 的逐日数据充数
    if year and str(ym)[:4] != str(year):
        return ""
    # 所选月份不包含当月时，这块与本筛选无关，隐藏
    if months and int(ym[5:7]) not in set(months):
        return ""

    dim = int(dl["daysInMonth"])
    day = {int(k): v for k, v in (dl.get("day") or {}).items()}
    day_ch = {int(k): v for k, v in (dl.get("dayCh") or {}).items()}
    days = list(range(1, cut_day + 1))
    if chs:
        vals = [sum(v for c, v in (day_ch.get(d) or {}).items() if c in chs) for d in days]
    else:
        vals = [day.get(d, 0.0) for d in days]
    if not any(vals):
        return ""
    mx = max(vals) or 1.0
    # y 轴刻度：先定「整」步长再定顶端，柱高按 sc 归一。
    # 原来只有两条参考线标签，孤立看某一天读不出绝对值。
    step = _nice_step(mx * 1.14 / 4)
    n_tick = max(3, min(6, int(math.ceil(mx * 1.14 / step - 1e-9))))
    sc = step * n_tick
    n = len(vals)
    avg = sum(vals) / n

    # 目标日均 = 月目标 ÷ 当月天数（不是 ÷ 已过天数），这样「今天够不够」才有参照
    tg = 0.0
    for row in ((targets or {}).get("monthly") or {}).get(ym, []) or []:
        if len(row) < 3:
            continue
        if chs and row[0] not in chs:
            continue
        tg += float(row[2] or 0)
    tgt_day = tg / dim if tg else 0.0

    hi_i = max(range(n), key=lambda i: vals[i])
    lo_i = min(range(n), key=lambda i: vals[i])
    above = sum(1 for v in vals if tgt_day and v >= tgt_day)

    cols = []
    for i, d in enumerate(days):
        v = vals[i]
        h = max(2.0, v / sc * 100)
        # 三档按「目标日均」切：≥100% 达标 / 85–100% 接近 / <85% 偏低。
        # 原来按「≥目标 → ok，≥日均 → hi」分，但日均通常高于目标日均，中间档永远命中不了。
        if tgt_day:
            cls = "ok" if v >= tgt_day else ("mid" if v >= tgt_day * 0.85 else "lo")
        else:
            cls = "hi" if v >= avg else "lo"
        tip = f"{int(ym[5:7])}月{d}日 {fmt_wan(v)}"
        if avg:
            tip += f"（日均 {fmt_wan(avg)}，{(v / avg - 1) * 100:+.0f}%）"
        if tgt_day:
            tip += f"；目标日均 {fmt_wan(tgt_day)}"
        cols.append(f'<div class="dos-b {cls}" data-tip="{esc(tip)}">'
                    f'<i style="height:{h:.1f}%"></i></div>')

    refs = ""
    # 线上不再挂文字：两条虚线本就压在柱子上，标签必然盖住 1 日/26 日的柱顶。
    # 改为把「线＝什么」交给上方图例（虚线样式 + 数值），图面只留线本身。
    if avg:
        refs += (f'<b class="dos-ref avg" style="bottom:{avg / sc * 100:.1f}%" '
                 f'data-tip="日均 {fmt_wan(avg)}"></b>')
    if tgt_day and tgt_day < mx * 1.45:
        refs += (f'<b class="dos-ref tgt" style="bottom:{tgt_day / sc * 100:.1f}%" '
                 f'data-tip="目标日均 {fmt_wan(tgt_day)}"></b>')

    days_row = "".join(f'<span>{d}</span>' for d in days)
    # 网格线从 1 份起画（0 轴由 .dos-bars 的底边框充当）
    grid = "".join(f'<i class="dos-gl" style="bottom:{i * 100 / n_tick:.2f}%"></i>'
                   for i in range(1, n_tick))
    ylab = "".join(f'<span style="bottom:{i * 100 / n_tick:.2f}%">{_fmt_tick(step * i / 10000)}</span>'
                   for i in range(n_tick + 1))
    note = (f"柱高＝当日销售额（万元）；虚线为日均线与目标日均线。"
            f"{int(ym[5:7])} 月 1–{cut_day} 日共 <b>{fmt_wan(sum(vals))}</b>，"
            f"日均 <b>{fmt_wan(avg)}</b>")
    if tgt_day:
        ratio = avg / tgt_day
        dlt = avg - tgt_day
        ratio_cls = 'up' if ratio >= 1 else 'down'
        note += (f"，为目标日均 <b>{fmt_wan(tgt_day)}</b> 的 "
                 f'<b class="{ratio_cls}">{ratio * 100:.1f}%</b>'
                 f"（{'+' if dlt >= 0 else '−'}{fmt_wan(abs(dlt))}/天，"
                 f"{n} 天里有 {above} 天达标）")
    if cut_day < dim:
        # 不能一律写「27–30 日源表未录入」：29、30 是未来日期，根本没到，
        # 说成「未录入」会让人以为源表连着漏了 4 天。按北京时间判「今天」。
        _now = now_bj()
        def _drange(a: int, b: int) -> str:
            return f"{a} 日" if a == b else f"{a}–{b} 日"
        if _now.strftime("%Y-%m") == ym:
            _should = min(_now.day - 1, dim)
            if _should > cut_day:
                note += f"；{_drange(cut_day + 1, _should)}源表尚无记录"
                note += (f"，{_drange(_should + 1, dim)}尚未到，均不计入" if dim > _should else "，不计入")
            else:
                note += f"；{_drange(_should + 1, dim)}尚未到，不计入"
        else:
            note += f"；{_drange(cut_day + 1, dim)}暂无数据，不计入"
    note += "。"
    # 月未过完时，「照这个节奏走完能到多少」才是要判断的事
    if cut_day < dim and avg > 0:
        proj = avg * dim
        note += (f"若余下 {dim - cut_day} 天维持日均，全月约 <b>{fmt_wan(proj)}</b>")
        if tg:
            gap = proj - tg
            gap_cls = 'up' if gap >= 0 else 'down'
            note += (f"，{'超' if gap >= 0 else '欠'}目标 "
                     f'<b class="{gap_cls}">{fmt_wan(abs(gap))}</b>'
                     f"（{abs(proj / tg - 1) * 100:.1f}%）")
        note += "。"

    return ('<div class="card dos-card">'
            '<div class="tbl-head"><h3>当月销售节奏 · 逐日</h3>'
            f'<span class="cnt">{int(ym[5:7])} 月 1–{cut_day} 日 · {n} 天</span>'
            f'<span class="sum">峰值 {int(ym[5:7])}/{hi_i + 1} {fmt_wan(vals[hi_i])}'
            f'　谷值 {int(ym[5:7])}/{lo_i + 1} {fmt_wan(vals[lo_i])}</span></div>'
            '<div class="dos-legend"><span><i class="lg-ok"></i>达标 ≥100%</span>'
            '<span><i class="lg-mid"></i>接近 85–100%</span>'
            '<span><i class="lg-lo"></i>偏低 &lt;85%</span>'
            '<span class="dos-lg-note">（相对目标日均）</span>'
            + (f'<span><i class="lg-line"></i>日均 {fmt_wan(avg)}</span>' if avg else "")
            + (f'<span><i class="lg-line tgt"></i>目标日均 {fmt_wan(tgt_day)}</span>'
               if tgt_day and tgt_day < mx * 1.45 else "")
            + '</div>'
            f'<div class="dos"><div class="dos-plot">'
            f'<u class="dos-unit">万元</u><div class="dos-y">{ylab}</div>{grid}{refs}'
            f'<div class="dos-bars" style="grid-template-columns:repeat({n},1fr)">'
            f'{"".join(cols)}</div></div>'
            f'<div class="dos-days" style="grid-template-columns:repeat({n},1fr)">'
            f'{days_row}</div></div>'
            f'<div class="dist-note">{note}</div></div>')


# ---------------------------------------------------------------- P3/P4
def dim_series(rows, year: str, months, chs, ows, key: str, ignore_ch=False,
               ly_rows=None, provs=None, pm_rows=None, cut=None):
    """按某个维度聚合：本期 / 上期 / 去年同期，并按本期销售额降序。

    同比取 ly_rows（去年同月截到相同日号），环比取 pm_rows（上月截到相同日号），
    保证分布表里的同比、环比都是「同一天数」比出来的。
    """
    ly_rows = ly_rows if ly_rows is not None else rows
    pm_rows = pm_rows if pm_rows is not None else pm_rows_for(rows, cut or {},
                                                              sorted(months) if months else ALL_MONTHS)
    cur_rows = filter_rows(rows, year, chs, ows, ignore_ch, provs=provs)
    last_rows = filter_rows(ly_rows, str(int(year) - 1), chs, ows, ignore_ch, provs=provs)
    pm_cur_rows = filter_rows(pm_rows, year, chs, ows, ignore_ch, provs=provs)
    pm_last_rows = filter_rows(pm_rows, str(int(year) - 1), chs, ows, ignore_ch, provs=provs)
    sel = sorted(months) if months else list(ALL_MONTHS)
    sel_set = set(sel)

    cur, prev, last = defaultdict(float), defaultdict(float), defaultdict(float)
    prev_cur, prev_last = set(), set()
    for is_py, pm in prev_window(sel):
        (prev_last if is_py else prev_cur).add(pm)

    for r in cur_rows:
        m = int(r["ym"][5:7])
        k = r[key]
        if m in sel_set:
            cur[k] += r["s"]
    for r in last_rows:
        m = int(r["ym"][5:7])
        k = r[key]
        if m in sel_set:
            last[k] += r["s"]
    for r in pm_cur_rows:
        if int(r["ym"][5:7]) in prev_cur:
            prev[r[key]] += r["s"]
    for r in pm_last_rows:
        if int(r["ym"][5:7]) in prev_last:
            prev[r[key]] += r["s"]

    total = sum(cur.values())
    arr = sorted(cur.items(), key=lambda kv: (-kv[1], kv[0]))
    has_last = bool(last_rows)

    out = []
    for name, v in arr:
        pv, lv = prev.get(name, 0.0), last.get(name, 0.0)
        out.append({
            "name": name, "s": v,
            "share": (v / total) if total > 0 else 0.0,
            "mom": ((v - pv) / pv) if pv > 0 else None,
            "yoy": ((v - lv) / lv) if (has_last and lv > 0) else None,
            # 增减额：文字总结与归因都用绝对值判断「谁贡献了增长」，避免低基数百分比失真
            "dYoy": (v - lv) if has_last else None,
            "dMom": (v - pv) if prev else None,
            "last": lv, "prev": pv,
        })
    return out, total


def vanished_series(rows, ly_rows, year: str, months, chs, ows, key: str,
                    ignore_ch=False, provs=None) -> list:
    """今年销售额为 0、去年有销售额的维度值：渠道停售、责任人移交、品项下架。

    分布表只遍历「今年出现过」的值，会把这些行整条丢掉，导致表内同比加总
    与头部总额同比对不上（2026-11：渠道表差 33.7 万、责任人表差 36.2 万）。
    补回来并标 gone，读者能直接看到差额去了哪。
    """
    sel = set(sorted(months) if months else ALL_MONTHS)
    cs = None if ignore_ch else (set(chs) if chs else None)
    os_ = set(ows) if ows else None
    gs = set(provs) if provs else None
    pre, lpre = year + "-", str(int(year) - 1) + "-"

    def keep(r, prefix):
        if not r["ym"].startswith(prefix):
            return False
        if int(r["ym"][5:7]) not in sel:
            return False
        if cs and r["ch"] not in cs:
            return False
        if os_ and r["ow"] not in os_:
            return False
        if gs and r.get("pv") not in gs:
            return False
        return True

    have, last = set(), defaultdict(float)
    for r in rows:
        if keep(r, pre):
            have.add(r[key])
    for r in ly_rows:
        if keep(r, lpre):
            last[r[key]] += r["s"]
    out = []
    for k, v in last.items():
        if k in have or v <= 0:
            continue
        out.append({"name": k, "s": 0.0, "share": 0.0, "mom": None, "yoy": None,
                    "dYoy": -v, "dMom": None, "last": v, "prev": 0.0, "gone": True})
    out.sort(key=lambda r: (r["dYoy"], r["name"]))
    return out


# ---------------------------------------------------------------- 价格带
PRICE_BANDS = [(0.0, 5.0, "<5 元"), (5.0, 8.0, "5–8 元"), (8.0, 12.0, "8–12 元"),
               (12.0, 20.0, "12–20 元"), (20.0, float("inf"), "≥20 元")]


def price_band(rows, ly_rows, year: str, months, chs, ows, provs=None):
    """销售额在 5 个价格带上的结构（按 销售额÷销量 得单件价），今年 vs 去年同口径。

    均价一个数掉 4.8% 有两种完全不同的成因：全线降价，或者贵的卖少了、便宜的卖多了。
    价格带结构能直接把这两种拆开，指导的是选品和排期，而不是「要不要降价」。
    """
    sel = set(sorted(months) if months else ALL_MONTHS)

    def dist(src, y):
        bucket = {b[2]: 0.0 for b in PRICE_BANDS}
        vol = {b[2]: 0.0 for b in PRICE_BANDS}
        tot = 0.0
        for r in filter_rows(src, y, chs, ows, provs=provs):
            if int(r["ym"][5:7]) not in sel or r["v"] <= 0 or r["s"] <= 0:
                continue
            p = r["s"] / r["v"]
            for lo, hi, nm in PRICE_BANDS:
                if lo <= p < hi:
                    bucket[nm] += r["s"]
                    vol[nm] += r["v"]
                    tot += r["s"]
                    break
        return bucket, vol, tot

    cur, curv, tc = dist(rows, year)
    base, basev, tb = dist(ly_rows, str(int(year) - 1))
    if tc <= 0 or tb <= 0:
        return None
    return [{"name": nm, "cur": cur[nm], "base": base[nm],
             "curV": curv[nm], "baseV": basev[nm],
             "curPct": cur[nm] / tc * 100, "basePct": base[nm] / tb * 100,
             "delta": cur[nm] / tc * 100 - base[nm] / tb * 100}
            for _, _, nm in PRICE_BANDS]


def band_strip(bands, label: str = "同比") -> str:
    """价格带迁移：上下两条 100% 堆叠条（去年 / 今年）+ 右侧最大变化 + 底部一句结论。"""
    if not bands:
        return ""
    shades = ["#1E3A8A", "#2563EB", "#60A5FA", "#93C5FD", "#CBD5E1"]
    cmap = {b["name"]: shades[i % len(shades)] for i, b in enumerate(bands)}

    def row(title, key):
        segs = "".join(
            f'<i style="width:{max(b[key], 0):.2f}%;background:{cmap[b["name"]]}" '
            f'title="{esc(b["name"])}：{fmt_pct(b[key] / 100)}"></i>' for b in bands)
        return f'<div class="pb-row"><span class="pb-t">{title}</span><div class="pb-track">{segs}</div></div>'

    moves = sorted(bands, key=lambda b: -abs(b["delta"]))[:2]
    side = ('<div class="pb-side">' + "".join(
        f'<b class="{"up" if m["delta"] > 0 else "down"}">'
        f'{esc(m["name"])} {"升" if m["delta"] > 0 else "降"} {abs(m["delta"]):.1f}pt</b>'
        for m in moves) + '</div>')
    legend = "".join(f'<span class="pb-lg"><i style="background:{cmap[b["name"]]}"></i>{esc(b["name"])}</span>'
                     for b in bands)

    # ---- 结论：只看「8–12 元 −12.9pt」读者仍要自己推是结构还是降价，这里直接给答案 ----
    low = sum(b["delta"] for b in bands[:2])       # <5 元 + 5–8 元 合计变化
    inside = [b for b in bands if b["baseV"] > 0 and b["curV"] > 0]
    inside_dn = sum(1 for b in inside if b["cur"] / b["curV"] < b["base"] / b["baseV"])
    sv_c = sum(b["curV"] for b in bands)
    sv_b = sum(b["baseV"] for b in bands)
    foot = ""
    if sv_c > 0 and sv_b > 0:
        ac, ab = (sum(b["cur"] for b in bands) / sv_c,
                  sum(b["base"] for b in bands) / sv_b)
        foot = f"单件均价 {ab:.1f} → {ac:.1f} 元（{fmt_pct_sign(ac / ab - 1)}）"
        if abs(low) >= 1.0:
            word = "结构下移：贵的卖少了、便宜的卖多了" if low > 0 \
                else "结构上移：便宜的卖少了、高价带吃进更多"
            foot += f"；&lt;8 元占比 {low:+.1f}pt，属{word}"
            if inside and inside_dn >= max(3, len(inside) - 1):
                foot += f"，同时 {inside_dn}/{len(inside)} 个带内单价也下移——结构为主、价格次之"
        else:
            foot += "；各带占比基本没动，均价变化来自带内定价（全线降价/涨价），不是卖的结构变了"
        foot += "。"

    return ('<div class="pb"><div class="pb-hd"><b>价格带迁移</b>'
            f'<span>销售额结构 · {esc(label)}</span></div>'
            '<div class="pb-bars">' + row("去年", "basePct") + row("今年", "curPct") + '</div>'
            + side +
            f'<div class="pb-legend">{legend}</div>'
            + (f'<div class="pb-foot">{foot}</div>' if foot else '') + '</div>')


def dim_body(series, highlight=None, sub=None) -> str:
    """sub：可选的「名称 → 上级标签」映射（省份表用它显示所属大区）。"""
    hl = set(highlight or [])
    body = []
    for i, r in enumerate(series):
        cls = ' class="hl"' if r["name"] in hl else ""
        tag = ""
        if sub and sub.get(r["name"]):
            tag = f'<span class="pv-rg">{esc(sub[r["name"]])}</span>'
        body.append(
            f'<tr{cls}><td title="{esc(r["name"])}"><span class="rank{" top" if i < 3 else ""}">{i+1}</span>'
            f'{esc(r["name"])}{tag}</td>'
            f'<td class="num">{fmt_wan(r["s"])}</td>'
            f'<td class="num">{fmt_pct(r["share"])}</td>'
            f'<td>{pill_g(r, "yoy", i < 3)}</td><td>{pill_g(r, "mom", i < 3)}</td></tr>'
        )
    if not body:
        body = ['<tr><td colspan="5" class="empty">当前筛选条件下无数据</td></tr>']
    return "".join(body)


def dim_table(rows, year: str, months, chs, ows, key: str,
              ignore_ch=False, highlight=None, limit=None, ly_rows=None, provs=None,
              pm_rows=None, cut=None, sub=None):
    arr, total = dim_series(rows, year, months, chs, ows, key, ignore_ch,
                            ly_rows=ly_rows, provs=provs, pm_rows=pm_rows, cut=cut)
    if limit:
        arr = arr[:limit]
    return dim_body(arr, highlight, sub), len(arr), total


def table_card(title: str, count: int, total: float, body: str, note: str = "",
               name_head: str = "名称") -> str:
    note_html = f'<div style="padding:8px 16px 12px;font-size:11.5px;color:#66738A">{note}</div>' if note else ""
    # 超过 11 行时给「展开全部」：滚动区默认 417px 只能露 11 行，没有提示会被当成只有这些
    more = (f'<button type="button" class="tbl-more" data-more="1">'
            f'展开全部 {count} 项</button>') if count > 11 else ''
    return ('<div class="card tbl-card">'
            f'<div class="tbl-head"><h3>{title}</h3><span class="cnt">{count} 项</span>'
            f'<span class="sum">合计 <b>{fmt_wan(total)}</b></span>'
            '<button class="btn-export card-exp" type="button" title="导出本表为 CSV（Excel 可直接打开）">导出 CSV</button></div>'
            f'<div class="tbl-scroll"><table><thead><tr><th>{name_head}</th><th>销售额</th><th>占比</th>'
            f'<th>同比</th><th>环比</th></tr></thead><tbody>{body}</tbody></table></div>'
            f'{more}{note_html}</div>')


def dist_card(title: str, series, total: float, color_of, highlight=None, note: str = "",
              scope: str = "") -> str:
    """横向条形 + 明细列合并成一张图：条形长度＝相对第一名，同行直接给销售额、占比、同比、环比。"""
    hl = set(highlight or [])
    only_hl = bool(hl)
    max_v = max((r["s"] for r in series), default=0) or 1.0

    head = ('<div class="dist-head">'
            '<span></span><span>名称</span><span></span>'
            '<span class="r">销售额</span><span class="r">占比</span>'
            '<span>同比</span><span>环比</span></div>')

    rows_html = []
    for i, r in enumerate(series):
        is_gone = bool(r.get("gone"))
        is_hl = r["name"] in hl
        cls = "dist-row" + (" gone" if is_gone else
                            (" hl" if (only_hl and is_hl) else (" dim" if only_hl else "")))
        w = 0.0 if is_gone else max(1.2, r["s"] / max_v * 100)
        if is_gone:
            tip = (f'{esc(r["name"])}：本期 0，去年同期 {fmt_money(r["last"])}'
                   f'　同比 {fmt_wan_signed_f(r["dYoy"])}（已停售，不计入本期合计）')
            rank = '<span class="rank gone-mark">—</span>'
            nm = esc(r["name"])
            vtxt = '<span class="dist-v gone-v">0</span>'
            bar = '<span class="dist-bar"><i class="gone-word">停售</i></span>'
            yoy_html = f'<span class="pill down">{fmt_wan_signed_f(r["dYoy"])}</span>'
            mom_html = '<span class="pill flat">—</span>'
        else:
            tip = (f'{esc(r["name"])}：{fmt_money(r["s"])}（占比 {fmt_pct(r["share"])}）'
                   f'　同比 {fmt_pct_sign(r["yoy"])}　环比 {fmt_pct_sign(r["mom"])}')
            rank = f'<span class="rank{" top" if i < 3 else ""}">{i + 1}</span>'
            nm = esc(r["name"])
            vtxt = f'<span class="dist-v">{fmt_wan(r["s"])}</span>'
            bar = (f'<span class="dist-bar"><i style="width:{w:.2f}%;'
                   f'background:{color_of(r["name"])}"></i></span>')
            yoy_html = pill_g(r, "yoy", i < 3)
            mom_html = pill_g(r, "mom", i < 3)
        rows_html.append(
            f'<div class="{cls}" title="{tip}">{rank}'
            f'<span class="dist-nm">{nm}</span>'
            f'{bar}'
            f'{vtxt}<span class="dist-p">{fmt_pct(r["share"])}</span>'
            f'<span class="dist-yoy">{yoy_html}</span>'
            f'<span class="dist-mom">{mom_html}</span>'
            '</div>')

    body = "".join(rows_html) or '<div class="empty" style="padding:22px 0">当前筛选条件下无数据</div>'
    cnt = f'{len(series)} 项' + (f' · {scope}' if scope else '')
    note_html = f'<div class="dist-note">{note}</div>' if note else ""
    return ('<div class="card dist-card">'
            f'<div class="tbl-head"><h3>{title}</h3><span class="cnt">{cnt}</span>'
            f'<span class="sum">合计 <b>{fmt_wan(total)}</b></span>'
            '<button class="btn-export card-exp" type="button" title="导出本表为 CSV（Excel 可直接打开）">导出 CSV</button></div>'
            f'{head}<div class="dist-list">{body}</div>{note_html}</div>')


def ch_prov_matrix(rows, year, months, chs, ows, ly_rows=None, provs=None,
                   max_cols: int = 12) -> str:
    """渠道 × 省份 的同比增减额矩阵。

    03 的两张分布表只回答「哪个渠道涨跌」，回答不了「某个渠道是在哪个省掉的」——
    原来只能去 05 的热力图一个个反查。这里把两个维度摊平：行＝渠道（已停售的
    渠道整行标灰，仍是全绿，与分布表口径一致），列＝本期销售额 Top N 省份 + 其余合并。
    """
    ly_rows = ly_rows if ly_rows is not None else rows
    sel = set(sorted(months) if months else ALL_MONTHS)
    cur_rows = filter_rows(rows, year, chs, ows, False, provs=provs)
    last_rows = filter_rows(ly_rows, str(int(year) - 1), chs, ows, False, provs=provs)

    cur, last = defaultdict(float), defaultdict(float)
    ch_cur, pv_cur, pv_last = defaultdict(float), defaultdict(float), defaultdict(float)
    for r in cur_rows:
        if int(r["ym"][5:7]) not in sel:
            continue
        cur[(r["ch"], r["pv"])] += r["s"]
        ch_cur[r["ch"]] += r["s"]
        pv_cur[r["pv"]] += r["s"]
    for r in last_rows:
        if int(r["ym"][5:7]) not in sel:
            continue
        last[(r["ch"], r["pv"])] += r["s"]
        pv_last[r["pv"]] += r["s"]
    if not cur and not last:
        return ""
    # 缺去年基数时整表只能显示本期值，会被误读成「全面增长」，直接不出这张卡
    if not last:
        return ""

    # 行：今年有销售的渠道（按本期降序）+ 已停售渠道（今年 0、去年有）
    gone_sum = defaultdict(float)
    for (c, _p), v in last.items():
        if c not in ch_cur and v > 0:
            gone_sum[c] += v
    ch_order = [c for c, _ in sorted(ch_cur.items(), key=lambda kv: -kv[1])]
    ch_order += sorted(gone_sum, key=lambda c: -gone_sum[c])

    # 列：本期 Top N 省份 + 「去年有、今年无销售」的省份 + 其余合并。
    # 后半段必须补：这类省份会进 row_tot（row_tot 按 all_pv 求和），若不占一列，
    # 行内加总就小于「合计」——筛选单一责任人时省份少、最容易看出来（江西 / 湖北）。
    pv_order = [p for p, _ in sorted(pv_cur.items(), key=lambda kv: -kv[1])]
    pv_order += sorted((p for p in pv_last if p not in pv_cur), key=lambda p: -pv_last[p])
    head_pv, rest_pv = pv_order[:max_cols], pv_order[max_cols:]
    all_pv = set(p for (_c, p) in cur) | set(p for (_c, p) in last)

    def d(c, p):
        return cur.get((c, p), 0.0) - last.get((c, p), 0.0)

    cell_v, row_tot, col_tot = {}, {}, {}
    for c in ch_order:
        for p in head_pv:
            cell_v[(c, p)] = d(c, p)
        cell_v[(c, "__rest__")] = sum(d(c, p) for p in rest_pv)
        row_tot[c] = sum(d(c, p) for p in all_pv)
    for p in head_pv:
        col_tot[p] = sum(d(c, p) for c in ch_order)
    rest_tot = sum(cell_v[(c, "__rest__")] for c in ch_order)
    grand = sum(row_tot.values())
    mx = max(list((abs(v) for v in cell_v.values())) + [abs(v) for v in row_tot.values()]
             + [abs(v) for v in col_tot.values()] + [abs(rest_tot)], default=0.0)

    def cell(v):
        # 与 05 热力矩阵同规则：|Δ|<500 元当 0，留空不占视觉
        if abs(v) < 500:
            return '<span class="heat-zero">—</span>'
        return ("▲" if v > 0 else "▼") + fmt_wan_f(abs(v))

    head = ['<tr><th class="heat-corner">渠道 ＼ 省份</th>']
    head += [f'<th title="{esc(p)}">{esc(p)}</th>' for p in head_pv]
    if rest_pv:
        head.append(f'<th class="heat-tot" title="其余 {len(rest_pv)} 个省合计">其余 {len(rest_pv)} 省</th>')
    head.append('<th class="heat-tot">合计</th></tr>')

    body = []
    for c in ch_order:
        is_gone = c not in ch_cur
        cls = ' class="heat-row gone"' if is_gone else ' class="heat-row"'
        ttl = esc(c) + ("（本期已停售）" if is_gone else "")
        body.append(f'<tr><th{cls} title="{ttl}">{esc(c)}</th>')
        for p in head_pv:
            v = cell_v[(c, p)]
            body.append(f'<td style="{_heat_style(v, mx, dim=is_gone)}">{cell(v)}</td>')
        if rest_pv:
            v = cell_v[(c, "__rest__")]
            body.append(f'<td class="heat-tot" style="{_heat_style(v, mx, dim=is_gone)}">{cell(v)}</td>')
        v = row_tot[c]
        body.append(f'<td class="heat-tot" style="{_heat_style(v, mx, dim=is_gone)}"><b>{cell(v)}</b></td></tr>')
    body.append('<tr class="heat-sum"><th class="heat-row">合计</th>')
    for p in head_pv:
        body.append(f'<td style="{_heat_style(col_tot[p], mx)}">{cell(col_tot[p])}</td>')
    if rest_pv:
        body.append(f'<td style="{_heat_style(rest_tot, mx)}">{cell(rest_tot)}</td>')
    body.append(f'<td style="{_heat_style(grand, mx)}"><b>{cell(grand)}</b></td></tr>')

    n_gone = len(ch_order) - len([c for c in ch_order if c in ch_cur])
    # 合计里含着停售渠道的负值，不拆开就会被读成「全渠道在跌」：
    # 2026-11 在售渠道其实是 ▲5.7 万，合计 −38 万全来自美团优选等停售行
    active_tot = sum(row_tot[c] for c in ch_order if c in ch_cur)
    note = (f'行＝渠道，列＝省份（按本期销售额取前 {len(head_pv)}，其余合并成一列）；'
            '格值＝同比增减额，红涨绿跌，空白＝该渠道在该省变化不足 500 元')
    if n_gone:
        gone_tot = grand - active_tot
        note += (f'；标灰带「停售」的 {n_gone} 行＝本期已无销售、去年有销售（色块已减淡），'
                 f'合计里它们贡献 {fmt_wan_signed_f(gone_tot)}，'
                 f'剔除后仍在售的渠道合计 {fmt_wan_signed_f(active_tot)}')
    if chs:
        note += f'；已按渠道筛选，只显示所选 {len(chs)} 个渠道'
    if provs:
        note += f'；已有省份筛选，列只覆盖所选 {len(provs)} 个省'
    scoped = f'{len(head_pv)} 省' + (f'＋其余 {len(rest_pv)} 省' if rest_pv else "")
    legend = ('<div class="heat-legend"><span class="hl-t">增减（万元）</span>'
              '<span class="hl-item"><i style="background:rgba(226,61,61,.72)"></i>强正</span>'
              '<span class="hl-item"><i style="background:rgba(226,61,61,.48)"></i>中正</span>'
              '<span class="hl-item"><i style="background:rgba(226,61,61,.24)"></i>弱正</span>'
              '<span class="hl-item"><i style="background:#F2F4F7"></i>0</span>'
              '<span class="hl-item"><i style="background:rgba(18,161,80,.24)"></i>弱负</span>'
              '<span class="hl-item"><i style="background:rgba(18,161,80,.48)"></i>中负</span>'
              '<span class="hl-item"><i style="background:rgba(18,161,80,.72)"></i>强负</span>'
              '<span class="hl-note">红涨绿跌 · ▲正 ▼负</span></div>')
    return ('<div class="card heat-card chpv">'
            '<div class="tbl-head"><h3>渠道 × 省份：增减额出在哪个省</h3>'
            f'<span class="cnt">{len(ch_order)} 个渠道 × {scoped}</span>'
            f'<span class="sum">合计 <b class="{"up" if grand > 0 else "down"}">'
            f'{fmt_wan_signed_f(grand)}</b></span></div>'
            + legend
            + '<div class="heat-box"><div class="heat-wrap"><table class="heat chpv">'
            + '<thead>' + "".join(head) + '</thead><tbody>' + "".join(body) + '</tbody></table></div></div>'
            + f'<div class="dist-note">{note}</div></div>')


def render_p3(rows, year, months, chs, ows, ch_color, cat_color, ly_rows=None, provs=None,
              pm_rows=None, cut=None):
    s_ch, t_ch = dim_series(rows, year, months, chs, ows, "ch", ignore_ch=True,
                            ly_rows=ly_rows, provs=provs, pm_rows=pm_rows, cut=cut)
    # 已停售渠道补进表尾：分布表只遍历「今年出现过」的值，会把停售渠道整条丢掉，
    # 表内同比加总就会比总额同比少掉那一块（2026-11 差 33.7 万，全是美团优选）
    gone_ch = vanished_series(rows, ly_rows if ly_rows is not None else rows,
                              year, months, chs, ows, "ch", ignore_ch=True, provs=provs)
    if gone_ch:
        s_ch = s_ch + gone_ch
    s_ca, t_ca = dim_series(rows, year, months, chs, ows, "ca", ly_rows=ly_rows, provs=provs,
                            pm_rows=pm_rows, cut=cut)
    # 停售渠道的「同比」列填的是减少额而不是百分比：同一列两种单位，
    # 不点明会被当成「同比掉了 32.4%」
    # 本月渠道未录全时不能写「停售」，否则与 03 解读的「暂不判退出」自相矛盾
    _gnt = "本期无数据渠道" if MONTH_PARTIAL else "停售渠道"
    note = f"{_gnt}的「同比」列＝相比去年同期的减少额（万元），在售行为百分比"
    if chs:
        note += f"；渠道筛选不影响本图，已高亮所选 {len(chs)} 个渠道；品类图口径＝所选渠道"
    ca_scope = f"所选 {len(chs)} 个渠道" if chs else "全渠道"
    return (sum_box(s3_summary(s_ch, t_ch, s_ca, t_ca, chs), "渠道与品类解读")
            + '<div class="two-col dists">'
            + dist_card("各渠道销售额分布", s_ch, t_ch,
                        lambda c: ch_color.get(c, "#64748B"), highlight=chs, note=note,
                        scope="全渠道口径")
            + dist_card("各品类销售额分布", s_ca, t_ca,
                        lambda c: cat_color.get(c, "#64748B"), scope=ca_scope)
            + '</div>'
            + ch_prov_matrix(rows, year, months, chs, ows, ly_rows=ly_rows, provs=provs))


def gone_note(van, noun: str) -> str:
    """04 表的脚注：本期无销售、去年同期有的维度值不占表格行，
    但金额必须交代 —— 否则读者把「同比」列相加，会比头部同比少一块。"""
    if not van:
        return ""
    v = sum(x["last"] for x in van)
    if v <= 0:
        return ""
    return (f"另有 {len(van)} 个{noun}本期无销售（去年同期 {fmt_amt(v)}），"
            f"其同比 −{fmt_amt(v)} 已计入头部合计，故本表同比列相加少于头部同比")


def render_p4(rows, year, months, chs, ows, ly_rows=None, provs=None, pm_rows=None, cut=None,
              prov_map=None):
    s_pv, t_pv = dim_series(rows, year, months, chs, ows, "pv", ly_rows=ly_rows, provs=provs,
                            pm_rows=pm_rows, cut=cut)
    s_it, t_it = dim_series(rows, year, months, chs, ows, "it", ly_rows=ly_rows, provs=provs,
                            pm_rows=pm_rows, cut=cut)
    # 大区是省份的上级归并：先给结构，再进 30 行省份表定位
    s_rg, t_rg = dim_series(rows, year, months, chs, ows, "rg", ly_rows=ly_rows, provs=provs,
                            pm_rows=pm_rows, cut=cut)
    s_rg = [r for r in s_rg if r["name"]]
    label = f"{year} 年 · {period_range(months)}"
    rg_html = (region_strip(s_rg, sum(r["s"] for r in s_rg) or t_rg, label, prov_map)
               if s_rg else "")
    ly_src = ly_rows if ly_rows is not None else rows
    van_pv = vanished_series(rows, ly_src, year, months, chs, ows, "pv", provs=provs)
    van_it = vanished_series(rows, ly_src, year, months, chs, ows, "it", provs=provs)
    return (sum_box(s4_summary(s_pv, t_pv, s_it, t_it), "省份与品项解读")
            + rg_html
            + '<div class="two-col">'
            + table_card("各省份销售额", len(s_pv), t_pv, dim_body(s_pv, sub=prov_map),
                         note=gone_note(van_pv, "省份"), name_head="省份 · 大区")
            + table_card("各品项销售额", len(s_it), t_it, dim_body(s_it),
                         note=gone_note(van_it, "品项"))
            + '</div>')


# ---------------------------------------------------------------- 多选面板
def prov_pinyin(name: str) -> str:
    """给省份筛选项做拼音检索用：全拼 + 首字母（如 广东 → guangdong g）。"""
    n = str(name).strip()
    for suf in PROV_SUFFIXES:
        if n.endswith(suf) and len(n) > len(suf):
            n = n[:-len(suf)]
            break
    py = PROV_PINYIN.get(n)
    return f"{py} {py[0]}" if py else ""


def ms_items(items, checked, label_fn=None, note_fn=None, py_fn=None) -> str:
    out = []
    for it in items:
        val = it
        note = note_fn(it) if note_fn else ""
        lbl = label_fn(it) if label_fn else str(val)
        chk = " checked" if val in checked else ""
        py = py_fn(it) if py_fn else ""
        attr = f' data-py="{esc(py)}"' if py else ""
        out.append(f'<label class="ms-item"{attr}><input type="checkbox" value="{esc(val)}"{chk}>'
                   f'<span>{esc(lbl)}</span>'
                   + (f'<span class="n">{note}</span>' if note else "")
                   + '</label>')
    return "".join(out)


def main() -> int:
    # --preview：生成独立预览版（site_v2/ + output/看板_预览.html），
    # 不写云端 dash_data、不更新 site/ 与发布状态，确保现有线上版本零影响。
    global OUT_FILE, SITE_DIR
    preview = "--preview" in sys.argv
    if preview:
        OUT_FILE = ROOT / "output" / "看板_预览.html"
        SITE_DIR = ROOT / "site_v2"
        print("[build] 预览模式：产物写 site_v2/，不写云端、不触碰现有线上版本")

    ds = load_dataset()
    rows = ds["_rows"]
    ly_rows = ds["_ly_rows"]          # 去年同期对齐口径（同期日截断）
    cut = ds.get("_cut") or {}
    targets = ds.get("targets") or {}
    meta = ds["meta"]
    dims = ds["dims"]

    years = sorted({ym[:4] for ym in dims["ym"]})
    year = years[-1]
    months_with_data = sorted({int(ym[5:7]) for ym in dims["ym"] if ym.startswith(year + "-")})
    month = months_with_data[-1] if months_with_data else 1
    months = [month]
    chs: list[str] = []
    ows: list[str] = []
    provs: list[str] = []

    ch_order = sorted(dims["ch"], key=lambda c: -sum(r["s"] for r in rows if r["ch"] == c))
    ch_color = {c: PALETTE[i % len(PALETTE)] for i, c in enumerate(ch_order)}
    cat_order = sorted(dims["cat"], key=lambda c: -sum(r["s"] for r in rows if r["ca"] == c))
    cat_color = {c: PALETTE[i % len(PALETTE)] for i, c in enumerate(cat_order)}

    opts_year = "".join(
        f'<option value="{y}"{" selected" if y == year else ""}>{y} 年</option>' for y in years)

    ms_month = ms_items(
        list(range(1, 13)), months,
        label_fn=lambda m: f"{m}月",
        note_fn=lambda m: "" if m in months_with_data else "无数据")
    ms_ch = ms_items(ch_order, chs)
    _pv_sum = {}
    for _r in rows:
        _pv_sum[_r["pv"]] = _pv_sum.get(_r["pv"], 0.0) + _r["s"]
    prov_order = sorted(_pv_sum, key=prov_sort_key)
    ms_prov = ms_items(prov_order, provs, py_fn=prov_pinyin)
    ms_owner = ms_items(sorted(o for o in dims["owner"] if o not in OWNER_ALIAS), ows)
    prov_map = region_prov_map(rows)

    k = compute_kpi(rows, targets, year, months, chs, ows, ly_rows=ly_rows, provs=provs, cut=cut)
    # 筛了省份时另算一份全国口径，用来把「达成率」换成「占全国比重」
    k_nat = (compute_kpi(rows, targets, year, months, chs, ows, ly_rows=ly_rows, cut=cut)
             if provs else None)
    bands = price_band(rows, ly_rows, year, months, chs, ows, provs=provs)
    owner_rows, owner_total = owner_series(rows, targets, year, months, chs, ows,
                                           ly_rows=ly_rows, provs=provs, cut=cut)
    p1 = render_p1(k, year, months, cut, owners=owner_rows, owner_total=owner_total,
                   prov_note=bool(provs), bands=bands,
                   zero_ch=owner_zero_channel(rows, ly_rows or [], year, months),
                   nat_cur=(k_nat["curM"] if k_nat else 0.0),
                   nat_acc=(k_nat["acc"] if k_nat else 0.0))
    _daily = daily_series(year, cut["ym"]) if cut and cut.get("ym") else None
    p2 = render_p2(rows, year, months, chs, ows, ch_order, ch_color, provs=provs,
                   cut=cut, k=k, targets=targets, daily=_daily)
    p3 = render_p3(rows, year, months, chs, ows, ch_color, cat_color, ly_rows=ly_rows,
                   provs=provs, cut=cut)
    p4 = render_p4(rows, year, months, chs, ows, ly_rows=ly_rows, provs=provs, cut=cut,
                   prov_map=prov_map)
    pm_rows = pm_rows_for(rows, cut or {}, months)
    attr = attr_data(rows, ly_rows, year, months, chs, ows, provs, basis="yoy",
                     pm_rows=pm_rows, cut=cut)
    p5 = (sum_box(attr_summary(attr, months, "yoy"), "增长归因解读")
          + render_p5(attr, year, months, "yoy"))
    headline = headline_html(k, attr, months, "yoy")
    diag = diagnose_html(diagnose(rows, ly_rows, k, attr, cut, year, months, chs, ows, provs))

    sources = meta.get("sources") or []
    src_ok = [s for s in sources if s.get("ok")]
    per = meta.get("per_source") or {}

    _dv = (meta.get("data_ver") or "").strip()
    meta_line = (f'<span class="dot"></span>数据更新 <b>{meta["generated_at"]}</b>'
                 + (f' · 数据版本 <b>d-{_dv}</b>' if _dv else '')
                 + f'<br>数据源 {len(src_ok)} 个 · 明细 <b>{meta["rows_raw"]:,}</b> 行'
                 + ' · 含经营目标')

    big = next((s for s in sources if s.get("key") == "database"), {})
    big_note = ("已同步（2026 年日级明细）" if big.get("ok") else "未同步")

    tips = []
    if len(years) < 2:
        tips.append(f"数据源当前仅含 <b>{'、'.join(years)}</b> 年明细，缺少上一年度基数，"
                    "因此<b>同比、去年同期销售额</b>暂无取值，显示为「—」；补齐去年数据后自动生效。")
    monthly_t = (targets or {}).get("monthly") or {}
    if not monthly_t:
        tips.append("<b>月度目标</b>尚未配置，达成率为空。填写 <b>config/targets.csv</b> 后重新运行脚本即可显示。")
    else:
        tgt_years = sorted({ym[:4] for ym in monthly_t})
        no_tgt = [y for y in years if y not in tgt_years]
        if no_tgt:
            tips.append(f"<b>{'、'.join(no_tgt)} 年</b>未配置销售目标，切换到该年份时达成率显示「—」；"
                        f"目标仅覆盖 {'、'.join(tgt_years)} 年。")
    mo = meta.get("month_owner") or {}
    if len({v for v in mo.values()}) > 1:
        by_year = {}
        for ym, s in mo.items():
            by_year.setdefault(ym[:4], set()).add(s)
        seg = ""
        if all(len(v) == 1 for v in by_year.values()):
            seg = "；".join(
                f"{y} 年数据取自{'社团综合数据库' if sorted(v)[0] == 'database' else '社区团购2025年销售明细'}"
                for y, v in sorted(by_year.items()))
        tips.append("两份源表覆盖年份不同，同一指标跨年份对比时请注意口径差异"
                    + (f"（{seg}）" if seg else "") + "。")

    # 「截止前一天」口径：源表提前录入的未来日期数据必须排除，否则会虚增当月并推后同期对比截止日
    cut_off = meta.get("cutoff") or {}
    if cut_off.get("dropped_rows"):
        tips.append(f"已按「<b>截止前一天</b>」口径剔除源表中 <b>{cut_off.get('date', '')}</b> 之后的记录 "
                    f"<b>{cut_off['dropped_rows']:,}</b> 条（{fmt_money(cut_off.get('dropped_sales') or 0)}），"
                    "多为提前录入的排期 / 预售数据，不计入当月累计、同比与环比。")
    if cut_off.get("lag_days"):
        tips.append(f"源表最新销售数据到 <b>{cut_off.get('max_date')}</b>，"
                    f"距截止日 {cut_off.get('date')} 尚有 <b>{cut_off['lag_days']}</b> 天未入库，"
                    "待下次抓取自动补齐。")

    # 内容指纹复核：源表在我们上次抓取后有编辑，但导出内容一个字都没变 → 极可能是缓存快照
    cwatch = meta.get("content_watch") or {}
    if cwatch.get("suspect"):
        tips.append(f"<b>注意：本次抓取可能未取到源表最新数据</b>：{cwatch.get('reason') or '导出内容与上次完全相同'}。"
                    f"已自动重试 {cwatch.get('attempts', 0)} 次仍未刷新，"
                    "多为钉钉服务端仍在返回旧导出快照（源表改动尚未落盘）。"
                    "本页数据可能缺少最近一两天，稍后重跑即可补齐。")
    if cwatch.get("missing_days"):
        _md_days = cwatch["missing_days"]
        _md_txt = "、".join(f"{d}日" for d in _md_days[:10]) + ("等" if len(_md_days) > 10 else "")
        tips.append(f"源表本月 <b>{_md_txt}</b> 整天没有记录（已复制源表强制重导核对，"
                    "两份独立快照一致，属源表未录入，非抓取问题）。")
    if cwatch.get("verdict") == "refreshed_fresh":
        tips.append(f"本次已自动复制源表并强制重导 <b>{cwatch.get('attempts', 1)}</b> 次，"
                    "确保取到的是最新内容（绕过钉钉导出任务缓存）。")

    notice = ""
    if tips:
        notice = ('<div class="notice"><div class="ico">i</div><div>'
                  '<details><summary>数据完整性说明 · <b>' + str(len(tips))
                  + ' 条提示</b><span class="fh">（点击展开）</span></summary>'
                  '<ul>' + "".join(f"<li>{t}</li>" for t in tips) + '</ul></details></div></div>')

    # 构建版本号：线上页面靠它判断「有没有新数据」，变了就自动重载。
    # 必须按北京时间生成：Actions 运行机是 UTC，裸 datetime.now() 会让版本号
    # 比页面顶部「数据更新」（generated_at，北京时间）早 8 小时——用户看到
    # 「数据更新 16:02」却提示「新版本 09:07」，误以为时间戳错误。
    build_id = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d%H%M%S")

    src_detail = "；".join(
        f"{s.get('name','')}（{per.get(s.get('key'), {}).get('rows', 0):,} 行）" for s in src_ok) or "—"
    # 页脚常显摘要（来源 / 生成时间 / 数据截止 / 版本），完整口径收进 details，
    # 避免 7 行长口径占满一屏底部（用户实测反馈）。
    # 「数据截至」必须写真实最新数据日，不能用截止日：源表常缺最后一天，
    # 写成截止日会让人以为那一天已入库（2026-11 实测缺 11-27 整天）
    _cut_date = cut_off.get("date") or ""
    _max_date = cut_off.get("max_date") or ""
    _shown_date = _max_date or _cut_date
    _gap_txt = ""
    if _max_date and _cut_date and _max_date != _cut_date:
        # 只写「缺 11-28」会漏掉更早的空洞（实测数据停在 11-26，缺 27、28 两天），
        # 读者据此判断源表是否漏录，必须把天数算出来
        try:
            _d0 = datetime.strptime(_max_date, "%Y-%m-%d").date()
            _d1 = datetime.strptime(_cut_date, "%Y-%m-%d").date()
            _miss_n = (_d1 - _d0).days
        except Exception:
            _miss_n = 1
        if _miss_n <= 1:
            _gap_txt = f"（截止日 {_cut_date}，源表缺 {_cut_date[5:]}）"
        else:
            _from = (_d0 + timedelta(days=1)).strftime("%m-%d")
            _gap_txt = f"（截止日 {_cut_date}，源表缺 {_from} 至 {_cut_date[5:]} 共 {_miss_n} 天）"
    # 可比口径的「本期」比 KPI 本期少一截（停售渠道本期仍有零星销售），
    # 数字放在页脚交代，卡片里只写剔除了几个渠道
    _exk = (k_nat or k).get("ex") or {}
    _exk_ch = _exk.get("channels") or CLOSED_CH
    _ex_join = '、'.join(_exk_ch)
    _ex_kept = _exk.get("kept") or []
    _ex_kept_txt = ('；本年才停售的' + '、'.join(_ex_kept) + '仍计入可比') if _ex_kept else ''
    _ex_num = ""
    if _exk.get("acc") is not None and _exk.get("accLast") is not None:
        _ex_num = (f"，剔除后本期 {fmt_wan(_exk['acc'])}、"
                   f"去年同期 {fmt_wan(_exk['accLast'])}")

    foot_head = (
        f'<b>数据来源</b>　{src_detail}'
        f'　·　生成时间 {meta["generated_at"]}'
        + (f'　·　<b>数据截至</b> {_shown_date}{_gap_txt}' if _shown_date else "")
        + f'　·　页面版本 {build_id}'
    )
    foot = (
        '<details class="foot-more"><summary>数据口径与来源说明'
        '<span class="fh">（点击展开）</span></summary><div class="foot-bd">'
        f'<b>数据规模</b>　原始明细 {meta["rows_raw"]:,} 行　→　聚合 {meta["rows_agg"]:,} 条　·　'
        f'销售额合计 {fmt_money(meta["total_sales"])}<br>'
        + (f'<b>数据截至</b>　{_shown_date}（最新实际数据日；截止日 {_cut_date or "—"}，'
           f'之后记录不计入）　·　'
           f'剔除源表中该日之后的记录 {cut_off["dropped_rows"]:,} 条 / '
           f'{fmt_money(cut_off.get("dropped_sales") or 0)}<br>'
           if _shown_date else "")
        + '<b>口径说明</b>　销售额＝所选月份合计（支持多选或全年）；年度累计＝1 月至所选最晚月份；'
        '同比＝对比去年同期<b>同期日口径</b>（最新数据截至 '
        + (f'{cut.get("ym","")} 的 {cut.get("day")} 日，去年同月只取 1–{cut.get("day")} 日' if cut else '（无日级明细时按整月）')
        + '；去年该月缺日级明细时按天数等比折算）；环比＝对比上一期（所选区间整体前移等长月份，'
        + (f'最新月只到 {cut.get("day")} 日，上月同样只取 1–{cut.get("prevDay", cut.get("day"))} 日' if cut else '按自然月')
        + '），渠道 / 品类 / 省份 / 品项各表的同比环比同一口径；'
        # 2026-12-22：可比口径只剔除「今年以前就已停售」的渠道；本年才停售的（京东拼拼、知花知果）
        # 去年同期仍在正常经营，保留在可比口径里，下滑照实体现。名单用实算结果。
        # 停售渠道是按数据自动识别的（含年中停掉的），这里必须用实算结果。
        '达成率＝实际 ÷ 目标；可比口径＝剔除今年以前已停售渠道（'
        + _ex_join + _ex_kept_txt + '）' + _ex_num + '。'
        '增长归因（05 板块）沿用同一同比/环比口径，把省份与品项的增减额双向拆解，'
        '同一行内的增减项相加即等于该行合计增减。<br>'
        '<b>文字总结</b>　各板块顶部的「本期摘要 / 解读」由脚本按当前数据与筛选条件实时生成，'
        '数据更新后自动重算，不含人工填写内容。<br>'
        f'<b>数据源</b>　社团综合数据库 {big_note}'
        '</div></details>'
    )
    foot = foot_head + '<br>' + foot

    month_data: dict[str, list[int]] = {}
    for ym in dims["ym"]:
        month_data.setdefault(ym[:4], []).append(int(ym[5:7]))
    for v in month_data.values():
        v.sort()

    cut_json = {k: v for k, v in (cut or {}).items() if not k.startswith("_")}
    cut_json["prevCuts"] = {
        ym: {kk: vv for kk, vv in blk.items() if not kk.startswith("_")}
        for ym, blk in (cut.get("prevCuts") or {}).items()}

    # 筛选项清单：页面加载时用它就地校正多选面板。源表增删省份/渠道后，
    # 不重新发布页面也能跟着变（2026-11-26 踩过：省份「闪购特渠」已并入全国，页面还留着）。
    rg_members = {}
    for pv, rg in prov_map.items():
        rg_members.setdefault(rg, []).append(pv)
    for rg in rg_members:
        rg_members[rg].sort(key=prov_sort_key)

    ui_json = {
        "prov": list(prov_order),
        "provPy": {p: prov_pinyin(p) for p in prov_order},
        "ch": list(ch_order),
        "owner": sorted(o for o in dims["owner"] if o not in OWNER_ALIAS),
        "rg": rg_members,
        "provRg": prov_map,
    }

    data_payload = {"dims": dims, "rows": ds["rows"], "targets": targets, "meta": meta,
                    "cut": cut_json, "closed": CLOSED_CH, "closedYear": CLOSED_CH_YEAR, "ui": ui_json,
                    "daily": _daily}

    html = TPL_FILE.read_text(encoding="utf-8")

    # 左上角 Logo：assets/logo_zj.png（透明底）内联成 data URI，
    # 保证「单文件交付」——本地看板、线上 site/index.html 都不依赖外部图片。
    try:
        _logo = (ROOT / "assets" / "logo_zj.png").read_bytes()
        logo_uri = "data:image/png;base64," + base64.b64encode(_logo).decode()
    except Exception as e:
        print(f"[build] Logo 读取失败，顶栏留空：{type(e).__name__}: {e}")
        logo_uri = ""

    # PDF 页眉的第二行：源表最新到哪天、什么时候生成的、多少行明细。
    # 打印稿脱离开会语境被单独传阅，这几个数必须自己带在身上。
    _md = (meta.get("cutoff") or {}).get("max_date") or (meta.get("cutoff") or {}).get("date") or "—"
    print_meta = (f'数据截止 <b>{_md}</b> · 更新于 {meta["generated_at"]}'
                  f' · 明细 {meta["rows_raw"]:,} 行')

    html = (html
            .replace("__LOGO_ZJ__", logo_uri)
            .replace("__META_LINE__", meta_line)
            .replace("__PRINT_META__", print_meta)
            .replace("__OPTS_YEAR__", opts_year)
            # 手机端折叠摘要的静态兜底：JS 起来后由 syncFsum 用同一套 stateText 覆盖，
            # 但首屏不能空着（否则折叠条只有「筛选」两个字，不知道在看什么口径）
            .replace("__FSUM__", f"{year} 年 · {month}月 · 全渠道 · 全部省份 · 全部责任人")
            .replace("__MS_MONTH_TEXT__", f"{month}月")
            .replace("__MS_MONTH__", ms_month)
            .replace("__MS_CH__", ms_ch)
            .replace("__MS_PROV__", ms_prov)
            .replace("__MS_OWNER__", ms_owner)
            .replace("__MONTH_DATA__", json.dumps(month_data, ensure_ascii=False))
            .replace("__P1__", p1)
            .replace("__P2__", p2)
            # 首屏静态口径提示与 JS 运行时同口径（默认单月）：此前静态写「上一期」、
            # JS 改成「上月」，用户首屏与筛选后会看到两句话。cut.day 为数据截止日。
            .replace("__P3_TIP__",
                     (f"同比＝对比去年同月，环比＝对比上月，均按同期日（1–{cut['day']} 日）对齐"
                      if cut.get("day") else "同比＝对比去年同月，环比＝对比上月，均按同期日对齐"))
            .replace("__P3__", p3)
            .replace("__P4__", p4)
            .replace("__P5__", p5)
            .replace("__HEADLINE__", headline)
            .replace("__DIAG__", diag)
            .replace("__NOTICE__", notice)
            .replace("__DATA_JSON__", json.dumps(
                data_payload, ensure_ascii=False, separators=(",", ":")))
            .replace("__FOOT__", foot)
            .replace("__BUILD_ID__", build_id)
            .replace("__PREVIEW__", "true" if preview else "false"))

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(html, encoding="utf-8")

    # 发布目录：index.html（线上入口）+ version.txt（构建版本）+ tpl_hash.txt（模板指纹）
    # tpl_hash.txt 用来判断「页面结构是否变更」：线上与本地指纹一致 ⇒ 只更新了数据，无需发布。
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    (SITE_DIR / "index.html").write_text(html, encoding="utf-8")
    (SITE_DIR / "version.txt").write_text(build_id, encoding="utf-8")
    import hashlib
    (SITE_DIR / "tpl_hash.txt").write_text(
        hashlib.sha256(TPL_FILE.read_bytes()).hexdigest()[:16], encoding="utf-8")

    # —— 纯静态：无云端写入 ——
    # 2026-12-02 起停用云数据库（资源点用尽，且数据量与更新频率根本不需要它）：
    # 数据集整份内联在 index.html 里，线上要更新就必须重新发布 site/。
    # 代价是每次更新多一次发布（约 20 秒），换来零外部依赖、断网可看、首屏无 4 秒等待。
    if not preview:
        pending = ROOT / "logs" / "publish_pending.json"
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(json.dumps({"site_version": build_id,
                                       "built_at": datetime.now().isoformat(timespec="seconds"),
                                       "need_publish": True,
                                       "published": False},
                                      ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[build] {OUT_FILE}  ({OUT_FILE.stat().st_size/1024:.0f} KB)  默认口径 {year}-{month:02d}")
    print(f"[build] {SITE_DIR / 'index.html'}  版本 {build_id}")

    if preview:
        print("[build] 预览版已生成：site_v2/index.html（未写云端、未触发发布）")
        return 0

    # 纯静态模式下没有「免发布」路径：数据在 HTML 里，不发布就永远是旧数据。
    print(f"[build] 【必须发布】数据已内联进 site/index.html，发布 site/ 后线上才是 {build_id}")
    print("[build] 发布参数固定：site / index.html / 社区团购销售看板 / community-sales-dashboard / static")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
