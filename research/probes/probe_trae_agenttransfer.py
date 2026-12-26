"""Read-only probe: find the TRAE workspace/session for AgentTransfer.

Copies state.vscdb files to a temp directory before opening them so a running
TRAE instance cannot block the read. Never writes to TRAE storage.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

APP = Path(os.environ["APPDATA"]) / "Trae CN"
WS = APP / "User" / "workspaceStorage"
GLOBAL = APP / "User" / "globalStorage" / "state.vscdb"


def read_db(path: Path) -> dict[str, str]:
    tmp = Path(tempfile.mkdtemp(prefix="at-trae-probe-"))
    target = tmp / "state.vscdb"
    shutil.copyfile(path, target)
    con = sqlite3.connect(target)
    try:
        rows = con.execute("select key, value from ItemTable").fetchall()
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)
    out = {}
    for key, value in rows:
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        out[key] = value
    return out


def snippet(value: str, limit: int = 500) -> str:
    value = value.replace("\n", " ")
    return value if len(value) <= limit else value[:limit] + "..."


def main() -> None:
    print("workspaceStorage:", WS)
    for folder in sorted(WS.iterdir()):
        db = folder / "state.vscdb"
        if not db.exists():
            continue
        data = read_db(db)
        joined = " ".join(data.values())
        if "AgentTransfer" not in joined and "小学数学期项目" not in joined:
            continue
        print("\n==", folder.name, "==")
        for key in (
            "ai-chat-v2.lastActiveSessionId",
            "icube_session_agent_map",
            "chat.ChatSessionStore.index",
            "history.entries",
            "workbench.panel.icube.aiChatSidebar",
        ):
            if key in data:
                print(f"  {key} = {snippet(data[key])}")

    print("\n== global keys mentioning AgentTransfer ==")
    data = read_db(GLOBAL)
    for key, value in data.items():
        if "AgentTransfer" in value or "agenttransfer" in value.lower():
            print(f"  {key} = {snippet(value, 300)}")


if __name__ == "__main__":
    main()
