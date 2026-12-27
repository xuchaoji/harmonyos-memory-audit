"""Bounded-memory V8 heap statistics. Scratch storage is removed on context exit."""
import array
from contextlib import closing, contextmanager
from itertools import islice
import json
import os
import re
import sqlite3
import tempfile


_CHUNK = 64 * 1024
_WS = ' \t\r\n'
_UINT = re.compile(r'(?:0|[1-9][0-9]{0,19})')
_MAX_VALUE = 16 * 1024 * 1024  # a single string or the snapshot header, not the arrays


def _reject(value):
    raise ValueError(f'无效的 JSON 数值：{value}')


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('snapshot 元数据含重复字段')
    return result


class Reader:
    """Stream root members, decoding one string/header at a time, never a full array."""
    def __init__(self, stream):
        self.stream = stream
        self.buf = ''
        self.pos = 0
        self.decoder = json.JSONDecoder(parse_constant=_reject, object_pairs_hook=_unique)

    def fill(self, size=_CHUNK):
        chunk = self.stream.read(size)
        self.buf = self.buf[self.pos:] + chunk
        self.pos = 0
        return bool(chunk)

    def peek(self):
        while True:
            while self.pos < len(self.buf) and self.buf[self.pos] in _WS:
                self.pos += 1
            if self.pos < len(self.buf):
                return self.buf[self.pos]
            if not self.fill():
                return ''

    def take(self, char):
        if self.peek() != char:
            raise ValueError(f'快照 JSON 截断或格式错误，预期 {char!r}')
        self.pos += 1

    def members(self, opening, closing):
        self.take(opening)
        if self.peek() != closing:
            while True:
                yield
                if self.peek() != ',':
                    break
                self.pos += 1
        self.take(closing)

    def value(self, string=False):
        if not self.peek() or (string and self.peek() != '"'):
            raise ValueError('快照 JSON 缺少值或字符串格式不正确')
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buf, self.pos)
            except json.JSONDecodeError:
                size = len(self.buf) - self.pos
                if size >= _MAX_VALUE or not self.fill(max(size, _CHUNK)):
                    raise ValueError('快照 JSON 格式错误、被截断或单值超过 16 Mi 字符') from None
            else:
                if end - self.pos > _MAX_VALUE:
                    raise ValueError('单个快照字段超过 16 Mi 字符')
                self.pos = end
                return value

    def integers(self):
        """Flat unsigned arrays; split blocks on commas, not arbitrary token boundaries."""
        self.take('[')
        if self.peek() == ']':
            self.pos += 1
            return
        while True:
            end = self.buf.find(']', self.pos)
            last = end >= 0
            if not last:
                end = self.buf.rfind(',', self.pos)
                if end < 0:
                    if len(self.buf) - self.pos > _CHUNK or not self.fill():
                        raise ValueError('整数数组截断或数值过长')
                    continue
            values = self.buf[self.pos:end].split(',')
            self.pos = end + 1
            for item in values:
                token = item.strip(_WS)
                if not _UINT.fullmatch(token):
                    raise ValueError('nodes/edges 必须为非负整数数组')
                yield token
            if last:
                return

    def skip(self, depth=0):
        if depth > 128:
            raise ValueError('快照扩展字段嵌套过深')
        char = self.peek()
        if char == '[':
            for _ in self.members('[', ']'):
                self.skip(depth + 1)
        elif char == '{':
            for _ in self.members('{', '}'):
                self.value(string=True)
                self.take(':')
                self.skip(depth + 1)
        elif char == '"':
            self.value(string=True)
        else:
            # A number may straddle a chunk boundary (including its exponent).
            while len(self.buf) - self.pos < 64 and self.fill():
                pass
            self.value()


def _read(stream, db, pending):
    reader = Reader(stream)
    seen = set()
    header = None
    edge_words = 0
    for _ in reader.members('{', '}'):
        key = reader.value(string=True)
        if key in seen:
            raise ValueError(f'快照字段重复：{key[:80]}')
        seen.add(key)
        reader.take(':')
        if key == 'snapshot':
            if reader.peek() != '{':
                raise ValueError('snapshot 必须为对象')
            header = reader.value()
        elif key == 'nodes':
            # Metadata/strings may follow nodes. Store only fixed-width integers on disk.
            words = (int(v) for v in reader.integers())
            while True:
                block = array.array('Q', islice(words, _CHUNK))
                if not block:
                    break
                block.tofile(pending)
        elif key == 'strings':
            strings = ((i, reader.value(string=True)[:120])
                       for i, _ in enumerate(reader.members('[', ']')))
            db.executemany('INSERT INTO names VALUES (?, ?)', strings)
        elif key == 'edges':
            edge_words = sum(1 for _ in reader.integers())  # no conversion or storage
        else:
            reader.skip()
    if reader.peek():
        raise ValueError('快照末尾有多余内容')
    if not {'nodes', 'snapshot', 'strings'} <= seen:
        raise ValueError('快照缺少 snapshot/nodes/strings')
    return header, edge_words


def _declared(header, key, actual):
    value = header.get(key, actual)
    if type(value) is not int or value != actual:
        raise ValueError(f'{key} 与实际数据不符：{value} ≠ {actual}')


def _groups(db, pending, header, edge_words, special, side):
    meta = header.get('meta')
    if not isinstance(meta, dict):
        raise ValueError('缺少 snapshot.meta')
    fields, types = meta.get('node_fields'), meta.get('node_types')
    if (not isinstance(fields, list) or not all(isinstance(k, str) for k in fields)
            or len(set(fields)) != len(fields) or not {'type', 'name', 'self_size'} <= set(fields)):
        raise ValueError('node_fields 无效或缺少 type/name/self_size')
    it, ix, iz = map(fields.index, ('type', 'name', 'self_size'))
    if not isinstance(types, list) or len(types) <= it or not isinstance(types[it], list):
        raise ValueError('缺少 node_types 中的类型表')
    labels = types[it]
    if not labels or not all(isinstance(t, str) and t for t in labels):
        raise ValueError('node_types 类型表无效')
    width = len(fields)
    row_bytes = width * array.array('Q').itemsize
    count, tail = divmod(pending.tell(), row_bytes)
    if tail:
        raise ValueError('nodes 长度不是字段数的整数倍')
    _declared(header, 'node_count', count)
    edge_fields = meta.get('edge_fields')
    if edge_fields:
        if not isinstance(edge_fields, list) or edge_words % len(edge_fields):
            raise ValueError('edges 长度与 edge_fields 不匹配')
        _declared(header, 'edge_count', edge_words // len(edge_fields))
    elif header.get('edge_count') and not edge_words:
        raise ValueError('缺少声明的 edges')
    name_count = db.execute('SELECT COUNT(*) FROM names').fetchone()[0]
    edge_index = fields.index('edge_count') if 'edge_count' in fields else None
    pending.seek(0)
    totals = {}

    def records():
        seq = 0
        outgoing = 0
        while True:
            data = pending.read(row_bytes * max(1, _CHUNK // width))
            if not data:
                break
            words = memoryview(data).cast('Q')
            for i in range(0, len(words), width):
                ti, ni, size = words[i + it], words[i + ix], words[i + iz]
                if ti >= len(labels) or ni >= name_count:
                    raise ValueError(f'节点 {seq} 的类型或字符串索引越界')
                kind = labels[ti]
                if edge_index is not None:
                    outgoing += words[i + edge_index]
                stat = totals.setdefault(kind, {'type': kind, 'count': 0, 'self_size': 0})
                stat['count'] += 1
                stat['self_size'] += size
                if stat['self_size'] > 2**63 - 1:
                    raise ValueError('self_size 累计超出整数范围')
                yield side, kind, f'<{kind}>' if kind in special else None, ni, size, seq
                seq += 1
        if edge_index is not None:
            _declared(header, 'edge_count', outgoing)
            if edge_fields and outgoing * len(edge_fields) != edge_words:
                raise ValueError('各节点 edge_count 合计与边表不符')

    db.executemany('''INSERT INTO groups_ VALUES (?, ?,
        COALESCE(?, (SELECT name FROM names WHERE id=?)), 1, ?, ?)
        ON CONFLICT(side, type, name) DO UPDATE SET n=n+1, size=size+excluded.size''', records())
    return count, sorted(totals.values(), key=lambda t: -t['self_size'])


class Rows:
    """Re-iterable SQL query for Top-N Markdown and complete streamed JSON."""
    def __init__(self, db, query, args, count=None):
        self.db, self.query, self.args, self.count = db, query, args, count

    def __iter__(self):
        return (dict(row) for row in self.db.execute(self.query, self.args))

    def __len__(self):
        if self.count is None:
            self.count = self.db.execute('SELECT count(*) FROM (' + self.query + ')', self.args).fetchone()[0]
        return self.count

    def __getitem__(self, limit):
        return [dict(row) for row in self.db.execute(self.query + ' LIMIT ?', (*self.args, limit.stop))]


@contextmanager
def workspace():
    with tempfile.TemporaryDirectory(prefix='heap-stats-') as root:
        with closing(sqlite3.connect(os.path.join(root, 'stats.db'))) as db:
            db.row_factory = sqlite3.Row
            db.executescript('''PRAGMA temp_store=FILE; PRAGMA cache_size=-2048;
                PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
                CREATE TABLE names(id INTEGER PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE groups_(side INTEGER, type TEXT, name TEXT NOT NULL, n INTEGER,
                    size INTEGER, seq INTEGER, PRIMARY KEY(side,type,name)) WITHOUT ROWID;''')
            yield db


def load(db, path, side, special):
    db.execute('DELETE FROM names')
    with open(path, encoding='utf-8-sig') as stream, tempfile.TemporaryFile() as pending:
        header, edge_words = _read(stream, db, pending)
        count, types = _groups(db, pending, header, edge_words, special, side)
    groups = db.execute('SELECT count(*) FROM groups_ WHERE side=?', (side,)).fetchone()[0]
    rows = Rows(db, '''SELECT type,name,n AS count,size AS self_size FROM groups_
                       WHERE side=? ORDER BY size DESC,seq''', (side,), groups)
    return {'file': os.path.abspath(path), 'file_bytes': os.path.getsize(path), 'node_count': count,
            'total_self_bytes': sum(t['self_size'] for t in types), 'rows': rows, 'by_type': types}


def changes(db, threshold):
    db.execute('''CREATE TABLE changes AS SELECT type,name,
        sum((1-side)*n) AS count_before, sum(side*n) AS count_after,
        sum((2*side-1)*n) AS count_delta,
        sum((1-side)*size) AS size_before, sum(side*size) AS size_after,
        sum((2*side-1)*size) AS size_delta
        FROM groups_ GROUP BY type,name HAVING size_delta<>0 AND abs(size_delta)>=?''', (threshold * 1024,))
    return (Rows(db, 'SELECT * FROM changes WHERE size_delta>0 ORDER BY size_delta DESC,type,name', ()),
            Rows(db, 'SELECT * FROM changes WHERE size_delta<0 ORDER BY size_delta,type,name', ()))


def dump(payload, stream):
    """Write full JSON without building a list of every group or a giant string."""
    stream.write('{')
    for i, (key, value) in enumerate(payload.items()):
        stream.write((',' if i else '') + '\n  ' + json.dumps(key) + ': ')
        if isinstance(value, Rows):
            stream.write('[')
            for j, row in enumerate(value):
                stream.write((',' if j else '') + '\n    ' + json.dumps(row, ensure_ascii=False))
            stream.write('\n  ]')
        else:
            json.dump(value, stream, ensure_ascii=False)
    stream.write('\n}\n')
