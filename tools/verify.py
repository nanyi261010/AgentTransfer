"""Verify the sample end to end: schema, evidence, git scene, bundle, takeover.

Run after tools/build_sample.py, preview/export and the real apply:
    python tools/verify.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

import jsonschema

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

from at_common import (  # noqa: E402
    build_snapshot,
    canonical_json,
    patch_metadata,
    read_untracked_files,
    repo_info,
    sha256_bytes,
    status_sets,
)
from agenttransfer import read_bundle  # noqa: E402

REPO = ROOT / "sample" / "lab-booking"
OUT = ROOT / "sample" / "lab-booking-handoff"
SCHEMA = ROOT / "schema" / "handoff.v0.schema.json"
BUNDLE_SCHEMA = ROOT / "schema" / "bundle.v0.schema.json"
HANDOFF = OUT / "handoff.json"
APP_DATA = ROOT / "app" / "assets" / "data.js"
APP_PHASE2 = ROOT / "app" / "assets" / "phase2.js"
APP_PHASE3 = ROOT / "app" / "assets" / "phase3.js"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
BUNDLE_INFO = ROOT / "dist" / "bundle-info.json"
FIRST_RUN = ROOT / "dist" / "receive-report-first-run.json"
TAKEOVER = ROOT / "dist" / "takeover-result.json"
B_REPO = ROOT / "sample" / "lab-booking-b"
B_WORKTREE = ROOT / "sample" / "agenttransfer-workspaces" / "lab-booking-handoff-v0-phase2" / "worktree"

TRAE_OUT = ROOT / "sample" / "lab-booking-handoff-trae"
TRAE_HANDOFF = TRAE_OUT / "handoff.json"
TRAE_BUNDLE = ROOT / "dist" / "lab-booking-trae-to-trae.agenttransfer"
TRAE_INFO = ROOT / "dist" / "trae-bundle-info.json"
TRAE_WORKSPACE = ROOT / "sample" / "agenttransfer-workspaces" / "lab-booking-trae-to-trae-v0-phase3"
TRAE_WORKTREE = TRAE_WORKSPACE / "worktree"
TRAE_RECEIVE = TRAE_WORKSPACE / "receive-report.json"
TRAE_B_REPO = ROOT / "sample" / "lab-booking-b-trae"
ROUTES_DIR = ROOT / "dist" / "routes"
A_BASELINE = ROOT / "dist" / "phase3" / "a-baseline.json"
A_FAILURE = ROOT / "dist" / "phase3" / "a-initial-failure.txt"
VIOLATION_GATE = ROOT / "review" / "phase3" / "violation-gate.json"

PKG_ZIP = ROOT / "dist" / "desktop" / "AgentTransfer-0.4.0.zip"
PKG_INFO = ROOT / "dist" / "phase4" / "package-info.json"
PHASE4_SUMMARY = ROOT / "dist" / "phase4" / "summary.json"
PHASE4_ACCEPT = ROOT / "dist" / "phase4" / "acceptance-run3.json"
PHASE4_BROWSER = ROOT / "dist" / "phase4" / "browser-check.json"
PHASE4_VIDEO = ROOT / "dist" / "phase4" / "demo.mp4"

PKG5_ZIP = ROOT / "dist" / "desktop" / "AgentTransfer-0.4.1.zip"
PKG5_INFO = ROOT / "dist" / "phase5" / "package-info.json"
DRILL5 = ROOT / "dist" / "phase5" / "drill-same-machine.json"
OFFMACHINE5 = ROOT / "dist" / "phase5" / "off-machine-pending.json"
BROWSER5 = ROOT / "dist" / "phase5" / "browser-check.json"

PKG6_ZIP = ROOT / "dist" / "desktop" / "AgentTransfer-0.5.0.zip"
PKG6_INFO = ROOT / "dist" / "phase6" / "package-info.json"
REAL6 = ROOT / "dist" / "phase6" / "real-takeover.json"
REG6 = ROOT / "dist" / "phase6" / "host-regression.json"
RELEASE6 = ROOT / "dist" / "phase6" / "release-check.json"


def fail(msg: str):
    raise SystemExit("FAIL: " + msg)


def check(condition: bool, msg: str):
    if not condition:
        fail(msg)


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        fail(f"git {' '.join(args)} failed in {repo}: {proc.stderr}")
    return proc.stdout


def run_tests(repo: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def verify_material(handoff: dict, out_dir: Path, repo: Path, label: str) -> dict:
    """Validate one handoff directory against its source repository."""
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(handoff)

    message_index = {}
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            for msg in session["messages"]:
                message_index[(source["source_id"], session["session_id"], msg["message_id"])] = msg
    evidence_count = 0
    for rule in handoff["rules"]:
        for ref in rule["evidence_refs"]:
            key = (ref["source_id"], ref["session_id"], ref["message_id"])
            check(key in message_index, f"{label}: missing message for {ref['evidence_id']}")
            text = message_index[key]["text"]
            start, end = ref["text_span"]["start"], ref["text_span"]["end"]
            check(text[start:end] == ref["quote"],
                  f"{label}: span mismatch for {ref['evidence_id']}")
            if "role" in ref:
                check(ref["role"] == message_index[key]["role"],
                      f"{label}: role mismatch for {ref['evidence_id']}")
            evidence_count += 1

    selected_auto = selected_manual = excluded = 0
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            sel = session["selection"]
            if sel["selected"] and not sel["previewed"]:
                fail(f"{label}: selected but not previewed: {session['session_id']}")
            if sel["selected"]:
                if source["access"]["method"] == "auto_read":
                    selected_auto += 1
                else:
                    selected_manual += 1
            else:
                excluded += 1
    summary = handoff["source_and_scope"]["selection_summary"]
    check(summary["selected_session_count"] == selected_auto, f"{label}: auto count mismatch")
    check(summary["selected_manual_entry_count"] == selected_manual, f"{label}: manual count mismatch")
    check(summary["excluded_count"] == excluded, f"{label}: excluded count mismatch")

    files = handoff["manifest"]["files"]
    digest = "sha256:" + sha256_bytes(canonical_json(files))
    check(digest == handoff["manifest"]["digest"], f"{label}: manifest digest mismatch")
    for item in files:
        path = out_dir / item["path"]
        check(path.exists(), f"{label}: manifest file missing: {path}")
        data = path.read_bytes()
        check(len(data) == item["bytes"] and sha256_bytes(data) == item["sha256"],
              f"{label}: manifest hash mismatch: {item['path']}")
    check((out_dir / "schema" / "handoff.v0.schema.json").read_bytes() == SCHEMA.read_bytes(),
          f"{label}: bundled schema is stale")

    info = repo_info(repo)
    baseline = handoff["git_scene"]["baseline_commit"]["sha"]
    check(info["head"] == baseline, f"{label}: HEAD is not the handoff baseline")
    check(handoff["git_scene"]["repository"]["root_commit_sha"] in info["root_commits"],
          f"{label}: root commit not present")
    staged_patch, _ = patch_metadata(repo, cached=True)
    unstaged_patch, _ = patch_metadata(repo, cached=False)
    check(staged_patch == (out_dir / "patches" / "staged.patch").read_bytes(),
          f"{label}: staged patch mismatch")
    check(unstaged_patch == (out_dir / "patches" / "unstaged.patch").read_bytes(),
          f"{label}: unstaged patch mismatch")
    selected, _ = read_untracked_files(repo, handoff)
    for item in selected:
        check((out_dir / "selected-files" / item["path"]).read_bytes() == item["data"],
              f"{label}: selected file mismatch: {item['path']}")
    snapshot = build_snapshot(handoff, staged_patch, unstaged_patch, selected, info["root_commit_sha"])
    check(snapshot["fingerprint"] == handoff["git_scene"]["snapshot"]["fingerprint"],
          f"{label}: embedded snapshot mismatch")
    check(snapshot["fingerprint"] == handoff["manifest"]["snapshot_fingerprint"],
          f"{label}: manifest snapshot mismatch")
    print(f"ok  {label}: {len(handoff['rules'])} rules, {evidence_count} evidence, "
          f"snapshot {snapshot['fingerprint'][:18]}...")
    return snapshot


def main():
    handoff = json.loads(HANDOFF.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8"))).validate(handoff)
    print("ok  handoff schema validation")

    # Evidence spans.
    message_index = {}
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            for msg in session["messages"]:
                message_index[(source["source_id"], session["session_id"], msg["message_id"])] = msg
    evidence_count = 0
    for rule in handoff["rules"]:
        for ref in rule["evidence_refs"]:
            key = (ref["source_id"], ref["session_id"], ref["message_id"])
            check(key in message_index, f"missing message for {ref['evidence_id']}: {key}")
            text = message_index[key]["text"]
            start, end = ref["text_span"]["start"], ref["text_span"]["end"]
            check(text[start:end] == ref["quote"],
                  f"span mismatch for {ref['evidence_id']}: {text[start:end]!r} != {ref['quote']!r}")
            if "role" in ref:
                check(ref["role"] == message_index[key]["role"], f"role mismatch for {ref['evidence_id']}")
            evidence_count += 1
        if rule["status"] == "superseded":
            check(rule["superseded_by_rule_id"] in {r["rule_id"] for r in handoff["rules"]},
                  f"superseded target missing: {rule['superseded_by_rule_id']}")
    print(f"ok  {evidence_count} evidence refs resolve with exact spans")

    # Selection counts.
    selected_auto = selected_manual = excluded = 0
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            sel = session["selection"]
            if sel["selected"] and not sel["previewed"]:
                fail(f"selected but not previewed: {session['session_id']}")
            if sel["selected"]:
                if source["access"]["method"] == "auto_read":
                    selected_auto += 1
                else:
                    selected_manual += 1
            else:
                excluded += 1
    summary = handoff["source_and_scope"]["selection_summary"]
    check(summary["selected_session_count"] == selected_auto, "auto selection count mismatch")
    check(summary["selected_manual_entry_count"] == selected_manual, "manual selection count mismatch")
    check(summary["excluded_count"] == excluded, "excluded count mismatch")
    print(f"ok  selection counts: auto={selected_auto}, manual={selected_manual}, excluded={excluded}")

    # Manifest.
    files = handoff["manifest"]["files"]
    digest = "sha256:" + sha256_bytes(canonical_json(files))
    check(digest == handoff["manifest"]["digest"], "manifest digest mismatch")
    check(digest == handoff["delivery_checks"]["integrity"]["manifest_digest"], "integrity digest mismatch")
    for item in files:
        path = OUT / item["path"]
        check(path.exists(), f"manifest file missing: {path}")
        data = path.read_bytes()
        check(len(data) == item["bytes"] and sha256_bytes(data) == item["sha256"],
              f"manifest hash mismatch: {item['path']}")
    check((OUT / "schema" / "handoff.v0.schema.json").read_bytes() == SCHEMA.read_bytes(),
          "bundled schema copy is stale; rerun tools/build_sample.py")
    print(f"ok  manifest {len(files)} files, digest {digest[:20]}...")

    # Git scene and snapshot.
    info = repo_info(REPO)
    baseline = handoff["git_scene"]["baseline_commit"]["sha"]
    check(info["head"] == baseline, "sample HEAD is not the handoff baseline")
    check(info["root_commits"] and handoff["git_scene"]["repository"]["root_commit_sha"] in info["root_commits"],
          "handoff root commit not present in sample repo")
    staged_patch, _ = patch_metadata(REPO, cached=True)
    unstaged_patch, _ = patch_metadata(REPO, cached=False)
    check(staged_patch == (OUT / "patches" / "staged.patch").read_bytes(), "staged patch mismatch")
    check(unstaged_patch == (OUT / "patches" / "unstaged.patch").read_bytes(), "unstaged patch mismatch")
    selected, excluded_files = read_untracked_files(REPO, handoff)
    for item in selected:
        check((OUT / "selected-files" / item["path"]).read_bytes() == item["data"],
              f"selected file mismatch: {item['path']}")
    check(any(b"\x00" in item["data"] for item in selected), "no binary selected file to verify")
    snapshot = build_snapshot(handoff, staged_patch, unstaged_patch, selected, info["root_commit_sha"])
    check(snapshot["fingerprint"] == handoff["git_scene"]["snapshot"]["fingerprint"],
          "embedded snapshot fingerprint mismatch")
    check(snapshot["fingerprint"] == handoff["manifest"]["snapshot_fingerprint"],
          "manifest snapshot fingerprint mismatch")
    print(f"ok  git baseline {baseline[:12]}, patches, {len(selected)} selected files, snapshot")

    # data.js.
    raw = APP_DATA.read_text(encoding="utf-8")
    payload = raw.split("window.AT_DATA = ", 1)[1].rsplit(";", 1)[0]
    check(json.loads(payload) == handoff, "app/assets/data.js is stale; rerun tools/build_sample.py")
    print("ok  app/assets/data.js matches handoff.json")

    # A-side tests: regressions pass, frozen conflict tests fail by design.
    regression = subprocess.run(
        [sys.executable, "-m", "unittest", "tests.test_booking", "tests.test_booking_limits", "-q"],
        cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    check(regression.returncode == 0, "A regression tests failed:\n" + regression.stdout + regression.stderr)
    conflict = run_tests(REPO)
    check(conflict.returncode != 0, "A conflict tests should fail before takeover")
    check("FAILED (failures=2)" in (conflict.stdout + conflict.stderr),
          "unexpected A initial failure count:\n" + conflict.stdout + conflict.stderr)
    print("ok  A tests: 7 regressions pass; 2 frozen conflict tests fail as designed")

    # Bundle.
    if BUNDLE.exists():
        bundle = read_bundle(BUNDLE)
        check(bundle["handoff"]["handoff_id"] == handoff["handoff_id"], "bundle handoff_id mismatch")
        check(bundle["manifest"]["snapshot_fingerprint"] == snapshot["fingerprint"],
              "bundle snapshot fingerprint mismatch")
        check(len(bundle["selected_files"]) == len(selected), "bundle selected file count mismatch")
        names = set(bundle["files"])
        check(not any("scratch" in name for name in names), "excluded scratch file leaked into bundle")
        check(any(name.endswith(".png") for name in names), "binary selected file missing from bundle")
        check("schema/bundle.v0.schema.json" in names, "bundle schema missing")
        if BUNDLE_SCHEMA.exists():
            check(bundle["files"]["schema/bundle.v0.schema.json"] == BUNDLE_SCHEMA.read_bytes(),
                  "bundled bundle schema is stale")
        print(f"ok  bundle {BUNDLE.name}: {len(bundle['files'])} entries, sha256 {bundle['sha256'][:16]}...")
    else:
        fail("dist/lab-booking.agenttransfer missing; run export")

    # Takeover result.
    check(TAKEOVER.exists(), "dist/takeover-result.json missing; run tools/record_takeover.py")
    result = json.loads(TAKEOVER.read_text(encoding="utf-8"))
    check(result["initial_failure"]["result"] == "FAILED" and result["initial_failure"]["ran"] == 11,
          "initial failure record is wrong")
    check(result["final_tests"]["result"] == "OK" and result["final_tests"]["ran"] == 11,
          "final test record is wrong")
    check(result["final_tests"]["exit_code"] == 0, "final tests did not exit 0")
    check(result["scene"]["b_original_status_unchanged"], "B original checkout changed")
    check(all(item["unchanged"] for item in result["scene"]["frozen_tests"].values()),
          "frozen test changed during takeover")
    check(result["first_commit"]["parent"] == baseline, "first commit parent is not the baseline")
    check(len(result["first_commit"]["sha"]) == 40, "first commit SHA is malformed")
    check(result["worktree_status_after_commit"] == "", "worktree is not clean after the first commit")
    check(len(result["scene"]["restore_steps"]) == 3, "restore steps are incomplete")
    check([step["layer"] for step in result["scene"]["restore_steps"]] == ["staged", "unstaged", "untracked"],
          "restore order is not staged -> unstaged -> untracked")
    check(all(step["result"] == "pass" for step in result["scene"]["restore_steps"]),
          "a restore layer failed")
    check(result["scene"]["reopen_report"]["reused"], "reopening the same handoff did not reuse the worktree")
    materials = Path(result["materials"]["path"])
    check(materials.exists() and not materials.is_relative_to(B_REPO),
          "materials are missing or inside B's repository")
    for name in ("handoff.md", "evidence.md", "instructions.md"):
        check((materials / name).exists(), f"missing readable material: {name}")
    b_status = status_sets(B_REPO)
    b_lines = {f"{e['x']}{e['y']} {e['path']}" for e in b_status["entries"]}
    check(b_lines == set(result["scene"]["b_original_status"]), "B original status drifted after takeover")
    if B_WORKTREE.exists():
        check(git(B_WORKTREE, "rev-parse", "HEAD").strip() == result["first_commit"]["sha"],
              "worktree HEAD is not the first commit")
        check(git(B_WORKTREE, "status", "--porcelain=v1", "--untracked-files=all").strip() == "",
              "worktree is dirty after the first commit")
    check(FIRST_RUN.exists(), "dist/receive-report-first-run.json missing")
    first_run = json.loads(FIRST_RUN.read_text(encoding="utf-8"))
    check([s["layer"] for s in first_run["worktree"]["steps"]] == ["staged", "unstaged", "untracked"],
          "first-run report does not contain the three layers")
    print(f"ok  takeover: initial 2 failures -> commit {result['first_commit']['sha'][:12]} -> 11 tests OK")
    print("ok  B original checkout unchanged; materials outside repository")

    if APP_PHASE2.exists():
        text = APP_PHASE2.read_text(encoding="utf-8")
        payload = text.split("window.AT_PHASE2 = ", 1)[1].rsplit(";", 1)[0]
        page = json.loads(payload)
        check(page["bundle"]["sha256"] == bundle["sha256"], "phase2.js bundle sha mismatch")
        check(page["receive"]["result"] == "success", "phase2.js receive report is not successful")
        print("ok  app/assets/phase2.js matches the real bundle and receive report")

    # ------------------------------------------------------------------
    # Phase 3: TRAE -> TRAE handoff, bundle and route evidence.
    # ------------------------------------------------------------------
    trae_handoff = json.loads(TRAE_HANDOFF.read_text(encoding="utf-8"))
    trae_snapshot = verify_material(trae_handoff, TRAE_OUT, REPO, "TRAE handoff")
    check(trae_handoff["handoff_id"] == "lab-booking-trae-to-trae-v0-phase3",
          "TRAE handoff_id mismatch")
    check(len(trae_handoff["rules"]) == 13, "TRAE handoff should have 13 rules")
    check(sum(len(rule["evidence_refs"]) for rule in trae_handoff["rules"]) == 22,
          "TRAE handoff should have 22 evidence refs")
    real_source = next(
        source for source in trae_handoff["source_and_scope"]["sources"]
        if source["source_id"] == "trae-cn-real-phase2"
    )
    real_session = real_source["sessions"][0]
    check(real_session["session_id"] == "6b0ab3731c92e3dff0b27bbe",
          "TRAE real session ID changed")
    check(real_session["selection"]["selected"], "TRAE real session is not selected")
    check(real_session["selection"]["cutoff"]["message_id"] == "t2",
          "TRAE real session cutoff is not the phase-3 message")

    trae_bundle = read_bundle(TRAE_BUNDLE)
    trae_info = json.loads(TRAE_INFO.read_text(encoding="utf-8"))
    check(trae_bundle["handoff"]["handoff_id"] == trae_handoff["handoff_id"],
          "TRAE bundle handoff_id mismatch")
    check(trae_bundle["manifest"]["snapshot_fingerprint"] == trae_snapshot["fingerprint"],
          "TRAE bundle snapshot mismatch")
    check(trae_bundle["sha256"] == trae_info["sha256"], "TRAE bundle sha mismatch")
    check(trae_info["selection_summary"]["selected_session_count"] == 0, "TRAE bundle selected auto sessions")
    check(trae_info["selection_summary"]["selected_manual_entry_count"] == 3, "TRAE bundle manual count")
    check(len(trae_bundle["files"]) == 10, "TRAE bundle entry count mismatch")
    check(not any("scratch" in name for name in trae_bundle["files"]),
          "excluded scratch file leaked into TRAE bundle")
    check(any(name.endswith(".png") for name in trae_bundle["files"]),
          "binary selected file missing from TRAE bundle")
    print(f"ok  TRAE bundle: {len(trae_bundle['files'])} entries, sha256 {trae_bundle['sha256'][:16]}...")

    trae_receive = json.loads(TRAE_RECEIVE.read_text(encoding="utf-8"))
    check(trae_receive["result"] == "success", "TRAE receive report is not successful")
    check(trae_receive["scene"]["decision"] == "worktree", "TRAE route did not use worktree")
    check([step["layer"] for step in trae_receive["worktree"]["steps"]] == ["staged", "unstaged", "untracked"],
          "TRAE restore order mismatch")
    check(all(step["result"] == "pass" for step in trae_receive["worktree"]["steps"]),
          "TRAE restore layer failed")
    check(trae_receive["scene"]["b_original_unchanged"], "TRAE route changed B2 original checkout")
    check(not Path(trae_receive["materials"]["path"]).is_relative_to(TRAE_B_REPO),
          "TRAE materials are inside B2 repository")
    b2_status = status_sets(TRAE_B_REPO)
    b2_lines = {f"{e['x']}{e['y']} {e['path']}" for e in b2_status["entries"]}
    expected_b2 = {
        f"{e['x']}{e['y']} {e['path']}"
        for e in trae_receive["scene"]["b_original_status_before"]["entries"]
    }
    check(b2_lines == expected_b2, "B2 original status drifted after takeover")

    trae_head = git(TRAE_WORKTREE, "rev-parse", "HEAD").strip()
    check(trae_head == "ddd2102991e5f60f2a5766dc8d80a4c0661bda13",
          "TRAE takeover commit changed")
    check(git(TRAE_WORKTREE, "status", "--porcelain=v1", "--untracked-files=all").strip() == "",
          "TRAE worktree is dirty after takeover")
    trae_tests = run_tests(TRAE_WORKTREE)
    check(trae_tests.returncode == 0 and "OK" in (trae_tests.stdout + trae_tests.stderr),
          "TRAE worktree tests failed")
    for path, expected in json.loads(A_BASELINE.read_text(encoding="utf-8"))["test_hashes"].items():
        check(sha256_bytes((TRAE_WORKTREE / path).read_bytes()) == expected,
              f"TRAE frozen/public test changed: {path}")
    print(f"ok  TRAE takeover: {trae_head[:12]} -> 11 tests OK, frozen tests unchanged")

    routes_index = json.loads((ROUTES_DIR / "index.json").read_text(encoding="utf-8"))
    check(len(routes_index["routes"]) == 2, "route index should contain two routes")
    route_by_id = {route["route_id"]: route for route in routes_index["routes"]}
    check(set(route_by_id) == {"codex-to-trae", "trae-to-trae"}, "route IDs mismatch")
    check(route_by_id["codex-to-trae"]["bundle"]["sha256"] == bundle["sha256"],
          "Codex route bundle sha mismatch")
    check(route_by_id["trae-to-trae"]["bundle"]["sha256"] == trae_bundle["sha256"],
          "TRAE route bundle sha mismatch")
    check(route_by_id["codex-to-trae"]["takeover"]["first_commit"]["sha"] ==
          result["first_commit"]["sha"], "Codex route first commit mismatch")
    check(route_by_id["trae-to-trae"]["takeover"]["first_commit"]["sha"] == trae_head,
          "TRAE route first commit mismatch")
    for route in routes_index["routes"]:
        rerun = ROOT / route["independent_rerun"]["repo"]
        check(rerun.exists(), f"rerun checkout missing: {rerun}")
        check(git(rerun, "rev-parse", "HEAD").strip() == route["independent_rerun"]["commit"],
              f"{route['route_id']} rerun HEAD mismatch")
        rerun_tests = run_tests(rerun)
        check(rerun_tests.returncode == 0, f"{route['route_id']} independent rerun failed")
        check(route["independent_rerun"]["tests"]["result"] == "OK",
              f"{route['route_id']} rerun record is not OK")
        check(route["independent_rerun"]["gate"]["result"] == "pass",
              f"{route['route_id']} gate did not pass")
        check(all(item["result"] == "pass" for item in route["independent_rerun"]["gate"]["checks"]),
              f"{route['route_id']} gate has a failing check")
        check(route["review"]["result"] == "fail", f"{route['route_id']} violation was not rejected")
        check("tests:full-suite" in route["review"]["failed_checks"],
              f"{route['route_id']} violation did not fail the test gate")
        frozen = route["takeover"].get("frozen_tests", {})
        if route["route_id"] == "codex-to-trae":
            check(all(item["unchanged"] for item in frozen.values()),
                  "Codex route frozen test changed")
        else:
            check(all(item["unchanged"] for item in frozen.values()),
                  "TRAE route frozen test changed")
    print("ok  two route records: bundles, first commits, independent reruns and gate")

    baseline_record = json.loads(A_BASELINE.read_text(encoding="utf-8"))
    check(baseline_record["head"] == baseline, "A baseline HEAD mismatch")
    check(baseline_record["root_commit"] == info["root_commits"][0], "A baseline root mismatch")
    check(baseline_record["snapshot_fingerprint"] == snapshot["fingerprint"],
          "A baseline snapshot mismatch")
    check(baseline_record["initial_tests"]["exit_code"] != 0 and
          len(baseline_record["initial_tests"]["failures"]) == 2,
          "A initial failure was not frozen")
    for path, expected in baseline_record["test_hashes"].items():
        check(sha256_bytes((REPO / path).read_bytes()) == expected,
              f"A test file drifted: {path}")
    check(sha256_bytes((REPO / "data" / "reservations.json").read_bytes()) ==
          baseline_record["data_file"]["sha256"], "A history data drifted")
    check(A_FAILURE.exists() and "FAILED (failures=2)" in A_FAILURE.read_text(encoding="utf-8"),
          "A initial failure output is missing")
    print("ok  A baseline, initial failure, public/frozen tests and history data frozen")

    violation = json.loads(VIOLATION_GATE.read_text(encoding="utf-8"))
    check(violation["result"] == "fail", "violation gate did not reject the bad commit")
    check("tests:full-suite" in {item["name"] for item in violation["checks"] if item["result"] == "fail"},
          "violation gate did not name the failing test check")
    check(git(ROOT / "review" / "phase3" / "violation-repo", "rev-parse", "HEAD").strip() ==
          violation["commit"], "violation commit mismatch")
    print(f"ok  violation commit {violation['commit'][:12]} rejected by the same review gate")

    if APP_PHASE3.exists():
        text = APP_PHASE3.read_text(encoding="utf-8")
        payload = text.split("window.AT_PHASE3 = ", 1)[1].rsplit(";", 1)[0]
        page = json.loads(payload)
        check(len(page["routes"]) == 2, "phase3.js route count mismatch")
        check(page["baseline"]["snapshot_fingerprint"] == baseline_record["snapshot_fingerprint"],
              "phase3.js baseline snapshot mismatch")
        page_routes = {route["route_id"]: route for route in page["routes"]}
        check(page_routes["codex-to-trae"]["bundle"]["sha256"] == bundle["sha256"],
              "phase3.js Codex bundle mismatch")
        check(page_routes["trae-to-trae"]["bundle"]["sha256"] == trae_bundle["sha256"],
              "phase3.js TRAE bundle mismatch")
        check(page["review_gate"]["violation_result"] == "fail",
              "phase3.js violation result is not fail")
        print("ok  app/assets/phase3.js matches route records and baseline")

    # ------------------------------------------------------------------
    # Phase 4: portable desktop package, three receiver runs and evidence.
    # ------------------------------------------------------------------
    check(PKG_ZIP.exists(), "phase-4 desktop zip is missing; run build_phase4_package.py")
    package_info = json.loads(PKG_INFO.read_text(encoding="utf-8"))
    zip_sha = sha256_bytes(PKG_ZIP.read_bytes())
    check(zip_sha == package_info["zip"]["sha256"], "phase-4 zip sha mismatch")
    sidecar = PKG_ZIP.with_name(PKG_ZIP.name + ".sha256")
    check(sidecar.exists() and sidecar.read_text(encoding="utf-8").split()[0] == zip_sha,
          "phase-4 zip .sha256 sidecar mismatch")
    with zipfile.ZipFile(PKG_ZIP) as zf:
        names = zf.namelist()
        prefix = "AgentTransfer-0.4.0/"
        check(names and all(name.startswith(prefix) for name in names),
              "phase-4 zip must contain one top-level folder")
        check(len(names) == len(set(names)), "phase-4 zip has duplicate entries")
        required = {
            "AgentTransfer.html", "接手说明.md", "验收步骤.md", "handoff.agenttransfer",
            "baseline/source-baseline.json", "tools/agenttransfer.py", "tools/doctor.py",
            "tools/review_gate.py", "tools/mini_schema.py", "SHA256SUMS.txt",
        }
        check(all(prefix + name in names for name in required),
              "phase-4 zip is missing a required file")
        check(zf.read(prefix + "handoff.agenttransfer") == BUNDLE.read_bytes(),
              "packaged handoff bytes differ from dist bundle")
        html = zf.read(prefix + "AgentTransfer.html").decode("utf-8")
        check(bundle["sha256"] in html, "desktop page does not embed the real bundle sha")
        check("__AT_DATA__" not in html and "/*__AT_JS__*/" not in html,
              "desktop page template was not rendered")
        check("<script src=" not in html and 'rel="stylesheet"' not in html,
              "desktop page is not self-contained")
        manifest = json.loads(zf.read(prefix + "package-manifest.json"))
        for item in manifest["files"]:
            data = zf.read(prefix + item["path"])
            check(len(data) == item["bytes"] and sha256_bytes(data) == item["sha256"],
                  f"packaged file hash mismatch: {item['path']}")
        sums = [line for line in zf.read(prefix + "SHA256SUMS.txt").decode("utf-8").splitlines() if line.strip()]
        for line in sums:
            expected, rel = line.split("  ", 1)
            check(sha256_bytes(zf.read(prefix + rel.strip())) == expected,
                  f"SHA256SUMS mismatch: {rel}")
        guide = zf.read(prefix + "接手说明.md").decode("utf-8")
        check("五步接手" in guide and "异机" in guide, "one-page guide is incomplete")
    print(f"ok  phase-4 zip: {len(names)} entries, sha256 {zip_sha[:16]}..., self-contained HTML")

    acceptance = json.loads(PHASE4_ACCEPT.read_text(encoding="utf-8"))
    check(acceptance["result"] == "pass", "phase-4 final acceptance did not pass")
    check(all(item["result"] == "pass" for item in acceptance["checks"]),
          "phase-4 acceptance has a failing check")
    check(acceptance["first_commit"] == "bc8a96d727bad1afdcd982e93f8a3aef2b12dda5",
          "phase-4 final first commit changed")
    check(acceptance["gates"]["worktree"]["result"] == "pass"
          and acceptance["gates"]["lf-clone"]["result"] == "pass",
          "phase-4 review gate results are incomplete")
    print(f"ok  phase-4 acceptance: {len(acceptance['checks'])} checks, "
          f"commit {acceptance['first_commit'][:12]}")

    summary = json.loads(PHASE4_SUMMARY.read_text(encoding="utf-8"))
    check(summary["final_acceptance"]["result"] == "pass", "phase-4 summary acceptance mismatch")
    check(summary["browser"]["result"] == "pass", "phase-4 browser check failed")
    check(len(summary["browser"]["screenshots"]) >= 7, "phase-4 screenshots are incomplete")
    check(summary["video"]["duration_seconds"] >= 60, "phase-4 video is shorter than 60s")
    check(len(summary["runs"]) == 3, "phase-4 should record three receiver runs")
    run3 = json.loads((ROOT / "dist" / "phase4" / "records" / "run3-record.json").read_text(encoding="utf-8"))
    check(run3["download_zip_matches"] is True, "run3 did not verify the download sha")
    check(run3["first_blocker"] is None, "run3 still reports a blocker")
    check(run3["b_original_unchanged"] is True, "run3 changed B's original checkout")
    video_info = json.loads((ROOT / "dist" / "phase4" / "video-info.json").read_text(encoding="utf-8"))
    check(PHASE4_VIDEO.exists() and sha256_bytes(PHASE4_VIDEO.read_bytes()) == video_info["sha256"],
          "phase-4 video hash mismatch")
    browser = json.loads(PHASE4_BROWSER.read_text(encoding="utf-8"))
    check(browser["verified"] is True, "phase-4 browser verification failed")
    check((ROOT / "docs" / "第四阶段交付记录.md").exists(), "phase-4 delivery record missing")
    check((ROOT / "docs" / "TRAE开发证明.md").exists(), "TRAE development proof missing")
    print("ok  phase-4 evidence: 3 runs, browser, video, docs and final acceptance")
    print("ok  phase-4 limitations are recorded: same-machine simulation, off-machine human pending")

    # ------------------------------------------------------------------
    # Phase 5: repeat-apply safety, report-driven page, two review gates,
    # rebuilt release and same-machine / off-machine records.
    # ------------------------------------------------------------------
    check(PKG5_ZIP.exists(), "phase-5 desktop zip is missing; run build_phase4_package.py")
    check(PKG_ZIP.exists(), "phase-4 0.4.0 zip must be retained")
    info5 = json.loads(PKG5_INFO.read_text(encoding="utf-8"))
    sha5 = sha256_bytes(PKG5_ZIP.read_bytes())
    check(info5["package_version"] == "0.4.1", "phase-5 package version mismatch")
    check(sha5 == info5["zip"]["sha256"], "phase-5 zip sha mismatch")
    sidecar5 = PKG5_ZIP.with_name(PKG5_ZIP.name + ".sha256")
    check(sidecar5.exists() and sidecar5.read_text(encoding="utf-8").split()[0] == sha5,
          "phase-5 zip .sha256 sidecar mismatch")
    with zipfile.ZipFile(PKG5_ZIP) as zf:
        names5 = zf.namelist()
        prefix5 = "AgentTransfer-0.4.1/"
        check(names5 and all(name.startswith(prefix5) for name in names5),
              "phase-5 zip must contain one top-level folder")
        required5 = {
            "AgentTransfer.html", "接手说明.md", "验收步骤.md", "handoff.agenttransfer",
            "baseline/source-baseline.json", "tools/agenttransfer.py", "tools/doctor.py",
            "tools/review_gate.py", "tools/mini_schema.py", "SHA256SUMS.txt",
        }
        check(all(prefix5 + name in names5 for name in required5),
              "phase-5 zip is missing a required file")
        html5 = zf.read(prefix5 + "AgentTransfer.html").decode("utf-8")
        check("读取实际接收报告" in html5, "phase-5 page is missing the report picker")
        check("receive-report.json" in html5, "phase-5 page does not name receive-report.json")
        check("工作区检查（可在提交前）" in html5, "phase-5 page lost the workspace check")
        check("指定首次提交验收（提交后）" in html5, "phase-5 page lost first-commit acceptance")
        check("__AT_DATA__" not in html5 and "/*__AT_JS__*/" not in html5,
              "phase-5 page template was not rendered")
        check("<script src=" not in html5 and 'rel="stylesheet"' not in html5,
              "phase-5 page is not self-contained")
        guide5 = zf.read(prefix5 + "接手说明.md").decode("utf-8")
        check("六步接手" in guide5 and "已有接手进度" in guide5,
              "phase-5 guide does not explain repeat apply")
        accept5 = zf.read(prefix5 + "验收步骤.md").decode("utf-8")
        check("--check workspace" in accept5 and "--check first-commit" in accept5,
              "phase-5 acceptance doc does not split the two gates")
        at5 = zf.read(prefix5 + "tools/agenttransfer.py").decode("utf-8")
        check("cleanup_created_worktree" in at5 and "verify_existing_workspace" in at5
              and "acquire_apply_lock" in at5,
              "phase-5 packaged CLI does not contain the repeat-apply protection")
        gate5 = zf.read(prefix5 + "tools/review_gate.py").decode("utf-8")
        check("first-commit" in gate5 and "git archive" in gate5,
              "phase-5 packaged review gate is stale")
        manifest5 = json.loads(zf.read(prefix5 + "package-manifest.json"))
        for item in manifest5["files"]:
            data = zf.read(prefix5 + item["path"])
            check(len(data) == item["bytes"] and sha256_bytes(data) == item["sha256"],
                  f"phase-5 packaged file hash mismatch: {item['path']}")
    print(f"ok  phase-5 zip: {len(names5)} entries, sha256 {sha5[:16]}..., report picker + two gates")

    drill = json.loads(DRILL5.read_text(encoding="utf-8"))
    check(drill["mode"] == "same-machine-drill", "phase-5 drill mode must be same-machine")
    check(all(item["result"] == "pass" for item in drill["steps"]),
          "phase-5 drill has a failing step")
    check(drill["apply"]["repeat_after_commit"] == "success / 首次提交保留",
          "phase-5 drill did not preserve the commit on repeat apply")
    check(drill["apply"]["commits_ahead"] == 1, "phase-5 drill commit count mismatch")
    check(drill["first_commit"]["parent"] == [drill["first_commit"]["baseline"]],
          "phase-5 drill first-commit parent mismatch")
    check(drill["workspace_check"]["result"] == "pass", "phase-5 drill workspace check failed")
    check(drill["first_commit_acceptance"]["result"] == "pass",
          "phase-5 drill first-commit acceptance failed")
    check(drill["first_commit_acceptance"]["tests"] == "executed",
          "phase-5 drill first-commit tests were not executed")
    check(drill["independent_rerun"]["result"] == "pass", "phase-5 drill independent rerun failed")
    check(drill["zip"]["sha256"] == sha5, "phase-5 drill used a different zip")

    off = json.loads(OFFMACHINE5.read_text(encoding="utf-8"))
    check(off["mode"] == "real-person-off-machine", "off-machine record mode mismatch")
    check(off["status"] == "pending", "off-machine record must stay pending until a real person runs it")
    check(all(value is None for value in off["fields"].values()),
          "off-machine record must not contain simulated values")

    browser5 = json.loads(BROWSER5.read_text(encoding="utf-8"))
    check(browser5["passed"] is True, "phase-5 browser check failed")
    check(browser5["assertions"] and all(item["ok"] for item in browser5["assertions"]),
          "phase-5 browser check has a failing assertion")
    check(len(browser5["screenshots"]) >= 7, "phase-5 screenshots are incomplete")
    check(browser5["applied_report"]["repeat"] is True, "phase-5 browser used a non-repeat report")
    check(browser5["applied_report"]["commits_ahead"] == 1,
          "phase-5 browser report did not include the preserved commit")
    check((ROOT / "docs" / "第五阶段修复与发布记录.md").exists(),
          "phase-5 delivery record missing")
    print("ok  phase-5 evidence: drill, browser, report paths and separate off-machine pending record")

    # ------------------------------------------------------------------
    # Phase 6: local host + UI wiring, B flow, repeat-open, A preview/export,
    # release retest and failure regressions.
    # ------------------------------------------------------------------
    check(PKG6_ZIP.exists(), "phase-6 desktop zip is missing; run build_phase6_package.py")
    check(PKG5_ZIP.exists(), "phase-5 0.4.1 zip must be retained")
    info6 = json.loads(PKG6_INFO.read_text(encoding="utf-8"))
    sha6 = sha256_bytes(PKG6_ZIP.read_bytes())
    check(info6["package_version"] == "0.5.0", "phase-6 package version mismatch")
    check(sha6 == info6["zip"]["sha256"], "phase-6 zip sha mismatch")
    sidecar6 = PKG6_ZIP.with_name(PKG6_ZIP.name + ".sha256")
    check(sidecar6.exists() and sidecar6.read_text(encoding="utf-8").split()[0] == sha6,
          "phase-6 zip .sha256 sidecar mismatch")
    with zipfile.ZipFile(PKG6_ZIP) as zf:
        names6 = zf.namelist()
        prefix6 = "AgentTransfer-0.5.0/"
        check(names6 and all(name.startswith(prefix6) for name in names6),
              "phase-6 zip must contain one top-level folder")
        required6 = {
            "AgentTransfer.html", "启动接手.cmd", "检查环境.cmd", "接手说明.md", "验收步骤.md",
            "handoff.agenttransfer", "ui/index.html", "ui/base.css", "ui/host.css", "ui/host.js",
            "tools/agenttransfer_host.py", "tools/agenttransfer.py", "tools/review_gate.py",
            "baseline/source-baseline.json", "baseline/agenttransfer-lab-booking.bundle",
            "a-sample/repo/.git/HEAD", "a-sample/handoff.json", "package-manifest.json", "SHA256SUMS.txt",
        }
        check(all(prefix6 + name in names6 for name in required6),
              "phase-6 zip is missing a required file")
        ui6 = zf.read(prefix6 + "ui/host.js").decode("utf-8")
        for action in (
            'bundle/open', 'receive/plan', 'receive/apply', 'receive/continue',
            'materials/read', 'open/trae', 'accept/workspace', 'accept/first-commit',
            'send/preview', 'send/export',
        ):
            check(action in ui6, f"phase-6 UI does not call {action}")
        index6 = zf.read(prefix6 + "ui/index.html").decode("utf-8")
        check("__AT_TOKEN__" in index6, "phase-6 served page lost the per-run token placeholder")
        check("打开任意有效交接包" in index6 and "发送端预览与导出" in index6,
              "phase-6 UI is missing the B/A workbench")
        check("工作区检查（可在提交前）" in index6 and "指定首次提交验收（提交后）" in index6,
              "phase-6 UI is missing the separate acceptance gates")
        root6 = zf.read(prefix6 + "AgentTransfer.html").decode("utf-8")
        check("ui/host.js" in root6 and "启动接手.cmd" in root6,
              "phase-6 offline page does not point to the launcher")
        host6 = zf.read(prefix6 + "tools/agenttransfer_host.py").decode("utf-8")
        for marker in ("127.0.0.1", "token_urlsafe", "build_receive_plan", "dialog/file", "receive/apply"):
            check(marker in host6, f"phase-6 host is missing {marker}")
        cli6 = zf.read(prefix6 + "tools/agenttransfer.py").decode("utf-8")
        check("build_receive_plan" in cli6 and "cmd_plan" in cli6,
              "phase-6 packaged CLI is missing the read-only plan command")
        manifest6 = json.loads(zf.read(prefix6 + "package-manifest.json"))
        for item in manifest6["files"]:
            data = zf.read(prefix6 + item["path"])
            check(len(data) == item["bytes"] and sha256_bytes(data) == item["sha256"],
                  f"phase-6 packaged file hash mismatch: {item['path']}")
    print(f"ok  phase-6 zip: {len(names6)} entries, sha256 {sha6[:16]}..., host + UI + A sample")

    real6 = json.loads(REAL6.read_text(encoding="utf-8"))
    check(len(real6["commit"]) == 40, "phase-6 real takeover commit is not a full SHA")
    check(real6["parent"] == info6["baseline"]["head"],
          "phase-6 real takeover parent is not the frozen baseline")
    check(real6["tests"]["after"].startswith("Ran 11 tests / OK"),
          "phase-6 real takeover tests did not pass")
    check(real6["workspace_check"]["result"] == "pass", "phase-6 workspace check failed")
    check(real6["first_commit_check"]["result"] == "pass", "phase-6 first-commit check failed")
    check(real6["b_original_unchanged"] is True, "phase-6 takeover changed B's original checkout")
    check("没有伪造" in real6["session_note"], "phase-6 session note must state the session limit")

    reg6 = json.loads(REG6.read_text(encoding="utf-8"))
    check(reg6["automated_suite"]["result"] == "OK" and reg6["automated_suite"]["tests"] >= 5,
          "phase-6 host regression suite did not pass")
    check(any("损坏包" in case for case in reg6["automated_cases"]),
          "phase-6 regressions lost the corrupt-bundle case")
    check(any("并发 apply" in case for case in reg6["automated_cases"]),
          "phase-6 regressions lost the single-flight case")
    check(reg6["a_flow"]["reopened_by_b"] is True, "phase-6 A export was not reopened by B")

    release6 = json.loads(RELEASE6.read_text(encoding="utf-8"))
    check(release6["zip_sha256"] == sha6, "phase-6 release retest used a different zip")
    check(release6["extracted"]["doctor_ok"] is True, "phase-6 extracted release failed doctor")
    check(release6["flow"]["bundle_open"] is True and release6["flow"]["apply_status"] == "success",
          "phase-6 extracted release did not complete the B apply")
    check(release6["flow"]["workspace_check_before"] is False,
          "phase-6 extracted release must report the pre-fix workspace test failure honestly")
    check(release6["flow"]["repeat_decision"] == "existing_progress",
          "phase-6 extracted release did not continue an existing takeover")
    check(release6["flow"]["first_commit_check"] == "pass",
          "phase-6 extracted release first-commit acceptance failed")
    check(release6["flow"]["a_export_status"] == "exported" and release6["flow"]["a_reopened_by_b"] is True,
          "phase-6 extracted release A preview/export failed")
    check(release6["flow"]["open_trae"] is True, "phase-6 extracted release did not open TRAE")
    check(release6["takeover"]["parent"] == info6["baseline"]["head"],
          "phase-6 release takeover parent mismatch")
    check((ROOT / "docs" / "第六阶段本地界面联通记录.md").exists(),
          "phase-6 delivery record missing")
    print("ok  phase-6 evidence: release retest, real takeover, repeat-open, A flow and failures")

    for script in (
        "test_phase6_host.py",
        "test_phase5_apply_safety.py",
        "test_phase5_review_gate.py",
        "test_phase5_delivery.py",
        "test_phase2_edges.py",
        "test_phase4_delivery.py",
    ):
        proc = subprocess.run(
            [sys.executable, str(TOOLS / script), "-q"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        check(proc.returncode == 0, f"{script} failed:\n{proc.stdout[-2000:]}{proc.stderr[-2000:]}")
    print("ok  regressions: phase-6 host, phase-5 apply/gate/delivery, phase-2 edges, phase-4 delivery")

    print("\nALL CHECKS PASSED")


if __name__ == "__main__":
    main()
