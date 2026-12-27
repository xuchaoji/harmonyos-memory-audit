import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import leak_watch as watch


def row(label, pss):
    return f'{label} {pss} 0 0 0 0 0 0\n'


class WatchTests(unittest.TestCase):
    def run_watch(self, dumps, starts=None, pids=None):
        start_iter = iter(starts) if starts is not None else None
        pid_iter = iter(pids) if pids is not None else None
        mem_iter = iter(dumps)

        def shell(command, timeout=None):
            if command == 'cat /proc/123/stat':
                start = next(start_iter) if start_iter else 500
                if start is None:
                    return 1, '', 'Permission denied'
                return 0, '123 (a ) b) S ' + '0 ' * 18 + str(start) + ' 0', ''
            if command == ['pidof', 'com.demo']:
                return 0, str(next(pid_iter)), ''
            self.assertEqual(command, ['hidumper', '--mem', '123'])
            dump = next(mem_iter)
            if isinstance(dump, BaseException):
                raise dump
            return (0, dump, '') if dump is not None else (124, '', 'timeout')

        with tempfile.TemporaryDirectory() as tmp:
            target = ['--bundle', 'com.demo'] if pids else ['--pid', '123']
            argv = ['watch', '--hdc', 'fake', '--serial', 'S', '--interval', '0',
                    '--samples', str(len(dumps)), '--out', tmp] + target
            with patch.object(sys, 'argv', argv), patch.object(watch.Hdc, 'shell', side_effect=shell), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = watch.main()
            data = json.loads((Path(tmp) / 'data.json').read_text(encoding='utf-8'))
            with (Path(tmp) / 'samples.csv').open(encoding='utf-8-sig') as stream:
                self.csv = list(csv.DictReader(stream))
            self.report = (Path(tmp) / 'report.md').read_text(encoding='utf-8')
            return rc, data

    def test_dynamic_categories(self):
        gl = row('GL', 1000)
        rc, data = self.run_watch([gl, gl + row('DMA', 500), gl, gl + row('DMA', 10)])
        self.assertEqual(rc, 0)
        self.assertEqual(data['categories']['DMA'], [0, 500, 0, 10])
        self.assertEqual([float(r['DMA']) for r in self.csv], [0, 500, 0, 10])
        self.assertEqual(data['analysis']['status'], 'NO_CLEAR_GROWTH')

    def test_broken_growth_never_classified(self):
        growth = [row('GL', i * 1000) for i in range(1, 5)]
        self.assertEqual(self.run_watch(growth)[1]['analysis']['status'], 'SUSPECTED_GROWTH')
        for failure in (None, 'Permission denied', KeyboardInterrupt()):
            with self.subTest(failure=failure):
                rc, data = self.run_watch(growth + [failure])
                self.assertNotEqual(rc, 0)
                self.assertTrue(data['meta']['broken'])
                self.assertEqual(data['analysis']['status'], 'INVALID_SEQUENCE')
                self.assertEqual(data['analysis']['suspects'], [])
                self.assertNotIn('疑似增长/泄漏', self.report)
                self.assertEqual(len(self.csv), 4)

    def test_pid_reused_during_sample(self):
        rc, data = self.run_watch([row('GL', 100)] * 2, starts=[500, 500, 500, 510])
        self.assertNotEqual(rc, 0)
        self.assertEqual(data['totals'], [100])
        self.assertIn('启动时间', data['note'])

    def test_bundle_pid_changed(self):
        rc, data = self.run_watch([row('GL', 100)] * 2, pids=[123, 456])
        self.assertNotEqual(rc, 0)
        self.assertEqual(data['totals'], [100])

    def test_no_stat_fallback(self):
        dumps = [row('GL', 100)] * 2
        rc, data = self.run_watch(dumps, starts=[None] * 4, pids=[123] * 5)
        self.assertEqual(rc, 0)
        self.assertEqual(data['analysis']['status'], 'INSUFFICIENT_DATA')
        self.assertIn('仅按包名', self.report)
        rc, data = self.run_watch(dumps, starts=[None])
        self.assertNotEqual(rc, 0)
        self.assertEqual(data['totals'], [])

    def test_invalid_arguments(self):
        for option, value in [('--samples', '1'), ('--interval', '-1'), ('--interval', 'nan'),
                              ('--threshold-kb', '0'), ('--threshold-kb', 'inf'),
                              ('--timeout', '0'), ('--pid', '-1'), ('--bundle', 'a b')]:
            with self.subTest(option=option, value=value), redirect_stderr(io.StringIO()), \
                    patch.object(sys, 'argv', ['watch', '--pid', '123', option, value]), \
                    self.assertRaises(SystemExit) as exc:
                watch.main()
            self.assertEqual(exc.exception.code, 2)
