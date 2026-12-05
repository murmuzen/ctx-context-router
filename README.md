# CTX-Context-Router

[🇷🇺 Русская версия (README_RU.md)](README_RU.md)

**Zero-Dependency Deterministic Context Engineering & Architecture Guardrails for AI Coding Agents.**

`CTX-Context-Router` eliminates context bloat, VRAM exhaustion, and architectural drift when working with local or cloud LLMs on multi-language repositories. Instead of relying on heavy vector databases or probabilistic RAG search, every source file embeds a compact, machine-readable `#CTX` header that defines its architectural layer and explicit dependencies.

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

## How the `#CTX` Standard Works

Every source file begins with a single-line architectural passport:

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
│   ├── bootstrap_ctx.py     # Safe auto-migrator (--dry-run / --apply) + GitHub API remote auditor
│   ├── ctx_config.json      # Configurable layer matrix, file extensions & ignore rules
│   ├── build_agents.ps1     # Windows PowerShell generator for specialized Ollama Modelfiles
│   └── build_agents.sh      # Linux/macOS Bash generator for specialized Ollama Modelfiles
└── tests/
    └── test_ctx_system.py   # Isolated standard-library unittest suite
```

---

## Quick Start

### 1. Bootstrap an Existing Project
Preview `#CTX` headers without modifying files (`--dry-run` is default), then apply them safely:
```bash
python tools/bootstrap_ctx.py
python tools/bootstrap_ctx.py --apply
```

### 2. Validate Architecture & Build Shards
```bash
python tools/indexer.py --stats
```

### 3. Remote Audit via GitHub API (No Clone Required)
Validate any public or private GitHub repository in-memory without downloading binaries:
```bash
# Optional for private repos or higher rate limits:
export GITHUB_TOKEN="your_personal_access_token"

python tools/indexer.py --github owner/repo --branch main --stats
```

### 4. Build Specialized Ollama Agents & Start the Router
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
* **`/plan <task>`**: Routes to `project-instructor` to generate a concise 4-line technical spec without writing code.
* **`/review @ModuleName`**: Runs a strict read-only audit checklist for the target layer (outputs `CLEAN` if no bugs are found).
* **`/clear`**: Resets conversational history to prevent KV-cache and VRAM bloat.

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## Support the Project

This project was built and battle-tested on a single **RTX 3080 (10 GB VRAM)** — right at the ceiling of local hardware limits. If `ctx-context-router` saved you tokens, time, or API costs, please drop a **Star ⭐** on this repository! Your stars help the project grow and bring us closer to upgrading to an **RTX 3090 (24 GB VRAM)** to benchmark larger 32B+ local models.

## License

MIT License — see [LICENSE](LICENSE) for details.
