import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import render_pdf


class PdfTests(unittest.TestCase):
    def test_preserve_input(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / 'report.md'
            source.write_text('原文件', encoding='utf-8')
            with self.assertRaises(ValueError):
                render_pdf.render(source, source)
            self.assertEqual(source.read_text(encoding='utf-8'), '原文件')

    @unittest.skipUnless(importlib.util.find_spec('markdown_it'), '需要 markdown-it-py')
    def test_untrusted_markdown(self):
        html = render_pdf.make_html('# 测试</title>\n\n<style>@import url(file:///etc/passwd)</style>\n'
                                    '![图](https://example.invalid/a.png) [链接](https://example.invalid)')
        self.assertIn('&lt;style&gt;', html)
        self.assertNotIn('<img', html)
        self.assertNotIn('href=', html)
        self.assertNotIn('example.invalid', html)
        with self.assertRaises(ValueError):
            render_pdf.deny_resource('file:///etc/passwd')

    @unittest.skipUnless(importlib.util.find_spec('weasyprint') and importlib.util.find_spec('markdown_it')
                         and shutil.which('pdftotext'), '需要 PDF 排版依赖及 Poppler')
    def test_searchable_multipage(self):
        with tempfile.TemporaryDirectory() as d:
            src, pdf = Path(d) / 'report.md', Path(d) / 'nested/report.pdf'
            src.write_text('# 中文内存审计\n\n## 映射\n\n|名称/路径|数值|\n|---|---:|\n' +
                           ''.join(f'|样本{i}|{i} MB|\n' for i in range(76)) +
                           '\n' + '长段落' * 550 + '正文结束', encoding='utf-8')
            render_pdf.render(src, pdf)
            text = subprocess.check_output(['pdftotext', '-layout', str(pdf), '-']).decode('utf-8')
            pages = [p for p in text.split('\f') if p.strip()]
            self.assertGreaterEqual(len(pages), 3)
            self.assertIn('报告导读', pages[0])
            self.assertGreaterEqual(text.count('名称/路径'), 2)
            self.assertIn('样本75', text)
            self.assertIn('正文结束', ''.join(pages[-1].split()))
            self.assertIn(f'{len(pages)}/{len(pages)}', ''.join(pages[-1].split()))
