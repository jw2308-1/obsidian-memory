"""Graph memory engine: the directory tree is archival only; retrieval follows shared-term edges,
spreading activation and dynamic priority.

Rationale: the old engine treated the vault as a tree and answered a query with nothing but
"term -> inverted index -> subtree pruning", so in retrieval no note had any relation to another.
A personal vault, though, is a web of notes that cross-reference each other: budget and insurance,
housing and check-in, design notes and handover notes. A question about where the budget payment
stands is answered by Finance/budget, yet Finance/insurance raises risks on the same billing
cycle and is never reachable by lexical matching alone.

Three layers (each can be disabled independently):
  1. edges: weighted relations between notes, from two sources -
     - kind='sim'  rare terms shared by two notes (top-k by tf-idf cosine)
     - kind='link' a [[wikilink]] written by hand in the body, weight 1.0 (humans are authoritative)
  2. spread: a seed note's score propagates along edges with decay (gamma=0.55, at most 2 hops).
     Only neighbours whose activation is high enough join the candidate set, so this is not a
     blanket pull of everything in the vault.
  3. priority: how often a fact has been written or recalled, decayed by an exponential half-life,
     plus graph degree (a hub is more likely to be a core fact) and manual pins. It multiplies into
     the score with a 0.6 exponent damping and a 2.4 ceiling, which keeps the "recalled more often,
     therefore recalled again" feedback loop from running away.

Markdown is still the only source of truth; edges / note_terms / stats all live in SQLite and can be
rebuilt by deleting the database. stats is the one thing that cannot be rebuilt (it records the
history of mentions), so it has its own table and a walker upgrade that clears the index leaves it
alone.
"""
import json
import math
import re
import time
from contextlib import closing

from .engine import MESH_CLOSE, MESH_OPEN, TreeEngine, _body
from .store import content_terms, cosine, nofollow_read, term_weight

MESH_VERSION = '1'

GAMMA = 0.55            # decay per hop
HOPS = 2                # at most two hops: one hop is "directly related", two is "another side of the same matter"
ACT_MIN = 0.09          # minimum activation for a neighbour to enter the candidates (after
                        # normalisation; fills gaps only, never reorders)
BETA = 0.30             # weight of the spread score in the total
EDGE_TOP_K = 8          # maximum number of sim edges kept per note
EDGE_MIN = 0.05         # minimum cosine for a sim edge
DIR_W = 0.15            # same-folder weak edge: adds activation only, too weak to pull context alone
DIR_K = 8
TOP_TERMS = 14          # similarity uses only the rarest dozen or so terms (faster and less noisy)

HALFLIFE = 120 * 86400  # heat half-life: half the weight after 120 days without a mention
PRIORITY_CAP = 2.4
NEIGHBOR_ONLY_MAX = 2   # maximum number of notes pulled in purely by relation, with no query term
                        # of their own

FIELD_HEAD = 0.60       # bonus when the first line of a note matches
FIELD_PATH = 0.30       # bonus when a path term matches

MESH_NOTE = 'Mesh.md'   # generated: hubs / clusters / isolated notes, for humans, never searched
LINK_BLOCK_OPEN = '<!-- obsidian-memory:mesh (auto links, do not edit) -->'
LINK_BLOCK_RE = re.compile(r'<!-- obsidian-memory:mesh \(auto links, do not edit\) -->.*?'
                           r'<!-- /obsidian-memory:mesh -->\n?', re.S)
WIKILINK = re.compile(r'\[\[([^\]|#\n]+)')


class MeshEngine(TreeEngine):
    def __init__(self, root, db, refresh_seconds=5, semantic='fallback', priority=True):
        super().__init__(root, db, refresh_seconds, semantic)
        self.priority = bool(priority)
        self._ready = False
        self._extra_trace = None

    # ---------- storage ----------
    def _open(self):
        c = super()._open()
        c.executescript("""
        CREATE TABLE IF NOT EXISTS note_terms(
            path TEXT, term TEXT, w REAL, PRIMARY KEY(path,term)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS note_terms_term ON note_terms(term);
        CREATE TABLE IF NOT EXISTS norms(path TEXT PRIMARY KEY, n INTEGER);
        CREATE TABLE IF NOT EXISTS edges(
            src TEXT, dst TEXT, w REAL, kind TEXT, PRIMARY KEY(src,dst,kind)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
        CREATE TABLE IF NOT EXISTS stats(
            path TEXT PRIMARY KEY, written INTEGER DEFAULT 0, recalled INTEGER DEFAULT 0,
            last_written REAL, last_recalled REAL, pinned REAL DEFAULT 0, digest TEXT);
        """)
        return c

    # ---------- graph construction ----------
    def refresh(self, force=False):
        super().refresh(force)
        if self._ready:
            return
        with closing(self._open()) as c, c:
            row = c.execute("SELECT v FROM meta WHERE k='mesh'").fetchone()
            notes = c.execute('SELECT COUNT(*) FROM notes').fetchone()[0]
            edges = c.execute('SELECT COUNT(*) FROM edges').fetchone()[0]
            stale = (not row or row[0] != MESH_VERSION or (notes and not edges))
            if stale:
                self._rebuild_all(c)
                c.execute("INSERT OR REPLACE INTO meta VALUES ('mesh',?)", (MESH_VERSION,))
        self._ready = True

    def _rebuild_all(self, c):
        rows = c.execute('SELECT path, node FROM notes').fetchall()
        for path, node in rows:
            try:
                body = _body(nofollow_read(self.root / path))
            except (OSError, ValueError, UnicodeError):
                continue
            self._after_index(c, path, node or '', body, count=False)

    def _after_index(self, c, path, node, body, count=True):
        """Rebuild a note's own term vector and outgoing edges once it is indexed. count=False is
        used for a full rebuild and does not bump heat."""
        # Similarity uses body terms only: folder and file names in the path (coffee, md) make every
        # note in a folder look alike and manufacture spurious edges. Retrieval still uses the
        # body+path inverted index.
        terms = {w: max(1, min(5, body.count(w))) for w in content_terms(body)}
        if not terms:
            self._clear_note(c, path)
            return
        total = max(1, c.execute('SELECT COUNT(*) FROM notes').fetchone()[0])
        df = {t: n for t, n in c.execute(
            'SELECT term, COUNT(*) FROM postings WHERE term IN '
            '(SELECT term FROM postings WHERE path=?) GROUP BY term', (path,))}
        w = {t: (1 + math.log(tf)) * (math.log(1 + total / df.get(t, 1)) + .2) * term_weight(t)
             for t, tf in terms.items()}
        norm = math.sqrt(sum(x * x for x in w.values())) or 1.0
        c.execute('DELETE FROM note_terms WHERE path=?', (path,))
        c.executemany('INSERT OR REPLACE INTO note_terms VALUES (?,?,?)',
                      [(path, t, x) for t, x in w.items()])
        c.execute('INSERT OR REPLACE INTO norms VALUES (?,?)', (path, len(w)))
        self._rebuild_edges(c, path, body, w, norm)
        self._touch(c, path, body, count)

    def _rebuild_edges(self, c, path, body, weights, norm, cascade=True):
        # Editing one note also invalidates its neighbours' old edges to it, and those neighbours are
        # not re-indexed by this change. So record the old neighbours first, then after rebuilding our
        # own edges recompute the neighbours that are no longer similar (one level only, no
        # recursion), otherwise ghost edges pointing at rewritten content survive.
        old = {r[0] for r in c.execute(
            "SELECT dst FROM edges WHERE src=? AND kind IN ('sim','link')", (path,))}
        c.execute('DELETE FROM edges WHERE src=?', (path,))
        top = sorted(weights.items(), key=lambda kv: -kv[1])[:TOP_TERMS]
        marks = ','.join('?' * len(top))
        num = {}
        for other, term, ow in c.execute(
                f'SELECT path, term, w FROM note_terms WHERE term IN ({marks}) AND path != ?',
                [t for t, _ in top] + [path]):
            num[other] = num.get(other, 0.0) + weights[term] * ow
        if num:
            parts = sorted(num, key=lambda p: -num[p])[:EDGE_TOP_K * 3]
            marks = ','.join('?' * len(parts))
            onorm = {p: n for p, n in c.execute(
                f'SELECT path, n FROM norms WHERE path IN ({marks})', parts)}
            scored = []
            for p in parts:
                other_norm = math.sqrt(max(1, onorm.get(p, 1)))
                sim = num[p] / (norm * other_norm)
                if sim >= EDGE_MIN:
                    scored.append((sim, p))
            scored.sort(reverse=True)
            c.executemany("INSERT OR REPLACE INTO edges VALUES (?,?,?,'sim')",
                          [(path, p, round(min(1.0, s), 4)) for s, p in scored[:EDGE_TOP_K]])
            new = {p for _, p in scored[:EDGE_TOP_K]}
        else:
            new = set()
        # Same-folder weak edges: the folder itself is a layer of "same kind" relation, so the
        # weight must be low enough to fill gaps only
        folder = path.rsplit('/', 1)[0] if '/' in path else ''
        if folder:
            kin = [r[0] for r in c.execute(
                'SELECT path FROM notes WHERE node=? AND path != ? ORDER BY path LIMIT ?',
                (folder, path, DIR_K))]
            if kin:
                c.executemany("INSERT OR REPLACE INTO edges VALUES (?,?,?,'dir')",
                              [(path, k, DIR_W) for k in kin])
        # Hand-written wikilinks weigh the most: if a human says two things are related, they are
        if body:
            for target in WIKILINK.findall(body):
                t = target.strip().strip('/')
                if not t:
                    continue
                for cand in (t, t + '.md'):
                    hit = c.execute('SELECT path FROM notes WHERE path=?', (cand,)).fetchone()
                    if hit:
                        c.execute("INSERT OR REPLACE INTO edges VALUES (?,?,1.0,'link')",
                                  (path, hit[0]))
                        new.add(hit[0])
                        break
        if cascade:
            for stale in old - new:
                row = c.execute('SELECT COUNT(*) FROM note_terms WHERE path=?', (stale,)).fetchone()
                if not row or not row[0]:
                    continue
                w = {t: x for t, x in c.execute(
                    'SELECT term, w FROM note_terms WHERE path=?', (stale,))}
                n = math.sqrt(sum(x * x for x in w.values())) or 1.0
                self._rebuild_edges(c, stale, None, w, n, cascade=False)

    def _touch(self, c, path, body, count=True):
        from .engine import _digest
        digest = _digest(body)
        row = c.execute('SELECT digest FROM stats WHERE path=?', (path,)).fetchone()
        if row and row[0] == digest:
            return
        if not row:
            c.execute('INSERT OR REPLACE INTO stats VALUES (?,?,0,NULL,NULL,0,?)',
                      (path, 1 if count else 0, digest))
        elif count:
            # The same fact written in again means mentioned again: heat +1
            c.execute('UPDATE stats SET written=written+1, last_written=?, digest=? WHERE path=?',
                      (time.time(), digest, path))
        else:
            c.execute('UPDATE stats SET digest=? WHERE path=?', (digest, path))

    def _clear_note(self, c, path):
        c.execute('DELETE FROM note_terms WHERE path=?', (path,))
        c.execute('DELETE FROM norms WHERE path=?', (path,))
        c.execute('DELETE FROM edges WHERE src=? OR dst=?', (path, path))

    def _forget_note(self, c, path):
        self._clear_note(c, path)
        c.execute('DELETE FROM stats WHERE path=?', (path,))

    # ---------- graph queries ----------
    def _neighbors(self, c, nodes):
        """nodes -> {node: {other: (w, kind)}}, keeping the maximum weight across both directions."""
        nodes = list(nodes)
        out = {n: {} for n in nodes}
        if not nodes:
            return out
        marks = ','.join('?' * len(nodes))
        for src, dst, w, kind in c.execute(
                f'SELECT src,dst,w,kind FROM edges WHERE src IN ({marks}) OR dst IN ({marks})',
                nodes + nodes):
            if src in out and (dst not in out[src] or w > out[src][dst][0]):
                out[src][dst] = (w, kind)
            if dst in out and (src not in out[dst] or w > out[dst][src][0]):
                out[dst][src] = (w, kind)
        return out

    def _priority(self, c, paths, degrees=None):
        paths = list(paths)
        if not paths or not self.priority:
            return {p: 1.0 for p in paths}
        if degrees is None:
            degrees = self._degrees(c, paths)
        now = time.time()
        marks = ','.join('?' * len(paths))
        rows = c.execute(f'SELECT path,written,recalled,last_written,last_recalled,pinned '
                         f'FROM stats WHERE path IN ({marks})', paths).fetchall()
        known = {r[0]: r[1:] for r in rows}
        out = {}
        for p in paths:
            written, recalled, lw, lr, pinned = known.get(p, (0, 0, None, None, 0))
            last = max(lw or 0, lr or 0)
            decay = 0.5 ** (max(0.0, now - last) / HALFLIFE) if last else 0.0
            heat = ((written or 0) + 0.6 * (recalled or 0)) * decay
            prio = (1.0 + 0.35 * math.log1p(heat)
                    + 0.12 * math.log1p(degrees.get(p, 0)) + (pinned or 0))
            out[p] = min(PRIORITY_CAP, prio)
        return out

    def _degrees(self, c, paths, strong_only=True):
        # Degree counts real relations (sim/link) by default: nearly every note has same-folder weak
        # edges, and counting them dilutes "hub" into "how many notes the folder holds".
        paths = list(paths)
        if not paths:
            return {}
        marks = ','.join('?' * len(paths))
        flt = " AND kind != 'dir'" if strong_only else ""
        deg = {p: 0 for p in paths}
        for q in ("SELECT dst, COUNT(*) FROM edges WHERE dst IN (%s)" + flt + " GROUP BY dst",
                  "SELECT src, COUNT(*) FROM edges WHERE src IN (%s)" + flt + " GROUP BY src"):
            for p, n in c.execute(q % marks, paths):
                deg[p] = deg.get(p, 0) + n
        return deg

    # ---------- ranking ----------
    def _rank(self, c, cand, idf, tot, qv, lang, w_sem, query):
        base, why = {}, {}
        for path, a in cand.items():
            lexical = a['lex'] / tot
            sim = 0.0
            if w_sem and a['lang'] == lang and qv and a['vec']:
                sim = cosine(qv, json.loads(a['vec']))
            if not (a['hit'] >= 2 or a['strong'] >= 2.5 or lexical >= .5
                    or (a.get('partial') and a['strong'] >= 1.8)
                    or (w_sem and sim >= .42)):
                continue
            score = (1 - w_sem) * lexical + w_sem * max(0, sim)
            base[path] = score * self._field_boost(a, idf, tot, path)
            why[path] = 'lex'
        sem_note = None
        if not base:
            results, sem_note = self._semantic_fallback(lang, query)
            base = {p: s for s, _, p in results}
            why = {p: 'semantic' for p in base}
        if not base:
            self._extra_trace = {'mesh': {'seeds': [], 'edges': 0}}
            return [], sem_note

        seeds = sorted(base, key=lambda p: -base[p])[:5]
        act, strong = self._spread(c, seeds, base)
        pool = set(base) | {p for p, v in act.items() if v >= ACT_MIN}
        prio = self._priority(c, pool, self._degrees(c, pool))

        out = []
        for p in base:
            out.append(((base[p] + BETA * act.get(p, 0.0)) * prio[p] ** 0.6, base[p], p))
        extra = sorted((v, p) for p, v in strong.items()
                       if p not in base and v >= ACT_MIN)
        added = 0
        for v, p in reversed(extra):
            if added >= NEIGHBOR_ONLY_MAX:
                break
            out.append((BETA * v * prio[p] ** 0.6 * 0.8, 0.0, p))
            why[p] = 'mesh'
            added += 1
        self._extra_trace = {'mesh': {
            'seeds': seeds[:3], 'edges': len(act), 'added': added,
            'via': {p: why.get(p, 'lex') for _, _, p in
                    sorted(out, key=lambda r: -r[0])[:6]},
            'prio': {p: round(prio.get(p, 1.0), 2) for _, _, p in
                     sorted(out, key=lambda r: -r[0])[:4]}}}
        return out, sem_note

    def _field_boost(self, a, idf, tot, path):
        """Boost for query terms matching the first line or the path: in a factual note the first
        line is the fact itself."""
        head = (a.get('headline') or '').casefold()
        pl = path.casefold()
        hw = sum(w for t, w in idf.items() if t in head)
        pw = sum(w for t, w in idf.items() if t in pl)
        return 1.0 + FIELD_HEAD * (hw / tot) + FIELD_PATH * (pw / tot)

    def _spread(self, c, seeds, base):
        # Activation is normalised to 0..1 by the strongest seed: otherwise the meaning of the
        # threshold drifts with the number of query terms (a long query dilutes base through tot,
        # a short one keeps it high) and the parameters stop being tunable.
        top = max(base.values()) or 1.0
        act, strong = {}, {}
        frontier = {p: base[p] / top for p in seeds}
        for _ in range(HOPS):
            if not frontier:
                break
            nbr = self._neighbors(c, frontier)
            nxt = {}
            for node, val in frontier.items():
                for other, (w, kind) in nbr.get(node, {}).items():
                    act[other] = act.get(other, 0.0) + val * w * GAMMA
                    # Only "similar content / author-written links" count as real relations; a
                    # same-folder weak edge adds a little score but may never pull a note into the
                    # context on its own.
                    if kind != 'dir':
                        strong[other] = strong.get(other, 0.0) + val * w * GAMMA
                    nxt[other] = max(nxt.get(other, 0.0), val * w * GAMMA)
            frontier = {p: v for p, v in nxt.items() if v >= ACT_MIN}
        for p in seeds:
            act.pop(p, None)     # the seed's own score is already in base; do not count it twice
            strong.pop(p, None)
        return act, strong

    def _after_recall(self, paths):
        """A note counts as recalled only once it actually enters the context - used for heat."""
        if not self.priority or not paths:
            return
        try:
            with closing(self._open()) as c, c:
                now = time.time()
                c.executemany('UPDATE stats SET recalled=recalled+1, last_recalled=? WHERE path=?',
                              [(now, p) for p in paths])
        except Exception:
            pass

    # ---------- human-readable graph ----------
    def mesh_map(self):
        """Clusters (connected components), hubs (by degree), isolated notes and the current heat ranking."""
        self.refresh()
        with closing(self._open()) as c:
            notes = [r[0] for r in c.execute('SELECT path FROM notes')]
            # Only similar content / author-written links count as real relations; same-folder weak
            # edges are excluded from cluster and hub statistics
            edges = c.execute("SELECT src,dst,w FROM edges WHERE kind != 'dir'").fetchall()
            deg = self._degrees(c, notes)
            prio = self._priority(c, notes, deg)
        parent = {p: p for p in notes}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for src, dst, w in edges:
            if w >= 0.12 and src in parent and dst in parent:
                a, b = find(src), find(dst)
                if a != b:
                    parent[b] = a
        clusters = {}
        for p in notes:
            clusters.setdefault(find(p), []).append(p)
        groups = sorted(clusters.values(), key=len, reverse=True)
        hubs = sorted(notes, key=lambda p: -deg.get(p, 0))
        isolated = [p for p in notes if not deg.get(p)]
        hot = sorted(notes, key=lambda p: -(prio.get(p, 1.0) - 1))
        return {'clusters': groups, 'hubs': [(p, deg.get(p, 0)) for p in hubs],
                'isolated': isolated, 'hot': [(p, round(prio.get(p, 1.0), 2)) for p in hot],
                'edges': len(edges), 'notes': len(notes)}

    # ---------- write the graph back into Markdown (visible in the Obsidian graph view) ----------
    def link_notes(self, clear=False, min_w=0.12, k=3):
        """Maintain an auto-link block at the end of every note, writing [[links]].

        Only its own block (<!-- obsidian-memory:mesh ... -->) is touched, never the body; _body
        strips the whole block at index time, so it never pollutes the vocabulary or recall.
        clear=True removes the block only. When content similarity is too low the choice falls back
        to same-folder neighbours - otherwise an isolated note stays invisible in the graph and the
        net is broken. Returns (notes_changed, notes_removed).
        """
        from .store import atomic
        self.refresh()
        changed = removed = 0
        skip = {'index.md', 'Directory.md', 'Mesh.md'}
        with closing(self._open()) as c:
            rows = c.execute("SELECT src, dst, w, kind FROM edges "
                             "WHERE kind IN ('sim','link') ORDER BY src, w DESC").fetchall()
            folders = dict(c.execute("SELECT path, node FROM notes").fetchall())
        nbr = {}
        for src, dst, w, _kind in rows:
            if w >= min_w:
                nbr.setdefault(src, []).append(dst)
        with closing(self._open()) as c:
            paths = [r[0] for r in c.execute('SELECT path FROM notes')]
        for path in paths:
            if path.rsplit('/', 1)[-1] in skip:
                continue
            fp = self.root / path
            try:
                orig = nofollow_read(fp)
            except (OSError, ValueError):
                continue
            raw, had = orig, MESH_CLOSE in orig
            if MESH_OPEN in raw:
                keep, skipping = [], False
                for line in raw.splitlines():
                    if MESH_OPEN in line:
                        skipping = True
                        continue
                    if MESH_CLOSE in line:
                        skipping = False
                        continue
                    if not skipping:
                        keep.append(line)
                raw = '\n'.join(keep).rstrip() + '\n'
            picks = nbr.get(path, [])
            if not picks:       # fallback: a couple of same-folder notes so nothing drops off the graph
                picks = [p for p in paths
                         if p != path and folders.get(p) == folders.get(path)][:2]
            links = [p[:-3] if p.endswith('.md') else p for p in picks[:k]]
            if not clear and links:
                block = (f'\n<!-- obsidian-memory:mesh (auto-generated; deleted blocks are rebuilt) -->\n'
                         f'Related: ' + ' · '.join(f'[[{x}]]' for x in links) + '\n'
                         + MESH_CLOSE + '\n')
                new = raw.rstrip('\n') + '\n' + block
            else:
                new = raw
            if new == orig:          # already in this shape; do not rewrite (keeps mtime stable)
                continue
            atomic(fp, new)
            if links and not clear:
                changed += 1
            else:
                removed += 1
        return changed, removed

    def neighbours(self, path, min_w=0.10):
        """For the CLI and archiving decisions: a note's neighbours, weights and relation kinds."""
        self.refresh()
        with closing(self._open()) as c:
            rows = c.execute("""SELECT dst, w, kind FROM edges WHERE src=? AND w>=?
                                UNION ALL
                                SELECT src, w, kind FROM edges WHERE dst=? AND w>=?""",
                             (path, min_w, path, min_w)).fetchall()
        best = {}
        for other, w, kind in rows:
            if other == path:
                continue
            if kind == 'dir' and other in best:
                continue
            if other not in best or w > best[other][0]:
                best[other] = (round(w, 3), kind)
        return sorted(((o, w, k) for o, (w, k) in best.items()), key=lambda r: -r[1])

    def render_mesh(self):
        m = self.mesh_map()
        lines = ['# Mesh', '',
                 f'{m["edges"]} edges / {len(m["clusters"])} clusters / {len(m["isolated"])} isolated notes '
                 f'(generated by the obsidian-memory mesh engine; deleted output is rebuilt)', '',
                 '## Clusters']
        for i, g in enumerate(m['clusters'], 1):
            if len(g) < 2:
                continue
            lines.append(f'### Cluster {i} ({len(g)} notes)')
            lines.extend(f'- [[{p[:-3] if p.endswith(".md") else p}]]' for p in g)
            lines.append('')
        lines.append('## Hubs (most connected notes)')
        lines.extend(f'- {p}  deg={d}' for p, d in m['hubs'] if d)
        if m['isolated']:
            lines.append('')
            lines.append(f'## Isolated ({len(m["isolated"])} notes with no strong shared term)')
            lines.extend(f'- {p}' for p in m['isolated'])
        lines.append('')
        lines.append('## Heat')
        lines.extend(f'- {p}  prio={v}' for p, v in m['hot'][:12] if v > 1.0)
        return '\n'.join(lines) + '\n'

    def write_mesh(self):
        p = self.root / MESH_NOTE
        text = self.render_mesh()
        p.write_text(text, encoding='utf-8')
        return p
