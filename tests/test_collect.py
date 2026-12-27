import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import collect_mem as c


class CollectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def collect(self, files, code=0):
        for name, text in files.items():
            (self.root / name).write_text(text, encoding='utf-8')
        result = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'collect_mem.py'),
                                 '--offline', str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads((self.root / 'memreport/mem.json').read_text(encoding='utf-8'))['summary']

    def test_permission_denied(self):
        s = self.collect({'hidumper_mem.txt': 'Permission denied'}, 2)
        self.assertEqual(s['capture_status'], 'FAILED')
        self.assertIsNone(s['total_pss_kb'])
        self.assertIsNone(s['swap_pss_kb'])

    def test_reject_failed_command_and_stale_output(self):
        old = self.root / 'memreport/raw'
        old.mkdir(parents=True)
        (old / 'proc_smaps_rollup.txt').write_text('Pss: 123 kB')
        self.collect({'hidumper_mem.txt': 'GL 99 0 0 0 0 0 0',
                      'notes.json': '{"hidumper_mem.txt":{"rc":1}}'}, 2)

    def test_category_fallback(self):
        s = self.collect({'hidumper_mem.txt': 'GL 10000 0 0 100 900 0 250\n'
                          'Total: 10000 0 0 100 900 0 250\njemalloc heap 500 0 0 0 0 0 0'})
        self.assertEqual(s['capture_status'], 'PARTIAL')
        self.assertEqual(s['total_pss_kb'], 10000)
        self.assertEqual(s['total_uss_kb'], 1000)
        self.assertEqual(s['swap_pss_kb'], 250)

    def test_preserve_zero_and_sources(self):
        s = self.collect({'hidumper_mem.txt': 'GL 100 0 0 0 1 0 3',
                          'proc_smaps_rollup.txt': 'Pss: 22 kB\nSwapPss: 0 kB',
                          'hidumper_smaps.txt': '200 55 50 0 0 20 30 0 3 1 FilePage .so /a.so'})
        self.assertEqual(s['capture_status'], 'COMPLETE')
        self.assertEqual(s['total_pss_kb'], 22)
        self.assertEqual(s['total_rss_kb'], 55)
        self.assertEqual(s['mapped_pss_kb'], 50)
        self.assertEqual(s['hidumper_pss_kb'], 100)
        self.assertEqual(s['swap_pss_kb'], 0)
        self.assertEqual(s['metric_sources']['swap_pss_kb'], 'smaps_rollup')

    def test_partial_smaps(self):
        s = self.collect({'proc_smaps.txt': '1000-2000 rw-p 0000 00:00 0 [heap]\nPss: 1 kB'})
        self.assertIsNone(s['total_uss_kb'])
        self.assertIsNone(s['total_rss_kb'])
        self.assertEqual(s['total_pss_kb'], 1)

    def test_pid_fallback(self):
        hdc = Mock()
        hdc.shell.side_effect = [(0, 'error code 2', ''), (0, 'UID PID PPID CMD\n'
                                 '10050 2000 1 com.demo2\n10050 333 1 com.demo:worker\n'
                                 '10050 2345 1 com.demo --flag', '')]
        self.assertEqual(c.resolve_pid(hdc, 'com.demo')[:2], (2345, [2345, 333]))
