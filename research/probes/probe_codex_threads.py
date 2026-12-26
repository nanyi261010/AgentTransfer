"""Read Codex state DB through a shared-read copy (handles WAL + live app locks)."""
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

DB = Path(os.environ["USERPROFILE"]) / ".codex" / "state_5.sqlite"
tmpdir = Path(tempfile.mkdtemp(prefix="at-codex-probe-"))
for suffix in ("", "-wal", "-shm"):
    src = Path(str(DB) + suffix)
    if src.exists():
        dst = tmpdir / (DB.name + suffix)
        with open(src, "rb") as s, open(dst, "wb") as d:
            shutil.copyfileobj(s, d)
con = sqlite3.connect(tmpdir / DB.name)
print("copied to", tmpdir)

print("\n== projects ==")
for r in con.execute("select id,name,created_at_ms,updated_at_ms from projects"):
    print(r)
print("\n== project_roots ==")
for r in con.execute("select project_id,position,path from project_roots"):
    print(r)
print("\n== threads (metadata only) ==")
for r in con.execute(
        "select id,title,cwd,git_branch,substr(git_sha,1,12),cli_version,originator,"
        "project_id,archived,created_at_ms,updated_at_ms,"
        "length(coalesce(first_user_message,'')),length(coalesce(preview,'')) "
        "from threads order by updated_at_ms desc limit 12"):
    print(r)
print("\n== duplicate titles ==")
for r in con.execute(
        "select title,count(*) from threads group by title having count(*)>1 order by 2 desc limit 10"):
    print(r)
print("\n== threads per project ==")
for r in con.execute("select project_id,count(*) from threads group by project_id"):
    print(r)
print("\n== a full metadata row (keys only) ==")
cur = con.execute("select * from threads order by updated_at_ms desc limit 1")
print([d[0] for d in cur.description])
