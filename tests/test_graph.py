import copy
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import heap_graph as graph


def fixture(rows, root=0):
    meta = {'node_fields': ['type', 'name', 'id', 'self_size', 'edge_count'],
            'node_types': [['object', 'string'], 'string', 'number', 'number', 'number'],
            'edge_fields': ['type', 'name_or_index', 'to_node'],
            'edge_types': [['property', 'weak', 'element'], 'string_or_number', 'node']}
    nodes, edges = [], []
    for i, targets in enumerate(rows):
        nodes.extend([i % 2, 0, 100 + i, i + 1, len(targets)])
        for target in targets:
            weak = isinstance(target, tuple)
            edges.extend([int(weak), 1, (target[0] if weak else target) * 5])
    return {'snapshot': {'meta': meta, 'node_count': len(rows), 'edge_count': len(edges) // 3,
                         'root_index': root * 5}, 'nodes': nodes, 'edges': edges,
            'strings': ['PRIVATE-CONTENT', 'PRIVATE-PROPERTY']}


class HeapGraphTests(unittest.TestCase):
    def test_diamond_cycle_weak_and_unreachable(self):
        data = fixture([[1, 2, (5,)], [3], [3], [4], [3], [4]])
        report = graph.analyze(data, target_id=104)
        self.assertEqual(report['reachable_self_size'], 15)
        self.assertEqual(report['weak_edge_count'], 1)
        self.assertEqual(report['unreachable_count'], 1)
        self.assertEqual([r['id'] for r in report['path']], [100, 101, 103, 104])
        self.assertEqual(report['top'][0]['idom_id'], 100)
        self.assertEqual(report['top'][0]['retained_size'], 9)
        self.assertEqual(report['target']['idom_id'], 103)
        missing = graph.analyze(data, target_id=105)
        self.assertEqual(missing['path'], [])
        self.assertIsNone(missing['target']['retained_size'])

    def test_bfs_not_dfs_and_nonzero_root(self):
        data = fixture([[1], [2], [3], [0, 2]], root=3)
        report = graph.analyze(data, top=1, target_id=102)
        self.assertEqual(len(report['top']), 1)
        self.assertEqual([r['id'] for r in report['path']], [103, 102])
        self.assertEqual(report['path'][1]['edge_index'], 4)
        self.assertEqual(graph.analyze(data, target_id=103)['target']['retained_size'], 10)

    def test_deep_chain(self):
        n = 5000
        data = fixture([[i + 1] for i in range(n - 1)] + [[]])
        report = graph.analyze(data, target_id=99 + n)
        self.assertEqual(len(report['path']), n)
        self.assertEqual(report['top'][0]['retained_size'], n * (n + 1) // 2 - 1)

    def test_malformed(self):
        for key, i, value in [('edges', 2, 3), ('edges', 2, 10), ('edges', 0, -1),
                              ('edges', 1, 5), ('nodes', 3, False), ('nodes', 3, -1),
                              ('nodes', 7, 100), ('nodes', 4, 0), ('nodes', 4, 2)]:
            with self.subTest(key=key, i=i, value=value), self.assertRaises(ValueError):
                data = fixture([[1], []])
                data[key][i] = value
                graph.analyze(data)
        base = fixture([[1], []])
        for key in ('nodes', 'edges', 'strings'):
            data = copy.deepcopy(base)
            data[key].pop()
            with self.assertRaises(ValueError):
                graph.analyze(data)
        with self.assertRaises(ValueError):
            graph.analyze(base, target_id=200)

    def test_compare_to_node_removal_oracle(self):
        # 对小图逐点移除，独立计算不可再到达的节点集合。
        rng = random.Random(4)
        for _ in range(100):
            n = rng.randint(2, 12)
            rows = [[rng.randrange(n) for _ in range(rng.randrange(6))] for _ in range(n)]

            def reachable(skip):
                seen = set()
                stack = [0]
                while stack:
                    node = stack.pop()
                    if node not in seen and node != skip:
                        stack.extend(rows[node])
                        seen.add(node)
                return seen

            report = graph.analyze(fixture(rows))
            baseline = reachable(None)
            self.assertEqual(len(report['top']), len(baseline) - 1)
            for r in report['top']:
                lost = baseline - reachable(r['id'] - 100)
                self.assertEqual(r['retained_size'], sum(i + 1 for i in lost))

    def test_cli_privacy_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, md, js = [Path(tmp) / name for name in ('in.heapsnapshot', 'report.md', 'graph.json')]
            src.write_text(json.dumps(fixture([[1], []])), encoding='utf-8')
            cmd = [sys.executable, '-B', str(SCRIPTS / 'heap_graph.py'), str(src), '--out', str(md),
                   '--json', str(js), '--top', '1', '--target-id', '101']
            result = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('PRIVATE', md.read_text(encoding='utf-8') + js.read_text(encoding='utf-8'))
            self.assertEqual(json.loads(js.read_text(encoding='utf-8'))['target']['id'], 101)
            src.write_text('{}', encoding='utf-8')
            self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 2)
