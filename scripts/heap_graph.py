#!/usr/bin/env python3
"""从标准 JSON heapsnapshot 计算强引用路径和支配树（不加载 rawheap）。"""
import argparse
from array import array
from collections import deque
import heapq
import json
from pathlib import Path
import sys


NODE_TYPES = frozenset(('hidden', 'array', 'string', 'object', 'code', 'closure',
                        'regexp', 'number', 'native', 'synthetic', 'concatenated string',
                        'sliced string', 'symbol', 'bigint', 'object shape'))
EDGE_TYPES = frozenset(('context', 'element', 'property', 'internal', 'hidden', 'shortcut', 'weak'))


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('快照 JSON 包含重复键')
    return result


def reject_constant(_):
    raise ValueError('快照 JSON 包含非有限数值')


def uint(value, label, limit=None):
    if type(value) is not int or value < 0 or (limit is not None and value >= limit):
        raise ValueError(f'{label} 不是有效的非负整数或超出范围')
    return value


def layout(meta, kind, required):
    fields = meta.get(kind + '_fields')
    types = meta.get(kind + '_types')
    if (not isinstance(fields, list) or not all(isinstance(k, str) and k for k in fields)
            or len(set(fields)) != len(fields) or not set(required).issubset(fields)
            or not isinstance(types, list) or len(types) != len(fields)):
        raise ValueError(f'快照 {kind}_fields / {kind}_types 不完整或重复')
    names = types[fields.index('type')]
    if (not isinstance(names, list) or not names or not all(isinstance(k, str) and k for k in names)
            or len(set(names)) != len(names)):
        raise ValueError(f'{kind} 类型枚举无效')
    return len(fields), [fields.index(k) for k in required], names


def parse(data):
    if not isinstance(data, dict) or not isinstance(data.get('snapshot'), dict):
        raise ValueError('缺少 snapshot 对象')
    snap = data['snapshot']
    meta = snap.get('meta')
    if not isinstance(meta, dict):
        raise ValueError('缺少 snapshot.meta')
    nf, (nt, nn, ni, ns, nc), node_names = layout(
        meta, 'node', ('type', 'name', 'id', 'self_size', 'edge_count'))
    ef, (et, en, ed), edge_names = layout(meta, 'edge', ('type', 'name_or_index', 'to_node'))
    if not set(edge_names).issubset(EDGE_TYPES):
        raise ValueError('存在未知的边类型，无法确定是否强引用')
    n = uint(snap.get('node_count'), 'node_count')
    m = uint(snap.get('edge_count'), 'edge_count')
    nodes, edges, strings = (data.get(k) for k in ('nodes', 'edges', 'strings'))
    if not n or not isinstance(nodes, list) or len(nodes) != n * nf:
        raise ValueError('nodes 长度与 node_count 不匹配或没有根节点')
    if not isinstance(edges, list) or len(edges) != m * ef:
        raise ValueError('edges 长度与 edge_count 不匹配')
    if not isinstance(strings, list) or not all(isinstance(s, str) for s in strings):
        raise ValueError('strings 必须为字符串数组')
    root, rem = divmod(uint(snap.get('root_index', 0), 'root_index', len(nodes)), nf)
    if rem:
        raise ValueError('root_index 未对齐节点边界')

    # CSR：每个节点的出边存放于 [offset[i], offset[i+1])，跳过弱边但仍校验其结构。
    ids, sizes, kinds, seen = [], [], [], set()
    offset, dest, labels = array('q', [0]), array('q'), array('q')
    e = 0
    for pos in range(0, len(nodes), nf):
        kind = node_names[uint(nodes[pos + nt], 'node.type', len(node_names))]
        kinds.append(kind if kind in NODE_TYPES else 'unknown')
        uint(nodes[pos + nn], 'node.name', len(strings))
        key = uint(nodes[pos + ni], 'node.id')
        if key in seen:
            raise ValueError('对象 ID 重复，无法唯一定位')
        seen.add(key)
        ids.append(key)
        sizes.append(uint(nodes[pos + ns], 'self_size'))
        end = e + ef * uint(nodes[pos + nc], 'node.edge_count')
        if end > len(edges):
            raise ValueError('节点声明的出边数超出 edges')
        while e < end:
            label = uint(edges[e + et], 'edge.type', len(edge_names))
            name = edge_names[label]
            uint(edges[e + en], 'edge.name_or_index', None if name in ('element', 'hidden') else len(strings))
            target, rem = divmod(uint(edges[e + ed], 'to_node', len(nodes)), nf)
            if rem:
                raise ValueError('to_node 未对齐节点边界')
            if name != 'weak':
                dest.append(target)
                labels.append(e // ef)
            e += ef
        offset.append(len(dest))
    if e != len(edges):
        raise ValueError('节点出边数总和与 edge_count 不符')
    return root, ids, sizes, kinds, offset, dest, labels, edge_names, ef, et


def dominators(root, offset, dest, sizes):
    """迭代 DFS + Cooper-Harvey-Kennedy 直接支配者；空间 O(V+E)。"""
    n = len(sizes)
    visited = bytearray(n)
    visited[root] = 1
    stack, cursor, order = [root], offset[:], []
    pred_offset = array('q', [0]) * (n + 1)
    while stack:
        v = stack[-1]
        if cursor[v] == offset[v + 1]:
            order.append(stack.pop())
            continue
        w = dest[cursor[v]]
        cursor[v] += 1
        pred_offset[w + 1] += 1
        if not visited[w]:
            visited[w] = 1
            stack.append(w)
    order.reverse()
    rank = array('q', [-1]) * n
    for i, v in enumerate(order):
        rank[v] = i
    for i in range(n):
        pred_offset[i + 1] += pred_offset[i]
    pred = array('q', [0]) * pred_offset[-1]
    cursor = pred_offset[:]
    for v in order:
        for j in range(offset[v], offset[v + 1]):
            w = dest[j]
            pred[cursor[w]] = v
            cursor[w] += 1

    idom = array('q', [-1]) * n
    idom[root] = root
    changed = True
    while changed:
        changed = False
        for v in order:
            if v == root:
                continue
            parent = -1
            for j in range(pred_offset[v], pred_offset[v + 1]):
                p = pred[j]
                if idom[p] == -1:
                    continue
                if parent == -1:
                    parent = p
                # 已知支配者链按逆后序编号严格下降，交点为最近公共支配者。
                while p != parent:
                    if rank[p] > rank[parent]:
                        p = idom[p]
                    else:
                        parent = idom[parent]
            if parent != idom[v]:
                idom[v] = parent
                changed = True
    retained = sizes.copy()
    for v in reversed(order):
        if v != root:
            retained[idom[v]] += retained[v]
    return order, idom, retained


def shortest(root, target, offset, dest):
    parent = array('q', [-1]) * (len(offset) - 1)
    via = parent[:]
    parent[root] = root
    queue = deque([root])
    while parent[target] == -1:
        v = queue.popleft()
        for j in range(offset[v], offset[v + 1]):
            w = dest[j]
            if parent[w] == -1:
                parent[w], via[w] = v, j
                queue.append(w)
    path = []
    while target != root:
        path.append((target, via[target]))
        target = parent[target]
    path.append((root, -1))
    path.reverse()
    return path


def analyze(data, top=20, target_id=None):
    if not uint(top, 'top'):
        raise ValueError('top 必须大于 0')
    root, ids, sizes, kinds, offset, dest, labels, edge_names, ef, et = parse(data)
    if target_id is not None and uint(target_id, 'target-id') not in ids:
        raise ValueError('找不到指定对象 ID')
    order, idom, retained = dominators(root, offset, dest, sizes)

    def row(v):
        return {'id': ids[v], 'type': kinds[v], 'self_size': sizes[v],
                'retained_size': retained[v] if idom[v] != -1 else None,
                'idom_id': ids[idom[v]] if v != root and idom[v] != -1 else None}

    ranked = heapq.nsmallest(top, (v for v in order if v != root), key=lambda v: (-retained[v], ids[v]))
    out = {'root_id': ids[root], 'node_count': len(ids), 'reachable_count': len(order),
           'unreachable_count': len(ids) - len(order), 'reachable_self_size': retained[root],
           'weak_edge_count': data['snapshot']['edge_count'] - len(dest),
           'top': [row(v) for v in ranked], 'target': None, 'path': []}
    if target_id is not None:
        target = ids.index(target_id)
        out['target'] = row(target)
        if idom[target] != -1:
            for v, via in shortest(root, target, offset, dest):
                step = row(v)
                if via != -1:
                    edge = labels[via]
                    step['edge_index'] = edge
                    step['edge_type'] = edge_names[data['edges'][edge * ef + et]]
                out['path'].append(step)
    return out


def render(result):
    lines = ['# 堆快照强引用分析', '',
             f"根 ID {result['root_id']}；可达 {result['reachable_count']}，不可达 {result['unreachable_count']}；"
             f"忽略弱边 {result['weak_edge_count']} 条。可达对象自身大小合计 {result['reachable_self_size']} 字节。",
             '', '保留大小为该节点支配的可达对象自身大小之和，包含自身。各行可能重叠，不可累加；单次快照不能证明泄漏。',
             '不输出字符串表、节点名或属性名。边序号从 0 开始，按原快照顺序计数。', '',
             '## 保留大小排行（不含根）', '', '| ID | 类型 | 自身（字节） | 保留（字节） | 直接支配者 ID |',
             '|---:|---|---:|---:|---:|']
    for r in result['top']:
        lines.append(f"| {r['id']} | {r['type']} | {r['self_size']} | {r['retained_size']} | {r['idom_id']} |")
    target = result['target']
    if target:
        lines.extend(['', f"## 根到对象 {target['id']} 的一条最短强引用链", ''])
        if not result['path']:
            lines.append('目标不可达，保留大小不可用。')
        for step in result['path']:
            link = f"{step['edge_type']} 边 #{step['edge_index']} → " if 'edge_index' in step else '根：'
            lines.append(f"- {link}{step['type']} ID {step['id']}，保留 {step['retained_size']} 字节")
    return '\n'.join(lines) + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('snapshot', type=Path)
    ap.add_argument('--out', type=Path)
    ap.add_argument('--json', type=Path, dest='json_out')
    ap.add_argument('--top', type=int, default=20)
    ap.add_argument('--target-id', type=int)
    args = ap.parse_args(argv)
    try:
        paths = [p.resolve() for p in (args.snapshot, args.out, args.json_out) if p]
        if len(set(paths)) != len(paths):
            raise ValueError('输入和输出路径不得重合')
        with args.snapshot.open(encoding='utf-8-sig') as f:
            data = json.load(f, object_pairs_hook=unique_object, parse_constant=reject_constant)
            result = analyze(data, args.top, args.target_id)
            del data
        md = render(result)
        if args.json_out:
            args.json_out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if args.out:
            args.out.write_text(md, encoding='utf-8')
        else:
            print(md, end='')
    except (OSError, ValueError, RecursionError) as exc:
        print(f'[错误] {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
