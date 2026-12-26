"""Check which Codex rollout files can be read while the desktop app is running."""
import json
import os
from pathlib import Path

import zstandard as zstd

CODEX = Path(os.environ["USERPROFILE"]) / ".codex"


def read_head(path, limit=6):
    raw = path.read_bytes()
    if path.suffix == ".zst":
        data = zstd.ZstdDecompressor().decompressobj().decompress(raw)
    else:
        data = raw
    lines = data.decode("utf-8", "replace").splitlines()
    out = []
    for line in lines[:limit]:
        try:
            obj = json.loads(line)
        except Exception:
            out.append({"type": "<unparsed>"})
            continue
        p = obj.get("payload") or {}
        out.append({
            "type": obj.get("type"),
            "keys": sorted(p.keys()) if isinstance(p, dict) else [],
            "session_id": p.get("id") if isinstance(p, dict) else None,
            "cwd": p.get("cwd") if isinstance(p, dict) else None,
            "git": (p.get("git") or {}) if isinstance(p, dict) else None,
        })
    return len(lines), out


def main():
    files = sorted((CODEX / "sessions").rglob("rollout-*"))
    print("total rollout files:", len(files))
    for f in files:
        try:
            n, head = read_head(f)
            print(f"READABLE {f.relative_to(CODEX)} lines={n}")
            for h in head:
                print("   ", json.dumps(h, ensure_ascii=False)[:400])
            break
        except Exception as e:
            print(f"LOCKED/ERR {f.relative_to(CODEX)}: {type(e).__name__}: {e}")
    # count readable
    ok = 0
    for f in files:
        try:
            f.open("rb").close()
            ok += 1
        except Exception:
            pass
    print(f"readable-by-open: {ok}/{len(files)}")


if __name__ == "__main__":
    main()
