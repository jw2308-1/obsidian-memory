#!/usr/bin/env python3
"""Candidate queue management for obsidian-memory (the CLI the model calls).

Design: the hook no longer extracts facts with regexes; it only queues the user's
raw message into pending.jsonl. Next turn the model reads the candidates, decides
whether to write and into which category, then acknowledges them with ack.

Usage:
  vault.py pending                 list candidates awaiting judgement
  vault.py tree                    branch view (directories / note counts / subtree term counts)
  vault.py mesh                    graph view (clusters / hubs / orphans / heat)
  vault.py mesh --write            write the view to AgentMemory/Mesh.md
  vault.py mesh --links            append [[links]] to the end of notes (visible in Obsidian's graph)
  vault.py mesh --unlink           remove those auto-generated blocks
  vault.py graph <category/key>    show one note's neighbours and weights
  vault.py pin <category/key> [weight]   pin this memory (priority weighting; 0 clears the pin)
  vault.py priority                show what is written most and recalled most
  vault.py write <category> <key> <body>  write a note (body may also come from stdin)
  vault.py ack <id> [<id> ...]     acknowledge once handled
  vault.py ack --all               acknowledge everything
  vault.py prune                   drop candidates older than 7 days
"""
import json
import os
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
QUEUE = HOME / "obsidian-memory-cache" / "pending.jsonl"
VAULT = Path(os.environ.get("OBSIDIAN_VAULT", Path.home() / "Documents" / "ObsidianVault")) / "AgentMemory"
KEEP_DAYS = 7


def load():
    if not QUEUE.is_file():
        return []
    out = []
    for line in QUEUE.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            r = json.loads(line)
            if isinstance(r.get("text"), str) and r.get("id"):
                out.append(r)
        except ValueError:
            continue
    return out


def save(rows):
    tmp = QUEUE.with_suffix(".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    os.replace(tmp, QUEUE)


def cmd_pending():
    rows = load()
    if not rows:
        print("Queue is empty")
        return
    for r in rows:
        age = (time.time() - r.get("ts", 0)) / 3600
        print(f"[#{r['id']}] {age:.1f}h  {len(r['text'])} chars")
        print(r["text"])
        print("-" * 40)


def cmd_ack(args):
    rows = load()
    if "--all" in args:
        save([])
        print(f"Acknowledged {len(rows)} entries")
        return
    ids = set(args)
    keep = [r for r in rows if r["id"] not in ids]
    gone = len(rows) - len(keep)
    save(keep)
    print(f"Acknowledged {gone} entries, {len(keep)} left")


def cmd_prune():
    cutoff = time.time() - KEEP_DAYS * 86400
    rows = load()
    keep = [r for r in rows if r.get("ts", 0) >= cutoff]
    save(keep)
    print(f"Dropped {len(rows) - len(keep)} expired entries, {len(keep)} left")


def cmd_write(args):
    if len(args) < 3:
        sys.exit(__doc__)
    category, key = args[0].strip("/"), args[1]
    body = " ".join(args[2:]).strip() or sys.stdin.read().strip()
    if not body:
        sys.exit("Body is empty")
    p = VAULT / category / f"{key}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        old = p.read_text(encoding="utf-8")
        if old.startswith("<!-- obsidian-memory:managed -->"):
            pass  # written automatically by an older hook; safe to overwrite
        else:
            print(f"Hand-written note already exists, not overwritten: {p}")
            print("To change it, edit that file directly with your editor.")
            return
    p.write_text(f"# {key}\n\n{body}\n", encoding="utf-8")
    print(f"Wrote {p.relative_to(VAULT)}  ({len(body)} chars)")


def _engine():
    """Mesh engine instance for the CLI (same database as the gateway; mostly read-only operations)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from obsidian_memory.mesh import MeshEngine
    cache = HOME / "obsidian-memory-cache"
    cache.mkdir(parents=True, exist_ok=True)
    return MeshEngine(VAULT, cache / "engine.sqlite3", 0, "off")


def _note_path(key):
    """Accept both Finance/budget and Garden/roses.md."""
    key = key.strip("/")
    return key if key.endswith(".md") else key + ".md"


def cmd_mesh(args):
    eng = _engine()
    if "--write" in args:
        p = eng.write_mesh()
        m = eng.mesh_map()
        print(f"Wrote {p} ({m['notes']} notes / {m['edges']} real edges / "
              f"{len(m['clusters'])} clusters / {len(m['isolated'])} orphans)")
        return
    if "--links" in args:
        changed, removed = eng.link_notes()
        print(f"Appended link blocks to {changed} notes (removed {removed} stale blocks)")
        print("Open Graph View in Obsidian to see the web; undo with: vault.py mesh --unlink")
        return
    if "--unlink" in args:
        _, removed = eng.link_notes(clear=True)
        print(f"Removed auto-generated link blocks from {removed} notes")
        return
    print(eng.render_mesh(), end="")


def cmd_graph(args):
    if not args:
        sys.exit("Usage: vault.py graph <Finance/budget>")
    eng = _engine()
    path = _note_path(args[0])
    if not (VAULT / path).is_file():
        sys.exit(f"No such note: {path}")
    rows = eng.neighbours(path)
    if not rows:
        print(f"{path}: no strong neighbours (orphan)")
        return
    print(f"Neighbours of {path} (weight / relation):")
    for other, w, kind in rows[:15]:
        print(f"  {w:5.3f}  {kind:4s}  {other}")


def cmd_pin(args):
    if not args:
        sys.exit("Usage: vault.py pin <Finance/budget> [weight]   # default 1.0; 0 clears the pin")
    path = _note_path(args[0])
    weight = float(args[1]) if len(args) > 1 else 1.0
    import sqlite3
    db = HOME / "obsidian-memory-cache" / "engine.sqlite3"
    if not db.is_file():
        sys.exit("Engine database does not exist yet: run a recall or vault.py mesh --write first")
    with sqlite3.connect(str(db)) as c:
        c.execute("INSERT OR IGNORE INTO stats(path) VALUES (?)", (path,))
        c.execute("UPDATE stats SET pinned=? WHERE path=?", (weight, path))
        pinned = c.execute("SELECT path, pinned FROM stats WHERE pinned>0 "
                           "ORDER BY pinned DESC").fetchall()
    print(f"{path} pinned={weight}")
    if pinned:
        print("Currently pinned: " + ", ".join(f"{p}({w})" for p, w in pinned))


def cmd_priority(args):
    import sqlite3
    db = HOME / "obsidian-memory-cache" / "engine.sqlite3"
    if not db.is_file():
        sys.exit("Engine database does not exist")
    with sqlite3.connect(str(db)) as c:
        rows = c.execute("SELECT path, written, recalled, pinned, last_recalled "
                         "FROM stats ORDER BY recalled DESC, written DESC LIMIT 20").fetchall()
    print(f"{'written':>8} {'recalled':>9} {'pinned':>7}  path")
    for path, w, r, p, lr in rows:
        print(f"{w:>8} {r:>9} {p or 0:>7}  {path}")


def cmd_tree():
    """Branch view: note count per directory and subtree vocabulary size. Note bodies are not read."""
    db = HOME / "obsidian-memory-cache" / "engine.sqlite3"
    if not db.is_file():
        print("Engine database not found (engine=legacy, or the plugin has never run)")
        return
    import sqlite3
    with sqlite3.connect(str(db)) as c:
        rows = c.execute("""SELECT n.node, COUNT(*),
                              (SELECT COUNT(*) FROM node_postings np WHERE np.node=n.node)
                            FROM notes n GROUP BY n.node ORDER BY n.node""").fetchall()
    total = sum(r[1] for r in rows)
    for node, cnt, nterms in rows:
        print(f"{(node or '(root)'):45s} notes={cnt:5d} terms={nterms:6d}")
    print(f"Total {total} notes / {len(rows)} branches")


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "pending":
        cmd_pending()
    elif cmd == "tree":
        cmd_tree()
    elif cmd == "mesh":
        cmd_mesh(args)
    elif cmd == "graph":
        cmd_graph(args)
    elif cmd == "pin":
        cmd_pin(args)
    elif cmd == "priority":
        cmd_priority(args)
    elif cmd == "ack":
        cmd_ack(args)
    elif cmd == "prune":
        cmd_prune()
    elif cmd == "write":
        cmd_write(args)
    else:
        sys.exit(__doc__)


main()
