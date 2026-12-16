#!/usr/bin/env python3
"""obsidian-memory health check.

Verified in four layers: config gate -> load/pause state -> index and artifacts -> loopback
write/recall in an isolated environment.
Standard library only; the real vault is never written (loopback tests use a temp directory).
Usage: python3 healthcheck.py
"""
import os
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

HOME = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
PLUGIN = HOME / "plugins" / "obsidian-memory"
CONFIG = HOME / "config.yaml"
INDEX = None  # depends on engine: tree -> engine.sqlite3, legacy -> index.sqlite3 (see the config gate below)
PAUSE = HOME / "obsidian-memory.disabled"

fails = []
warns = []


def note(msg):
    """Yellow flags: optional step skipped or no data yet. Not a failure."""
    print(f"  ⚠️ {msg}")
    warns.append(msg)


def check(cond, ok_msg, bad_msg):
    if cond:
        print(f"  ✅ {ok_msg}")
    else:
        print(f"  ❌ {bad_msg}")
        fails.append(bad_msg)
        return False
    return True


def cfg_section():
    """No hard dependency on pyyaml: read the obsidian_memory top-level block by indentation."""
    if not CONFIG.is_file():
        return {}
    out, inside = {}, False
    for raw in CONFIG.read_text(encoding="utf-8").splitlines():
        if re.match(r"^obsidian_memory:\s*$", raw):
            inside = True
            continue
        if inside:
            if raw.strip() and not raw.startswith((" ", "\t")):
                break
            m = re.match(r"^\s+([\w-]+):\s*(.*)$", raw)
            if m:
                out[m.group(1)] = m.group(2).strip().strip("'\"")
    return out


print("obsidian-memory health check")
print(f"HERMES_HOME = {HOME}\n")

print("1) Config gate (the plugin's own register() reads this block; without it the plugin silently does nothing)")
cfg = cfg_section()
ENGINE = str((cfg or {}).get("engine", "mesh")).strip().lower()
INDEX = HOME / "obsidian-memory-cache" / ("index.sqlite3" if ENGINE == "legacy" else "engine.sqlite3")
check(bool(cfg), f"config.yaml has an obsidian_memory block", "No top-level obsidian_memory block -> register() returns immediately")
if cfg:
    check(cfg.get("enabled", "").lower() == "true", "enabled: true", "enabled is not true")
    vault = Path(cfg.get("vault", "")).expanduser()
    check(bool(cfg.get("vault")) and vault.is_dir(), f"vault exists: {vault}", f"vault unset or missing: {vault}")
    if cfg.get("telegram_owner_id"):
        print("  ✅ telegram_owner_id is set")
    else:
        note("telegram_owner_id is empty -> Telegram only is disabled (CLI/desktop unaffected). To use Telegram, reinstall with --telegram-owner")
    print(f"  ℹ️ capture={cfg.get('capture')} cli={cfg.get('cli')} refresh={cfg.get('refresh_seconds')}s engine={cfg.get('engine','tree')}")

print("\n2) Runtime state")
check(not PAUSE.exists(), "Not paused (no obsidian-memory.disabled)", "Paused: obsidian-memory.disabled exists")
print(f"  ℹ️ Hooks register when the process starts; config changes take effect only after a gateway restart")

print("\n3) Index (SQLite is only a cache and can be rebuilt)")
if not INDEX.is_file():
    note(f"No index yet: {INDEX} -- the plugin has not completed a turn (normal on a fresh install). Restart, send one message, then check here again")
else:
    print(f"  ✅ Index exists: {INDEX}")
    try:
        # A WAL database not held by the gateway has no -shm file, so a plain ro connection
        # cannot open it (unable to open database file); fall back to immutable=1 and then to a
        # normal connection so the health check does not report a false failure.
        last_exc = None
        for uri, use_uri in ((f"file:{INDEX}?mode=ro", True),
                             (f"file:{INDEX}?mode=ro&immutable=1", True),
                             (str(INDEX), False)):
            try:
                from contextlib import closing
                with closing(sqlite3.connect(uri, uri=use_uri)) as c:
                    notes = c.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
                    try:    # the tree engine has no routes table; legacy does
                        routes = c.execute("SELECT COUNT(*) FROM routes").fetchone()[0]
                    except sqlite3.Error:
                        routes = c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
                    row = c.execute("SELECT v FROM meta WHERE k='last'").fetchone()
                break
            except sqlite3.Error as exc:
                last_exc = exc
        else:
            raise last_exc
        age = time.time() - float(row[0]) if row else None
        check(notes > 0, f"{notes} notes indexed / {routes} {'branches' if ENGINE != 'legacy' else 'routes'}", "0 notes in the index")
        if age is not None:
            print(f"  Last refresh: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(row[0])))} ({age/60:.1f} min ago)")
            check(age < 3600, "Refreshed within the last hour -> the read hook is alive", f"Index not refreshed for {age/3600:.1f} h -> the read hook may not be running")
    except sqlite3.Error as exc:
        check(False, "", f"Failed to read the index: {exc}")

print("\n3b) Graph structure (mesh engine only)")
if ENGINE == "mesh" and INDEX.is_file():
    try:
        with closing(sqlite3.connect(f"file:{INDEX}?mode=ro", uri=True)) as c:
            notes = c.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
            edges = c.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
            break_down = dict(c.execute("SELECT kind, COUNT(*) FROM edges GROUP BY kind").fetchall())
            hot = c.execute("SELECT COUNT(*) FROM stats WHERE written>0 OR recalled>0").fetchone()[0]
            pinned = c.execute("SELECT COUNT(*) FROM stats WHERE pinned>0").fetchone()[0]
            vecs = c.execute("SELECT COUNT(*) FROM note_terms").fetchone()[0]
        print(f"  ℹ️ {edges} edges / {vecs} term vectors ({dict(break_down) or 'none'}), "
              f"heat accumulated on {hot} notes, {pinned} pinned")
        check(edges > 0 or notes == 0, f"Edge count matches note count ({edges} edges / {notes} notes)",
              "Notes exist but there is not a single edge -> graph build failed (run a recall or vault.py mesh --write first)")
        check(notes == 0 or edges >= max(1, notes // 4),
              "Edge count matches note count (the graph is holding together)",
              f"Only {edges} edges for {notes} notes -> the threshold may be too strict")
    except sqlite3.Error as exc:
        check(False, "", f"Failed to read mesh tables: {exc}")
    mesh_note = Path(cfg.get("vault", "")).expanduser() / "AgentMemory" / "Mesh.md"
    if mesh_note.is_file():
        print(f"  ✅ Graph view exists: {mesh_note.name}")
    else:
        note(f"No {mesh_note.name} -- optional; generate it with vault.py mesh --write")
elif ENGINE == "mesh":
    print("  ℹ️ Index does not exist yet, skipping (already reported in step 3)")

print("\n4) Artifacts: notes with content in the vault + the candidate queue")
vault = Path(cfg.get("vault", "")).expanduser() if cfg else None
if vault and vault.is_dir():
    root = vault / "AgentMemory"
    managed = [p for p in sorted(root.rglob("*.md"))
               if p.name not in ("index.md", "Directory.md", "Mesh.md")]
    allmd = list(root.rglob("*.md"))
    if managed:
        print(f"  ✅ {len(managed)} notes with content ({len(allmd)} .md files in total, the rest are index.md directory stubs)")
    else:
        note("No notes in the vault yet -- normal on a fresh install; state one fact about yourself and let the agent archive it")
    for p in managed[:10]:
        raw = p.read_text(encoding="utf-8", errors="ignore")
        if "obsidian-memory:mesh" in raw:      # the auto-generated link block is not body text; keep it out of the preview
            raw = raw.split("<!-- obsidian-memory:mesh")[0]
        body = [ln for ln in raw.splitlines() if ln.strip()]
        text = (body[-1] if body else "")[:70]
        print(f"     {p.relative_to(root)}  [{time.strftime('%m-%d %H:%M', time.localtime(p.stat().st_mtime))}]  {text}")
    queue = HOME / "obsidian-memory-cache" / "pending.jsonl"
    if queue.is_file():
        rows = [ln for ln in queue.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        print(f"  Candidate queue: {len(rows)} awaiting judgement ({queue})")
    else:
        print("  Candidate queue: empty (nothing queued yet, or everything was acked)")

print("\n5) Loopback test (temp directory; the real vault is never touched)")
sys.path.insert(0, str(PLUGIN))
try:
    from obsidian_memory.store import Store

    with tempfile.TemporaryDirectory() as tmp:
        # Store requires root to be an already-canonical path; on macOS /var -> /private/var must be resolved
        base = Path(tmp).resolve()
        s = Store(base / "AgentMemory", base / "index.sqlite3", 0)
        probe = "记住 [Projects]：健康检查探针条目"
        wrote = s.capture(probe)
        recall = s.recall("健康检查探针条目")
        check(wrote == 1, "capture wrote successfully (extract + write + index all work)", f"capture returned {wrote}; nothing was written")
        check(bool(recall) and "健康检查" in recall, "recall returns the entry just written", "recall does not return the entry just written")
        print("  ℹ️ Semantic vectors come from Apple NaturalLanguage (embed-macos); if it breaks, retrieval degrades to keyword-only without raising an error")
except Exception as exc:
    check(False, "", f"Loopback test raised: {type(exc).__name__}: {exc}")

print("\n" + "=" * 46)

print("\n6) Graph loopback (temp vault: two notes sharing a term; querying one should surface the other)")
if ENGINE == "mesh":
    try:
        sys.path.insert(0, str(PLUGIN))
        from obsidian_memory.mesh import MeshEngine

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "AgentMemory"
            root.mkdir(parents=True)
            (root / "Coffee").mkdir()
            (root / "Coffee" / "chemex.md").write_text(
                "# chemex\n\nChemex 手冲 咖啡 器具，磨豆机 是 手摇 的\n", encoding="utf-8")
            (root / "Coffee" / "grind.md").write_text(
                "# grind\n\n咖啡 豆 研磨度 记录，手冲 参数 每次 调整\n", encoding="utf-8")
            eng = MeshEngine(root, base / "c" / "engine.sqlite3", 0, "off")
            out, info = eng.recall("Chemex", trace=True)
            paths = info.get("paths") or []
            added = (info.get("mesh") or {}).get("via", {})
            check("Coffee/chemex.md" in paths, "Query hit the seed note", f"Seed note not hit: {paths}")
            check("Coffee/grind.md" in added,
                  "The note sharing a term was pulled in through the graph (graph retrieval works)",
                  f"The graph did not spread to the neighbour (via={added}) -> edges or the diffusion threshold are broken")
    except Exception as exc:
        check(False, "", f"Graph loopback raised: {type(exc).__name__}: {exc}")

if fails:
    print(f"Verdict: problems found, {len(fails)} check(s) failed")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
if warns:
    print(f"Verdict: pipeline works (the install is fine; {len(warns)} ⚠️ are expected empty states or optional steps).")
else:
    print("Verdict: pipeline works (both read and write are running). Writes depend on model judgement, not regex extraction; recall is not always exact -- see the injection gate and the stop-word list.")
