#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""内存泄漏趋势观察（hidumper 周期采样）。

在固定时间间隔采集 hidumper --mem <pid>，输出总量与各分类的时间序列，
并对“单调增长”的指标给出疑似泄漏提示。

使用方式：
  1. 先启动应用并进入目标页面；
  2. 运行本工具（例如 10 次采样、每 5 秒一次）；
  3. 在采样期间反复执行同一场景（如进出页面 20 次）；
  4. 查看 report.md 的趋势判定；确诊需配合堆快照/Native Allocation/ASan。

注意：
  - 进程在采样期间重启 → 本次数据作废（工具会标注）；
  - 首次进入页面、按需加载、文件页缓存会造成上升，需结合分类与场景判断；
  - 每次判泄漏建议同时跑两份：泄漏路径循环 N 次 + 静置对照，排除正常分配。
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime

from collect_mem import (Hdc, resolve_serial, resolve_pid, parse_hidumper_mem,
                         parse_proc_kv, fmt_kb)


def median(xs):
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return 0.0
    if n % 2:
        return s[n // 2]
    return (s[n // 2 - 1] + s[n // 2]) / 2.0


def analyze_series(times, totals, cat_series, threshold_kb=2048.0):
    """对总量和各分类序列做单调增长判定。

    times: [str], totals: [float], cat_series: {cat: [float]}
    """
    n = len(totals)
    result = {"n": n, "threshold_kb": threshold_kb, "suspects": [], "metrics": {}}
    if n < 2:
        result["verdict"] = "样本不足，无法判定"
        return result

    def metrics(values):
        k = min(3, max(1, n // 3))
        first = sum(values[:k]) / k
        last = sum(values[-k:]) / k
        delta = last - first
        noise = max(256.0, abs(first) * 0.005)
        nondec = sum(1 for i in range(1, n) if values[i] - values[i - 1] >= -noise)
        mono = nondec / max(1, n - 1)
        # 简单线性斜率（kB/样本）
        xs = list(range(n))
        mx = sum(xs) / n
        my = sum(values) / n
        den = sum((x - mx) ** 2 for x in xs)
        slope = sum((xs[i] - mx) * (values[i] - my) for i in range(n)) / den if den else 0.0
        return {
            "first_mean": first, "last_mean": last, "delta_kb": delta,
            "slope_kb_per_sample": slope, "monotonic_ratio": mono,
            "suspicious": bool(n >= 4 and delta >= threshold_kb and mono >= 0.6),
        }

    result["total"] = metrics(totals)
    if result["total"]["suspicious"]:
        result["suspects"].append({"name": "PSS 总量", **result["total"]})
    for cat, vals in cat_series.items():
        if len(vals) != n:
            continue
        m = metrics(vals)
        result["metrics"][cat] = m
        if m["suspicious"]:
            result["suspects"].append({"name": cat, **m})

    if result["suspects"]:
        names = "、".join(s["name"] for s in result["suspects"])
        result["verdict"] = f"疑似增长/泄漏：{names}（需结合场景与对象级证据确认）"
    else:
        result["verdict"] = "未观察到明显单调增长（不能排除泄漏：可能需要更长循环或对象级分析）"
    return result


def render_md(meta, times, totals, cat_series, analysis, note=""):
    n = len(totals)
    if not times:
        times = ["-"]
    cats = sorted(cat_series.keys(), key=lambda c: cat_series[c][-1], reverse=True)
    # 展示：全部类别（若 <=10）否则总量前 8 + 疑似类别
    show = cats if len(cats) <= 10 else cats[:8]
    for s in analysis.get("suspects", []):
        if s["name"] in cat_series and s["name"] not in show:
            show.append(s["name"])
    L = []
    L.append(f"# 内存趋势观察：{meta.get('bundle') or meta.get('pid')}")
    L.append("")
    L.append(f"- 目标：PID {meta.get('pid')}，包名 {meta.get('bundle') or '未提供'}，设备 {meta.get('serial')}")
    L.append(f"- 时间：{times[0]} ～ {times[-1]}；采样 {n} 次，间隔约 {meta.get('interval')} 秒")
    if meta.get("scenario"):
        L.append(f"- 场景说明：{meta['scenario']}")
    L.append("")
    L.append("## 1. 采样序列")
    L.append("")
    L.append("| " + " | ".join(["#", "时间", "PSS 总量"] + show) + " |")
    L.append("|---:|---|---:|" + "---:|" * len(show))
    for i in range(n):
        row = [str(i + 1), times[i], fmt_kb(totals[i])]
        row += [fmt_kb(cat_series[c][i]) for c in show]
        L.append("| " + " | ".join(row) + " |")
    L.append("")
    L.append("## 2. 趋势判定")
    L.append("")
    if note:
        L.append(f"> {note}")
        L.append("")
    t = analysis.get("total")
    if t:
        L.append(f"- **PSS 总量**：{fmt_kb(t['first_mean'])} → {fmt_kb(t['last_mean'])}，"
                 f"变化 {fmt_kb(t['delta_kb'])}，单调度 {t['monotonic_ratio'] * 100:.0f}%，"
                 f"斜率 {t['slope_kb_per_sample']:,.0f} kB/样本 "
                 f"→ {'疑似增长' if t['suspicious'] else '未触发阈值'}")
    if analysis.get("metrics"):
        L.append("")
        L.append("| 分类 | 起始均值 | 结束均值 | 变化 | 单调度 | 斜率(kB/样本) | 疑似 |")
        L.append("|---|---:|---:|---:|---:|---:|---|")
        for c, m in sorted(analysis["metrics"].items(), key=lambda kv: kv[1]["delta_kb"], reverse=True)[:15]:
            L.append(f"| {c} | {fmt_kb(m['first_mean'])} | {fmt_kb(m['last_mean'])} | {fmt_kb(m['delta_kb'])} | "
                     f"{m['monotonic_ratio'] * 100:.0f}% | {m['slope_kb_per_sample']:,.0f} | "
                     f"{'是' if m['suspicious'] else '-'} |")
    L.append("")
    L.append(f"**结论**：{analysis.get('verdict')}")
    L.append("")
    L.append("判读提示：")
    L.append("- 阈值默认：变化 ≥ 2048 kB 且至少 60% 相邻样本不下降，才标疑似；可用 --threshold-kb 调整。")
    L.append("- 文件页缓存、首次按需加载、应用正常缓存会造成上升，不等于泄漏。")
    L.append("- 疑似 ArkTS 增长：抓堆快照对比（`analyze_heap.py`）；疑似 native 增长：开 ASan/LSan 或看 Native Allocation；"
             "疑似 GL/Graph/GPU 增长：查大图/纹理/PixelMap/Web 释放；疑似 DMA/ashmem：用 `--show-dmabuf` / `--show-ashmem` 对照。")
    L.append("- 进程一旦重启，本次序列不能用于泄漏判断。")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="hidumper 内存周期采样与泄漏趋势判定")
    ap.add_argument("--bundle", "-b", help="应用包名")
    ap.add_argument("--pid", "-p", type=int, help="进程 PID")
    ap.add_argument("--serial", "-s", help="hdc 目标序列号")
    ap.add_argument("--hdc", help="hdc 路径")
    ap.add_argument("--samples", "-n", type=int, default=10, help="采样次数（默认 10）")
    ap.add_argument("--interval", "-i", type=float, default=5.0, help="采样间隔秒（默认 5）")
    ap.add_argument("--threshold-kb", type=float, default=2048.0, help="判定疑似增长的最小变化量（默认 2048 kB）")
    ap.add_argument("--scenario", help="场景说明，写入报告")
    ap.add_argument("--out", "-o", help="输出目录（默认 leakwatch-<bundle|pid>-<时间>）")
    ap.add_argument("--timeout", type=int, default=30, help="单条 hdc 超时秒数")
    args = ap.parse_args()

    if not (args.bundle or args.pid):
        ap.error("需要 --bundle 或 --pid")
    if args.samples < 2:
        ap.error("--samples 至少为 2")

    import shutil
    hdc_path = args.hdc or shutil.which("hdc")
    if not hdc_path:
        print("[错误] 找不到 hdc", file=sys.stderr)
        return 2
    hdc = Hdc(hdc_path, None, args.timeout)
    try:
        serial = resolve_serial(hdc, args.serial)
        hdc.serial = serial
        pid, candidates, pid_note = (args.pid, [args.pid], "") if args.pid else resolve_pid(hdc, args.bundle)
    except RuntimeError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = os.path.abspath(args.out or f"leakwatch-{args.bundle or ('pid' + str(pid))}-{stamp}")
    os.makedirs(outdir, exist_ok=True)

    meta = {
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "bundle": args.bundle, "pid": pid, "serial": serial,
        "interval": args.interval, "samples": args.samples,
        "scenario": args.scenario or "",
    }
    times, totals = [], []
    cat_series = {}
    note = pid_note or ""
    broken = False
    all_labels = []

    for i in range(args.samples):
        if i > 0:
            time.sleep(args.interval)
        ts = datetime.now().strftime("%H:%M:%S")
        rc, out, err = hdc.shell(["hidumper", "--mem", str(pid)], timeout=args.timeout)
        rows = parse_hidumper_mem(out) if rc == 0 else []
        main = [r for r in rows if not r["is_sub"]]
        if not main:
            note = (f"第 {i + 1} 次采样失败或进程已退出/重启（rc={rc}，{(err or out).strip()[:120]}），"
                    "序列在此截断，本次结果不能用于泄漏判定。")
            broken = True
            break
        total = sum(r["pss"] for r in main)
        cats = {}
        for r in main:
            cats[r["label"]] = cats.get(r["label"], 0.0) + r["pss"]
        if not all_labels:
            all_labels = list(cats.keys())
        times.append(ts)
        totals.append(total)
        for c in set(all_labels) | set(cats.keys()):
            cat_series.setdefault(c, [])
            if len(cat_series[c]) < len(times) - 1:
                cat_series[c] += [0.0] * (len(times) - 1 - len(cat_series[c]))
            cat_series[c].append(cats.get(c, 0.0))
        print(f"[{i + 1}/{args.samples}] {ts}  PSS={fmt_kb(total)}  分类={len(main)}", file=sys.stderr)

    if broken:
        meta["broken"] = True
    analysis = analyze_series(times, totals, cat_series, args.threshold_kb)
    md = render_md(meta, times, totals, cat_series, analysis, note)
    with open(os.path.join(outdir, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(outdir, "data.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "times": times, "totals": totals,
                   "categories": cat_series, "analysis": analysis, "note": note},
                  f, ensure_ascii=False, indent=2)
    # CSV
    cats = list(cat_series.keys())
    with open(os.path.join(outdir, "samples.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["sample", "time", "total_pss_kb"] + cats)
        for i in range(len(times)):
            w.writerow([i + 1, times[i], round(totals[i], 1)] +
                       [round(cat_series[c][i], 1) for c in cats])

    print(md)
    print(f"\n输出目录：{outdir}")
    print(f"报告：{os.path.join(outdir, 'report.md')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
