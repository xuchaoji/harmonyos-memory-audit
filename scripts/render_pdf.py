#!/usr/bin/env python3
"""将审计 Markdown 离线排版为可检索的中文 PDF。

可选环境：Pango、中文字体（Noto Sans CJK SC 或文泉驿微米黑），以及
python -m pip install 'weasyprint>=67' 'markdown-it-py>=4'。
不渲染外部图片、链接目标和原始 HTML。报告中的设备信息不会自动脱敏。
"""
import argparse
from html import escape
from pathlib import Path
import sys
import tempfile


CSS = '''
@page {
  size: A4; margin: 21mm 16mm 20mm;
  @top-left {content: 'HARMONYOS   /   MEMORY AUDIT'; color:#13665f; font: bold 8pt sans-serif; letter-spacing:1pt}
  @top-right {content: '内存审计'; color:#537081; font-size:9pt}
  @bottom-left {content:'HarmonyOS     /     内存分析'; color:#527080; font-size:8pt}
  @bottom-right {content:counter(page) '   /   ' counter(pages); color:#13665f; font:bold 9pt sans-serif}
}
@page:first {
  background:#102b43;
  @top-left {content:none} @top-right {content:none}
  @bottom-left {content:none} @bottom-right {content:none}
}
html {font:10pt/1.6 'Noto Sans CJK SC','WenQuanYi Micro Hei','Microsoft YaHei',sans-serif;
      color:#20394f; overflow-wrap:anywhere; orphans:2; widows:2}
body {margin:0}
.cover {break-after:page; color:white; border-top:5pt solid #60d9bf; padding-top:10mm}
.label {font:bold 10pt sans-serif; letter-spacing:2pt; color:#60d9bf}
.title {font-size:27pt; font-weight:bold; line-height:1.4; margin:43mm 0 9mm}
.summary {font-size:11pt; color:#d6e7ee; margin-bottom:2mm}
.index {margin-top:22mm; border-top:1px solid #507087; padding-top:5mm; color:#8ce8d2}
.section {font-size:11pt; margin-top:2mm}
h1,h2,h3,h4,h5,h6 {break-after:avoid; line-height:1.35; color:#133955; margin:6mm 0 3mm}
h1 {font-size:18pt} h2 {font-size:14pt; border-left:4pt solid #159481; padding-left:7pt}
h3 {font-size:11pt; color:#11665f}
p,ul,ol {margin:2mm 0} ul,ol {padding-left:6mm} li::marker {color:#148474}
blockquote {background:#edf7f5; border-left:2pt solid #159481; margin:3mm 0; padding:1mm 3mm}
code,pre {font:9pt/1.5 'DejaVu Sans Mono','WenQuanYi Micro Hei Mono',monospace;
          white-space:pre-wrap; background:#edf3f6; color:#15566a}
pre {padding:3mm} hr {border:0; border-top:1pt solid #ccdee5}
table {border-collapse:collapse; table-layout:fixed; width:100%; font-size:9pt; line-height:1.4;
       font-variant-numeric:tabular-nums; margin:2mm 0 4mm}
thead {display:table-header-group; break-after:avoid}
tr {break-inside:avoid} th,td {text-align:left; padding:4pt; vertical-align:top; border-bottom:.5pt solid #d6e2e8}
th {background:#1d465e; color:white} tbody tr:nth-child(even) {background:#f0f6f8}
table.wide,table.wide code {font-size:8pt} .wide th,.wide td {padding:3pt 2pt}
'''


def table_start(tokens, index, *_):
    """给名称、路径、说明留出空间，避免长路径挤压数字列。"""
    weights = []
    for i in range(index + 1, len(tokens)):
        t = tokens[i]
        if t.type == 'thead_close':
            break
        if t.type == 'th_open':
            name = tokens[i + 1].content.strip()
            if name == '#':
                weights.append(0.46)
            elif any(key in name for key in ('路径', '说明', '构造器', '建议', '证据')):
                weights.append(2.7)
            elif name in ('类别', '名称', 'Heap Alloc / Size'):
                weights.append(1.5)
            else:
                weights.append(1)
    cols = ''.join(f'<col style="width:{100 * w / sum(weights):.3f}%">' for w in weights)
    kind = 'wide' if len(weights) >= 7 else 'normal'
    return f'<table class="{kind}"><colgroup>{cols}</colgroup>'


def make_html(text):
    from markdown_it import MarkdownIt
    md = MarkdownIt('commonmark', {'html': False}).enable('table')
    # 保留可读内容，不把用户输入变成活动链接、CSS、附件或图片请求。
    md.renderer.rules.update({
        'table_open': table_start,
        'link_open': lambda *_: '', 'link_close': lambda *_: '',
        'image': lambda ts, i, *_: escape(ts[i].content or '[图片已省略]'),
    })
    env = {}
    tokens = md.parse(text, env)
    title = '鸿蒙应用内存审计报告'
    details, sections = [], []
    for i, t in enumerate(tokens):
        if t.type == 'heading_open':
            value = tokens[i+1].content
            if t.tag == 'h1' and not sections:
                title = value
            elif t.tag == 'h2':
                sections.append(value)
        if not sections and t.type == 'inline' and (t.content.startswith(('采样时间：', '进程：', '目标：', '时间：', '采集状态：'))
                                                   or '合成样例' in t.content):
            details.append(t.content.replace('**', ''))

    def short(s, limit):
        return escape(s if len(s) <= limit else s[:limit-1] + '…')

    cover = ('<div class="cover"><div class="label">HARMONYOS &nbsp; / &nbsp; MEMORY AUDIT</div>'
             f'<div class="title">{short(title, 36)}</div>')
    cover += ''.join(f'<div class="summary">{short(d, 52)}</div>' for d in details[:4])
    if sections:
        cover += '<div class="index">报告导读</div>'
        cover += ''.join(f'<div class="section">{short(s, 28)}</div>' for s in sections[:6])
    body = md.renderer.render(tokens, md.options, env)
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            f'<title>{escape(title)}</title><style>{CSS}</style><body>{cover}</div>{body}</body></html>')


def deny_resource(url, *args, **kwargs):
    raise ValueError('禁止加载外部资源')


def render(source, output):
    if source.resolve() == output.resolve() or (output.exists() and source.samefile(output)):
        raise ValueError('输入和输出不能是同一个文件')
    if output.suffix.lower() != '.pdf':
        raise ValueError('输出文件应使用 .pdf 扩展名')
    text = source.read_text(encoding='utf-8-sig')
    if not text.strip():
        raise ValueError('报告内容为空')
    try:
        from weasyprint import HTML
        html = make_html(text)
    except (ImportError, OSError) as error:
        raise RuntimeError("请安装 Pango、中文字体，并运行 python -m pip install 'weasyprint>=67' 'markdown-it-py>=4'："
                           + str(error)) from error
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        path = Path(temp) / 'audit.pdf'
        HTML(string=html, url_fetcher=deny_resource).write_pdf(path)
        path.replace(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path, help='UTF-8 Markdown 报告')
    parser.add_argument('--out', '-o', required=True, type=Path, help='输出 PDF 路径')
    args = parser.parse_args()
    try:
        render(args.report, args.out)
    except (OSError, ValueError, RuntimeError) as error:
        print(f'[错误] {error}', file=sys.stderr)
        return 2
    print(f'已生成：{args.out}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
