"""离线对比与常驻建议 CLI 回归，不需要设备。"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


def snapshot(pss=500, source='smaps_rollup'):
    return {
        'summary': {'capture_status': 'COMPLETE', 'source': 'proc_smaps',
                    'total_pss_kb': pss, 'total_rss_kb': 600,
                    'metric_sources': {'total_pss_kb': source, 'total_rss_kb': 'smaps_rollup'},
                    'status': {'VmHWM': 700}},
        'hidumper_categories': [{'label': 'GL', 'pss': 30}],
        'smaps_groups': [{'category': 'so', 'name': 'demo.so', 'pss': 100}],
    }


class CompareTests(unittest.TestCase):
    def invoke(self, before, after=None, advisor=False, fail=False):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            script = 'resident_advisor.py' if advisor else 'diff_mem.py'
            args = [sys.executable, str(SCRIPTS / script)]
            for name, data in [('before', before), ('after', after)]:
                if data is None:
                    continue
                path = base / name
                path.write_text(json.dumps(data), encoding='utf-8')
                if name == 'after' and advisor:
                    args.append('--peak')
                args.append(str(path))
            out = base / 'report.json'
            r = subprocess.run(args + ['--json', str(out)], capture_output=True, encoding='utf-8')
            self.assertEqual(r.returncode, 2 if fail else 0, r.stderr)
            if fail:
                self.assertFalse(out.exists())
                self.assertNotIn('Traceback', r.stderr)
                return
            return r.stdout, json.loads(out.read_text(encoding='utf-8'))

    def test_reject_failed_and_legacy_empty(self):
        bad = snapshot()
        bad['summary']['capture_status'] = 'FAILED'
        for data in (bad, {'summary': {'total_pss_kb': 0}, 'hidumper_categories': []}):
            self.invoke(snapshot(), data, fail=True)
            self.invoke(data, advisor=True, fail=True)
            self.invoke(snapshot(), data, advisor=True, fail=True)

    def test_missing_metrics_and_tables(self):
        after = snapshot(None)
        after['summary']['capture_status'] = 'PARTIAL'
        after['smaps_groups'] = after['hidumper_categories'] = []
        md, report = self.invoke(snapshot(), after)
        self.assertIn('不可比', md)
        self.assertNotIn('-100.0%', md)
        self.assertIsNone(report['totals'][0]['after_kb'])
        self.assertIsNone(report['totals'][0]['delta_kb'])
        self.assertEqual(report['categories'], [])
        self.assertEqual(report['detail_shrink'], [])
        self.invoke(after, advisor=True, fail=True)

    def test_sources_independent(self):
        after = snapshot(10, 'hidumper')
        after['summary']['source'] = 'hidumper_smaps'
        after['smaps_groups'][0]['pss'] = 50
        _, report = self.invoke(snapshot(), after)
        self.assertIsNone(report['totals'][0]['delta_kb'])
        self.assertEqual(report['totals'][1]['delta_kb'], 0)
        self.assertFalse(report['detail_comparable'])
        self.assertEqual(report['detail_shrink'], [])
        self.invoke(snapshot(), after, advisor=True, fail=True)

    def test_zero_baseline(self):
        before = snapshot(0)
        _, report = self.invoke(before, snapshot())
        self.assertIsNone(report['totals'][0]['pct'])
        self.assertEqual(report['totals'][0]['delta_kb'], 500)
        self.invoke(before, advisor=True, fail=True)

    def test_legacy_and_valid_delta(self):
        before, after = snapshot(), snapshot(400)
        for snap in (before, after):
            del snap['summary']['capture_status'], snap['summary']['metric_sources']
        after['smaps_groups'][0]['pss'] = 50
        after['summary']['status']['VmHWM'] = 800
        _, report = self.invoke(before, after)
        self.assertEqual(report['totals'][0]['pct'], -20)
        self.assertEqual(report['totals'][-1]['delta_kb'], 100)
        self.assertEqual(report['detail_shrink'][0]['delta'], -50)
        md, _ = self.invoke(before, after, advisor=True)
        self.assertIn('| USS（私有） | - |', md)

    def test_peak_cannot_mix_category_sources(self):
        peak = snapshot(600)
        peak['hidumper_categories'] = []
        md, plan = self.invoke(snapshot(), peak, advisor=True)
        self.assertIn('跳过分类增量', md)
        self.assertEqual(plan['peak_category_delta_kb'], {})

    def test_peak_common_category_promotion(self):
        peak = snapshot(700)
        peak['hidumper_categories'] = [{'label': 'GL', 'pss': 150}, {'label': 'DMA', 'pss': 50}]
        _, plan = self.invoke(snapshot(), peak, advisor=True)
        self.assertEqual(plan['peak_category_delta_kb'], {'GL': 120})
        self.assertEqual(next(o for o in plan['opportunities'] if o['id'] == 'gfx')['priority'], 'P0')


if __name__ == '__main__':
    unittest.main()
