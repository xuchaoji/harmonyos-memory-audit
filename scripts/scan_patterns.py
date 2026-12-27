#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态扫描鸿蒙工程中常见的内存泄漏/常驻内存高风险写法。

规则来自 data/leak_patterns.json：
  - kind=pair：按作用域、资源句柄或事件与回调寻找清理语句
  - kind=occurrence：出现即列出，提示人工复核
这是启发式检查，用于找排查入口，不替代运行时验证。
"""
import argparse
from bisect import bisect_right
from collections import Counter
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


_TOKEN = re.compile(r'''//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`''')
_NAME = r'[\w$]+(?:(?:\??\.|->|::)[\w$]+)*'
_RECEIVER = re.compile(r'(' + _NAME + r')\??\s*$')
_ASSIGN = re.compile(r'(' + _NAME + r')(?:\s*:\s*[\w.<>\[\]| ]+)?\s*=\s*(?:await\s+)?(?:[\w$.]+\??\.)?$')


def mask_source(text):
    # 保持字符偏移和换行；事件名保留索引，避免把不同字符串配在一起。
    strings = {}

    def blank(match):
        value = match[0]
        masked = re.sub(r'[^\n]', ' ', value)
        if not value.startswith('/'):
            strings[match.start()] = value[1:-1]
            return '§' + masked[1:]
        return masked

    return _TOKEN.sub(blank, text), strings


def scopes(code):
    # 字段可跨生命周期方法清理；局部变量保守限定在同一块。
    positions, owners, blocks = [-1], [-1], [-1]
    stack = []
    for match in re.finditer(r'[{}]', code):
        pos = match.start()
        if match[0] == '{':
            header = code[max(0, pos - 256):pos]
            owner = pos if re.search(r'\b(?:class|struct)\s+\w+[^;{}]*$', header) else owners[-1]
            stack.append((pos, owner))
        elif stack:
            stack.pop()
        positions.append(pos)
        owners.append(stack[-1][1] if stack else -1)
        blocks.append(stack[-1][0] if stack else -1)
    return positions, owners, blocks


def arguments(code, start, strings):
    # start 指向左括号之后；忽略闭包、对象字面量、嵌套调用中的逗号。
    depth, result = 0, []
    for token in re.finditer(r'[(){}\[\],]', code[start:start + 16384]):
        char = token[0]
        if char in '({[':
            depth += 1
        elif char in ')}]' and depth:
            depth -= 1
        elif not depth and char in ',)':
            result.append(token.start())
            if char == ')':
                break
    else:
        return []
    args, prev = [], 0
    for end in result:
        raw = code[start + prev:start + end]
        value = raw.strip()
        if value == '§':
            value = '§' + strings.get(start + prev + raw.index('§'), '')
        args.append(value.replace('?.', '.'))
        prev = end + 1
    return args


def pair_key(rule, match, registering, code, strings, scope):
    mode = rule.get('pair_by')
    positions, owners, blocks = scope
    index = bisect_right(positions, match.start()) - 1
    prefix = code[max(0, match.start() - 256):match.start()]
    needs_args = mode in ('listener', 'emitter', 'native') or (mode == 'timer' and not registering)
    args = arguments(code, match.end(), strings) if needs_args else []
    receiver = _RECEIVER.search(prefix)
    target = receiver[1].replace('?.', '.') if receiver else ''
    if 'receiver' in match.groupdict():
        target = match['receiver']
    detail = ()
    if mode in ('timer', 'resource'):
        if registering:
            assignment = _ASSIGN.search(prefix)
            target = assignment[1] if assignment else ''
        elif mode == 'timer':
            target = args[0] if args else ''
        if mode == 'timer':
            detail = ('Interval' if 'Interval' in match[0] else 'Timeout',)
    elif mode in ('listener', 'emitter'):
        if len(args) < 2 or not re.fullmatch(_NAME, args[1]):
            return None
        event = args[0]
        if mode == 'emitter':
            target = 'emitter'
            event = re.sub(r'\.eventId$', '', event)
        detail = (event, args[1])
    elif mode == 'native':
        arg_index = -1 if registering else rule.get('cleanup_arg', 1)
        target = args[arg_index].lstrip('& ').strip() if len(args) > arg_index and args else ''
    elif not mode:  # 兼容外部旧规则，至少限定在同一个类中。
        return owners[index], ()
    if not target or not re.fullmatch(_NAME, target):
        return None
    # this 字段及长期发布者的实例回调允许在同类其他方法中释放。
    is_field = target.startswith(('this.', 'this->'))
    if mode in ('listener', 'emitter') and detail[1].startswith('this.'):
        is_field = True
    return owners[index], target, detail, () if is_field else blocks[index]


def unpaired(rule, regs, code, strings, scope):
    if not rule['_clean']:
        return regs
    cleanups = Counter(pair_key(rule, m, False, code, strings, scope)
                       for m in rule['_clean'].finditer(code))
    remaining = []
    for match in regs:
        key = pair_key(rule, match, True, code, strings, scope)
        if key is not None and cleanups[key]:
            cleanups[key] -= 1
        else:
            remaining.append(match)
    return remaining


def scan_file(path, text, rules):
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    findings = []
    code, strings = mask_source(text)
    scope = None
    newlines = [i for i, ch in enumerate(code) if ch == '\n']
    for r in rules:
        if ext not in r.get("extensions", []):
            continue
        regs = list(r["_reg"].finditer(code))
        if not regs:
            continue
        if r["kind"] == "pair":
            if scope is None:
                scope = scopes(code)
            regs = unpaired(r, regs, code, strings, scope)
            if not regs:
                continue
        hits = [{"line": bisect_right(newlines, m.start()) + 1,
                 "text": ' '.join(m[0].split())} for m in regs[:5]]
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
    L.append("- 按类/块、资源句柄或事件与回调配对；不追踪别名、跨文件、模板插值和实际控制流。条件清理、事件批量注销等请人工复核。")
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
