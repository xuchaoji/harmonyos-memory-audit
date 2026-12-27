import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import collect_mem as c


class MultiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ps = ('UID PID PPID CMD\n100 30 1 com.demo:worker --data\n'
                   '100 20 1 com.demo\n100 50 1 com.demo2\n100 60 1 other com.demo\n')
        self.reuse = self.denied = self.mixed = self.empty = False
        self.ticks = 0
        self.calls = []

    def shell(self, cmd, timeout=None):
        self.calls.append(str(cmd))
        if cmd == ['pidof', 'com.demo']:
            return 0, '' if self.empty else '20', ''
        if cmd == 'ps -ef':
            return 0, self.ps, ''
        if isinstance(cmd, str) and cmd.endswith('/stat'):
            pid = cmd.split('/')[2]
            if self.reuse and pid == '30':
                self.ticks += 1
            return 0, f'{pid} (has ) spaces) S ' + '0 ' * 18 + str(50 + self.ticks), ''
        if isinstance(cmd, list) and cmd[:2] == ['hidumper', '--mem']:
            if self.denied and cmd[2] == '30':
                return 1, '', 'denied'
            return 0, f'GL {cmd[2]} 0 0 0 10 0 0\n' + ('DMA 10 0 0 0 1 0 0' if cmd[2] == '30' else ''), ''
        if isinstance(cmd, list) and cmd[:2] == ['hidumper', '--mem-smaps']:
            if cmd[2] == '30' and (self.denied or self.mixed):
                return 1, '', 'denied'
            return 0, f'100 55 {cmd[2]} 0 0 10 5 0 0 1 FilePage .so /a.so', ''
        return 1, '', 'not supported'

    def run_cli(self, expected=0, quick=False):
        argv = ['collect_mem.py', '--all-processes', '--bundle', 'com.demo', '--serial', 'X',
                '--hdc', 'fake', '--out', str(self.root)]
        if quick:
            argv.append('--quick')
        with patch.object(sys, 'argv', argv), patch.object(c.Hdc, 'shell', self.shell), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(c.main(), expected)
        self.assertIn('共享', (self.root / 'report.md').read_text(encoding='utf-8'))
        return json.loads((self.root / 'multi.json').read_text(encoding='utf-8'))

    def test_find_children_with_main_pidof(self):
        data = self.run_cli()
        self.assertEqual([r['pid'] for r in data['processes']], [20, 30])
        self.assertTrue((self.root / 'pid-30/mem.json').exists())
        s = data['summary']
        self.assertEqual(s['capture_status'], 'COMPLETE')
        self.assertEqual((s['total_pss_kb'], s['total_uss_kb']), (50, 30))
        self.assertEqual(s['categories_kb'], {'GL': 50, 'DMA': None})
        self.assertEqual(s['category_subtotals']['DMA']['pids'], [30])

    def test_quick(self):
        data = self.run_cli(quick=True)
        self.assertEqual(data['summary']['total_pss_kb'], 60)
        self.assertFalse(any('--show-' in x or '--mem-smaps' in x or x.endswith('/smaps') for x in self.calls))
        self.assertIn('cat /proc/30/smaps_rollup', self.calls)

    def test_mixed(self):
        self.mixed = True
        s = self.run_cli()['summary']
        self.assertEqual(s['capture_status'], 'PARTIAL')
        self.assertIsNone(s['total_pss_kb'])
        self.assertEqual(len(s['subtotals']['total_pss_kb']), 2)
        self.assertEqual(s['categories_kb']['GL'], 50)

    def test_reused_pid(self):
        self.reuse = True
        data = self.run_cli()
        self.assertIn('复用', data['processes'][1]['error'])
        self.assertIsNone(data['summary']['total_pss_kb'])
        self.assertFalse((self.root / 'pid-30/mem.json').exists())

    def test_failed_child(self):
        self.denied = True
        s = self.run_cli()['summary']
        self.assertEqual(s['valid'], 1)
        self.assertIsNone(s['total_uss_kb'])
        self.assertIsNone(s['categories_kb']['GL'])

    def test_no_ps(self):
        self.ps = ''
        s = self.run_cli()['summary']
        self.assertEqual(s['capture_status'], 'PARTIAL')
        self.assertIsNone(s['total_pss_kb'])

    def test_missing(self):
        self.ps, self.empty = '', True
        self.assertEqual(self.run_cli(2)['summary']['capture_status'], 'FAILED')

    def test_invalid_flags(self):
        for extra in ([], ['--bundle', 'com.demo', '--pid', '1'], ['--bundle', 'com.demo', '--offline', '.']):
            with patch.object(sys, 'argv', ['collect_mem.py', '--all-processes'] + extra), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                c.main()
            self.assertEqual(ctx.exception.code, 2)
