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
import math
import sys
from datetime import datetime


def fmt_kb(v):
    try:
        v = float(v)
    except Exception:
        return "-"
    if abs(v) >= 1024 * 1024:
        return f"{v / 1024 / 1024:,.1f} GB"
    if abs(v) >= 1024:
        return f"{v / 1024:,.1f} MB"
    return f"{v:,.0f} kB"


def signed_kb(v):
    v = float(v)
    sign = "+" if v > 0 else ("-" if v < 0 else "")
    return sign + fmt_kb(abs(v))


def md_escape(s):
    return str(s).replace("|", "\\|")


METRICS = (("PSS", "total_pss_kb"), ("RSS", "total_rss_kb"),
           ("USS", "total_uss_kb"), ("SwapPSS", "swap_pss_kb"))


def number(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


def load(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if not isinstance(d, dict) or not isinstance(d.get("summary"), dict):
        raise RuntimeError(f"{path} 不是 collect_mem.py 产出的 mem.json")
    s = d['summary']
    if not isinstance(d.get('meta', {}), dict):
        raise ValueError(f'{path} meta 格式错误')
    if s.get('capture_status', 'COMPLETE') not in ('COMPLETE', 'PARTIAL'):
        raise ValueError(f"{path} 采集无效：{s['capture_status']}")
    for key in ('status', 'rollup', 'metric_sources'):
        if key in s and not isinstance(s[key], dict):
            raise ValueError(f"{path} summary.{key} 格式错误")
    for _, key in METRICS:
        s[key] = number(s.get(key))
    for key in ('hidumper_categories', 'smaps_groups'):
        rows = d.get(key) or []
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            raise ValueError(f"{path} {key} 格式错误")
        # 不可解析的行不能被误认为映射已释放。该表整体降级。
        if any(number(r.get('pss')) is None or not isinstance(r.get('label' if key == 'hidumper_categories' else 'category'), str)
               or not isinstance(r.get('name', ''), str) for r in rows):
            rows = []
        d[key] = rows
    if 'capture_status' not in s and 'metric_sources' not in s:
        # v1.2 在未取得明细或 rollup 时将缺失的 USS/SwapPSS 写成 0。
        if not d['smaps_groups'] and not s.get('rollup') and s['total_uss_kb'] == 0:
            s['total_uss_kb'] = None
        if 'SwapPss' not in s.get('rollup', {}) and s['swap_pss_kb'] == 0:
            s['swap_pss_kb'] = None
        if not d['hidumper_categories'] and not d['smaps_groups'] and not s.get('rollup') \
                and not any(s[k] for _, k in METRICS):
            raise ValueError(f"{path} 旧版快照无有效采集数据")
    if not any(s[k] is not None for _, k in METRICS) and not (cat_map(d) or group_map(d)):
        raise ValueError(f"{path} 无有效内存数据")
    return d


def metric_source(s, key):
    if key == 'VmHWM':
        return '/proc/status'
    if 'metric_sources' in s:
        return s['metric_sources'].get(key)
    # 兼容旧快照：source 是明细来源，rollup 存在时总量可能来自其他口径。
    fields = {'total_pss_kb': ('Pss',), 'total_rss_kb': ('Rss',),
              'total_uss_kb': ('Private_Clean', 'Private_Dirty'), 'swap_pss_kb': ('SwapPss',)}
    if any(s.get('rollup', {}).get(f) for f in fields[key]) or (key == 'swap_pss_kb' and 'SwapPss' in s.get('rollup', {})):
        return 'smaps_rollup'
    if s.get('source') == '无（smaps 不可用）' and key in ('total_pss_kb', 'total_rss_kb'):
        return 'hidumper --mem'
    return s.get('source') or '旧版未标注'


def change(delta, pct):
    if delta is None:
        return '不可比'
    return signed_kb(delta) + (f'（{pct:+.1f}%）' if pct is not None else '（零基线，不计算比例）')


def cat_map(d):
    m = {}
    for r in d.get("hidumper_categories", []):
        if r.get("is_sub"):
            continue
        if r.get('label'):
            m[r["label"]] = m.get(r["label"], 0.0) + float(r['pss'])
    return m


def group_map(d):
    m = {}
    for g in d.get("smaps_groups", []):
        k = (g.get("category", ""), g.get("name", ""))
        m[k] = m.get(k, 0.0) + float(g['pss'])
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
    if 'PARTIAL' in (bsum.get('capture_status'), asum.get('capture_status')):
        warnings.append('存在 PARTIAL 快照，仅比较双方均可用且同口径的数据')
    if 'metric_sources' not in bsum or 'metric_sources' not in asum:
        warnings.append('存在旧版快照，指标来源按历史规则推断，需人工核实')
    L.append("")

    # 总量
    L.append("## 1. 总量变化")
    L.append("")
    L.append("| 指标 | 修复前 | 修复后 | 变化 |")
    L.append("|---|---:|---:|---:|")
    total_rows = []
    for name, key in METRICS + (("VmHWM（峰值 RSS）", "VmHWM"),):
        x, y = [number(s.get('status', {}).get(key) if key == 'VmHWM' else s.get(key))
                for s in (bsum, asum)]
        if x is None and y is None and key != 'total_pss_kb':
            continue
        src, dst = metric_source(bsum, key), metric_source(asum, key)
        d = None
        if x is None or y is None:
            warnings.append(f'{name} 数据缺失，不计算变化')
        elif not src or src != dst:
            warnings.append(f'{name} 来源不同或未知（{src} → {dst}），不计算变化')
        else:
            d = y - x
        pct = d / x * 100 if d is not None and x else None
        L.append(f"| {name} | {fmt_kb(x)} | {fmt_kb(y)} | {change(d, pct)} |")
        total_rows.append({"metric": name, "before_kb": x, "after_kb": y, "delta_kb": d, "pct": pct,
                           'before_source': src, 'after_source': dst})
    L.append("")

    # 分类
    bc, ac = cat_map(b), cat_map(a)
    cats = []
    if not bc or not ac or bc.keys() != ac.keys():
        warnings.append('官方分类缺失，仅比较共同分类')
    for k in sorted(bc.keys() & ac.keys()):
        x, y = bc[k], ac[k]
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
            pct = (c["delta"] / c["before"] * 100.0) if c["before"] else None
            L.append(f"| {md_escape(c['label'])} | {fmt_kb(c['before'])} | {fmt_kb(c['after'])} | "
                     f"{change(c['delta'], pct)} |")
    else:
        L.append("无可比的非零分类数据。")
    L.append("")

    # 明细
    bg, ag = group_map(b), group_map(a)
    detail = []
    comparable = bool(bg and ag and bsum.get('source') and bsum.get('source') == asum.get('source'))
    if not comparable:
        warnings.append('映射明细缺失或来源不一致，跳过明细对比')
    for k in sorted(set(bg) | set(ag)) if comparable else ():
        x, y = bg.get(k, 0.0), ag.get(k, 0.0)
        d = y - x
        if abs(d) < args.min_delta_kb:
            continue
        detail.append({"category": k[0], "name": k[1], "before": x, "after": y, "delta": d})
    grow = sorted([x for x in detail if x["delta"] > 0], key=lambda x: x["delta"], reverse=True)
    shrink = sorted([x for x in detail if x["delta"] < 0], key=lambda x: x["delta"])

    L.append("## 3. 映射级明细变化（按 PSS）")
    L.append("")
    if not comparable:
        L.append('明细不可比，未生成排行榜。')
    for title, rows in (("3.1 增长", grow), ("3.2 下降", shrink)) if comparable else ():
        L.append(f"### {title} Top {min(args.top, len(rows))}")
        L.append("")
        L.append("| # | 类别 | 名称/路径 | 修复前 | 修复后 | 变化 |")
        L.append("|---:|---|---|---:|---:|---:|")
        for i, d in enumerate(rows[:args.top], 1):
            L.append(f"| {i} | {md_escape(d['category'])} | {md_escape(d['name'])} | {fmt_kb(d['before'])} | "
                     f"{fmt_kb(d['after'])} | {signed_kb(d['delta'])} |")
        if not rows:
            L.append("| - | - | 无符合阈值的项目 | - | - | - |")
        L.append("")
    L.append("")
    L.append("> 对比有效性：两次采样应在同设备、同版本、同场景条件下进行；若 PID/来源/采样时长不同，结论仅作参考。")
    L.append("")

    if warnings:
        L[5:5] = ['', '> 注意：' + '；'.join(warnings)]
    md = "\n".join(L)
    print(md)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"before": args.before, "after": args.after,
                       "warnings": warnings, "totals": total_rows, "detail_comparable": comparable,
                       "categories": cats, "detail_growth": grow, "detail_shrink": shrink},
                      f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
