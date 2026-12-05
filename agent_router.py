import contextlib
import io
import json
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OLLAMA_URL = "http://127.0.0.1:11434"
PROJECT_ROOT = Path(__file__).resolve().parent
TOOLS_DIR = PROJECT_ROOT / "tools"
META_DIR = TOOLS_DIR / "meta"
MAX_READ_CHARS_PER_FILE = 10000

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from indexer import run_indexer  # noqa: E402

LAST_ACTIVE_MODEL: str | None = None
VRAM_LOCK = threading.Lock()

CTX_TAG_MAP = {
    "CR": "cpp-core-expert",
    "CM": "cpp-core-expert",
    "NT": "cpp-core-expert",
    "UI": "ui-expert",
    "JV": "java-expert",
    "EC": "java-expert",
    "LC": "java-expert",
    "AI": "java-expert",
    "PY": "py-expert",
    "PR": "devops-expert",
    "RS": "rust-expert",
}

EXPERT_RULES = [
    ("cpp-core-expert", r"\b(unreal|ue5|uproperty|ufunction|actor|component|fsocket|enhancedinput|c\+\+)\b"),
    ("ui-expert", r"\b(umg|common\s*ui|widget|hud|ui|frontend|layout|button)\b"),
    ("java-expert", r"\b(java|netty|postgresql|redis|maven|gradle|server|backend|microservice)\b"),
    ("devops-expert", r"\b(proto\w*|protoc|devops|build|contract|deploy|linux|nginx|docker)\b"),
    ("py-expert", r"\b(python|indexer|blake2b|parser|script|cli)\b"),
    ("rust-expert", r"\b(rust|cargo|tokio|prost|worker)\b"),
]

ID_REGEX = re.compile(r"\[ID:\s*([A-Z]{2})_(\d{3,4})\]", re.IGNORECASE)
HUMAN_REF_REGEX = re.compile(r"(?:^|\s)(?:@|/(?:plan|review|code)\s+)([A-Za-z0-9_.-]+)", re.IGNORECASE)
TAG_STRIP_REGEX = re.compile(r"(?:#(?:CLEAN|READ|REVIEW|PLAN)|/(?:plan|review|code|clear))\b", re.IGNORECASE)
def load_all_shards() -> dict[str, dict]:
    merged: dict[str, dict] = {}
    if not META_DIR.exists():
        return merged
    for shard_file in META_DIR.glob("meta_*.json"):
        try:
            merged.update(json.loads(shard_file.read_text(encoding="utf-8")))
        except Exception:
            continue
    return merged


def resolve_human_references(text: str) -> str:
    all_modules = load_all_shards()
    if not all_modules:
        return text

    name_to_id: dict[str, str] = {}
    for mod_id, data in all_modules.items():
        stem = Path(data.get("path", "")).stem.lower()
        if stem and stem not in name_to_id:
            name_to_id[stem] = mod_id

    extra_tags: list[str] = []
    for match in HUMAN_REF_REGEX.finditer(text):
        token = match.group(1).strip()
        upper_token = token.upper()
        if re.fullmatch(r"[A-Z]{2}_\d{3,4}", upper_token) and upper_token in all_modules:
            extra_tags.append(f"[ID:{upper_token}]")
        else:
            stem = Path(token).stem.lower()
            if stem in name_to_id:
                extra_tags.append(f"[ID:{name_to_id[stem]}]")

    if extra_tags:
        unique_tags = " ".join(dict.fromkeys(extra_tags))
        return f"{unique_tags} {text}"
    return text


def load_shard_entry(module_id: str) -> dict | None:
    prefix = module_id.split("_")[0].upper()
    shard_file = META_DIR / f"meta_{prefix}.json"
    if not shard_file.exists():
        return None
    try:
        data = json.loads(shard_file.read_text(encoding="utf-8"))
        return data.get(module_id.upper())
    except Exception:
        return None


def read_module_source(rel_path: str) -> str:
    target = (PROJECT_ROOT / rel_path).resolve()
    if not target.exists() or not target.is_relative_to(PROJECT_ROOT):
        return f"// [File not found: {rel_path}]"
    try:
        chunks = []
        text = target.read_text(encoding="utf-8", errors="ignore")
        if len(text) > MAX_READ_CHARS_PER_FILE:
            text = text[:MAX_READ_CHARS_PER_FILE] + f"\n// ... [TRUNCATED AT {MAX_READ_CHARS_PER_FILE} CHARS] ..."
        chunks.append(text)

        if target.suffix == ".h":
            cpp_target = target.with_suffix(".cpp")
            if cpp_target.exists():
                cpp_text = cpp_target.read_text(encoding="utf-8", errors="ignore")
                if len(cpp_text) > MAX_READ_CHARS_PER_FILE:
                    cpp_text = cpp_text[:MAX_READ_CHARS_PER_FILE] + f"\n// ... [TRUNCATED AT {MAX_READ_CHARS_PER_FILE} CHARS] ..."
                chunks.append(f"\n// === PAIRED IMPLEMENTATION FILE: {cpp_target.name} ===\n" + cpp_text)

        return "\n".join(chunks)
    except Exception as exc:
        return f"// [Error reading {rel_path}: {exc}]"
def build_project_toc() -> str:
    all_modules = load_all_shards()
    if not all_modules:
        return ""
    lines = ["[PROJECT_MODULE_INDEX]"]
    for mod_id, data in sorted(all_modules.items()):
        deps_str = ",".join(data.get("deps", []))
        lines.append(f"- #CTX:[ID:{mod_id}][ENV:{data['env']}][D:{deps_str}] -> {data['path']}")
    lines.append("[/PROJECT_MODULE_INDEX]")
    return "\n".join(lines)


def build_shard_context(prompt_text: str, include_source: bool = False) -> str:
    found_ids = [f"{m.group(1).upper()}_{m.group(2)}" for m in ID_REGEX.finditer(prompt_text)]
    if not found_ids:
        return ""

    lines = ["[SHARD_REGISTRY_CONTEXT]"]
    seen = set()
    files_to_attach: dict[str, str] = {}

    for fid in found_ids:
        if fid in seen:
            continue
        seen.add(fid)
        entry = load_shard_entry(fid)
        if not entry:
            lines.append(f"- {fid}: new module (not yet indexed)")
            continue

        lines.append(f"- TARGET {fid}: path='{entry['path']}', env={entry['env']}, used_by={entry.get('used_by', [])}")
        if include_source:
            files_to_attach[fid] = entry["path"]

        deps = entry.get("deps", [])
        if deps:
            dep_details = []
            for dep_id in deps:
                dep_entry = load_shard_entry(dep_id)
                dep_path = dep_entry["path"] if dep_entry else "unknown"
                dep_details.append(f"{dep_id} ({dep_path})")
                if include_source and dep_entry and dep_id not in files_to_attach:
                    files_to_attach[dep_id] = dep_path
            lines.append(f"  ALLOWED_DEPS: {', '.join(dep_details)}")

    lines.append("[/SHARD_REGISTRY_CONTEXT]")

    if include_source and files_to_attach:
        lines.append("\n[ATTACHED_SHARD_SOURCES]")
        for mod_id, mod_path in files_to_attach.items():
            code = read_module_source(mod_path)
            lines.append(f"--- FILE {mod_id} ({mod_path}) ---\n{code}\n--- END FILE {mod_id} ---")
        lines.append("[/ATTACHED_SHARD_SOURCES]")

    return "\n".join(lines)
EXPERT_REVIEW_CHECKLISTS = {
    "cpp-core-expert": (
        "STRICT C++ AUDIT MODE (text report only, DO NOT output <write_to_file>):\n"
        "1. Thread safety: calling delegates or accessing UI/main-thread objects from background threads without proper marshaling.\n"
        "2. Memory & sockets: raw pointer ownership, socket/buffer leaks, out-of-bounds reads, passing heavy containers by value instead of const&.\n"
        "If no concrete bugs exist in the provided code, reply with a single word: CLEAN."
    ),
    "ui-expert": (
        "STRICT UI AUDIT MODE (text report only, DO NOT output <write_to_file>):\n"
        "1. Null dereferences: accessing bound widgets, controllers, or subsystems without validity checks.\n"
        "2. Event leaks: subscribing to delegates/events on mount without unsubscribing on destroy.\n"
        "3. Layer violations: network serialization or domain business logic inside UI components.\n"
        "If no concrete bugs exist in the provided code, reply with a single word: CLEAN."
    ),
    "java-expert": (
        "STRICT JAVA BACKEND AUDIT MODE (text report only, DO NOT output <write_to_file>):\n"
        "1. Schema mismatch with attached .proto contracts, potential NullPointerException or IndexOutOfBoundsException on malformed packets.\n"
        "2. ByteBuf/resource leaks on exceptions, blocking event loops with heavy synchronous I/O.\n"
        "If no concrete bugs exist in the provided code, reply with a single word: CLEAN."
    ),
    "py-expert": (
        "STRICT PYTHON AUDIT MODE (text report only, DO NOT output <write_to_file>):\n"
        "1. Unhandled I/O exceptions, path traversal outside PROJECT_ROOT, encoding errors, or faulty regex patterns.\n"
        "If no concrete bugs exist in the provided code, reply with a single word: CLEAN."
    ),
    "rust-expert": (
        "STRICT RUST AUDIT MODE (text report only, DO NOT output <write_to_file>):\n"
        "1. Calling unwrap()/expect() on untrusted network or user inputs, blocking async Tokio executor threads.\n"
        "If no concrete bugs exist in the provided code, reply with a single word: CLEAN."
    ),
    "devops-expert": (
        "STRICT PROTO/DEVOPS AUDIT MODE (text report only, DO NOT output <write_to_file>):\n"
        "1. Breaking backward compatibility on Protobuf field numbers or violating [PR] layer isolation.\n"
        "If no concrete bugs exist in the provided code, reply with a single word: CLEAN."
    ),
}
def detect_pipeline(prompt_text: str, is_plan: bool = False) -> list[str]:
    if is_plan:
        return ["project-instructor"]

    ctx_matches = ID_REGEX.findall(prompt_text)
    if ctx_matches:
        pipeline = []
        for prefix, _ in ctx_matches:
            model = CTX_TAG_MAP.get(prefix.upper())
            if model and model not in pipeline:
                pipeline.append(model)
        if pipeline:
            return pipeline

    first_block = prompt_text[:400].lower()
    matches = []
    for model_name, pattern in EXPERT_RULES:
        m = re.search(pattern, first_block, re.IGNORECASE)
        if m:
            matches.append((m.start(), model_name))
    matches.sort(key=lambda x: x[0])

    pipeline = []
    for _, model_name in matches:
        if model_name not in pipeline:
            pipeline.append(model_name)
    return pipeline if pipeline else ["cpp-core-expert"]


def extract_last_user_text(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def run_architecture_validator() -> str:
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            run_indexer()
        output = buf.getvalue().strip()
        return f"\n[OK] **Architecture Validation (#CTX):** `{output}`\n"
    except SystemExit:
        output = buf.getvalue().strip()
        return f"\n[ERROR] **Architecture Violation Detected (#CTX):**\n```text\n{output}\n```\n"
    except Exception as exc:
        return f"\n[WARN] Validator error: {exc}\n"


def safe_write_project_file(rel_path: str, content: str) -> str:
    clean_rel = rel_path.strip().lstrip("/\\")
    root_str = str(PROJECT_ROOT).lower().replace("\\", "/")
    norm_rel = clean_rel.replace("\\", "/")
    if norm_rel.lower().startswith(root_str):
        clean_rel = norm_rel[len(root_str):].lstrip("/")

    target = (PROJECT_ROOT / clean_rel).resolve()
    if not target.is_relative_to(PROJECT_ROOT):
        return f"[WARN] Blocked write attempt outside project root: {rel_path}"

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    print(f"[Router -> Disk] Wrote file: {target.relative_to(PROJECT_ROOT)}")
    return f"\n[OK] **File written to disk:** `{target.relative_to(PROJECT_ROOT)}`\n"


def strip_markdown_fences(code: str) -> str:
    lines = code.strip().splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines) + ("\n" if lines else "")


def apply_file_blocks(text: str, read_only: bool = False) -> str:
    if read_only:
        return text

    xml_pattern = re.compile(
        r"<write_to_file>\s*<path>(.*?)</path>\s*<content>(.*?)</content>\s*</write_to_file>",
        re.DOTALL | re.IGNORECASE,
    )
    files_written = False

    def _replacer(match: re.Match) -> str:
        nonlocal files_written
        files_written = True
        file_path = match.group(1).strip()
        file_content = strip_markdown_fences(match.group(2))
        return safe_write_project_file(file_path, file_content)

    result_text = xml_pattern.sub(_replacer, text)
    if files_written:
        result_text += run_architecture_validator()
    return result_text


def unload_previous_model_if_needed(new_model: str) -> None:
    global LAST_ACTIVE_MODEL
    with VRAM_LOCK:
        if LAST_ACTIVE_MODEL and LAST_ACTIVE_MODEL != new_model:
            print(f"[Router -> VRAM] Unloading {LAST_ACTIVE_MODEL} before loading {new_model}...")
            try:
                req = urllib.request.Request(
                    f"{OLLAMA_URL}/api/generate",
                    data=json.dumps({"model": LAST_ACTIVE_MODEL, "keep_alive": 0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10.0):
                    pass
            except Exception:
                pass
        LAST_ACTIVE_MODEL = new_model
def make_sse_chunk(content: str | None = None, finish_reason: str | None = None) -> bytes:
    delta = {}
    if content is not None:
        delta["content"] = content
    chunk = {
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": "auto-agent-router",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")


class RouterHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/v1/models":
            self._send_json(200, {
                "object": "list",
                "data": [{"id": "auto-agent-router", "object": "model", "created": int(time.time()), "owned_by": "local"}],
            })
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if self.path.rstrip("/") != "/v1/chat/completions":
            self._send_json(404, {"error": "Not found"})
            return

        content_len = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(content_len).decode("utf-8"))
        body.pop("tools", None)
        body.pop("tool_choice", None)

        raw_messages = body.get("messages", [])
        stream = bool(body.get("stream", False))
        raw_user_text = extract_last_user_text(raw_messages)

        lower_text = raw_user_text.lower()
        plan_mode = "#plan" in lower_text or lower_text.lstrip().startswith("/plan")
        review_mode = "#review" in lower_text or lower_text.lstrip().startswith("/review")
        has_at_ref = bool(HUMAN_REF_REGEX.search(raw_user_text))

        resolved_text = resolve_human_references(raw_user_text)
        has_target_id = bool(ID_REGEX.search(resolved_text))
        read_mode = "#read" in lower_text or review_mode or has_at_ref or (plan_mode and has_target_id)
        clean_mode = "#clear" in lower_text or "/clear" in lower_text or "#clean" in lower_text or read_mode or plan_mode or has_target_id

        cleaned_user_text = TAG_STRIP_REGEX.sub("", resolved_text).strip()
        target_model = detect_pipeline(cleaned_user_text, is_plan=plan_mode)[0]
        shard_context = build_shard_context(cleaned_user_text, include_source=read_mode)

        system_instructions = []
        if plan_mode:
            system_instructions.append(
                "ORCHESTRATOR MODE (/plan): STRICTLY FORBIDDEN to write source code, ``` blocks, or invent new IDs. "
                "Copy the exact #CTX passport and file path from [PROJECT_MODULE_INDEX] or [SHARD_REGISTRY_CONTEXT], "
                "and summarize ONLY the requested task in 3-4 concise bullet lines."
            )
            if not has_target_id:
                toc = build_project_toc()
                if toc:
                    system_instructions.append(toc)
        elif not review_mode:
            system_instructions.append(
                "To create or overwrite any file, ALWAYS output its full contents using:\n"
                "<write_to_file>\n<path>relative/path/to/file</path>\n<content>\nfull file code\n</content>\n</write_to_file>\n"
                "The router will automatically save the file to disk and validate the dependency graph."
            )

        if review_mode and target_model in EXPERT_REVIEW_CHECKLISTS:
            system_instructions.append(EXPERT_REVIEW_CHECKLISTS[target_model])
            if not cleaned_user_text or cleaned_user_text.startswith("[ID:"):
                cleaned_user_text += "\nRun strict code audit according to the checklist."

        if shard_context:
            system_instructions.append(shard_context)

        tool_hint = {"role": "system", "content": "\n\n".join(system_instructions)}

        if clean_mode:
            messages = [tool_hint, {"role": "user", "content": cleaned_user_text}]
            print(f"[Router -> VRAM] Clean context | Mode: {'REVIEW' if review_mode else ('PLAN' if plan_mode else 'WORK')}")
        else:
            messages = [tool_hint] + raw_messages

        body["messages"] = messages
        body["model"] = target_model
        body["keep_alive"] = "15m"
        print(f"[Router] Active agent: {target_model} | Shard context: {'YES' if shard_context else 'NO'}")

        unload_previous_model_if_needed(target_model)
        req = urllib.request.Request(
            f"{OLLAMA_URL}/v1/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            full_parts = []
            with urllib.request.urlopen(req, timeout=600.0) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="ignore").strip()
                    if not line.startswith("data: "):
                        continue
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        parsed = json.loads(data_str)
                        first_choice = next(iter(parsed.get("choices") or ()), {})
                        delta = first_choice.get("delta", {}).get("content", "")
                        if delta:
                            full_parts.append(delta)
                    except json.JSONDecodeError:
                        continue

            final_text = apply_file_blocks("".join(full_parts), read_only=review_mode or plan_mode)
            self.wfile.write(make_sse_chunk(content=final_text))
            self.wfile.write(make_sse_chunk(finish_reason="stop"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        body["stream"] = False
        with urllib.request.urlopen(req, timeout=600.0) as resp:
            res_json = json.loads(resp.read().decode("utf-8"))
            first_choice = next(iter(res_json.get("choices") or ()), {})
            raw_text = first_choice.get("message", {}).get("content", "")
            final_text = apply_file_blocks(raw_text, read_only=review_mode or plan_mode)
            self._send_json(200, {
                "id": f"chatcmpl-{int(time.time())}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": "auto-agent-router",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": final_text}, "finish_reason": "stop"}],
            })


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 11435), RouterHTTPHandler)
    print("[Router] Zero-Dependency server listening on http://127.0.0.1:11435 (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[Router] Shutting down server...")
    finally:
        server.server_close()
        print("[Router] Port 11435 released. Shutdown complete.")
