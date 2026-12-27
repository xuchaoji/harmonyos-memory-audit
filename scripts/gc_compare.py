#!/usr/bin/env python3
"""显式对同一进程触发一次 ArkTS GC，对比前后快照；不自动启动或重启应用。"""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from collect_mem import Hdc, resolve_serial, resolve_pid
from leak_watch import process_start


def run_script(script, *args):
    cmd = [sys.executable, str(Path(__file__).with_name(script)), *map(str, args)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'{script} 失败：{(result.stderr or result.stdout)[-500:]}')
    return result.stdout


def compare(args):
    root = args.out.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise RuntimeError('输出目录必须为空，避免混入旧报告')
    path = args.hdc or shutil.which('hdc')
    if not path:
        raise RuntimeError('找不到 hdc')
    hdc = Hdc(path, None, args.timeout)
    hdc.serial = resolve_serial(hdc, args.serial)
    pid = args.pid
    if args.bundle:
        default, candidates, _ = resolve_pid(hdc, args.bundle)
        if not pid and len(candidates) > 1:
            raise RuntimeError(f'存在多个进程，请明确 --pid：{candidates}')
        pid = pid or default
        if pid not in candidates:
            raise RuntimeError('指定 PID 与包名不匹配')
    start = process_start(hdc, pid)
    if start is None:
        raise RuntimeError('无法核验进程启动时间，不触发 GC')

    def verify():
        if process_start(hdc, pid) != start:
            raise RuntimeError('进程启动时间变化或无法复核，对比作废')

    def capture(stage):
        directory = root / stage
        bundle = ['--bundle', args.bundle] if args.bundle else []
        run_script('collect_mem.py', '--hdc', path, '--serial', hdc.serial, '--pid', pid,
                   '--timeout', args.timeout, '--out', directory, *bundle)
        verify()
        return directory / 'mem.json'

    before = capture('before')
    rc, out, err = hdc.shell(['hidumper', '--mem-jsheap', str(pid), '--gc'], timeout=args.timeout)
    response = (out + '\n' + err).strip()
    (root / 'gc.txt').write_text(f'rc={rc}\n{response}', encoding='utf-8')
    if rc or err.strip() or re.search(
            r'fail|error|denied|invalid|not (?:support|allow|permitted|found|debug)|unsupported|'
            r'unknown option|usage:|timeout|permission|失败|无权限|不支持', response, re.I):
        raise RuntimeError(f'GC 请求失败（rc={rc}）：{response[:300]}')
    verify()
    after = capture('after')
    diff = root / 'diff.json'
    md = run_script('diff_mem.py', before, after, '--json', diff)
    totals = json.loads(diff.read_text(encoding='utf-8'))['totals']
    if not any(row['metric'] == 'PSS' and row['delta_kb'] is not None for row in totals):
        raise RuntimeError('GC 前后 PSS 缺失或口径不同，不能对比')
    report = (f'# ArkTS GC 前后内存对比\n\nPID {pid}，启动时钟 {start}。'
              'GC 请求未报告失败，不证明回收已完成；单次差值不能证明泄漏或修复。\n\n' +
              md.replace('修复前', 'GC 前').replace('修复后', 'GC 后'))
    (root / 'report.md').write_text(report, encoding='utf-8')
    print(report)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--bundle', '-b')
    ap.add_argument('--pid', '-p', type=int)
    ap.add_argument('--serial', '-s')
    ap.add_argument('--hdc')
    ap.add_argument('--timeout', type=int, default=60, help='单条 HDC 命令超时秒数')
    ap.add_argument('--out', '-o', required=True, type=Path, help='空目录或新目录')
    args = ap.parse_args()
    if not args.bundle and not args.pid:
        ap.error('需要 --bundle 或 --pid')
    if args.bundle is not None and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.:-]*', args.bundle):
        ap.error('包名无效')
    if args.timeout <= 0 or (args.pid is not None and args.pid <= 0):
        ap.error('超时和 PID 必须为正整数')
    try:
        compare(args)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f'[错误] {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
