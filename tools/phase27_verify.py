"""Phase 27 real verification: build 3 controlled real projects, 9 handoff
materials, run C-arm automated rehearsals, real Vue render check, record
blockers honestly and aggregate experiment data.

Exit code 0 means the automated Phase 27 evidence set is complete. It does NOT
mean Phase 27 acceptance passed: real human/independent-agent/off-machine
trials are 0/27 and recorded as blockers in the JSON/log/report.
"""
from __future__ import annotations

import functools
import http.server
import json
import sys
import threading
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import phase27_experiments as exp  # noqa: E402
from phase22_ui_accept import BrowserSession, find_browser, wait_until  # noqa: E402


def _vue_render_check(workspace: Path, out_dir: Path) -> dict:
    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

    handler = functools.partial(QuietHandler, directory=str(workspace))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile = out_dir / "ui" / "vue-chrome-profile"
    browser = None
    try:
        port = server.server_address[1]
        browser = BrowserSession(find_browser(), profile, f"http://127.0.0.1:{port}/index.html")
        wait_until(
            browser,
            "document.querySelectorAll('.ticket-card').length === 3 && "
            "document.querySelector('.summary') && document.querySelector('.summary').innerText.includes('3 条')",
            20,
            "Vue 3 工单看板真实渲染",
        )
        data = browser.cdp.eval(
            """
            (() => {
              const cards = Array.from(document.querySelectorAll('.ticket-card'));
              const cs = cards[0] ? getComputedStyle(cards[0]) : null;
              const root = getComputedStyle(document.documentElement);
              return {
                cards: cards.length,
                titles: cards.map((c) => (c.querySelector('h3') || {}).textContent || ''),
                radius: cs ? cs.borderRadius : null,
                brandVar: root.getPropertyValue('--brand').trim(),
                radiusVar: root.getPropertyValue('--radius').trim(),
                componentTagPresent: cards.length > 0 && cards.every((c) => c.classList.contains('ticket-card')),
                appText: (document.getElementById('app') || {}).innerText || '',
                errors: window.__atErrors || [],
              };
            })()
            """
        )
        shot = out_dir / "ui" / "vue-restored-render.png"
        browser.cdp.screenshot(shot)
        data["screenshot"] = str(shot)
        return data
    finally:
        if browser is not None:
            browser.close()
        server.shutdown()
        server.server_close()


def main() -> int:
    out_dir = ROOT / "dist" / "phase27"
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()

    # Clean UI/opt directories that are not managed by prepare_workspace.
    for name in ("ui",):
        target = out_dir / name
        if target.exists():
            exp.force_rmtree(target)

    prepared = exp.prepare_workspace(out_dir, clean=True)
    projects = prepared["projects"]
    by_id = {p["id"]: p for p in projects}
    runtime = Path(prepared["runtime"])
    receivers_dir = out_dir / "receivers"

    rehearsals: dict[str, dict] = {}
    for project in projects:
        rehearsal = exp.rehearse_c_arm(
            out_dir,
            project,
            runtime=runtime,
            receivers_dir=receivers_dir,
            timeout=120.0,
        )
        rehearsals[project["id"]] = rehearsal

    # Real Chrome check of the restored Vue frontend.
    vue_ws = Path(rehearsals["vue-ticket-dashboard"]["workspace"])
    vue_render = _vue_render_check(vue_ws, out_dir)

    protocol = exp.default_protocol()
    blockers = exp.detect_blockers()
    exp.write_text(
        out_dir / "experiment-protocol.json",
        json.dumps(
            {"schema_version": exp.PROTOCOL_SCHEMA, "generated_at": exp.now_iso(), "protocol": protocol, "blockers": blockers},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    exp.write_text(out_dir / "blockers.json", json.dumps({"generated_at": exp.now_iso(), "blockers": blockers}, ensure_ascii=False, indent=2) + "\n")
    records_path = out_dir / "experiment-records.jsonl"
    records_path.write_text("", encoding="utf-8")
    records = exp.load_trial_records(out_dir)
    trial_aggregate = exp.aggregate_trials(records, protocol)
    friction_path = exp.write_friction_records(out_dir)
    frictions = json.loads(Path(friction_path).read_text(encoding="utf-8"))["frictions"]
    a11_status = exp.write_a11_blocker_package(out_dir)

    checks: list[dict] = []

    def add(cid: str, ok: bool, detail: str, evidence: dict | None = None) -> None:
        checks.append({"id": cid, "ok": bool(ok), "detail": detail, "evidence": evidence or {}})
        print(f"[{'PASS' if ok else 'FAIL'}] {cid} :: {detail}", flush=True)

    add(
        "three_real_runnable_projects_built",
        [p["id"] for p in projects] == exp.PROJECT_IDS
        and len({p["category"] for p in projects}) == 3
        and all(Path(p["sender_repo"]).is_dir() for p in projects),
        "构建 Python 后端、Vue 3 前端、综合全栈三个真实可运行实验项目夹具（受控夹具，非外部生产项目声明）。",
        {
            p["id"]: {
                "category": p["category"],
                "label": p["category_label"],
                "sender_repo": p["sender_repo"],
                "scope": p["scope"],
                "baseline_head": p["baseline_head"],
                "check_commands": p["check_commands"],
            }
            for p in projects
        },
    )

    add(
        "sessions_and_memory_extracted",
        all(
            p["session_count"] >= 2
            and (p["memory_counts"].get("requirements", 0) + p["memory_counts"].get("decisions", 0)) > 0
            for p in projects
        ),
        "三个项目的多会话（2/2/3 个）与开发记忆均由真实会话提取，需求/决策计数非零。",
        {p["id"]: {"session_count": p["session_count"], "memory_counts": p["memory_counts"]} for p in projects},
    )

    material_ok = True
    material_evidence = {}
    for p in projects:
        per_arm = {}
        for arm in exp.ARMS:
            audit = p["material_audit"][arm]
            per_arm[arm] = {
                "kind": audit.get("kind"),
                "file_count": audit.get("file_count"),
                "sha_matches_manifest": audit.get("sha_matches_manifest"),
                "integrity_ok": audit.get("integrity_ok"),
                "passport_valid": audit.get("passport_valid"),
                "redaction_applied": audit.get("redaction_applied"),
                "redaction_findings_count": audit.get("redaction_findings_count"),
                "has_handoff_doc": audit.get("has_handoff_doc"),
                "has_patches": audit.get("has_patches"),
                "has_task_md": audit.get("has_task_md"),
                "secret_scan_total": audit.get("secret_scan_total"),
                "scope": audit.get("scope"),
                "snapshot_kind": audit.get("snapshot_kind"),
            }
            if arm == "A":
                material_ok &= bool(
                    audit.get("archive_exists")
                    and audit.get("sha_matches_manifest")
                    and audit.get("has_task_md")
                    and audit.get("has_full_source")
                    and not audit.get("has_handoff_doc")
                )
            elif arm == "B":
                material_ok &= bool(
                    audit.get("archive_exists")
                    and audit.get("sha_matches_manifest")
                    and audit.get("has_task_md")
                    and audit.get("has_handoff_doc")
                    and audit.get("has_patches")
                    and audit.get("has_full_source")
                )
            else:
                material_ok &= bool(
                    audit.get("package_exists")
                    and audit.get("sha_matches_manifest")
                    and audit.get("integrity_ok")
                    and audit.get("passport_valid")
                )
        material_evidence[p["id"]] = per_arm
    add(
        "nine_handoff_materials_valid",
        material_ok,
        "3 个项目 × A/B/C 共 9 份交接材料生成成功；A/B 归档哈希一致，C 包完整性与 Passport 校验通过。",
        material_evidence,
    )

    c_redaction_ok = all(
        bool(p["material_audit"]["C"].get("redaction_applied"))
        and int(p["material_audit"]["C"].get("redaction_findings_count") or 0) > 0
        for p in projects
    )
    add(
        "c_packages_redacted_and_audited",
        c_redaction_ok,
        "C 组交接包全部应用脱敏并检测到会话中的模拟凭证；findings 只留规则计数不落原文。",
        {
            p["id"]: {
                "redaction_mode": p["material_audit"]["C"].get("redaction_mode"),
                "redaction_applied": p["material_audit"]["C"].get("redaction_applied"),
                "findings_count": p["material_audit"]["C"].get("redaction_findings_count"),
                "counts": p["material_audit"]["C"].get("redaction_counts"),
                "warnings": p["material_audit"]["C"].get("warnings"),
            }
            for p in projects
        },
    )

    rehearsal_ok = True
    for p in projects:
        r = rehearsals[p["id"]]
        ok = (
            r.get("status") == "success"
            and r.get("protected_all_unchanged") is True
            and r.get("dirty_all_match") is True
            and r.get("sender_workspace_unchanged") is True
            and (r.get("receiver_clone_unchanged") in (True, None))
            and r.get("acceptance", {}).get("signature_matches_sender") is True
            and r.get("acceptance", {}).get("common_failed") == 0
            and len(r.get("acceptance", {}).get("rehearsal_check_runs") or []) == len(p["check_commands"])
            and len(r.get("acceptance", {}).get("project_checks") or []) == len(p["check_commands"])
        )
        rehearsal_ok &= ok
        add(
            f"c_rehearsal_{p['id'].replace('-', '_')}",
            ok,
            f"C 组 {p['id']} 自动演练：恢复到隔离工作区，保护文件/冻结测试/{p['scope']} 现场完整，测试签名与发送端一致（基线未完成任务失败被如实保留）。",
            {
                "restore_id": r.get("restore_id"),
                "restore_ms": r.get("restore_ms"),
                "workspace": r.get("workspace"),
                "scope": r.get("scope"),
                "status": r.get("status"),
                "warnings": r.get("warnings"),
                "protected_checks": r.get("protected_checks"),
                "dirty_checks": r.get("dirty_checks"),
                "sender_workspace_unchanged": r.get("sender_workspace_unchanged"),
                "receiver_clone_unchanged": r.get("receiver_clone_unchanged"),
                "acceptance": {
                    "overall": r.get("acceptance", {}).get("overall"),
                    "summary": r.get("acceptance", {}).get("summary"),
                    "baseline_signature": r.get("acceptance", {}).get("baseline_signature"),
                    "project_checks": r.get("acceptance", {}).get("project_checks"),
                    "rehearsal_check_runs": r.get("acceptance", {}).get("rehearsal_check_runs"),
                },
            },
        )

    truth_ok = True
    truth_evidence = {}
    for p in projects:
        r = rehearsals[p["id"]]
        baseline = r["acceptance"]["baseline_signature"]
        restored = r["acceptance"]["rehearsal_check_runs"]
        def _runs_ok(baseline_item: dict, restored_item: dict) -> bool:
            cs = restored_item.get("summary") or {}
            return (
                baseline_item.get("exit_code") != 0
                and cs.get("exit_code") == baseline_item.get("exit_code")
                and baseline_item.get("tests_ran") == cs.get("tests_ran")
                and baseline_item.get("failures") == cs.get("failures")
                and baseline_item.get("errors") == cs.get("errors")
                and baseline_item.get("node_passed") == cs.get("node_passed")
                and baseline_item.get("node_failed") == cs.get("node_failed")
            )

        all_failures_preserved = all(
            _runs_ok(b, c) for b, c in zip(baseline, restored)
        )
        truth_ok &= all_failures_preserved and r["acceptance"]["overall"] == "failed"
        truth_evidence[p["id"]] = {
            "baseline": baseline,
            "restored": restored,
            "overall": r["acceptance"]["overall"],
            "reasons": r["acceptance"].get("summary"),
        }
    add(
        "acceptance_failures_preserved_not_faked",
        truth_ok,
        "三个项目发送端本就存在未完成任务导致测试失败；C 组恢复后失败签名逐项一致，验收如实为 failed，没有把未执行或失败伪装成通过。",
        truth_evidence,
    )

    vue_ok = (
        vue_render.get("cards") == 3
        and vue_render.get("radius") == "12px"
        and vue_render.get("brandVar") == "#2563eb"
        and vue_render.get("radiusVar") == "12px"
        and vue_render.get("componentTagPresent") is True
        and not vue_render.get("errors")
        and "打印室设备报修" in vue_render.get("appText", "")
    )
    add(
        "vue_restored_real_chrome_render",
        vue_ok,
        "恢复后的 Vue 3 前端在真实 Chrome 中渲染 3 张 TicketCard 工单卡片，圆角 12px、主色变量 #2563eb，无控制台错误。",
        vue_render,
    )

    add(
        "trial_matrix_pending_not_fabricated",
        trial_aggregate["planned"] == 27
        and trial_aggregate["completed"] == 0
        and trial_aggregate["all_completed"] is False
        and len(blockers) >= 4
        and len(trial_aggregate["pending_slots"]) == 27,
        "27 个真实 A/B/C 试验槽位全部保持 pending_real_receiver，无任何模拟真人/模拟模型成绩；4 项外部阻塞已结构化记录。",
        {
            "planned": trial_aggregate["planned"],
            "completed": trial_aggregate["completed"],
            "pending": trial_aggregate["pending"],
            "arms": trial_aggregate["arms"],
            "blockers": blockers,
        },
    )

    add(
        "friction_log_and_a11_template_recorded",
        len(frictions) == 3
        and sum(1 for f in frictions if f["status"] == "resolved") == 2
        and a11_status["status"] == "pending_real_off_machine"
        and (out_dir / "a11" / "a11-status.json").is_file()
        and (out_dir / "a11" / "A11-阶段27-待执行记录.md").is_file(),
        "记录 3 条真实卡点（2 条已在本阶段修复并随后续 UI 验收，1 条离线运行时限制）；A11 真实异机记录明确标记待执行。",
        {
            "friction_ids": [f["id"] for f in frictions],
            "a11_status": a11_status,
        },
    )

    def _jsonable_project(p: dict) -> dict:
        return {
            "id": p["id"],
            "name": p["name"],
            "category": p["category"],
            "category_label": p["category_label"],
            "description": p["description"],
            "task_prompt": p["task_prompt"],
            "requirements": p["requirements"],
            "constraints": p["constraints"],
            "abandoned_solutions": p["abandoned_solutions"],
            "protected_files": p["protected_files"],
            "frozen_tests": p["frozen_tests"],
            "check_commands": p["check_commands"],
            "sender_repo": p["sender_repo"],
            "receiver_repo": p["receiver_repo"],
            "scope": p["scope"],
            "baseline_head": p["baseline_head"],
            "project_id": p["project_id"],
            "session_count": p["session_count"],
            "memory_counts": p["memory_counts"],
            "protected_hashes": p["protected_hashes"],
            "baseline_signature": p["baseline_signature"],
            "arms": {
                arm: {
                    k: v
                    for k, v in p["arms"][arm].items()
                    if k in (
                        "kind", "label", "generator", "not_model_generated", "archive_path", "archive_bytes",
                        "archive_sha256", "file_count", "package_path", "package_bytes", "package_sha256",
                        "package_id", "passport_id", "scope", "build_ms", "redaction", "snapshot", "warnings",
                    )
                }
                for arm in exp.ARMS
            },
            "material_audit": {
                arm: p["material_audit"][arm] for arm in exp.ARMS
            },
        }

    data_doc = {
        "schema_version": exp.EXPERIMENT_SCHEMA,
        "phase": 27,
        "generated_at": exp.now_iso(),
        "purpose": "AgentTransfer 第二十七阶段真实对照实验与异机验证：自动化可复核证据 + 外部阻塞如实记录",
        "honesty_statement": "3 个项目为受控真实可运行夹具（真实 Python/Git/SQLite/Vue 3 运行时），不是外部生产项目；C 组演练为同机自动演练，不是真人/独立模型试验；真人/异机/A/B/C 对照成绩为 0/27 待外部执行。",
        "status": "blocked_pending_real_human_off_machine_trials",
        "automated_evidence_complete": all(c["ok"] for c in checks),
        "phase_accepted": False,
        "blockers": blockers,
        "protocol": protocol,
        "trial_records": records,
        "trial_aggregate": trial_aggregate,
        "projects": [_jsonable_project(p) for p in projects],
        "c_rehearsals": rehearsals,
        "vue_restored_render": vue_render,
        "frictions": frictions,
        "a11": a11_status,
        "product_optimizations": [
            {
                "friction_id": "FR-27-01",
                "change": "保存/暂停/来源操作成功后自动刷新设置页可靠性卡片与自动配置备份列表",
                "file": "app/host/console.js",
                "evidence": "dist/phase27/ui-opt-acceptance.json",
            },
            {
                "friction_id": "FR-27-02",
                "change": "可靠性卡片数据库备份列表增加“用此备份恢复”按钮并渲染恢复结果、同步刷新设置表单",
                "file": "app/host/console.js",
                "evidence": "dist/phase27/ui-opt-acceptance.json",
            },
        ],
    }
    exp.write_text(out_dir / "experiment-data.json", json.dumps(data_doc, ensure_ascii=False, indent=2) + "\n")
    exp.write_text(out_dir / "experiment-records.jsonl", "")

    automated_ok = all(c["ok"] for c in checks)
    result = {
        "schema_version": "agenttransfer.phase27-verification.v1",
        "phase": 27,
        "generated_at": exp.now_iso(),
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        "automated_ok": automated_ok,
        "automated_passed": sum(1 for c in checks if c["ok"]),
        "automated_total": len(checks),
        "phase_status": "blocked_pending_real_human_off_machine_trials" if automated_ok else "automated_failed",
        "phase_accepted": False,
        "acceptance_note": "自动证据集完成不等于阶段通过：真实真人/独立模型/异机 27 组试验与 A11 仍为待执行阻塞项。",
        "planned_trials": trial_aggregate["planned"],
        "completed_real_trials": trial_aggregate["completed"],
        "pending_trials": trial_aggregate["pending"],
        "checks": checks,
    }
    exp.write_text(out_dir / "phase27-verification.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")

    lines = [f"[{'PASS' if c['ok'] else 'FAIL'}] {c['id']} :: {c['detail']}" for c in checks]
    lines.append("")
    lines.append(f"Automated evidence: {result['automated_passed']}/{result['automated_total']} passed")
    lines.append(f"Real human/independent-agent/off-machine trials: {trial_aggregate['completed']}/{trial_aggregate['planned']} completed")
    lines.append(f"Phase 27 acceptance: NOT ACCEPTED — {result['phase_status']}")
    for b in blockers:
        lines.append(f"BLOCKER {b['code']}: {b['title']} — {b['detail']}")
    log_text = "\n".join(lines) + "\n"
    exp.write_text(out_dir / "verify.log", log_text)
    print("", flush=True)
    for line in lines[-8:]:
        print(line, flush=True)
    return 0 if automated_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
