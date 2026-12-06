# CTX-Context-Router

[🇷🇺 Русская версия (README_RU.md)](README_RU.md)

**Zero-Dependency Deterministic Context Engineering & Architecture Guardrails for AI Coding Agents.**

`CTX-Context-Router` eliminates context bloat, VRAM exhaustion, and architectural drift when working with local or cloud LLMs on multi-language repositories. Instead of relying on heavy vector databases or probabilistic RAG search, every module gets a compact `#CTX` passport (either inline or via a non-invasive `tools/ctx_map.json` sidecar) defining its architectural layer and explicit dependencies.

---

## Author's Note (Why This Exists)

> **Honest disclaimer:** I am a vibe-coder with very limited traditional programming experience. While building a multi-language game project with local AI agents on a single **RTX 3080 (10 GB VRAM)**, I kept hitting the same wall: context windows overflowing, VRAM running out, and LLMs breaking architecture across C++, Java, and Protobuf files.
>
> Instead of giving up, I came up with the `#CTX` passport & layer-sharding idea intuitively from scratch and spent countless hours testing, breaking, and refining this workflow until it became rock-solid. If you spot rough edges or ways to make the code cleaner — PRs, issues, and constructive feedback are always welcome!

---

## Measured Benchmark (Real 37-Module Polyglot Project)

Tested via `python tools/indexer.py --stats` on a production multi-language codebase (C++20 / UE5, Java 21, Protobuf, Rust, Python):

| Metric | Full Repository / Naive RAG | `#CTX` Sharded Slicing | Improvement |
| :--- | :---: | :---: | :---: |
| **Indexed modules** | 37 | 37 | — |
| **Average prompt payload** | ~44,513 tokens (`178,053` chars) | **~2,456 tokens** (target + deps + shard) | **94.5% reduction** |
| **Context compression** | 1.0x | **18.1x** | **18.1x smaller context** |
| **External dependencies** | Vector DB, `tree-sitter`, `networkx` | **0 packages** (Python 3.10+ stdlib) | **Zero-Dependency** |
| **Local validation speed** | Seconds to minutes | **< 5 ms** | **Instant CI/CD check** |
---

## Real Cost Savings (Based on 44 Modules: ~49,791 tokens vs ~2,580 tokens, 94.8% savings / 19.3x)

| Model | Without #CTX | With #CTX | Savings | Daily Savings (100 queries) | Monthly Savings |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Claude Opus 5.5 ($4.00 / 1M input) | $0.199 | **$0.010** | **$18.88** | **$566.53** | |
| OpenAI GPT-4o ($2.50 / 1M input) | $0.125 | **$0.006** | **$11.80** | **$354.08** | |
| Claude Sonnet 5.5 ($2.00 / 1M input) | $0.100 | **$0.005** | **$9.44** | **$283.27** | |
| DeepSeek-V4 Pro ($1.32 / 1M input) | $0.066 | **$0.003** | **$6.23** | **$186.96** | |
| Local qwen3-coder:30b (RTX 3080 10 GB VRAM) | $0.00 | **$0.00** | **$0.00** | **$0.00** | |

---

## How the `#CTX` Standard Works

Each source file is mapped via a single-line passport (inline at the top of the file or externally in `tools/ctx_map.json`):

```cpp
// #CTX:[ID:CM_001][ENV:CLIENT_LOGIC][D:CR_001,PR_001]
```

* **`ID`** — Unique module identifier (`<LAYER_PREFIX>_<NUMBER>`).
* **`ENV`** — Target execution environment (`CLIENT_CORE`, `CLIENT_UI`, `JAVA_SERVER`, `RUST_WORKER`, `PYTHON_TOOLS`, `SHARED_PROTO`).
* **`D`** — Explicit comma-separated list of allowed module dependencies.

### Deterministic Layer Isolation
The static validator (`tools/indexer.py`) enforces strict architectural boundaries defined in `tools/ctx_config.json`:
* **Zero cyclic dependencies** (verified via DFS graph traversal).
* **No layer violations** (e.g., `[UI]` cannot directly depend on server layers `[JV]`).
* **No undeclared `#include`s** (catches C++ headers included in code but omitted from `[D:...]`).
* **Sharded metadata (`tools/meta/meta_*.json`)**: The router loads only the JSON shard for the active layer instead of the entire project tree.

---

## Repository Structure

```text
├── agent_router.py          # Zero-dependency OpenAI-compatible HTTP proxy & VRAM manager
├── tools/
│   ├── indexer.py           # Deterministic architecture validator, shard builder & --stats benchmark
│   ├── bootstrap_ctx.py     # Auto-migrator (--sidecar / --apply) with AST & 8-language import parser
│   ├── agents_config.json   # Dynamic base LLM, context size & multi-agent role definitions
│   ├── ctx_config.json      # Configurable layer matrix, file extensions & ignore rules
│   ├── build_agents.ps1     # Windows PowerShell generator for Ollama Modelfiles
│   └── build_agents.sh      # Linux/macOS Bash generator for Ollama Modelfiles
└── tests/
    └── test_ctx_system.py   # Isolated standard-library unittest suite
```
---

## Quick Start

### 1. Bootstrap an Existing Project (Non-Invasive Sidecar or Inline)
Generate an external `tools/ctx_map.json` without touching a single line of existing source code (`--sidecar`), or embed headers directly (`--apply`):
```bash
python tools/bootstrap_ctx.py --sidecar   # Non-invasive: writes only tools/ctx_map.json
python tools/bootstrap_ctx.py --apply     # Inline: writes #CTX headers directly into source files
```

### 2. Validate Architecture & Build Shards
```bash
python tools/indexer.py --stats
```

### 3. Remote Audit via GitHub API (No Clone Required)
Validate any public or private GitHub repository in-memory without downloading binaries:
```bash
export GITHUB_TOKEN="your_personal_access_token"
python tools/indexer.py --github owner/repo --branch main --stats
```

### 4. Configure & Build Ollama Agents, Then Start the Router
Edit `tools/agents_config.json` to set your preferred `base_model` (Qwen, DeepSeek, Codestral, etc.) and agent roster, then build and run:
```bash
# Windows:
powershell -ExecutionPolicy Bypass -File tools/build_agents.ps1

# Linux / macOS:
chmod +x tools/build_agents.sh && ./tools/build_agents.sh

# Start the OpenAI-compatible router on http://127.0.0.1:11435:
python agent_router.py
```
Point your IDE client (Cline, Continue, Open WebUI) to `http://127.0.0` with model `auto-agent-router`.

---

## Router Commands (IDE Chat)

* **`@ModuleName` or `@CR_001`**: Attaches the target file, paired `.h`/`.cpp`, and allowed `[D:...]` dependencies in a clean context.
* **` <task>`**: Routes to `project-instructor` to generate a concise 4-line technical spec without writing code.
* **` @ModuleName`**: Runs a strict read-only audit checklist for the target layer (outputs `CLEAN` if no bugs are found).
* **``**: Resets conversational history to prevent KV-cache and VRAM bloat.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Support the Project

This project was built and battle-tested on a single **RTX 3080 (10 GB VRAM)** — right at the ceiling of local hardware limits. My goal is to upgrade to an **RTX 3090 (24 GB VRAM)** to dive deeper into local LLM research, benchmark 32B+ coding models, and push vibe-coding workflows even further.

If `ctx-context-router` saved you tokens, time, or API costs, please drop a **Star ⭐** on this repository or support the GPU upgrade fund:

* **USDT (TRC-20):** `TESTTEwYTfodLzzVZ7tT9piaKTqCUZZcZh`
* **TON / USDT (TON Network):** `UQADbcgOsDPlHFI4otTCojSYJeTddf_uKiMONZVs6VSrNTk2`

## License

MIT License — see [LICENSE](LICENSE) for details.
