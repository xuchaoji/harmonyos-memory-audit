"""同一设备、同一次进程清单的逐进程快照。只汇总可比口径。"""
import copy
import json
import shutil
from datetime import datetime
from pathlib import Path

if __package__:
    from . import collect_mem as c
else:
    import collect_mem as c


def discover(hdc, bundle):
    # pidof 通常只给主进程，不能在命中后跳过 ps。
    primary = c.pidof(hdc, bundle)
    rc, out, _ = hdc.shell('ps -ef')
    targets = c.parse_processes(out, bundle) if not rc else {}
    incomplete = not targets or any(pid not in targets for pid in primary)
    for pid in primary:
        targets.setdefault(pid, bundle)
    return targets, incomplete


def identity(hdc, bundle, pid, name):
    rc, out, _ = hdc.shell('ps -ef')
    current = c.parse_processes(out, bundle) if not rc else {}
    if current.get(pid) != name:
        if current or name != bundle or pid not in c.pidof(hdc, bundle):
            raise RuntimeError('进程名或 PID 变化，或无法核验进程')
    rc, out, _ = hdc.shell(f'cat /proc/{pid}/stat')
    fields = out.rpartition(')')[2].split()
    if not rc and out.startswith(f'{pid} (') and len(fields) > 19 and fields[19].isdigit():
        return int(fields[19])
    return None


def collect_one(args, hdc, root, pid, name):
    row = {'pid': pid, 'name': name, 'capture_status': 'FAILED'}
    try:
        ticks = identity(hdc, args.bundle, pid, name)
        row['start_ticks'] = ticks
        child = copy.copy(args)
        child.serial, child.pid, child.all_processes = hdc.serial, pid, False
        directory = root / f'pid-{pid}'
        child.out = str(directory)
        meta, notes = c.collect(child, child.out)
        if identity(hdc, args.bundle, pid, name) != ticks:
            raise RuntimeError('进程启动时间变化或无法复核，可能发生 PID 复用')
        meta.update(process_name=name, start_ticks=ticks)
        payload = c.write_capture(child, child.out, meta, notes)
        summary = payload['summary']
        row['directory'] = directory.name
        if summary['capture_status'] == 'FAILED':
            raise RuntimeError('无有效 PSS')
        for key in ('capture_status', 'total_pss_kb', 'total_uss_kb', 'metric_sources'):
            row[key] = summary[key]
        cats = row['categories_kb'] = {}
        for item in payload['hidumper_categories']:
            if not item['is_sub']:
                label = item['label']
                cats[label] = cats.get(label, 0) + item['pss']
    except (OSError, RuntimeError, ValueError) as exc:
        row.update(capture_status='FAILED', error=str(exc))
    return row


def summarize(rows, incomplete, warnings):
    valid = [r for r in rows if r['capture_status'] != 'FAILED']
    covered = bool(valid) and len(valid) == len(rows) and not incomplete
    if len(valid) != len(rows):
        warnings.append('部分进程失败，不把其余进程的小计作为应用合计。')
    weak = any(r['start_ticks'] is None for r in valid)
    if weak:
        warnings.append('部分启动时间不可读，只核验进程名及 PID，不能排除同名 PID 复用。')
    result = {'discovered': len(rows), 'valid': len(valid), 'metric_sources': {}, 'subtotals': {}}
    for key in ('total_pss_kb', 'total_uss_kb'):
        groups = result['subtotals'][key] = {}
        for row in valid:
            source = row['metric_sources'].get(key)
            if not source or row[key] is None:
                continue
            group = groups.setdefault(source, {'pids': [], 'kb': 0})
            group['pids'].append(row['pid'])
            group['kb'] += row[key]
        result[key] = result['metric_sources'][key] = None
        if covered and len(groups) == 1:
            source, group = next(iter(groups.items()))
            if len(group['pids']) == len(valid):
                result[key] = group['kb']
                result['metric_sources'][key] = source
        if valid and result[key] is None:
            warnings.append(f'{key} 覆盖不全或来源不同，仅按来源展示小计。')
    cats = result['category_subtotals'] = {}
    for row in valid:
        for label, value in row['categories_kb'].items():
            item = cats.setdefault(label, {'pids': [], 'kb': 0})
            item['pids'].append(row['pid'])
            item['kb'] += value
    result['categories_kb'] = {k: v['kb'] if covered and len(v['pids']) == len(rows) else None
                               for k, v in cats.items()}
    complete = covered and not weak and all(r['capture_status'] == 'COMPLETE' for r in valid)
    result['capture_status'] = ('FAILED' if not valid else 'COMPLETE' if complete and
                                all(result['metric_sources'].values()) else 'PARTIAL')
    return result


def render(data):
    s = data['summary']
    lines = [f"# 多进程内存：{data['bundle']}", '',
             f"设备：{data['serial']}；时间：{data['created_at']}；状态：{s['capture_status']}；有效进程 {s['valid']}/{s['discovered']}",
             '', '| PID | 进程 | 状态 | PSS | USS | 失败原因 |', '|---:|---|---|---:|---:|---|']
    for r in data['processes']:
        lines.append(f"| {r['pid']} | {c.md_escape(r['name'])} | {r['capture_status']} | "
                     f"{c.fmt_kb(r.get('total_pss_kb'))} | {c.fmt_kb(r.get('total_uss_kb'))} | "
                     f"{c.md_escape(r.get('error', '-'))} |")
    lines.extend(['', f"应用合计：PSS {c.fmt_kb(s['total_pss_kb'])}；USS {c.fmt_kb(s['total_uss_kb'])}。- 表示不可用。", ''])
    for key, groups in s['subtotals'].items():
        for source, g in groups.items():
            lines.append(f"- {key} 小计（{source}，PID {g['pids']}）：{c.fmt_kb(g['kb'])}")
    lines.extend(['', '## hidumper 主分类', '', '| 分类 | 覆盖 PID | 已观测小计 | 合计 |', '|---|---|---:|---:|'])
    for name, g in s['category_subtotals'].items():
        lines.append(f"| {c.md_escape(name)} | {g['pids']} | {c.fmt_kb(g['kb'])} | {c.fmt_kb(s['categories_kb'][name])} |")
    lines.extend(['', '## 限制', ''] + ['- ' + msg for msg in data['warnings']])
    return '\n'.join(lines) + '\n'


def run_multi(args):
    now = datetime.now()
    root = Path(args.out or f'multi-{args.bundle}-{now:%Y%m%d-%H%M%S}').absolute()
    root.mkdir(parents=True, exist_ok=True)
    warnings = ['仅识别可见的精确包名和包名:子进程；独立命名的服务可能未纳入。',
                '逐进程采样非同时快照。PSS 对共享页按比例分摊，USS 只计私有页；图形/共享缓冲可能重复，分类与总量不可相加。']
    rows = []
    serial, incomplete = args.serial, True
    try:
        path = args.hdc or shutil.which('hdc')
        if not path:
            raise RuntimeError('找不到 hdc')
        hdc = c.Hdc(path, None, args.timeout)
        serial = hdc.serial = c.resolve_serial(hdc, serial)
        targets, incomplete = discover(hdc, args.bundle)
        if not targets:
            raise RuntimeError('未找到可核验的目标进程')
        if incomplete:
            warnings.append('ps 清单缺失或与 pidof 不一致，不能保证覆盖所有进程。')
        for pid, name in targets.items():
            rows.append(collect_one(args, hdc, root, pid, name))
        final, degraded = discover(hdc, args.bundle)
        if final != targets or (degraded and not incomplete):
            incomplete = True
            warnings.append('结束时进程清单变化或不可核验，应用合计无效。')
    except (OSError, RuntimeError) as exc:
        incomplete = True
        warnings.append(str(exc))
    summary = summarize(rows, incomplete, warnings)
    data = {'created_at': now.isoformat(timespec='seconds'), 'bundle': args.bundle, 'serial': serial,
            'processes': rows, 'summary': summary, 'warnings': warnings}
    (root / 'multi.json').write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    (root / 'report.md').write_text(render(data), encoding='utf-8')
    print(f"多进程采集：{summary['capture_status']}，有效 {summary['valid']}/{len(rows)}；输出目录：{root}")
    return 0 if summary['valid'] else 2
