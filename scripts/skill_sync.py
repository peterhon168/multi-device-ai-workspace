#!/usr/bin/env python3
"""Workspace Skills 单源锁定、只读差异预演、受控投放与单端回滚工具（纯标准库）。

安全机制：
1. 生成锁文件时计算整个技能目录每个文件的相对路径 + SHA-256，拒绝指向目录外的符号链接。
2. 投放前必查目标目录：若本地存在未在锁文件历史记录中的自定义改动，强制阻断覆盖（除非显式 --force）。
3. 覆盖前自动将旧版备份至 <target>/.skill-sync-backups/<timestamp>/<skill>/，支持 --rollback 一键回退。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import sys

TARGET_MAP = {
    "codex": "~/.codex/skills",
    "agents": "~/.agents/skills",
    "claude": "~/.claude/skills",
    "pi": "~/.pi/agent/skills",
    "gemini": "~/.gemini/config/skills",
}


def dir_manifest(skill_dir: pathlib.Path) -> tuple[str, dict[str, str]]:
    """计算技能目录逐文件哈希与整目录聚合哈希，拒绝目录外符号链接。"""
    files: dict[str, str] = {}
    if skill_dir.is_symlink() or not skill_dir.is_dir():
        raise RuntimeError(f"安全阻断: 非普通技能目录 {skill_dir}")
    for p in sorted(skill_dir.rglob("*")):
        if p.name == ".DS_Store" or "__pycache__" in p.parts:
            continue
        if p.is_symlink() or getattr(p, "is_junction", lambda: False)():
            raise RuntimeError(f"安全阻断: 技能目录中不允许链接 {p}")
        if p.is_file():
            rel = p.relative_to(skill_dir).as_posix()
            # 规范换行以实现 Windows/Linux 跨平台一致哈希（仅文本）
            raw = p.read_bytes()
            if p.suffix.lower() in {".md", ".py", ".sh", ".json", ".yaml", ".yml", ".txt"}:
                raw = raw.replace(b"\r\n", b"\n")
            files[rel] = hashlib.sha256(raw).hexdigest()
    ordered_files = dict(sorted(files.items()))
    h = hashlib.sha256()
    for rel, digest in ordered_files.items():
        h.update(f"{rel}:{digest}\n".encode("utf-8"))
    return h.hexdigest(), ordered_files


def cmd_lock(root: pathlib.Path) -> int:
    skills_dir = root / "skills"
    lock_file = root / "skills.lock.json"
    if lock_file.is_symlink() or (lock_file.exists() and lock_file.stat().st_nlink > 1):
        raise RuntimeError("安全阻断: 锁文件是符号链接")
    if not skills_dir.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("安全阻断: skills 目录超出仓库")
    entries = {}
    for sd in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", sd.name):
            raise RuntimeError(f"非法技能名: {sd.name}")
        if not (sd / "SKILL.md").exists():
            continue
        tree_sha, files = dir_manifest(sd)
        entries[sd.name] = {
            "id": sd.name,
            "version": "1.0.0",
            "tree_sha256": tree_sha,
            "file_count": len(files),
            "files": files,
            "platforms": ["windows", "macos", "linux", "chromeos"],
        }
    payload = {
        "schema_version": 1,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "skills": entries,
    }
    lock_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"LOCK_UPDATED {lock_file} skills={len(entries)}")
    for sid, info in entries.items():
        print(f"  - {sid}: files={info['file_count']} sha256={info['tree_sha256'][:12]}")
    return 0


def resolve_target(target_arg: str) -> pathlib.Path:
    if target_arg in TARGET_MAP:
        return pathlib.Path(TARGET_MAP[target_arg]).expanduser()
    return pathlib.Path(target_arg).expanduser()


def cmd_sync(root: pathlib.Path, target_arg: str, dry_run: bool, force: bool, only_skills: list[str] | None) -> int:
    lock_file = root / "skills.lock.json"
    if not lock_file.exists():
        print("ERROR: 缺少 skills.lock.json，请先运行 --update-lock", file=sys.stderr)
        return 2
    lock_data = json.loads(lock_file.read_text(encoding="utf-8"))
    target_root = resolve_target(target_arg)
    state_file = target_root / ".skill-sync-state.json"
    if state_file.is_symlink() or (state_file.exists() and state_file.stat().st_nlink > 1):
        raise RuntimeError("安全阻断: 状态文件是符号链接")
    prev_state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}

    skills = lock_data.get("skills", {})
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", sid) for sid in skills):
        raise RuntimeError("锁文件包含非法技能名")
    selected = [s for s in skills if not only_skills or s in only_skills]
    plan = []
    blocked = []

    for sid in selected:
        src_dir = root / "skills" / sid
        src_sha, _ = dir_manifest(src_dir)
        expected_sha = skills[sid]["tree_sha256"]
        if src_sha != expected_sha:
            print(f"ERROR: 源目录 `{sid}` 与 skills.lock.json 不一致，请先重新锁定！", file=sys.stderr)
            return 2

        dst_dir = target_root / sid
        if dst_dir.is_symlink() or getattr(dst_dir, "is_junction", lambda: False)():
            raise RuntimeError(f"安全阻断: 目标是链接 {dst_dir}")
        if not dst_dir.exists():
            plan.append((sid, "INSTALL_NEW", None, src_sha))
            continue

        dst_sha, _ = dir_manifest(dst_dir)
        if dst_sha == src_sha:
            plan.append((sid, "UP_TO_DATE", dst_sha, src_sha))
            continue

        last_installed = prev_state.get(sid, {}).get("tree_sha256")
        if last_installed is None or dst_sha != last_installed:
            if not force:
                blocked.append((sid, dst_sha, src_sha))
                plan.append((sid, "BLOCKED_LOCAL_MODIFIED", dst_sha, src_sha))
                continue
        plan.append((sid, "UPDATE", dst_sha, src_sha))

    print(f"TARGET: {target_root} (mode={'DRY_RUN' if dry_run else 'APPLY'})")
    for sid, action, old_sha, new_sha in plan:
        o = old_sha[:12] if old_sha else "-"
        print(f"  [{action:22s}] {sid:26s} local={o} -> lock={new_sha[:12]}")

    if blocked and not dry_run:
        print(f"ABORT: 发现 {len(blocked)} 个技能存在未登记本地修改，已安全阻断自动覆盖（先人工核对差异或改用 --force）。", file=sys.stderr)
        return 4

    if dry_run:
        return 0

    target_root.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_base = target_root / ".skill-sync-backups" / ts
    if (target_root / ".skill-sync-backups").is_symlink() or backup_base.is_symlink():
        raise RuntimeError("安全阻断: 备份路径是符号链接")
    changed = 0
    for sid, action, _, new_sha in plan:
        if action not in ("INSTALL_NEW", "UPDATE"):
            continue
        dst_dir = target_root / sid
        src_dir = root / "skills" / sid
        if dst_dir.exists():
            backup_base.mkdir(parents=True, exist_ok=True)
            shutil.copytree(dst_dir, backup_base / sid)
            shutil.rmtree(dst_dir)
        shutil.copytree(src_dir, dst_dir)
        prev_state[sid] = {
            "tree_sha256": new_sha,
            "installed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "backup_ts": ts if action == "UPDATE" else None,
        }
        changed += 1

    state_file.write_text(json.dumps(prev_state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"SYNC_COMPLETE changed={changed} backup_dir={backup_base if backup_base.exists() else 'none'}")
    return 0


def cmd_rollback(target_arg: str) -> int:
    target_root = resolve_target(target_arg)
    broot = target_root / ".skill-sync-backups"
    if not broot.exists():
        print("NO_BACKUPS_FOUND")
        return 1
    snaps = sorted([p for p in broot.iterdir() if p.is_dir()], reverse=True)
    if not snaps:
        print("NO_BACKUPS_FOUND")
        return 1
    latest = snaps[0]
    if broot.is_symlink() or latest.is_symlink():
        raise RuntimeError("安全阻断: 备份目录是符号链接")
    state_file = target_root / ".skill-sync-state.json"
    if state_file.is_symlink() or (state_file.exists() and state_file.stat().st_nlink > 1):
        raise RuntimeError("安全阻断: 状态文件是符号链接")
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    for sd in latest.iterdir():
        if sd.is_symlink() or not sd.is_dir():
            raise RuntimeError(f"安全阻断: 非普通备份目录 {sd}")
        dst = target_root / sd.name
        if dst.exists() and dir_manifest(dst)[0] != state.get(sd.name, {}).get("tree_sha256"):
            raise RuntimeError(f"安全阻断: 回滚目标有未登记改动 {dst}")
        dir_manifest(sd)
    restored = []
    for sd in sorted(p for p in latest.iterdir() if p.is_dir()):
        dst = target_root / sd.name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(sd, dst)
        state[sd.name] = {"tree_sha256": dir_manifest(dst)[0], "backup_ts": None}
        restored.append(sd.name)
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"ROLLBACK_COMPLETE from={latest.name} restored={restored}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Workspace Skills 单源锁定与受控同步工具")
    ap.add_argument("--update-lock", action="store_true", help="重新扫描 skills/ 生成 skills.lock.json")
    ap.add_argument("--dry-run", action="store_true", help="只读预演差异，不写目标目录")
    ap.add_argument("--install", action="store_true", help="执行受控投放（有本地未登记修改时阻断）")
    ap.add_argument("--rollback", action="store_true", help="回滚目标端最近一次覆盖前的技能快照")
    ap.add_argument("--target", default="codex", help="目标入口别名 (codex|agents|claude|pi|gemini) 或自定义目录")
    ap.add_argument("--skills", nargs="*", help="仅操作指定技能名")
    ap.add_argument("--force", action="store_true", help="显式确认覆盖未登记本地修改（仍会先备份）")
    args = ap.parse_args()

    root = pathlib.Path(__file__).resolve().parent.parent
    if args.update_lock:
        return cmd_lock(root)
    if args.rollback:
        return cmd_rollback(args.target)
    if args.dry_run or args.install:
        return cmd_sync(root, args.target, dry_run=not args.install or args.dry_run, force=args.force, only_skills=args.skills)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
