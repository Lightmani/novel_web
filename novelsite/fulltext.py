"""全文索引：独立的 SQLite 文件（FTS5），可随时删除重建，不影响书架与进度。

为什么不直接用 FTS5 的 trigram 分词：它搜不了两个字的词（中文人名大多如此），带位置信息时体积
是原文的 1.5 倍以上。这里的做法是：

- 词元是相邻两个字（bigram），只记「哪本书里出现过」，不记位置和次数。体积约为原文的一到四成，
  书越长越省（实测：平均 2KB 的短文约 40%，平均 50KB 约 18%，整本长篇约 7%）；
- 索引只负责圈出候选书，命中与否由「读原文 → 应用替换规则 → 匹配」核实，所以结果没有误报，
  并且和阅读页、书内搜索一致：看到什么就搜什么；
- 每次扫描后增量更新；中途停止不丢进度，下次接着来。
"""

import codecs
import os
import re
import sqlite3
import threading
import time
from operator import add

from . import textproc as tp

INDEX_VERSION = 1
BLOCK = 1 << 18      # 分词时每块字节数：块小一些，避免长时间占住解释器锁拖慢网页
COMMIT_SECONDS = 3   # 建索引时隔多久提交一次
SEARCH_SECONDS = 3   # 单次搜索核实候选书的时间上限，超时则给出「继续查找」
SIZE_RATIO = (0.07, 0.4)  # 索引占原文体积的大致范围，用于开启前的预估

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,  -- 书改动后换新 id；旧 id 的词元仍留在 idx 里，所以不能复用
  book_id INTEGER NOT NULL UNIQUE,
  sig TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS idx USING fts5(
  t, content='', columnsize=0, detail=none, tokenize='ascii');
"""
# 书的当前签名，与 docs.sig 不同即需要（重新）索引
SIG = "'%d:' || b.size || ':' || b.mtime" % INDEX_VERSION


def fts5_available():
    conn = sqlite3.connect(':memory:')
    try:
        conn.execute('CREATE VIRTUAL TABLE t USING fts5(x)')
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def bigrams(text):
    text = text.lower()
    return set(filter(str.isalnum, map(add, text, text[1:])))


def book_tokens(path, enc_hint=''):
    size = os.path.getsize(path)
    seen, last = set(), ''
    with open(path, 'rb') as f:
        enc, bom = tp.file_encoding(f, size, enc_hint)
        # 长文没有换行时，断块处可能在句子甚至一个字的字节中间：用增量解码，并接上前一个字，才不会漏
        dec = codecs.getincrementaldecoder(enc)('replace')
        for _, buf in tp.iter_blocks(f, bom, size, enc, BLOCK):
            text = last + dec.decode(buf)
            seen |= bigrams(text)
            last = text[-1:]
    return seen


def _match_all(s):
    """一个词的 FTS5 查询式；词里没有连续两个文字时返回 ''（索引帮不上忙，只能靠读原文核实）。"""
    return ' AND '.join('"%s"' % t for t in sorted(bigrams(s)))


class FullText:
    def __init__(self, lib):
        self.lib = lib
        self.path = os.path.splitext(lib.db_path)[0] + '.fts.db'
        self.available = fts5_available()
        self.enabled = self.available and lib.meta_get('fulltext') == '1'
        self.state = {'running': False}
        self._run = threading.Lock()   # 同一时刻只有一个建索引的线程
        self._lock = threading.Lock()  # 保护查询用的连接
        self._conn = None

    def _open(self):
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=10)
        try:
            self._setup(conn)
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _setup(self, conn):
        conn.execute('PRAGMA auto_vacuum=INCREMENTAL')  # 只对新建的文件有效，必须在写入任何内容之前设置
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.executescript(SCHEMA)
        conn.execute('ATTACH DATABASE ? AS m', (self.lib.db_path,))

    def _query(self, sql, args=()):
        with self._lock:
            if self._conn is None:
                self._conn = self._open()
            return self._conn.execute(sql, args).fetchall()

    def close(self):
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _remove_files(self):
        self.close()
        for suffix in ('', '-wal', '-shm'):
            try:
                os.remove(self.path + suffix)
            except FileNotFoundError:
                pass

    # ------------------------------------------------------------ 开关与状态
    def enable(self):
        if self.available:
            self.lib.meta_set('fulltext', '1')
            self.enabled = True

    def disable(self):
        """关闭并删除索引文件。正在建索引时，会等它处理完手头这一本后停下。"""
        self.enabled = False
        self.lib.meta_set('fulltext', '0')
        with self._run:
            self._remove_files()

    def status(self):
        if not self.enabled:
            return {'docs': 0, 'bytes': 0}
        n = self._query('SELECT COUNT(*) FROM docs WHERE book_id IN (SELECT id FROM m.books)')[0][0]
        size = sum(os.path.getsize(self.path + s) for s in ('', '-wal') if os.path.exists(self.path + s))
        return {'docs': n, 'bytes': size}

    # ------------------------------------------------------------ 建索引
    def update(self):
        """让索引追上书库：补上新增和改动的书，清掉已移除的。未启用或已在运行时返回 False。"""
        if not self.enabled or not self._run.acquire(blocking=False):
            return False
        st = {'running': True, 'done': 0, 'total': 0, 'skipped': 0, 'started': time.time(), 'finished': None,
              'error': ''}
        self.state = st
        conn = None
        try:
            conn = self._open()
            conn.execute('DELETE FROM docs WHERE book_id NOT IN (SELECT id FROM m.books)')
            live = conn.execute('SELECT COUNT(*) FROM docs').fetchone()[0]
            used = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence WHERE name='docs'").fetchone()[0]
            if used - live > live + 1000:  # 作废词元多于有效词元：重建，回收空间
                conn.close()
                self._remove_files()
                conn = self._open()
            st['total'] = conn.execute('SELECT COUNT(*) FROM m.books b LEFT JOIN docs d ON d.book_id = b.id '
                                       'WHERE d.sig IS NOT ' + SIG).fetchone()[0]
            added = 0
            while self.enabled:  # 建索引期间可能又扫描到新书，所以反复检查，直到没有可补的
                n = self._pass(conn, st)
                added += n
                if not n:
                    break
            if added >= 1000 or added * 4 >= conn.execute('SELECT COUNT(*) FROM docs').fetchone()[0] > 0:
                self._merge(conn)
        except Exception as ex:  # noqa: BLE001 —— 索引失败（如磁盘写满）不能影响网站其余功能
            if conn is not None and conn.in_transaction:
                conn.execute('ROLLBACK')
            st['error'] = '建立全文索引失败：%s' % ex
        finally:
            if conn is not None:
                conn.close()
            st['running'], st['finished'] = False, time.time()
            self._run.release()
        return True

    def _pass(self, conn, st):
        after, n = 0, 0
        st['skipped'] = 0
        while self.enabled:
            rows = conn.execute('SELECT b.id, b.path, b.encoding, %s FROM m.books b LEFT JOIN docs d '
                                'ON d.book_id = b.id WHERE b.id > ? AND d.sig IS NOT %s ORDER BY b.id LIMIT 200'
                                % (SIG, SIG), (after,)).fetchall()
            if not rows:
                break
            # 不能用 BEGIN IMMEDIATE：它会连同附加的主库一起加写锁，建索引期间就没法保存阅读进度了
            conn.execute('BEGIN')
            t0 = time.monotonic()
            for bid, path, enc, sig in rows:
                if not self.enabled:
                    break
                after = bid
                try:
                    tokens = book_tokens(os.path.join(self.lib.root_b, bytes(path)), enc)
                except OSError:  # 文件刚被移走或没有权限：留给下一次扫描
                    st['skipped'] += 1
                    continue
                cur = conn.execute('INSERT OR REPLACE INTO docs(book_id, sig) VALUES (?, ?)', (bid, sig))
                conn.execute('INSERT INTO idx(rowid, t) VALUES (?, ?)', (cur.lastrowid, ' '.join(tokens)))
                n += 1
                st['done'] += 1
                st['total'] = max(st['total'], st['done'])
                if time.monotonic() - t0 > COMMIT_SECONDS:
                    conn.execute('COMMIT')
                    conn.execute('BEGIN')
                    t0 = time.monotonic()
            conn.execute('COMMIT')
        return n

    def _merge(self, conn):
        """合并索引分段，体积更小、查询更快。分小步提交，避免一次性占用双倍磁盘，也便于随时停下。"""
        step = -500
        while self.enabled:
            before = conn.total_changes
            conn.execute("INSERT INTO idx(idx, rank) VALUES ('merge', ?)", (step,))
            if conn.total_changes - before < 2:
                break
            step = 500
        while self.enabled and conn.execute('PRAGMA freelist_count').fetchone()[0]:  # 把空闲页还给磁盘
            conn.execute('PRAGMA incremental_vacuum(5000)').fetchall()
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()

    # ------------------------------------------------------------ 搜索
    def _candidates(self, words, cat, sort):
        """索引圈出的候选书 id（可能偏多，绝不偏少）；关键词里没有连续两个字时返回 None。"""
        if not any(map(bigrams, words)):
            return None
        rules = [(s, set(d.lower())) for s, d in self.lib.replacer(None).map.items() if s != d]
        parts = []
        for w in words:
            # 索引建在原文上。替换规则会让页面上出现原文里没有的词：含有「原文词」的书也要算作候选。
            # 全站规则只看替换内容与关键词有共同的字的，以及「替换为空」的（删除会让前后的字连成新词）；
            # 有专属规则的书很少，在下面直接全部纳入。
            alts = [_match_all(s) for s in [w] + [s for s, chars in rules if not chars or chars & set(w.lower())]]
            if all(alts):  # 有一项用不上索引（如规则的原文只有一个字），就不能用这个词缩小范围
                parts.append('(%s)' % ' OR '.join('(%s)' % a for a in alts))
        match, args = 'SELECT book_id FROM docs', []
        if parts:
            match += ' WHERE id IN (SELECT rowid FROM idx WHERE idx MATCH ?)'
            args.append(' AND '.join(parts))
        cond, cargs = self.lib.category_filter(cat)
        sql = ('SELECT id FROM m.books WHERE id IN (%s UNION SELECT book_id FROM m.rules WHERE book_id IS NOT NULL)'
               '%s ORDER BY %s' % (match, ' AND ' + cond if cond else '', sort))
        return [r[0] for r in self._query(sql, args + cargs)]

    def search(self, words, cat=None, sort='added DESC, id DESC', start=0, per=20):
        """返回 {'total': 候选数, 'hits': [...], 'next': 下一页起点或 None}；词都太短时返回 None。

        hit = (book, 命中次数, [(关键词, 前文, 命中, 后文)])
        """
        ids = self._candidates(words, cat, sort)
        if ids is None:
            return None
        pats = [(w, re.compile(re.escape(w), re.I)) for w in words]
        hits, i, t0 = [], start, time.monotonic()
        while i < len(ids) and len(hits) < per and time.monotonic() - t0 < SEARCH_SECONDS:
            hit = self._verify(ids[i], pats)
            i += 1
            if hit:
                hits.append(hit)
        return {'total': len(ids), 'hits': hits, 'next': i if i < len(ids) else None}

    def _verify(self, book_id, pats):
        book = self.lib.book(book_id)
        rep = self.lib.replacer(book_id)
        try:
            with open(self.lib.abspath(book), 'rb') as f:
                size = os.fstat(f.fileno()).st_size
                enc, bom = tp.file_encoding(f, size, book['encoding'])
                f.seek(bom)
                data = f.read()
        except (OSError, TypeError):  # 文件已被移走，或书刚从库中移除
            return None
        if not rep and enc in ('utf-8', 'gb18030'):  # 先按字节粗筛，省掉大部分误报的解码开销
            if any(w.lower() == w.upper() and w.encode(enc, 'replace') not in data for w, _ in pats):
                return None
        text = rep(tp.decode_display(data, enc))
        count, snippets = 0, []
        for w, pat in pats:
            m = pat.search(text)
            if m is None:
                return None
            count += sum(1 for _ in pat.finditer(text))
            snippets.append((w, ' '.join(text[max(0, m.start() - 40):m.start()].split()), m.group(0),
                             ' '.join(text[m.end():m.end() + 60].split())))
        return book, count, snippets
