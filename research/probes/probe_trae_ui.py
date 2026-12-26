"""Probe TRAE workspace/global state databases (read-only, best effort)."""
import json
import os
import sqlite3
from pathlib import Path

ROAMING = Path(os.environ["APPDATA"]) / "Trae CN"


def try_connect(path):
    for uri in (f"file:{path}?mode=ro", f"file:{path}?mode=ro&immutable=1"):
        try:
            con = sqlite3.connect(uri, uri=True, timeout=1)
            con.execute("select count(*) from sqlite_master").fetchone()
            return con, uri.split("?")[-1]
        except Exception as e:
            err = str(e)
    return None, err


def dump_keys(con, label):
    print(f"\n== {label} ==")
    try:
        tables = [r[0] for r in con.execute(
            "select name from sqlite_master where type='table' order by name")]
    except Exception as e:
        print("table list failed:", e)
        return
    print("tables:", tables)
    for t in tables:
        if "item" not in t.lower() and "keyvalue" not in t.lower():
            continue
        try:
            rows = con.execute(
                f"select key, length(value) from {t} "
                "where key like '%chat%' or key like '%session%' or key like '%conversation%' "
                "or key like '%agent%' or key like '%trae%' or key like '%history%' "
                "order by key").fetchall()
            print(f"{t}: {len(rows)} related keys")
            for k, n in rows[:80]:
                print(f"  {k} <{n}>")
        except Exception as e:
            print(t, "error", e)


def main():
    targets = [ROAMING / "User" / "globalStorage" / "state.vscdb"]
    ws = ROAMING / "User" / "workspaceStorage"
    for d in sorted(ws.iterdir()) if ws.exists() else []:
        wf = d / "workspace.json"
        folder = ""
        if wf.exists():
            try:
                folder = json.loads(wf.read_text(encoding="utf-8")).get("folder", "")
            except Exception:
                folder = "<bad json>"
        db = d / "state.vscdb"
        if db.exists():
            targets.append(db)
            print(f"\nworkspace {d.name} -> {folder}")
    for db in targets:
        con, mode = try_connect(db)
        if con is None:
            print(f"\n!! cannot open {db}: {mode}")
            continue
        print(f"\nopened {db} via {mode}")
        dump_keys(con, str(db))
        con.close()


if __name__ == "__main__":
    main()
