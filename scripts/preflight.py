#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""鸿蒙内存分析环境预检。

在动手前确认：设备、包名/进程、调试签名、可选工具，并直接打印下一步可复制的命令。
面向弱模型新人：不要自己猜环境，先跑这个，按输出照做。

用法：
  python3 preflight.py --bundle com.example.app
  python3 preflight.py --pid 12345
  python3 preflight.py --bundle com.example.app --serial <serial> --hdc <path>

退出码：
  0 = 设备+进程可用（FULL 或 PARTIAL，可开始采集）
  2 = 缺少运行时条件（未连设备/未找到进程），只能走离线或静态流程
"""
import argparse
import os
import re
import shlex
import shutil
import sys

from collect_mem import Hdc, resolve_serial, resolve_pid


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="鸿蒙内存分析环境预检")
    ap.add_argument("--bundle", "-b", help="应用包名")
    ap.add_argument("--pid", "-p", type=int, help="目标进程 PID")
    ap.add_argument("--serial", "-s", help="hdc 设备序列号")
    ap.add_argument("--hdc", help="hdc 路径")
    args = ap.parse_args()
    if args.bundle is not None and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.:-]*', args.bundle):
        ap.error('包名无效')
    if args.pid is not None and args.pid < 1:
        ap.error('PID 必须是正整数')
    if not (args.bundle or args.pid):
        ap.error("至少提供 --bundle 或 --pid")

    lines = []
    def out(s=""):
        lines.append(s)

    out("== HarmonyOS 内存分析预检 ==")
    out(f"[OK] python {sys.version.split()[0]}；脚本目录 {here}")

    hdc_path = args.hdc or shutil.which("hdc")
    if not hdc_path or not shutil.which(hdc_path):
        out("[FAIL] 未找到 hdc。")
        out("状态: NO_HDC — 只能走离线/静态流程。")
        out("下一步（找一台已装 hdc 的机器，或把已有原始数据拷过来）：")
        out(f"  python3 {here}/collect_mem.py --offline <已保存原始文件目录> --out /tmp/mem-offline")
        out(f"  python3 {here}/scan_patterns.py <工程目录> --min-severity medium")
        for l in lines:
            print(l)
        return 2
    out(f"[OK] hdc 可执行文件: {hdc_path}")

    hdc = Hdc(hdc_path, None, 30)
    try:
        serial = resolve_serial(hdc, args.serial)
    except RuntimeError:
        out("[FAIL] hdc list targets 为空：当前没有可用的鸿蒙设备。")
        out("状态: NO_DEVICE — 只能走离线/静态流程；报告中必须写“未做运行时验证”。")
        out("下一步（二选一）：")
        out(f"  1) 离线分析已有数据: python3 {here}/collect_mem.py --offline <原始文件目录> --out /tmp/mem-offline")
        out(f"  2) 静态排查代码:     python3 {here}/scan_patterns.py <工程目录> --min-severity medium")
        out("   连上设备后重跑本预检。")
        for l in lines:
            print(l)
        return 2
    hdc.serial = serial
    out(f"[OK] 设备: {serial}")

    pid = args.pid
    candidates = [pid] if pid else []
    bundle = args.bundle
    if pid:
        rc, table, _ = hdc.shell('ps -ef')
        found = False
        pid_col = 1
        for line in table.splitlines():
            fields = line.split()
            if 'PID' in fields:
                pid_col = fields.index('PID')
            elif len(fields) > pid_col and fields[pid_col] == str(pid):
                found = True
                break
        if rc or not found:
            out('状态: NO_PID — 未能在进程列表确认指定 PID，请检查设备、权限及进程。')
            print('\n'.join(lines))
            return 2
    if not pid:
        try:
            pid, candidates, pid_note = resolve_pid(hdc, bundle)
            if pid_note:
                out(f"[WARN] {pid_note}")
        except RuntimeError as e:
            out(f"[FAIL] {e}")
            out("状态: NO_PID — 设备已连接，但目标应用进程不存在。")
            out("下一步：先启动应用并停留在目标页面，再重跑本预检；仍找不到就用 --pid 直接指定。")
            for l in lines:
                print(l)
            return 2

    # 包名与 debug 状态
    debug_type = "未知"
    if not bundle:
        # 由 PID 反查 bm dump 比较麻烦；只用 --bundle 才能确认 debug 签名
        out("[WARN] 未提供 --bundle，无法自动确认调试签名；--mem-smaps/--mem-jsheap 可能被拒绝。")
    else:
        rc, dump, err = hdc.shell(["bm", "dump", "-n", bundle], timeout=30)
        m = re.search(r'"appProvisionType"\s*:\s*"([^"]+)"', dump)
        debug_type = m.group(1) if m else "未知"
    if bundle:
        if debug_type == "debug":
            out('[OK] 调试签名: appProvisionType = "debug"（可用 --mem-smaps 与堆快照）')
        elif debug_type == "release":
            out('[WARN] 调试签名: appProvisionType = "release"（--mem-smaps/--mem-jsheap 会被拒绝；只能拿 --mem 分类）')
        else:
            out('[WARN] 调试签名: 未能确认 appProvisionType（可能包名不对/无权限）；采集时若 smaps 失败按降级处理。')

    # 可选工具
    for tool, why in (("rawheap_translator", "解析 .rawheap 堆快照"), ("devecocli", "堆快照引用链/原生 trace 分析")):
        p = shutil.which(tool)
        out(f"[{'OK' if p else '--'}] {tool}: {p or '未找到'}" + ("" if p else f"（可选，仅在需要{why}时用）"))

    out("")
    if len(candidates) > 1:
        out(f"[INFO] 多个进程: {', '.join(str(x) for x in candidates)}（多进程应用需逐个分析）")
    out(f"[OK] 目标 PID: {pid}")
    out("")
    if debug_type == "debug":
        out("状态: READY_FULL — 可做完整占用 + 堆快照 + 泄漏趋势。")
    else:
        out("状态: READY_PARTIAL — 只能保证 hidumper --mem 分类；映射级/堆快照可能失败，失败时如实写“不可用”。")
    out("下一步（复制执行；S 是脚本目录）：")
    out(f"  S={shlex.quote(here)}")
    target = shlex.join(['--serial', serial, '--hdc', hdc_path] + (['--bundle', bundle] if bundle else []))
    out(f'  python3 "$S/collect_mem.py" {target} --pid {pid} --out /tmp/mem-before')
    out(f'  python3 "$S/leak_watch.py" {target} --pid {pid} --samples 10 --interval 5 --out /tmp/leakwatch')
    out("  # 采集完成后生成常驻优化清单：")
    out('  python3 "$S/resident_advisor.py" /tmp/mem-before/mem.json --out /tmp/resident-plan.md')
    for c in candidates[1:]:
        out(f'  # 其他进程 PID {c}: python3 "$S/collect_mem.py" {target} --pid {c} --out /tmp/mem-{c}')
    out("")
    out("按 RUNBOOK.md 第 2 节读报告并交付；严禁编造未采集到的数字。")
    for l in lines:
        print(l)
    return 0


if __name__ == "__main__":
    sys.exit(main())
