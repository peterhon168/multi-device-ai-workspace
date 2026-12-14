#!/usr/bin/env python3
"""通用全渠道只读增量对话采集器 (`chat_harvester.py`，纯 Python 标准库).

支持数据源：
- web-legacy : <USER_HOME>/exports (CLAUDE/*.md + Gemini/*.md)
- takeout    : Google Takeout MyActivity.json / MyActivity.html (Gemini Apps)
- codex      : ~/.codex/sessions & archived_sessions (*.jsonl)
- piagent    : ~/.pi/agent/sessions/**/*.jsonl (完整保留 id/parentId 分支树)
- antigravity: ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl (严禁碰活 .db/-wal/-shm)
- hermes-db  : 只读静态快照 state.db (必须在 compute-a 异机解析，严禁在 hub-node 跑全量解析)

输出：标准化 NDJSON，每行一条消息，带稳定幂等键 msg_uid、author_confidence（预留炼丹筛选）与原件可追溯路径。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import gzip
import io
import html
import json
import pathlib
import re
import socket
import sqlite3
import sys
import zipfile
from collections.abc import Iterator

MAX_MSG_CHARS = 32000

SECRET_RE = [
    re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+PRIVATE KEY-----"),
    re.compile(r"(?i)(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{30,})"),
    re.compile(r"(?i)authorization\s*[:=]\s*bearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)(?:api[_-]?key|secret|token|password|passwd|authorization|cookie)\s*[:=]\s*[\"']?[^\s\"',;]+"),
]


def clean_text(text: str) -> str:
    if not text:
        return ""
    # 剥离超长 base64 data URI
    text = re.sub(r"data:[a-zA-Z0-9/+.-]+;base64,[A-Za-z0-9+/=\r\n]{200,}", "[BINARY_ATTACHMENT_STRIPPED]", text)
    for pat in SECRET_RE:
        text = pat.sub("[SECRET_REDACTED]", text)
    if len(text) > MAX_MSG_CHARS:
        text = text[:MAX_MSG_CHARS] + "\n...[TRUNCATED_FOR_INDEX_SEE_RAW_FILE]"
    return text.strip()


def stable_uid(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update((p or "").encode("utf-8", errors="replace"))
        h.update(b"\x1f")
    return h.hexdigest()[:32]


def parse_claude_md(path: pathlib.Path, device: str) -> list[dict]:
    txt = path.read_text(encoding="utf-8", errors="replace")
    m_title = re.match(r"^#\s+(.+)$", txt, flags=re.M)
    title = m_title.group(1).strip() if m_title else path.stem
    m_link = re.search(r"https://claude\.ai/chat/([0-9a-f-]+)", txt)
    conv_id = f"claude:{m_link.group(1)}" if m_link else f"claude:{stable_uid(path.name)[:16]}"
    parts = re.split(r"(?m)^##\s+(Prompt|Response):\s*$", txt)
    out = []
    turn = 0
    for i in range(1, len(parts) - 1, 2):
        kind = parts[i].strip().lower()
        body = parts[i + 1].strip()
        lines = body.splitlines()
        ts = ""
        if lines and re.match(r"^\d{4}/\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}:\d{2}", lines[0].strip()):
            ts = lines[0].strip()
            body = "\n".join(lines[1:]).strip()
        body = clean_text(body)
        if not body:
            continue
        role = "user" if kind == "prompt" else "assistant"
        turn += 1
        out.append({
            "msg_uid": stable_uid("web_claude", conv_id, str(turn), role, hashlib.sha256(body.encode()).hexdigest()[:16]),
            "conv_id": conv_id,
            "parent_id": None,
            "title": title[:200],
            "channel": "web-claude",
            "device": device,
            "account_alias": "CLAUDE_01",
            "project_id": "",
            "model": "claude-web",
            "role": role,
            "ts": ts,
            "author_confidence": "A1" if role == "user" else "A2",
            "source_path": str(path),
            "text": body,
        })
    return out


def parse_gemini_md(path: pathlib.Path, device: str) -> list[dict]:
    txt = path.read_text(encoding="utf-8", errors="replace")
    title = path.stem.strip("_ ")
    m_link = re.search(r"https://gemini\.google\.com/app/([A-Za-z0-9_-]+)", txt)
    conv_id = f"gemini:{m_link.group(1)}" if m_link else f"gemini:{stable_uid(path.name)[:16]}"
    parts = re.split(r"(?m)^#\s+(you asked|gemini response)\s*$", txt, flags=re.I)
    out = []
    turn = 0
    for i in range(1, len(parts) - 1, 2):
        kind = parts[i].strip().lower()
        body = parts[i + 1].strip()
        body = re.sub(r"\n---\s*$", "", body).strip()
        ts = ""
        m_ts = re.match(r"^message time:\s*([0-9:/ -]+)\s*", body, flags=re.I)
        if m_ts:
            ts = m_ts.group(1).strip()
            body = body[m_ts.end():].strip()
        body = clean_text(body)
        if not body:
            continue
        role = "user" if "asked" in kind else "assistant"
        turn += 1
        out.append({
            "msg_uid": stable_uid("web_gemini", conv_id, str(turn), role, hashlib.sha256(body.encode()).hexdigest()[:16]),
            "conv_id": conv_id,
            "parent_id": None,
            "title": title[:200],
            "channel": "web-gemini",
            "device": device,
            "account_alias": "G_LEGACY",
            "project_id": "",
            "model": "gemini-web",
            "role": role,
            "ts": ts,
            "author_confidence": "A1" if role == "user" else "A2",
            "source_path": str(path),
            "text": body,
        })
    return out


def harvest_web_legacy(root: pathlib.Path, device: str, limit: int = 0) -> Iterator[dict]:
    files = sorted(root.rglob("*.md"))
    if limit > 0:
        files = files[:limit]
    for p in files:
        p_upper = str(p).upper()
        if "CLAUDE" in p_upper:
            yield from parse_claude_md(p, device)
        else:
            yield from parse_gemini_md(p, device)


def harvest_takeout(zip_or_dir: pathlib.Path, device: str, account_alias: str) -> Iterator[dict]:
    """解析 Google Takeout (My Activity -> Gemini Apps) JSON/HTML。"""

    def parse_json_bytes(raw: bytes, src_label: str):
        try:
            items = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:
            raise ValueError(f"无效的 Takeout JSON 文件: {src_label}") from exc
        if not isinstance(items, list):
            raise ValueError(f"Takeout JSON 顶层必须是数组: {src_label}")
        for idx, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            title = str(it.get("title", ""))
            ts = str(it.get("time", ""))
            prompt = re.sub(r"^Prompted\s+", "", title).strip()
            safe_html = ""
            for s in it.get("safeHtmlItem") or []:
                if isinstance(s, dict) and s.get("html"):
                    safe_html += "\n" + re.sub(r"<[^>]+>", " ", html.unescape(s["html"]))
            conv_id = f"takeout:{account_alias}:{ts[:10]}:{idx}"
            if prompt:
                p_clean = clean_text(prompt)
                yield {
                    "msg_uid": stable_uid("takeout", account_alias, ts, "user", hashlib.sha256(p_clean.encode()).hexdigest()[:16]),
                    "conv_id": conv_id, "parent_id": None, "title": p_clean[:80],
                    "channel": "web-gemini-takeout", "device": device, "account_alias": account_alias,
                    "project_id": "", "model": "gemini-web", "role": "user", "ts": ts,
                    "author_confidence": "A1", "source_path": src_label, "text": p_clean,
                }
            if safe_html.strip():
                r_clean = clean_text(safe_html)
                yield {
                    "msg_uid": stable_uid("takeout", account_alias, ts, "assistant", hashlib.sha256(r_clean.encode()).hexdigest()[:16]),
                    "conv_id": conv_id, "parent_id": None, "title": prompt[:80],
                    "channel": "web-gemini-takeout", "device": device, "account_alias": account_alias,
                    "project_id": "", "model": "gemini-web", "role": "assistant", "ts": ts,
                    "author_confidence": "A2", "source_path": src_label, "text": r_clean,
                }

    def parse_html_bytes(raw: bytes, src_label: str):
        text_html = raw.decode("utf-8", errors="replace")
        blocks = re.findall(
            r'<div[^>]*class="[^"]*content-cell[^"]*"[^>]*>([\s\S]*?)</div>',
            text_html,
            flags=re.I,
        )
        if not blocks:
            blocks = [text_html]
        for idx, blk in enumerate(blocks):
            plain = html.unescape(re.sub(r"<[^>]+>", "\n", blk))
            lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
            if not lines:
                continue
            joined = clean_text("\n".join(lines))
            if not joined:
                continue
            ts_m = re.search(r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\w+\s+\d{1,2},\s+\d{4})", joined)
            ts = ts_m.group(1) if ts_m else ""
            conv_id = f"takeout-html:{account_alias}:{idx}"
            yield {
                "msg_uid": stable_uid("takeout-html", account_alias, str(idx), hashlib.sha256(joined.encode()).hexdigest()[:16]),
                "conv_id": conv_id, "parent_id": None, "title": lines[0][:80],
                "channel": "web-gemini-takeout-html", "device": device, "account_alias": account_alias,
                "project_id": "", "model": "gemini-web", "role": "user", "ts": ts,
                "author_confidence": "A1", "source_path": src_label, "text": joined,
            }

    if not zip_or_dir.exists():
        raise FileNotFoundError(f"未找到 Takeout 源路径: {zip_or_dir}")

    matched_sources = 0
    if zip_or_dir.is_file():
        suf = zip_or_dir.suffix.lower()
        if suf == ".zip":
            with zipfile.ZipFile(zip_or_dir) as zf:
                for name in zf.namelist():
                    low = name.lower()
                    if low.endswith(".json") and ("gemini" in low or "myactivity" in low):
                        matched_sources += 1
                        yield from parse_json_bytes(zf.read(name), f"{zip_or_dir}!{name}")
                    elif low.endswith((".html", ".htm")) and ("gemini" in low or "myactivity" in low):
                        matched_sources += 1
                        yield from parse_html_bytes(zf.read(name), f"{zip_or_dir}!{name}")
        elif suf == ".json":
            matched_sources += 1
            yield from parse_json_bytes(zip_or_dir.read_bytes(), str(zip_or_dir))
        elif suf in (".html", ".htm"):
            matched_sources += 1
            yield from parse_html_bytes(zip_or_dir.read_bytes(), str(zip_or_dir))
        else:
            raise ValueError(f"不支持的 Takeout 文件格式: {zip_or_dir.suffix}")
    elif zip_or_dir.is_dir():
        for fp in sorted(zip_or_dir.rglob("*")):
            if not fp.is_file():
                continue
            low = str(fp).lower()
            if "gemini" in low or "myactivity" in fp.name.lower():
                if fp.suffix.lower() == ".json":
                    matched_sources += 1
                    yield from parse_json_bytes(fp.read_bytes(), str(fp))
                elif fp.suffix.lower() in (".html", ".htm"):
                    matched_sources += 1
                    yield from parse_html_bytes(fp.read_bytes(), str(fp))
    if matched_sources == 0:
        raise ValueError(f"未在 Takeout 路径中发现可解析的 Gemini/MyActivity JSON 或 HTML 文件: {zip_or_dir}")


def extract_content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for item in content:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("output_text") or item.get("input_text") or ""
                if isinstance(t, str) and t:
                    chunks.append(t)
        return "\n".join(chunks)
    return ""


class ZstdDecoderUnavailable(Exception):
    pass


def iter_jsonl_lines(path: pathlib.Path) -> Iterator[str]:
    """Read one JSONL stream without buffering a compressed session in memory."""
    if not path.name.endswith(".zst"):
        with path.open("r", encoding="utf-8", errors="replace") as f:
            yield from f
        return
    try:
        from compression import zstd
    except ImportError:
        zstd = None
    if zstd is not None:
        with zstd.open(path, "rt", encoding="utf-8", errors="replace") as f:
            yield from f
        return
    raise ZstdDecoderUnavailable("no standard-library zstd decoder available")


def write_records(recs: Iterator[dict], out: pathlib.Path, sources: list[pathlib.Path], out_gz: bool = False) -> int:
    """Create a new output only outside every source; redact every string field."""
    out = out.expanduser().absolute()
    if out.is_symlink() or out.exists():
        raise FileExistsError("拒绝覆盖已有输出文件")
    resolved = out.resolve()
    for src in sources:
        src = src.expanduser().resolve()
        if resolved == src or (src.is_dir() and resolved.is_relative_to(src)):
            raise ValueError("输出不得位于源目录内")
    out.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    # Exclusive creation also protects against output appearing after the check.
    with out.open("xb") as raw:
        if out_gz or out.name.endswith(".ndjson.gz"):
            stream = gzip.GzipFile(fileobj=raw, mode="wb")
        else:
            stream = raw
        with io.TextIOWrapper(stream, encoding="utf-8", newline="\n") as f:
            for record in recs:
                record = {k: clean_text(v) if isinstance(v, str) else v for k, v in record.items()}
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                count += 1
    return count


def harvest_codex(codex_root: pathlib.Path, device: str, max_files: int = 0, stats: dict | None = None) -> Iterator[dict]:
    files = [p for p in codex_root.rglob("*") if p.is_file() and (p.name.endswith(".jsonl") or p.name.endswith(".jsonl.zst"))]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if max_files > 0:
        files = files[:max_files]

    warned_no_decoder = False
    for p in files:
        if stats is not None:
            stats["files"] += 1
        conv_id = p.name.removesuffix(".zst").removesuffix(".jsonl")
        model = "codex"
        cwd = ""
        title = conv_id
        try:
            for line_no, line in enumerate(iter_jsonl_lines(p), 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                typ = obj.get("type")
                payload = obj.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                if typ == "session_meta":
                    conv_id = str(payload.get("session_id") or conv_id)
                    cwd = str(payload.get("cwd") or cwd)
                elif typ == "world_state":
                    ag = (payload.get("state") or {}).get("agents_md") or {}
                    if ag.get("directory") and not cwd:
                        cwd = str(ag["directory"])
                elif typ == "response_item" and payload.get("type") == "message":
                    role = str(payload.get("role") or "")
                    if role not in ("user", "assistant"):
                        continue
                    text = clean_text(extract_content_text(payload.get("content")))
                    if not text or text.lstrip().startswith(("# AGENTS.md instructions", "<environment_context>", "<INSTRUCTIONS>")):
                        continue
                    if role == "user" and title == p.name.removesuffix(".zst").removesuffix(".jsonl"):
                        title = text.splitlines()[0][:100]
                    native_id = str(payload.get("id") or "")
                    fallback_id = f"line:{line_no}:{hashlib.sha256(text.encode()).hexdigest()[:12]}"
                    uid = stable_uid("codex", conv_id, native_id or fallback_id, role)
                    yield {
                        "msg_uid": uid,
                        "conv_id": f"codex:{conv_id}",
                        "parent_id": None,
                        "title": title,
                        "channel": "codex",
                        "device": device,
                        "account_alias": "LOCAL",
                        "project_id": pathlib.Path(cwd).name if cwd else "",
                        "model": model,
                        "role": role,
                        "ts": str(obj.get("timestamp") or ""),
                        "author_confidence": "A1" if role == "user" else "A2",
                        "source_path": str(p),
                        "text": text,
                    }
        except ZstdDecoderUnavailable:
            if stats is not None:
                stats["zst_skipped_no_decoder"] += 1
            if not warned_no_decoder:
                print("WARNING: skipping .zst files: no standard-library zstd decoder available", file=sys.stderr)
                warned_no_decoder = True
        except (OSError, TypeError, ValueError, AttributeError) as exc:
            raise RuntimeError(f"采集文件失败: {p}") from exc


def harvest_piagent(pi_sessions_root: pathlib.Path, device: str, max_files: int = 0, stats: dict | None = None) -> Iterator[dict]:
    files = sorted(pi_sessions_root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if max_files > 0:
        files = files[:max_files]
    for p in files:
        if stats is not None:
            stats["files"] += 1
        conv_id = p.stem
        cwd = ""
        model = "piagent"
        title = p.parent.name
        try:
            with p.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    typ = obj.get("type")
                    if typ == "session":
                        conv_id = str(obj.get("id") or conv_id)
                        cwd = str(obj.get("cwd") or cwd)
                    elif typ == "model_change":
                        model = str(obj.get("modelId") or model)
                    elif typ == "message":
                        msg = obj.get("message") or {}
                        if not isinstance(msg, dict):
                            continue
                        role = str(msg.get("role") or "")
                        if role not in ("user", "assistant"):
                            continue
                        text = clean_text(extract_content_text(msg.get("content")))
                        if not text:
                            continue
                        nid = str(obj.get("id") or "")
                        pid = obj.get("parentId")
                        yield {
                            "msg_uid": stable_uid("piagent", conv_id, nid or hashlib.sha256(text.encode()).hexdigest()[:16]),
                            "conv_id": f"pi:{conv_id}",
                            "parent_id": f"pi:{conv_id}:{pid}" if pid else None,
                            "title": title[:120],
                            "channel": "piagent",
                            "device": device,
                            "account_alias": "LOCAL",
                            "project_id": pathlib.Path(cwd).name if cwd else p.parent.name,
                            "model": model,
                            "role": role,
                            "ts": str(obj.get("timestamp") or ""),
                            "author_confidence": "A1" if role == "user" else "A2",
                            "source_path": str(p),
                            "text": text,
                        }
        except (OSError, TypeError, ValueError, AttributeError) as exc:
            raise RuntimeError(f"采集文件失败: {p}") from exc


def harvest_antigravity(brain_root: pathlib.Path, device: str, max_files: int = 0, stats: dict | None = None) -> Iterator[dict]:
    """只读读取 transcript.jsonl，绝对不碰活 SQLite .db/-wal/-shm。"""
    files = sorted(brain_root.glob("*/.system_generated/logs/transcript.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if max_files > 0:
        files = files[:max_files]
    for p in files:
        if stats is not None:
            stats["files"] += 1
        conv_id = p.parents[2].name
        title = conv_id[:12]
        try:
            with p.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    typ = obj.get("type")
                    if typ == "USER_INPUT":
                        raw = str(obj.get("content") or "")
                        m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", raw)
                        text = clean_text(m.group(1) if m else raw)
                        if not text:
                            continue
                        if title == conv_id[:12]:
                            title = text.splitlines()[0][:100]
                        role = "user"
                        model = "user"
                    elif typ == "PLANNER_RESPONSE":
                        text = clean_text(str(obj.get("content") or obj.get("response") or ""))
                        if not text:
                            continue
                        role = "assistant"
                        model = str(obj.get("model") or "antigravity")
                    else:
                        continue
                    step_idx = str(obj.get("step_index", ""))
                    yield {
                        "msg_uid": stable_uid("antigravity", conv_id, step_idx, role),
                        "conv_id": f"agy:{conv_id}",
                        "parent_id": None,
                        "title": title,
                        "channel": "antigravity",
                        "device": device,
                        "account_alias": "LOCAL",
                        "project_id": "",
                        "model": model,
                        "role": role,
                        "ts": str(obj.get("created_at") or ""),
                        "author_confidence": "A1" if role == "user" else "A2",
                        "source_path": str(p),
                        "text": text,
                    }
        except (OSError, TypeError, ValueError, AttributeError) as exc:
            raise RuntimeError(f"采集文件失败: {p}") from exc


def harvest_hermes_sqlite(db_path: pathlib.Path, device: str, limit: int = 0) -> Iterator[dict]:
    """在 compute-a 上只读解析静态快照 state.db（严禁对 hub-node 活库跑全量）。"""
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    cur = conn.cursor()
    sql = """
      SELECT m.id, m.session_id, m.role, m.content, m.timestamp, m.message_uid,
             s.title, s.model, s.profile_name, s.cwd, s.source
      FROM messages m
      LEFT JOIN sessions s ON m.session_id = s.id
      WHERE m.role IN ('user', 'assistant') AND m.content IS NOT NULL AND length(trim(m.content)) > 0
      ORDER BY m.timestamp DESC
    """
    if limit > 0:
        sql += f" LIMIT {int(limit)}"
    for row in cur.execute(sql):
        mid, sid, role, content, ts_num, muid, title, model, prof, cwd, src = row
        text = clean_text(str(content or ""))
        if not text:
            continue
        ts_iso = ""
        if isinstance(ts_num, (int, float)) and ts_num > 0:
            ts_iso = dt.datetime.fromtimestamp(ts_num, tz=dt.timezone.utc).isoformat(timespec="seconds")
        yield {
            "msg_uid": stable_uid("hermes", str(prof or "default"), str(sid), str(muid or mid)),
            "conv_id": f"hermes:{prof or 'default'}:{sid}",
            "parent_id": None,
            "title": str(title or src or sid)[:192],
            "channel": f"hermes-{prof or 'default'}",
            "device": device,
            "account_alias": str(prof or "default"),
            "project_id": pathlib.Path(cwd).name if cwd else "",
            "model": str(model or "hermes"),
            "role": role,
            "ts": ts_iso,
            "author_confidence": "A1" if role == "user" else "A2",
            "source_path": f"{db_path}#session={sid}&msg={mid}",
            "text": text,
        }
    conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="全渠道对话只读增量采集器")
    ap.add_argument("--source", required=True, choices=["web-legacy", "takeout", "codex", "piagent", "antigravity", "hermes-db"])
    ap.add_argument("--path", required=True, help="源目录或文件路径")
    ap.add_argument("--out", required=True, help="输出 NDJSON 路径")
    ap.add_argument("--out-gz", action="store_true", help="以 gzip 压缩流输出 (.ndjson.gz)")
    ap.add_argument("--device", default=socket.gethostname().split(".")[0].lower(), help="来源设备标识")
    ap.add_argument("--account-alias", default="WEB_ACC_01", help="Takeout 匿名账号代号")
    ap.add_argument("--limit", type=int, default=0, help="限制扫描文件数或消息数（0=全量）")
    args = ap.parse_args()

    src = pathlib.Path(args.path).expanduser().resolve()
    stats = {"files": 0, "zst_skipped_no_decoder": 0}
    if args.source == "web-legacy":
        recs = harvest_web_legacy(src, args.device, args.limit)
    elif args.source == "takeout":
        recs = harvest_takeout(src, args.device, args.account_alias)
    elif args.source == "codex":
        recs = harvest_codex(src, args.device, args.limit, stats)
    elif args.source == "piagent":
        recs = harvest_piagent(src, args.device, args.limit)
    elif args.source == "antigravity":
        recs = harvest_antigravity(src, args.device, args.limit)
    elif args.source == "hermes-db":
        recs = harvest_hermes_sqlite(src, args.device, args.limit)
    else:
        return 2

    out = pathlib.Path(args.out).expanduser().absolute()
    count = write_records(recs, out, [src], args.out_gz)
    print(f"HARVEST_OK source={args.source} records={count} zst_skipped_no_decoder={stats['zst_skipped_no_decoder']} out={out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
