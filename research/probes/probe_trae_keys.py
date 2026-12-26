"""Dump selected TRAE state keys and check admin rights for locked DB access."""
import json
import os
import sqlite3
from pathlib import Path

ROAMING = Path(os.environ["APPDATA"]) / "Trae CN"
KEYS = [
    "chat.ChatSessionStore.index",
    "ai-chat-v2.lastActiveSessionId",
    "icube_session_agent_map",
    "history.recentlyOpenedPathsList",
]


def open_db(p):
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=1)


def show(db, keys):
    con = open_db(db)
    for k in keys:
        row = con.execute("select value from ItemTable where key=?", (k,)).fetchone()
        if not row:
            print(f"  {k}: <missing>")
            continue
        print(f"  {k}: {row[0][:1500]}")
    con.close()


print("== globalStorage ==")
show(ROAMING / "User" / "globalStorage" / "state.vscdb", KEYS)

for d in sorted((ROAMING / "User" / "workspaceStorage").iterdir()):
    wf = d / "workspace.json"
    folder = ""
    if wf.exists():
        try:
            folder = json.loads(wf.read_text(encoding="utf-8")).get("folder", "")
        except Exception:
            pass
    print(f"\n== workspaceStorage {d.name} -> {folder} ==")
    try:
        show(d / "state.vscdb", KEYS)
    except Exception as e:
        print("  error:", e)

print("\n== admin check ==")
import ctypes
print("is_admin:", bool(ctypes.windll.shell32.IsUserAnAdmin()))
