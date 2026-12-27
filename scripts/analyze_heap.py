#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分析 ArkTS 堆快照（.heapsnapshot / .rawheap）。

用法：
  analyze_heap.py snapshot.heapsnapshot [--low-memory]
  analyze_heap.py before.heapsnapshot after.heapsnapshot      # 自动对比增长
  analyze_heap.py snapshot.rawheap                             # 需 rawheap_translator
  analyze_heap.py --diff before.heapsnapshot after.heapsnapshot -o diff.md --json diff.json

输出：
  - 按 (节点类型, 构造器/名称) 聚合的对象数量与自身大小（self size）排行
  - 对比模式：各类型增长量排行，用于定位泄漏对象
  - --json 保存结构化结果，便于脚本/回归比较

说明：
  - 只读取标准 V8 heapsnapshot 格式（鸿蒙 ArkTS 堆快照兼容该格式）。
  - self size 是对象自身大小；retained size/引用链需用 DevEco Profiler 或
    devecocli（mem-analyzer jsleak）查看。本工具的聚合用于快速回答
    “哪些对象类型占了多少、对比前后谁涨了”。
  - 采样前先触发 GC（hidumper --mem-jsheap <pid> --gc），避免把未回收垃圾当泄漏。
"""
import argparse
from contextlib import nullcontext
import json
import math
import os
import shutil
import subprocess
import sys
from datetime import datetime

BIG_SPECIAL_TYPES = ("string", "number", "bigint", "symbol")


def fmt_kb(v):
    v = float(v or 0)
    if abs(v) >= 1024 * 1024:
        return f"{v / 1024 / 1024:,.1f} GB"
    if abs(v) >= 1024:
        return f"{v / 1024:,.1f} MB"
    return f"{v:,.0f} kB"


def md_escape(s):
    return str(s).replace("|", "\\|").replace("\n", " ")


def translate_rawheap(rawheap, translator=None, out=None):
    tool = translator or os.environ.get("RAWHEAP_TRANSLATOR") or shutil.which("rawheap_translator")
    if not tool:
        # 设备内工具路径提示（仅提示，不尝试通过 hdc 执行）
        raise RuntimeError(
            "输入是 .rawheap：需要 rawheap_translator 转成 .heapsnapshot。\n"
            "  来源：SDK 的 sdk/default/openharmony/toolchains/rawheap_translator，"
            "或设备内 /bin/rawheap_translator。\n"
            "  用法：rawheap_translator input.rawheap output.heapsnapshot\n"
            "  可通过 --rawheap-translator 指定，或设置环境变量 RAWHEAP_TRANSLATOR。"
        )
    out = out or (os.path.splitext(rawheap)[0] + ".heapsnapshot")
    p = subprocess.run([tool, rawheap, out], capture_output=True, text=True)
    if p.returncode != 0 or not os.path.exists(out):
        raise RuntimeError(
            f"rawheap_translator 失败（rc={p.returncode}）：{(p.stderr or p.stdout).strip()[:500]}")
    return out


def load_snapshot(path, rawheap_translator=None, *, db=None, side=0):
    if path.endswith(".rawheap"):
        path = translate_rawheap(path, rawheap_translator)
    if not os.path.isfile(path):
        raise RuntimeError(f"文件不存在：{path}")
    if db is not None:
        return stream_module().load(db, path, side, BIG_SPECIAL_TYPES)
    size = os.path.getsize(path)
    if size > 400 * 1024 * 1024:
        print(f"[警告] 快照 {size / 1024 / 1024:.0f} MB，建议使用 --low-memory。", file=sys.stderr)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"不是合法的 heapsnapshot JSON：{path}\n"
            f"  JSON 解析失败：{e.msg}（位置 {e.pos}）。\n"
            "  如果这是 rawheap/二进制文件：重命名为 .rawheap 后用 rawheap_translator 转换，"
            "或直接传给本脚本（需 rawheap_translator 可用）。"
        )
    if "snapshot" not in data or "nodes" not in data:
        raise RuntimeError("不是标准 heapsnapshot 格式：缺少 snapshot/nodes 字段")
    meta = data["snapshot"].get("meta", {})
    node_fields = meta.get("node_fields")
    node_types = (meta.get("node_types") or [[]])[0]
    if not node_fields or not node_types:
        raise RuntimeError("heapsnapshot 缺少 meta.node_fields / node_types")
    nf = len(node_fields)
    nodes = data["nodes"]
    strings = data.get("strings", [])
    idx_type = node_fields.index("type") if "type" in node_fields else 0
    idx_name = node_fields.index("name") if "name" in node_fields else 1
    idx_self = node_fields.index("self_size") if "self_size" in node_fields else None
    if idx_self is None:
        raise RuntimeError("heapsnapshot 缺少 self_size 字段")

    agg = {}
    total_self = 0
    total_nodes = 0
    by_type = {}
    for i in range(0, len(nodes) - nf + 1, nf):
        try:
            t_idx = nodes[i + idx_type]
            t = node_types[t_idx] if 0 <= t_idx < len(node_types) else "unknown"
            name_idx = nodes[i + idx_name]
            name = strings[name_idx] if 0 <= name_idx < len(strings) else "?"
            self_size = nodes[i + idx_self] or 0
        except Exception:
            continue
        total_nodes += 1
        total_self += self_size
        if t in BIG_SPECIAL_TYPES:
            key = (t, f"<{t}>")
        else:
            key = (t, str(name)[:120])
        a = agg.setdefault(key, {"type": t, "name": key[1], "count": 0, "self_size": 0})
        a["count"] += 1
        a["self_size"] += self_size
        bt = by_type.setdefault(t, {"count": 0, "self_size": 0})
        bt["count"] += 1
        bt["self_size"] += self_size
    rows = sorted(agg.values(), key=lambda x: x["self_size"], reverse=True)
    types = sorted(by_type.items(), key=lambda kv: kv[1]["self_size"], reverse=True)
    return {
        "file": os.path.abspath(path),
        "file_bytes": size,
        "node_count": total_nodes,
        "total_self_bytes": total_self,
        "rows": rows,
        "by_type": [{"type": k, "count": v["count"], "self_size": v["self_size"]} for k, v in types],
    }


def render_single(snap, top, min_kb):
    total = snap["total_self_bytes"] or 1
    L = []
    L.append("# ArkTS 堆快照对象占用")
    L.append("")
    size_kb = snap["file_bytes"] / 1024
    L.append(f"- 文件：`{snap['file']}`（{fmt_kb(size_kb)}）")
    L.append(f"- 节点数：{snap['node_count']:,}；全部节点 self size 合计：{fmt_kb(total / 1024)}")
    L.append(f"- 分析时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    L.append("")
    L.append("## 1. 按节点类型")
    L.append("")
    L.append("| 类型 | 节点数 | 自身大小 | 占比 |")
    L.append("|---|---:|---:|---:|")
    for t in snap["by_type"]:
        L.append(f"| {md_escape(t['type'])} | {t['count']:,} | {fmt_kb(t['self_size'] / 1024)} | "
                 f"{100.0 * t['self_size'] / total:.1f}% |")
    L.append("")
    L.append(f"## 2. 对象类型 Top {top}（按自身大小）")
    L.append("")
    L.append("| # | 类型 | 构造器 / 名称 | 数量 | 自身大小 | 占比 |")
    L.append("|---:|---|---|---:|---:|---:|")
    shown = 0
    for i, r in enumerate(snap["rows"][:top], 1):
        if r["self_size"] / 1024 < min_kb and shown >= top:
            break
        if shown >= top:
            break
        L.append(f"| {i} | {md_escape(r['type'])} | {md_escape(r['name'])} | {r['count']:,} | "
                 f"{fmt_kb(r['self_size'] / 1024)} | {100.0 * r['self_size'] / total:.1f}% |")
        shown += 1
    L.append("")
    L.append(f"*共 {len(snap['rows'])} 个分组；可用 --json 输出全量。*")
    L.append("")
    L.append("> 这是对象**自身大小**聚合；对象的 retained size 与引用链请用 DevEco Profiler / "
             "`devecocli profiler mem-analyzer jsleak <snapshot> --format json`。")
    L.append("")
    return "\n".join(L)


def memory_changes(base, new, min_delta_kb):
    a = {(r["type"], r["name"]): r for r in base["rows"]}
    b = {(r["type"], r["name"]): r for r in new["rows"]}
    keys = set(a) | set(b)
    diff = []
    for k in keys:
        ra, rb = a.get(k), b.get(k)
        da = (rb["self_size"] if rb else 0) - (ra["self_size"] if ra else 0)
        dc = (rb["count"] if rb else 0) - (ra["count"] if ra else 0)
        if abs(da) / 1024 < min_delta_kb:
            continue
        diff.append({
            "type": k[0], "name": k[1],
            "count_before": ra["count"] if ra else 0,
            "count_after": rb["count"] if rb else 0,
            "count_delta": dc,
            "size_before": ra["self_size"] if ra else 0,
            "size_after": rb["self_size"] if rb else 0,
            "size_delta": da,
        })
    grow = sorted((d for d in diff if d['size_delta'] > 0), key=lambda d: (-d['size_delta'], d['type'], d['name']))
    shrink = sorted((d for d in diff if d['size_delta'] < 0), key=lambda d: (d['size_delta'], d['type'], d['name']))
    return grow, shrink


def render_diff(base, new, top, min_delta_kb, db=None):
    if base["file"] == new["file"]:
        raise RuntimeError("diff 需要两个不同的快照文件")
    if db is None:
        grow, shrink = memory_changes(base, new, min_delta_kb)
    else:
        grow, shrink = stream_module().changes(db, min_delta_kb)

    total_delta = new["total_self_bytes"] - base["total_self_bytes"]
    L = []
    L.append("# ArkTS 堆快照对比（增长排行）")
    L.append("")
    L.append(f"- 基线：`{base['file']}`，节点 {base['node_count']:,}，self 合计 {fmt_kb(base['total_self_bytes'] / 1024)}")
    L.append(f"- 对比：`{new['file']}`，节点 {new['node_count']:,}，self 合计 {fmt_kb(new['total_self_bytes'] / 1024)}")
    L.append(f"- 差值：节点 {new['node_count'] - base['node_count']:+,}，self 合计 {fmt_kb(total_delta / 1024)}")
    L.append(f"- 分析时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    L.append("")
    L.append(f"## 1. 增长最多的对象类型（前后对象数只增不减且持续增长时更值得怀疑）")
    L.append("")
    L.append("| # | 类型 | 构造器 / 名称 | 数量变化 | 大小变化 | 变化后大小 |")
    L.append("|---:|---|---|---:|---:|---:|")
    for i, d in enumerate(grow[:top], 1):
        L.append(f"| {i} | {md_escape(d['type'])} | {md_escape(d['name'])} | "
                 f"{d['count_before']:,} → {d['count_after']:,}（{d['count_delta']:+,}） | "
                 f"{fmt_kb(d['size_delta'] / 1024)} | {fmt_kb(d['size_after'] / 1024)} |")
    if not grow:
        L.append("| - | - | 未发现增长项（可降低 --min-delta-kb） | - | - | - |")
    L.append("")
    L.append("## 2. 减少最多的对象类型")
    L.append("")
    L.append("| # | 类型 | 构造器 / 名称 | 数量变化 | 大小变化 |")
    L.append("|---:|---|---|---:|---:|")
    for i, d in enumerate(shrink[:min(top, 15)], 1):
        L.append(f"| {i} | {md_escape(d['type'])} | {md_escape(d['name'])} | "
                 f"{d['count_delta']:+,} | {fmt_kb(d['size_delta'] / 1024)} |")
    if not shrink:
        L.append("| - | - | 无 | - | - |")
    L.append("")
    L.append("## 3. 判读")
    L.append("")
    L.append("- 只在“操作场景后、已触发 GC”的快照中持续增长的构造器，才是泄漏嫌疑对象。")
    L.append("- 字符串/数组/Context/闭包增长常来自页面/监听/定时器未清理、全局缓存无上限。")
    L.append("- 用 DevEco Profiler 或 `devecocli profiler mem-analyzer jsleak` 查看这些对象的引用链（Retainers），确认是谁持有。")
    L.append("")
    return "\n".join(L), {"growth": grow, "shrink": shrink, "total_delta": total_delta}


def stream_module():
    # sqlite3 is not required for the original in-memory mode.
    if __package__:
        from . import heap_stream
    else:
        import heap_stream
    return heap_stream


def run(args, db):
    base = load_snapshot(args.snapshots[0], args.rawheap_translator, db=db)
    if len(args.snapshots) == 2:
        new = load_snapshot(args.snapshots[1], args.rawheap_translator, db=db, side=1)
        md, payload = render_diff(base, new, args.top, args.min_delta_kb, db)
        for key, snap in [('base', base), ('new', new)]:
            payload[key] = {k: snap[k] for k in ('file', 'node_count', 'total_self_bytes')}
        mode = 'diff'
    else:
        md, payload, mode = render_single(base, args.top, args.min_kb), base, 'single'

    def dump(data, out):
        if db is not None:
            stream_module().dump(data, out)
        else:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write('\n')

    if args.format == 'json':
        dump(payload, sys.stdout)
    else:
        print(md)
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as out:
            out.write(md)
    if args.json_out:
        with open(args.json_out, 'w', encoding='utf-8') as out:
            dump({'mode': mode, **payload}, out)
    return 0


def main():
    ap = argparse.ArgumentParser(description="分析 ArkTS 堆快照（.heapsnapshot / .rawheap）")
    ap.add_argument("snapshots", nargs="+", help="一个快照=单次分析；两个快照=前后对比")
    ap.add_argument("--diff", action="store_true", help="强制对比模式（等价于传两个文件）")
    ap.add_argument("--top", type=int, default=30, help="输出条数（默认 30）")
    ap.add_argument("--min-kb", type=float, default=16, help="单次分析：小于该大小的分组不提前截断（默认 16 kB）")
    ap.add_argument("--min-delta-kb", type=float, default=1, help="对比模式：忽略小于该变化的分组（默认 1 kB）")
    ap.add_argument("--rawheap-translator", help="rawheap_translator 路径")
    ap.add_argument('--low-memory', action='store_true', help='流式解析并使用临时磁盘和 SQLite 聚合（TMPDIR 需留足空间）')
    ap.add_argument("--format", choices=["md", "json"], default="md", help="stdout 输出格式（默认 md）")
    ap.add_argument("--out", "-o", help="把 Markdown 写到文件")
    ap.add_argument("--json", dest="json_out", help="把结构化结果写到文件")
    args = ap.parse_args()

    if len(args.snapshots) > 2 or (args.diff and len(args.snapshots) != 2):
        ap.error('需要 1 个（单次分析）或 2 个（对比）快照文件，--diff 必须传两个文件')
    if args.top <= 0 or any(not math.isfinite(v) or v < 0 for v in (args.min_kb, args.min_delta_kb)):
        ap.error('--top 必须为正整数，大小阈值必须为非负有限数')
    try:
        with (stream_module().workspace() if args.low_memory else nullcontext()) as db:
            return run(args, db)
    except Exception as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2



if __name__ == "__main__":
    sys.exit(main())
