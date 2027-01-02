# AgentTransfer

<p align="center">
  <strong>Local-first Project & Session Handoff Cabin for AI Coding Agents</strong><br>
  Move an in-progress coding task across <b>Claude Code ↔ Codex ↔ Cursor ↔ Antigravity ↔ TRAE</b> (or across machines and teammates) — preserving uncommitted Git state, architectural rules, and verified evidence inside an isolated <code>git worktree</code> without blowing up your context window.
</p>

<p align="center">
  <a href="./README.md">简体中文</a> ·
  <a href="./docs/HANDOFF_SPEC.md">Agent Passport Spec</a> ·
  <a href="./docs/PassportMCP使用说明.md">Passport MCP Guide</a> ·
  <a href="./LICENSE">MIT License</a>
</p>

---

## The Problem

When you are halfway through building a feature with an AI coding agent and hit a rate limit, switch tools (**Claude Code ↔ Codex ↔ Cursor ↔ Antigravity ↔ TRAE**), move from a desktop PC to a laptop, or hand the task to a teammate:

- **Copy-pasting a 50-page transcript** floods the new context window with sub-agent noise and risks leaking `.env` secrets or tokens.
- **Pushing only a `git diff` or an LLM-written `handoff.md`** loses uncommitted untracked files, silently drops negative constraints ("do NOT touch frozen tests", "we tried approach X and abandoned it"), and gives you zero integrity guarantees.

**AgentTransfer** solves this locally with **zero cloud uploads by default**:
1. **Extract & Denoise**: Reads local session stores across Codex (`state_5.sqlite` + `.jsonl`/`.zst`), Claude Code / Desktop (`JSONL` + real host path resolution), Cursor (`cursorDiskKV` primary-key range queries + `workspaceStorage`), Google Antigravity (`conversation_summaries.db` + `transcript_full.jsonl` backfill), and TRAE (Hooks capture), filtering out background sub-agent clutter.
2. **Redact & Package**: Redacts secrets/tokens deterministically, captures staged/unstaged/untracked code changes, and builds a SHA-256 verified **Agent Passport** (`agentpassport.v0`).
3. **Budget & Isolate**: Verifies the package read-only, compiles a lean startup entrypoint (`AGENTTRANSFER_HANDOFF.md`) under a **default 8,000-token budget** (`agenttransfer.context-plan.v1`), restores the code into an **isolated `git worktree`** (never polluting your original repo), and exposes the full segmented `history/` on demand via an embedded **MCP Server**.

> **Engineering Honesty (`full_agent_transfer = false`)**: AgentTransfer never claims "lossless native window cloning." Unexportable layers (model KV cache, host system prompts, environment variable values, unrecorded tool calls) are explicitly reported in a first-screen **Missing Manifest**.

---

## Visual Walkthrough

1. **Read-only Preflight & 8k Context Compression** (`12.9k → 3.5k tokens`, extracted rules & decisions, redaction audit, `worktree` strategy):
   ![Inspect Summary](docs/assets/showcase-02-inspect-budget.jpg)

2. **Target Host Selection & Isolated Worktree Setup** (TRAE, Claude Code, Cursor, Antigravity Workspaces, Experimental Codex Thread, or Materials-Only):
   ![Target Selection](docs/assets/showcase-03-targets-worktree.png)

3. **Immediate First-Turn Continuity in TRAE** (isolated `worktree`, zero original repo pollution):
   ![TRAE Worktree Resume](docs/assets/showcase-04-trae-resume.png)

---

## Quick Start

### From Source (Zero Third-Party Python Dependencies)

Requires **Python 3.10+** and **Git 2.x**. Built entirely on the Python standard library — no `pip install` needed.

```bash
git clone https://github.com/nanyi261010/AgentTransfer.git
cd AgentTransfer

# Launch the local desktop workbench (binds 127.0.0.1 with a per-run session token)
python tools/agenttransfer_host.py
```

Click **"Load Sample Agent Passport" (载入示例交接包)** on the Receive tab to test the full read-only inspection, token budgeting, and isolated `git worktree` recovery flow using a built-in sandbox repo.

### Run as an MCP Server

```bash
python tools/passport_mcp.py --passport /path/to/your-passport
```

Exposes standard `stdio` JSON-RPC 2.0 tools (`passport_get_context`, `passport_overview`, `passport_list_turns`, `passport_search`, `passport_read_file`, and explicit `agenttransfer_capture`) so any MCP-capable coding agent can page through archived history without bloating its initial prompt.

### Run the Test Suite

```bash
PYTHONUTF8=1 python -m unittest \
  tools/test_phase31_antigravity.py \
  tools/test_phase31_cursor.py \
  tools/test_zstd_backend.py \
  tools/test_s7_4_claude_agent_sessions.py \
  tools/test_phase20_trae_hooks.py \
  tools/test_phase26_reliability.py \
  tools/test_phase29_context_budget.py \
  tools/test_phase29_targets.py \
  tools/test_phase30_usability.py -v
```

---

## License

Released under the **[MIT License](./LICENSE)**.  
Bundled Windows Zstandard binary (`tools/zstd/zstd.exe`) is distributed under its original **BSD-3-Clause** license (`tools/zstd/LICENSE`).
