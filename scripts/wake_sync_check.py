#!/usr/bin/env python3
"""唤醒后只读跨端同步巡检：验 NAS 可达性、核对各仓库与远端代次，有冲突仅亮黄灯绝不自动覆盖。"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys


def git_out(repo: pathlib.Path, args: list[str]) -> tuple[int, str]:
    p = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace", env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return p.returncode, p.stdout.strip()


def inspect_repo(repo: pathlib.Path) -> dict:
    rc_b, branch = git_out(repo, ["symbolic-ref", "--short", "HEAD"])
    branch = branch if rc_b == 0 else "detached"
    _, head = git_out(repo, ["rev-parse", "--short", "HEAD"])
    _, dirty = git_out(repo, ["status", "--porcelain"])
    _, remote = git_out(repo, ["remote", "get-url", "origin"])
    status = "LOCAL_UNCOMMITTED_CHANGES" if dirty else "CLEAN_LOCAL_ONLY"
    ahead = behind = 0
    if remote:
        rc_f, remote_head = git_out(repo, ["ls-remote", "--heads", "origin", f"refs/heads/{branch}"])
        if rc_f != 0:
            status = "REMOTE_UNREACHABLE"
        else:
            remote_sha = remote_head.split()[0] if remote_head else ""
            rc_c, counts = git_out(repo, ["rev-list", "--left-right", "--count", f"HEAD...{remote_sha}"]) if remote_sha else (1, "")
            if rc_c != 0:
                status = "REMOTE_COMPARISON_UNAVAILABLE"
                return {"repo": repo.name, "path": str(repo), "branch": branch, "head": head,
                        "dirty_files": len(dirty.splitlines()) if dirty else 0,
                        "ahead": None, "behind": None, "status": status}
            if rc_c == 0 and "\t" in counts:
                a_s, b_s = counts.split("\t", 1)
                ahead, behind = int(a_s), int(b_s)
            if ahead > 0 and behind > 0:
                status = "YELLOW_DIVERGED_MANUAL_REVIEW"
            elif behind > 0 and dirty:
                status = "YELLOW_BEHIND_AND_DIRTY"
            elif behind > 0:
                status = "READY_FAST_FORWARD_PULL"
            elif ahead > 0:
                status = "AHEAD_NEEDS_PUSH"
            elif dirty:
                status = "LOCAL_UNCOMMITTED_CHANGES"
            else:
                status = "GREEN_IN_SYNC"
    return {
        "repo": repo.name,
        "path": str(repo),
        "branch": branch,
        "head": head,
        "dirty_files": len(dirty.splitlines()) if dirty else 0,
        "ahead": ahead,
        "behind": behind,
        "status": status,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="唤醒后只读同步状态检查（绝不自动覆盖）")
    ap.add_argument("--workspace", required=True, help="包含项目仓库的根目录")
    args = ap.parse_args()

    ws = pathlib.Path(args.workspace).expanduser().resolve()
    if not ws.exists():
        print(f"ERROR: 目录不存在: {ws}", file=sys.stderr)
        return 2

    repos = [ws] if (ws / ".git").exists() else sorted(p for p in ws.iterdir() if p.is_dir() and (p / ".git").exists())
    results = [inspect_repo(r) for r in repos]
    print(json.dumps({"workspace": str(ws), "repo_count": len(results), "repos": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
