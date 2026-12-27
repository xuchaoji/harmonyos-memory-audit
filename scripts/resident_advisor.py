#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""常驻内存优化顾问：读取 collect_mem.py 产出的 mem.json，输出按优先级排序的优化机会清单。

用法：
  resident_advisor.py /tmp/mem-before/mem.json
  resident_advisor.py before.json --budget-mb 150 --out plan.md --json plan.json
  resident_advisor.py before.json --peak peak.json        # 同时对比场景峰值

输出：
  - 基线概况与 Top 占用项（回答“哪些东西占了多少”）
  - 优化机会（P0/P1/P2）：证据、动作、验证方式、相关命令
  - 可选的峰值场景增量分析

注意：
  - 这是“基于单次占用构成的候选清单”，不是泄漏结论，也不是自动改代码。
  - 优先级按当前占用占比计算（P0 ≥ 25%，P1 ≥ 12%，其余仅列为参考），预算由用户提供；
    没有预算时不虚构“超标”。
"""
import argparse
import json
import math
import sys
from datetime import datetime

if __package__:
    from .diff_mem import cat_map, fmt_kb, load, metric_source
else:
    from diff_mem import cat_map, fmt_kb, load, metric_source


def pct(v, total):
    return (100.0 * float(v or 0) / total) if total else 0.0


def md_escape(s):
    return str(s).replace("|", "\\|")


def load_mem(path):
    d = load(path)
    if not d['summary']['total_pss_kb']:
        raise ValueError(f'{path} 缺少有效正值 PSS，不能评估预算和占比')
    return d


def category_map(d):
    """优先用 hidumper --mem 主行分类；没有则从 smaps_groups 聚合。"""
    m = cat_map(d)
    if not m:
        for g in d.get("smaps_groups") or []:
            k = g.get("category", "")
            m[k] = m.get(k, 0.0) + float(g.get("pss") or 0)
    return m


def sum_cats(cats, pred):
    return sum(v for k, v in cats.items() if pred(k))


def priority_for(share, delta_share=0.0):
    eff = share + delta_share
    if eff >= 25:
        return "P0"
    if eff >= 12:
        return "P1"
    return "P2"


def top_items(d, top_n):
    groups = d.get("smaps_groups") or []
    if groups:
        return sorted(groups, key=lambda g: float(g.get("pss") or 0), reverse=True)[:top_n]
    items = []
    for r in d.get("hidumper_categories") or []:
        if r.get("is_sub"):
            continue
        items.append({"category": r.get("label", ""), "name": r.get("label", ""),
                      "pss": r.get("pss", 0), "count": 1})
    return sorted(items, key=lambda g: float(g.get("pss") or 0), reverse=True)[:top_n]


def build_opportunities(d, cats, total_pss, peak_cats=None, top_n=10):
    opps = []

    def add(pid, title, evidence, actions, verify, target):
        opps.append({"id": pid, "priority": priority_for(ev_share.get(pid, 0.0), ev_bump.get(pid, 0.0)),
                     "title": title, "evidence": evidence, "actions": actions,
                     "verify": verify, "target": target})

    # 各类别 PSS
    arkts = sum_cats(cats, lambda k: k == "ark ts heap")
    native = sum_cats(cats, lambda k: k == "native heap")
    gl = sum_cats(cats, lambda k: k == "GL")
    graph = sum_cats(cats, lambda k: k == "Graph")
    gpu = sum_cats(cats, lambda k: k == "GPU")
    dma = sum_cats(cats, lambda k: k in ("DMA", "Dma"))
    anon_other = sum_cats(cats, lambda k: k == "AnonPage other")
    stack = sum_cats(cats, lambda k: k == "stack")
    fileish = sum_cats(cats, lambda k: k.startswith("FilePage") or k in (".hap", ".abc", ".so", ".ttf", ".db", "dev", "guard", "so", "hap", "db", "font", "file"))
    ashmem = sum_cats(cats, lambda k: k.lower() == "ashmem" or k == "shmem")
    gfx = gl + graph + gpu

    # 峰值增量（用于提升优先级/补充证据）
    delta = {}
    ev_bump = {}
    if peak_cats:
        for k in sorted(cats.keys() & peak_cats.keys()):
            delta[k] = peak_cats[k] - cats[k]
        # 机会 ID 与 hidumper 分类名称不同，按同一组分类计算净增量。
        for key, labels in {'arkts': ('ark ts heap',), 'native': ('native heap',),
                            'gfx': ('GL', 'Graph', 'GPU'), 'stack': ('stack',),
                            'dma': ('DMA', 'Dma', 'Ashmem', 'ashmem', 'shmem'),
                            'anon': ('AnonPage other',)}.items():
            ev_bump[key] = pct(max(0, sum(delta.get(k, 0) for k in labels)), total_pss)
    ev_share = {
        "arkts": pct(arkts, total_pss), "native": pct(native, total_pss),
        "gfx": pct(gfx, total_pss), "dma": pct(dma + ashmem, total_pss),
        "stack": pct(stack, total_pss), "anon": pct(anon_other, total_pss),
        "firstscreen": 13.0,  # 通用候选固定优先级 P1，不当作测量事实
    }

    groups = d.get("smaps_groups") or []
    top_so = [g for g in groups if (g.get("category") == "so" or str(g.get("category", "")).endswith(".so"))]
    top_so = sorted(top_so, key=lambda g: float(g.get("pss") or 0), reverse=True)[:5]
    top_anon = [g for g in groups if str(g.get("category", "")).startswith("AnonPage")]
    top_anon = sorted(top_anon, key=lambda g: float(g.get("pss") or 0), reverse=True)[:5]
    native_tops = sorted(
        [g for g in groups
         if "native heap" in str(g.get("category", ""))
         or any(t in str(g.get("name", "")).lower() for t in ("malloc", "jemalloc"))],
        key=lambda g: float(g.get("pss") or 0), reverse=True)[:3]

    # 1) 首屏延迟初始化（通用必查项）
    add("firstscreen", "首屏与冷启动常驻压降（延迟初始化 / 按需加载）",
        f"当前基线 PSS {fmt_kb(total_pss)}。首屏常驻占比未单独测量，但这是最通用、风险最低的常驻内存优化入口。",
        [
            "梳理 Application/UIAbility 启动到首页出现前执行的初始化（SDK、缓存预热、预置数据、数据库/网络初始化）",
            "非首屏模块、第三方 SDK、大缓存改为进入对应页面时再初始化；首屏不用的对象不要在 Ability 启动时创建",
            "启动完成后释放首屏临时对象（首屏 JSON、预置数组、临时图片）",
            "用冷启动静置 30 秒的 PSS 作为优化前后对比基线；不要只看启动瞬间",
        ],
        "冷启动后静置 30 秒，同设备同版本重跑 collect_mem.py，用 diff_mem.py 对比 PSS 与分类",
        "ark ts heap / native heap / AnonPage other")

    if arkts:
        add("arkts", "ArkTS 堆常驻压降",
            f"ark ts heap 占进程 PSS 的 {pct(arkts, total_pss):.1f}%（{fmt_kb(arkts)}）。",
            [
                "全局/静态缓存设上限与淘汰策略；不要持有 Context、页面组件实例、大 PixelMap",
                "检查页面销毁时是否清理定时器、emitter、订阅、监听；异步回调不要捕获整个页面",
                "长列表改 LazyForEach + @Reusable + 合理 cachedCount；图片解码用目标尺寸",
                "AppStorage/PersistentStorage 只存轻量状态，不用的 key 及时 delete",
                "大 JSON/大字符串分块处理；页面 onPageHide/aboutToDisappear 释放页面级缓存",
            ],
            "同场景重测 collect_mem.py；另用 analyze_heap.py 对比 GC 后基线/场景快照的对象类型变化",
            "ark ts heap")

    if native:
        add("native", "Native 堆常驻压降",
            f"native heap 占进程 PSS 的 {pct(native, total_pss):.1f}%（{fmt_kb(native)}）。"
            + (" 相关映射靠前：" + "；".join(f"{g.get('name')} {fmt_kb(g.get('pss'))}" for g in native_tops) if native_tops else ""),
            [
                "NAPI：napi_create_reference ↔ napi_delete_reference；napi_wrap 的 dispose 回调释放；threadsafe function 及时 release",
                "C++ 容器/缓存设上限和淘汰；buffer 复用并释放；检查 shared_ptr 循环引用（改 weak_ptr）",
                "第三方 native SDK 延迟初始化、控制内部缓存上限；解码/媒体 session 用完释放",
                "用 scan_patterns.py 找 NAPI/资源配对候选，再用 ASan/LSan 或 DevEco Native Allocation 确认",
            ],
            "同场景重测 native heap；对比 show-ashmem/show-dmabuf（若怀疑共享缓冲）",
            "native heap")

    if gfx:
        extra = ""
        if gl:
            extra += f" GL {fmt_kb(gl)}；"
        if graph:
            extra += f" Graph {fmt_kb(graph)}；"
        if gpu:
            extra += f" GPU {fmt_kb(gpu)}；"
        add("gfx", "图形/显存类常驻压降",
            f"GL+Graph+GPU 占进程 PSS 的 {pct(gfx, total_pss):.1f}%（{fmt_kb(gfx)}）。{extra}",
            [
                "图片按显示尺寸解码（desiredSize/缩略图），列表不要解码原图；用完释放 ImageSource/PixelMap",
                "控制图片/纹理缓存上限，复用纹理；避免频繁创建大纹理和大画布",
                "Web 组件按需创建，页面销毁释放引用并清理缓存；不要全局持有 WebviewController",
                "用 hidumper --mem <pid> --show-gpumem 看详情（支持时）；反复进出页面后对比 GL/Graph 是否回落",
            ],
            "同场景重测 collect_mem.py；对比 GL/Graph/GPU 分类与 smaps 中 GL/Graph 相关匿名区",
            "GL / Graph / GPU")

    if dma or ashmem:
        add("dma", "DMA / Ashmem 共享缓冲压降",
            f"DMA {fmt_kb(dma)}，Ashmem {fmt_kb(ashmem)}，合计占进程 PSS 的 {pct(dma + ashmem, total_pss):.1f}%。",
            [
                "用 hidumper --mem <pid> --show-dmabuf / --show-ashmem 查看 buffer 名称与大小（支持时）",
                "检查解码器、相机、媒体、渲染的会话是否在结束时关闭并释放 buffer",
                "跨进程大 buffer 改为按需申请、用完释放；不要在页面退出后仍被全局缓存持有",
            ],
            "前后对比 --show-dmabuf/--show-ashmem 输出与 smaps 中 /dev/ashmem/*、DMA 行",
            "DMA / Ashmem")

    if stack and pct(stack, total_pss) >= 3:
        threads = (d.get("meta") or {}).get("threads") or ((d.get("summary") or {}).get("status") or {}).get("Threads")
        add("stack", "线程栈常驻压降",
            f"stack 占进程 PSS 的 {pct(stack, total_pss):.1f}%（{fmt_kb(stack)}）；线程数 {threads if threads is not None else '未取得'}。",
            [
                "检查 Worker/线程创建是否随页面反复创建；任务结束后 terminate/join",
                "后台任务优先 TaskPool 并控制并发与生命周期；避免线程池无限增长",
            ],
            "同场景重测 stack 与线程数（/proc/<pid>/status Threads）",
            "stack")

    if top_so:
        own = [g for g in top_so if own_library(g.get("name", ""), d)]
        syslibs = [g for g in top_so if g not in own]
        lines = "；".join(f"{g.get('name')} {fmt_kb(g.get('pss'))}" for g in top_so)
        if own:
            own_lines = "；".join(f"{g.get('name')} {fmt_kb(g.get('pss'))}" for g in own)
            add("so", "自有动态库（.so）体积与加载优化",
                f"占用靠前的 .so：{lines}。其中确认属于应用自有的库：{own_lines}。",
                [
                    "确认自有库是否首屏必需；非必需模块改为按需加载/延迟加载",
                    "检查库体积与重复依赖；剔除未使用的大库",
                    "系统库/框架库只作观测，不要试图通过代码“删除”它们",
                ],
                "同场景重测 smaps 中对应 .so 的 PSS；核对代码里是否仍有静态引用触发加载",
                "FilePage .so / so")
        _ = syslibs  # 保留信息，系统库不在清单中作为可优化点
    if any(g for g in groups if (g.get("category") == ".db" or "FilePage" in str(g.get("category", "")))):
        pass  # 文件页缓存不列为优化项，避免误导

    if anon_other and pct(anon_other, total_pss) >= 10:
        tags = "；".join(f"{g.get('name')} {fmt_kb(g.get('pss'))}" for g in top_anon[:5])
        add("anon", "未归类匿名页排查（先归因，再优化）",
            f"AnonPage other 占进程 PSS 的 {pct(anon_other, total_pss):.1f}%（{fmt_kb(anon_other)}）；明细靠前：{tags or '无'}。",
            [
                "按 smaps_groups.csv 中的 [anon:*]、[heap]、[stack] 名称定位：libc_malloc/jemalloc → native，ArkTS Heap → JS，GL → 图形",
                "若归属 native：按 native 堆清单处理；若归属 ArkTS：按 ArkTS 清单处理",
                "若为共享内存/驱动缓冲：查对应 .so/组件的 buffer 释放路径",
            ],
            "同场景重测 AnonPage other 与对应细分项",
            "AnonPage other")

    # 按优先级排序
    order = {"P0": 0, "P1": 1, "P2": 2}
    opps.sort(key=lambda o: (order[o["priority"]], -ev_share.get(o["id"], 0)))
    return opps, {
        "arkts_kb": arkts, "native_kb": native, "gfx_kb": gfx, "dma_kb": dma,
        "ashmem_kb": ashmem, "stack_kb": stack, "anon_other_kb": anon_other,
        "fileish_kb": fileish, "delta": delta,
    }


def own_library(name, d):
    """粗略判断 .so 是否可能属于应用（命中包名或应用安装路径）。"""
    bundle = (d.get("meta") or {}).get("bundle") or ""
    n = str(name)
    if bundle and bundle in n:
        return True
    return ("/data/storage/" in n or "/data/app/" in n or "/data/bundle/" in n)


def render(d, opps, info, peak_d, peak_cats, top, budget_mb, warnings=()):
    meta = d.get("meta") or {}
    summ = d.get("summary") or {}
    total = summ['total_pss_kb']
    title = meta.get("bundle") or f"PID {meta.get('pid')}"
    L = []
    L.append(f"# 常驻内存优化建议：{title}")
    L.append("")
    L.append(f"- 基线：采样 {meta.get('created_at', '未知')}，PID {meta.get('pid', '?')}，设备 {meta.get('serial', '未知')}")
    L.append(f"- PSS 来源：{metric_source(summ, 'total_pss_kb') or '未知'}；基线 PSS {fmt_kb(total)}")
    for warning in warnings:
        L.append(f'- 注意：{warning}')
    if budget_mb:
        budget_kb = budget_mb * 1024
        diff = total - budget_kb
        state = f"超出预算 {fmt_kb(diff)}" if diff > 0 else f"低于预算 {fmt_kb(-diff)}"
        L.append(f"- 预算：{budget_mb:g} MB → 基线 PSS {fmt_kb(total)}，{state}")
    else:
        L.append("- 预算：未提供（不判断是否超标；优先级按当前占比给出）")
    L.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    L.append("")
    L.append("> 本清单是“基于当前占用构成的候选优化项”，不是泄漏判定，也不保证每项都能带来收益；")
    L.append("> 每项都应先确认证据、一次只改一项、用同条件复测。")
    L.append("")

    L.append("## 1. 基线概况")
    L.append("")
    L.append("| 指标 | 数值 |")
    L.append("|---|---|")
    L.append(f"| PSS（核心） | {fmt_kb(total)} |")
    L.append(f"| RSS | {fmt_kb(summ.get('total_rss_kb'))} |")
    L.append(f"| USS（私有） | {fmt_kb(summ.get('total_uss_kb'))} |")
    hwm = (summ.get("status") or {}).get("VmHWM")
    if hwm:
        L.append(f"| VmHWM（历史峰值 RSS） | {fmt_kb(hwm)} |")
    L.append("")
    cats = category_map(d)
    if cats:
        L.append("| 类别 | PSS | 占 PSS |")
        L.append("|---|---:|---:|")
        for k, v in sorted(cats.items(), key=lambda kv: kv[1], reverse=True):
            L.append(f"| {md_escape(k)} | {fmt_kb(v)} | {pct(v, total):.1f}% |")
        L.append("")
    L.append(f"## 2. 谁最占（Top {top}）")
    L.append("")
    items = top_items(d, top)
    if items:
        L.append("| # | 类别 | 名称/路径 | PSS | 占 PSS |")
        L.append("|---:|---|---|---:|---:|")
        for i, g in enumerate(items, 1):
            L.append(f"| {i} | {md_escape(g.get('category', ''))} | {md_escape(g.get('name', ''))} | "
                     f"{fmt_kb(g.get('pss'))} | {pct(g.get('pss'), total):.1f}% |")
    else:
        L.append("无映射级明细（非 debug 包或未采集到 smaps）；可看第 1 节分类。")
    L.append("")

    if peak_d:
        pmeta = peak_d.get("meta") or {}
        psum = peak_d.get("summary") or {}
        ptotal = psum['total_pss_kb']
        L.append("## 3. 峰值场景对比")
        L.append("")
        L.append(f"- 峰值快照：{pmeta.get('created_at', '未知')}，PSS {fmt_kb(ptotal)}；较基线 {fmt_kb(ptotal - total)}（{pct(ptotal - total, total):+.1f}%）")
        L.append("")
        if info['delta']:
            L.append("| 类别 | 基线 | 峰值 | 增量 |")
            L.append("|---|---:|---:|---:|")
            for k in sorted(info['delta'], key=info['delta'].get, reverse=True)[:12]:
                b, p = cats[k], peak_cats[k]
                L.append(f"| {md_escape(k)} | {fmt_kb(b)} | {fmt_kb(p)} | {fmt_kb(p - b)} |")
        L.append("")
        L.append("> 峰值增量可能是一次性缓存/按需加载；若同场景反复操作后仍持续上升，按 SKILL.md 流程 B 判泄漏。")
        L.append("")

    L.append("## 4. 优化机会（按当前占比及可比峰值增量排序）")
    L.append("")
    if not opps:
        L.append("未生成优化项（数据不足）。")
    for o in opps:
        L.append(f"### [{o['priority']}] {o['title']}")
        L.append("")
        L.append(f"- **证据**：{o['evidence']}")
        L.append("- **动作（逐条确认，不要一次全改）**：")
        for a in o["actions"]:
            L.append(f"  - {a}")
        L.append(f"- **验证**：{o['verify']}")
        L.append("")
    L.append("## 5. 执行顺序与验收")
    L.append("")
    L.append("1. 先把基线 `mem.json` 留档（冷启动静置 30 秒，同设备同版本）。")
    L.append("2. 从 P0 开始，一次只改一项（或一组强相关代码），记录改动。")
    L.append("3. 相同场景、相同操作序列重测：")
    L.append("   `python3 collect_mem.py --bundle <包名> --out /tmp/mem-after`")
    L.append("   `python3 diff_mem.py before/mem.json after/mem.json --out diff.md`")
    L.append("4. 达标口径：对应分类 PSS 下降、峰值不恶化、功能无回归；未复测写“未验证”。")
    L.append("5. 把结果写入回归基线：冷启动静置 PSS、首页峰值 PSS、页面循环增量、后台驻留 PSS。")
    L.append("")
    L.append("## 6. 不要做的优化（常见误区）")
    L.append("")
    L.append("- 不要为了降 PSS 去清系统文件页缓存、删系统库/框架库；`.so`/`.hap`/`.db`/FilePage 多为可回收页缓存或代码映射。")
    L.append("- 不要把“内存高”直接当泄漏；常驻优化和泄漏修复是两件事（先看占用构成，再看是否单调增长）。")
    L.append("- 不要在发布包开 ASan，不要把堆快照上传公网。")
    L.append("- 不要只凭一次前后采样就宣布优化有效；至少同场景复测一次，最好加一组静置对照。")
    L.append("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="常驻内存优化顾问（读 mem.json，输出优化机会清单）")
    ap.add_argument("mem_json", help="collect_mem.py 产出的 mem.json")
    ap.add_argument("--peak", help="可选的峰值场景 mem.json（对比增量）")
    ap.add_argument("--budget-mb", type=float, help="PSS 预算（MB）；不提供则不判断超标")
    ap.add_argument("--top", type=int, default=15, help="Top 占用项条数（默认 15）")
    ap.add_argument("--out", "-o", help="Markdown 输出文件")
    ap.add_argument("--json", dest="json_out", help="JSON 输出文件")
    args = ap.parse_args()
    if args.budget_mb is not None and (not math.isfinite(args.budget_mb) or args.budget_mb <= 0):
        ap.error('--budget-mb 必须为正有限数')

    try:
        d = load_mem(args.mem_json)
        peak_d = load_mem(args.peak) if args.peak else None
        if peak_d:
            for k in ('bundle', 'serial'):
                x, y = [(snap.get('meta') or {}).get(k) for snap in (d, peak_d)]
                if x and y and x != y:
                    raise ValueError(f'基线和峰值 {k} 不同，不能比较')
            src, dst = [metric_source(snap['summary'], 'total_pss_kb') for snap in (d, peak_d)]
            if not src or src != dst:
                raise ValueError(f'基线和峰值 PSS 来源不同或未知（{src} → {dst}），不能比较')
    except Exception as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2

    cats = category_map(d)
    total = d['summary']['total_pss_kb']
    warnings = []
    for label, snap in (('基线', d), ('峰值', peak_d)):
        if snap and snap['summary'].get('capture_status') == 'PARTIAL':
            warnings.append(f'{label}采集不完整（PARTIAL），仅分析可用数据')
        if snap and 'metric_sources' not in snap['summary']:
            warnings.append(f'{label}为旧版快照，指标来源需人工核实')
    peak_cats = category_map(peak_d) if peak_d else None
    if peak_d:
        def category_source(snap):
            return 'hidumper --mem' if cat_map(snap) else snap['summary'].get('source')
        source = category_source(d)
        if not source or source != category_source(peak_d) or not (cats and peak_cats):
            warnings.append('分类缺失或来源不同，跳过分类增量')
            peak_cats = None
        elif cats.keys() != peak_cats.keys():
            warnings.append('分类不完整，仅比较共同分类')
    opps, info = build_opportunities(d, cats, total, peak_cats, args.top)
    md = render(d, opps, info, peak_d, peak_cats, args.top, args.budget_mb, warnings)
    print(md)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"input": args.mem_json, "peak": args.peak,
                       "budget_mb": args.budget_mb, "total_pss_kb": total,
                       "opportunities": opps, "category_kb": cats, "warnings": warnings,
                       "peak_category_delta_kb": info['delta']}, f,
                      ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
