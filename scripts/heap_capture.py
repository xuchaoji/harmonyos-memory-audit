"""仅接收本次 hidumper 导出后新增、大小稳定的 ArkTS 堆快照。"""

import re
import tempfile
import time
from pathlib import Path


_REMOTE = '/data/log/faultlog/temp'
_INTERVAL = 0.5


def _inventory(hdc, pid, timeout):
    # toybox ls -ln: mode links uid gid bytes date time name；只接受普通文件。
    rc, out, err = hdc.shell(['ls', '-ln', _REMOTE], timeout=timeout)
    if rc or err.strip():
        raise ValueError((err or out).strip()[:300] or f'ls rc={rc}')
    files = {}
    for line in out.splitlines():
        fields = line.split()
        if not fields or fields[0] == 'total':
            continue
        if len(fields) < 8 or not fields[4].isdigit():
            raise ValueError('无法确认快照目录清单：' + line[:200])
        name = fields[-1]
        if fields[0].startswith('-') and re.fullmatch(rf'jsheap-{int(pid)}-[A-Za-z0-9_.-]+', name):
            files[name] = int(fields[4])
    return files


def _check_envelope(path):
    # 只做低内存截断检查；完整格式由 analyze_heap 校验。
    with path.open('rb') as stream:
        head = stream.read(4096).lstrip()
        stream.seek(max(0, path.stat().st_size - 4096))
        tail = stream.read().rstrip()
    if not (head.startswith(b'{') and b'"snapshot"' in head and tail.endswith(b'}')):
        raise ValueError('快照格式异常或尚未写完')


def capture_heap(hdc, pid, rawdir, args, meta, notes):
    pulled = meta['jsheap_files'] = []
    timeout = max(1, args.timeout)
    try:
        before = _inventory(hdc, pid, timeout)
    except ValueError as exc:
        notes['jsheap_hint'] = f'导出前无法读取清单，为避免误取历史文件已跳过：{exc}'
        return

    cmd = ['hidumper', '--mem-jsheap', str(pid)]
    if args.jsheap_raw:
        cmd.append('--raw')
    rc, out, err = hdc.shell(cmd, timeout=max(timeout, 120))
    notes['jsheap_collect'] = {'rc': rc, 'out': out.strip()[:500], 'stderr': err.strip()[:500]}
    if rc:
        notes['jsheap_hint'] = f'hidumper 导出失败（rc={rc}），未拉取任何文件。'
        return

    # 等待整批线程文件连续三次清单一致；新增或增大的文件会重置计数。
    deadline = time.monotonic() + timeout
    previous, stable = {}, 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            notes['jsheap_hint'] = '等待新增快照稳定超时，未使用历史或未完成的文件。'
            return
        try:
            current = _inventory(hdc, pid, remaining)
        except ValueError as exc:
            notes['jsheap_hint'] = f'导出后读取快照清单失败：{exc}'
            return
        fresh = {k: v for k, v in current.items() if k not in before}
        stable = stable + 1 if fresh == previous else 0
        if fresh and all(fresh.values()) and stable >= 2:
            break
        previous = fresh
        time.sleep(max(0, min(_INTERVAL, deadline - time.monotonic())))

    for name, size in sorted(fresh.items()):
        try:
            with tempfile.TemporaryDirectory(dir=rawdir) as tmp:
                local = Path(tmp) / name
                rc, out, err = hdc.run(['file', 'recv', f'{_REMOTE}/{name}', str(local)], timeout=timeout)
                if rc:
                    raise ValueError((err or out).strip()[:300] or f'recv rc={rc}')
                if local.stat().st_size != size or _inventory(hdc, pid, timeout).get(name) != size:
                    raise ValueError('拉取前后文件大小不一致')
                if not args.jsheap_raw:
                    _check_envelope(local)
                local.replace(Path(rawdir) / name)
                pulled.append(name)
        except (OSError, ValueError) as exc:
            notes.setdefault('jsheap_pull_errors', []).append({'file': name, 'stderr': str(exc)[:300]})
    if len(pulled) != len(fresh):
        notes['jsheap_hint'] = f'{len(fresh) - len(pulled)} 个新增快照拉取或校验失败，详见 jsheap_pull_errors。'
