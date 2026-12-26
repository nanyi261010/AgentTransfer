"""Claude Desktop project/space registration tests (workspace visibility)."""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import attach_dispatch as ad
import claude_desktop as cd
import test_phase29_context_budget as fixtures
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _dpapi_protect(blob: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buffer = ctypes.create_string_buffer(blob, len(blob))
    in_blob = DATA_BLOB(len(blob), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    ):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def make_desktop_root(root: Path, *, with_link_key: bool = True) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    account, org = "d9b6b3a9", "00000000"
    store = root / "local-agent-mode-sessions" / account / org
    store.mkdir(parents=True, exist_ok=True)
    marker = root / "spaces-present" / account / org
    marker.mkdir(parents=True, exist_ok=True)
    (marker / "present").write_text("1\n", encoding="utf-8")
    link_key = bytes(range(32))
    if with_link_key:
        os_key = bytes(reversed(range(32)))
        (root / "Local State").write_text(
            json.dumps(
                {"os_crypt": {"encrypted_key": base64.b64encode(b"DPAPI" + _dpapi_protect(os_key)).decode()}}
            ),
            encoding="utf-8",
        )
        nonce = os.urandom(12)
        encrypted_link = b"v10" + nonce + AESGCM(os_key).encrypt(nonce, base64.b64encode(link_key), None)
        (marker / "link-key").write_bytes(encrypted_link)
    return {
        "root": root,
        "account": account,
        "org": org,
        "store": store,
        "spaces_file": store / "spaces.json",
        "marker": marker,
        "link_key": link_key,
    }


def seed_user_space(env: dict) -> dict:
    space_id = "dceeba8d-d025-4a80-b130-1e2157d5483c"
    folder_path = str((env["root"] / "existing-project").resolve())
    (env["root"] / "existing-project").mkdir()
    mac = cd.folder_mac(env["link_key"], space_id, folder_path)
    document = {
        "spaces": [
            {
                "id": space_id,
                "name": "Project_Passport",
                "description": "user project description",
                "folders": [{"path": folder_path, "mac": mac}],
                "projects": [{"uuid": "11111111-1111-4111-8111-111111111111"}],
                "links": [{"url": "https://example.invalid/doc", "title": "doc", "provider": "google_docs"}],
                "origin": "user",
                "createdAt": 1795514008026,
                "updatedAt": 1795514008126,
            }
        ]
    }
    env["spaces_file"].write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return document


@unittest.skipUnless(os.name == "nt", "Claude Desktop DPAPI/Electron safeStorage is Windows-specific")
class ClaudeDesktopRegistrationTests(unittest.TestCase):
    def test_register_new_space_preserves_existing_and_signs_folder(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Claude-3p"
            env = make_desktop_root(root)
            seed_doc = seed_user_space(env)
            original_bytes = env["spaces_file"].read_bytes()
            workspace = Path(td) / "agentpassport-workspaces" / "ws-demo" / "worktree"
            workspace.mkdir(parents=True)
            result = cd.register_workspace(
                workspace, name="AgentTransfer · 登录问题修复", data_root=root
            )
            self.assertEqual(result["status"], "registered")
            self.assertTrue(result["registered"])
            self.assertTrue(result["signed"])
            self.assertTrue(result["created"])
            self.assertEqual(result["listed"], "not_confirmed")
            self.assertEqual(result.get("errors"), [])
            self.assertEqual(result["spaces_file"], str(env["spaces_file"]))
            self.assertIn("desktop_app_running", result)
            self.assertEqual(result["requires_restart"], result["desktop_app_running"])
            self.assertEqual(Path(result["backup"]).read_bytes(), original_bytes)
            doc = json.loads(env["spaces_file"].read_text(encoding="utf-8"))
            self.assertEqual(len(doc["spaces"]), 2)
            # Existing user space kept byte-for-field identical.
            self.assertEqual(doc["spaces"][0], seed_doc["spaces"][0])
            new_space = doc["spaces"][1]
            self.assertEqual(new_space["id"], result["space_id"])
            self.assertEqual(new_space["name"], "AgentTransfer · 登录问题修复")
            self.assertEqual(new_space["origin"], "user")
            self.assertEqual(new_space["projects"], [])
            self.assertEqual(new_space["links"], [])
            self.assertEqual(new_space["folders"][0]["path"], str(workspace.resolve()))
            self.assertTrue(cd.verify_folder_mac(env["link_key"], new_space["id"], new_space["folders"][0]))
            self.assertEqual((env["marker"] / "present").read_text(encoding="utf-8"), "1\n")

    def test_register_is_idempotent_updates_timestamp_and_keeps_user_name(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Claude-3p"
            env = make_desktop_root(root)
            seed_user_space(env)
            workspace = Path(td) / "ws" / "worktree"
            workspace.mkdir(parents=True)
            first = cd.register_workspace(workspace, name="AgentTransfer · 初始名", data_root=root)
            first_doc = json.loads(env["spaces_file"].read_text(encoding="utf-8"))
            first_space = [s for s in first_doc["spaces"] if s["id"] == first["space_id"]][0]
            first_updated = first_space["updatedAt"]
            # User renamed the space in desktop; reconnect must not overwrite custom name.
            first_space["name"] = "我的自定义项目名"
            env["spaces_file"].write_text(json.dumps(first_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            second = cd.register_workspace(workspace, name="AgentTransfer · 另一个名字", data_root=root)
            self.assertEqual(second["space_id"], first["space_id"])
            self.assertFalse(second["created"])
            self.assertTrue(second["updated"])
            doc = json.loads(env["spaces_file"].read_text(encoding="utf-8"))
            self.assertEqual(len(doc["spaces"]), 2)
            space = [s for s in doc["spaces"] if s["id"] == first["space_id"]][0]
            self.assertEqual(space["name"], "我的自定义项目名")
            self.assertGreaterEqual(space["updatedAt"], first_updated)
            self.assertEqual(len(space["folders"]), 1)
            self.assertTrue(cd.verify_folder_mac(env["link_key"], space["id"], space["folders"][0]))

    def test_existing_folder_in_user_space_is_reused_and_upgraded_to_signed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Claude-3p"
            env = make_desktop_root(root)
            workspace = Path(td) / "already" / "worktree"
            workspace.mkdir(parents=True)
            space_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
            env["spaces_file"].write_text(
                json.dumps(
                    {
                        "spaces": [
                            {
                                "id": space_id,
                                "name": "手工添加的项目",
                                "folders": [{"path": str(workspace.resolve())}],
                                "projects": [],
                                "links": [],
                                "origin": "user",
                                "createdAt": 1,
                                "updatedAt": 1,
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            result = cd.register_workspace(workspace, name="AgentTransfer · 重复", data_root=root)
            self.assertEqual(result["status"], "registered")
            self.assertEqual(result["space_id"], space_id)
            self.assertFalse(result["created"])
            self.assertTrue(result["signed"])
            doc = json.loads(env["spaces_file"].read_text(encoding="utf-8"))
            self.assertEqual(len(doc["spaces"]), 1)
            space = doc["spaces"][0]
            self.assertEqual(space["name"], "手工添加的项目")
            self.assertEqual(space["folders"][0]["path"], str(workspace.resolve()))
            self.assertTrue(cd.verify_folder_mac(env["link_key"], space_id, space["folders"][0]))

    def test_corrupt_spaces_file_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Claude-3p"
            env = make_desktop_root(root)
            env["spaces_file"].write_text("{not valid json", encoding="utf-8")
            before = env["spaces_file"].read_bytes()
            workspace = Path(td) / "ws" / "worktree"
            workspace.mkdir(parents=True)
            result = cd.register_workspace(workspace, name="AgentTransfer · 坏文件", data_root=root)
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["code"], "spaces_file_invalid")
            self.assertFalse(result["registered"])
            self.assertEqual(env["spaces_file"].read_bytes(), before)

    def test_missing_link_key_registers_unsigned_instead_of_failing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Claude-3p"
            env = make_desktop_root(root, with_link_key=False)
            seed_doc = {
                "spaces": [
                    {
                        "id": "u1",
                        "name": "Existing",
                        "folders": [{"path": str((root / "p").resolve())}],
                        "projects": [],
                        "links": [],
                        "origin": "user",
                        "createdAt": 1,
                        "updatedAt": 1,
                    }
                ]
            }
            env["spaces_file"].write_text(json.dumps(seed_doc, ensure_ascii=False), encoding="utf-8")
            workspace = Path(td) / "ws" / "worktree"
            workspace.mkdir(parents=True)
            result = cd.register_workspace(workspace, name="AgentTransfer · 无签名", data_root=root)
            self.assertEqual(result["status"], "registered")
            self.assertFalse(result["signed"])
            self.assertEqual(result["sign_reason"], "link_key_missing")
            doc = json.loads(env["spaces_file"].read_text(encoding="utf-8"))
            new_space = [s for s in doc["spaces"] if s["id"] == result["space_id"]][0]
            self.assertEqual(new_space["folders"], [{"path": str(workspace.resolve())}])

    def test_missing_desktop_data_returns_not_available(self):
        with tempfile.TemporaryDirectory() as td:
            workspace = Path(td) / "ws" / "worktree"
            workspace.mkdir(parents=True)
            old_env = os.environ.get("CLAUDE_DESKTOP_DATA_DIR")
            os.environ["CLAUDE_DESKTOP_DATA_DIR"] = str(Path(td) / "missing")
            try:
                result = cd.register_workspace(workspace, name="AgentTransfer · 缺失")
            finally:
                if old_env is None:
                    os.environ.pop("CLAUDE_DESKTOP_DATA_DIR", None)
                else:
                    os.environ["CLAUDE_DESKTOP_DATA_DIR"] = old_env
            self.assertEqual(result["status"], "not_available")
            self.assertEqual(result["reason"], "claude_desktop_data_not_found")
            self.assertFalse(result["registered"])

    def test_attach_and_reconnect_register_and_preserve_space(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            desktop_root = root / "Claude-3p"
            env = make_desktop_root(desktop_root)
            seed_user_space(env)
            snapshot = fixtures.make_snapshot(
                fixtures.make_turns([("user", "继续实现预约模块，标记 CLAUDE_VISIBLE_1"), ("assistant", "收到")]),
                task={"status": "available", "task": {"title": "预约模块", "status": "in_progress"}},
            )
            snapshot["agent"]["display_name"] = "预约模块接手"
            passport = fixtures.make_passport(root / "passport", snapshot)
            import test_phase24_switch as p24
            repo = p24.make_git_repo(root / "claude-project")
            report = ad.dispatch_attach(
                passport,
                "claude_workspace",
                repo=repo,
                workspace_root=root / "claude-workspace-root",
                register_claude_desktop=True,
                claude_desktop_root=desktop_root,
            )
            self.assertEqual(report["workspace_mode"], "isolated")
            self.assertTrue((Path(report["workspace"]) / "app.py").is_file())
            desktop = report["claude_desktop"]
            self.assertEqual(desktop["status"], "registered")
            self.assertTrue(desktop["signed"])
            self.assertEqual(desktop["name"], "AgentTransfer · 预约模块接手")
            self.assertTrue(report["availability"]["desktop_project_registered"])
            self.assertEqual(report["availability"]["desktop_listed"], "not_confirmed")
            workspace = report["workspace"]
            saved = json.loads(Path(report["report_path"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["claude_desktop"]["space_id"], desktop["space_id"])
            doc = json.loads(env["spaces_file"].read_text(encoding="utf-8"))
            self.assertEqual(len(doc["spaces"]), 2)
            # Reconnect refreshes managed entries and reuses the same desktop project entry.
            again = ad.reconnect_attach(
                report,
                passport,
                runtime=root / "runtime",
                register_claude_desktop=True,
                claude_desktop_root=desktop_root,
            )
            self.assertEqual(again["claude_desktop"]["space_id"], desktop["space_id"])
            self.assertFalse(again["claude_desktop"]["created"])
            self.assertTrue(again["claude_desktop"]["signed"])
            self.assertEqual(again["workspace"], workspace)
            doc_after = json.loads(env["spaces_file"].read_text(encoding="utf-8"))
            self.assertEqual(len(doc_after["spaces"]), 2)
            space = [s for s in doc_after["spaces"] if s["id"] == desktop["space_id"]][0]
            self.assertEqual(len(space["folders"]), 1)
            self.assertTrue(cd.verify_folder_mac(env["link_key"], space["id"], space["folders"][0]))
            # Without the flag, nothing is written.
            explicit_bytes = env["spaces_file"].read_bytes()
            repo2 = p24.make_git_repo(root / "claude-project-2")
            report2 = ad.dispatch_attach(
                passport,
                "claude_workspace",
                repo=repo2,
                workspace_root=root / "claude-workspace-root-2",
            )
            self.assertEqual(report2["claude_desktop"]["status"], "not_requested")
            self.assertEqual(env["spaces_file"].read_bytes(), explicit_bytes)


if __name__ == "__main__":
    unittest.main()
