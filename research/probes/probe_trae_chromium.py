"""Scan TRAE Chromium storage files for known session ids (binary-safe)."""
import os
from pathlib import Path

ROAMING = Path(os.environ["APPDATA"]) / "Trae CN"
NEEDLES = [b"6b0ab3731c92e3dff0b27bbe", b"6afc37448072c24bc736719b", b"ChatSessionStore"]
ROOTS = ["Local Storage", "Session Storage", "IndexedDB", "Network", "blob_storage"]


def main():
    for root in ROOTS:
        base = ROAMING / root
        if not base.exists():
            print("missing", base)
            continue
        for f in base.rglob("*"):
            if not f.is_file() or f.stat().st_size > 60_000_000:
                continue
            try:
                data = f.read_bytes()
            except Exception as e:
                print("unreadable", f.name, type(e).__name__)
                continue
            hits = [n.decode() for n in NEEDLES if n in data]
            if hits:
                print(f"HIT {f.relative_to(ROAMING)} size={len(data)} -> {hits}")
    print("done")


if __name__ == "__main__":
    main()
