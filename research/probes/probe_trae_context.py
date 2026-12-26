"""Extract human-readable context around session ids found in TRAE Local Storage."""
import os
import re
from pathlib import Path

ROAMING = Path(os.environ["APPDATA"]) / "Trae CN"
NEEDLES = [b"6b0ab3731c92e3dff0b27bbe", b"6afc37448072c24bc736719b"]


def printable(blob):
    return re.sub(rb"[^\x20-\x7e\xe4-\xe9\x80-\xbf]", b" ", blob).decode("utf-8", "replace")


def main():
    for f in (ROAMING / "Local Storage" / "leveldb").glob("*.??*"):
        if not f.is_file():
            continue
        data = f.read_bytes()
        for n in NEEDLES:
            start = 0
            while True:
                i = data.find(n, start)
                if i < 0:
                    break
                print(f"\n== {f.name} offset={i} needle={n.decode()} ==")
                print(printable(data[max(0, i - 400): i + 900]))
                start = i + 1
                break  # one hit per needle per file


if __name__ == "__main__":
    main()
