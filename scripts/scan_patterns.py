#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态扫描鸿蒙工程中常见的内存泄漏/常驻内存高风险写法。

规则来自 data/leak_patterns.json：
  - kind=pair：同一文件内出现 register 模式却没有 cleanup 模式 → 报告（行号）
  - kind=occurrence：出现即列出，提示人工复核
这是启发式检查，用于找排查入口，不替代运行时验证。
"""
import argparse
import json
import os
import re
import sys

SKIP_DIRS = {".git", "node_modules", "oh_modules", "build", ".hvigor", "dist",
             ".idea", ".vscode", "coverage", ".preview", "intermediates"}
MAX_FILE_BYTES = 3 * 1024 * 1024


def load_rules(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    rules = []
    for r in data.get("rules", []):
        r = dict(r)
        r["_reg"] = re.compile(r["register"], re.MULTILINE)
        r["_clean"] = re.compile(r["cleanup"], re.MULTILINE) if r.get("cleanup") else None
        rules.append(r)
    return rules


def walk_files(roots, exts):
    for root in roots:
        if os.path.isfile(root):
            yield root
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                ext = os.path.splitext(fn)[1].lower().lstrip(".")
                if ext in exts:
                    yield os.path.join(dirpath, fn)


def line_of(text, pos):
    return text.count("\n", 0, pos) + 1


def scan_file(path, text, rules):
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    findings = []
    for r in rules:
        if ext not in r.get("extensions", []):
            continue
        regs = list(r["_reg"].finditer(text))
        if not regs:
            continue
        if r["kind"] == "pair":
            if r["_clean"] and r["_clean"].search(text):
                continue
            hits = [{"line": line_of(text, m.start()), "text": m.group(0).strip()} for m in regs[:5]]
        else:
            hits = [{"line": line_of(text, m.start()), "text": m.group(0).strip()} for m in regs[:5]]
        findings.append({
            "rule": r["id"], "title": r["title"], "severity": r["severity"],
            "advice": r["advice"], "count": len(regs), "hits": hits,
            "file": path,
        })
    return findings


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="鸿蒙内存泄漏高风险代码模式静态扫描")
    ap.add_argument("paths", nargs="*", default=["."], help="工程/源码目录（默认当前目录）")
    ap.add_argument("--data", default=os.path.join(here, "..", "data", "leak_patterns.json"),
                    help="规则文件路径")
    ap.add_argument("--out", "-o", help="Markdown 报告输出路径")
    ap.add_argument("--json", dest="json_out", help="JSON 结果输出路径")
    ap.add_argument("--min-severity", choices=["low", "medium", "high"], default="low")
    ap.add_argument("--include-tests", action="store_true", help="不跳过 test/tests 目录")
    args = ap.parse_args()

    rules = load_rules(os.path.abspath(args.data))
    order = {"high": 3, "medium": 2, "low": 1}
    min_sev = order[args.min_severity]
    rules = [r for r in rules if order.get(r.get("severity", "low"), 1) >= min_sev]
    exts = set()
    for r in rules:
        exts.update(r.get("extensions", []))

    files, findings, skipped = [], [], 0
    for path in walk_files(args.paths, exts):
        if not args.include_tests:
            parts = os.path.normpath(path).split(os.sep)
            if any(p in ("test", "tests", "ohosTest") for p in parts):
                continue
        try:
            if os.path.getsize(path) > MAX_FILE_BYTES:
                skipped += 1
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            skipped += 1
            continue
        files.append(path)
        findings.extend(scan_file(path, text, rules))

    # 按严重度、规则聚合
    findings.sort(key=lambda x: (-order.get(x["severity"], 1), x["rule"], x["file"]))
    by_rule = {}
    for f in findings:
        d = by_rule.setdefault(f["rule"], {"title": f["title"], "severity": f["severity"],
                                          "advice": f["advice"], "hits": []})
        d["hits"].append(f)

    L = []
    L.append("# 鸿蒙内存高风险代码扫描")
    L.append("")
    L.append(f"- 扫描文件：{len(files)} 个（跳过 {skipped} 个）")
    L.append(f"- 命中规则：{len(by_rule)} 类，命中文件/规则组合：{len(findings)} 条")
    L.append("- 规则是**静态启发式**，只用于定位排查入口；是否真泄漏必须运行时验证（堆快照/趋势/ASan）。")
    L.append("")
    if not findings:
        L.append("未命中规则。")
    for rid, d in by_rule.items():
        L.append(f"## [{d['severity'].upper()}] {d['title']}（{rid}）")
        L.append("")
        L.append(f"建议：{d['advice']}")
        L.append("")
        L.append("| 文件 | 行 | 命中次数 | 示例 |")
        L.append("|---|---:|---:|---|")
        total = 0
        for x in d["hits"]:
            total += x["count"]
            lines = ", ".join(str(h["line"]) for h in x["hits"])
            sample = x["hits"][0]["text"].replace("|", "\\|")
            L.append(f"| {x['file']} | {lines} | {x['count']} | `{sample}` |")
        L.append("")
    md = "\n".join(L)
    print(md)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"files_scanned": len(files), "skipped": skipped,
                       "findings": findings}, f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
