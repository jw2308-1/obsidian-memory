# Obsidian Memory for Hermes Agent

A local-first, graph-based long-term memory plugin for [Hermes Agent](https://hermes-agent.nousresearch.com), backed by an Obsidian-compatible Markdown vault.

Obsidian Memory gives Hermes persistent memory across conversations. It combines local semantic search, inverted indexing, graph-based retrieval, and dynamic memory prioritization to retrieve relevant information from previous interactions.

Memories are stored as human-readable Markdown files that you can inspect, edit, organize, and manage directly in Obsidian.

The plugin integrates through Hermes lifecycle hooks without modifying Hermes source code or replacing its native memory system.

## Features

- **Persistent memory** — Retain useful information across conversations and sessions.
- **Local-first storage** — Store knowledge in Markdown files on your own machine.
- **Graph-based retrieval** — Discover relationships between notes through shared terms, explicit links, and directory relationships.
- **Dynamic prioritization** — Adjust memory relevance based on usage and retrieval history.
- **Semantic search** — Use native Apple NaturalLanguage embeddings on macOS.
- **Incremental indexing** — Update the search index when notes change.
- **Bilingual retrieval** — Support English and Simplified Chinese.
- **Obsidian integration** — Browse and edit memories using standard Markdown and Obsidian links.
- **Automatic lifecycle integration** — Retrieve relevant context before model calls and queue memory candidates after conversations.
- **Configurable retrieval engines** — Choose between Mesh, Tree, and Legacy retrieval.
- **Telegram access controls** — Optionally restrict memory access to a configured owner's direct messages.
- **No additional paid embedding API** — Semantic retrieval runs locally when supported.

## Table of Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Quick Start](#quick-start)
- [How It Works](#how-it-works)
- [Memory Management](#memory-management)
- [Configuration](#configuration)
- [Retrieval Architecture](#retrieval-architecture)
- [Performance](#performance)
- [Privacy and Security](#privacy-and-security)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [Uninstallation](#uninstallation)
- [License](#license)

## Requirements

| Component | Requirement |
|---|---|
| Hermes Agent | Installed and configured |
| Python | Python environment compatible with Hermes Agent |
| ruamel.yaml | Required by the configuration manager |
| Obsidian Vault | An existing, writable directory |
| macOS | Required for native Apple semantic embeddings |
| Xcode Command Line Tools | Required to compile the Swift embedding helper |
| Obsidian application | Optional, recommended for browsing and editing notes |
| Git | Optional when installing from a ZIP archive |

The plugin was developed against Hermes Agent v0.20.6.

Compatibility with other Hermes versions may vary. Run the integration tests after upgrading Hermes.

### Platform Support

| Platform | Retrieval support |
|---|---|
| macOS | Keyword, graph-based, and native semantic retrieval |
| Linux | Keyword and graph-based retrieval by design, without Apple embeddings |
| Windows | Not officially tested |

When native semantic embeddings are unavailable, the plugin can fall back to keyword-based retrieval.

## Installation

### Step 1 — Install Hermes Agent

Install and configure [Hermes Agent](https://hermes-agent.nousresearch.com) before installing this plugin.

The installer expects the default Hermes Python environment at:

```text
~/.hermes/hermes-agent/venv/bin/python
```

If Hermes uses a different Python environment, specify it before installation:

```bash
export HERMES_PYTHON="/path/to/hermes/venv/bin/python"
```

### Step 2 — Prepare Your Obsidian Vault

You can use an existing Obsidian vault or create a new directory.

For a new vault:

```bash
mkdir -p "$HOME/Documents/ObsidianVault"
```

You can then open this directory as a vault in Obsidian.

The plugin stores its notes inside an `AgentMemory` subdirectory.

### Step 3 — Install Xcode Command Line Tools (macOS)

To enable native semantic embeddings, install Apple's command-line development tools:

```bash
xcode-select --install
```

Skip this step if they are already installed.

### Step 4 — Download the Plugin

Choose one of the following installation methods.

#### Option A — Download ZIP

1. Open the [GitHub repository](https://github.com/jw2308-1/obsidian-memory).
2. Click the green **Code** button.
3. Select **Download ZIP**.
4. Extract the archive to your Desktop.
5. Open Terminal.

Enter the extracted directory:

```bash
cd "$HOME/Desktop/obsidian-memory-main"
```

Adjust the path if you extracted the archive elsewhere.

#### Option B — Git Clone

```bash
git clone https://github.com/jw2308-1/obsidian-memory.git
cd obsidian-memory
```

### Step 5 — Install

Run the following command from the project directory:

```bash
sh install.sh --vault "$HOME/Documents/ObsidianVault"
```

If you already have an Obsidian vault, replace the path with its actual location.

For example:

```bash
sh install.sh --vault "$HOME/Documents/My Notes"
```

The installer will:

1. Validate the Hermes configuration and vault directory.
2. Prepare the plugin files.
3. Attempt to compile the native embedding helper on macOS.
4. Back up the existing Hermes configuration.
5. Install the plugin and update the configuration.

The installer refuses to overwrite an existing installation of the same plugin.

Restart the Hermes CLI after installation. If you use the Hermes Gateway, restart it separately when appropriate.

### Step 6 — Verify Installation

From the project directory, run:

```bash
PY="${HERMES_PYTHON:-$HOME/.hermes/hermes-agent/venv/bin/python}"
"$PY" manage.py status
```

A successful installation should report:

```text
'plugin_installed': True
'paused': False
```

This confirms that the plugin directory exists and the plugin is not paused. Test retrieval separately to verify the full integration.

## Quick Start

### Test Memory Retrieval

You can create a sample memory manually to verify the Markdown storage and retrieval workflow.

From the project directory:

```bash
PY="${HERMES_PYTHON:-$HOME/.hermes/hermes-agent/venv/bin/python}"
export OBSIDIAN_VAULT="$HOME/Documents/ObsidianVault"

"$PY" vault.py write Preferences editor \
  "My preferred code editor is VS Code."
```

Use the same vault path you selected during installation.

The following file should appear:

```text
ObsidianVault/
└── AgentMemory/
    └── Preferences/
        └── editor.md
```

Start a new Hermes conversation:

```bash
hermes chat -q "What is my preferred code editor?"
```

The plugin should retrieve the relevant note and provide it to the model as context.

The final answer depends on the configured model and Hermes integration.

### Automatic Memory Capture

During normal conversations, the plugin identifies potential long-term memory candidates from eligible user messages.

For example:

> I prefer Python for data analysis.

> My preferred editor is VS Code.

> I usually organize my projects by topic.

Eligible statements may be queued for evaluation during a subsequent model call.

The model is prompted to determine whether each candidate represents a useful long-term fact, preference, or decision.

Automatic archival depends on the model's ability to follow these instructions and use the available tools.

## How It Works

The plugin integrates with two Hermes lifecycle hooks.

### Before a Model Call — `pre_llm_call`

1. Validate the session and platform.
2. Check whether memory access is enabled.
3. Search the local memory index.
4. Retrieve relevant Markdown content.
5. Include eligible pending memory candidates.
6. Inject the resulting context into the model request.

### After a Model Call — `post_llm_call`

1. Verify that the interaction originated from an eligible session.
2. Filter unsuitable messages and potential sensitive information.
3. Identify statements that may contain persistent information.
4. Normalize and shorten eligible text.
5. Store candidates in a local pending queue.

During a subsequent model call, the model is instructed to evaluate pending candidates, archive useful information, and acknowledge processed entries.

### Data Flow

```mermaid
flowchart TD
    A[User Message] --> B[Hermes Lifecycle Hooks]
    B --> C[Local Retrieval Engine]
    C --> D[Relevant Markdown Notes]
    D --> E[Model Context]
    E --> F[Model Response]
    F --> G[Candidate Filtering]
    G --> H[Local Pending Queue]
    H --> I[Evaluation on a Later Turn]
    I --> J{Useful Long-Term Memory?}
    J -->|Yes| K[Write Markdown Note]
    J -->|No| L[Discard Candidate]
    K --> M[Incremental Index Update]
    M --> C
```

## Memory Management

### Storage Structure

An example vault structure:

```text
ObsidianVault/
└── AgentMemory/
    ├── Preferences/
    │   ├── editor.md
    │   └── language.md
    ├── Projects/
    │   └── example-project.md
    ├── Education/
    │   └── subject.md
    └── Profile/
        └── preferences.md
```

Markdown files are the primary source of stored knowledge.

SQLite databases provide search indexes and retrieval metadata.

You can edit your notes directly in Obsidian or another Markdown editor.

### Command-Line Management

Run these commands from the project directory.

Set the Python interpreter and vault path first:

```bash
PY="${HERMES_PYTHON:-$HOME/.hermes/hermes-agent/venv/bin/python}"
export OBSIDIAN_VAULT="$HOME/Documents/ObsidianVault"
```

| Command | Description |
|---|---|
| `"$PY" manage.py status` | Check installation and pause status |
| `"$PY" manage.py disable` | Pause memory access |
| `"$PY" manage.py enable` | Resume memory access |
| `"$PY" vault.py pending` | List pending memory candidates |
| `"$PY" vault.py tree` | Inspect the indexed directory structure |
| `"$PY" vault.py mesh` | Inspect memory relationships and clusters |
| `"$PY" vault.py priority` | Inspect memory priorities |
| `"$PY" vault.py graph Preferences/editor` | Inspect relationships for a specific note |
| `"$PY" vault.py ack <id>` | Acknowledge a processed candidate |
| `"$PY" vault.py ack --all` | Clear all pending candidates |

Replace `<id>` with an actual candidate ID.

### Writing a Memory

```bash
"$PY" vault.py write Preferences language \
  "I prefer Python for data analysis."
```

### Visualizing Memory Relationships

Generate a Markdown overview of the memory graph:

```bash
"$PY" vault.py mesh --write
```

Generate managed Obsidian links between related notes:

```bash
"$PY" vault.py mesh --links
```

Remove the automatically managed links:

```bash
"$PY" vault.py mesh --unlink
```

These commands can modify files in your vault. Back up important notes before performing bulk modifications.

### Pausing and Resuming

Pause the plugin:

```bash
"$PY" manage.py disable
```

Resume the plugin:

```bash
"$PY" manage.py enable
```

Pausing does not delete existing notes or cached data.

## Configuration

The installer updates the Hermes configuration file.

Default location:

```text
~/.hermes/config.yaml
```

The following is an example configuration:

```yaml
obsidian_memory:
  enabled: true
  vault: ~/Documents/ObsidianVault
  cli: true
  telegram_owner_id: ""
  capture: true
  refresh_seconds: 5
  max_context_bytes: 850
  engine: mesh
  semantic: fallback
  priority: true
  pending_max_chars: 140
  pending_ttl_hours: 72
  pending_keep: 8
  debug: false
```

### Configuration Reference

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable the plugin |
| `vault` | User-defined | Path to the Obsidian vault |
| `cli` | `true` | Enable local CLI access |
| `telegram_owner_id` | Empty | Authorized Telegram user ID |
| `capture` | `true` | Enable new memory candidate capture |
| `refresh_seconds` | `5` | Index refresh interval |
| `max_context_bytes` | `850` | Maximum byte budget for retrieved note context |
| `engine` | `mesh` | Retrieval engine |
| `semantic` | `fallback` | Semantic search strategy |
| `priority` | `true` | Enable dynamic prioritization |
| `pending_max_chars` | `140` | Maximum candidate length |
| `pending_ttl_hours` | `72` | Candidate expiration period |
| `pending_keep` | `8` | Maximum recent candidates presented per turn |
| `debug` | `false` | Enable additional diagnostic logging |

The retrieved-note context budget and pending-candidate context are managed separately.

### Telegram Integration

To enable Telegram access during initial installation:

```bash
sh install.sh \
  --vault "$HOME/Documents/ObsidianVault" \
  --telegram-owner YOUR_NUMERIC_TELEGRAM_ID
```

Replace `YOUR_NUMERIC_TELEGRAM_ID` with your actual Telegram user ID.

The plugin checks:

- Session source
- Sender identity
- Chat identity
- Direct-message status

Group conversations and unauthorized Telegram users are excluded from memory access.

Telegram access is disabled by default.

Restart the Hermes Gateway after changing its configuration.

## Retrieval Architecture

Obsidian Memory provides three retrieval engines.

### 1. Legacy Engine

The original retrieval implementation.

It uses directory routing and note-level matching to identify relevant information.

This engine remains available for compatibility and comparison.

```yaml
engine: legacy
```

### 2. Tree Engine

The Tree engine uses an inverted index and hierarchical directory structure to reduce unnecessary searches.

Its main components include:

- Term-to-document posting lists
- Subtree term indexes
- Directory-level pruning
- Incremental metadata refresh
- Cached document frequencies

Instead of scanning every note for every query, the engine uses indexed terms to locate candidate documents and eliminate irrelevant branches.

```yaml
engine: tree
```

### 3. Mesh Engine

The Mesh engine is the default retrieval engine.

It extends indexed retrieval by modeling relationships between notes as a weighted graph.

A traditional directory structure organizes information by location. A graph allows related information to be discovered across different directories.

```yaml
engine: mesh
```

#### Relationship Types

| Edge type | Description |
|---|---|
| `sim` | Content similarity based on shared terms and TF-IDF weighting |
| `link` | Explicit relationships through Obsidian links |
| `dir` | Weak relationships between notes in the same directory |

#### Spreading Activation

When a query retrieves a relevant note, activation can propagate through weighted relationships to nearby notes.

This allows the engine to discover related information even when a secondary note does not directly match every query term.

For example:

```mermaid
graph LR
    A[Garden Planning] --- B[Planting Schedule]
    A --- C[Equipment]
    B --- D[Seasonal Weather]
    C --- E[Maintenance]
    D --- E
```

A question about planting schedules may also benefit from related weather information stored elsewhere in the vault.

#### Dynamic Memory Prioritization

The Mesh engine incorporates retrieval history and time-dependent weighting to adjust note priorities.

Frequently accessed memories can receive greater relevance, while older activity gradually loses influence.

Priority weighting can be disabled:

```yaml
priority: false
```

## Semantic Search

On macOS, the plugin uses Apple's NaturalLanguage framework through a small Swift helper.

The helper runs as a separate process to isolate native embedding failures from the Hermes process.

Supported semantic search modes:

| Mode | Behavior |
|---|---|
| `fallback` | Use semantic retrieval when lexical matching produces no results |
| `blend` | Combine lexical and semantic retrieval |
| `off` | Disable semantic retrieval |

Example:

```yaml
semantic: fallback
```

English and Simplified Chinese use separate embedding spaces. Cross-language semantic matching is not guaranteed.

No external embedding API is required.

## Performance

The following results come from development benchmarks reported for this project.

Performance depends on hardware, vault structure, query distribution, and embedding availability.

### Indexing and Retrieval

| Benchmark | Original implementation | Indexed implementation |
|---|---:|---:|
| Synthetic 6,000-note query | 856 ms | 0.7–5 ms |
| Incremental refresh, 6,000 notes | Full directory scan | 8.9 ms |
| Initial index construction, 6,000 notes | — | 3.6 s |

### Retrieval Quality

A small development evaluation was performed using 17 manually annotated queries.

| Engine | Hit@1 | Hit@3 | MRR | Median latency |
|---|---:|---:|---:|---:|
| Tree | 76.5% | 88.2% | 0.838 | 3.6 ms |
| Mesh | 88.2% | 100% | 0.931 | 4.0 ms |

- **Hit@1** — Percentage of queries where the expected note ranked first.
- **Hit@3** — Percentage of queries where the expected note appeared in the top three results.
- **MRR** — Mean Reciprocal Rank.

These results represent a limited internal evaluation. They are not independently verified benchmarks or guarantees of performance on other datasets.

## Privacy and Security

### Local Storage

The plugin stores memory-related data locally.

| Data | Default location |
|---|---|
| Markdown memories | `<vault>/AgentMemory/` |
| Search indexes | `~/.hermes/obsidian-memory-cache/` |
| Pending candidates | `~/.hermes/obsidian-memory-cache/pending.jsonl` |
| Configuration | `~/.hermes/config.yaml` |
| Installed plugin | `~/.hermes/plugins/obsidian-memory/` |

Custom Hermes profiles may use different locations.

### Candidate Retention

The plugin filters eligible user messages before queuing them.

By default:

- Candidates are limited to 140 characters.
- Candidates expire after 72 hours.
- Up to eight recent candidates are presented per turn.
- Expired candidates are removed during subsequent queue processing.

The current digest implementation normalizes whitespace and shortens longer statements.

**Short eligible messages may be stored verbatim. Truncation does not guarantee anonymization or removal of sensitive information.**

The candidate queue is stored as plaintext JSONL.

### Sensitive Information

The plugin includes heuristic filtering for common sensitive content, including credentials and authentication-related information.

These filters cannot identify every possible secret.

Do not rely on the plugin as a password manager or secure storage system.

Avoid entering confidential credentials, private keys, authentication tokens, or other highly sensitive information into conversations or memory notes.

### Model Provider Visibility

Although storage, indexing, and supported embeddings operate locally, retrieved notes and pending candidates can become part of the context sent to the configured language model.

If Hermes uses a remote model provider, that provider may receive memory-related content.

Users requiring fully local processing must also consider their Hermes model configuration, tools, logging, backups, and synchronization services.

### Disabling Capture

To prevent new automatic memory candidates from being collected:

```yaml
obsidian_memory:
  capture: false
```

Existing notes may still be retrieved, and previously queued candidates may still be presented.

To pause the plugin entirely:

```bash
"$PY" manage.py disable
```

### Access Isolation

Local CLI sessions within the same Hermes profile share the same memory environment.

Use separate operating-system accounts or Hermes profiles when multiple people use the same machine.

Treat externally supplied Markdown notes as untrusted content. Review imported notes before making them available to the agent.

## Project Structure

```text
obsidian-memory/
├── obsidian_memory/
│   ├── __init__.py
│   ├── plugin.yaml
│   ├── store.py
│   ├── engine.py
│   ├── mesh.py
│   ├── embedding.py
│   └── Embed.swift
├── tests/
│   ├── test_memory.py
│   ├── test_mesh.py
│   ├── test_pending.py
│   └── integration.py
├── config.example.yaml
├── healthcheck.py
├── install.sh
├── manage.py
├── test.sh
├── uninstall.sh
├── vault.py
├── .gitignore
├── LICENSE
└── README.md
```

| File | Responsibility |
|---|---|
| `__init__.py` | Hermes lifecycle hooks and candidate management |
| `store.py` | Markdown storage, filtering, and legacy retrieval |
| `engine.py` | Inverted indexing and tree-based retrieval |
| `mesh.py` | Graph construction and dynamic prioritization |
| `embedding.py` | Python interface to the embedding helper |
| `Embed.swift` | Native Apple NaturalLanguage embeddings |
| `manage.py` | Installation and configuration management |
| `vault.py` | Memory inspection and maintenance commands |
| `healthcheck.py` | Diagnostic checks |

## Testing

Run the test suite from the project directory:

```bash
sh test.sh
```

The test runner compiles the Swift embedding helper when necessary, runs unit tests, and starts the integration test.

The full test runner requires the appropriate macOS development tools and Hermes environment.

Test coverage includes:

- Markdown memory storage
- Memory retrieval
- Semantic matching
- Graph relationships
- Spreading activation
- Dynamic prioritization
- Incremental index updates
- Candidate filtering and length limits
- Candidate expiration
- Directory boundary checks
- Plugin lifecycle integration
- Telegram session restrictions
- Installation and uninstallation

Integration tests use temporary directories and a local model endpoint with predefined responses.

They verify plugin behavior and request construction without requiring a paid model API.

A skipped integration test should not be interpreted as a successful end-to-end test.

## Troubleshooting

### The installer cannot find Python

Check your Hermes installation or specify the correct interpreter:

```bash
export HERMES_PYTHON="/path/to/hermes/venv/bin/python"
```

### The vault directory does not exist

Create the directory before installing:

```bash
mkdir -p "$HOME/Documents/ObsidianVault"
```

Alternatively, provide the path to an existing vault.

### Semantic search is unavailable

Verify that Xcode Command Line Tools are installed:

```bash
xcode-select -p
```

If the native embedding helper cannot be compiled or initialized, keyword-based retrieval remains available.

### The plugin is installed but does not retrieve memories

Check the installation status:

```bash
PY="${HERMES_PYTHON:-$HOME/.hermes/hermes-agent/venv/bin/python}"
"$PY" manage.py status
```

Verify that:

- The plugin is enabled.
- The plugin is not paused.
- The configured vault path is correct.
- Markdown notes exist inside `AgentMemory/`.
- Hermes has been restarted.
- The installed Hermes version is compatible.
- The current session is authorized to access memory.

### The installer reports an existing installation

The installer intentionally prevents accidental overwrites.

Back up your configuration and vault before replacing an existing installation.

## Updating

To update an existing installation:

1. Back up your vault and Hermes configuration.
2. Download the latest project version.
3. Record any custom plugin configuration.
4. Uninstall the existing plugin using its management script.
5. Install the updated version using the same vault path.
6. Restore any custom plugin settings.
7. Resume the plugin if it remains paused.
8. Restart Hermes and verify retrieval.

```bash
sh uninstall.sh
sh install.sh --vault "$HOME/Documents/ObsidianVault"

PY="${HERMES_PYTHON:-$HOME/.hermes/hermes-agent/venv/bin/python}"
"$PY" manage.py enable
"$PY" manage.py status
```

Run the uninstall and installation commands from their corresponding project versions.

## Uninstallation

From the project directory:

```bash
sh uninstall.sh
```

The uninstaller:

- Removes the plugin's configuration entries.
- Removes the plugin from the enabled plugin list.
- Archives the installed plugin directory.
- Preserves Markdown notes.
- Preserves the local index cache.

Uninstallation does not automatically erase stored memory data.

If complete data removal is required, review the vault, cache, archived plugin files, configuration backups, and any external synchronization services separately.

## Technical References

- [Hermes Agent](https://hermes-agent.nousresearch.com)
- [Hermes Event Hooks](https://hermes-agent.nousresearch.com/docs/user-guide/features/hooks#plugin-hooks)
- [Hermes Context Engine](https://hermes-agent.nousresearch.com/docs/developer-guide/context-engine-plugin)
- [Apple NaturalLanguage](https://developer.apple.com/documentation/naturallanguage)
- [Obsidian](https://obsidian.md/)

## License

This project is distributed under the MIT License.

See [LICENSE](LICENSE) for details.
