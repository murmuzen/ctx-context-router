# #CTX:[ID:PY_003][ENV:PYTHON_TOOLS][D:PY_001]
import argparse
import ast
import json
import os
import re
from pathlib import Path

try:
    from tools.indexer import ROOT_DIR, fetch_github_sources, load_runtime_config
except ImportError:
    from indexer import ROOT_DIR, fetch_github_sources, load_runtime_config  # type: ignore

SIDECAR_FILE = ROOT_DIR / "tools" / "ctx_map.json"
CTX_PATTERN = re.compile(r"#CTX:\[ID:([A-Z]{2}_\d{3,4})\]\[ENV:([A-Z0-9_]+)\]\[D:([^\]]*)\]")
CPP_INC_RE = re.compile(r'^\s*#include\s+"([^"]+)"')
PROTO_IMP_RE = re.compile(r'^\s*import\s+"([^"]+)"\s*;')
JAVA_IMP_RE = re.compile(r"^\s*import\s+(?:static\s+)?([A-Za-z0-9_.]+)\s*;")
TS_IMP_RE = re.compile(r"""^\s*(?:import|export)\s+.*?\s+from\s+['"]([^'"]+)['"]""")
GO_IMP_RE = re.compile(r'^\s*(?:import\s+)?"([^"]+)"')
RUST_MOD_RE = re.compile(r"^\s*(?:pub\s+)?(?:mod|use\s+crate::)\s*([A-Za-z0-9_]+)")
CS_USING_RE = re.compile(r"^\s*using\s+([A-Za-z0-9_.]+)\s*;")


def classify_file(rel_path: str, suffix: str) -> tuple[str, str]:
    low = rel_path.lower()
    if suffix == ".proto" or low.startswith("contracts/"):
        return "PR", "SHARED_PROTO"
    if suffix == ".java" or low.startswith("server/"):
        return "JV", "JAVA_SERVER"
    if suffix == ".rs" or low.startswith("workers/"):
        return "RS", "RUST_WORKER"
    if suffix == ".py" or low.startswith("tools/"):
        return "PY", "PYTHON_TOOLS"
    if "/ui/" in low or "widget" in low or "hud" in low or suffix in {".ts", ".js"}:
        return "UI", "CLIENT_UI"
    if "/network/" in low or "net" in low or "socket" in low or suffix == ".go":
        return "NT", "CLIENT_NET"
    if "/gameplay/" in low or "character" in low or "actor" in low or suffix == ".cs":
        return "CM", "CLIENT_LOGIC"
    return "CR", "CORE"
def extract_python_ast_refs(lines: list[str]) -> list[str]:
    refs: list[str] = []
    try:
        tree = ast.parse("\n".join(lines))
    except SyntaxError:
        return refs
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                refs.append(f"{alias.name.split('.')[-1]}.py".lower())
        elif isinstance(node, ast.ImportFrom) and node.module:
            refs.append(f"{node.module.split('.')[-1]}.py".lower())
            for alias in node.names:
                refs.append(f"{alias.name}.py".lower())
    return refs


def extract_raw_refs(lines: list[str], suffix: str) -> list[str]:
    if suffix == ".py":
        return extract_python_ast_refs(lines)
    refs: list[str] = []
    for line in lines:
        if suffix in {".h", ".cpp"} and (m := CPP_INC_RE.match(line)) and not m.group(1).endswith(".generated.h"):
            refs.append(Path(m.group(1)).name.lower())
        elif suffix == ".proto" and (m := PROTO_IMP_RE.match(line)):
            refs.append(Path(m.group(1)).name.lower())
        elif suffix == ".java" and (m := JAVA_IMP_RE.match(line)):
            refs.append(f"{m.group(1).split('.')[-1]}.java".lower())
        elif suffix in {".ts", ".js"} and (m := TS_IMP_RE.match(line)):
            stem = Path(m.group(1)).stem.lower()
            refs.extend([f"{stem}.ts", f"{stem}.js"])
        elif suffix == ".go" and (m := GO_IMP_RE.match(line)):
            refs.append(f"{Path(m.group(1)).name.lower()}.go")
        elif suffix == ".rs" and (m := RUST_MOD_RE.match(line)):
            refs.append(f"{m.group(1).lower()}.rs")
        elif suffix == ".cs" and (m := CS_USING_RE.match(line)):
            refs.append(f"{m.group(1).split('.')[-1].lower()}.cs")
    return refs


def load_sidecar_map(sidecar_path: Path = SIDECAR_FILE) -> dict[str, dict]:
    if not sidecar_path.exists():
        return {}
    try:
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_sidecar_map(records: list[dict], sidecar_path: Path = SIDECAR_FILE) -> None:
    sidecar_data = {r["rel"]: {"id": r["id"], "env": r["env"], "deps": r.get("deps", [])} for r in sorted(records, key=lambda x: x["rel"])}
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    sidecar_path.write_text(json.dumps(sidecar_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
def collect_local_sources(root_dir: Path, cfg: dict | None = None) -> list[dict]:
    active_cfg = cfg if cfg is not None else load_runtime_config()
    found: list[dict] = []
    for rel_dir in active_cfg["scan_dirs"]:
        base = (root_dir / rel_dir).resolve()
        if not base.exists():
            continue
        for root_str, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in active_cfg["ignore_dirs"] and not d.startswith("."))
            for fname in sorted(files):
                fpath = Path(root_str) / fname
                if fname not in active_cfg["ignore_files"] and fpath.suffix in active_cfg["allowed_exts"]:
                    text = fpath.read_text(encoding="utf-8", errors="ignore")
                    found.append({"rel": fpath.relative_to(root_dir).as_posix(), "name": fname, "stem": fpath.stem, "suffix": fpath.suffix, "lines": text.splitlines(), "local_path": fpath})
    return found


def build_migration_plan(sources: list[dict], sidecar_map: dict[str, dict] | None = None) -> list[dict]:
    existing_sc = sidecar_map if sidecar_map is not None else load_sidecar_map()
    used_nums: dict[str, set[int]] = {}
    records: list[dict] = []
    for src in sources:
        match = CTX_PATTERN.search("\n".join(src["lines"][:3]))
        sc = existing_sc.get(src["rel"])
        if match:
            fid, env_name, deps = match.group(1), match.group(2), [d.strip() for d in match.group(3).split(",") if d.strip()]
            used_nums.setdefault(fid.split("_")[0], set()).add(int(fid.split("_")[1]))
            records.append({**src, "id": fid, "env": env_name, "deps": deps, "has_ctx": True})
        elif sc and "id" in sc:
            fid, env_name, deps = str(sc["id"]), str(sc.get("env", "CORE")), list(sc.get("deps", []))
            used_nums.setdefault(fid.split("_")[0], set()).add(int(fid.split("_")[1]))
            records.append({**src, "id": fid, "env": env_name, "deps": deps, "has_ctx": True})
        else:
            prefix, env_name = classify_file(src["rel"], src["suffix"])
            records.append({**src, "prefix": prefix, "env": env_name, "has_ctx": False})

    name_to_id: dict[str, str] = {}
    for rec in records:
        if not rec["has_ctx"]:
            used = used_nums.setdefault(rec["prefix"], set())
            cand = 1
            while cand in used:
                cand += 1
            used.add(cand)
            rec["id"] = f"{rec['prefix']}_{cand:03d}"
        name_to_id.setdefault(rec["name"].lower(), rec["id"])
        if rec["suffix"] == ".h":
            name_to_id.setdefault(f"{rec['stem']}.cpp".lower(), rec["id"])

    for rec in records:
        if not rec["has_ctx"]:
            deps: list[str] = []
            for ref in extract_raw_refs(rec["lines"], rec["suffix"]):
                tid = name_to_id.get(ref)
                if tid and tid != rec["id"] and tid not in deps:
                    deps.append(tid)
            rec["deps"] = deps
    return records


def format_ctx_header(rec: dict) -> str:
    prefix = "#" if rec["suffix"] in {".py", ".proto"} else "//"
    return f"{prefix} #CTX:[ID:{rec['id']}][ENV:{rec['env']}][D:{','.join(rec.get('deps', []))}]"


def inject_header_safely(fpath: Path, header_line: str) -> None:
    orig = fpath.read_text(encoding="utf-8", errors="ignore")
    eol = "\r\n" if "\r\n" in orig else "\n"
    lines = orig.splitlines()
    new_lines = [lines[0], header_line] + lines[1:] if (lines and lines[0].startswith("#!")) else [header_line] + lines
    with fpath.open("w", encoding="utf-8", newline="") as f:
        f.write(eol.join(new_lines) + (eol if orig.endswith(("\n", "\r")) else ""))


def main() -> None:
    p = argparse.ArgumentParser(description="Bootstrap and audit #CTX metadata (inline or sidecar).")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--sidecar", action="store_true")
    p.add_argument("--github", type=str)
    p.add_argument("--branch", type=str, default="main")
    p.add_argument("--proxy", type=str, default=None)
    args = p.parse_args()
    cfg = load_runtime_config()

    if args.github:
        sources = fetch_github_sources(args.github, args.branch, cfg, proxy=args.proxy)
        plan = build_migration_plan(sources, sidecar_map={})
        if args.sidecar:
            save_sidecar_map(plan, SIDECAR_FILE)
            print(f"[OK] Saved sidecar map for {len(plan)} modules.")
        else:
            for rec in [r for r in plan if not r["has_ctx"]]:
                print(f"  {rec['rel']} -> {format_ctx_header(rec)}")
        return

    sources = collect_local_sources(ROOT_DIR, cfg)
    plan = build_migration_plan(sources)
    if args.sidecar:
        save_sidecar_map(plan, SIDECAR_FILE)
        print(f"[OK] Non-invasive sidecar map saved ({len(plan)} modules, 0 source files modified).")
        return
    to_update = [r for r in plan if not r["has_ctx"]]
    if not to_update:
        print("[OK] All project files already have valid #CTX metadata.")
        return
    for rec in to_update:
        header = format_ctx_header(rec)
        print(f"  {rec['rel']} -> {header}")
        if args.apply and rec["local_path"]:
            inject_header_safely(rec["local_path"], header)


if __name__ == "__main__":
    main()
