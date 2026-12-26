"""Read-only probe of Codex local storage for AgentTransfer source capability research.

Run: python research/probes/probe_codex.py
Reads session_index.jsonl, one rollout .jsonl.zst head, and sqlite schemas.
Only metadata and short previews are printed.
"""
import json
import os
import sqlite3
from pathlib import Path

import zstandard as zstd

CODEX = Path(os.environ["USERPROFILE"]) / ".codex"


def dump_tables(con, label):
    print(f"\n== {label} ==")
    tables = [r[0] for r in con.execute(
        "select name from sqlite_master where type='table' order by name")]
    print("tables:", tables)
    for t in tables:
        cols = [(r[1], r[2]) for r in con.execute(f"pragma table_info('{t}')")]
        try:
            n = con.execute(f"select count(*) from '{t}'").fetchone()[0]
        except Exception:
            n = "?"
        print(f"- {t} rows={n} cols={cols}")


def head_rollout(path, limit=12):
    raw = path.read_bytes()
    if path.suffix == ".zst":
        data = zstd.ZstdDecompressor().decompressobj().decompress(raw)
    else:
        data = raw
    lines = data.decode("utf-8", "replace").splitlines()
    print(f"\n== rollout head: {path.name} lines={len(lines)} ==")
    for line in lines[:limit]:
        try:
            obj = json.loads(line)
        except Exception:
            print("  <unparsed>", line[:120])
            continue
        t = obj.get("type")
        payload = obj.get("payload") or {}
        keys = list(payload.keys()) if isinstance(payload, dict) else []
        preview = {k: payload[k] for k in ("id", "cwd", "originator", "cli_version", "model_provider",
                                          "instructions", "git", "role", "type")
                   if isinstance(payload, dict) and k in payload}
        if "git" in preview and isinstance(preview["git"], dict):
            preview["git"] = {k: preview["git"].get(k) for k in ("commit_hash", "branch", "repository_url")}
        print(f"  type={t} payload_keys={keys} preview={json.dumps(preview, ensure_ascii=False)[:500]}")


def main():
    print("CODEX_HOME(.codex):", CODEX)
    for name in ("version.json", "config.toml", "auth.json"):
        p = CODEX / name
        if p.exists():
            print(f"- {name}: {p.stat().st_size} bytes")
    p = CODEX / "version.json"
    if p.exists():
        print("version.json:", p.read_text(encoding="utf-8").strip())

    idx = CODEX / "session_index.jsonl"
    if idx.exists():
        rows = [json.loads(x) for x in idx.read_text(encoding="utf-8").splitlines() if x.strip()]
        print(f"\n== session_index.jsonl entries={len(rows)} ==")
        print("keys:", sorted({k for r in rows for k in r}))
        for r in rows[-6:]:
            print(" ", json.dumps(r, ensure_ascii=False)[:300])

    sessions = sorted((CODEX / "sessions").rglob("rollout-*.jsonl*"))
    print(f"\nrollout files: {len(sessions)}")
    if sessions:
        head_rollout(sessions[-1])

    for dbname in ("thread_history_1.sqlite", "state_5.sqlite", "logs_2.sqlite"):
        p = CODEX / dbname
        if p.exists():
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            dump_tables(con, f"{dbname} ({p.stat().st_size} bytes)")
            con.close()

    hist = CODEX / "history.jsonl"
    if hist.exists():
        rows = [json.loads(x) for x in hist.read_text(encoding="utf-8").splitlines() if x.strip()]
        print(f"\n== history.jsonl entries={len(rows)} keys={sorted({k for r in rows for k in r})}")
        print("last:", json.dumps(rows[-1], ensure_ascii=False)[:300] if rows else "empty")


if __name__ == "__main__":
    main()
