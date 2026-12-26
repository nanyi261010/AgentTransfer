"""Read-only probe of TRAE CN local storage for AgentTransfer source capability research.

Run: python research/probes/probe_trae.py
No content is modified. Output is limited to schema/keys and short value previews.
"""
import json
import os
import sqlite3
from pathlib import Path

ROAMING = Path(os.environ["APPDATA"]) / "Trae CN"
GLOBAL_DB = ROAMING / "User" / "globalStorage" / "state.vscdb"
AGENT_DB = ROAMING / "ModularData" / "ai-agent" / "database.db"
WS_DIR = ROAMING / "User" / "workspaceStorage"
USERDIR = Path(os.environ["TRAE_USER_DATA_DIR"])


def ro(path):
    # immutable avoids locking against the running TRAE process; it is read-only.
    con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    return con


def dump_tables(con, label, max_rows=3):
    print(f"\n== {label} ==")
    tables = [r[0] for r in con.execute(
        "select name from sqlite_master where type='table' order by name")]
    print("tables:", tables)
    for t in tables:
        try:
            cols = [(r[1], r[2]) for r in con.execute(f"pragma table_info('{t}')")]
            n = con.execute(f"select count(*) from '{t}'").fetchone()[0]
        except Exception as e:  # pragma: no cover - probe only
            print(f"- {t}: error {e}")
            continue
        print(f"- {t} rows={n} cols={cols}")


def main():
    print("TRAE_BRAND_NAME:", os.environ.get("TRAE_BRAND_NAME"))
    print("TRAE_REGION:", os.environ.get("TRAE_REGION"))
    print("TRAE_LANE:", os.environ.get("TRAE_LANE"))
    print("TRAE_CHAT_SESSION_ID:", os.environ.get("TRAE_CHAT_SESSION_ID"))
    print("TRAE_PROJECT_ID:", os.environ.get("TRAE_PROJECT_ID"))
    print("TRAE_USER_DATA_DIR:", USERDIR)
    print("user data dir children:", sorted(p.name for p in USERDIR.iterdir()) if USERDIR.exists() else "missing")

    if AGENT_DB.exists():
        print("agent db size:", AGENT_DB.stat().st_size)
        for suffix in ("-wal", "-shm"):
            p = Path(str(AGENT_DB) + suffix)
            if p.exists():
                print("agent db" + suffix + " size:", p.stat().st_size)
        try:
            with open(AGENT_DB, "rb") as f:
                print("agent db header:", f.read(16).hex(" "))
        except Exception as e:
            print("agent db header unreadable:", e)
        try:
            con = ro(AGENT_DB)
            dump_tables(con, f"agent db ({AGENT_DB.stat().st_size} bytes)")
            con.close()
        except Exception as e:
            print("agent db not readable as plain SQLite:", type(e).__name__, e)
    else:
        print("agent db missing:", AGENT_DB)

    if GLOBAL_DB.exists():
        con = ro(GLOBAL_DB)
        dump_tables(con, f"global state.vscdb ({GLOBAL_DB.stat().st_size} bytes)")
        rows = con.execute(
            "select key, length(value) from ItemTable "
            "where key like '%chat%' or key like '%session%' or key like '%conversation%' "
            "or key like '%trae%' or key like '%agent%' order by key").fetchall()
        print("preview of related ItemTable keys:", len(rows))
        for k, n in rows[:60]:
            print(f"  {k} <{n} bytes>")
        con.close()
    else:
        print("global db missing:", GLOBAL_DB)

    print("\n== workspaceStorage -> folder mapping ==")
    if WS_DIR.exists():
        for d in sorted(WS_DIR.iterdir()):
            wf = d / "workspace.json"
            info = ""
            if wf.exists():
                try:
                    info = json.loads(wf.read_text(encoding="utf-8")).get("folder", "")
                except Exception:
                    info = "<unreadable>"
            db = d / "state.vscdb"
            print(f"- {d.name}: folder={info} state_db={db.exists()} size={db.stat().st_size if db.exists() else 0}")
    else:
        print("missing")


if __name__ == "__main__":
    main()
