#!/usr/bin/env bash
# #CTX:[ID:PY_006][ENV:PYTHON_TOOLS][D:]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_PATH="$SCRIPT_DIR/agents_config.json"
MODELFILE_DIR="$SCRIPT_DIR/modelfiles"
mkdir -p "$MODELFILE_DIR"

python3 - "$CONFIG_PATH" "$MODELFILE_DIR" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
out_dir = Path(sys.argv[2])
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

agents = cfg.get("agents", {})
for name, agent in agents.items():
    content = (
        f"FROM {cfg['base_model']}\n"
        f"PARAMETER num_ctx {cfg.get('num_ctx', 8192)}\n"
        f"PARAMETER temperature {cfg.get('temperature', 0.1)}\n"
        f"PARAMETER top_p {cfg.get('top_p', 0.85)}\n\n"
        f'SYSTEM """\n{agent.get("role_prompt", "")}\n\n{cfg.get("common_rules", "")}\n"""\n'
    )
    mf_path = out_dir / f"{name}.Modelfile"
    mf_path.write_text(content, encoding="utf-8")
    print(f"[Ollama] Building agent: {name} (base: {cfg['base_model']})...")
    subprocess.run(["ollama", "create", name, "-f", str(mf_path)], check=True)

print(f"\n[OK] Built {len(agents)} agents from agents_config.json!")
PY
