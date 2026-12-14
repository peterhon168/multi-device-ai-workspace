#!/usr/bin/env python3
"""compute-a 本地可重建中文 FTS5 搜索引擎 + 只读搜索 API（纯 Python 标准库）。

设计要点：
1. 单写入者 SQLite WAL + `msg_uid PRIMARY KEY` 严格幂等（重复导入两次新增必为 0）。
2. 中英文混合索引：除保留原文与英文 unicode61 词元外，自动对 CJK 连续汉字生成 bigram + unigram 词元列，
   确保任意中文短语（如“显存魔改”“软路由”“退出码”）支持中文词组检索。
3. 内置只读 HTTP API (`--serve --port 8765`)，仅暴露 `/health`、`/stats`、`/search`，绝无写端点。
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.server
import gzip
import ipaddress
import json
import pathlib
import re
import sqlite3
import socket
import sys
import time
import urllib.parse

CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]+")
ASCII_TOK_RE = re.compile(r"[A-Za-z0-9_./:-]{2,}")


def tokenize_mixed(text: str) -> str:
    """生成面向 FTS5 的中英文混合检索串（CJK 2-gram + ASCII/路径词元）。"""
    if not text:
        return ""
    tokens: list[str] = []
    for run in CJK_RUN_RE.findall(text):
        n = len(run)
        if n == 1:
            tokens.append(run)
        else:
            for i in range(n - 1):
                tokens.append(run[i : i + 2])
    for tok in ASCII_TOK_RE.findall(text.lower()):
        tokens.append(tok)
    # 限长避免单条极大消息拖慢索引
    return " ".join(tokens[:6000])


def build_fts_query(raw_query: str) -> str:
    """将用户自然语言查询转换为安全 FTS5 MATCH 表达式。"""
    q = raw_query.strip()
    if not q:
        return ""
    terms: list[str] = []
    for run in CJK_RUN_RE.findall(q):
        if len(run) == 1:
            terms.append(f'"{run}"')
        else:
            for i in range(len(run) - 1):
                terms.append(f'"{run[i : i + 2]}"')
    for tok in ASCII_TOK_RE.findall(q.lower()):
        safe = tok.replace('"', "")
        if safe:
            terms.append(f'"{safe}"')
    # 去重保序，最多取 12 个关键子项
    dedup = list(dict.fromkeys(terms))[:12]
    return " AND ".join(dedup)


def init_db(db_path: pathlib.Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            msg_uid TEXT PRIMARY KEY,
            conv_id TEXT NOT NULL,
            parent_id TEXT,
            title TEXT,
            channel TEXT NOT NULL,
            device TEXT NOT NULL,
            account_alias TEXT,
            project_id TEXT,
            model TEXT,
            role TEXT NOT NULL,
            ts TEXT,
            author_confidence TEXT,
            source_path TEXT,
            text TEXT NOT NULL,
            ingested_at TEXT NOT NULL
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages(channel);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conv_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts);")
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            msg_uid UNINDEXED,
            title_tok,
            body_tok,
            tokenize='unicode61'
        );
        """
    )
    conn.commit()
    return conn


def ingest_jsonl(conn: sqlite3.Connection, jsonl_path: pathlib.Path) -> dict:
    t0 = time.perf_counter()
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    total = 0
    inserted = 0
    skipped = 0
    invalid = 0
    cur = conn.cursor()
    opener = gzip.open if jsonl_path.name.endswith(".gz") else open
    with opener(jsonl_path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            total += 1
            try:
                rec = json.loads(line)
                if not isinstance(rec, dict) or not isinstance(rec.get("msg_uid"), str) or not rec["msg_uid"]:
                    raise ValueError("missing msg_uid")
                if any(not isinstance(rec.get(k, ""), str) for k in ("conv_id", "channel", "device", "role", "title", "text")):
                    raise ValueError("invalid required field")
                if any(rec.get(k) is not None and not isinstance(rec[k], str) for k in ("parent_id", "account_alias", "project_id", "model", "ts", "author_confidence", "source_path")):
                    raise ValueError("invalid optional field")
                uid = rec["msg_uid"]
            except (ValueError, TypeError):
                invalid += 1
                continue
            cur.execute(
                """
                INSERT OR IGNORE INTO messages
                (msg_uid, conv_id, parent_id, title, channel, device, account_alias,
                 project_id, model, role, ts, author_confidence, source_path, text, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    rec.get("conv_id", ""),
                    rec.get("parent_id"),
                    rec.get("title", ""),
                    rec.get("channel", ""),
                    rec.get("device", ""),
                    rec.get("account_alias", ""),
                    rec.get("project_id", ""),
                    rec.get("model", ""),
                    rec.get("role", ""),
                    rec.get("ts", ""),
                    rec.get("author_confidence", ""),
                    rec.get("source_path", ""),
                    rec.get("text", ""),
                    now,
                ),
            )
            if cur.rowcount == 1:
                inserted += 1
                cur.execute(
                    "INSERT INTO messages_fts (msg_uid, title_tok, body_tok) VALUES (?, ?, ?)",
                    (uid, tokenize_mixed(rec.get("title", "")), tokenize_mixed(rec.get("text", ""))),
                )
            else:
                skipped += 1
    conn.commit()
    elapsed = round(time.perf_counter() - t0, 3)
    return {"file": str(jsonl_path), "total": total, "inserted": inserted, "skipped_duplicate": skipped, "invalid": invalid, "elapsed_sec": elapsed}


def get_stats(conn: sqlite3.Connection) -> dict:
    total_msgs = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    total_convs = conn.execute("SELECT COUNT(DISTINCT conv_id) FROM messages").fetchone()[0]
    by_channel = [
        {"channel": r[0], "messages": r[1], "convs": r[2]}
        for r in conn.execute("SELECT channel, COUNT(*), COUNT(DISTINCT conv_id) FROM messages GROUP BY channel ORDER BY COUNT(*) DESC")
    ]
    by_device = [
        {"device": r[0], "messages": r[1]}
        for r in conn.execute("SELECT device, COUNT(*) FROM messages GROUP BY device ORDER BY COUNT(*) DESC")
    ]
    return {"total_messages": total_msgs, "total_conversations": total_convs, "by_channel": by_channel, "by_device": by_device}


def make_excerpt(text: str, raw_query: str, max_len: int = 256) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    if len(flat) <= max_len:
        return flat
    pos = -1
    for term in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_./:-]{2,}", raw_query):
        idx = flat.lower().find(term.lower())
        if idx >= 0:
            pos = idx
            break
    if pos < 0:
        return flat[:max_len] + "…"
    start = max(0, pos - 60)
    end = min(len(flat), start + max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return prefix + flat[start:end] + suffix


def search_chats(conn: sqlite3.Connection, q: str, channel: str = "", role: str = "", limit: int = 15) -> dict:
    t0 = time.perf_counter()
    fts_expr = build_fts_query(q)
    if not fts_expr:
        return {"query": q, "elapsed_ms": 0, "count": 0, "hits": []}
    limit = max(1, min(int(limit), 50))
    where = ["messages_fts MATCH ?"]
    params: list = [fts_expr]
    if channel:
        where.append("m.channel = ?")
        params.append(channel)
    if role:
        where.append("m.role = ?")
        params.append(role)
    params.append(limit)
    sql = f"""
        SELECT m.msg_uid, m.conv_id, m.parent_id, m.title, m.channel, m.device,
               m.account_alias, m.project_id, m.model, m.role, m.ts,
               m.author_confidence, m.source_path, m.text, bm25(messages_fts) AS rank
        FROM messages_fts
        JOIN messages m ON m.msg_uid = messages_fts.msg_uid
        WHERE {' AND '.join(where)}
        ORDER BY rank ASC
        LIMIT ?
    """
    hits = []
    for r in conn.execute(sql, params):
        hits.append({
            "msg_uid": r[0],
            "conv_id": r[1],
            "parent_id": r[2],
            "title": r[3],
            "channel": r[4],
            "device": r[5],
            "account_alias": r[6],
            "project_id": r[7],
            "model": r[8],
            "role": r[9],
            "ts": r[10],
            "author_confidence": r[11],
            "source_path": r[12],
            "excerpt": make_excerpt(r[13], q),
        })
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {"query": q, "fts_expr": fts_expr, "elapsed_ms": elapsed_ms, "count": len(hits), "hits": hits}


def serve_readonly_api(db_path: pathlib.Path, host: str, port: int, allow_clients: set) -> None:
    uri = db_path.resolve().as_uri() + "?mode=ro"

    class Handler(http.server.BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if ipaddress.ip_address(self.client_address[0]) not in allow_clients:
                return self._send_json(403, {"error": "forbidden_client"})
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/health":
                return self._send_json(200, {"ok": True, "service": "compute-a-chat-fts5-readonly"})
            conn = None
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=3.0)
                if parsed.path == "/stats":
                    res = get_stats(conn)
                    conn.close()
                    return self._send_json(200, res)
                if parsed.path == "/search":
                    q = (qs.get("q") or [""])[0]
                    ch = (qs.get("channel") or [""])[0]
                    role = (qs.get("role") or [""])[0]
                    lim = int((qs.get("limit") or ["15"])[0])
                    res = search_chats(conn, q, ch, role, lim)
                    conn.close()
                    return self._send_json(200, res)
                conn.close()
                return self._send_json(404, {"error": "not_found"})
            except Exception as exc:
                return self._send_json(500, {"error": "request_failed"})
            finally:
                if conn is not None:
                    conn.close()

    class Server(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ipaddress.ip_address(host).version == 6 else socket.AF_INET

    httpd = Server((host, port), Handler)
    print(f"compute-a_FTS5_READONLY_SERVING http://{host}:{port} db={db_path}", flush=True)
    httpd.serve_forever()


def main() -> int:
    ap = argparse.ArgumentParser(description="compute-a 本地可重建中文 FTS5 对话索引引擎")
    ap.add_argument("--db", required=True, help="SQLite 数据库路径")
    ap.add_argument("--ingest", nargs="*", help="导入一个或多个 NDJSON 文件")
    ap.add_argument("--stats", action="store_true", help="输出统计信息")
    ap.add_argument("--search", default="", help="测试中文/英文关键词搜索")
    ap.add_argument("--limit", type=int, default=8)
    ap.add_argument("--serve", action="store_true", help="启动只读 HTTP 搜索 API")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--allow-clients", default=None, help="逗号分隔的客户端 IP 白名单")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    db_path = pathlib.Path(args.db).expanduser().resolve()
    if args.serve:
        try:
            host = ipaddress.ip_address(args.host)
            clients = {ipaddress.ip_address(s.strip()) for s in (args.allow_clients if args.allow_clients is not None else "127.0.0.1,::1").split(",")}
            private = host.is_private and not host.is_unspecified
            if not (host.is_loopback or private or (str(host) == "0.0.0.0" and args.allow_clients is not None)):
                ap.error("--host 只允许回环、RFC1918 私网 IP，或显式白名单限定的 0.0.0.0")
        except ValueError:
            ap.error("--host 和 --allow-clients 必须为有效 IP 地址")
        if not db_path.exists():
            ap.error("只读服务要求现有数据库")
        serve_readonly_api(db_path, args.host, args.port, clients)
        return 0

    conn = init_db(db_path) if args.ingest or not db_path.exists() else sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
    if args.ingest:
        for p in args.ingest:
            res = ingest_jsonl(conn, pathlib.Path(p).expanduser().resolve())
            print(json.dumps(res, ensure_ascii=False))
    if args.stats:
        print(json.dumps(get_stats(conn), ensure_ascii=False, indent=2))
    if args.search:
        print(json.dumps(search_chats(conn, args.search, limit=args.limit), ensure_ascii=False, indent=2))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
