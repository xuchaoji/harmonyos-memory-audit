#!/usr/bin/env python3
"""统一调度本地审计脚本。每次运行使用空目录，不自动触发 GC、导出堆或上传数据。"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
MODES = ('quick', 'resident', 'leak', 'heap', 'graph', 'compare', 'full', 'offline', 'gc', 'static', 'multi')


def options(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode', choices=MODES, default='full')
    p.add_argument('--out', type=Path, help='新目录或空目录')
    p.add_argument('--bundle')
    p.add_argument('--pid', type=int)
    p.add_argument('--serial')
    p.add_argument('--hdc')
    p.add_argument('--offline', type=Path, help='原始采集目录（免 HDC）')
    p.add_argument('--source', type=Path, help='静态扫描源码目录')
    p.add_argument('--before', type=Path, help='基线 mem.json 或堆快照')
    p.add_argument('--after', type=Path, help='对比 mem.json 或堆快照')
    p.add_argument('--budget-mb', type=float)
    p.add_argument('--target-id', type=int)
    p.add_argument('--low-memory', action='store_true')
    p.add_argument('--samples', type=int)
    p.add_argument('--interval', type=float)
    p.add_argument('--warmup', type=int)
    p.add_argument('--scenario')
    p.add_argument('--pdf', action='store_true', help='将合并报告另存为 PDF')
    a = p.parse_args(argv)
    m = a.mode
    allowed = {'offline': ('offline', 'quick', 'resident', 'full'), 'source': ('static', 'full'),
               'before': ('compare', 'resident', 'heap', 'graph'), 'after': ('compare', 'resident', 'heap'),
               'budget_mb': ('resident', 'full', 'offline'), 'target_id': ('graph',),
               'samples': ('leak',), 'interval': ('leak',), 'warmup': ('leak',), 'scenario': ('leak',)}
    for key, modes in allowed.items():
        if getattr(a, key) is not None and m not in modes:
            p.error(f'--{key.replace("_", "-")} 不适用于 {m}')
    if a.low_memory and m != 'heap':
        p.error('--low-memory 仅支持 heap 统计，图分析需加载引用关系')
    if m == 'offline' and not a.offline:
        p.error('需要 --offline DIR')
    if m == 'static' and not a.source:
        p.error('需要 --source DIR')
    if m in ('compare', 'heap', 'graph') and not a.before:
        p.error('需要 --before FILE')
    if m == 'compare' and not a.after:
        p.error('需要 --after FILE')
    if a.before and a.offline:
        p.error('--before 与 --offline 互斥')
    for path in (a.before, a.after):
        if path and not path.is_file():
            p.error(f'文件不存在：{path}')
    for path in (a.offline, a.source):
        if path and not path.is_dir():
            p.error(f'目录不存在：{path}')
    a.live = not (a.before or a.offline or m == 'static')
    if a.live and not (a.bundle or a.pid):
        p.error('在线模式需要 --bundle 或 --pid')
    if not a.live and any(x is not None for x in (a.bundle, a.pid, a.hdc, a.serial)):
        p.error('离线分析不接受设备参数')
    if m == 'multi' and (not a.bundle or a.pid is not None):
        p.error('multi 需要 --bundle，不能指定 --pid')
    return a


def flags(a, *keys):
    result = []
    for k in keys:
        if getattr(a, k) is not None:
            result.extend(['--' + k.replace('_', '-'), str(getattr(a, k))])
    return result


class Audit:
    def __init__(self, args, root):
        self.args = args
        self.root = root
        self.steps = []
        self.reports = []
        self.status = 'COMPLETE'

    def run(self, name, args, report=None, data=None):
        log = self.root / (name + '.log')
        step = {'name': name, 'log': log.name}
        self.steps.append(step)
        print(f'[{name}]', file=sys.stderr, flush=True)
        with log.open('wb') as stream:
            proc = subprocess.run([sys.executable, '-B', str(HERE / (name + '.py')), *map(str, args)],
                                  stdout=stream, stderr=subprocess.STDOUT)
        step['exit_code'] = proc.returncode
        if report and report.is_file():
            self.reports.append(report)
            step['report'] = str(report.relative_to(self.root))
        if data and data.is_file():
            step['data'] = str(data.relative_to(self.root))
        if proc.returncode or (report and not report.is_file()) or (data and not data.is_file()):
            raise RuntimeError(f'{name} 失败或产物缺失，详见 {log.name}')

    def analyze(self, name, inputs):
        report, data = (self.root / (name + ext) for ext in ('.md', '.json'))
        self.run(name, [*inputs, '--out', report, '--json', data], report, data)
        return data

    def execute(self):
        a, m = self.args, self.args.mode
        device = flags(a, 'bundle', 'pid', 'serial', 'hdc')
        if a.live:
            self.run('preflight', device)
        if m in ('quick', 'resident', 'full', 'offline', 'multi') and not a.before:
            folder = self.root / 'snapshot'
            multi = m == 'multi'
            data = folder / ('multi.json' if multi else 'mem.json')
            cmd = device + flags(a, 'offline') + (['--all-processes'] if multi else [])
            if m == 'quick' and a.live:
                cmd.append('--quick')
            self.run('collect_mem', [*cmd, '--out', folder], folder / 'report.md', data)
            self.status = json.loads(data.read_text(encoding='utf-8'))['summary']['capture_status']
            if self.status not in ('COMPLETE', 'PARTIAL'):
                raise RuntimeError('无有效快照')
        if m in ('resident', 'full', 'offline'):
            inputs = [a.before or data, *flags(a, 'budget_mb')]
            if a.after:
                inputs.extend(['--peak', a.after])
            self.analyze('resident_advisor', inputs)
        if a.source:
            scan = self.analyze('scan_patterns', [a.source.resolve(), '--min-severity', 'medium'])
            coverage = json.loads(scan.read_text(encoding='utf-8'))
            if not coverage['files_scanned'] or coverage['skipped']:
                self.status = 'PARTIAL'
        if m == 'compare':
            diff = self.analyze('diff_mem', [a.before, a.after])
            if json.loads(diff.read_text(encoding='utf-8'))['warnings']:
                self.status = 'PARTIAL'
        if m == 'heap':
            self.analyze('analyze_heap', [a.before] + ([a.after] if a.after else []) +
                         (['--low-memory'] if a.low_memory else []))
        if m == 'graph':
            self.analyze('heap_graph', [a.before, *flags(a, 'target_id')])
        if m in ('gc', 'leak'):
            folder = self.root / m
            data = folder / ('diff.json' if m == 'gc' else 'data.json')
            self.run('gc_compare' if m == 'gc' else 'leak_watch',
                     [*device, *flags(a, 'samples', 'interval', 'warmup', 'scenario'), '--out', folder],
                     folder / 'report.md', data)
            if m == 'leak':
                result = json.loads(data.read_text(encoding='utf-8'))['analysis']['status']
                self.steps[-1]['analysis_status'] = result
                if result == 'INSUFFICIENT_DATA':
                    self.status = 'PARTIAL'

    def report(self, error):
        path = self.root / 'report.md'
        with path.open('w', encoding='utf-8') as out:
            out.write(f'# HarmonyOS 内存审计 · {self.args.mode}\n\n执行状态：{self.status}\n\n')
            if not self.args.live:
                out.write('本次仅分析已有数据或源码，未做运行时验证。\n\n')
            if error:
                out.write(f'> {error}，不可将不完整结果作为验收依据。\n\n')
            for item in self.reports:
                out.write(f'来源：`{item.relative_to(self.root)}`\n\n')
                with item.open(encoding='utf-8') as src:
                    for line in src:
                        out.write(line)
                out.write('\n\n')
        return path


def main(argv=None):
    a = options(argv)
    root = (a.out or Path(datetime.now().strftime('audit-%Y%m%d-%H%M%S-%f'))).resolve()
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if any(root.iterdir()):
            raise ValueError('请使用空输出目录，避免混入旧数据')
        audit = Audit(a, root)
        error = None
        try:
            audit.execute()
            report = audit.report(None)
            if a.pdf:
                pdf = root / 'report.pdf'
                audit.run('render_pdf', [report, '--out', pdf])
                if not pdf.is_file() or not pdf.stat().st_size:
                    raise RuntimeError('没有生成 PDF')
        except (RuntimeError, OSError, ValueError, KeyError, KeyboardInterrupt) as exc:
            audit.status = 'FAILED'
            error = str(exc) or '用户中断'
            audit.report(error)
            print(error, file=sys.stderr)
        result = {'schema_version': 1, 'mode': a.mode, 'status': audit.status, 'error': error,
                  'steps': audit.steps, 'report': 'report.md', 'live': a.live}
        (root / 'audit.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'{audit.status}: {root}')
        return 2 if error else 0
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == '__main__':
    os.umask(0o077)
    sys.exit(main())
