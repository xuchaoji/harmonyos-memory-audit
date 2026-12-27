import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import analyze_heap
import heap_stream


def data():
    return {
        'nodes': [0, 0, 1, 1024, 1, 1, 1, 3, 33, 0, 0, 2, 5, 12, 0, 0, 0, 7, 12, 0],
        'extension': [False, 1.3e-5, {'some': [None, '], {', True]}],
        'edges': [2, 1, 5],
        'strings': ['构造器|A', 'private content', 'B' * 128],
        'snapshot': {'node_count': 4, 'edge_count': 1, 'meta': {
            'node_fields': ['type', 'name', 'id', 'self_size', 'edge_count'],
            'node_types': [['object', 'string'], 'string', 'number', 'number', 'number'],
            'edge_fields': ['type', 'name_or_index', 'to_node']}}}


class StreamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def save(self, value, name='before.heapsnapshot'):
        path = self.root / name
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding='utf-8')
        return str(path)

    def cli(self, *args, code=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['analyze_heap', *args]), contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(analyze_heap.main(), code, stderr.getvalue())
        if code:
            self.assertIn('[错误]', stderr.getvalue())
            self.assertFalse(stdout.getvalue())
        return stdout.getvalue()

    def test_single_parity_chunk_boundaries(self):
        path = self.save(data())
        normal = json.loads(self.cli(path, '--format', 'json'))
        with patch.object(heap_stream, '_CHUNK', 17), patch('json.load', side_effect=AssertionError):
            streamed = json.loads(self.cli(path, '--low-memory', '--format', 'json'))
        self.assertEqual(streamed, normal)
        self.assertNotIn('private content', repr(streamed))
        self.assertEqual(streamed['total_self_bytes'], 1081)

    def test_dual_snapshot_json_and_markdown(self):
        before = self.save(data())
        after_data = data()
        after_data['strings'][0] = 'PageB'
        after_data['nodes'][8] = 1100
        after = self.save(after_data, 'after.heapsnapshot')
        arguments = [before, after, '--diff', '--format', 'json', '--top', '1']
        normal = json.loads(self.cli(*arguments))
        report = self.root / 'comparison.json'
        md = self.root / 'report.md'
        result = self.cli(*arguments, '--low-memory', '--json', str(report), '-o', str(md))
        self.assertEqual(json.loads(result), normal)
        self.assertEqual(json.loads(report.read_text(encoding='utf-8')), dict(normal, mode='diff'))
        self.assertEqual(len(normal['growth']), 2)
        self.assertEqual(len(normal['shrink']), 1)
        self.assertIn('增长排行', md.read_text(encoding='utf-8'))
        self.assertEqual(json.loads(self.cli(before, after, '--low-memory', '--format', 'json',
                                             '--min-delta-kb', '2'))['growth'], [])

    def test_empty_snapshot(self):
        obj = data()
        obj.update(nodes=[], strings=[], edges=[])
        obj['snapshot'].update(node_count=0, edge_count=0)
        args = [self.save(obj), '--format', 'json']
        self.assertEqual(json.loads(self.cli(*args)), json.loads(self.cli(*args, '--low-memory')))

    def test_invalid_structure(self):
        for k, value in [('nodes', [0, 0]), ('edges', [0, 1]), ('strings', [None]),
                         ('strings', []), ('nodes', [0, -1, 0, 0, 0]), ('nodes', [True]),
                         ('nodes', [1.2]), ('nodes', [1 << 65]), ('snapshot', {})]:
            with self.subTest(key=k, value=value):
                self.cli(self.save(dict(data(), **{k: value})), '--low-memory', code=2)
        for key, value in [('node_count', 5), ('edge_count', 2), ('node_count', False)]:
            obj = data()
            obj['snapshot'][key] = value
            self.cli(self.save(obj), '--low-memory', code=2)
        for i in (0, 1):
            obj = data()
            obj['nodes'][i] = 3
            self.cli(self.save(obj), '--low-memory', code=2)
        obj = data()
        obj['nodes'][4] = 2
        self.cli(self.save(obj), '--low-memory', code=2)

    def test_invalid_json_and_duplicate_fields(self):
        raw = json.dumps(data())
        for text in [raw[:-1], raw + 'junk', '{"nodes":[],' + raw[1:], raw.replace('[2, 1, 5]', '[2,1,5,]'),
                     raw.replace('[2, 1, 5]', '[2,01,5]'), raw.replace('false', 'NaN')]:
            self.cli(self.save(text), '--low-memory', code=2)

    def test_large_edge_table_and_long_string(self):
        obj = data()
        obj['strings'][1] = 'x' * 200000
        obj['edges'] *= 40000
        obj['snapshot']['edge_count'] = 40000
        obj['nodes'][4] = 40000
        args = [self.save(obj), '--format', 'json']
        self.assertEqual(json.loads(self.cli(*args)), json.loads(self.cli(*args, '--low-memory')))

    def test_failure_cleans_workspace(self):
        path = self.save(data())
        bad = self.save('{}', 'bad')
        with patch.object(tempfile, 'tempdir', str(self.root)):
            self.cli(path, bad, '--low-memory', code=2)
            self.cli(path, path, '--low-memory', code=2)
        self.assertEqual(sorted(x.name for x in self.root.iterdir()), ['bad', 'before.heapsnapshot'])
