import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.raw = self.base / 'raw data'
        self.raw.mkdir()
        (self.raw / 'hidumper_mem.txt').write_text('GL 2048 0 0 1024 1024 0 0')
        self.out = self.base / 'result'

    def invoke(self, *args, rc=0):
        script = Path(__file__).resolve().parents[1] / 'scripts/audit.py'
        r = subprocess.run([sys.executable, '-B', script, *args, '--out', self.out],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, rc, r.stderr)

    def manifest(self):
        return json.loads((self.out / 'audit.json').read_text(encoding='utf-8'))

    def test_full_offline(self):
        (self.raw / 'Demo.ets').write_text('setInterval(tick, 25);')
        self.invoke('--offline', self.raw, '--source', self.raw)
        data = self.manifest()
        self.assertEqual(data['status'], 'PARTIAL')
        self.assertFalse(data['live'])
        self.assertEqual([s['name'] for s in data['steps']],
                         ['collect_mem', 'resident_advisor', 'scan_patterns'])
        for s in data['steps']:
            self.assertTrue((self.out / s['data']).is_file())
        self.assertIn('未做运行时验证', (self.out / 'report.md').read_text(encoding='utf-8'))
        self.invoke('--offline', self.raw, rc=2)
        self.assertEqual(self.manifest(), data)

    def test_failure_stops_pipeline(self):
        (self.raw / 'hidumper_mem.txt').write_text('Permission denied')
        self.invoke('--mode', 'offline', '--offline', self.raw, rc=2)
        self.assertEqual(self.manifest()['status'], 'FAILED')
        self.assertFalse((self.out / 'resident_advisor.json').exists())

    def test_no_device_side_effects(self):
        self.invoke('--mode', 'gc', '--offline', self.raw, rc=2)
        self.invoke('--mode', 'gc', '--pid', '12', '--hdc', self.base / 'missing', rc=2)
        self.assertEqual([s['name'] for s in self.manifest()['steps']], ['preflight'])

    def test_heap_and_graph(self):
        path = self.raw / 'demo.heapsnapshot'
        meta = {'node_fields': ['type','name','id','self_size','edge_count'],
                'node_types': [['synthetic','object'],'string','number','number','number'],
                'edge_fields': ['type','name_or_index','to_node'],
                'edge_types': [['property'],'string_or_number','node']}
        path.write_text(json.dumps({'snapshot': {'meta': meta, 'node_count': 2, 'edge_count': 1},
                                    'nodes': [0,0,1,0,1,1,1,3,100,0], 'edges': [0,1,5],
                                    'strings': ['root','Demo']}))
        self.invoke('--mode', 'graph', '--before', path, '--target-id', '3')
        graph = json.loads((self.out / 'heap_graph.json').read_text(encoding='utf-8'))
        self.assertEqual(graph['target']['retained_size'], 100)
        self.out = self.base / 'stats'
        self.invoke('--mode', 'heap', '--before', path, '--low-memory')
        self.assertEqual(self.manifest()['status'], 'COMPLETE')
