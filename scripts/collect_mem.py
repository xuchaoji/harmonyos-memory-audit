#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HarmonyOS 进程内存占用采集与分析。

采集（经 hdc）或离线读取以下数据，输出完整的内存占用报告：
  - hidumper --mem <pid>                 官方分类（ArkTS/native/GL/Graph/DMA/...）
  - hidumper --mem-smaps <pid>           官方聚合后的映射级明细（需 debug 应用）
  - /proc/<pid>/smaps                    原始映射级明细（兜底/交叉校验）
  - /proc/<pid>/status, smaps_rollup     总量、峰值、线程数
  - --show-ashmem / --show-dmabuf / --show-gpumem / --show-arktsheap（可选）
  - hidumper --mem-jsheap <pid>          导出 ArkTS 堆快照文件（可选，配合 analyze_heap.py）

产物：
  report.md            人读报告（总览、分类、Top 占用、按类汇总、自动诊断）
  mem.json             全量结构化数据
  smaps_groups.csv     全量占用分组明细
  raw/                 原始命令输出

离线分析：
  collect_mem.py --offline <dir> --out <dir>
  <dir> 中放入同名原始文件（hidumper_mem.txt、hidumper_smaps.txt、proc_smaps.txt ...）。
"""
import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime

NUM = r'-?\d+(?:\.\d+)?'
HEX = r'[0-9a-fA-F]+'

CATEGORY_NOTES = {
    "ark ts heap": "ArkTS（JS）堆对象，方舟虚拟机管理",
    "native heap": "C/C++ 堆（jemalloc / musl / brk）",
    "native heap:": "C/C++ 堆",
    "GL": "OpenGL ES 纹理/缓冲等",
    "Graph": "渲染引擎图形内存（RS/Skia 等）",
    "GPU": "GPU 显存",
    "DMA": "DMA / ION 缓冲区",
    "Dma": "DMA 缓冲区",
    "guard": "保护页/预留页",
    ".hap": "应用包映射",
    ".abc": "ArkTS 字节码映射",
    ".so": "动态库映射",
    ".ttf": "字体文件映射",
    ".db": "数据库文件页缓存",
    "stack": "线程栈",
    "AnonPage other": "未归类匿名页（含堆、线程栈、驱动/共享缓冲等）",
    "FilePage other": "文件页缓存（通常可回收）",
    "dev": "设备/内核映射",
    "Ashmem": "共享内存（ashmem）",
}

SUB_LABELS = {"jemalloc meta", "jemalloc heap", "brk heap", "musl heap"}

DMA_KEYS = ("Size", "Rss", "Pss", "Shared_Clean", "Shared_Dirty", "Private_Clean",
            "Private_Dirty", "Swap", "SwapPss", "Anonymous", "Locked")


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def fmt_kb(v):
    if v is None:
        return "-"
    try:
        v = float(v)
    except Exception:
        return str(v)
    if abs(v) >= 1024 * 1024:
        return f"{v / 1024 / 1024:,.1f} GB"
    if abs(v) >= 1024:
        return f"{v / 1024:,.1f} MB"
    return f"{v:,.0f} kB"


def md_escape(s):
    return str(s).replace("|", "\\|")


def kb_val(v):
    try:
        return float(v)
    except Exception:
        return 0.0


# --------------------------------------------------------------------------- #
# 解析：hidumper --mem
# --------------------------------------------------------------------------- #
def parse_hidumper_mem(text):
    """解析 hidumper --mem <pid> 的分类表。

    每行末尾为 7~10 个数值列：
      Pss Total, Shared Clean, Shared Dirty, Private Clean, Private Dirty,
      Swap Total, SwapPss Total, [Heap Size, Heap Alloc, Heap Free]
    """
    rows = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("Process_name", "Ashmem:", "Total Ashmem", "PurgSum", "Dma:", "DMA:", "Purgeable")):
            continue
        if "->" in line:
            continue
        tokens = line.split()
        i = len(tokens)
        while i > 0 and re.fullmatch(NUM, tokens[i - 1]):
            i -= 1
        nums = tokens[i:]
        if len(nums) < 7:
            continue
        label = " ".join(tokens[:i])
        label = re.sub(r"\s+", " ", label).strip()
        if not label or "kB" in label or label.startswith("("):
            continue
        vals = [float(v) for v in nums]
        clean_label = label.rstrip(":").strip()
        if clean_label.casefold() in {"total", "totals", "summary", "合计", "总计"} or vals[0] < 0:
            continue
        short = clean_label.split(":")[-1].strip()
        row = {
            "label": clean_label,
            "short_label": short,
            "is_sub": short in SUB_LABELS,
            "pss": vals[0],
            "shared_clean": vals[1],
            "shared_dirty": vals[2],
            "private_clean": vals[3],
            "private_dirty": vals[4],
            "swap_total": vals[5],
            "swap_pss": vals[6],
            "heap_size": vals[7] if len(vals) > 7 else None,
            "heap_alloc": vals[8] if len(vals) > 8 else None,
            "heap_free": vals[9] if len(vals) > 9 else None,
        }
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- #
# 解析：hidumper --mem-smaps（官方聚合）
# --------------------------------------------------------------------------- #
def split_category_name(rest):
    """拆分 hidumper --mem-smaps 末尾的 'Category Name'。

    类别可能含空格：FilePage other / AnonPage other / AnonPage native heap / ark ts heap 等。
    名称通常是路径、[anon:...] 或 memfd:...；以首个这类 token 作为名称起点。
    """
    rest = rest.strip()
    if not rest:
        return "unknown", ""
    tokens = rest.split()
    for i, t in enumerate(tokens):
        if t.startswith(("/", "[", "(", "memfd:")):
            cat = " ".join(tokens[:i]) or "unknown"
            return cat, " ".join(tokens[i:])
    # 没有明显名称标记：类别为前 1~2 个 token，其余为名称
    if tokens and tokens[0] in ("FilePage", "AnonPage") and len(tokens) >= 2:
        return " ".join(tokens[:2]), " ".join(tokens[2:])
    if rest.startswith("ark ts heap"):
        return "ark ts heap", rest[len("ark ts heap"):].strip()
    if rest.startswith("native heap"):
        return "native heap", rest[len("native heap"):].strip()
    parts = rest.split(" ", 1)
    return parts[0], (parts[1] if len(parts) > 1 else "")


def parse_hidumper_smaps(text):
    """解析 hidumper --mem-smaps <pid>（聚合）或 -v（逐段）输出。

    列：Size Rss Pss SharedClean SharedDirty PrivateClean PrivateDirty Swap SwapPss [Counts] Category Name
    """
    row_re = re.compile(
        rf'^\s*({NUM})\s+({NUM})\s+({NUM})\s+({NUM})\s+({NUM})\s+({NUM})\s+'
        rf'({NUM})\s+({NUM})\s+({NUM})\s+(.+?)\s*$'
    )
    groups = {}
    for raw in text.splitlines():
        m = row_re.match(raw)
        if not m:
            continue
        vals = [float(m.group(i)) for i in range(1, 10)]
        tail = m.group(10).strip()
        counts = None
        m2 = re.match(r'^(\d+)\s+(.+)$', tail)
        if m2:
            counts = int(m2.group(1))
            rest = m2.group(2)
        else:
            rest = tail
        category, name = split_category_name(rest)
        if not category:
            continue
        # 过滤表头残渣
        if category.rstrip(":").lower() in ("kb", "(kb)", "total", "totals", "合计", "总计") or vals[2] < 0:
            continue
        key = (category, name)
        g = groups.setdefault(key, {
            "category": category, "name": name, "count": 0,
            "size": 0.0, "rss": 0.0, "pss": 0.0, "shared_clean": 0.0,
            "shared_dirty": 0.0, "private_clean": 0.0, "private_dirty": 0.0,
            "swap": 0.0, "swap_pss": 0.0,
        })
        g["size"] += vals[0]
        g["rss"] += vals[1]
        g["pss"] += vals[2]
        g["shared_clean"] += vals[3]
        g["shared_dirty"] += vals[4]
        g["private_clean"] += vals[5]
        g["private_dirty"] += vals[6]
        g["swap"] += vals[7]
        g["swap_pss"] += vals[8]
        g["count"] += counts if counts is not None else 1
    out = []
    for g in groups.values():
        g["uss"] = g["private_clean"] + g["private_dirty"]
        out.append(g)
    out.sort(key=lambda x: x["pss"], reverse=True)
    return out


# --------------------------------------------------------------------------- #
# 解析：/proc/<pid>/smaps（原始）
# --------------------------------------------------------------------------- #
SMAPS_HEADER_RE = re.compile(
    rf'^({HEX})-({HEX})\s+(\S+)\s+({HEX})\s+(\S+)\s+(\d+)\s*(.*)$')
SMAPS_KV_RE = re.compile(r'^\s*([A-Za-z_]+):\s+(\d+)\s+kB\s*$')


def classify_mapping(path):
    """把 smaps 映射路径归类为 (category, name)。"""
    p = path.strip()
    deleted = p.endswith("(deleted)")
    if deleted:
        p = p[: -len("(deleted)")].strip()
    suffix = " (deleted)" if deleted else ""
    if not p:
        return "AnonPage other", "[anon]" + suffix
    if p.startswith("[anon:"):
        return "AnonPage other", p + suffix
    if p.startswith("[heap"):
        return "AnonPage other", p + suffix
    if p.startswith("[stack"):
        return "AnonPage stack", p + suffix
    if p.startswith(("[vdso", "[vvar", "[vsyscall")):
        return "dev", p + suffix
    if p.startswith("/dev/ashmem/"):
        return "Ashmem", p[len("/dev/ashmem/"):] + suffix
    low = p.lower()
    if "/dma_heap/" in low or low.startswith("/dev/ion") or "dmabuf" in low:
        return "DMA", p + suffix
    base = os.path.basename(p)
    if (low.startswith("/dev/kgsl") or "/mali" in low or "galcore" in low
            or low.startswith("/dev/dri/") or "gpu" in base.lower()):
        return "GPU", p + suffix
    if low.startswith("/memfd:"):
        return "shmem", p + suffix
    ext = os.path.splitext(base)[1].lower()
    if ext == ".so" or ".so." in base:
        return "so", p + suffix
    if ext == ".hap":
        return "hap", p + suffix
    if ext == ".abc":
        return "abc", p + suffix
    if ext in (".ttf", ".otf", ".ttc", ".woff", ".woff2"):
        return "font", p + suffix
    if ext in (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm") or base.endswith(("-wal", "-shm")):
        return "db", p + suffix
    return "file", p + suffix


def parse_proc_smaps(text):
    """解析原始 /proc/<pid>/smaps，按 (category, name) 聚合。"""
    groups = {}
    cur = None

    def flush():
        nonlocal cur
        if cur is None or "pss" not in cur:
            return
        category, name = classify_mapping(cur["path"])
        key = (category, name)
        g = groups.setdefault(key, {
            "category": category, "name": name, "count": 0,
            "size": 0.0, "rss": 0.0, "pss": 0.0, "shared_clean": 0.0,
            "shared_dirty": 0.0, "private_clean": 0.0, "private_dirty": 0.0,
            "swap": 0.0, "swap_pss": 0.0, "anonymous": 0.0,
        })
        for key in ("rss", "private_clean", "private_dirty", "swap_pss"):
            if key not in cur:
                g[key] = None
        g["count"] += 1
        for k in ("size", "rss", "pss", "shared_clean", "shared_dirty",
                  "private_clean", "private_dirty", "swap", "swap_pss", "anonymous"):
            if g[k] is not None:
                g[k] += kb_val(cur.get(k, 0))
        cur = None

    for raw in text.splitlines():
        m = SMAPS_HEADER_RE.match(raw)
        if m:
            flush()
            cur = {"path": m.group(7).strip()}
            continue
        if cur is None:
            continue
        m = SMAPS_KV_RE.match(raw)
        if not m:
            continue
        key = m.group(1).lower()
        if key in ("size", "rss", "pss", "shared_clean", "shared_dirty",
                   "private_clean", "private_dirty", "swap", "swappss", "anonymous"):
            if key == "swappss":
                key = "swap_pss"
            cur[key] = kb_val(m.group(2))
    flush()
    out = []
    for g in groups.values():
        priv = (g["private_clean"], g["private_dirty"])
        g["uss"] = sum(priv) if None not in priv else None
        out.append(g)
    out.sort(key=lambda x: x["pss"], reverse=True)
    return out


# --------------------------------------------------------------------------- #
# 解析：/proc/<pid>/status 与 smaps_rollup
# --------------------------------------------------------------------------- #
def parse_proc_kv(text):
    d = {}
    for line in text.splitlines():
        m = re.match(r'^([A-Za-z_]+):\s+(.+)$', line.strip())
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        m2 = re.match(r'^(\d+)\s*kB$', v)
        if m2:
            d[k] = int(m2.group(1))
        elif re.fullmatch(r'\d+', v):
            d[k] = int(v)
        else:
            d[k] = v
    return d


# --------------------------------------------------------------------------- #
# hdc 采集
# --------------------------------------------------------------------------- #
class Hdc:
    def __init__(self, path, serial=None, timeout=60):
        self.path = path
        self.serial = serial
        self.timeout = timeout

    def _cmd(self, args):
        c = [self.path]
        if self.serial:
            c += ["-t", self.serial]
        c += args
        return c

    def run(self, args, timeout=None):
        """用文本模式运行命令，返回 (rc, stdout, stderr)。"""
        c = self._cmd(args)
        try:
            p = subprocess.run(c, capture_output=True, timeout=timeout or self.timeout)
            return (p.returncode,
                    p.stdout.decode("utf-8", "replace"),
                    p.stderr.decode("utf-8", "replace"))
        except FileNotFoundError:
            return 127, "", f"hdc not found: {self.path}"
        except subprocess.TimeoutExpired:
            return 124, "", f"timeout after {timeout or self.timeout}s"

    def shell(self, command, timeout=None):
        if isinstance(command, (list, tuple)):
            args = ["shell"] + list(command)
        else:
            args = ["shell", command]
        return self.run(args, timeout=timeout)

    def list_targets(self):
        rc, out, err = self.run(["list", "targets"])
        targets = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line == "[Empty]" or line.lower().startswith("empty"):
                continue
            targets.append(line.split()[0])
        return targets, (out + err).strip()


def resolve_serial(hdc, requested):
    if requested:
        return requested
    targets, raw = hdc.list_targets()
    if not targets:
        raise RuntimeError(
            "hdc list targets 为空：没有已连接的鸿蒙设备。\n"
            "  排查：hdc list targets、USB 调试/授权、hdc kill && hdc start。\n"
            "  已保存的数据可用 --offline <dir> 离线分析。\n"
            f"  hdc 原始输出：{raw[:300]}"
        )
    return targets[0]


def parse_processes(text, bundle):
    """精确匹配 ps -ef 中的主进程和 bundle:子进程，主进程优先。"""
    pid_col, cmd_col = 1, -1
    main, children = {}, {}
    for line in text.splitlines():
        toks = line.split()
        if "PID" in toks and not any(t.isdecimal() for t in toks):
            pid_col = toks.index("PID")
            cmd_col = next((toks.index(k) for k in ("CMD", "COMMAND", "ARGS", "NAME") if k in toks), -1)
            continue
        if len(toks) <= max(pid_col, cmd_col) or not toks[pid_col].isdecimal():
            continue
        pid, name = int(toks[pid_col]), toks[cmd_col]
        if pid and name == bundle:
            main[pid] = name
        elif pid and name.startswith(bundle + ":") and len(name) > len(bundle) + 1:
            children[pid] = name
    return {**main, **children}


def pidof(hdc, bundle):
    rc, out, _ = hdc.shell(["pidof", bundle])
    if rc == 0 and out.split() and all(x.isdecimal() for x in out.split()):
        return [int(x) for x in out.split() if int(x) > 0]
    return []


def resolve_pid(hdc, bundle):
    """返回 (pid, 候选列表, 备注)。优先 pidof，其次 ps -ef。"""
    candidates = pidof(hdc, bundle)
    if not candidates:
        rc, out, err = hdc.shell("ps -ef")
        candidates = list(parse_processes(out, bundle)) if rc == 0 else []
    # 去重保序
    seen = set()
    uniq = []
    for p in candidates:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    if not uniq:
        raise RuntimeError(
            f"找不到包名 {bundle} 对应的进程。请确认应用在前台/存活，"
            "或直接用 --pid 指定。"
        )
    note = ""
    if len(uniq) > 1:
        note = (f"包名 {bundle} 对应多个进程 {uniq}，本次分析 PID {uniq[0]}；"
                "多进程应用可使用 --all-processes 汇总。")
    return uniq[0], uniq, note


def collect(args, outdir):
    """通过 hdc 采集原始数据。返回 (meta, notes)。"""
    hdc_path = args.hdc or shutil.which("hdc")
    if not hdc_path:
        raise RuntimeError("找不到 hdc，可用 --hdc 指定路径")
    hdc = Hdc(hdc_path, None, args.timeout)
    serial = resolve_serial(hdc, args.serial)
    hdc.serial = serial

    rawdir = os.path.join(outdir, "raw")
    os.makedirs(rawdir, exist_ok=True)

    pid = args.pid
    bundle = args.bundle
    pid_candidates = []
    pid_note = ""
    if not pid:
        if not bundle:
            raise RuntimeError("需要 --bundle 或 --pid")
        pid, pid_candidates, pid_note = resolve_pid(hdc, bundle)

    meta = {
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "serial": serial,
        "pid": pid,
        "bundle": bundle,
        "pid_candidates": pid_candidates,
        "hdc": hdc_path,
        "jsheap": bool(args.jsheap),
        "jsheap_raw": bool(args.jsheap_raw),
        "quick": bool(getattr(args, 'quick', False)),
    }
    notes = {"pid": pid_note}

    def save(name, command, required=False):
        rc, out, err = hdc.shell(command, timeout=args.timeout)
        blob = out
        if err.strip() and not out.strip():
            blob = err
        with open(os.path.join(rawdir, name), "w", encoding="utf-8") as f:
            f.write(blob)
        notes[name] = {"rc": rc, "stderr": err.strip()[:500], "required": required}
        return rc, out, err

    # 调试状态
    if bundle:
        save("bm_dump.txt", ["bm", "dump", "-n", bundle])
        bm = read_text(os.path.join(rawdir, "bm_dump.txt"))
        m = re.search(r'"appProvisionType"\s*:\s*"([^"]+)"', bm)
        meta["appProvisionType"] = m.group(1) if m else None
        if m and m.group(1) != "debug":
            notes["debug_hint"] = ("appProvisionType 不是 debug：--mem-smaps / --mem-jsheap 可能被拒绝；"
                                   "请用调试证书签名包，或改用 DevEco Profiler。")
        elif not m:
            notes["debug_hint"] = "未能从 bm dump 读取 appProvisionType（可能无权限或输出变化）。"

    if not meta['quick']:
        save("ps.txt", "ps -ef")
    save("proc_status.txt", f"cat /proc/{pid}/status")
    save("proc_smaps_rollup.txt", f"cat /proc/{pid}/smaps_rollup")
    save("hidumper_mem.txt", ["hidumper", "--mem", str(pid)], required=True)
    if not meta['quick']:
        for kind in ('ashmem', 'dmabuf', 'gpumem', 'arktsheap'):
            save(f"hidumper_mem_{kind}.txt", ["hidumper", "--mem", str(pid), f"--show-{kind}"])
        save("hidumper_smaps.txt", ["hidumper", "--mem-smaps", str(pid)])
        save("hidumper_smaps_v.txt", ["hidumper", "--mem-smaps", str(pid), "-v"])
        save("proc_smaps.txt", f"cat /proc/{pid}/smaps")

        # 线程数 / fd 数（失败不致命）
        rc, out, _ = hdc.shell(f"ls /proc/{pid}/task | wc -l")
        meta["threads"] = out.strip() if rc == 0 else None
        rc, out, _ = hdc.shell(f"ls /proc/{pid}/fd | wc -l")
        meta["fds"] = out.strip() if rc == 0 else None

    # 可选：导出 ArkTS 堆快照
    if args.jsheap:
        if __package__:
            from .heap_capture import capture_heap
        else:
            from heap_capture import capture_heap
        capture_heap(hdc, pid, rawdir, args, meta, notes)

    # 保存元信息
    with open(os.path.join(rawdir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    with open(os.path.join(rawdir, "notes.json"), "w", encoding="utf-8") as f:
        json.dump(notes, f, ensure_ascii=False, indent=2)
    return meta, notes


# --------------------------------------------------------------------------- #
# 读取离线数据
# --------------------------------------------------------------------------- #
def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def find_file(dirs, name):
    for d in dirs:
        for cand in (os.path.join(d, name), os.path.join(d, "raw", name)):
            if os.path.isfile(cand):
                return cand
    return None


def load_offline(d, outdir):
    dirs = [d]  # 输出目录可能残留上轮数据，不能作为输入
    meta = {}
    p = find_file(dirs, "meta.json")
    if p:
        try:
            meta = json.loads(read_text(p))
        except Exception:
            meta = {}
    meta.setdefault("created_at", datetime.fromtimestamp(
        os.path.getmtime(find_file(dirs, "hidumper_mem.txt") or d)).strftime("%Y-%m-%d %H:%M:%S")
        if find_file(dirs, "hidumper_mem.txt") else "未知")
    meta.setdefault("offline_dir", d)
    notes = {}
    p = find_file(dirs, "notes.json")
    if p:
        try:
            notes = json.loads(read_text(p))
        except Exception:
            notes = {}
    files = {}
    for name in ("hidumper_mem.txt", "hidumper_smaps.txt", "hidumper_smaps_v.txt",
                 "proc_smaps.txt", "proc_status.txt", "proc_smaps_rollup.txt",
                 "hidumper_mem_ashmem.txt", "hidumper_mem_dmabuf.txt",
                 "hidumper_mem_gpumem.txt", "hidumper_mem_arktsheap.txt", "bm_dump.txt"):
        fp = find_file(dirs, name)
        files[name] = read_text(fp) if fp else ""
    return meta, notes, files


# --------------------------------------------------------------------------- #
# 分析与渲染
# --------------------------------------------------------------------------- #
def sum_field(groups, field):
    if not groups or any(g.get(field) is None for g in groups):
        return None
    return sum(g[field] for g in groups)


def aggregate_by_category(groups):
    cats = {}
    for g in groups:
        c = cats.setdefault(g["category"], {
            "category": g["category"], "count": 0, "pss": 0.0, "rss": 0.0,
            "uss": 0.0, "shared_clean": 0.0, "shared_dirty": 0.0,
            "private_clean": 0.0, "private_dirty": 0.0, "swap_pss": 0.0,
        })
        for k in ("pss", "rss", "uss", "shared_clean", "shared_dirty",
                  "private_clean", "private_dirty", "swap_pss"):
            c[k] = c[k] + g[k] if c[k] is not None and g.get(k) is not None else None
        c["count"] += 1
    out = sorted(cats.values(), key=lambda x: x["pss"], reverse=True)
    return out


def diagnose(groups_by_cat, total_pss, hd_rows):
    """给出基于分类占比的线索（不做确定性判断）。"""
    out = []
    if not total_pss or total_pss < 0:
        return out
    cats = {c["category"]: c["pss"] for c in groups_by_cat}
    if not cats and hd_rows:
        for r in hd_rows:
            if not r["is_sub"]:
                cats[r["label"]] = cats.get(r["label"], 0) + r["pss"]
    def pct(v):
        return 100.0 * v / total_pss
    gfx = sum(v for k, v in cats.items() if k in ("GL", "Graph", "GPU", "DMA", "Dma"))
    if pct(gfx) >= 20:
        out.append(f"图形/显存/DMA 类合计约 {pct(gfx):.1f}%（{fmt_kb(gfx)}），偏高时优先检查大图解码、纹理复用、PixelMap/ImageSource 释放与 Web 组件。")
    native = sum(v for k, v in cats.items() if k == "native heap" or k.endswith("native heap"))
    if pct(native) >= 20:
        out.append(f"native heap 约 {pct(native):.1f}%（{fmt_kb(native)}），重点查 C/C++ 分配、NAPI 引用（napi_create_reference 是否配对释放）、解码缓冲区与第三方 native SDK。")
    arkts = sum(v for k, v in cats.items() if k == "ark ts heap" or k.endswith("ark ts heap"))
    if pct(arkts) >= 20:
        out.append(f"ark ts heap 约 {pct(arkts):.1f}%（{fmt_kb(arkts)}），用堆快照对比定位增长的对象类型与引用链。")
    stack = sum(v for k, v in cats.items() if "stack" in k.lower())
    if pct(stack) > 5:
        out.append(f"线程栈约 {pct(stack):.1f}%，检查线程/Worker 数量是否异常。")
    fileish = sum(v for k, v in cats.items()
                  if ("FilePage" in k or k.lower() in ("file", ".hap", "hap", ".so", "so", ".ttf", "font", ".db", "db", "shmem")))
    if pct(fileish) >= 25:
        out.append(f"文件映射/页缓存类约 {pct(fileish):.1f}%（多为可回收缓冲与代码映射）；若反复操作后持续上升，仍需结合映射明细确认是否真有文件缓存累积。")
    anon_other = sum(v for k, v in cats.items() if k.startswith("AnonPage") or k == "anon")
    if pct(anon_other) >= 20:
        out.append(f"未归类匿名页约 {pct(anon_other):.1f}%（{fmt_kb(anon_other)}），看第 3 节 [anon:...]/[heap] 对应映射，常见为 libc malloc、线程栈、共享缓冲。")
    return out


def render_report(meta, notes, files, hd_rows, hsm_groups, proc_groups, top_n, full):
    status = parse_proc_kv(files.get("proc_status.txt", ""))
    rollup = parse_proc_kv(files.get("proc_smaps_rollup.txt", ""))

    # 选择明细来源：优先官方聚合 --mem-smaps；否则原始 smaps
    groups = hsm_groups if hsm_groups else proc_groups
    source = "hidumper --mem-smaps" if hsm_groups else (
        "/proc/<pid>/smaps" if proc_groups else "无（smaps 不可用）")

    hd_main = [r for r in hd_rows if not r["is_sub"]]
    hd_sub = [r for r in hd_rows if r["is_sub"]]
    hd_sum = sum_field(hd_main, "pss")
    mapped = sum_field(groups, "pss")
    sources = {}

    def metric(key, fields, group_field, hd_fields):
        # 总量优先用 rollup，缺列时按单项回退；真实 0 不能被替换。
        if all(isinstance(rollup.get(k), int) for k in fields):
            sources[key] = "smaps_rollup"
            return sum(rollup[k] for k in fields)
        value = sum_field(groups, group_field)
        if value is not None:
            sources[key] = source
            return value
        if hd_main:
            sources[key] = "hidumper --mem"
            return sum(r[k] for r in hd_main for k in hd_fields)
        sources[key] = None
        return None

    total_pss = metric("total_pss_kb", ["Pss"], "pss", ["pss"])
    total_rss = metric("total_rss_kb", ["Rss"], "rss",
                       ["shared_clean", "shared_dirty", "private_clean", "private_dirty"])
    total_uss = metric("total_uss_kb", ["Private_Clean", "Private_Dirty"], "uss",
                       ["private_clean", "private_dirty"])
    swap_pss = metric("swap_pss_kb", ["SwapPss"], "swap_pss", ["swap_pss"])
    capture = "COMPLETE" if hd_main and groups else "PARTIAL"
    if total_pss is None:
        capture = "FAILED"
    elif meta.get("jsheap") and (not meta.get("jsheap_files") or notes.get("jsheap_hint")):
        capture = "PARTIAL"

    cats = aggregate_by_category(groups)

    L = []
    title = meta.get("bundle") or f"PID {meta.get('pid')}"
    L.append(f"# 鸿蒙应用内存占用报告：{title}")
    L.append("")
    L.append(f"- 采样时间：{meta.get('created_at', '未知')}")
    L.append(f"- 进程：PID {meta.get('pid', '?')}，包名 {meta.get('bundle') or '未提供'}，设备 {meta.get('serial', '未知')}")
    L.append(f"- 调试状态：appProvisionType = {meta.get('appProvisionType', '未知')}；线程 {meta.get('threads', status.get('Threads', '?'))}；fd {meta.get('fds', '?')}")
    L.append(f"- 明细来源：{source}；hidumper 分类合计 PSS {fmt_kb(hd_sum)}")
    L.append(f"- 采集状态：{capture}；映射合计 PSS {fmt_kb(mapped)}；未取得的指标显示为 -。")
    L.append("- 指标来源：" + "；".join(f"{k}={v or '-'}" for k, v in sources.items()))
    if meta.get("offline_dir"):
        L.append(f"- 离线输入：{meta.get('offline_dir')}")
    L.append("")

    if notes.get("pid"):
        L.append(f"> {notes['pid']}")
        L.append("")
    if notes.get("debug_hint"):
        L.append(f"> {notes['debug_hint']}")
        L.append("")

    # 总览
    L.append("## 1. 总览")
    L.append("")
    L.append("| 指标 | 数值 |")
    L.append("|---|---|")
    rows = [
        ("PSS（实际分摊占用，核心指标）", total_pss),
        ("RSS（驻留物理内存）", total_rss),
        ("USS（进程私有）", total_uss),
        ("SwapPSS", swap_pss),
    ]
    if status:
        rows += [
            ("VmSize（虚拟地址空间）", status.get("VmSize", "-")),
            ("VmRSS（/proc/status）", status.get("VmRSS", "-")),
            ("VmHWM（历史峰值 RSS）", status.get("VmHWM", "-")),
            ("VmSwap", status.get("VmSwap", "-")),
            ("Threads", status.get("Threads", "-")),
        ]
    for k, v in rows:
        if isinstance(v, (int, float)) and k not in ("Threads",):
            L.append(f"| {k} | {fmt_kb(v)}（{int(v):,} kB） |")
        else:
            L.append(f"| {k} | {v if v is not None else '-'} |")
    if rollup:
        extra = []
        for k in ("Pss_Anon", "Pss_File", "Pss_Shmem"):
            if k in rollup:
                extra.append(f"{k}={fmt_kb(rollup[k])}")
        if extra:
            L.append("")
            L.append("smaps_rollup 细分：" + "；".join(extra))
    L.append("")

    # hidumper 官方分类
    L.append("## 2. 官方分类占用（hidumper --mem）")
    L.append("")
    if hd_main:
        L.append("| 类别 | PSS | 占分类合计 | RSS（推算） | 私有 | 共享 | SwapPSS | Heap Alloc / Size | 说明 |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
        for r in hd_main:
            rss = r["shared_clean"] + r["shared_dirty"] + r["private_clean"] + r["private_dirty"]
            priv = r["private_clean"] + r["private_dirty"]
            shared = r["shared_clean"] + r["shared_dirty"]
            pct = 100.0 * r["pss"] / hd_sum if hd_sum else 0
            heap = "-"
            if r.get("heap_alloc") is not None and r.get("heap_size") is not None:
                heap = f"{fmt_kb(r['heap_alloc'])} / {fmt_kb(r['heap_size'])}"
            note = CATEGORY_NOTES.get(r["label"], "")
            L.append(f"| {md_escape(r['label'])} | {fmt_kb(r['pss'])} | {pct:.1f}% | {fmt_kb(rss)} | "
                     f"{fmt_kb(priv)} | {fmt_kb(shared)} | {fmt_kb(r['swap_pss'])} | {heap} | {md_escape(note)} |")
        if hd_sub:
            L.append("")
            L.append("native heap 子项：")
            L.append("")
            L.append("| 子项 | PSS | 占分类合计 |")
            L.append("|---|---:|---:|")
            for r in hd_sub:
                pct = 100.0 * r["pss"] / hd_sum if hd_sum else 0
                L.append(f"| {md_escape(r['short_label'])} | {fmt_kb(r['pss'])} | {pct:.1f}% |")
        if total_pss and hd_sum:
            diff = hd_sum - total_pss
            if abs(diff) > max(1024, total_pss * 0.05):
                L.append("")
                L.append(f"> 校验：hidumper 分类合计 {fmt_kb(hd_sum)} 与总 PSS {fmt_kb(total_pss)} 相差 {fmt_kb(diff)}，"
                         "可能因图形内存口径或采样时刻不同；不可直接相加。")
    else:
        L.append("未能解析 hidumper --mem 输出（见 raw/hidumper_mem.txt）。")
    L.append("")

    # 具体占用
    L.append("## 3. 具体占用清单（映射/库/匿名区级）")
    L.append("")
    L.append(f"数据来源：{source}。按 PSS 降序；PSS 是共享内存分摊后的值，最接近系统统计口径。")
    L.append("")
    if cats:
        L.append("### 3.1 按类别汇总")
        L.append("")
        L.append("| 类别 | 项数 | PSS | 占进程 PSS | RSS | USS（私有） |")
        L.append("|---|---:|---:|---:|---:|---:|")
        for c in cats:
            pct = 100.0 * c["pss"] / total_pss if total_pss else 0
            L.append(f"| {md_escape(c['category'])} | {c['count']} | {fmt_kb(c['pss'])} | {pct:.1f}% | "
                     f"{fmt_kb(c['rss'])} | {fmt_kb(c['uss'])} |")
        L.append("")
        limit = len(groups) if full else min(top_n, len(groups))
        L.append(f"### 3.2 Top {limit} 具体占用")
        L.append("")
        L.append("| # | 类别 | 名称/路径 | 映射数 | PSS | 占进程 PSS | RSS | USS | SwapPSS |")
        L.append("|---:|---|---|---:|---:|---:|---:|---:|---:|")
        for i, g in enumerate(groups[:limit], 1):
            pct = 100.0 * g["pss"] / total_pss if total_pss else 0
            L.append(f"| {i} | {md_escape(g['category'])} | {md_escape(g['name'])} | {g['count']} | "
                     f"{fmt_kb(g['pss'])} | {pct:.1f}% | {fmt_kb(g['rss'])} | {fmt_kb(g['uss'])} | "
                     f"{fmt_kb(g['swap_pss'])} |")
        L.append("")
        L.append(f"*共 {len(groups)} 个分组；完整清单见同目录 smaps_groups.csv 与 mem.json。*")
        # 单独列出 so、anon 等关键组
        for matcher, heading in (
                (lambda c: c == "so" or c.endswith(".so"), "3.3 动态库（.so）占用"),
                (lambda c: c.startswith("AnonPage") or c == "anon", "3.4 匿名内存细分"),
                (lambda c: c.lower() == "ashmem" or c == "shmem", "3.5 共享内存（Ashmem/shmem）")):
            sub = [g for g in groups if matcher(g["category"])]
            if not sub:
                continue
            sub_limit = len(sub) if full else min(20, len(sub))
            L.append("")
            L.append(f"### {heading}")
            L.append("")
            L.append("| 名称 | 映射数 | PSS | 占进程 PSS | USS |")
            L.append("|---|---:|---:|---:|---:|")
            for g in sub[:sub_limit]:
                pct = 100.0 * g["pss"] / total_pss if total_pss else 0
                L.append(f"| {md_escape(g['name'])} | {g['count']} | {fmt_kb(g['pss'])} | {pct:.1f}% | {fmt_kb(g['uss'])} |")
        if len(groups) > limit and not full:
            rest = groups[limit:]
            rest_pss = sum(g["pss"] for g in rest)
            L.append("")
            L.append(f"其余 {len(rest)} 项合计 PSS {fmt_kb(rest_pss)}（占 {100.0 * rest_pss / total_pss if total_pss else 0:.1f}%），详见 smaps_groups.csv。")
    elif meta.get('quick'):
        L.append("快速采集主动跳过映射和扩展明细。需要完整报告时移除 --quick 重新采集。")
    else:
        L.append("smaps 明细不可用（多数因为应用不是调试证书签名）。可读第 2 节官方分类；"
                 "如需映射级明细，请更换 debug 包或使用 DevEco Profiler 的 ArkTS Heap / Native 分析。")
        if notes.get("debug_hint"):
            L.append("")
            L.append(f"> {notes['debug_hint']}")
    L.append("")

    # 附加的 show-* 说明（原始输出仍在 raw/）
    hint = []
    for name, label in (("hidumper_mem_ashmem.txt", "Ashmem"), ("hidumper_mem_dmabuf.txt", "DMA"),
                        ("hidumper_mem_gpumem.txt", "GPU"), ("hidumper_mem_arktsheap.txt", "ArkTS 堆")):
        txt = (files.get(name) or "").strip()
        if txt and len(txt) > 30:
            hint.append(f"{label}（raw/{name}）")
    if hint:
        L.append("## 4. 附加明细")
        L.append("")
        L.append("已采集以下扩展输出，完整内容见 raw/ 目录；摘要：")
        L.append("")
        for name, label in (("hidumper_mem_ashmem.txt", "Ashmem"), ("hidumper_mem_dmabuf.txt", "DMA"),
                            ("hidumper_mem_gpumem.txt", "GPU"), ("hidumper_mem_arktsheap.txt", "ArkTS 堆")):
            txt = (files.get(name) or "").strip()
            if not txt:
                continue
            body = [ln for ln in txt.splitlines() if ln.strip() and not ln.strip().startswith(("Killed", "[Fail]", "error", "Error"))]
            tail = body[-3:] if body else []
            L.append(f"- **{label}**：" + ("；".join(x.strip()[:160] for x in tail) if tail else "（空）"))
        L.append("")

    # 诊断
    L.append("## 5. 自动诊断线索")
    L.append("")
    diag = diagnose(cats, total_pss, hd_rows)
    if not hd_main and not groups:
        L.append("- 无有效分类或映射，无法诊断。请核对 PID、权限和采集日志。")
    elif diag:
        for d in diag:
            L.append(f"- {d}")
    else:
        L.append("- 当前分类占比无明显异常大头；是否存在泄漏需结合场景循环与堆快照判断。")
    L.append("- 以上仅基于单次快照的分类占比，不等于泄漏结论。常驻优化与泄漏判定见 SKILL.md 的流程 B/C/D。")
    L.append("")
    L.append("## 6. 下一步")
    L.append("")
    L.append("- 看具体对象：ArkTS 堆快照 → `scripts/analyze_heap.py`；Native 泄漏 → ASan/LSan 或 Native Allocation。")
    L.append("- 判泄漏：`scripts/leak_watch.py --bundle <包名> --samples 10 --interval 5`（期间反复操作目标场景）。")
    L.append("- 交叉校验：对比修复前后两份 mem.json 的同类别数值与 smaps_groups.csv。")
    if meta.get("jsheap_files"):
        L.append("- 已导出堆快照：" + "、".join(meta["jsheap_files"]))
    if notes.get("jsheap_hint"):
        L.append(f"- 堆快照提示：{notes['jsheap_hint']}")
    L.append("")
    return "\n".join(L), {
        "capture_status": capture,
        "metric_sources": sources,
        "hidumper_pss_kb": hd_sum,
        "mapped_pss_kb": mapped,
        "total_pss_kb": total_pss,
        "total_rss_kb": total_rss,
        "total_uss_kb": total_uss,
        "swap_pss_kb": swap_pss,
        "source": source,
        "status": status,
        "rollup": rollup,
    }


def write_csv(path, groups):
    cols = ["category", "name", "count", "pss", "rss", "uss", "size",
            "shared_clean", "shared_dirty", "private_clean", "private_dirty",
            "swap", "swap_pss"]
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for g in groups:
            w.writerow([g.get(c, "") for c in cols])


def main():
    ap = argparse.ArgumentParser(description="HarmonyOS 进程内存占用采集与分析")
    ap.add_argument("--bundle", "-b", help="应用包名（自动查找 PID）")
    ap.add_argument("--pid", "-p", type=int, help="目标进程 PID")
    ap.add_argument("--all-processes", action="store_true", help="按包名逐个采集主、子进程并汇总")
    ap.add_argument("--quick", action="store_true", help="快速采集分类、rollup 和 status，跳过映射和扩展明细")
    ap.add_argument("--serial", "-s", help="hdc 目标序列号/连接键（默认取第一个）")
    ap.add_argument("--hdc", help="hdc 可执行文件路径（默认 PATH 中查找）")
    ap.add_argument("--out", "-o", help="输出目录（默认 memreport-<bundle|pid>-<时间>）")
    ap.add_argument("--offline", metavar="DIR", help="不连接设备，分析 DIR 中已保存的原始文件")
    ap.add_argument("--top", type=int, default=40, help="报告中明细排行条数（默认 40）")
    ap.add_argument("--full", action="store_true", help="报告内输出全量明细（不截断）")
    ap.add_argument("--jsheap", action="store_true", help="同时触发 hidumper --mem-jsheap 并拉取堆快照")
    ap.add_argument("--jsheap-raw", action="store_true", help="堆快照使用 rawheap 格式（需 rawheap_translator 转换）")
    ap.add_argument("--timeout", type=int, default=60, help="单条 hdc 命令超时秒数（默认 60）")
    args = ap.parse_args()

    if args.timeout <= 0 or args.top <= 0 or (args.pid is not None and args.pid <= 0):
        ap.error("--timeout、--top 和 --pid 必须是正整数")
    if args.bundle is not None and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*", args.bundle):
        ap.error("--bundle 包名无效")
    if args.jsheap_raw and not args.jsheap:
        ap.error("--jsheap-raw 需要配合 --jsheap 使用")
    if not args.offline and not (args.bundle or args.pid):
        ap.error("需要 --bundle 或 --pid（或用 --offline 离线分析）")
    if args.all_processes:
        if not args.bundle or args.pid or args.offline or ':' in args.bundle:
            ap.error("--all-processes 需要主包名 --bundle，不能同时指定 --pid 或 --offline")
        if __package__:
            from .multi_collect import run_multi
        else:
            from multi_collect import run_multi
        return run_multi(args)

    if args.offline:
        if not os.path.isdir(args.offline):
            ap.error(f"离线目录不存在：{args.offline}")
        outdir = args.out or os.path.join(args.offline, "memreport")
        outdir = os.path.abspath(outdir)
        os.makedirs(outdir, exist_ok=True)
        meta, notes, files = load_offline(os.path.abspath(args.offline), outdir)
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = args.bundle or f"pid{args.pid}"
        outdir = os.path.abspath(args.out or f"memreport-{safe_name(name)}-{stamp}")
        os.makedirs(outdir, exist_ok=True)
        try:
            meta, notes = collect(args, outdir)
        except RuntimeError as e:
            print(f"[错误] {e}", file=sys.stderr)
            return 2
        files = None

    payload = write_capture(args, outdir, meta, notes, files)
    summary = payload["summary"]
    print(f"输出目录：{outdir}")
    print(f"报告：{os.path.join(outdir, 'report.md')}")
    print(f"数据：{os.path.join(outdir, 'mem.json')}，{os.path.join(outdir, 'smaps_groups.csv')}")
    if summary["capture_status"] == "FAILED":
        print("[错误] 无有效 PSS，已保存诊断信息；禁止用于对比。", file=sys.stderr)
        return 2
    print(f"总览：PSS {fmt_kb(summary['total_pss_kb'])}，RSS {fmt_kb(summary['total_rss_kb'])}，"
          f"USS {fmt_kb(summary['total_uss_kb'])}（{summary['capture_status']}）")
    return 0


def write_capture(args, outdir, meta, notes, files=None):
    if files is None:
        rawdir = os.path.join(outdir, "raw")
        files = {name: read_text(os.path.join(rawdir, name)) for name in notes if name.endswith('.txt')}

    for name in files:
        result = notes.get(name)
        if meta.get('quick') and name not in ('hidumper_mem.txt', 'proc_status.txt',
                                              'proc_smaps_rollup.txt', 'bm_dump.txt'):
            files[name] = ''  # 离线重放不读取旧批次完整采集留下的明细
        if isinstance(result, dict) and result.get("rc") not in (None, 0):
            files[name] = ""  # 失败命令可能仍输出半截表格
    hd_rows = parse_hidumper_mem(files.get("hidumper_mem.txt", ""))
    hsm_groups = parse_hidumper_smaps(files.get("hidumper_smaps.txt", ""))
    hsm_v_groups = parse_hidumper_smaps(files.get("hidumper_smaps_v.txt", ""))
    if not hsm_groups and hsm_v_groups:
        hsm_groups = hsm_v_groups
    proc_groups = parse_proc_smaps(files.get("proc_smaps.txt", ""))

    # 离线数据补齐元信息
    status_early = parse_proc_kv(files.get("proc_status.txt", ""))
    if not meta.get("pid") and status_early.get("Pid"):
        meta["pid"] = status_early["Pid"]
    if not meta.get("bundle") and status_early.get("Name"):
        meta["bundle"] = status_early["Name"]
    if not meta.get("appProvisionType"):
        m = re.search(r'"appProvisionType"\s*:\s*"([^"]+)"', files.get("bm_dump.txt", ""))
        if m:
            meta["appProvisionType"] = m.group(1)

    if not hd_rows:
        print("[警告] 未能解析 hidumper --mem 输出；请检查 raw/hidumper_mem.txt。", file=sys.stderr)
    if not hsm_groups and not proc_groups and not meta.get('quick'):
        print("[警告] smaps 明细不可用（非 debug 包或无权限）；报告将只包含官方分类。", file=sys.stderr)

    report, summary = render_report(meta, notes, files, hd_rows, hsm_groups, proc_groups,
                                    args.top, args.full)
    with open(os.path.join(outdir, "report.md"), "w", encoding="utf-8") as f:
        f.write(report)

    detail_groups = hsm_groups if hsm_groups else proc_groups
    write_csv(os.path.join(outdir, "smaps_groups.csv"), detail_groups)

    payload = {
        "meta": meta,
        "notes": notes,
        "summary": summary,
        "hidumper_categories": hd_rows,
        "smaps_groups": detail_groups,
        "smaps_groups_proc": proc_groups,
        "smaps_by_category": aggregate_by_category(detail_groups),
    }
    with open(os.path.join(outdir, "mem.json"), "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    return payload


def safe_name(s):
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', s)


if __name__ == "__main__":
    sys.exit(main())
