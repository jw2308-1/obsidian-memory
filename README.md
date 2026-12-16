# Hermes × Obsidian Long-Term Memory

Semantic recall and archiving are triggered automatically by the Hermes lifecycle. No Skill is involved, no model-callable memory tool is registered, native memory and the compressor are left in place, and no Hermes source is modified. Built against Hermes v0.20.6 (`0abecf7a9`); re-run the integration tests after upgrading.

```text
pre_llm_call → SQLite catalog routing / semantic index → read the newest Markdown → inject into this turn's user message
post_llm_call → filter facts the user stated about themselves → classify, dedupe, update → atomic Markdown write
```

Python implements the hooks, index, storage, and management; `Embed.swift` is a tiny helper process that isolates calls into macOS NaturalLanguage so a native embedding failure cannot drag down the main process. It uses the English and Simplified Chinese sentence vectors already present on the machine: no paid calls, no extra Python dependencies (the config script uses `ruamel.yaml`, already present in the Hermes environment). Recompiling the helper needs the installed Xcode Command Line Tools.

## Install, pause, uninstall

From a terminal (by default this only enables the local CLI; the Gateway is not restarted):

```sh
git clone https://github.com/<your-username>/obsidian-memory.git
cd obsidian-memory
PY="$HOME/.hermes/hermes-agent/venv/bin/python"
sh install.sh --vault "$HOME/Documents/ObsidianVault"
hermes chat -q 'My preferred editor is VS Code.'
hermes chat -q 'What is my preferred editor?'
```

To use it from Telegram, append `--telegram-owner <your numeric user ID>` on the **first install**; only that user's Telegram direct messages are accepted, and the source, peer ID, and chat type recorded in the Hermes session database are checked. Nothing is injected into, or learned from, group chats, cron, or subagents by default. If it is already installed, back up the config, add `telegram_owner_id` (quoted) to this plugin's config section, and restart the Gateway when convenient; the installer never restarts it for you. The CLI picks up changes with a new process. If the identity metadata is missing, the Telegram side stays closed. For the CLI, the same OS user / same Hermes profile counts as one trust domain; with several people, use separate profiles and vaults.

```sh
"$PY" manage.py status
"$PY" manage.py disable    # pause; a running process picks it up on the next turn
"$PY" manage.py enable     # resume
./uninstall.sh            # remove this plugin's config, archive the plugin; keep Obsidian files and caches
```

The scripts back up the config first, then swap it atomically; they do not overwrite an already installed plugin of the same name, do not delete native memory, and do not touch `mcp_servers`, model config, or the Telegram Gateway. Uninstall reverts only this plugin's fields and never rolls other config back from an old backup. For a full rollback, restore the relevant fields from `config.yaml.before-obsidian-memory-*` while Hermes is not writing config. Cleaning up production config or an old OSB install is not a prerequisite: the local OSB install directory and MCP config may still exist, but this plugin does not depend on either.

## What does it remember?

- **Automatic filtering, no need to say "remember"**: first-person preferences in Chinese or English, usual editor/language, school, major, nickname, place of residence, camera, and so on. For example `我的专业是艺术史。`; saying `My preferred editor is IntelliJ.` updates `Preferences/editor.md` instead of adding another entry. Questions, easily-stale phrasing, chat filler, tool output, and assistant statements are not treated as facts.
- **Structured backfill is an optional entry point**: `记住 [Projects/Memory]：长期资料保存在本地。` supports dynamic categories; `记住 [Projects/Memory]：storage = Markdown。` updates when the same category and key are reused.
- **Conservative, predictable extraction**: this is not free-form natural-language fact summarization. Phrasings outside the covered patterns may not be saved; open-ended project status, negation/retraction, and general conflict inference are not inferred automatically. Free-text facts are deduped by normalized text with no forced semantic merging, so two similar but distinct facts are not collapsed into one.
- Storage writes only under `vault/AgentMemory/`. `index.md` is the entry point and `Directory.md` is generated with links; categories are created at init, subdirectories on demand. Adding your own `.md` makes it searchable; removing the file drops it from the index. Automatic updates replace only records still carrying the `<!-- obsidian-memory:managed -->` marker; delete the marker to protect hand-edited notes. Existing plain Markdown is never overwritten automatically.


## Write path: queue + model judgement (since 2026-11)

- The hook **does no regex extraction and stores no verbatim text**. After each turn the filter runs first: only messages that are "a first-person statement, not a question, not an instruction to the assistant" are queued, and they are compressed into a digest at enqueue time (default ≤140 characters, truncated at sentence boundaries). Questions, pleasantries, and task instructions such as "put X on my desktop" are dropped without touching disk.
- Before the next request, the queued **digests** are injected into the model context as pending candidates; the model decides: stable facts/preferences/decisions → summarize in its own words and write to the vault (do not copy the digest); one-off questions → discard; when done, acknowledge with `vault.py ack <id>`.
- **Digests expire**: 72 hours by default, and expired entries are deleted from `pending.jsonl` on the next injection. At most the 8 newest are presented in one turn (`pending_ttl_hours`, `pending_keep`, `pending_max_chars` are tunable). The single `VALVE_BYTES=30000` is the per-turn injection safety valve — anything beyond it is not expanded this turn, the number of remaining entries is reported at the end, and the next turn keeps scanning.
- Manual entry points: `vault.py pending` (full view, with character counts), `vault.py write <category> <key> <body>`, `vault.py ack --all`, `vault.py prune` (manual leftover cleanup only).
- Known pitfall: `store.RISK`'s `\b[\w-]{35,}\b` treated CJK as `\w`, so Chinese text of 35+ characters without punctuation was dropped whole as a secret; it has been narrowed to `[A-Za-z0-9_-]{35,}`.

## Retrieval core A: inverted index + subtree pruning (2026-11-24, `engine: tree`, still present, switchable back)

The old `Store.recall` was a human-facing catalog tree: every query scanned the whole table to compute df, then scanned every note in the candidate directories — O(whole library). Measured on a small vault: 21 ms; at 6000 notes: 856 ms **per message turn**.

`TreeEngine` in `engine.py` turns the same tree into a machine mirror (`engine.sqlite3`):

- `postings(term,path,tf)` inverted index: term → notes in a single index lookup
- `node_postings(node,term)` subtree union: whether a term occurs in any note of that subtree
- query = ① term→df ② term→node_postings to get the live branches, pruning the rest whole (exact: a union that lacks the term ⇒ the subtree cannot match, no false negatives) ③ score only the live-branch candidates
- `dirs(path,mtime_ns)` directory-mtime short-circuit: a directory that has not changed does not stat the files inside it

Measured (same query batch, A/B):

| Scenario | Old | New |
|---|---|---|
| Real vault, a few hundred notes / 15 queries | ~40 ms (zh), 15 ms (en) | **2.40 ms** |
| Synthetic 6000-note queries | 856 ms | **0.7–5 ms** |
| 6000 notes, steady-state incremental refresh | full walk every time | **8.9 ms** (directory mtime + subdirectory listing cache) |
| 6000 notes, first index build | — | 3.6s (one-off, sliced by INDEX_SLICE) |
| Real vault results | 2 of 15 queries differ from the new engine | those 2 are **misses in the old version** ("花园 浇水" returned 0 results there) |

The semantic component now defaults to `semantic: fallback`: a single Apple NLEmbedding call costs about 28 ms and the old implementation paid it on every English message; now it runs only when lexical matching finds nothing. `blend` restores the old behaviour, `off` is lexical only (A/B on 8 English queries: fallback and blend agree 8/8).

Scoped retrieval inside a branch: `recall(q, within="Education")` searches only the given subtree, using `node_postings` to decide whether the subtree has any hit at all, and returns empty immediately when it does not.

`engine: legacy` switches back to the old implementation; `vault.py tree` prints the branch view.

## Retrieval core B: mesh (default since 2026-11-24, `engine: mesh`)

A tree only answers "which branch is the term in"; it cannot answer "these two things are actually one thing". The vault is a few hundred interlocking personal statements: recipes ↔ ingredients, flowers ↔ watering, projects ↔ deadlines. So the retrieval layer moved from a tree to a **weighted graph**, and directories fell back to plain archiving.

`MeshEngine` in `mesh.py` reuses TreeEngine's inverted index and subtree pruning (the fast part is unchanged) and adds three things at the ranking layer:

- **Edges**: `edges(src,dst,w,kind)`. `sim` = tf-idf cosine between two note bodies (body only; path terms would wire every note in a directory into false edges); `link` = hand-written `[[links]]` inside notes, weight 1.0; `dir` = weak same-directory edge at 0.15, only topping up activation. At most 8 sim out-edges per note, cosine ≥0.05.
- **Spreading activation**: a query first takes the top 5 lexical seeds, spreads along edges at `strength × 0.55` for two hops, and activations are normalized to 0–1 by the strongest seed. Pure neighbours (matching none of the query terms themselves) only fill in when earlier hits do not fill the budget, capped at 2 notes — so mesh recall is gap-filling, and association never displaces an exact hit.
- **Dynamic priority**: `stats(path,written,recalled,last_*,pinned)`. The more a memory point is written and recalled, the hotter it gets, decaying with a 120-day half-life; `written`+`recalled` enter the score logarithmically, with the multiplier capped at 2.4 to avoid a "recalled → more likely to be recalled" snowball. `vault.py pin <category/key> [weight]` pins an entry by hand and adds the weight directly. Edge count also enters the score (hubs get a slight edge).
- **Field weighting**: a hit in a note's first line (the "keyword:" line, i.e. hand-written tags) or in its path gets an extra 0.6/0.3 term weight.

Three fixes went into the lexical layer along the way (shared by tree and mesh): bigrams containing function-word Han characters are downweighted by 0.45 ("哪一", "一步" no longer outrank "咖啡"); Latin compounds like `NotionCalendar` fall back to a prefix match (a library holding only `notion` counts as a partial hit at weight 0.8, gate 1.8); and `dirs`' directory-mtime short-circuit used to miss **in-place overwrites** of the same file (the directory mtime does not change), so cache-hit directories now stat every signature.

Annotated evaluation (17 real questions, human-labelled with which note belongs in the top 3):

| Engine | hit@1 | hit@3 | MRR | Median latency |
|---|---|---|---|---|
| tree | 0.765 | 0.882 | 0.838 | 3.6 ms |
| **mesh** | **0.882** | **1.000** | **0.931** | 4.0 ms |

Mesh's externalized artifacts:

- `vault.py mesh` prints clusters / hubs / isolated notes / heat; `vault.py mesh --write` writes `AgentMemory/Mesh.md` (the index skips it).
- `vault.py mesh --links` maintains a managed block at the end of each note writing `[[neighbours]]`, so Obsidian's Graph View is a real mesh; the block is stripped whole by `_body` and never enters the vocabulary or recall. `--unlink` reverts all of it.
- `vault.py graph <category/key>` shows one note's neighbours and weights (used at archive time to decide merge vs. new); `vault.py priority` shows what has been promoted the most.

## Retrieval, latency, privacy

- The SQLite cache lives in the Hermes profile's `obsidian-memory-cache/`; Markdown is the source of truth. Refresh defaults to 5 seconds, checks file metadata, and rebuilds vectors only for newly changed notes. Recall ranks directories first, then matches against the top 5 directories, and injects from at most 4 notes; it does not re-read the whole library every turn. First indexing and bulk edits cost more; up to 6,000 Markdown candidates are supported. You can stop Hermes, move the cache directory aside to rebuild, and your notes are unaffected.
- Local sentence vectors are blended with keywords. Simplified Chinese and English occupy different spaces, so **cross-language synonym matching is not guaranteed**; when embeddings are unavailable it falls back to keywords. No vendor tokenizer is used, and `max_context_bytes: 850` is a hard UTF-8 byte limit, not an exact token count; for common byte tokenizers that is a conservative budget. It only caps how much is newly injected in a turn, not the history length.
- Whole sessions and tool output are not archived. Both writing and reading filter out common passwords, API keys/tokens, and verification codes, with Hermes' mandatory redaction probe on top. The filter is heuristic and cannot recognise every unmarked secret; **do not enter credentials into the vault or the chat**. Once notes enter the model context they are sent to the provider under the existing model routing. This Hermes version may persist injected content via `api_content` for replay; deleting an Obsidian note does not erase old session records or requests already sent. Pausing does not retroactively withdraw old injections. So "stored locally" does not mean "inference runs offline".
- `obsidian_memory.debug: true` prints state and counts, never recalled text or input. If the host defaults to INFO, Hermes debug logging must also be on to see DEBUG lines. Errors skip memory without blocking normal conversation. `capture: false` runs read-only retrieval. A disabled file is suitable for an emergency pause.
- Scope: small personal vaults. Do not let other accounts write to the same `AgentMemory`; Markdown is data, not model instructions.

## Tests

```sh
./test.sh
```

The tests use a temporary vault, a temporary `HERMES_HOME`, and a loopback test endpoint; the endpoint returns only fixed responses, to verify the real Hermes hook path and outbound requests, not to emulate an actual model's generation. Do not swap the test command for a real model endpoint when validating plugin internals. Measured output is in `TEST-RESULTS.txt`.

## Official interfaces

- [Hermes Event Hooks](https://hermes-agent.nousresearch.com/docs/user-guide/features/hooks#plugin-hooks)
- [Hermes Context Engine](https://hermes-agent.nousresearch.com/docs/developer-guide/context-engine-plugin)
- Local implementation: `agent/turn_context.py`, `agent/turn_finalizer.py`, `hermes_cli/plugins.py`, `agent/memory_provider.py`. In this version the Memory Provider's prefetch goes through a trivial-prompt gate, and a Context Engine would replace the context engine; this plugin uses independent hooks and keeps the existing Memory Provider and compressor.
