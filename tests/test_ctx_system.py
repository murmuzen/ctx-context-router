# #CTX:[ID:PY_005][ENV:PYTHON_TOOLS][D:PY_001,PY_003]
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for candidate_dir in (PROJECT_ROOT, PROJECT_ROOT / "tools"):
    if candidate_dir.exists() and str(candidate_dir) not in sys.path:
        sys.path.insert(0, str(candidate_dir))

import bootstrap_ctx  # noqa: E402
import indexer  # noqa: E402


class TestCtxSystem(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self._saved_attrs: list[tuple[object, str, object]] = []

        for mod in (indexer, bootstrap_ctx):
            for attr in ("ROOT_DIR", "DEFAULT_ROOT", "PROJECT_ROOT"):
                if hasattr(mod, attr):
                    self._saved_attrs.append((mod, attr, getattr(mod, attr)))
                    setattr(mod, attr, self.root)
            for attr in ("META_DIR", "DEFAULT_META_DIR"):
                if hasattr(mod, attr):
                    self._saved_attrs.append((mod, attr, getattr(mod, attr)))
                    setattr(mod, attr, self.root / "tools" / "meta")
            for attr in ("CONFIG_FILE", "CONFIG_PATH"):
                if hasattr(mod, attr):
                    self._saved_attrs.append((mod, attr, getattr(mod, attr)))
                    setattr(mod, attr, self.root / "tools" / "ctx_config.json")
            for attr in ("SIDECAR_FILE",):
                if hasattr(mod, attr):
                    self._saved_attrs.append((mod, attr, getattr(mod, attr)))
                    setattr(mod, attr, self.root / "tools" / "ctx_map.json")
            for attr in ("SCAN_DIRS", "DEFAULT_SCAN_DIRS"):
                if hasattr(mod, attr):
                    self._saved_attrs.append((mod, attr, list(getattr(mod, attr))))
                    setattr(mod, attr, ["."])
    def tearDown(self) -> None:
        for mod, attr, val in reversed(self._saved_attrs):
            setattr(mod, attr, val)
        self.tmp_dir.cleanup()

    def _run_indexer_silent(self) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            indexer.run_indexer()
        return buf.getvalue()

    def test_bootstrap_and_index_clean_project(self) -> None:
        (self.root / "api.py").write_text("def ping():\n    return True\n", encoding="utf-8")
        (self.root / "worker.py").write_text("import api\n\ndef run():\n    return api.ping()\n", encoding="utf-8")

        sources = bootstrap_ctx.collect_local_sources(self.root)
        plan = bootstrap_ctx.build_migration_plan(sources)
        for rec in plan:
            if not rec["has_ctx"] and rec.get("local_path"):
                header = bootstrap_ctx.format_ctx_header(rec)
                bootstrap_ctx.inject_header_safely(rec["local_path"], header)

        out = self._run_indexer_silent()
        self.assertIn("[OK]", out)
        self.assertTrue((self.root / "tools" / "meta" / "meta_PY.json").exists())

    def test_non_invasive_sidecar_mode(self) -> None:
        raw_code = "export function greet() { return 'hi'; }\n"
        ts_file = self.root / "src" / "ui" / "Button.ts"
        ts_file.parent.mkdir(parents=True, exist_ok=True)
        ts_file.write_text(raw_code, encoding="utf-8")

        sidecar_path = self.root / "tools" / "ctx_map.json"
        sources = bootstrap_ctx.collect_local_sources(self.root)
        plan = bootstrap_ctx.build_migration_plan(sources, sidecar_map={})
        bootstrap_ctx.save_sidecar_map(plan, sidecar_path)

        self.assertEqual(ts_file.read_text(encoding="utf-8"), raw_code)
        self.assertTrue(sidecar_path.exists())

        out = self._run_indexer_silent()
        self.assertIn("[OK]", out)
        self.assertTrue((self.root / "tools" / "meta" / "meta_UI.json").exists())

    def test_cycle_detection(self) -> None:
        (self.root / "A.h").write_text("// #CTX:[ID:CR_001][ENV:CLIENT_CORE][D:CR_002]\nclass A {};\n", encoding="utf-8")
        (self.root / "B.h").write_text("// #CTX:[ID:CR_002][ENV:CLIENT_CORE][D:CR_001]\nclass B {};\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self._run_indexer_silent()

    def test_layer_violation(self) -> None:
        (self.root / "Server.java").write_text("// #CTX:[ID:JV_001][ENV:JAVA_SERVER][D:]\npublic class Server {}\n", encoding="utf-8")
        (self.root / "Hud.h").write_text("// #CTX:[ID:UI_001][ENV:CLIENT_UI][D:JV_001]\nclass UHud {};\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self._run_indexer_silent()

    def test_hidden_cpp_include(self) -> None:
        (self.root / "Core.h").write_text("// #CTX:[ID:CR_001][ENV:CLIENT_CORE][D:]\nclass FCore {};\n", encoding="utf-8")
        (self.root / "Comp.h").write_text('// #CTX:[ID:CR_002][ENV:CLIENT_CORE][D:]\n#include "Core.h"\nclass UComp {};\n', encoding="utf-8")
        with self.assertRaises(SystemExit):
            self._run_indexer_silent()


if __name__ == "__main__":
    unittest.main()
