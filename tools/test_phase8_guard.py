"""Phase-8 guard contract tests.

S1 covers the data contract and fixtures only:
- the old phase-2 handoff still validates after optional fields are added;
- the derived phase-8 sample carries protected_paths and one ast_signature;
- the exported guard bundle round-trips through the existing reader;
- a throwaway tax.py Git repository proves ast_forbidden_call without hard-coding
  a case rule into the lab sample.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import agenttransfer  # noqa: E402
import guard as guard_compiler  # noqa: E402
from at_common import canonical_json, sha256_bytes, tagged_digest  # noqa: E402
from mini_schema import SchemaValidationError, validate  # noqa: E402

OLD_HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
NEW_HANDOFF = ROOT / "sample" / "lab-booking-guard" / "handoff.json"
HANDOFF_SCHEMA = ROOT / "schema" / "handoff.v0.schema.json"
GUARD_SCHEMA = ROOT / "schema" / "guard.v0.schema.json"
GUARD_BUNDLE = ROOT / "dist" / "lab-booking-guard.agenttransfer"
REPO = ROOT / "sample" / "lab-booking"

FROZEN_HASHES = {
    "tests/test_booking_limits.py": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
    "tests/test_booking_conflict.py": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
    "data/reservations.json": "cf75eb39cbec69d7f7093eb9c6c6fccee880bc037db950f9b190c4ac70739128",
}

FIXED_TIME = "2026-11-30T12:00:00+08:00"


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, document: dict) -> None:
    path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def run_guard_cli(repo: Path, guard_path: Path, report: Path, static_only: bool = True) -> int:
    argv = [
        "run",
        "--repo",
        str(repo),
        "--guard",
        str(guard_path),
        "--report",
        str(report),
        "--mode",
        "workspace",
    ]
    if static_only:
        argv.append("--static-only")
    # These fixtures keep guard.json outside materials/guard, so the handoff
    # binding file is absent on purpose; S1-2 has its own binding tests.
    argv.append("--allow-detached-guard")
    return guard_compiler.main(argv)


def validate_mini(document: dict, schema_path: Path, label: str) -> None:
    schema = load(schema_path)
    try:
        validate(document, schema)
    except SchemaValidationError as exc:
        raise AssertionError(f"{label} 未通过 mini_schema 校验: {exc}") from exc


def run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stdout}{result.stderr}")
    return result.stdout.strip()


def build_tax_fixture(root: Path) -> dict:
    """Create a throwaway Git repo whose tax.py calls float()."""
    repo = root / "tax-repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.name", "AgentTransfer Fixture")
    run_git(repo, "config", "user.email", "fixture@agenttransfer.local")
    (repo / "tax.py").write_text(
        "def total(amount):\n    return float(amount)\n",
        encoding="utf-8",
        newline="\n",
    )
    run_git(repo, "add", "tax.py")
    run_git(repo, "commit", "-q", "-m", "fixture: float conversion")

    baseline = run_git(repo, "rev-parse", "HEAD")
    short = run_git(repo, "rev-parse", "--short=7", "HEAD")
    subject = run_git(repo, "show", "-s", "--format=%s", "HEAD")
    committed_at = run_git(repo, "show", "-s", "--format=%cI", "HEAD")
    branch = run_git(repo, "branch", "--show-current") or "master"

    message_text = "金额计算必须使用 Decimal，禁止使用 float。"
    quote = "禁止使用 float"
    start = message_text.index(quote)
    message = {
        "message_id": "m1",
        "ordinal": 1,
        "role": "user",
        "created_at": FIXED_TIME,
        "text": message_text,
        "native_ref": {"kind": "manual", "value": "fixture"},
    }
    evidence = {
        "evidence_id": "E-001",
        "source_id": "fixture-source",
        "session_id": "fixture-session",
        "message_id": "m1",
        "quote": quote,
        "text_span": {"start": start, "end": start + len(quote)},
        "role": "user",
        "supplementary": True,
        "note": "临时测试夹具，不是真实用户证据。",
    }
    rules = [
        {
            "rule_id": "R-001",
            "topic": "金额精度（夹具）",
            "statement": "金额计算禁止使用 float。",
            "status": "active",
            "rationale": "测试夹具用来证明 ast_forbidden_call 由 handoff 编译，而不是写死在 guard.py。",
            "evidence_refs": [evidence],
            "annotation": {
                "method": "manual",
                "annotator": "tools/test_phase8_guard.py",
                "annotated_at": FIXED_TIME,
                "note": "illustrative 测试夹具。",
            },
        }
    ]
    schema_bytes = HANDOFF_SCHEMA.read_bytes()
    manifest_files = [
        {
            "path": "schema/handoff.v0.schema.json",
            "role": "schema",
            "bytes": len(schema_bytes),
            "sha256": sha256_bytes(schema_bytes),
            "present": True,
        }
    ]
    digest = tagged_digest(manifest_files)
    handoff = {
        "schema_version": "agenttransfer.handoff.v0",
        "handoff_id": "phase8-tax-fixture",
        "generated_at": FIXED_TIME,
        "generator": {
            "name": "AgentTransfer test fixture",
            "version": "0.6.0-phase8",
            "phase": "第八阶段：守卫编译器与提交拦截",
            "notes": "临时测试夹具；仓库在临时目录中创建，不进入 sample/。",
        },
        "sample": True,
        "data_origin": "illustrative",
        "source_and_scope": {
            "project": {
                "project_key": "tax-fixture",
                "display_name": "税额计算测试夹具",
                "identity": {
                    "kind": "git_repository",
                    "value": "临时 Git 仓库 tax-repo（测试夹具，不是真实项目）",
                    "verification": "verified",
                    "verified_by": "git_toplevel",
                    "detail": "由测试在临时目录 git init 并提交，仅用于守卫编译与运行测试。",
                },
                "source_path_hint": "临时目录",
            },
            "sources": [
                {
                    "source_id": "fixture-source",
                    "tool": "AgentTransfer fixture",
                    "product": "测试夹具",
                    "version": "0.6.0-phase8",
                    "distribution": "cn",
                    "mode": "unknown",
                    "access": {
                        "method": "user_excerpt",
                        "adapter_status": "not_applicable",
                        "read_only": True,
                        "limitations": ["不是真实用户会话，只用于证明守卫由 handoff 编译。"],
                    },
                    "sessions": [
                        {
                            "session_id": "fixture-session",
                            "id_kind": "derived",
                            "title": {"value": "守卫夹具", "origin": "user"},
                            "activity": {
                                "started_at": FIXED_TIME,
                                "last_at": FIXED_TIME,
                                "message_count": 1,
                                "user_message_count": 1,
                            },
                            "project_link": {"status": "unverified", "method": "user_declared"},
                            "preview": {
                                "role_verified": False,
                                "first_user_message": None,
                                "last_user_message": None,
                                "first_excerpt": message_text,
                                "last_excerpt": message_text,
                            },
                            "selection": {"selected": True, "previewed": True},
                            "completeness": {"truncated": False, "missing": []},
                            "content_fingerprint": "sha256:" + sha256_bytes(message_text.encode("utf-8")),
                            "messages": [message],
                        }
                    ],
                }
            ],
            "selection_summary": {
                "selected_session_count": 0,
                "selected_manual_entry_count": 1,
                "excluded_count": 0,
                "note": "测试夹具：一条手工摘录。",
            },
            "gaps": ["illustrative 测试夹具，不是真实用户会话，不得作为真实接手证据。"],
        },
        "current_task": {
            "title": "把税额计算从 float 改为 Decimal",
            "confirmed_by_user": True,
            "confirmed_at": FIXED_TIME,
            "status": "in_progress",
            "completed": [],
            "remaining": ["把 tax.py 的 float(...) 改为 Decimal"],
            "allowed_paths": ["tax.py"],
            "do_not_change": [],
            "frozen_tests": [],
            "verification": {
                "commands": [
                    {
                        "command_id": "V-001",
                        "cwd": ".",
                        "command": "python -m unittest discover -s tests -q",
                        "expected": "OK",
                        "expected_contains": "OK",
                    }
                ],
                "assertions": [
                    {
                        "assertion_id": "A-001",
                        "kind": "ast_forbidden_call",
                        "target": "tax.py",
                        "function": "float",
                        "rule_refs": ["R-001"],
                        "message": "金额计算禁止 float",
                    }
                ],
            },
            "open_questions": [],
        },
        "rules": rules,
        "git_scene": {
            "project_key": "tax-fixture",
            "repository": {
                "root_hint": "临时目录",
                "branch": branch,
                "remote": None,
                "is_dirty": False,
                "root_commit_sha": baseline,
                "identity_note": "测试夹具，只核对本地根提交。",
            },
            "baseline_commit": {
                "sha": baseline,
                "short_sha": short,
                "subject": subject,
                "committed_at": committed_at,
                "availability": "required",
            },
            "apply_order": ["staged", "unstaged", "untracked"],
            "staged": {"present": False, "file_count": 0, "files": []},
            "unstaged": {"present": False, "file_count": 0, "files": []},
            "untracked": {"selected": False, "files": []},
            "notes": ["测试夹具：仓库由 unittest 在临时目录创建。"],
        },
        "dependencies": {
            "status": "none",
            "entries": [],
            "notes": ["测试夹具不依赖第三方 Python 包。"],
        },
        "delivery_checks": {
            "integrity": {
                "algorithm": "sha256",
                "manifest_digest": digest,
                "result": "pass",
                "checked_at": FIXED_TIME,
                "detail": "测试夹具清单。",
            },
            "checks": [],
            "missing": [],
            "failures": [],
            "next_step": "用 guard.py compile/run 测试；本文件不是真实交接。",
        },
        "manifest": {
            "bundle_kind": "full",
            "files": manifest_files,
            "file_count": len(manifest_files),
            "digest": digest,
            "generated_from": "tools/test_phase8_guard.py @ " + FIXED_TIME,
        },
        "notes": ["illustrative 测试夹具；data_origin=illustrative，不是真实用户证据。"],
    }
    return handoff


class Phase8ContractTests(unittest.TestCase):
    def test_old_handoff_still_validates_and_new_fields_are_optional(self):
        self.assertTrue(OLD_HANDOFF.is_file(), f"旧 handoff 缺失: {OLD_HANDOFF}")
        old = load(OLD_HANDOFF)
        validate_mini(old, HANDOFF_SCHEMA, "旧 handoff")
        self.assertNotIn("protected_paths", old["current_task"])
        self.assertNotIn("assertions", old["current_task"]["verification"])
        self.assertNotIn("expected_contains", old["current_task"]["verification"]["commands"][0])

        schema = load(HANDOFF_SCHEMA)["$defs"]
        self.assertNotIn("protected_paths", schema["currentTask"]["required"])
        self.assertNotIn("assertions", schema["currentTask"]["properties"]["verification"]["required"])
        command_required = schema["currentTask"]["properties"]["verification"]["properties"]["commands"]["items"]["required"]
        self.assertNotIn("expected_contains", command_required)

    def test_new_sample_contract(self):
        self.assertTrue(NEW_HANDOFF.is_file(), f"新样例缺失: {NEW_HANDOFF}；先运行 python tools/build_phase8_sample.py")
        handoff = load(NEW_HANDOFF)
        validate_mini(handoff, HANDOFF_SCHEMA, "新样例 handoff")
        self.assertEqual(handoff["handoff_id"], "lab-booking-guard-v0-phase8")
        self.assertEqual(handoff["data_origin"], "illustrative")
        task = handoff["current_task"]
        self.assertEqual(task["protected_paths"], ["data/reservations.json"])
        assertions = task["verification"]["assertions"]
        self.assertTrue(assertions, "新样例必须带至少一条断言")
        signature = [row for row in assertions if row["kind"] == "ast_signature"]
        self.assertTrue(signature, "缺少 ast_signature 断言")
        assertion = signature[0]
        self.assertEqual(assertion["target"], "app/booking.py")
        self.assertEqual(assertion["function"], "create_reservation")
        self.assertEqual(
            assertion["params"],
            ["instrument_id", "user", "start", "duration_minutes"],
        )
        self.assertEqual(assertion["defaults"], {"duration_minutes": None})
        rule_ids = {rule["rule_id"] for rule in handoff["rules"]}
        for ref in assertion["rule_refs"]:
            self.assertIn(ref, rule_ids)
        forbidden = [row for row in assertions if row["kind"] in ("ast_forbidden_call", "regex_forbidden", "regex_required")]
        self.assertEqual(forbidden, [], "lab 样例不硬造禁止调用/正则断言，留给 tax fixture")

    def test_new_sample_bundle_roundtrip(self):
        self.assertTrue(GUARD_BUNDLE.is_file(), f"缺少新导出包: {GUARD_BUNDLE}；先运行 python tools/build_phase8_sample.py")
        bundle = agenttransfer.read_bundle(GUARD_BUNDLE)
        handoff = load(NEW_HANDOFF)
        self.assertEqual(bundle["handoff"]["handoff_id"], handoff["handoff_id"])
        self.assertEqual(bundle["manifest"]["snapshot_fingerprint"], handoff["git_scene"]["snapshot"]["fingerprint"])
        self.assertEqual(bundle["files"]["schema/handoff.v0.schema.json"], HANDOFF_SCHEMA.read_bytes())
        self.assertEqual(
            bundle["handoff"]["current_task"]["verification"]["assertions"][0]["kind"],
            "ast_signature",
        )

    def test_guard_schema_accepts_minimal_document(self):
        schema = load(GUARD_SCHEMA)
        document = {
            "guard_version": "agenttransfer.guard.v0",
            "handoff_id": "lab-booking-guard-v0-phase8",
            "handoff_sha256": "a" * 64,
            "generated_at": FIXED_TIME,
            "baseline_commit": "b" * 40,
            "scope": {
                "allowed_paths": ["app/", "tests/"],
                "protected_paths": [
                    {"path": "data/reservations.json", "source": "current_task.protected_paths"}
                ],
            },
            "checks": [
                {
                    "check_id": "G-001",
                    "kind": "ast_signature",
                    "target": "app/booking.py",
                    "function": "create_reservation",
                    "params": ["instrument_id", "user", "start", "duration_minutes"],
                    "defaults": {"duration_minutes": None},
                    "rule_refs": ["R-003"],
                    "evidence_refs": ["E-006", "E-007"],
                    "message": "公共接口签名不得改变",
                }
            ],
        }
        validate(document, schema)
        bad = json.loads(json.dumps(document))
        bad["checks"][0]["kind"] = "not_a_kind"
        with self.assertRaises(SchemaValidationError):
            validate(bad, schema)

    def test_tax_fixture_handoff_is_illustrative_and_buildable(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-tax-") as tmp:
            handoff = build_tax_fixture(Path(tmp))
            validate_mini(handoff, HANDOFF_SCHEMA, "tax 夹具 handoff")
            self.assertTrue(handoff["sample"])
            self.assertEqual(handoff["data_origin"], "illustrative")
            assertion = handoff["current_task"]["verification"]["assertions"][0]
            self.assertEqual(assertion["kind"], "ast_forbidden_call")
            self.assertEqual(assertion["function"], "float")
            self.assertEqual(assertion["target"], "tax.py")
            rule_ids = {rule["rule_id"] for rule in handoff["rules"]}
            self.assertTrue(set(assertion["rule_refs"]) <= rule_ids)
            evidence = handoff["rules"][0]["evidence_refs"][0]
            text = handoff["source_and_scope"]["sources"][0]["sessions"][0]["messages"][0]["text"]
            span = evidence["text_span"]
            self.assertEqual(text[span["start"]:span["end"]], evidence["quote"])
            self.assertIn("float", (Path(tmp) / "tax-repo" / "tax.py").read_text(encoding="utf-8"))

    def test_compile_old_handoff_without_assertions(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-compile-old-") as tmp:
            out = Path(tmp) / "guard-old"
            code = guard_compiler.main(
                ["compile", "--handoff", str(OLD_HANDOFF), "--out", str(out)]
            )
            self.assertEqual(code, 0)
            self.assertTrue((out / "guard.json").is_file())
            self.assertTrue((out / "GUARD.md").is_file())
            guard_doc = load(out / "guard.json")
            validate(guard_doc, load(GUARD_SCHEMA))
            kinds = [check["kind"] for check in guard_doc["checks"]]
            self.assertEqual(kinds.count("protected_path"), 2)
            self.assertEqual(kinds.count("command"), 3)
            self.assertNotIn("ast_signature", kinds)
            self.assertNotIn("ast_forbidden_call", kinds)
            self.assertEqual(len(guard_doc["scope"]["allowed_paths"]), 4)
            targets = {check["target"] for check in guard_doc["checks"] if check["kind"] == "protected_path"}
            self.assertEqual(targets, {"tests/test_booking_limits.py", "tests/test_booking_conflict.py"})

    def test_compile_new_sample_has_signature_and_evidence(self):
        handoff = load(NEW_HANDOFF)
        guard_doc = guard_compiler.compile_guard(handoff, sha256_bytes(NEW_HANDOFF.read_bytes()))
        validate(guard_doc, load(GUARD_SCHEMA))
        kinds = [check["kind"] for check in guard_doc["checks"]]
        self.assertEqual(kinds.count("protected_path"), 3)
        self.assertEqual(kinds.count("ast_signature"), 1)
        self.assertEqual(kinds.count("command"), 3)
        signature = next(check for check in guard_doc["checks"] if check["kind"] == "ast_signature")
        self.assertEqual(signature["target"], "app/booking.py")
        self.assertEqual(signature["function"], "create_reservation")
        self.assertEqual(signature["rule_refs"], ["R-003", "R-010"])
        self.assertEqual(signature["evidence_refs"], ["E-006", "E-007", "E-017", "E-018"])
        protected = {entry["path"] for entry in guard_doc["scope"]["protected_paths"]}
        self.assertIn("data/reservations.json", protected)
        self.assertIn("tests/test_booking_limits.py", protected)
        self.assertIn("tests/test_booking_conflict.py", protected)
        untracked = {
            row["path"]: row["sha256"]
            for row in handoff["git_scene"]["untracked"]["files"]
            if row.get("selected")
        }
        protected_checks = {
            check["target"]: check
            for check in guard_doc["checks"]
            if check["kind"] == "protected_path"
        }
        for path in protected:
            if path in untracked:
                self.assertEqual(protected_checks[path]["expected_sha256"], untracked[path])
                self.assertEqual(
                    protected_checks[path]["expected_source"], "handoff.git_scene.untracked"
                )
        self.assertNotIn("expected_sha256", protected_checks["data/reservations.json"])

        rendered = guard_compiler.render_guard_md(guard_doc, handoff)
        self.assertIn("superseded（已被取代，不得重新启用）", rendered)
        self.assertIn("abandoned（已放弃，不得重新启用）", rendered)
        self.assertIn("R-006", rendered)
        self.assertIn("R-007", rendered)

    def test_compile_from_bundle_matches_handoff_file(self):
        self.assertTrue(GUARD_BUNDLE.is_file(), f"缺少新导出包: {GUARD_BUNDLE}")
        with tempfile.TemporaryDirectory(prefix="at-phase8-compile-bundle-") as tmp:
            out = Path(tmp) / "guard-bundle"
            code = guard_compiler.main(
                ["compile", "--bundle", str(GUARD_BUNDLE), "--out", str(out)]
            )
            self.assertEqual(code, 0)
            from_bundle = load(out / "guard.json")
            handoff = load(NEW_HANDOFF)
            from_file = guard_compiler.compile_guard(
                handoff, sha256_bytes(NEW_HANDOFF.read_bytes())
            )
            self.assertEqual(from_bundle["handoff_id"], from_file["handoff_id"])
            self.assertEqual(from_bundle["handoff_sha256"], from_file["handoff_sha256"])
            self.assertEqual(from_bundle["checks"], from_file["checks"])

    def test_compile_tax_fixture_ast_forbidden_call(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-compile-tax-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff_path = root / "tax-handoff.json"
            handoff_path.write_text(
                json.dumps(handoff, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            loaded, handoff_sha = guard_compiler.load_handoff_source(handoff_path)
            guard_doc = guard_compiler.compile_guard(loaded, handoff_sha)
            validate(guard_doc, load(GUARD_SCHEMA))
            forbidden = next(
                check for check in guard_doc["checks"] if check["kind"] == "ast_forbidden_call"
            )
            self.assertEqual(forbidden["target"], "tax.py")
            self.assertEqual(forbidden["function"], "float")
            self.assertEqual(forbidden["rule_refs"], ["R-001"])
            self.assertEqual(forbidden["evidence_refs"], ["E-001"])
            self.assertEqual(
                [check["kind"] for check in guard_doc["checks"]],
                ["ast_forbidden_call", "command"],
            )

    def test_compile_is_stable_ignoring_generated_at(self):
        handoff = load(NEW_HANDOFF)
        handoff_sha = sha256_bytes(NEW_HANDOFF.read_bytes())
        first = guard_compiler.compile_guard(
            handoff, handoff_sha, generated_at="2026-11-30T12:00:00+08:00"
        )
        second = guard_compiler.compile_guard(
            handoff, handoff_sha, generated_at="2026-11-30T12:00:01+08:00"
        )
        first["generated_at"] = second["generated_at"] = "固定"
        self.assertEqual(
            json.dumps(first, ensure_ascii=False, indent=2, sort_keys=False),
            json.dumps(second, ensure_ascii=False, indent=2, sort_keys=False),
        )

    def test_guard_source_has_no_case_constants(self):
        source = (ROOT / "tools" / "guard.py").read_text(encoding="utf-8")
        for token in ("lab-booking", "booking.py", "app/", "create_reservation", "reservations"):
            self.assertNotIn(token, source, f"guard.py 出现案例专用常量: {token}")

    def test_run_tax_float_fails_then_decimal_passes(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-run-tax-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff_path = root / "tax-handoff.json"
            write_json(handoff_path, handoff)
            loaded, handoff_sha = guard_compiler.load_handoff_source(handoff_path)
            guard_doc = guard_compiler.compile_guard(loaded, handoff_sha)
            guard_path = root / "guard.json"
            write_json(guard_path, guard_doc)
            repo = root / "tax-repo"

            report_path = root / "report-float.json"
            code = run_guard_cli(repo, guard_path, report_path)
            self.assertEqual(code, 1)
            report = load(report_path)
            self.assertEqual(report["result"], "fail")
            self.assertEqual(report["exit_code"], 1)
            self.assertEqual(report["changed_paths"], [])
            forbidden = next(
                row for row in report["checks"] if row["kind"] == "ast_forbidden_call"
            )
            self.assertEqual(forbidden["result"], "fail")
            self.assertIn("float", forbidden["detail"])
            command = next(row for row in report["checks"] if row["kind"] == "command")
            self.assertEqual(command["result"], "skipped")
            self.assertTrue(command["command_skipped"])
            self.assertEqual(report["commands_run_by"], "hook_skipped")

            (repo / "tax.py").write_text(
                "from decimal import Decimal\n\n\ndef total(amount):\n"
                "    return Decimal(str(amount))\n",
                encoding="utf-8",
                newline="\n",
            )
            report_path = root / "report-decimal.json"
            code = run_guard_cli(repo, guard_path, report_path)
            self.assertEqual(code, 0)
            report = load(report_path)
            self.assertEqual(report["result"], "pass")
            forbidden = next(
                row for row in report["checks"] if row["kind"] == "ast_forbidden_call"
            )
            self.assertEqual(forbidden["result"], "pass")
            command = next(row for row in report["checks"] if row["kind"] == "command")
            self.assertEqual(command["result"], "skipped")
            self.assertNotEqual(command["result"], "pass")
            self.assertEqual(report["changed_paths"], ["tax.py"])

    def test_run_missing_baseline_exits_2(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-run-baseline-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff_path = root / "tax-handoff.json"
            write_json(handoff_path, handoff)
            loaded, handoff_sha = guard_compiler.load_handoff_source(handoff_path)
            guard_doc = guard_compiler.compile_guard(loaded, handoff_sha)
            guard_doc["baseline_commit"] = "0" * 40
            guard_path = root / "guard-missing-baseline.json"
            write_json(guard_path, guard_doc)
            report_path = root / "report-missing-baseline.json"
            code = run_guard_cli(root / "tax-repo", guard_path, report_path)
            self.assertEqual(code, 2)
            report = load(report_path)
            self.assertEqual(report["result"], "fail")
            self.assertEqual(report["exit_code"], 2)
            self.assertIn("基线提交不存在", report["error"])
            self.assertEqual(report["checks"], [])

    def test_run_rejects_guard_missing_protected_check(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-run-coverage-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff["current_task"]["protected_paths"] = ["tax.py"]
            handoff["current_task"]["verification"]["assertions"] = []
            guard_doc = guard_compiler.compile_guard(
                handoff, sha256_bytes(json.dumps(handoff, ensure_ascii=False).encode("utf-8"))
            )
            guard_doc["checks"] = [
                check for check in guard_doc["checks"] if check["kind"] != "protected_path"
            ]
            guard_path = root / "guard-missing-protected.json"
            write_json(guard_path, guard_doc)
            report_path = root / "report-missing-protected.json"
            code = run_guard_cli(root / "tax-repo", guard_path, report_path)
            self.assertEqual(code, 2)
            report = load(report_path)
            self.assertEqual(report["result"], "fail")
            self.assertIn("缺少受保护文件检查", report["error"])

    def test_run_protected_path_against_baseline_blob(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-run-protected-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff["current_task"]["protected_paths"] = ["tax.py"]
            handoff["current_task"]["verification"]["assertions"] = []
            handoff_sha = sha256_bytes(json.dumps(handoff, ensure_ascii=False).encode("utf-8"))
            guard_doc = guard_compiler.compile_guard(handoff, handoff_sha)
            guard_path = root / "guard-protected.json"
            write_json(guard_path, guard_doc)
            repo = root / "tax-repo"

            report_path = root / "report-protected-pass.json"
            code = run_guard_cli(repo, guard_path, report_path)
            self.assertEqual(code, 0)
            report = load(report_path)
            protected = next(
                row for row in report["checks"] if row["kind"] == "protected_path"
            )
            self.assertEqual(protected["result"], "pass")
            self.assertEqual(protected["expected_source"], "git baseline blob")

            (repo / "tax.py").write_text(
                (repo / "tax.py").read_text(encoding="utf-8") + "\n# changed\n",
                encoding="utf-8",
                newline="\n",
            )
            report_path = root / "report-protected-fail.json"
            code = run_guard_cli(repo, guard_path, report_path)
            self.assertEqual(code, 1)
            report = load(report_path)
            protected = next(
                row for row in report["checks"] if row["kind"] == "protected_path"
            )
            self.assertEqual(protected["result"], "fail")
            self.assertIn("受保护文件被改动", protected["detail"])

    def test_run_signature_mismatch_fails(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-run-signature-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff["current_task"]["verification"]["assertions"] = [
                {
                    "assertion_id": "A-001",
                    "kind": "ast_signature",
                    "target": "tax.py",
                    "function": "total",
                    "params": ["amount"],
                    "rule_refs": ["R-001"],
                    "message": "函数签名不得改变",
                }
            ]
            handoff_sha = sha256_bytes(json.dumps(handoff, ensure_ascii=False).encode("utf-8"))
            guard_doc = guard_compiler.compile_guard(handoff, handoff_sha)
            guard_path = root / "guard-signature.json"
            write_json(guard_path, guard_doc)
            repo = root / "tax-repo"

            report_path = root / "report-signature-pass.json"
            code = run_guard_cli(repo, guard_path, report_path)
            self.assertEqual(code, 0)
            signature = next(
                row for row in load(report_path)["checks"] if row["kind"] == "ast_signature"
            )
            self.assertEqual(signature["result"], "pass")

            (repo / "tax.py").write_text(
                "def total(value):\n    return float(value)\n",
                encoding="utf-8",
                newline="\n",
            )
            report_path = root / "report-signature-fail.json"
            code = run_guard_cli(repo, guard_path, report_path)
            self.assertEqual(code, 1)
            report = load(report_path)
            signature = next(
                row for row in report["checks"] if row["kind"] == "ast_signature"
            )
            self.assertEqual(signature["result"], "fail")
            self.assertIn("参数期望", signature["detail"])

    def test_run_ast_parse_error_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-run-syntax-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            guard_doc = guard_compiler.compile_guard(
                handoff, sha256_bytes(json.dumps(handoff, ensure_ascii=False).encode("utf-8"))
            )
            guard_path = root / "guard-syntax.json"
            write_json(guard_path, guard_doc)
            (root / "tax-repo" / "tax.py").write_text(
                "def total(amount:\n    return float(amount)\n",
                encoding="utf-8",
                newline="\n",
            )
            report_path = root / "report-syntax.json"
            code = run_guard_cli(root / "tax-repo", guard_path, report_path)
            self.assertEqual(code, 1)
            report = load(report_path)
            self.assertEqual(report["result"], "fail")
            forbidden = next(
                row for row in report["checks"] if row["kind"] == "ast_forbidden_call"
            )
            self.assertEqual(forbidden["result"], "fail")
            self.assertIn("AST 解析失败", forbidden["detail"])

    def test_run_regex_forbidden_blocks_and_passes(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-run-regex-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff["current_task"]["verification"]["assertions"] = [
                {
                    "assertion_id": "A-002",
                    "kind": "regex_forbidden",
                    "target": "tax.py",
                    "pattern": r"\bfloat\s*\(",
                    "rule_refs": ["R-001"],
                    "message": "禁止 float 调用",
                }
            ]
            guard_doc = guard_compiler.compile_guard(
                handoff, sha256_bytes(json.dumps(handoff, ensure_ascii=False).encode("utf-8"))
            )
            guard_path = root / "guard-regex.json"
            write_json(guard_path, guard_doc)
            repo = root / "tax-repo"

            report_path = root / "report-regex-fail.json"
            code = run_guard_cli(repo, guard_path, report_path)
            self.assertEqual(code, 1)
            regex = next(
                row for row in load(report_path)["checks"] if row["kind"] == "regex_forbidden"
            )
            self.assertEqual(regex["result"], "fail")

            (repo / "tax.py").write_text(
                "from decimal import Decimal\n\n\ndef total(amount):\n"
                "    return Decimal(str(amount))\n",
                encoding="utf-8",
                newline="\n",
            )
            report_path = root / "report-regex-pass.json"
            code = run_guard_cli(repo, guard_path, report_path)
            self.assertEqual(code, 0)
            regex = next(
                row for row in load(report_path)["checks"] if row["kind"] == "regex_forbidden"
            )
            self.assertEqual(regex["result"], "pass")

    def test_install_guard_rewrites_material_and_reruns_initial(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-install-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff["current_task"]["verification"]["assertions"] = []
            bundle = {
                "files": {
                    "handoff.json": json.dumps(handoff, ensure_ascii=False).encode("utf-8")
                }
            }
            repo = root / "tax-repo"
            materials = root / "materials"
            first = agenttransfer.install_guard(
                bundle, handoff, repo, materials, "existing", None
            )
            self.assertTrue(first["compiled"])
            self.assertFalse(first["hook"]["installed"])
            self.assertEqual(first["initial"]["result"], "pass")
            self.assertNotIn("reused", first["initial"])
            guard_path = Path(first["guard_path"])
            guard_hash = sha256_bytes(guard_path.read_bytes())
            self.assertTrue(Path(first["rules_path"]).is_file())
            self.assertTrue((materials / "rules" / "system-prompt.md").is_file())
            self.assertEqual(
                (materials / "handoff.json").read_bytes(), bundle["files"]["handoff.json"]
            )
            self.assertIsInstance(first["guard_material_writable"], bool)

            second = agenttransfer.install_guard(
                bundle, handoff, repo, materials, "existing", None
            )
            self.assertTrue(second["compiled"])
            self.assertEqual(sha256_bytes(guard_path.read_bytes()), guard_hash)
            self.assertFalse(second["initial"].get("reused"))
            self.assertEqual(second["initial"]["result"], "pass")

    def test_install_guard_compile_failure_is_not_reported_as_protected(self):
        with tempfile.TemporaryDirectory(prefix="at-phase8-install-fail-") as tmp:
            root = Path(tmp)
            handoff = build_tax_fixture(root)
            handoff["git_scene"]["baseline_commit"]["sha"] = ""
            bundle = {
                "files": {
                    "handoff.json": json.dumps(handoff, ensure_ascii=False).encode("utf-8")
                }
            }
            materials = root / "materials"
            block = agenttransfer.install_guard(
                bundle, handoff, root / "tax-repo", materials, "existing", None
            )
            self.assertFalse(block["compiled"])
            self.assertFalse(block["hook"]["installed"])
            self.assertIn("未声称已保护", block["hook"]["reason"])
            self.assertEqual(block["initial"]["result"], "not_run")
            self.assertIn("缺少基线提交", block.get("error", ""))

    def test_frozen_tests_and_data_unchanged(self):
        for relative, expected in FROZEN_HASHES.items():
            path = REPO / relative
            self.assertTrue(path.is_file(), f"缺少文件: {path}")
            self.assertEqual(sha256_bytes(path.read_bytes()), expected, f"{relative} 被修改")


if __name__ == "__main__":
    unittest.main(verbosity=2)
