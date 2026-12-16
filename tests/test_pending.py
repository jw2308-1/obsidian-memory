"""Filtering and digesting for the candidate queue: only self-statements are queued, never
instructions, questions, or pleasantries, and the verbatim text is never stored."""
import sys
import tempfile
import time
import json
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from obsidian_memory import Hooks  # noqa: E402

SELF_STATEMENTS = [
    '我的花园里有三种玫瑰。',
    'My preferred editor is VS Code.',
    '我做面包时喜欢用全麦面粉。',
    '我每年都会种番茄，还喜欢种薄荷。',
    '我的专业是艺术史和陶艺，双专业。',
    '我刚发现薄荷适合种在单独的花盆里。',
]
NOT_STATEMENTS = [
    '我该不该种向日葵？',            # question
    '给我找个制作蛋糕的教学视频',   # instruction
    '给我把这行删掉',
    '帮我查一下有没有货',
    '好',                            # pleasantry
    '```\n$ git push\n```',          # command
]


class Stub(Hooks):
    """Borrows only worth_queuing / digest / queue / candidates; builds no retrieval engine."""

    def __init__(self, home, cfg=None):
        self.home = Path(home)
        self.cfg = cfg or {}
        self.lock = __import__('threading').Lock()


class PendingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.h = Stub(self.tmp.name, {'pending_max_chars': 140})

    def test_only_self_statements_queue(self):
        for text in SELF_STATEMENTS:
            self.assertTrue(self.h.worth_queuing(text), text)
        for text in NOT_STATEMENTS:
            self.assertFalse(self.h.worth_queuing(text), text)

    def test_digest_never_copies_long_text(self):
        long = '我喜欢在清晨给植物浇水，' * 40
        out = self.h.digest(long)
        self.assertLessEqual(len(out), 141)
        self.assertNotEqual(out, long)

    def test_queue_stores_digest_not_original(self):
        long = '我打算明年再种一次同样的蔬菜，因为今年的番茄非常好吃，' * 12
        self.assertTrue(self.h.queue(long, 's1', 't1'))
        self.assertFalse(self.h.queue('帮我查一下票价', 's1', 't2'))
        rows = [json.loads(x) for x in self.h.queue_path().read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(rows), 1)                      # the instruction was not queued
        self.assertLess(len(rows[0]['text']), len(long))    # a digest was stored
        self.assertLessEqual(len(rows[0]['text']), 140)

    def test_expired_candidates_dropped_and_file_compacted(self):
        p = self.h.queue_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        old = int(time.time()) - 10 * 24 * 3600
        p.write_text(json.dumps({'id': 'aaaa1111', 'ts': old, 'text': '我的旧习惯是每天跑步。'},
                                ensure_ascii=False) + '\n', encoding='utf-8')
        self.assertEqual(self.h.candidates(), '')           # expired, so not injected
        self.assertEqual(p.read_text(encoding='utf-8'), '')  # and removed from disk too

    def test_keep_limit_and_newest_win(self):
        self.h.cfg['pending_keep'] = 3
        for i in range(6):
            self.h.queue(f'我的第 {i} 个习惯是早起，坚持了 {i} 个月。', 's', f't{i}')
        out = self.h.candidates()
        self.assertIn('第 5 个', out)
        self.assertNotIn('第 0 个', out)


if __name__ == '__main__':
    unittest.main()
