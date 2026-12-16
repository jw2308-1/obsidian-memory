"""Hermes standalone plugin. No model-callable memory tool is registered."""
from pathlib import Path
from collections import OrderedDict
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from .store import Store

log = logging.getLogger('obsidian_memory')

# Hermes major.minor line this plugin has actually been exercised against.
# docs/compatibility.md explains what breaks when it drifts.
SUPPORTED_HERMES = '0.20'
STRICT_ENV = 'OBSIDIAN_MEMORY_STRICT_VERSION'

CANDIDATES = 'pending.jsonl'      # candidate queue: the hook stores summaries only, never verbatim text, and extracts no facts
PENDING_MAX_CHARS = 140           # max characters per candidate summary (cut at a sentence boundary)
PENDING_TTL_HOURS = 72            # a summary lives at most 3 days in the queue, then it is dropped
PENDING_KEEP = 8                  # max entries surfaced per turn (newest first)

# Queue self-descriptive statements only: first person + not a question + not an instruction to the assistant.
_FIRST_PERSON = re.compile(r'(?:\bI\b|\bI\'m\b|\bI’m\b|\bmy\b|\bme\b|\bwe\b|\bour\b|我|俺|咱)', re.I)
_QUESTION = re.compile(r'[?？]|(?:吗|呢|多少|什么|怎么|为什么|哪[个里些])')
_COMMAND = re.compile(r'^(?:请|帮我|给我|麻烦|你|把|别|不要|看一下|查一下|做一下|找一下|重新|现在)'
                      r'|^(?:please|help me|can you|could you|put|move|delete|run|create|find|give me)\b', re.I)
# These words inside a sentence almost always mean "make the assistant do something", not self-description
_INSTRUCTION_ANY = re.compile(r'帮我|请你|麻烦你|放到|放桌面|改一下|重出|重新生成|帮我看|你帮'
                              r'|给我(?:放|传|看|做|改|找|写|发|弄|下载|上传|生成|整理|补|查|算|查一)')
VALVE_BYTES = 30000               # per-turn injection valve (not a content cap): whatever exceeds it is
                                  # simply left out of this turn, with the remainder reported at the end;
                                  # the next turn resumes the scan and candidates are never dropped.
                                  # A turn that drains the queue never reaches this value.

class Hooks:
    def __init__(self, home, cfg):
        self.home = Path(home).resolve()
        self.cfg = cfg
        vault = Path(cfg['vault']).expanduser()
        cache = self.home/'obsidian-memory-cache'
        self.store = self._build_engine(vault, cache, cfg)
        self.budget = max(180,min(4000,int(cfg.get('max_context_bytes',850))))
        self.pending = OrderedDict()
        self.lock = threading.Lock()

    @staticmethod
    def _build_engine(vault, cache, cfg):
        """engine: mesh = graph retrieval (default; edges + diffusion + dynamic priority);
        tree = inverted index + subtree pruning; legacy = the old full directory scan."""
        mode = str(cfg.get('engine', 'mesh')).strip().lower()
        refresh = max(0, min(300, float(cfg.get('refresh_seconds', 5))))
        semantic = str(cfg.get('semantic', 'fallback')).strip().lower()
        priority = str(cfg.get('priority', 'true')).strip().lower() not in ('false', '0', 'off', 'no')
        root = vault / 'AgentMemory'
        if mode in ('mesh', 'tree'):
            try:
                if mode == 'mesh':
                    from .mesh import MeshEngine
                    return MeshEngine(root, cache / 'engine.sqlite3', refresh, semantic,
                                      priority=priority)
                from .engine import TreeEngine
                return TreeEngine(root, cache / 'engine.sqlite3', refresh, semantic)
            except Exception as exc:      # a broken engine must not take the conversation down; fall back to the old implementation
                log.warning('Engine %s unavailable, falling back: %s', mode, type(exc).__name__)
        return Store(root, cache / 'index.sqlite3', refresh)

    def eligible(self, platform, session_id, sender_id, parent_session_id):
        if parent_session_id or not session_id or (self.home/'obsidian-memory.disabled').exists():
            return False
        if platform == 'cli':
            return self.cfg.get('cli',True) is True
        owner = str(self.cfg.get('telegram_owner_id',''))
        if platform != 'telegram' or not owner or str(sender_id) != owner:
            return False
        # Metadata from the runtime, not from the message; fail closed when missing.
        db = (self.home/'state.db').as_uri()+'?mode=ro'
        try:
            from contextlib import closing
            with closing(sqlite3.connect(db, uri=True, timeout=.15)) as c:
                row = c.execute('SELECT source,user_id,chat_id,chat_type FROM sessions WHERE id=?', (session_id,)).fetchone()
                return row == ('telegram', owner, owner, 'dm')
        except sqlite3.Error:
            return False

    @staticmethod
    def text(message):
        if isinstance(message,str):
            return message
        if isinstance(message,list):
            # Allow recall from only text parts; do not archive attachment turns.
            return '\n'.join(p.get('text','') for p in message if isinstance(p,dict) and p.get('type')=='text' and isinstance(p.get('text'),str))
        return ''

    def queue_path(self):
        return self.home/'obsidian-memory-cache'/CANDIDATES

    def worth_queuing(self, body):
        """Queue self-descriptive statements only: first person, not a question, not an instruction to the assistant."""
        if not _FIRST_PERSON.search(body) or _QUESTION.search(body) or _COMMAND.match(body):
            return False
        if _INSTRUCTION_ANY.search(body):
            return False
        # Code blocks, shell commands and bare links are not self-description
        if body.count('```') >= 2 or body.startswith(('$ ', '> ', 'http')):
            return False
        return True

    def digest(self, text):
        """Compress into a summary: collapse whitespace, cut at a sentence boundary up to the limit, never copy a passage whole."""
        limit = max(40, int(self.cfg.get('pending_max_chars', PENDING_MAX_CHARS)))
        flat = ' '.join(text.split())
        if len(flat) <= limit:
            return flat
        cut = flat[:limit]
        for sep in ('。', '！', '；', '. ', '! ', '; '):
            i = cut.rfind(sep)
            if i >= limit // 2:
                return cut[:i + 1].strip()
        return cut[:limit - 1].rstrip('，,、 ') + '…'

    def queue(self, text, session_id='', turn_id=''):
        """Compress the user message into a summary and queue it; anything unfit for archiving is dropped. The next turn's model decides whether to write it."""
        from .store import safe
        if not isinstance(text,str):
            return False
        body = text.strip()
        if len(body) < 8 or not safe(body) or not self.worth_queuing(body):
            return False
        body = self.digest(body)
        p = self.queue_path()
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        rec = json.dumps({'id': hashlib.sha256(f'{session_id}{turn_id}{body}{time.time()}'.encode()).hexdigest()[:8],
                          'ts': int(time.time()), 'text': body}, ensure_ascii=False)
        with self.lock:
            with p.open('a', encoding='utf-8') as f:
                f.write(rec+'\n')
        return True

    def candidates(self):
        p = self.queue_path()
        if not p.is_file():
            return ''
        try:
            lines = p.read_text(encoding='utf-8', errors='ignore').splitlines()
        except OSError:
            return ''
        ttl = max(1, int(self.cfg.get('pending_ttl_hours', PENDING_TTL_HOURS))) * 3600
        keep = max(1, int(self.cfg.get('pending_keep', PENDING_KEEP)))
        now = time.time()
        alive, expired = [], 0
        for line in lines:
            try:
                r = json.loads(line)
                text = str(r['text']).strip()
                rid = r['id']
                ts = float(r.get('ts') or 0)
            except (ValueError, KeyError, TypeError):
                continue
            if not text or now - ts > ttl:
                expired += 1
                continue
            alive.append((ts, rid, text))
        if expired:
            # Expired summaries do not stay on disk: rewrite the queue file with the surviving entries
            with self.lock:
                try:
                    p.write_text(''.join(
                        json.dumps({'id': rid, 'ts': int(ts), 'text': t}, ensure_ascii=False) + '\n'
                        for ts, rid, t in alive), encoding='utf-8')
                except OSError:
                    pass
        alive = alive[-keep:]
        rows, size, skipped = [], 0, 0
        for ts, rid, text in alive:
            item = f'[#{rid}] {text}'   # already a summary, not verbatim text
            # The valve spreads work across turns, it never drops: the first entry is always surfaced,
            # otherwise an oversized candidate would stall in the queue and come back forever.
            # Whatever does not fit afterwards waits for the next turn.
            if rows and size + len(item) > VALVE_BYTES:
                skipped += 1
                continue
            rows.append(item)
            size += len(item)
        if not rows:
            return ''
        head = ('Pending archive candidates (the items below are **summaries** of things he said earlier, '
                'not his exact words). Judge each one: stable fact / preference / decision → '
                'restate it in your own words and write it to the matching category in the vault, '
                '**do not copy the summary text**; one-off questions, small talk, passing mood → discard. '
                'Every single entry must be handled; when done, run '
                'python3 ~/.hermes/plugins/obsidian-memory/vault.py ack <id>)')
        tail = ''
        if skipped:
            tail = (f'\n({skipped} more entries were not expanded this turn because of the per-turn injection '
                    f'valve; handle the ones above first and the rest will be surfaced next turn, '
                    f'or list everything with python3 ~/.hermes/plugins/obsidian-memory/vault.py pending)')
        return head + '\n' + '\n'.join(rows) + tail

    def before(self, session_id='', turn_id='', platform='', sender_id='', parent_session_id='', user_message='', **kw):
        try:
            if not self.eligible(platform,session_id,sender_id,parent_session_id):
                return
            if turn_id and isinstance(user_message,str) and self.cfg.get('capture',True) is True:
                with self.lock:
                    self.pending[session_id,turn_id] = time.monotonic()
                    if len(self.pending)>256:
                        self.pending.popitem(last=False)
            query = self.text(user_message).strip()
            chunks = []
            if query and query.casefold() not in {'hi','hello','ok','你好','好的','谢谢'}:
                context = self.store.recall(query, budget=self.budget)
                if context:
                    log.debug('Recall injected, bytes=%d',len(context.encode()))
                    chunks.append(context)
            pending = self.candidates()
            if pending:
                log.debug('Candidates injected, count=%d',pending.count('\n'))
                chunks.append(pending)
            if chunks:
                return {'context':'\n'.join(chunks)}
        except Exception as exc:
            log.warning('Recall skipped: %s',type(exc).__name__)

    def after(self, session_id='', turn_id='', user_message='', **kw):
        try:
            with self.lock:
                approved = self.pending.pop((session_id,turn_id),None)
            if approved is None or time.monotonic()-approved > 3600 or (self.home/'obsidian-memory.disabled').exists():
                return
            # No regex extraction any more: queue the raw message and let the next turn's model decide whether it lands on disk.
            if self.queue(user_message, session_id, turn_id):
                log.debug('Queued memory candidate')
        except Exception as exc:
            log.warning('Capture skipped: %s',type(exc).__name__)


def hermes_version():
    """Best-effort host version; '' when the host hides it."""
    try:
        import hermes_cli
        return str(getattr(hermes_cli,'__version__','') or '')
    except Exception:
        return ''


def supported_version(version):
    return '.'.join(version.split('.')[:2]) == SUPPORTED_HERMES


def register(ctx):
    # If the host API changed, idle quietly — never keep all of Hermes from starting.
    try:
        from hermes_constants import get_hermes_home
        from hermes_cli.config import load_config_readonly
    except Exception as exc:
        log.warning('obsidian_memory: host API unavailable (%s); plugin idle',
                    type(exc).__name__)
        return
    cfg = load_config_readonly().get('obsidian_memory',{})
    if not isinstance(cfg,dict) or cfg.get('enabled') is not True or not cfg.get('vault'):
        return
    version = hermes_version()
    if version and not supported_version(version):
        note = f'untested Hermes {version} (tested {SUPPORTED_HERMES}.x); hooks may break'
        if os.environ.get(STRICT_ENV):
            log.error('obsidian_memory: %s — refused to load (%s=1)',note,STRICT_ENV)
            return
        log.warning('obsidian_memory: %s — see docs/compatibility.md',note)
    hooks = Hooks(get_hermes_home(),cfg)
    if cfg.get('debug') is True:
        log.setLevel(logging.DEBUG)
    ctx.register_hook('pre_llm_call',hooks.before)
    ctx.register_hook('post_llm_call',hooks.after)
