"""Machine-facing retrieval core: inverted index + subtree pruning (the tree only prunes, it is
never walked).

Motivation: the old Store.recall ran `SELECT words FROM notes` on every query to compute df, then
scanned every note under the candidate folders - O(whole vault), measured at ~850 ms per query on
a full-sized vault. That is a human-facing "directory tree", not a machine index.

Schema:
  notes(path PK, node, sig, digest, lang, vec, headline)
  postings(term, path, tf)          -- inverted index: term -> note
  nodes(path PK, parent, depth)     -- directory tree nodes
  node_postings(node, term)         -- subtree union: the term occurs in some note of that subtree
  dirs(path PK, mtime_ns)           -- directory mtime short-circuit: unchanged dirs are not stat'ed
  meta

A query does only three things, none of which walks the whole vault:
  1. term -> postings to read df (one index lookup per term)
  2. term -> node_postings to find the "live" branches; a subtree without a hit is pruned whole,
     i.e. "nothing found along this branch means nothing is there", and the pruning is exact
     (a subtree union without the term implies no note under it can contain the term, so there
     are no false negatives)
  3. score only the candidate notes on live branches and take the top k

The Markdown directory tree remains the source of truth and stays human-readable; SQLite is only
its machine mirror.
"""
import hashlib
import json
import math
import os
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path

from .store import (
    HEADER, MAX_FILE, MAX_NOTES, MIN_COVER, MIN_IDF, MIN_TERMS,
    content_terms, cosine, language_of, nofollow_read, normalized, safe, term_weight,
    vector,
)

INDEX_SLICE = 0.65
WALKER_VERSION = '2'   # +1 when _walk's inclusion rules change: the old index is dropped and rescanned
# Markers for the auto-link block the mesh engine appends to each note (stripped at index time; see _body)
MESH_OPEN = '<!-- obsidian-memory:mesh'
MESH_CLOSE = '<!-- /obsidian-memory:mesh -->'


def _digest(body):
    return hashlib.sha256(normalized(body).encode()).hexdigest()


def _body(raw):
    if raw.startswith('---\n') and '\n---\n' in raw[4:]:
        raw = raw[4:].split('\n---\n', 1)[1]
    # The auto-maintained link block ([[links]] written by mesh) is not memory content: strip it
    # whole before indexing, otherwise link paths pollute the vocabulary, and the block churns
    # whenever the graph changes.
    if MESH_OPEN in raw and MESH_CLOSE in raw:
        keep, skip = [], False
        for line in raw.splitlines():
            if MESH_OPEN in line:
                skip = True
                continue
            if MESH_CLOSE in line:
                skip = False
                continue
            if not skip:
                keep.append(line)
        raw = '\n'.join(keep)
    lines = [s.strip() for s in raw.splitlines()
             if s.strip() and not s.startswith('<!-- obsidian-memory:')]
    return '\n'.join(s for s in lines if not s.startswith('#')).strip()


def _ancestors(node):
    """'A/B/C' -> ['A','A/B','A/B/C']; the root directory -> ['']. """
    if not node:
        return ['']
    parts = node.split('/')
    return ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]


def _parent(rel):
    return rel.rsplit('/', 1)[0] if '/' in rel else ''


class TreeEngine:
    def __init__(self, root, db, refresh_seconds=5, semantic='fallback'):
        self.root = Path(root).resolve()
        self.db = Path(db).resolve()
        self.refresh_seconds = refresh_seconds
        # fallback: run vectors only when lexical matching finds nothing (Apple NLEmbedding ~28 ms
        #           per call)
        # blend:    mix the semantic score into every query (old behaviour, +28 ms on English)
        # off:      lexical only
        self.semantic = str(semantic or 'fallback').lower()

    # ---------- storage ----------
    def _open(self):
        if not self.root.is_dir():
            raise ValueError('Memory root missing')
        self.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.db, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        c = sqlite3.connect(self.db, timeout=0.4)
        c.executescript("""
        CREATE TABLE IF NOT EXISTS notes(
            path TEXT PRIMARY KEY, node TEXT, sig TEXT, digest TEXT,
            lang TEXT, vec TEXT, headline TEXT);
        CREATE INDEX IF NOT EXISTS notes_node ON notes(node);
        CREATE TABLE IF NOT EXISTS postings(
            term TEXT, path TEXT, tf INTEGER, PRIMARY KEY(term,path)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS postings_path ON postings(path);
        CREATE TABLE IF NOT EXISTS nodes(path TEXT PRIMARY KEY, parent TEXT, depth INTEGER);
        CREATE TABLE IF NOT EXISTS node_postings(
            node TEXT, term TEXT, PRIMARY KEY(node,term)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS node_postings_term ON node_postings(term);
        CREATE TABLE IF NOT EXISTS dirs(path TEXT PRIMARY KEY, mtime_ns INTEGER, kids TEXT);
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        """)
        try:   # older databases predate the kids column; add it
            c.execute('ALTER TABLE dirs ADD COLUMN kids TEXT')
        except sqlite3.OperationalError:
            pass
        return c

    # ---------- refresh (incremental: directory mtime short-circuit + file signatures) ----------
    def refresh(self, force=False):
        now = time.time()
        with closing(self._open()) as c, c:
            row = c.execute("SELECT v FROM meta WHERE k='last'").fetchone()
            if not force and row and 0 <= now - float(row[0]) < self.refresh_seconds:
                return
            ver = c.execute("SELECT v FROM meta WHERE k='walker'").fetchone()
            if not ver or ver[0] != WALKER_VERSION:
                # Inclusion rules changed: drop the directory cache and the inverted index
                # together, then rescan the whole vault once
                for t in ('notes', 'postings', 'node_postings', 'dirs'):
                    c.execute(f'DELETE FROM {t}')  # noqa: S608 table name is a constant
                c.execute("DELETE FROM meta WHERE k='last'")
                c.execute("INSERT OR REPLACE INTO meta VALUES ('walker',?)", (WALKER_VERSION,))
            known = {r[0]: (r[1], r[2] or '') for r in c.execute('SELECT path,sig,node FROM notes')}
            by_parent = {}
            for p, (_, nd) in known.items():
                by_parent.setdefault(nd, []).append(p)
            dir_m = {r[0]: (r[1], r[2]) for r in c.execute('SELECT path,mtime_ns,kids FROM dirs')}
            seen, dirty, done_dirs = set(), set(), []
            incomplete, scanned = False, 0
            stack = [(self.root, '')]
            deadline = time.monotonic() + INDEX_SLICE
            while stack:
                d, rel = stack.pop()
                try:
                    dm = d.stat().st_mtime_ns
                except OSError:
                    continue
                cached = dir_m.get(rel)
                fresh = cached is not None and cached[0] == dm
                if fresh:
                    # A directory mtime only proves "no file was added or removed": overwriting a
                    # file in place does not change the directory mtime. Known notes therefore still
                    # need a per-file stat and signature comparison, otherwise in-place edits never
                    # reach the index.
                    for p_rel in by_parent.get(rel, ()):
                        try:
                            info = os.lstat(self.root / p_rel)
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            sig = f'{info.st_ino}:{info.st_mtime_ns}:{info.st_size}'
                            if known.get(p_rel, (None,))[0] == sig:
                                seen.add(p_rel)
                                continue
                            body = _body(nofollow_read(self.root / p_rel))
                        except (OSError, ValueError, UnicodeError):
                            continue
                        if not safe(body):
                            continue
                        self._put_note(c, p_rel, rel, sig, body)
                        dirty.update(_ancestors(rel))
                        seen.add(p_rel)
                    if cached[1] is not None:      # subdirectory list is cached -> skip even scandir
                        for name in json.loads(cached[1]):
                            stack.append((d / name, f'{rel}/{name}' if rel else name))
                        continue
                    try:
                        for e in os.scandir(d):
                            if e.is_dir(follow_symlinks=False) and not e.is_symlink() and not e.name.startswith('.'):
                                stack.append((d / e.name, f'{rel}/{e.name}' if rel else e.name))
                    except OSError:
                        pass
                    continue
                try:
                    entries = list(os.scandir(d))
                except OSError:
                    continue
                kids = []
                for e in entries:
                    name = e.name
                    if name.startswith('.'):
                        continue
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            kids.append(name)
                            stack.append((d / name, f'{rel}/{name}' if rel else name))
                            continue
                        # index.md is a directory stub and Directory.md is a generated link list:
                        # neither is memory content, so skip them at index time (the old code
                        # filtered them at query time)
                        if not name.endswith('.md') or name in ('index.md', 'Directory.md', 'Mesh.md'):
                            continue
                    except OSError:
                        continue
                    p_rel = f'{rel}/{name}' if rel else name
                    scanned += 1
                    if scanned >= MAX_NOTES or time.monotonic() > deadline:
                        incomplete = True
                        break
                    try:
                        info = e.stat()
                        sig = f'{info.st_ino}:{info.st_mtime_ns}:{info.st_size}'
                        if not 0 < info.st_size <= MAX_FILE:
                            continue
                        if known.get(p_rel, (None,))[0] == sig:
                            seen.add(p_rel)
                            continue
                        body = _body(nofollow_read(d / name))
                        if not safe(body):
                            continue
                        self._put_note(c, p_rel, rel, sig, body)
                        dirty.update(_ancestors(rel))
                        seen.add(p_rel)
                    except (OSError, UnicodeError, ValueError):
                        continue
                if not incomplete:
                    done_dirs.append((rel, dm, json.dumps(sorted(kids))))
                if incomplete:
                    break
            for rel in set(known) - seen:
                c.execute('DELETE FROM postings WHERE path=?', (rel,))
                c.execute('DELETE FROM notes WHERE path=?', (rel,))
                self._forget_note(c, rel)
                dirty.update(_ancestors(known[rel][1]))
            for rel, dm, kids_json in done_dirs:
                c.execute('INSERT OR REPLACE INTO dirs VALUES (?,?,?)', (rel, dm, kids_json))
            for node in dirty:
                self._rebuild(node, c)
            if incomplete:
                c.execute("DELETE FROM meta WHERE k='last'")
            else:
                c.execute("INSERT OR REPLACE INTO meta VALUES ('last',?)", (str(now),))

    def _put_note(self, c, path, node, sig, body):
        text = body + ' ' + path
        words = content_terms(text)
        lang = language_of(body)
        c.execute('INSERT OR REPLACE INTO notes VALUES (?,?,?,?,?,?,?)',
                  (path, node, sig, _digest(body), lang,
                   json.dumps(vector(body, lang) if lang != 'zh-Hans' else []),
                   (body.splitlines() or [''])[0][:160]))
        c.execute('DELETE FROM postings WHERE path=?', (path,))
        c.executemany('INSERT OR REPLACE INTO postings VALUES (?,?,?)',
                      [(w, path, max(1, min(5, text.count(w)))) for w in words])
        c.execute('INSERT OR REPLACE INTO nodes VALUES (?,?,?)',
                  (node, node.rsplit('/', 1)[0] if '/' in node else '', node.count('/') + 1))
        self._after_index(c, path, node, body)

    # ---------- hooks (overridden by the mesh engine; unused by the tree engine) ----------
    def _after_index(self, c, path, node, body):
        return

    def _forget_note(self, c, path):
        return

    def _rebuild(self, node, c):
        c.execute('DELETE FROM node_postings WHERE node=?', (node,))
        c.execute("""INSERT OR IGNORE INTO node_postings(node,term)
                     SELECT ?, p.term FROM postings p JOIN notes n ON n.path=p.path
                     WHERE n.node=? OR n.node LIKE ?""",
                  (node, node, (node + '/%') if node else '%'))

    # ---------- query ----------
    def recall(self, query, budget=850, max_notes=4, trace=False, within=None):
        empty = ('', {}) if trace else ''
        if not safe(query) or not self.root.is_dir():
            return empty
        qt = content_terms(query)
        if not qt:
            return empty
        self.refresh()
        lang = language_of(query)
        blend = self.semantic == 'blend' and lang != 'zh-Hans'   # Chinese vectors degrade; never blend
        w_sem = 0.45 if blend else 0.0
        qv = vector(query, lang) if blend else []
        marks = ','.join('?' * len(qt))
        args = list(qt)
        with closing(self._open()) as c, c:
            qt, partial = self._expand(c, qt)
            marks = ','.join('?' * len(qt))
            args = list(qt)
            df = {t: n for t, n in c.execute(
                f'SELECT term, COUNT(*) FROM postings WHERE term IN ({marks}) GROUP BY term', args)}
            qt = {t for t in qt if df.get(t)}
            if not qt:
                return empty
            total = c.execute('SELECT COUNT(*) FROM notes').fetchone()[0]
            # weight = idf x function-word downweight x partial-match discount
            idf = {t: (math.log((total + 1) / (df[t] + 1)) + 1.0) * term_weight(t)
                   * (.8 if t in partial else 1.0) for t in qt}
            tot = sum(idf.values()) or 1.0
            marks = ','.join('?' * len(qt))
            args = list(qt)
            # (1) branch existence: which subtrees contain any query term (O(1) per branch, also
            #     reported in the trace)
            live = {r[0] for r in c.execute(
                f'SELECT DISTINCT node FROM node_postings WHERE term IN ({marks})', args)}
            # (2) inverted-index candidates: the weight table goes into a temp table, aggregation
            #     stays in SQL, and Python receives one row per note
            c.execute('CREATE TEMP TABLE IF NOT EXISTS qw(term TEXT PRIMARY KEY, w REAL, partial INT)')
            c.execute('DELETE FROM qw')
            c.executemany('INSERT INTO qw VALUES (?,?,?)',
                          [(t, w, 1 if t in partial else 0) for t, w in idf.items()])
            scope_sql, scope_args = '', []
            if within:
                inner = {n for n in live if n == within or n.startswith(within + '/')}
                if not inner:
                    return empty
                scope_sql = ' AND n.node IN (%s)' % ','.join('?' * len(inner))
                scope_args = sorted(inner)
            rows = c.execute(f"""SELECT p.path, n.lang, n.vec, COUNT(*) AS hit,
                                        SUM(q.w) AS lex, MAX(q.w) AS strong, n.node, n.headline,
                                        SUM(q.partial) AS partial
                                 FROM postings p
                                 JOIN qw q ON q.term = p.term
                                 JOIN notes n ON n.path = p.path
                                 WHERE 1 {scope_sql}
                                 GROUP BY p.path""", scope_args).fetchall()
            cand = {path: {'hit': hit, 'lex': lex, 'strong': strong, 'lang': ll,
                           'vec': packed, 'node': node, 'headline': head or '',
                           'partial': part}
                    for path, ll, packed, hit, lex, strong, node, head, part in rows}
            results, sem_note = self._rank(c, cand, idf, tot, qv, lang, w_sem, query)
        info = {'terms': sorted(qt), 'branches_live': len(live),
                'candidates': len(cand), 'kept': len(results),
                'paths': [p for _, _, p in sorted(results, key=lambda r: (-r[0], r[2]))],
                'semantic_fallback': sem_note} if trace else None
        if trace:
            extra = getattr(self, '_extra_trace', None)
            if isinstance(extra, dict):
                info.update(extra)
        # Body assembly: identical to the old Store.recall, only the candidate source changed
        text, count, used, served = HEADER, 0, set(), []
        per_note = max(120, budget // 3)
        for _, _, path in sorted(results, key=lambda r: (-r[0], r[2])):
            try:
                entry = _body(nofollow_read(self.root / path))
                if not safe(entry) or _digest(entry) in used:
                    continue
                truncated = False
                while entry and len(('  ' + json.dumps(entry + '…' if truncated else entry,
                                                       ensure_ascii=False) + '\n').encode()) > per_note:
                    entry = entry[:len(entry) - max(1, len(entry) // 12)]
                    truncated = True
                quote = '  ' + json.dumps(entry + '…' if truncated else entry, ensure_ascii=False) + '\n'
                available = budget - len(text.encode())
                if len(quote.encode()) > available:
                    if available < 60:
                        break
                    excerpt = entry.encode()[:available - 10].decode('utf-8', 'ignore')
                    while excerpt and len(('  ' + json.dumps(excerpt + '…', ensure_ascii=False) + '\n').encode()) > available:
                        excerpt = excerpt[:-1]
                    quote = '  ' + json.dumps(excerpt + '…', ensure_ascii=False) + '\n'
                text += quote
                used.add(_digest(entry))
                served.append(path)
                count += 1
                if count >= max_notes:
                    break
            except (OSError, ValueError, UnicodeError):
                continue
        out = text if count else ''
        self._after_recall(served)
        return (out, info) if trace else out

    def _after_recall(self, paths):
        """Hook: the mesh engine uses it to accumulate recall heat; the tree engine does nothing."""
        return

    # ---------- query expansion ----------
    def _expand(self, c, qt):
        """Prefix fallback for Latin compounds: if the corpus only holds 'notion' and the query says
        'NotionCalendar', that still counts as a partial match.

        Only purely alphabetic terms of >=6 characters are probed, at most a few primary-key
        lookups each, never a table scan. A hit is discounted to 0.8 (see the weights in recall)
        so it cannot outrank an exact match.
        """
        extra = set()
        for t in qt:
            if len(t) < 6 or not t.isascii() or not t.isalpha():
                continue
            for i in range(len(t) - 1, 5, -1):
                pre = t[:i]
                if pre in qt or pre in extra:
                    continue
                if c.execute('SELECT 1 FROM postings WHERE term=? LIMIT 1', (pre,)).fetchone():
                    extra.add(pre)
                    break
        return set(qt) | extra, extra

    # ---------- ranking (the mesh engine overrides this layer; indexing and assembly are reused) ----------
    def _rank(self, c, cand, idf, tot, qv, lang, w_sem, query):
        results = []
        for path, a in cand.items():
            lexical = a['lex'] / tot
            sim = 0.0
            if w_sem and a['lang'] == lang and qv and a['vec']:
                sim = cosine(qv, json.loads(a['vec']))
            if (a['hit'] >= MIN_TERMS or a['strong'] >= MIN_IDF
                    or lexical >= MIN_COVER or (a.get('partial') and a['strong'] >= 1.8)
                    or (w_sem and sim >= .42)):
                results.append(((1 - w_sem) * lexical + w_sem * max(0, sim), lexical, path))
        sem_note = None
        if not results and self.semantic != 'off' and lang != 'zh-Hans':
            results, sem_note = self._semantic_fallback(lang, query)
        return results, sem_note

    # ---------- introspect ----------
    def _semantic_fallback(self, lang, query):
        """Fallback that runs only when lexical matching finds nothing: a vector similarity of
        >=.42 counts as a hit. Returns (results, rows_scanned)."""
        qv = vector(query, lang)
        if not qv:
            return [], 0
        with closing(self._open()) as c:
            rows = c.execute("SELECT path, vec FROM notes WHERE lang=? AND vec!='[]'", (lang,)).fetchall()
        out = []
        for path, packed in rows:
            try:
                v = json.loads(packed)
            except ValueError:
                continue
            if not v:
                continue
            sim = cosine(qv, v)
            if sim >= .42:
                out.append((sim, sim, path))
        return out, len(rows)

    def tree(self, limit_bytes=4000):
        """Branch view: path, note count, subtree vocabulary size. Structure inspection only; note
        bodies are not read."""
        with closing(self._open()) as c:
            rows = c.execute("""SELECT n.node, COUNT(*),
                                  (SELECT COUNT(*) FROM node_postings np WHERE np.node=n.node)
                                FROM notes n GROUP BY n.node ORDER BY n.node""").fetchall()
        lines, size = [], 0
        for node, cnt, nterms in rows:
            line = f'{(node or "(root)"):45s} notes={cnt:5d} terms={nterms:6d}'
            if size + len(line) > limit_bytes:
                lines.append('…')
                break
            lines.append(line)
            size += len(line)
        return '\n'.join(lines)
