import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import gc_compare as gc
from leak_watch import analyze_series


class TrendTests(unittest.TestCase):
    def test_warmup_and_plateau(self):
        values = [100, 6000, 6100, 6100, 6040]
        for warmup, phase in [(0, 'PLATEAU'), (1, 'WARMUP'), (2, 'INSUFFICIENT_DATA')]:
            a = analyze_series(range(5), values, {'GL': values}, warmup=warmup)
            self.assertEqual(a['total']['phase'], phase)
            self.assertEqual(a['metrics']['GL']['phase'], phase)
            self.assertFalse(a['suspects'])

    def test_recovery(self):
        a = analyze_series(range(5), [1000, 3000, 6000, 4500, 1500], {})
        self.assertEqual(a['total']['phase'], 'RECOVERABLE')
        self.assertAlmostEqual(a['total']['recovery_ratio'], .9)

    def test_rate_uses_real_elapsed_seconds(self):
        for minimum, phase in [(90, 'GROWING'), (110, 'NO_CLEAR_GROWTH')]:
            a = analyze_series(['00:00:00'] * 4, [100, 300, 1100, 3100], {},
                               elapsed_seconds=[0, 2, 10, 30], min_slope_kb_s=minimum)
            self.assertAlmostEqual(a['total']['slope_kb_per_second'], 100)
            self.assertEqual(a['total']['phase'], phase)


class GcTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def compare(self, gc_result=(0, 'success', ''), starts=(10, 10, 10, 10)):
        original = gc.run_script

        def simulate(script, *args):
            if script == 'diff_mem.py':
                return original(script, *args)
            self.assertEqual(script, 'collect_mem.py')
            folder = args[args.index('--out') + 1]
            folder.mkdir()
            value = 5000 if folder.name == 'before' else 3000
            (folder / 'hidumper_mem.txt').write_text(f'GL {value} 0 0 0 0 0 0')
            return original(script, '--offline', folder, '--out', folder)

        argv = ['gc_compare', '--bundle', 'com.demo', '--pid', '123', '--hdc', 'mock',
                '--serial', 'S', '--out', str(self.root), '--timeout', '10']
        with patch.object(sys, 'argv', argv), patch.object(gc, 'run_script', side_effect=simulate), \
                patch.object(gc, 'resolve_pid', return_value=(123, [123], '')), \
                patch.object(gc, 'process_start', side_effect=starts), \
                patch.object(gc.Hdc, 'shell', return_value=gc_result) as shell, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = gc.main()
            shell.assert_called_once_with(['hidumper', '--mem-jsheap', '123', '--gc'], timeout=10)
            return rc

    def test_report_and_diff(self):
        self.assertEqual(self.compare(), 0)
        data = json.loads((self.root / 'diff.json').read_text(encoding='utf-8'))
        self.assertEqual(data['totals'][0]['delta_kb'], -2000)
        self.assertIn('GC 前', (self.root / 'report.md').read_text(encoding='utf-8'))

    def test_failed_gc(self):
        self.assertEqual(self.compare(gc_result=(0, 'Permission denied', '')), 2)
        self.assertFalse((self.root / 'after').exists())
        self.assertFalse((self.root / 'report.md').exists())

    def test_pid_reused_after_gc(self):
        self.assertEqual(self.compare(starts=(10, 10, 20)), 2)
        self.assertFalse((self.root / 'after').exists())
