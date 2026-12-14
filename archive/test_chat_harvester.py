import contextlib
import builtins
import gzip
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import chat_harvester as h

HERE = pathlib.Path(__file__).resolve().parent


def jsonl(path, *objects):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(o) + "\n" for o in objects), encoding="utf-8")


def codex(role, text, ident=""):
    return {"type": "response_item", "payload": {"type": "message", "role": role,
            "id": ident, "content": [{"text": text}]}}


class HarvestTests(unittest.TestCase):
    def test_codex_direct_nested_zstd_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            jsonl(root / "flat.jsonl", codex("user", "hello token=supersecret"),
                  codex("user", "<INSTRUCTIONS>noise"), codex("user", "<environment_context>noise"),
                  codex("user", "# AGENTS.md instructions noise"))
            jsonl(root / "nested" / "plain.jsonl", codex("assistant", "world"))
            compressed = root / "nested" / "compressed.jsonl.zst"
            compressed.write_bytes(b"mock")
            original_import = builtins.__import__
            def no_modules(name, *args, **kwargs):
                if name == "compression":
                    raise ImportError(name)
                return original_import(name, *args, **kwargs)
            stats = {"files": 0, "zst_skipped_no_decoder": 0}
            with mock.patch("builtins.__import__", side_effect=no_modules), contextlib.redirect_stderr(io.StringIO()) as err:
                records = list(h.harvest_codex(root, "test", stats=stats))
            self.assertEqual({r["text"] for r in records}, {"hello [SECRET_REDACTED]", "world"})
            self.assertEqual(stats["zst_skipped_no_decoder"], 1)
            self.assertIn("zstd decoder", err.getvalue())

    def test_real_zstd_when_available(self):
        data = (json.dumps(codex("assistant", "real compressed")) + "\n").encode()
        try:
            from compression import zstd
        except ImportError:
            zstd = None
        if zstd is None:
            self.skipTest("no standard-library zstd encoder available")
        compressed = zstd.compress(data)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "real.jsonl.zst").write_bytes(compressed)
            self.assertEqual([r["text"] for r in h.harvest_codex(root, "test")], ["real compressed"])

    def test_gzip_cli_index_and_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            cod = root / "codex"
            pi = root / "pi"
            ag = root / "brain"
            jsonl(cod / "sessions" / "a.jsonl", codex("user", "hello api_key=secret", "1"))
            jsonl(pi / "p.jsonl", {"type": "message", "id": "x", "message": {"role": "assistant", "content": "pi reply"}})
            jsonl(ag / "conv" / ".system_generated" / "logs" / "transcript.jsonl", {"type": "USER_INPUT", "content": "hi ag", "step_index": 1})
            out = root / "out"
            subprocess.run([sys.executable, str(HERE / "harvest_host_all.py"), "--device", "laptop-mac", "--out-dir", str(out), "--codex-dir", str(cod), "--pi-dir", str(pi), "--antigravity-dir", str(ag)], check=True, capture_output=True)
            summary = json.loads((out / "harvest_summary_laptop-mac.json").read_text(encoding="utf-8"))
            self.assertEqual(set(summary), {"codex", "piagent", "antigravity"})
            for name, info in summary.items():
                self.assertEqual((info["files"], info["records"], info["zst_skipped_no_decoder"]), (1, 1, 0))
                with gzip.open(out / f"{name}_laptop-mac.ndjson.gz", "rt", encoding="utf-8") as f:
                    self.assertEqual(len(list(f)), 1)
            gz = out / "codex_laptop-mac.ndjson.gz"
            with gzip.open(gz, "rt", encoding="utf-8") as f:
                self.assertNotIn("api_key=secret", f.read())
            command = [sys.executable, str(HERE / "fts5_indexer.py"), "--db", str(root / "test.db"), "--ingest", str(gz)]
            first = json.loads(subprocess.check_output(command, text=True, encoding="utf-8"))
            second = json.loads(subprocess.check_output(command, text=True, encoding="utf-8"))
            self.assertEqual((first["inserted"], second["inserted"]), (1, 0))
            output = root / "explicit.gz"
            subprocess.run([sys.executable, str(HERE / "chat_harvester.py"), "--source", "codex", "--path", str(cod), "--out", str(output), "--out-gz"], check=True, capture_output=True)
            with gzip.open(output, "rt", encoding="utf-8") as f:
                self.assertEqual(len(list(f)), 1)
            with self.assertRaises(ValueError):
                h.write_records(iter(()), cod / "unsafe.ndjson.gz", [cod])
            with self.assertRaises(FileExistsError):
                h.write_records(iter(()), gz, [cod])


if __name__ == "__main__":
    unittest.main()
