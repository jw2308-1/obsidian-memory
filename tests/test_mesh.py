"""Behaviour tests for the mesh engine: graph, spreading, priority, incrementality, isolation.

Run: python3 -m unittest discover -s tests -p 'test_mesh.py' -v
"""
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from obsidian_memory.mesh import MeshEngine  # noqa: E402


class MeshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / "AgentMemory"
        self.db = base / "cache" / "engine.sqlite3"
        self.root.mkdir(parents=True)

    def note(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {p.stem}\n\n{text}\n", encoding="utf-8")

    def engine(self, **kw):
        return MeshEngine(self.root, self.db, 0, "off", **kw)

    def paths(self, eng, q):
        _, info = eng.recall(q, trace=True)
        return (info or {}).get("paths") or []

    # ---- 1. Graph edges: similar notes are really linked, and activation spreads to them ----
    def test_neighbor_injection(self):
        self.note("Coffee/chemex.md", "Chemex 手冲 咖啡 器具，磨豆机 是 手摇 的")
        self.note("Coffee/grind.md", "咖啡 豆 研磨度 记录，手冲 参数 每次 调整")
        eng = self.engine()
        got = self.paths(eng, "Chemex")
        self.assertIn("Coffee/chemex.md", got)
        # grind.md does not contain the word Chemex; it can only be pulled in through an edge
        self.assertIn("Coffee/grind.md", got, got)
        _, info = eng.recall("Chemex", trace=True)
        self.assertGreaterEqual(info["mesh"]["added"], 1)

    # ---- 2. Weak edges must not inject on their own: unrelated notes in the same directory stay out ----
    def test_dir_edge_never_injects_alone(self):
        self.note("Coffee/chemex.md", "Chemex 手冲 咖啡 器具，磨豆机 是 手摇 的")
        self.note("Coffee/taxes.md", "报税 表格 截止 日期 州税 联邦税 抵扣")
        got = self.paths(self.engine(), "Chemex")
        self.assertIn("Coffee/chemex.md", got)
        self.assertNotIn("Coffee/taxes.md", got, got)

    # ---- 3. Dynamic priority: the repeatedly mentioned/recalled note wins a tie ----
    def test_priority_promotes_mentioned_note(self):
        self.note("Projects/a.md", "记忆 检索 结构 设计 方案 甲")
        self.note("Projects/b.md", "记忆 检索 结构 设计 方案 乙")
        eng = self.engine()
        first = self.paths(eng, "记忆 检索 结构")
        self.assertEqual(len(first), 2, first)
        loser, winner = first[1], first[0]
        with eng._open() as c, c:
            now = time.time()
            c.execute("INSERT OR REPLACE INTO stats(path,written,recalled,"
                      "last_written,last_recalled,pinned) VALUES (?,?,?,?,?,?)",
                      (loser, 4, 9, now, now, 0.0))
        again = self.paths(self.engine(), "记忆 检索 结构")
        self.assertEqual(again[0], loser, again)

    def test_pin_overrides(self):
        self.note("Projects/a.md", "记忆 检索 结构 设计 方案 甲")
        self.note("Projects/b.md", "记忆 检索 结构 设计 方案 乙")
        eng = self.engine()
        order = self.paths(eng, "记忆 检索 结构")
        pinned = order[-1]
        with eng._open() as c, c:
            c.execute("INSERT OR REPLACE INTO stats(path,written,recalled,"
                      "last_written,last_recalled,pinned) VALUES (?,?,?,?,?,?)",
                      (pinned, 0, 0, None, None, 2.0))
        self.assertEqual(self.paths(self.engine(), "记忆 检索 结构")[0], pinned)

    # ---- 4. Incremental: after a note is edited, its old edges must disappear ----
    def test_edges_follow_edits(self):
        self.note("Coffee/chemex.md", "Chemex 手冲 咖啡 器具 磨豆机")
        self.note("Coffee/grind.md", "咖啡 豆 研磨度 手冲 参数")
        eng = self.engine()
        eng.refresh(force=True)
        with eng._open() as c:
            n = c.execute("SELECT COUNT(*) FROM edges WHERE kind='sim'").fetchone()[0]
        self.assertGreaterEqual(n, 2, "two similar notes should be joined by edges in both directions")
        self.note("Coffee/grind.md", "报税 表格 截止 州税 抵扣 材料")
        eng.refresh(force=True)
        with eng._open() as c:
            n = c.execute("SELECT COUNT(*) FROM edges WHERE kind='sim'").fetchone()[0]
        self.assertEqual(n, 0, "old sim edges must be fully deleted once the content is replaced")

    # ---- 5. Determinism + isolation ----
    def test_deterministic_and_sandboxed(self):
        self.note("Coffee/chemex.md", "Chemex 手冲 咖啡 器具")
        eng = self.engine()
        eng._after_recall = lambda paths: None
        a = self.paths(eng, "咖啡 器具")
        b = self.paths(self.engine(), "咖啡 器具")
        self.assertEqual(a, b)
        outside = Path(self.tmp.name) / "outside.md"
        outside.write_text("远程 秘密 笔记 咖啡", encoding="utf-8")
        (self.root / "Coffee" / "leak.md").symlink_to(outside)
        got = self.paths(self.engine(), "远程 秘密")
        self.assertEqual(got, [], "a note reached through a symlink must not enter the index")

    # ---- 6. Graph view ----
    def test_mesh_map(self):
        self.note("Coffee/chemex.md", "Chemex 手冲 咖啡 器具 磨豆机")
        self.note("Coffee/grind.md", "咖啡 豆 研磨度 手冲 参数")
        self.note("Garden/roses.md", "玫瑰 花期 园艺 修枝")
        m = self.engine().mesh_map()
        self.assertEqual(m["notes"], 3)
        self.assertTrue(any(len(c) >= 2 for c in m["clusters"]), m["clusters"])
        self.assertIn("Garden/roses.md", m["isolated"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
