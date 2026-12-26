"""Read Codex thread_history DB through a shared-read copy and show schema."""
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

src = Path(os.environ["USERPROFILE"]) / ".codex" / "thread_history_1.sqlite"
tmp = Path(tempfile.mkdtemp(prefix="at-codex-history-"))
for suffix in ("", "-wal", "-shm"):
    p = Path(str(src) + suffix)
    if p.exists():
        shutil.copyfile(p, tmp / (src.name + suffix))
con = sqlite3.connect(tmp / src.name)
print("copied", src, src.stat().st_size, "bytes")
for (name,) in con.execute("select name from sqlite_master where type='table' order by name"):
    cols = [(r[1], r[2]) for r in con.execute(f"pragma table_info('{name}')")]
    n = con.execute(f"select count(*) from '{name}'").fetchone()[0]
    print(f"- {name} rows={n} cols={cols}")
