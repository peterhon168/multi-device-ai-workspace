#!/usr/bin/env python3
"""Create an isolated-index WIP snapshot without changing the ordinary index."""
import argparse, datetime, json, os, pathlib, re, socket, subprocess, tempfile, urllib.request


def git(repo, *args, env=None, input_bytes=None):
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        input=input_bytes,
        check=True,
        capture_output=True,
    )
    return res.stdout.decode("utf-8", errors="replace").strip()


def _is_sensitive_path(rel_path: str) -> bool:
    name = pathlib.PurePosixPath(rel_path).name.lower()
    if name in (".env.example", ".env.template"):
        return False
    return (
        name == ".env"
        or name.startswith(".env.")
        or name.endswith((".key", ".pem"))
        or "secret" in name
        or "credential" in name
    )


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".handoff-", suffix=".tmp")
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def push_wip_snapshot(repo, host, branch, note, remote="origin", push=False):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", host):
        raise ValueError("invalid host")
    ref = f"refs/wip/{host}/{branch}"
    git(repo, "check-ref-format", ref)
    with tempfile.TemporaryDirectory() as d:
        env = dict(os.environ, GIT_INDEX_FILE=str(pathlib.Path(d) / "index"))
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "read-tree", head, env=env)
        raw_list = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=repo,
            check=True,
            capture_output=True,
        ).stdout
        candidates = [
            p.decode("utf-8", errors="replace")
            for p in raw_list.split(b"\0")
            if p
        ]
        safe_paths = [p for p in candidates if not _is_sensitive_path(p)]
        if safe_paths:
            payload = b"\0".join(p.encode("utf-8") for p in safe_paths) + b"\0"
            git(repo, "update-index", "--add", "--remove", "-z", "--stdin", env=env, input_bytes=payload)
        for item in list(candidates):
            if _is_sensitive_path(item):
                git(repo, "rm", "--cached", "--ignore-unmatch", "--", item, env=env)
        tree = git(repo, "write-tree", env=env)
        previous = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            cwd=repo,
            capture_output=True,
            text=True,
        ).stdout.strip()
        parents = ["-p", head] + (["-p", previous] if previous and previous != head else [])
        commit = git(repo, "commit-tree", tree, *parents, "-m", "WIP: " + note)
        if push:
            git(repo, "push", remote, f"{commit}:{ref}")
        git(repo, "update-ref", ref, commit, previous or "0" * 40)
        return ref, commit


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", default=".")
    p.add_argument("--host", default=socket.gethostname().split(".")[0].lower())
    p.add_argument("--note", default="handoff")
    p.add_argument("--next", default="review WIP")
    p.add_argument("--remote", default="origin")
    p.add_argument("--push", action="store_true", help="显式确认后才推送到远端仓库")
    p.add_argument("--notify", action="store_true", help="显式确认后才向 DESK_WEBHOOK_URL 发送通知")
    a = p.parse_args()

    repo = pathlib.Path(a.repo).resolve()
    handoff = repo / "HANDOFF.md"
    if handoff.is_symlink():
        raise ValueError("symlink rejected")
    branch = git(repo, "symbolic-ref", "--short", "HEAD")
    git(repo, "rev-parse", "--verify", "HEAD")

    old_content = handoff.read_text(encoding="utf-8") if handoff.exists() else None
    new_block = (
        f"# Handoff\n\n"
        f"- Time: {datetime.datetime.now().isoformat(timespec='seconds')}\n"
        f"- Host: {a.host}\n"
        f"- Branch: {branch}\n"
        f"- Note: {a.note}\n"
        f"- Next: {a.next}\n"
    )
    if old_content and old_content.strip():
        new_block += f"\n---\n\n## Previous Handoff Snapshot\n\n{old_content.strip()}\n"

    try:
        _atomic_write_text(handoff, new_block)
        ref, commit = push_wip_snapshot(repo, a.host, branch, a.note, a.remote, a.push)
    except Exception:
        if old_content is None:
            if handoff.exists():
                handoff.unlink()
        else:
            _atomic_write_text(handoff, old_content)
        raise

    result = {"ref": ref, "commit": commit, "pushed": a.push, "notified": False}
    url = os.getenv("DESK_WEBHOOK_URL") if a.notify else None
    if url:
        req = urllib.request.Request(
            url,
            data=json.dumps(result).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            result["notified"] = True
            print("WEBHOOK_STATUS", response.status)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
