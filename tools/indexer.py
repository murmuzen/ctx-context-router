# #CTX:[ID:PY_001][ENV:PYTHON_TOOLS][D:]
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import socket
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
META_DIR = ROOT_DIR / "tools" / "meta"
CONFIG_FILE = ROOT_DIR / "tools" / "ctx_config.json"
SIDECAR_FILE = ROOT_DIR / "tools" / "ctx_map.json"

DEFAULT_SCAN_DIRS = ["."]
DEFAULT_ALLOWED_EXTS = {".h", ".cpp", ".cs", ".java", ".py", ".proto", ".rs", ".ts", ".js", ".go"}
DEFAULT_IGNORE_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules", "target", "build", "Binaries", "Intermediate"}
DEFAULT_IGNORE_FILES = {"agent_router.py"}

DEFAULT_ALLOWED_DEPS = {
    "PR": set(), "CR": {"CR", "PR"}, "CM": {"CR", "PR", "CM"}, "NT": {"CR", "PR", "NT"},
    "UI": {"CR", "CM", "NT", "UI"}, "JV": {"PR", "JV"}, "PY": {"PR", "PY"}, "RS": {"PR", "RS"},
}

CTX_PATTERN = re.compile(r"#CTX:\[ID:([A-Z]{2}_\d{3,4})\]\[ENV:([A-Z0-9_]+)\]\[D:([^\]]*)\]")
TYPE_PATTERN = re.compile(r"^\s*(?:public\s+|export\s+)?(class|struct|interface|enum|message|service|def)\s+(?:[A-Z0-9_]+_API\s+)?([A-Za-z0-9_]+)")
UE_MACRO_PATTERN = re.compile(r"^\s*(UFUNCTION|UPROPERTY)\s*\((.*)\)")
PROTO_RPC_PATTERN = re.compile(r"^\s*(rpc|repeated|optional|required)?\s*([A-Za-z0-9_.<>]+)\s+([A-Za-z0-9_]+)\s*(?:\(|=)")
CPP_METHOD_PATTERN = re.compile(r"^\s*(?:virtual\s+|static\s+|FORCEINLINE\s+|inline\s+)*(?:const\s+)?[A-Za-z0-9_:<>*&]+\s+([A-Za-z0-9_]+)\s*\([^;]*\)\s*(?:const)?\s*(?:override)?\s*;")
INCLUDE_PATTERN = re.compile(r'^\s*#include\s+"([^"]+)"')

_DNS_CACHE: dict[str, str] = {}
_ORIG_GETADDRINFO = socket.getaddrinfo


def _udp_dns_lookup(host: str, dns_server: str = "1.1.1.1") -> str | None:
    if host in _DNS_CACHE:
        return _DNS_CACHE[host]
    qname = b"".join(bytes([len(p)]) + p.encode("ascii") for p in host.split(".")) + b"\x00"
    packet = b"\xaa\xbb\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + qname + b"\x00\x01\x00\x01"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(3.0)
            sock.sendto(packet, (dns_server, 53))
            data, _ = sock.recvfrom(512)
        idx = 12 + len(qname) + 4
        while idx + 12 <= len(data):
            rtype, _, _, rdlen = struct.unpack("!HHIH", data[idx + 2 : idx + 12])
            if rtype == 1 and rdlen == 4:
                ip = socket.inet_ntoa(data[idx + 12 : idx + 16])
                _DNS_CACHE[host] = ip
                return ip
            idx += 12 + rdlen
    except Exception:
        return None
    return None
def _smart_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    try:
        return _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
    except socket.gaierror:
        ip = _udp_dns_lookup(str(host))
        if ip:
            return _ORIG_GETADDRINFO(ip, port, family, type, proto, flags)
        raise


socket.getaddrinfo = _smart_getaddrinfo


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
                for key in ("allowed_exts", "ignore_dirs", "ignore_files"):
                    if key in raw:
                        cfg[key] = set(raw[key])
                if isinstance(raw.get("allowed_deps"), dict):
                    cfg["allowed_deps"] = {k: set(v) for k, v in raw["allowed_deps"].items()}
                if "github_token_env" in raw:
                    cfg["github_token_env"] = str(raw["github_token_env"])
                if isinstance(raw.get("dns_overrides"), dict):
                    cfg["dns_overrides"] = dict(raw["dns_overrides"])
                    _DNS_CACHE.update(cfg["dns_overrides"])
        except Exception as exc:
            print(f"[WARNING] Failed to parse {CONFIG_FILE.name}: {exc}")
    return cfg


def load_sidecar_map() -> dict[str, dict]:
    if not SIDECAR_FILE.exists():
        return {}
    try:
        data = json.loads(SIDECAR_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
def extract_api_info(lines: list[str], ext: str) -> tuple[str, list[str]]:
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
        if m_type and not m_type.group(2).startswith("_"):
            sigs.append(f"{m_type.group(1)}:{m_type.group(2)}")
            continue
        if ext == ".h" and in_public_section:
            m_ue = UE_MACRO_PATTERN.match(line)
            if m_ue:
                sigs.append(f"{m_ue.group(1)}({m_ue.group(2).strip()})")
                continue
            m_method = CPP_METHOD_PATTERN.match(line)
            if m_method and m_method.group(1) not in {"GENERATED_BODY", "GENERATED_UCLASS_BODY", "GENERATED_USTRUCT_BODY"}:
                sigs.append(f"fn:{m_method.group(1)}")
                continue
        if ext == ".proto" and PROTO_RPC_PATTERN.match(line):
            sigs.append(f"proto:{stripped.rstrip(';{ ')}")
    digest = hashlib.blake2b("|".join(sigs).encode("utf-8"), digest_size=8).hexdigest()
    return digest, sigs[:12]


def extract_local_includes(lines: list[str]) -> list[str]:
    return [Path(m.group(1)).name for line in lines if (m := INCLUDE_PATTERN.match(line)) and not m.group(1).endswith(".generated.h")]


def parse_github_url(repo_url: str) -> tuple[str, str]:
    clean = repo_url.strip().rstrip("/").removesuffix(".git")
    gh_domain = "github" + ".com/"
    if gh_domain in clean:
        clean = clean.split(gh_domain, 1)[1]
    parts = [p for p in clean.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"Invalid GitHub repository target: {repo_url} (expected owner/repo)")
    return parts[0], parts[1]


def fetch_text_safe(url: str, headers: dict[str, str], proxy: str | None = None, timeout: float = 25.0) -> str:
    req = urllib.request.Request(url, headers=headers)
    if proxy:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")
def fetch_github_sources(repo_url: str, branch: str, cfg: dict, proxy: str | None = None) -> list[dict]:
    owner, repo = parse_github_url(repo_url)
    token = os.environ.get(cfg["github_token_env"], "").strip()
    headers = {"User-Agent": "CTX-Indexer/1.2", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    api_base = "https://api." + "github.com"
    raw_base = "https://raw." + "githubusercontent.com"
    tree_data = json.loads(fetch_text_safe(f"{api_base}/repos/{owner}/{repo}/git/trees/{branch}?recursive=1", headers, proxy))

    target_paths = [
        item["path"] for item in tree_data.get("tree", [])
        if item.get("type") == "blob"
        and (p := Path(item["path"])).name not in cfg["ignore_files"]
        and p.suffix in cfg["allowed_exts"]
        and not any(part in cfg["ignore_dirs"] or part.startswith(".") for part in p.parts[:-1])
    ]

    def _download_one(rel_path: str) -> dict:
        raw_url = f"{raw_base}/{owner}/{repo}/{branch}/{urllib.parse.quote(rel_path)}"
        raw_headers = {"User-Agent": "CTX-Indexer/1.2", **({"Authorization": f"Bearer {token}"} if token else {})}
        text = fetch_text_safe(raw_url, raw_headers, proxy)
        p = Path(rel_path)
        return {"rel": rel_path, "name": p.name, "suffix": p.suffix, "lines": text.splitlines(), "chars": len(text)}

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(_download_one, target_paths))


def collect_local_sources(cfg: dict) -> tuple[list[dict], list[str]]:
    sources, read_errors = [], []
    for rel_dir in cfg["scan_dirs"]:
        base = (ROOT_DIR / rel_dir).resolve()
        if not base.exists():
            continue
        for root_str, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in cfg["ignore_dirs"] and not d.startswith(".")]
            for fname in files:
                fpath = Path(root_str) / fname
                if fname in cfg["ignore_files"] or fpath.suffix not in cfg["allowed_exts"]:
                    continue
                rel_path = fpath.relative_to(ROOT_DIR).as_posix()
                try:
                    text = fpath.read_text(encoding="utf-8", errors="ignore")
                    sources.append({"rel": rel_path, "name": fname, "suffix": fpath.suffix, "lines": text.splitlines(), "chars": len(text)})
                except Exception as exc:
                    read_errors.append(f"Failed to read {rel_path}: {exc}")
    return sources, read_errors
def detect_cycles(graph: dict[str, list[str]]) -> list[str] | None:
    visited, stack, path = set(), set(), []
    def dfs(node: str) -> list[str] | None:
        visited.add(node); stack.add(node); path.append(node)
        for dep in graph.get(node, []):
            if dep not in visited and (res := dfs(dep)):
                return res
            if dep in stack:
                return path[path.index(dep):] + [dep]
        stack.remove(node); path.pop()
        return None
    for node in graph:
        if node not in visited and (cycle := dfs(node)):
            return cycle
    return None


def print_token_stats(registry: dict[str, dict], char_counts: dict[str, int], shards: dict[str, dict]) -> None:
    if not registry:
        return
    total_chars = sum(char_counts.values())
    total_tokens = max(1, total_chars // 4)
    avg_shard = sum(len(json.dumps(s, ensure_ascii=False)) for s in shards.values()) // max(1, len(shards))
    slices = [max(1, (char_counts.get(fid, 0) + sum(char_counts.get(d, 0) for d in data["deps"]) + avg_shard) // 4) for fid, data in registry.items()]
    avg_slice = sum(slices) // len(slices)
    saved_pct = max(0.0, (1.0 - avg_slice / total_tokens) * 100.0)
    print(f"\n--- #CTX TOKEN BENCHMARK ---\n  Modules: {len(registry)} | Full: ~{total_tokens:,} tok | #CTX Slice: ~{avg_slice:,} tok | Saved: {saved_pct:.1f}% ({total_tokens / max(1, avg_slice):.1f}x)\n---------------------------\n")


def run_indexer(github_url: str | None = None, branch: str = "main", proxy: str | None = None, show_stats: bool = False) -> None:
    cfg = load_runtime_config()
    registry, char_counts, filename_to_id, raw_includes_map, missing_ctx, errors = {}, {}, {}, {}, [], []
    if github_url:
        print(f"[GitHub] Streaming validation for {github_url} ({branch})...")
        sources = fetch_github_sources(github_url, branch, cfg, proxy=proxy)
    else:
        sources, read_errors = collect_local_sources(cfg)
        errors.extend(read_errors)

    sidecar_map = {} if github_url else load_sidecar_map()
    for src in sources:
        rel_path, fname, suffix, lines = src["rel"], src["name"], src["suffix"], src["lines"]
        match = CTX_PATTERN.search("\n".join(lines[:3]))
        sc = sidecar_map.get(rel_path)
        if match:
            file_id, env_name, deps = match.group(1), match.group(2), [d.strip() for d in match.group(3).split(",") if d.strip()]
        elif sc and "id" in sc:
            file_id, env_name, deps = str(sc["id"]).strip(), str(sc.get("env", "CORE")).strip(), [str(d).strip() for d in sc.get("deps", []) if str(d).strip()]
        else:
            missing_ctx.append(rel_path)
            continue
        prefix = file_id.split("_")[0]
        if file_id in registry:
            errors.append(f"[{file_id}] DUPLICATE ID: {rel_path}")
            continue
        allowed = cfg["allowed_deps"].get(prefix)
        if allowed is None:
            errors.append(f"[{file_id}] Unknown layer prefix '{prefix}' in {rel_path}")
        else:
            for dep in deps:
                if dep.split("_")[0] not in allowed:
                    errors.append(f"[{file_id}] LAYER ISOLATION VIOLATION in {rel_path}: {prefix} -> {dep}")
        api_hash, api_sigs = extract_api_info(lines, suffix)
        registry[file_id] = {"path": rel_path, "env": env_name, "hash": api_hash, "api": api_sigs, "deps": deps, "used_by": []}
        char_counts[file_id] = src.get("chars", sum(len(l) for l in lines))
        if suffix == ".h":
            filename_to_id[fname] = file_id
        if suffix in {".h", ".cpp"}:
            raw_includes_map[file_id] = extract_local_includes(lines)

    for fid, data in registry.items():
        for dep in data["deps"]:
            if dep not in registry:
                errors.append(f"[{fid}] BROKEN REFERENCE in {data['path']}: '{dep}'")
        for inc in raw_includes_map.get(fid, []):
            tid = filename_to_id.get(inc)
            if tid and tid != fid and tid not in data["deps"]:
                errors.append(f"[{fid}] UNDECLARED INCLUDE in {data['path']}: '{inc}' ({tid})")

    if cycle := detect_cycles({fid: d["deps"] for fid, d in registry.items()}):
        errors.append(f"CYCLIC DEPENDENCY DETECTED: {' -> '.join(cycle)}")
    if errors:
        print("\n[ERROR] Architecture validation failed:\n" + "\n".join(f"  * {e}" for e in errors))
        sys.exit(1)
    for fid, data in registry.items():
        for dep in data["deps"]:
            if fid not in registry[dep]["used_by"]:
                registry[dep]["used_by"].append(fid)

    shards: dict[str, dict] = {}
    for fid, data in sorted(registry.items()):
        shards.setdefault(fid.split("_")[0], {})[fid] = data
    if github_url:
        print(f"[OK] Remote GitHub validation passed. Modules verified: {len(registry)}.")
        if show_stats:
            print_token_stats(registry, char_counts, shards)
        return
    META_DIR.mkdir(parents=True, exist_ok=True)
    for old in META_DIR.glob("meta_*.json"):
        old.unlink()
    for prefix, sdata in shards.items():
        (META_DIR / f"meta_{prefix}.json").write_text(json.dumps(sdata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[OK] Indexing complete. Modules indexed: {len(registry)}. Shards: {list(shards.keys())}")
    if show_stats:
        print_token_stats(registry, char_counts, shards)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Deterministic #CTX architecture indexer and layer validator.")
    p.add_argument("--github", type=str)
    p.add_argument("--branch", type=str, default="main")
    p.add_argument("--proxy", type=str, default=None)
    p.add_argument("--stats", action="store_true")
    a = p.parse_args()
    run_indexer(github_url=a.github, branch=a.branch, proxy=a.proxy, show_stats=a.stats)
