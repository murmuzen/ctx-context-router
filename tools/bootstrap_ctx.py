# #CTX:[ID:PY_003][ENV:PYTHON_TOOLS][D:PY_001]
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = DEFAULT_ROOT / "tools" / "ctx_config.json"

DEFAULT_SCAN_DIRS = ["."]
DEFAULT_ALLOWED_EXTS = {".h", ".cpp", ".cs", ".java", ".py", ".proto", ".rs", ".ts", ".js", ".go"}
DEFAULT_IGNORE_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules", "target", "build", "Binaries", "Intermediate"}
DEFAULT_IGNORE_FILES = {"agent_router.py"}

CTX_PATTERN = re.compile(r"#CTX:\[ID:([A-Z]{2}_\d{3,4})\]\[ENV:([A-Z0-9_]+)\]\[D:([^\]]*)\]")
CPP_INC_RE = re.compile(r'^\s*#include\s+"([^"]+)"')
PROTO_IMP_RE = re.compile(r'^\s*import\s+"([^"]+)"\s*;')
PY_IMP_RE = re.compile(r"^\s*(?:from|import)\s+([A-Za-z0-9_.]+)")
JAVA_IMP_RE = re.compile(r"^\s*import\s+(?:static\s+)?([A-Za-z0-9_.]+)\s*;")


def load_runtime_config() -> dict:
    cfg = {
        "scan_dirs": list(DEFAULT_SCAN_DIRS),
        "allowed_exts": set(DEFAULT_ALLOWED_EXTS),
        "ignore_dirs": set(DEFAULT_IGNORE_DIRS),
        "ignore_files": set(DEFAULT_IGNORE_FILES),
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
                if "github_token_env" in raw:
                    cfg["github_token_env"] = str(raw["github_token_env"])
                if isinstance(raw.get("dns_overrides"), dict):
                    cfg["dns_overrides"] = dict(raw["dns_overrides"])
        except Exception as exc:
            print(f"[WARNING] Failed to parse {CONFIG_FILE.name}: {exc}")
    return cfg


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
        return {"rel": rel_path, "name": p.name, "stem": p.stem, "suffix": p.suffix, "lines": text.splitlines(), "local_path": None}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(_download_one, target_paths))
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
    if "/ui/" in low or "widget" in low or "hud" in low:
        return "UI", "CLIENT_UI"
    if "/network/" in low or "net" in low or "socket" in low:
        return "NT", "CLIENT_NET"
    if "/gameplay/" in low or "character" in low or "actor" in low:
        return "CM", "CLIENT_LOGIC"
    return "CR", "CORE"


def extract_raw_refs(lines: list[str], suffix: str) -> list[str]:
    refs: list[str] = []
    for line in lines:
        if suffix in {".h", ".cpp"}:
            m = CPP_INC_RE.match(line)
            if m and not m.group(1).endswith(".generated.h"):
                refs.append(Path(m.group(1)).name.lower())
        elif suffix == ".proto":
            m = PROTO_IMP_RE.match(line)
            if m:
                refs.append(Path(m.group(1)).name.lower())
        elif suffix == ".py":
            m = PY_IMP_RE.match(line)
            if m:
                mod = m.group(1).split(".")[-1]
                refs.append(f"{mod}.py".lower())
        elif suffix == ".java":
            m = JAVA_IMP_RE.match(line)
            if m:
                cls = m.group(1).split(".")[-1]
                refs.append(f"{cls}.java".lower())
    return refs


def collect_local_sources(root_dir: Path, cfg: dict | None = None) -> list[dict]:
    active_cfg = cfg if cfg is not None else load_runtime_config()
    found: list[dict] = []
    for rel_dir in active_cfg["scan_dirs"]:
        base = (root_dir / rel_dir).resolve()
        if not base.exists():
            continue
        for root_str, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in active_cfg["ignore_dirs"] and not d.startswith("."))
            root_path = Path(root_str)
            for fname in sorted(files):
                if fname in active_cfg["ignore_files"]:
                    continue
                fpath = root_path / fname
                if fpath.suffix in active_cfg["allowed_exts"]:
                    text = fpath.read_text(encoding="utf-8", errors="ignore")
                    found.append({
                        "rel": fpath.relative_to(root_dir).as_posix(),
                        "name": fpath.name,
                        "stem": fpath.stem,
                        "suffix": fpath.suffix,
                        "lines": text.splitlines(),
                        "local_path": fpath,
                    })
    return found


def build_migration_plan(sources: list[dict]) -> list[dict]:
    used_nums_by_prefix: dict[str, set[int]] = {}
    records: list[dict] = []

    for src in sources:
        match = CTX_PATTERN.search("\n".join(src["lines"][:3]))
        if match:
            fid, env_name = match.group(1), match.group(2)
            prefix, num_str = fid.split("_")
            used_nums_by_prefix.setdefault(prefix, set()).add(int(num_str))
            records.append({**src, "id": fid, "env": env_name, "has_ctx": True})
        else:
            prefix, env_name = classify_file(src["rel"], src["suffix"])
            records.append({**src, "prefix": prefix, "env": env_name, "has_ctx": False})

    name_to_id: dict[str, str] = {}
    for rec in records:
        if not rec["has_ctx"]:
            prefix = rec["prefix"]
            used = used_nums_by_prefix.setdefault(prefix, set())
            candidate = 1
            while candidate in used:
                candidate += 1
            used.add(candidate)
            rec["id"] = f"{prefix}_{candidate:03d}"

        fname_low = rec["name"].lower()
        name_to_id.setdefault(fname_low, rec["id"])
        if rec["suffix"] == ".h":
            name_to_id.setdefault(f"{rec['stem']}.cpp".lower(), rec["id"])

    for rec in records:
        if rec["has_ctx"]:
            continue
        deps: list[str] = []
        for ref_name in extract_raw_refs(rec["lines"], rec["suffix"]):
            target_id = name_to_id.get(ref_name)
            if target_id and target_id != rec["id"] and target_id not in deps:
                deps.append(target_id)
        rec["deps"] = deps

    return records


def format_ctx_header(rec: dict) -> str:
    comment_prefix = "#" if rec["suffix"] in {".py", ".proto"} else "//"
    deps_str = ",".join(rec.get("deps", []))
    return f"{comment_prefix} #CTX:[ID:{rec['id']}][ENV:{rec['env']}][D:{deps_str}]"


def inject_header_safely(fpath: Path, header_line: str) -> None:
    original_text = fpath.read_text(encoding="utf-8", errors="ignore")
    line_ending = "\r\n" if "\r\n" in original_text else "\n"
    lines = original_text.splitlines()

    if lines and lines[0].startswith("#!"):
        new_lines = [lines[0], header_line] + lines[1:]
    else:
        new_lines = [header_line] + lines

    new_text = line_ending.join(new_lines) + (line_ending if original_text.endswith(("\n", "\r")) else "")
    with fpath.open("w", encoding="utf-8", newline="") as f:
        f.write(new_text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap and audit #CTX headers (locally and via GitHub API).")
    parser.add_argument("--apply", action="store_true", help="Write #CTX headers to local files.")
    parser.add_argument("--github", type=str, help="GitHub repository (owner/repo or full URL).")
    parser.add_argument("--branch", type=str, default="main", help="GitHub branch (default: main).")
    parser.add_argument("--proxy", type=str, default=None, help="Explicit HTTP proxy (e.g., http://127.0.0.1:10809).")
    args = parser.parse_args()

    cfg = load_runtime_config()

    if args.github:
        print(f"[GitHub] Fetching repository structure for {args.github} ({args.branch})...")
        try:
            sources = fetch_github_sources(args.github, args.branch, cfg, proxy=args.proxy)
        except urllib.error.HTTPError as exc:
            print(f"[ERROR] GitHub API returned HTTP {exc.code}: {exc.reason}. Check URL, branch, or GITHUB_TOKEN.")
            sys.exit(1)
        except urllib.error.URLError as exc:
            print(f"[ERROR] Failed to connect to GitHub ({exc.reason}). Check network or pass --proxy.")
            sys.exit(1)
        except ValueError as exc:
            print(f"[ERROR] {exc}")
            sys.exit(1)

        plan = build_migration_plan(sources)
        to_update = [r for r in plan if not r["has_ctx"]]
        print(f"[GitHub] Source files scanned: {len(sources)} | Missing #CTX header: {len(to_update)}\n")
        for rec in to_update:
            print(f"  {rec['rel']}\n    -> {format_ctx_header(rec)}")
        print("\n[OK] Remote GitHub audit complete.")
        return

    sources = collect_local_sources(DEFAULT_ROOT, cfg)
    plan = build_migration_plan(sources)
    to_update = [r for r in plan if not r["has_ctx"]]

    if not to_update:
        print("[OK] All project files already have valid #CTX headers.")
        return

    print(f"Files missing #CTX header: {len(to_update)}\n")
    for rec in to_update:
        header = format_ctx_header(rec)
        print(f"  {rec['rel']}\n    -> {header}")
        if args.apply and rec["local_path"]:
            inject_header_safely(rec["local_path"], header)

    if args.apply:
        print(f"\n[OK] Injected #CTX headers into {len(to_update)} files.")
    else:
        print("\n[DRY-RUN] No files were modified on disk. Run with --apply to write changes.")


if __name__ == "__main__":
    main()
