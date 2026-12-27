import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import heap_capture


OLD = 'jsheap-42-1-old'
NEW = 'jsheap-42-1-new'
BODY = b'{"snapshot":{},"nodes":[]}'


class FakeHdc:
    def __init__(self, inventories, body=BODY, export_rc=0):
        self.inventories = list(inventories)
        self.body = body
        self.export_rc = export_rc
        self.commands = []
        self.received = []

    def shell(self, cmd, timeout):
        if cmd[0] == 'hidumper':
            self.commands.append(cmd)
            return self.export_rc, '', ''
        files = self.inventories[0]
        if len(self.inventories) > 1:
            self.inventories.pop(0)
        if files is None:
            return 0, 'Permission denied', ''
        listing = '\n'.join(f'-rw------- 1 0 0 {n} 2026-01-01 10:00 {k}' for k, n in files.items())
        return 0, listing, ''

    def run(self, cmd, timeout):
        self.received.append(Path(cmd[2]).name)
        Path(cmd[3]).write_bytes(self.body)
        return 0, '', ''


class CaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.meta, self.notes = {}, {}

    def capture(self, hdc, raw=False):
        args = SimpleNamespace(timeout=4, jsheap_raw=raw)
        clock = [0.0]

        def advance(seconds):
            clock[0] += seconds

        with patch.object(heap_capture, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=advance)):
            heap_capture.capture_heap(hdc, 42, self.root, args, self.meta, self.notes)
        return self.meta['jsheap_files']

    def test_growth_old_and_other_pid(self):
        hdc = FakeHdc([{OLD: 9}, {}, {NEW: 0}, {NEW: 5},
                       {OLD: 15, NEW: len(BODY), 'jsheap-420-1-new': 5}])
        self.assertEqual(self.capture(hdc), [NEW])
        self.assertEqual(hdc.received, [NEW])
        self.assertEqual((self.root / NEW).read_bytes(), BODY)

    def test_no_new_file_times_out(self):
        hdc = FakeHdc([{OLD: 9}])
        self.assertEqual(self.capture(hdc), [])
        self.assertIn('超时', self.notes['jsheap_hint'])
        self.assertFalse(hdc.received)

    def test_invalid_baseline_skips_export(self):
        hdc = FakeHdc([None])
        self.assertEqual(self.capture(hdc), [])
        self.assertFalse(hdc.commands)

    def test_failed_export_skips_pull(self):
        hdc = FakeHdc([{}, {NEW: len(BODY)}], export_rc=1)
        self.assertEqual(self.capture(hdc), [])
        self.assertFalse(hdc.received)

    def test_invalid_download_does_not_replace_local_file(self):
        (self.root / NEW).write_bytes(BODY)
        for body in [b'bad', b'x' * len(BODY)]:
            self.assertEqual(self.capture(FakeHdc([{}, {NEW: len(BODY)}], body)), [])
            self.assertEqual((self.root / NEW).read_bytes(), BODY)
            self.assertEqual(list(self.root.iterdir()), [self.root / NEW])

    def test_growth_during_transfer(self):
        hdc = FakeHdc([{}] + [{NEW: len(BODY)}] * 3 + [{NEW: 999}])
        self.assertEqual(self.capture(hdc), [])
        self.assertFalse((self.root / NEW).exists())

    def test_raw_multiple_threads(self):
        names = [f'jsheap-42-{i}-new.rawheap' for i in range(7)]
        hdc = FakeHdc([{}, dict.fromkeys(names, 3)], b'raw')
        self.assertEqual(self.capture(hdc, raw=True), names)
        self.assertIn('--raw', hdc.commands[0])
