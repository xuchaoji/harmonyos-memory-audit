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
import math
import os
import re
import sys
import time
from datetime import datetime

from collect_mem import Hdc, resolve_serial, resolve_pid, parse_hidumper_mem, fmt_kb


def process_start(hdc, pid):
    """读取 /proc/<pid>/stat 的第 22 列；comm 可能含空格或右括号。"""
    rc, out, _ = hdc.shell(f"cat /proc/{pid}/stat")
    if rc or not out.startswith(f"{pid} ("):
        return None
    fields = out.rpartition(")")[2].split()
    if len(fields) > 19 and fields[19].isdigit():
        return int(fields[19])
    return None


def check_identity(hdc, pid, bundle, meta):
    start = process_start(hdc, pid)
    if "start_ticks" not in meta:
        meta["start_ticks"] = start
    if meta["start_ticks"] is not None:
        if start != meta["start_ticks"]:
            raise RuntimeError("进程启动时间变化或无法复核，可能已退出、重启或 PID 被复用")
        return
    if not bundle:
        raise RuntimeError("无法读取进程启动时间，请提供 --bundle 以便复核 PID")
    _, candidates, _ = resolve_pid(hdc, bundle)
    if pid not in candidates:
        raise RuntimeError(f"包名对应的 PID 已变化：{pid} → {candidates}")


def slope(xs, values):
    if len(xs) != len(values) or len(xs) < 2 or any(a >= b for a, b in zip(xs, xs[1:])):
        return None
    mx, my = sum(xs) / len(xs), sum(values) / len(values)
    return sum((x - mx) * (y - my) for x, y in zip(xs, values)) / sum((x - mx) ** 2 for x in xs)


def analyze_series(times, totals, cat_series, threshold_kb=2048.0, *, elapsed_seconds=None,
                   warmup=0, min_slope_kb_s=0, recovery_ratio=0.8, plateau_kb=256):
    """预热样本保留在原始数据中，斜率和增长判定仅使用预热后的样本。"""
    n = len(totals) - warmup
    elapsed = elapsed_seconds if elapsed_seconds is not None else times
    seconds = elapsed[warmup:] if all(isinstance(x, (float, int)) for x in elapsed) else []
    result = {"n": len(totals), "effective_n": n, "warmup": warmup, "threshold_kb": threshold_kb,
              "min_slope_kb_s": min_slope_kb_s, "recovery_ratio": recovery_ratio,
              "plateau_kb": plateau_kb, "suspects": [], "metrics": {}}
    if n < 4:
        result["status"] = "INSUFFICIENT_DATA"
        result["verdict"] = "预热后有效样本不足，至少需要 4 次有效采样才能判定趋势"
        if n < 2:
            return result

    def metrics(raw):
        values = raw[warmup:]
        k = min(3, max(1, n // 3))
        first = sum(values[:k]) / k
        last = sum(values[-k:]) / k
        delta = last - first
        noise = max(256.0, abs(first) * 0.005)
        nondec = sum(1 for i in range(1, n) if values[i] - values[i - 1] >= -noise)
        mono = nondec / max(1, n - 1)
        rate = slope(seconds, values)
        per_sample = slope(range(n), values)
        # 首个有效点为峰值增量的基线，避免短促峰值被起始窗口均值掩盖。
        peak = max(values)
        rise = peak - values[0]
        recovered = min(1.0, (peak - values[-1]) / rise) if rise > 0 else None
        tail = values[-max(3, n // 3):]
        flat = max(tail) - min(tail) <= plateau_kb
        phase = "NO_CLEAR_GROWTH"
        if n < 4:
            phase = "INSUFFICIENT_DATA"
        elif rise >= threshold_kb and recovered >= recovery_ratio:
            phase = "RECOVERABLE"
        elif flat and values[-1] - values[0] >= threshold_kb:
            phase = "PLATEAU"
        elif flat and warmup and values[-1] - raw[0] >= threshold_kb:
            phase = "WARMUP"
        elif (delta >= threshold_kb and mono >= 0.6 and per_sample > 0 and
              (rate >= min_slope_kb_s if rate is not None else min_slope_kb_s == 0)):
            phase = "GROWING"
        return {
            "first_mean": first, "last_mean": last, "delta_kb": delta,
            "slope_kb_per_sample": per_sample, "slope_kb_per_second": rate, "monotonic_ratio": mono,
            "peak_kb": peak, "recovery_ratio": recovered, "phase": phase, "suspicious": phase == "GROWING",
        }

    result["total"] = metrics(totals)
    if result["total"]["suspicious"]:
        result["suspects"].append({"name": "PSS 总量", **result["total"]})
    for cat, vals in cat_series.items():
        if len(vals) != len(totals):
            continue
        m = metrics(vals)
        result["metrics"][cat] = m
        if m["suspicious"]:
            result["suspects"].append({"name": cat, **m})

    if n < 4:
        return result
    if result["suspects"]:
        result["status"] = "SUSPECTED_GROWTH"
        names = "、".join(s["name"] for s in result["suspects"])
        result["verdict"] = f"疑似持续增长：{names}（不能仅据此判定泄漏）"
    else:
        result["status"] = "NO_CLEAR_GROWTH"
        result["verdict"] = "未观察到明显单调增长（不能排除泄漏：可能需要更长循环或对象级分析）"
    return result


def describe(m):
    rate = m["slope_kb_per_second"]
    recovery = m["recovery_ratio"]
    return (m['phase'] + '，斜率 ' + (f'{rate:,.2f} kB/s' if rate is not None else '-') +
            '，回落率 ' + (f'{recovery:.1%}' if recovery is not None else '-'))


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
    if meta.get("start_ticks") is None and meta.get("bundle"):
        L.append("- 进程启动时间不可读，仅按包名复核 PID，无法排除同 PID 复用。")
    L.append("- 仅对可解析的采样，将未列出的分类按 0 计；整次采样失败则截断。")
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
        L.append(f"- 排除开头 {analysis['warmup']} 次预热，有效样本 {analysis['effective_n']} 次。")
        L.append(f"- 末段振幅 ≤ {analysis['plateau_kb']:g} kB 视为平稳；回落率 = (峰值−末值)/(峰值−首值)，上限 100%。")
        L.append(f"- 回落阈值 {analysis['recovery_ratio']:.0%}；最低增长斜率 {analysis['min_slope_kb_s']:g} kB/s（单调时钟）。")
        L.append(f"- **PSS 总量**：{fmt_kb(t['first_mean'])} → {fmt_kb(t['last_mean'])}，"
                 f"变化 {fmt_kb(t['delta_kb'])}，单调度 {t['monotonic_ratio'] * 100:.0f}%，"
                 f"斜率 {t['slope_kb_per_sample']:,.0f} kB/样本 "
                 f"→ {describe(t)}")
    if analysis.get("metrics"):
        L.append("")
        L.append("| 分类 | 起始均值 | 结束均值 | 变化 | 单调度 | 斜率(kB/样本) | 趋势 |")
        L.append("|---|---:|---:|---:|---:|---:|---|")
        for c, m in sorted(analysis["metrics"].items(), key=lambda kv: kv[1]["delta_kb"], reverse=True)[:15]:
            L.append(f"| {c} | {fmt_kb(m['first_mean'])} | {fmt_kb(m['last_mean'])} | {fmt_kb(m['delta_kb'])} | "
                     f"{m['monotonic_ratio'] * 100:.0f}% | {m['slope_kb_per_sample']:,.0f} | "
                     f"{describe(m)} |")
    L.append("")
    L.append(f"**结论**：{analysis.get('verdict')}")
    L.append("")
    L.append("判读提示：")
    L.append(f"- 至少 4 次采样，变化 ≥ {analysis['threshold_kb']:g} kB 且至少 60% 相邻样本在容差内不下降，才标疑似。")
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
    ap.add_argument("--warmup", type=int, default=0, help="从总样本中排除的开头预热次数")
    ap.add_argument("--min-slope-kb-s", type=float, default=0, help="增长最低斜率 kB/s（默认 0）")
    ap.add_argument("--plateau-kb", type=float, default=256, help="末段平台期振幅上限 kB（默认 256）")
    ap.add_argument("--recovery-ratio", type=float, default=0.8, help="峰值增量回落比例阈值（默认 0.8）")
    ap.add_argument("--scenario", help="场景说明，写入报告")
    ap.add_argument("--out", "-o", help="输出目录（默认 leakwatch-<bundle|pid>-<时间>）")
    ap.add_argument("--timeout", type=int, default=30, help="单条 hdc 超时秒数")
    args = ap.parse_args()

    if not (args.bundle or args.pid):
        ap.error("需要 --bundle 或 --pid")
    if args.bundle is not None and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*", args.bundle):
        ap.error("--bundle 包名无效")
    if args.pid is not None and args.pid <= 0:
        ap.error("--pid 必须为正整数")
    if args.timeout <= 0:
        ap.error("--timeout 必须为正整数")
    if not math.isfinite(args.interval) or args.interval < 0:
        ap.error("--interval 必须为非负有限数")
    if not math.isfinite(args.threshold_kb) or args.threshold_kb <= 0:
        ap.error("--threshold-kb 必须为正有限数")
    if args.samples < 2:
        ap.error("--samples 至少为 2")
    if not 0 <= args.warmup < args.samples:
        ap.error("--warmup 必须非负且小于总采样数")
    if not 0 < args.recovery_ratio <= 1:
        ap.error("--recovery-ratio 必须在 (0, 1] 范围内")
    if not all(math.isfinite(x) and x >= 0 for x in (args.plateau_kb, args.min_slope_kb_s)):
        ap.error("平台期和斜率阈值必须为非负有限数")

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
    times, totals, ticks = [], [], []
    cat_series = {}
    note = pid_note or ""
    broken = False

    for i in range(args.samples):
        try:
            if i > 0:
                time.sleep(args.interval)
            if args.bundle and not args.pid and i and meta.get("start_ticks") is not None:
                _, candidates, _ = resolve_pid(hdc, args.bundle)
                if pid not in candidates:
                    raise RuntimeError(f"包名对应的 PID 已变化：{pid} → {candidates}")
            check_identity(hdc, pid, args.bundle, meta)
            ts = datetime.now().strftime("%H:%M:%S")
            tick = time.monotonic()
            rc, out, err = hdc.shell(["hidumper", "--mem", str(pid)], timeout=args.timeout)
            rows = parse_hidumper_mem(out) if rc == 0 else []
            main = [r for r in rows if not r["is_sub"]]
            if not main:
                raise RuntimeError(f"无有效分类（rc={rc}，{(err or out).strip()[:120]}）")
            check_identity(hdc, pid, args.bundle, meta)
        except (RuntimeError, OSError, KeyboardInterrupt) as exc:
            reason = "用户中断" if isinstance(exc, KeyboardInterrupt) else str(exc)
            note = f"第 {i + 1} 次采样失败：{reason}。序列在此截断，本次结果不能用于泄漏判定。"
            broken = True
            break
        total = sum(r["pss"] for r in main)
        cats = {}
        for r in main:
            cats[r["label"]] = cats.get(r["label"], 0.0) + r["pss"]
        for c in cats:
            if c not in cat_series:
                cat_series[c] = [0.0] * len(times)
        for c, series in cat_series.items():
            series.append(cats.get(c, 0.0))
        times.append(ts)
        ticks.append(tick)
        totals.append(total)
        print(f"[{i + 1}/{args.samples}] {ts}  PSS={fmt_kb(total)}  分类={len(main)}", file=sys.stderr)

    meta["broken"] = broken
    elapsed = [x - ticks[0] for x in ticks]
    if broken:
        analysis = {"status": "INVALID_SEQUENCE", "verdict": "采样中断，序列无效，无法判定",
                    "n": len(totals), "threshold_kb": args.threshold_kb, "suspects": [], "metrics": {}}
    else:
        analysis = analyze_series(times, totals, cat_series, args.threshold_kb, elapsed_seconds=elapsed,
                                  warmup=args.warmup, recovery_ratio=args.recovery_ratio,
                                  min_slope_kb_s=args.min_slope_kb_s, plateau_kb=args.plateau_kb)
    md = render_md(meta, times, totals, cat_series, analysis, note)
    with open(os.path.join(outdir, "report.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(outdir, "data.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "times": times, "elapsed_seconds": elapsed, "totals": totals,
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
    return 2 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
