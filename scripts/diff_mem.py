#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对比两份 collect_mem.py 产出的 mem.json（修复前/后、版本 A/B）。

用法：
  diff_mem.py before/mem.json after/mem.json --out diff.md --top 20
  diff_mem.py before/mem.json after/mem.json --json diff.json

输出：
  - 总量变化（PSS/RSS/USS/SwapPSS/VmHWM）
  - hidumper 官方分类变化
  - 映射级明细增长/下降排行（按 PSS）
  - 条件一致性提醒（包名/设备/PID/采样时间）
"""
import argparse
import json
import sys
from datetime import datetime


def fmt_kb(v):
    try:
        v = float(v or 0)
    except Exception:
        return "-"
    if abs(v) >= 1024 * 1024:
        return f"{v / 1024 / 1024:,.1f} GB"
    if abs(v) >= 1024:
        return f"{v / 1024:,.1f} MB"
    return f"{v:,.0f} kB"


def signed_kb(v):
    v = float(v or 0)
    sign = "+" if v > 0 else ("-" if v < 0 else "")
    return sign + fmt_kb(abs(v))


def md_escape(s):
    return str(s).replace("|", "\\|")


def load(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if "summary" not in d or "hidumper_categories" not in d:
        raise RuntimeError(f"{path} 不是 collect_mem.py 产出的 mem.json")
    return d


def cat_map(d):
    m = {}
    for r in d.get("hidumper_categories", []):
        if r.get("is_sub"):
            continue
        m[r["label"]] = m.get(r["label"], 0.0) + r.get("pss", 0.0)
    return m


def group_map(d):
    m = {}
    for g in d.get("smaps_groups", []):
        k = (g.get("category", ""), g.get("name", ""))
        m[k] = m.get(k, 0.0) + g.get("pss", 0.0)
    return m


def main():
    ap = argparse.ArgumentParser(description="对比两份内存报告 mem.json")
    ap.add_argument("before")
    ap.add_argument("after")
    ap.add_argument("--out", "-o", help="Markdown 输出文件")
    ap.add_argument("--json", dest="json_out", help="JSON 输出文件")
    ap.add_argument("--top", type=int, default=20, help="明细变化输出条数（默认 20）")
    ap.add_argument("--min-delta-kb", type=float, default=16, help="忽略小于该变化的分组（默认 16 kB）")
    args = ap.parse_args()

    try:
        b = load(args.before)
        a = load(args.after)
    except Exception as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2

    bsum, asum = b.get("summary", {}), a.get("summary", {})
    bmeta, ameta = b.get("meta", {}), a.get("meta", {})

    L = []
    L.append("# 内存占用对比（修复前 → 修复后）")
    L.append("")
    L.append(f"- 基线：{bmeta.get('created_at', '未知')}，PID {bmeta.get('pid', '?')}，包名 {bmeta.get('bundle', '未提供')}，设备 {bmeta.get('serial', '未知')}")
    L.append(f"- 对比：{ameta.get('created_at', '未知')}，PID {ameta.get('pid', '?')}，包名 {ameta.get('bundle', '未提供')}，设备 {ameta.get('serial', '未知')}")
    L.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    warnings = []
    if bmeta.get("bundle") and ameta.get("bundle") and bmeta.get("bundle") != ameta.get("bundle"):
        warnings.append("两次包名不同")
    if bmeta.get("serial") and ameta.get("serial") and bmeta.get("serial") != ameta.get("serial"):
        warnings.append("两次设备不同")
    if bmeta.get("pid") and ameta.get("pid") and bmeta.get("pid") != ameta.get("pid"):
        warnings.append("PID 不同（可能重启/重装；确认采样条件一致）")
    if b.get("summary", {}).get("source") != a.get("summary", {}).get("source"):
        warnings.append(f"明细来源不同（{bsum.get('source')} → {asum.get('source')}）")
    if warnings:
        L.append("")
        L.append("> 注意：" + "；".join(warnings))
    L.append("")

    # 总量
    L.append("## 1. 总量变化")
    L.append("")
    L.append("| 指标 | 修复前 | 修复后 | 变化 |")
    L.append("|---|---:|---:|---:|")
    items = [
        ("PSS", bsum.get("total_pss_kb"), asum.get("total_pss_kb")),
        ("RSS", bsum.get("total_rss_kb"), asum.get("total_rss_kb")),
        ("USS", bsum.get("total_uss_kb"), asum.get("total_uss_kb")),
        ("SwapPSS", bsum.get("swap_pss_kb"), asum.get("swap_pss_kb")),
        ("VmHWM（峰值 RSS）", (bsum.get("status") or {}).get("VmHWM"), (asum.get("status") or {}).get("VmHWM")),
    ]
    total_rows = []
    for name, x, y in items:
        if x is None and y is None:
            continue
        x = float(x or 0)
        y = float(y or 0)
        d = y - x
        pct = (d / x * 100.0) if x else 0.0
        L.append(f"| {name} | {fmt_kb(x)} | {fmt_kb(y)} | {signed_kb(d)}（{pct:+.1f}%） |")
        total_rows.append({"metric": name, "before_kb": x, "after_kb": y, "delta_kb": d, "pct": pct})
    L.append("")

    # 分类
    bc, ac = cat_map(b), cat_map(a)
    cats = []
    for k in set(bc) | set(ac):
        x, y = bc.get(k, 0.0), ac.get(k, 0.0)
        if x == 0 and y == 0:
            continue
        cats.append({"label": k, "before": x, "after": y, "delta": y - x})
    cats.sort(key=lambda c: c["delta"], reverse=True)
    L.append("## 2. 官方分类变化（hidumper --mem）")
    L.append("")
    if cats:
        L.append("| 类别 | 修复前 | 修复后 | 变化 |")
        L.append("|---|---:|---:|---:|")
        for c in cats:
            pct = (c["delta"] / c["before"] * 100.0) if c["before"] else 0.0
            L.append(f"| {md_escape(c['label'])} | {fmt_kb(c['before'])} | {fmt_kb(c['after'])} | "
                     f"{signed_kb(c['delta'])}（{pct:+.1f}%） |")
    else:
        L.append("无分类数据。")
    L.append("")

    # 明细
    bg, ag = group_map(b), group_map(a)
    detail = []
    for k in set(bg) | set(ag):
        x, y = bg.get(k, 0.0), ag.get(k, 0.0)
        d = y - x
        if abs(d) < args.min_delta_kb:
            continue
        detail.append({"category": k[0], "name": k[1], "before": x, "after": y, "delta": d})
    grow = sorted([x for x in detail if x["delta"] > 0], key=lambda x: x["delta"], reverse=True)
    shrink = sorted([x for x in detail if x["delta"] < 0], key=lambda x: x["delta"])

    L.append("## 3. 映射级明细变化（按 PSS）")
    L.append("")
    L.append(f"### 3.1 增长 Top {min(args.top, len(grow))}")
    L.append("")
    L.append("| # | 类别 | 名称/路径 | 修复前 | 修复后 | 变化 |")
    L.append("|---:|---|---|---:|---:|---:|")
    for i, d in enumerate(grow[:args.top], 1):
        L.append(f"| {i} | {md_escape(d['category'])} | {md_escape(d['name'])} | {fmt_kb(d['before'])} | "
                 f"{fmt_kb(d['after'])} | {signed_kb(d['delta'])} |")
    if not grow:
        L.append("| - | - | 无增长项（或小于 --min-delta-kb） | - | - | - |")
    L.append("")
    L.append(f"### 3.2 下降 Top {min(args.top, len(shrink))}")
    L.append("")
    L.append("| # | 类别 | 名称/路径 | 修复前 | 修复后 | 变化 |")
    L.append("|---:|---|---|---:|---:|---:|")
    for i, d in enumerate(shrink[:args.top], 1):
        L.append(f"| {i} | {md_escape(d['category'])} | {md_escape(d['name'])} | {fmt_kb(d['before'])} | "
                 f"{fmt_kb(d['after'])} | {signed_kb(d['delta'])} |")
    if not shrink:
        L.append("| - | - | 无下降项（或小于 --min-delta-kb） | - | - | - |")
    L.append("")
    L.append("> 对比有效性：两次采样应在同设备、同版本、同场景条件下进行；若 PID/来源/采样时长不同，结论仅作参考。")
    L.append("")

    md = "\n".join(L)
    print(md)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"before": args.before, "after": args.after,
                       "warnings": warnings, "totals": total_rows,
                       "categories": cats, "detail_growth": grow, "detail_shrink": shrink},
                      f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
