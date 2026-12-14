#!/usr/bin/env python3
"""Harvest existing local conversation sources into separate gzip streams."""
import argparse
import json
import pathlib
import re
import time

import chat_harvester as harvest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--device", required=True)
    ap.add_argument("--out-dir", required=True, type=pathlib.Path)
    ap.add_argument("--codex-dir", type=pathlib.Path, default=pathlib.Path.home() / ".codex")
    ap.add_argument("--pi-dir", type=pathlib.Path, default=pathlib.Path.home() / ".pi/agent/sessions")
    ap.add_argument("--antigravity-dir", type=pathlib.Path, default=pathlib.Path.home() / ".gemini/antigravity/brain")
    args = ap.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.device):
        ap.error("--device may contain only letters, digits, _ and -")
    sources = [("codex", args.codex_dir, harvest.harvest_codex),
               ("piagent", args.pi_dir, harvest.harvest_piagent),
               ("antigravity", args.antigravity_dir, harvest.harvest_antigravity)]
    sources = [(name, path.expanduser().resolve(), fn) for name, path, fn in sources if path.expanduser().is_dir()]
    out_dir = args.out_dir.expanduser().resolve()
    paths = [path for _, path, _ in sources]
    outputs = [out_dir / f"{name}_{args.device}.ndjson.gz" for name, _, _ in sources]
    summary_path = out_dir / f"harvest_summary_{args.device}.json"
    for out in [*outputs, summary_path]:
        if out.is_symlink() or out.exists():
            raise FileExistsError(f"拒绝覆盖已有输出文件: {out}")
        if any(out == src or out.is_relative_to(src) for src in paths):
            raise ValueError("输出不得位于源目录内")
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {}
    for (name, path, fn), out in zip(sources, outputs):
        stats = {"files": 0, "zst_skipped_no_decoder": 0}
        start = time.perf_counter()
        stats["records"] = harvest.write_records(fn(path, args.device, stats=stats), out, paths)
        stats["elapsed_sec"] = round(time.perf_counter() - start, 3)
        summary[name] = stats
    with summary_path.open("x", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"HARVEST_OK summary={summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
