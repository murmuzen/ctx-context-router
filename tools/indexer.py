# #CTX:[ID:PY_001][ENV:PYTHON_TOOLS][D:]
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
META_DIR = ROOT_DIR / "tools" / "meta"
CONFIG_FILE = ROOT_DIR / "tools" / "ctx_config.json"

DEFAULT_SCAN_DIRS = ["."]
DEFAULT_ALLOWED_EXTS = {".h", ".cpp", ".cs", ".java", ".py", ".proto", ".rs", ".ts", ".js", ".go"}
DEFAULT_IGNORE_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules", "target", "build", "Binaries", "Intermediate"}
DEFAULT_IGNORE_FILES = {"agent_router.py"}

DEFAULT_ALLOWED_DEPS = {
    "PR": set(),
    "CR": {"CR", "PR"},
    "CM": {"CR", "PR", "CM"},
    "NT": {"CR", "PR", "NT"},
    "UI": {"CR", "CM", "NT", "UI"},
    "JV": {"PR", "JV"},
    "PY": {"PR", "PY"},
    "RS": {"PR", "RS"},
}

CTX_PATTERN = re.compile(r"#CTX:\[ID:([A-Z]{2}_\d{3,4})\]\[ENV:([A-Z0-9_]+)\]\[D:([^\]]*)\]")

TYPE_PATTERN = re.compile(
    r"^\s*(?:public\s+|export\s+)?"
    r"(class|struct|interface|enum|message|service|def)\s+"
    r"(?:[A-Z0-9_]+_API\s+)?"
    r"([A-Za-z0-9_]+)"
)

UE_MACRO_PATTERN = re.compile(r"^\s*(UFUNCTION|UPROPERTY)\s*\((.*)\)")
PROTO_RPC_PATTERN = re.compile(r"^\s*(rpc|repeated|optional|required)?\s*([A-Za-z0-9_.<>]+)\s+([A-Za-z0-9_]+)\s*(?:\(|=)")
CPP_METHOD_PATTERN = re.compile(
    r"^\s*(?:virtual\s+|static\s+|FORCEINLINE\s+|inline\s+)*"
    r"(?:const\s+)?[A-Za-z0-9_:<>*&]+\s+([A-Za-z0-9_]+)\s*\([^;]*\)\s*(?:const)?\s*(?:override)?\s*;"
)
INCLUDE_PATTERN = re.compile(r'^\s*#include\s+"([^"]+)"')


def load_runtime_config() -> dict:
    cfg = {
        "scan_dirs": list(DEFAULT_SCAN_DIRS),
        "allowed_exts": set(DEFAULT_ALLOWED_EXTS),
        "ignore_dirs": set(DEFAULT_IGNORE_DIRS),
        "ignore_files": set(DEFAULT_IGNORE_FILES),
        "allowed_deps": {k: set(v) for k, v in DEFAULT_ALLOWED_DEPS.items()},
        "github_token_env": "GITHUB_TOKEN",
        "dns_overrides": {},
    }
    if CONFIG_FILE.exists():
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if "scan_dirs" in raw:
                    cfg["scan_dirs"] = list(raw["scan_dirs"])
                if "allowed_exts" in raw:
                    cfg["allowed_exts"] = set(raw["allowed_exts"])
                if "ignore_dirs" in raw:
                    cfg["ignore_dirs"] = set(raw["ignore_dirs"])
                if "ignore_files" in raw:
                    cfg["ignore_files"] = set(raw["ignore_files"])
                raw_deps = raw.get("allowed_deps")
                if isinstance(raw_deps, dict):
                    cfg["allowed_deps"] = {k: set(v) for k, v in raw_deps.items()}
                elif isinstance(raw_deps, list):
                    parsed = {item["layer"]: set(item.get("deps", [])) for item in raw_deps if isinstance(item, dict) and "layer" in item}
                    if parsed:
                        cfg["allowed_deps"] = parsed
                if "github_token_env" in raw:
                    cfg["github_token_env"] = str(raw["github_token_env"])
                if isinstance(raw.get("dns_overrides"), dict):
                    cfg["dns_overrides"] = dict(raw["dns_overrides"])
        except Exception as exc:
            print(f"[WARNING] Failed to parse {CONFIG_FILE.name}: {exc}")
    return cfg
def compute_api_hash(lines: list[str], ext: str) -> str:
    sigs: list[str] = []
    in_public_section = ext != ".h"

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("#"):
            continue

        if ext == ".h":
            if stripped.startswith("public:"):
                in_public_section = True
                continue
            if stripped.startswith(("private:", "protected:")):
                in_public_section = False
                continue

        m_type = TYPE_PATTERN.match(line)
        if m_type:
            keyword, name = m_type.group(1), m_type.group(2)
            if not name.startswith("_"):
                sigs.append(f"{keyword}:{name}")
            continue

        if ext == ".h" and in_public_section:
            m_ue = UE_MACRO_PATTERN.match(line)
            if m_ue:
                sigs.append(f"{m_ue.group(1)}({m_ue.group(2).strip()})")
                continue

            m_method = CPP_METHOD_PATTERN.match(line)
            if m_method:
                method_name = m_method.group(1)
                if method_name not in {"GENERATED_BODY", "GENERATED_UCLASS_BODY", "GENERATED_USTRUCT_BODY"}:
                    sigs.append(f"fn:{stripped}")
                continue

        if ext == ".proto":
            m_proto = PROTO_RPC_PATTERN.match(line)
            if m_proto:
                sigs.append(f"proto:{stripped}")

    payload = "|".join(sigs).encode("utf-8")
    return hashlib.blake2b(payload, digest_size=8).hexdigest()


def extract_local_includes(lines: list[str]) -> list[str]:
    includes: list[str] = []
    for line in lines:
        m = INCLUDE_PATTERN.match(line)
        if m:
            inc_path = m.group(1)
            if not inc_path.endswith(".generated.h"):
                includes.append(Path(inc_path).name)
    return includes


def parse_github_url(repo_url: str) -> tuple[str, str]:
    clean = repo_url.strip().rstrip("/")
    if clean.endswith(".git"):
        clean = clean[:-4]
    gh_domain = "github" + ".com/"
    if gh_domain in clean:
        clean = clean.split(gh_domain, 1)[1]
    parts = [p for p in clean.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"Invalid GitHub repository target: {repo_url} (expected owner/repo or full URL)")
    return parts[0], parts[1]


def fetch_text_safe(url: str, headers: dict[str, str], dns_overrides: dict[str, str], proxy: str | None = None, timeout: float = 25.0) -> str:
    req = urllib.request.Request(url, headers=headers)
    try:
        if proxy:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
            with opener.open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except urllib.error.URLError:
        cmd = ["curl.exe" if os.name == "nt" else "curl", "-fsSL", "--max-time", str(int(timeout))]
        for host, ip in dns_overrides.items():
            cmd.extend(["--resolve", f"{host}:443:{ip}"])
        if proxy:
            cmd.extend(["-x", proxy])
        for k, v in headers.items():
            cmd.extend(["-H", f"{k}: {v}"])
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        if proc.returncode == 0:
            return proc.stdout
        err_msg = proc.stderr.strip() or f"curl exited with code {proc.returncode}"
        raise urllib.error.URLError(err_msg)


def fetch_github_sources(repo_url: str, branch: str, cfg: dict, proxy: str | None = None) -> list[dict]:
    owner, repo = parse_github_url(repo_url)
    token = os.environ.get(cfg["github_token_env"], "").strip()
    headers = {"User-Agent": "CTX-Indexer/1.0", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    api_base = "https://api." + "github.com"
    raw_base = "https://raw." + "githubusercontent.com"
    tree_api = f"{api_base}/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    raw_tree = fetch_text_safe(tree_api, headers=headers, dns_overrides=cfg["dns_overrides"], proxy=proxy)
    tree_data = json.loads(raw_tree)

    target_paths: list[str] = []
    for item in tree_data.get("tree", []):
        if item.get("type") != "blob":
            continue
        rel_path = item.get("path", "")
        p = Path(rel_path)
        if p.name in cfg["ignore_files"] or p.suffix not in cfg["allowed_exts"]:
            continue
        if any(part in cfg["ignore_dirs"] or part.startswith(".") for part in p.parts[:-1]):
            continue
        target_paths.append(rel_path)

    def _download_one(rel_path: str) -> dict:
        raw_url = f"{raw_base}/{owner}/{repo}/{branch}/{urllib.parse.quote(rel_path)}"
        raw_headers = {"User-Agent": "CTX-Indexer/1.0"}
        if token:
            raw_headers["Authorization"] = f"Bearer {token}"
        text = fetch_text_safe(raw_url, headers=raw_headers, dns_overrides=cfg["dns_overrides"], proxy=proxy)
        p = Path(rel_path)
        return {"rel": rel_path, "name": p.name, "suffix": p.suffix, "lines": text.splitlines(), "chars": len(text)}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(_download_one, target_paths))
def collect_local_sources(cfg: dict) -> tuple[list[dict], list[str]]:
    sources: list[dict] = []
    read_errors: list[str] = []
    for rel_dir in cfg["scan_dirs"]:
        base = (ROOT_DIR / rel_dir).resolve()
        if not base.exists():
            continue
        for root_str, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in cfg["ignore_dirs"] and not d.startswith(".")]
            root_path = Path(root_str)
            for fname in files:
                if fname in cfg["ignore_files"]:
                    continue
                fpath = root_path / fname
                if fpath.suffix not in cfg["allowed_exts"]:
                    continue
                rel_path = fpath.relative_to(ROOT_DIR).as_posix()
                try:
                    text = fpath.read_text(encoding="utf-8", errors="ignore")
                    sources.append({"rel": rel_path, "name": fname, "suffix": fpath.suffix, "lines": text.splitlines(), "chars": len(text)})
                except Exception as exc:
                    read_errors.append(f"Failed to read {rel_path}: {exc}")
    return sources, read_errors


def detect_cycles(graph: dict[str, list[str]]) -> list[str] | None:
    visited = set()
    stack = set()
    path = []

    def dfs(node: str) -> list[str] | None:
        visited.add(node)
        stack.add(node)
        path.append(node)
        for dep in graph.get(node, []):
            if dep not in visited:
                res = dfs(dep)
                if res:
                    return res
            elif dep in stack:
                idx = path.index(dep)
                return path[idx:] + [dep]
        stack.remove(node)
        path.pop()
        return None

    for node in graph:
        if node not in visited:
            cycle = dfs(node)
            if cycle:
                return cycle
    return None


def print_token_stats(registry: dict[str, dict], char_counts: dict[str, int], shards: dict[str, dict]) -> None:
    if not registry:
        return
    total_chars = sum(char_counts.values())
    total_tokens = max(1, total_chars // 4)
    avg_shard_chars = sum(len(json.dumps(s, ensure_ascii=False)) for s in shards.values()) // max(1, len(shards))

    slice_tokens_list = []
    for fid, data in registry.items():
        slice_chars = char_counts.get(fid, 0) + sum(char_counts.get(dep, 0) for dep in data["deps"]) + avg_shard_chars
        slice_tokens_list.append(max(1, slice_chars // 4))

    avg_slice_tokens = sum(slice_tokens_list) // len(slice_tokens_list)
    saved_pct = max(0.0, (1.0 - avg_slice_tokens / total_tokens) * 100.0)

    print("\n--- #CTX TOKEN BENCHMARK ---")
    print(f"  Total indexed modules:        {len(registry)}")
    print(f"  Full repository context:      ~{total_tokens:,} tokens ({total_chars:,} chars)")
    print(f"  Average #CTX working slice:   ~{avg_slice_tokens:,} tokens (target + deps + shard)")
    print(f"  Context savings per task:     {saved_pct:.1f}% ({total_tokens / max(1, avg_slice_tokens):.1f}x compression)")
    print("----------------------------\n")


def run_indexer(github_url: str | None = None, branch: str = "main", proxy: str | None = None, show_stats: bool = False) -> None:
    cfg = load_runtime_config()
    registry: dict[str, dict] = {}
    char_counts: dict[str, int] = {}
    filename_to_id: dict[str, str] = {}
    raw_includes_map: dict[str, list[str]] = {}
    missing_ctx: list[str] = []
    errors: list[str] = []

    if github_url:
        print(f"[GitHub] Streaming repository validation for {github_url} ({branch})...")
        try:
            sources = fetch_github_sources(github_url, branch, cfg, proxy=proxy)
        except urllib.error.HTTPError as exc:
            print(f"[ERROR] GitHub API returned HTTP {exc.code}: {exc.reason}. Check URL, branch, or GITHUB_TOKEN.")
            sys.exit(1)
        except urllib.error.URLError as exc:
            print(f"[ERROR] Failed to connect to GitHub ({exc.reason}). Check network or pass --proxy.")
            sys.exit(1)
        except ValueError as exc:
            print(f"[ERROR] {exc}")
            sys.exit(1)
    else:
        sources, read_errors = collect_local_sources(cfg)
        errors.extend(read_errors)

    for src in sources:
        rel_path, fname, suffix, lines = src["rel"], src["name"], src["suffix"], src["lines"]
        header = "\n".join(lines[:3])
        match = CTX_PATTERN.search(header)
        if not match:
            missing_ctx.append(rel_path)
            continue

        file_id, env_name, raw_deps = match.group(1), match.group(2), match.group(3)
        deps = [d.strip() for d in raw_deps.split(",") if d.strip()]
        prefix = file_id.split("_")[0]

        if file_id in registry:
            errors.append(f"[{file_id}] DUPLICATE ID: {rel_path} conflicts with {registry[file_id]['path']}")
            continue

        allowed_prefixes = cfg["allowed_deps"].get(prefix)
        if allowed_prefixes is None:
            errors.append(f"[{file_id}] Unknown layer prefix '{prefix}' in {rel_path}")
        else:
            for dep in deps:
                dep_prefix = dep.split("_")[0]
                if dep_prefix not in allowed_prefixes:
                    errors.append(
                        f"[{file_id}] LAYER ISOLATION VIOLATION in {rel_path}: "
                        f"layer {prefix} is not allowed to depend on {dep} ({dep_prefix})"
                    )

        registry[file_id] = {
            "path": rel_path,
            "env": env_name,
            "hash": compute_api_hash(lines, suffix),
            "deps": deps,
            "used_by": [],
        }
        char_counts[file_id] = src.get("chars", sum(len(l) for l in lines))

        if suffix == ".h":
            filename_to_id[fname] = file_id
        if suffix in {".h", ".cpp"}:
            raw_includes_map[file_id] = extract_local_includes(lines)

    for fid, data in registry.items():
        for dep in data["deps"]:
            if dep not in registry:
                errors.append(f"[{fid}] BROKEN REFERENCE in {data['path']}: dependency '{dep}' not found in registry")

        for inc_fname in raw_includes_map.get(fid, []):
            target_id = filename_to_id.get(inc_fname)
            if target_id and target_id != fid and target_id not in data["deps"]:
                errors.append(
                    f"[{fid}] UNDECLARED INCLUDE in {data['path']}: "
                    f"file includes '{inc_fname}' ({target_id}), but it is missing from [D:...]"
                )

    if missing_ctx:
        print(f"[WARNING] Files missing #CTX header ({len(missing_ctx)}):")
        for p in missing_ctx:
            print(f"  - {p}")

    graph = {fid: data["deps"] for fid, data in registry.items()}
    cycle = detect_cycles(graph)
    if cycle:
        errors.append(f"CYCLIC DEPENDENCY DETECTED: {' -> '.join(cycle)}")

    if errors:
        print("\n[ERROR] Architecture validation failed:")
        for err in errors:
            print(f"  * {err}")
        sys.exit(1)

    for fid, data in registry.items():
        for dep in data["deps"]:
            if fid not in registry[dep]["used_by"]:
                registry[dep]["used_by"].append(fid)

    shards: dict[str, dict] = {}
    for fid, data in sorted(registry.items()):
        prefix = fid.split("_")[0]
        shards.setdefault(prefix, {})[fid] = data

    if github_url:
        print(f"[OK] Remote GitHub validation passed. Modules verified: {len(registry)} (no local files modified).")
        if show_stats:
            print_token_stats(registry, char_counts, shards)
        return

    META_DIR.mkdir(parents=True, exist_ok=True)
    for old_meta in META_DIR.glob("meta_*.json"):
        old_meta.unlink()

    for prefix, shard_data in shards.items():
        out_file = META_DIR / f"meta_{prefix}.json"
        out_file.write_text(json.dumps(shard_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"[OK] Indexing complete. Modules indexed: {len(registry)}. Shards: {list(shards.keys())}")
    if show_stats:
        print_token_stats(registry, char_counts, shards)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Deterministic #CTX architecture indexer and layer validator.")
    parser.add_argument("--github", type=str, help="GitHub repository (owner/repo or full URL).")
    parser.add_argument("--branch", type=str, default="main", help="GitHub branch (default: main).")
    parser.add_argument("--proxy", type=str, default=None, help="Explicit HTTP proxy (e.g., http://127.0.0.1:10809).")
    parser.add_argument("--stats", action="store_true", help="Print token compression benchmark stats.")
    cli_args = parser.parse_args()
    run_indexer(github_url=cli_args.github, branch=cli_args.branch, proxy=cli_args.proxy, show_stats=cli_args.stats)
