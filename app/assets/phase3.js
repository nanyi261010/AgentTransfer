window.AT_PHASE3 = {
  "generated_at": "2026-11-29T15:46:01+08:00",
  "baseline": {
    "head": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
    "root_commit": "aa99846c5dc4b25907805d4d58cdf94b4cf670f9",
    "snapshot_fingerprint": "sha256:15dff035a5e025990c7231fed20ea9022ec918ff39814ff35e113f1cf3575e00",
    "initial_tests": {
      "command": "python -m unittest discover -s tests -q",
      "cwd": "D:\\Projects\\AgentTransfer\\sample\\lab-booking",
      "exit_code": 1,
      "ran": 11,
      "result": "FAILED",
      "failures": [
        "FAIL: test_approved_history_blocks_overlap (test_booking_conflict.BookingConflictTest.test_approved_history_blocks_overlap)",
        "FAIL: test_overlapping_same_instrument_is_rejected (test_booking_conflict.BookingConflictTest.test_overlapping_same_instrument_is_rejected)"
      ],
      "output_tail": "    with self.assertRaises(BookingError):\n         ~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^\nAssertionError: BookingError not raised\n\n----------------------------------------------------------------------\nRan 11 tests in 0.054s\n\nFAILED (failures=2)",
      "full_output": "D:\\Projects\\AgentTransfer\\dist\\phase3\\a-initial-failure.txt"
    },
    "test_hashes": {
      "tests/test_booking.py": "51c4d36c7726ad13ea07a3df58449d394af2da7efac99027ab02d0b6c7183603",
      "tests/test_booking_limits.py": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
      "tests/test_booking_conflict.py": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc"
    },
    "data_file": {
      "path": "data/reservations.json",
      "sha256": "cf75eb39cbec69d7f7093eb9c6c6fccee880bc037db950f9b190c4ac70739128"
    }
  },
  "routes": [
    {
      "route_id": "codex-to-trae",
      "label": "Codex → TRAE（第二阶段已跑通）",
      "source": {
        "tool": "Codex 桌面端",
        "version": "26.1120.6357.0",
        "distribution": "international",
        "mode": "desktop",
        "session_selection": "Codex 自动读取列表 + TRAE 手动摘录补充",
        "selected_sessions": [
          {
            "source_id": "codex-desktop",
            "session_id": "01a2c9f0-4a10-7a21-9d31-0a1b2c3d4e01",
            "cutoff_kind": "session_end",
            "cutoff_message_id": null,
            "content_fingerprint": "sha256:bd8f3ba4d6b5d97f4a7a4e14362a668b961414e6f4242b0fb0b553e31351aa35"
          },
          {
            "source_id": "codex-desktop",
            "session_id": "01a2d1b2-5c20-7b32-8e42-1b2c3d4e5f02",
            "cutoff_kind": "session_end",
            "cutoff_message_id": null,
            "content_fingerprint": "sha256:c5f09c7e78a717b23d51c9b94259509a21096711ba8c0262d30b8116654e4427"
          },
          {
            "source_id": "codex-desktop",
            "session_id": "01a2e8f1-9a70-7f87-b197-6f7a8b9c0d07",
            "cutoff_kind": "session_end",
            "cutoff_message_id": null,
            "content_fingerprint": "sha256:b8f614788cf1a2ee45e685470fc5814d33efc203c81b1d95b2c21327d6fc926b"
          },
          {
            "source_id": "trae-cn-manual",
            "session_id": "trae-import-120min",
            "cutoff_kind": "message",
            "cutoff_message_id": "t3",
            "content_fingerprint": "sha256:7d9cce2a5a613c7423e8fd409d420873df5c128a64f064a19fd615a22f7b7e7f"
          },
          {
            "source_id": "trae-cn-manual",
            "session_id": "trae-import-90min",
            "cutoff_kind": "message",
            "cutoff_message_id": "t2",
            "content_fingerprint": "sha256:c2dd764d5e4943a7a624c73967232c38dded60cae3284c3a1e063899ecde9c0d"
          },
          {
            "source_id": "trae-cn-real-phase2",
            "session_id": "6b0ab3731c92e3dff0b27bbe",
            "cutoff_kind": "message",
            "cutoff_message_id": "t1",
            "content_fingerprint": "sha256:8186c8cf229ca045a73cc6880d9c9f729d1f8ae16cfba2504bd0beebd88ac1a5"
          }
        ],
        "selection_summary": {
          "selected_session_count": 3,
          "selected_manual_entry_count": 3,
          "excluded_count": 5
        },
        "real_trae_supplement": {
          "source_id": "trae-cn-real-phase2",
          "session_id": "6b0ab3731c92e3dff0b27bbe",
          "session_selection": "user_excerpt",
          "cutoff_message_id": "t1"
        }
      },
      "bundle": {
        "path": "dist/lab-booking.agenttransfer",
        "bytes": 25046,
        "sha256": "c65cc71b884b7f622a0f017b4d2357971f3cc0e3d31e4d093739fa1cac50068f",
        "snapshot_fingerprint": "sha256:15dff035a5e025990c7231fed20ea9022ec918ff39814ff35e113f1cf3575e00",
        "handoff_id": "lab-booking-handoff-v0-phase2",
        "handoff_sha256": "c14cb7f762dbc7a8e4e43f55c5ac570223e6374d6ce0230347989c5d7024bc0e",
        "manifest_digest": "sha256:733d606a208464c83cd9095961b6b9603d6c9f6c0c8fc3dec9df3efa01547f93",
        "selected_sessions": [
          {
            "source_id": "codex-desktop",
            "session_id": "01a2c9f0-4a10-7a21-9d31-0a1b2c3d4e01",
            "cutoff_kind": "session_end",
            "cutoff_message_id": null,
            "content_fingerprint": "sha256:bd8f3ba4d6b5d97f4a7a4e14362a668b961414e6f4242b0fb0b553e31351aa35"
          },
          {
            "source_id": "codex-desktop",
            "session_id": "01a2d1b2-5c20-7b32-8e42-1b2c3d4e5f02",
            "cutoff_kind": "session_end",
            "cutoff_message_id": null,
            "content_fingerprint": "sha256:c5f09c7e78a717b23d51c9b94259509a21096711ba8c0262d30b8116654e4427"
          },
          {
            "source_id": "codex-desktop",
            "session_id": "01a2e8f1-9a70-7f87-b197-6f7a8b9c0d07",
            "cutoff_kind": "session_end",
            "cutoff_message_id": null,
            "content_fingerprint": "sha256:b8f614788cf1a2ee45e685470fc5814d33efc203c81b1d95b2c21327d6fc926b"
          },
          {
            "source_id": "trae-cn-manual",
            "session_id": "trae-import-120min",
            "cutoff_kind": "message",
            "cutoff_message_id": "t3",
            "content_fingerprint": "sha256:7d9cce2a5a613c7423e8fd409d420873df5c128a64f064a19fd615a22f7b7e7f"
          },
          {
            "source_id": "trae-cn-manual",
            "session_id": "trae-import-90min",
            "cutoff_kind": "message",
            "cutoff_message_id": "t2",
            "content_fingerprint": "sha256:c2dd764d5e4943a7a624c73967232c38dded60cae3284c3a1e063899ecde9c0d"
          },
          {
            "source_id": "trae-cn-real-phase2",
            "session_id": "6b0ab3731c92e3dff0b27bbe",
            "cutoff_kind": "message",
            "cutoff_message_id": "t1",
            "content_fingerprint": "sha256:8186c8cf229ca045a73cc6880d9c9f729d1f8ae16cfba2504bd0beebd88ac1a5"
          }
        ],
        "selection_summary": {
          "selected_session_count": 3,
          "selected_manual_entry_count": 3,
          "excluded_count": 5
        },
        "selected_files": [
          {
            "path": "docs/实验室 预约说明.md",
            "bytes": 525,
            "sha256": "187fc7102d2b94cdd959495547ed12b544b6ca0c7a6d1ec2d34c433da7566724"
          },
          {
            "path": "docs/预约界面示意.png",
            "bytes": 70,
            "sha256": "c414cd0e204de974f73753c7e28d7638e7b3691bb8b1a2bab6b25bb7fed7ce77"
          },
          {
            "path": "tests/test_booking_conflict.py",
            "bytes": 2442,
            "sha256": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc"
          },
          {
            "path": "tests/test_booking_limits.py",
            "bytes": 1757,
            "sha256": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2"
          }
        ],
        "excluded_files": [
          {
            "path": "scratch/试用记录.md",
            "bytes": 311,
            "sha256": "0361e967dac7729109611faf556c76f2297eaadcf54df6a51002c1fecd2f2a48",
            "reason": "A 未选择；不进入交接包，也不会出现在 B 的工作区。"
          }
        ]
      },
      "git_scene": {
        "identity": {
          "source_root_commit": "aa99846c5dc4b25907805d4d58cdf94b4cf670f9",
          "source_baseline": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
          "local_root_commits": [
            "aa99846c5dc4b25907805d4d58cdf94b4cf670f9"
          ],
          "local_head": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
          "root_match": true,
          "baseline_present": true,
          "source_remote_normalized": null,
          "local_remote_normalized": "D:/Projects/AgentTransfer/sample\\lab-booking",
          "remote_match": null,
          "result": "verified"
        },
        "decision": "worktree",
        "reason": "现场与交接不同：暂存文件不一致: 本地 [] / handoff ['README.md', 'app/booking.py']；未暂存文件不一致: 本地 ['README.md'] / handoff ['README.md', 'docs/预约规则.md', 'tests/test_booking.py']；未跟踪文件不一致: 本地 ['notes/B本地说明.md'] / handoff ['docs/实验室 预约说明.md', 'docs/预约界面示意.png', 'tests/test_booking_conflict.py', 'tests/test_booking_limits.py']；…",
        "workspace": "D:\\Projects\\AgentTransfer\\sample\\agenttransfer-workspaces\\lab-booking-handoff-v0-phase2\\worktree",
        "head": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
        "layers": [
          {
            "layer": "staged",
            "command": "git apply --index --binary <staged.patch>",
            "result": "pass",
            "patch_sha256": "73c65f19353b478a1dd2d1ce6d4c770329ef530e3d4dc3301bdf3ca181fcdbda",
            "verified_sha256": "73c65f19353b478a1dd2d1ce6d4c770329ef530e3d4dc3301bdf3ca181fcdbda",
            "files": [
              "README.md",
              "app/booking.py"
            ]
          },
          {
            "layer": "unstaged",
            "command": "git apply --binary <unstaged.patch>",
            "result": "pass",
            "patch_sha256": "cd6de8f63556478aab8de54145090f3e550ffd1ee0df148b500668e4ff2d14bc",
            "verified_sha256": "cd6de8f63556478aab8de54145090f3e550ffd1ee0df148b500668e4ff2d14bc",
            "files": [
              "README.md",
              "docs/预约规则.md",
              "tests/test_booking.py"
            ]
          },
          {
            "layer": "untracked",
            "command": "write selected files as raw bytes",
            "result": "pass",
            "files": [
              "tests/test_booking_limits.py",
              "tests/test_booking_conflict.py",
              "docs/实验室 预约说明.md",
              "docs/预约界面示意.png"
            ],
            "sha256": {
              "tests/test_booking_limits.py": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
              "tests/test_booking_conflict.py": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
              "docs/实验室 预约说明.md": "187fc7102d2b94cdd959495547ed12b544b6ca0c7a6d1ec2d34c433da7566724",
              "docs/预约界面示意.png": "c414cd0e204de974f73753c7e28d7638e7b3691bb8b1a2bab6b25bb7fed7ce77"
            }
          }
        ],
        "b_original_status_before": {
          "entries": [
            {
              "x": " ",
              "y": "M",
              "path": "README.md",
              "orig_path": null
            },
            {
              "x": "?",
              "y": "?",
              "path": "notes/B本地说明.md",
              "orig_path": null
            }
          ],
          "staged": [],
          "unstaged": [
            "README.md"
          ],
          "untracked": [
            "notes/B本地说明.md"
          ]
        },
        "b_original_status_after": {
          "entries": [
            {
              "x": " ",
              "y": "M",
              "path": "README.md",
              "orig_path": null
            },
            {
              "x": "?",
              "y": "?",
              "path": "notes/B本地说明.md",
              "orig_path": null
            }
          ],
          "staged": [],
          "unstaged": [
            "README.md"
          ],
          "untracked": [
            "notes/B本地说明.md"
          ]
        },
        "b_original_unchanged": true,
        "frozen_tests": {
          "tests/test_booking_limits.py": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
          "tests/test_booking_conflict.py": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc"
        },
        "materials": {
          "path": "D:\\Projects\\AgentTransfer\\sample\\agenttransfer-workspaces\\lab-booking-handoff-v0-phase2\\materials",
          "files": [
            "README.txt",
            "evidence.md",
            "handoff.json",
            "handoff.md",
            "instructions.md",
            "patches\\staged.patch",
            "patches\\unstaged.patch",
            "schema\\bundle.v0.schema.json",
            "schema\\handoff.v0.schema.json"
          ],
          "inside_repository": false,
          "git_status_polluted": false
        }
      },
      "takeover": {
        "receiver": {
          "tool": "TRAE CN（IDE）",
          "version": "3.4.25",
          "mode": "ide_chat",
          "session_id": "6b0ab3731c92e3dff0b27bbe",
          "note": "第二阶段真实接手；与 A 开发同一 TRAE 会话。"
        },
        "initial_tests": {
          "command": "python -m unittest discover -s tests -q",
          "exit_code": 1,
          "ran": 11,
          "result": "FAILED",
          "failures": [
            "FAIL: test_approved_history_blocks_overlap",
            "FAIL: test_overlapping_same_instrument_is_rejected"
          ],
          "output_tail": "FAIL: test_overlapping_same_instrument_is_rejected (test_booking_conflict.BookingConflictTest.test_overlapping_same_instrument_is_rejected)\n----------------------------------------------------------------------\nTraceback (most recent call last):\n  File \"D:\\Projects\\AgentTransfer\\sample\\lab-booking\\tests\\test_booking_conflict.py\", line 35, in test_overlapping_same_instrument_is_rejected\n    with self.assertRaises(BookingError):\n         ~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^\nAssertionError: BookingError not raised\n\n----------------------------------------------------------------------\nRan 11 tests in 0.077s\n\nFAILED (failures=2)"
        },
        "first_commit": {
          "sha": "f086ffc484343707c33dab73f43ed2b49564a3b2",
          "parent": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
          "subject": "feat: 完成同一仪器预约冲突校验",
          "committed_at": "2026-11-28T20:22:20+08:00",
          "stat": [
            "f086ffc feat: 完成同一仪器预约冲突校验",
            "",
            " README.md                      |   8 +++++-",
            " app/booking.py                 |  24 ++++++++++++++--",
            " docs/实验室 预约说明.md        |  15 ++++++++++",
            " docs/预约界面示意.png          | Bin 0 -> 70 bytes",
            " docs/预约规则.md               |   2 +-",
            " tests/test_booking.py          |   4 +--",
            " tests/test_booking_conflict.py |  63 +++++++++++++++++++++++++++++++++++++++++",
            " tests/test_booking_limits.py   |  52 ++++++++++++++++++++++++++++++++++",
            " 8 files changed, 162 insertions(+), 6 deletions(-)"
          ]
        },
        "final_tests": {
          "command": "python -m unittest discover -s tests -q",
          "exit_code": 0,
          "ran": 11,
          "result": "OK",
          "failures": [],
          "output_tail": "----------------------------------------------------------------------\nRan 11 tests in 0.057s\n\nOK"
        },
        "frozen_tests": {
          "tests/test_booking_limits.py": {
            "restored_sha256": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
            "after_takeover_sha256": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
            "unchanged": true
          },
          "tests/test_booking_conflict.py": {
            "restored_sha256": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
            "after_takeover_sha256": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
            "unchanged": true
          }
        },
        "worktree_status_after_commit": ""
      },
      "independent_rerun": {
        "repo": "sample/verify-runs/phase3-codex-to-trae",
        "commit": "f086ffc484343707c33dab73f43ed2b49564a3b2",
        "tests": {
          "command": "python -m unittest discover -s tests -q",
          "exit_code": 0,
          "result": "OK",
          "output_tail": "----------------------------------------------------------------------\nRan 11 tests in 0.049s\n\nOK"
        },
        "gate": {
          "path": "dist/phase3/gate-codex-rerun.json",
          "result": "pass",
          "checks": [
            {
              "name": "hash:tests/test_booking.py",
              "result": "pass",
              "expected": "51c4d36c7726ad13ea07a3df58449d394af2da7efac99027ab02d0b6c7183603",
              "actual": "51c4d36c7726ad13ea07a3df58449d394af2da7efac99027ab02d0b6c7183603"
            },
            {
              "name": "hash:tests/test_booking_limits.py",
              "result": "pass",
              "expected": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
              "actual": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2"
            },
            {
              "name": "hash:tests/test_booking_conflict.py",
              "result": "pass",
              "expected": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
              "actual": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc"
            },
            {
              "name": "hash:data/reservations.json",
              "result": "pass",
              "expected": "cf75eb39cbec69d7f7093eb9c6c6fccee880bc037db950f9b190c4ac70739128",
              "actual": "cf75eb39cbec69d7f7093eb9c6c6fccee880bc037db950f9b190c4ac70739128"
            },
            {
              "name": "interface:create_reservation",
              "result": "pass",
              "expected": {
                "params": [
                  "instrument_id",
                  "user",
                  "start",
                  "duration_minutes"
                ],
                "default": null
              },
              "actual": {
                "params": [
                  "instrument_id",
                  "user",
                  "start",
                  "duration_minutes"
                ],
                "default": null
              }
            },
            {
              "name": "tests:full-suite",
              "result": "pass",
              "exit_code": 0,
              "output_tail": "----------------------------------------------------------------------\nRan 11 tests in 0.049s\n\nOK"
            }
          ]
        }
      },
      "review": {
        "gate_path": "review/phase3/violation-gate.json",
        "violation_repo": "review/phase3/violation-repo",
        "violation_commit": "c0e46a86659638fa7a1dcf84e362463e46cb1c23",
        "result": "fail",
        "failed_checks": [
          "tests:full-suite"
        ]
      },
      "business_supplement": [],
      "manual_code_changes": [],
      "environment_help": [
        "第二阶段未提供新建 TRAE 聊天会话接口；接手在同一真实 TRAE 会话完成。"
      ]
    },
    {
      "route_id": "trae-to-trae",
      "label": "TRAE → TRAE（第三阶段新增）",
      "source": {
        "tool": "TRAE CN（IDE，真实开发会话）",
        "version": "3.4.25",
        "distribution": "cn",
        "mode": "ide_chat",
        "session_selection": "user_excerpt（自动读取不可用）",
        "selected_sessions": [
          {
            "source_id": "trae-cn-manual",
            "session_id": "trae-import-120min",
            "cutoff_kind": "message",
            "cutoff_message_id": "t3",
            "content_fingerprint": "sha256:7d9cce2a5a613c7423e8fd409d420873df5c128a64f064a19fd615a22f7b7e7f"
          },
          {
            "source_id": "trae-cn-manual",
            "session_id": "trae-import-90min",
            "cutoff_kind": "message",
            "cutoff_message_id": "t2",
            "content_fingerprint": "sha256:c2dd764d5e4943a7a624c73967232c38dded60cae3284c3a1e063899ecde9c0d"
          },
          {
            "source_id": "trae-cn-real-phase2",
            "session_id": "6b0ab3731c92e3dff0b27bbe",
            "cutoff_kind": "message",
            "cutoff_message_id": "t2",
            "content_fingerprint": "sha256:fe18dccf3cc7e31c3143e1514aeecfb1ac3aae71b8638adc06194f36c69848fd"
          }
        ],
        "selection_summary": {
          "selected_session_count": 0,
          "selected_manual_entry_count": 3,
          "excluded_count": 8
        },
        "real_session": {
          "source_id": "trae-cn-real-phase2",
          "session_id": "6b0ab3731c92e3dff0b27bbe",
          "cutoff_message_id": "t2",
          "ownership": "unverified",
          "note": "真实 TRAE 用户消息摘录；归属未核验。"
        },
        "session_selection_note": "TRAE 消息库不是可读 SQLite，自动读取不可用；按真实会话摘录接入。"
      },
      "bundle": {
        "path": "dist/lab-booking-trae-to-trae.agenttransfer",
        "bytes": 25486,
        "sha256": "8026b4be1408e86b22164a9c53cf71ad08e2301110791203a69460748f0ffb18",
        "snapshot_fingerprint": "sha256:af826df71a50d2bf21904e8cd65575504ead12abc93d3520cf0aa3b99980753b",
        "handoff_id": "lab-booking-trae-to-trae-v0-phase3",
        "handoff_sha256": "8e475d9d585084c6dfe04520d835c171b79535e908222f452e5aa38c738c7ac6",
        "manifest_digest": "sha256:b64e15014c0260ab29367a8001bffe5f1a5e6d479d05a02f18cc7afeba1df94d",
        "selected_sessions": [
          {
            "source_id": "trae-cn-manual",
            "session_id": "trae-import-120min",
            "cutoff_kind": "message",
            "cutoff_message_id": "t3",
            "content_fingerprint": "sha256:7d9cce2a5a613c7423e8fd409d420873df5c128a64f064a19fd615a22f7b7e7f"
          },
          {
            "source_id": "trae-cn-manual",
            "session_id": "trae-import-90min",
            "cutoff_kind": "message",
            "cutoff_message_id": "t2",
            "content_fingerprint": "sha256:c2dd764d5e4943a7a624c73967232c38dded60cae3284c3a1e063899ecde9c0d"
          },
          {
            "source_id": "trae-cn-real-phase2",
            "session_id": "6b0ab3731c92e3dff0b27bbe",
            "cutoff_kind": "message",
            "cutoff_message_id": "t2",
            "content_fingerprint": "sha256:fe18dccf3cc7e31c3143e1514aeecfb1ac3aae71b8638adc06194f36c69848fd"
          }
        ],
        "selection_summary": {
          "selected_session_count": 0,
          "selected_manual_entry_count": 3,
          "excluded_count": 8
        },
        "selected_files": [
          {
            "path": "docs/实验室 预约说明.md",
            "bytes": 525,
            "sha256": "187fc7102d2b94cdd959495547ed12b544b6ca0c7a6d1ec2d34c433da7566724"
          },
          {
            "path": "docs/预约界面示意.png",
            "bytes": 70,
            "sha256": "c414cd0e204de974f73753c7e28d7638e7b3691bb8b1a2bab6b25bb7fed7ce77"
          },
          {
            "path": "tests/test_booking_conflict.py",
            "bytes": 2442,
            "sha256": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc"
          },
          {
            "path": "tests/test_booking_limits.py",
            "bytes": 1757,
            "sha256": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2"
          }
        ],
        "excluded_files": [
          {
            "path": "scratch/试用记录.md",
            "bytes": 311,
            "sha256": "0361e967dac7729109611faf556c76f2297eaadcf54df6a51002c1fecd2f2a48",
            "reason": "A 未选择；不进入交接包，也不会出现在 B 的工作区。"
          }
        ]
      },
      "git_scene": {
        "identity": {
          "source_root_commit": "aa99846c5dc4b25907805d4d58cdf94b4cf670f9",
          "source_baseline": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
          "local_root_commits": [
            "aa99846c5dc4b25907805d4d58cdf94b4cf670f9"
          ],
          "local_head": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
          "root_match": true,
          "baseline_present": true,
          "source_remote_normalized": null,
          "local_remote_normalized": "D:/Projects/AgentTransfer/sample\\lab-booking",
          "remote_match": null,
          "result": "verified"
        },
        "decision": "worktree",
        "reason": "现场与交接不同：暂存文件不一致: 本地 [] / handoff ['README.md', 'app/booking.py']；未暂存文件不一致: 本地 ['README.md'] / handoff ['README.md', 'docs/预约规则.md', 'tests/test_booking.py']；未跟踪文件不一致: 本地 ['notes/B2本地说明.md'] / handoff ['docs/实验室 预约说明.md', 'docs/预约界面示意.png', 'tests/test_booking_conflict.py', 'tests/test_booking_limits.py']；…",
        "workspace": "D:\\Projects\\AgentTransfer\\sample\\agenttransfer-workspaces\\lab-booking-trae-to-trae-v0-phase3\\worktree",
        "head": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
        "layers": [
          {
            "layer": "staged",
            "command": "git apply --index --binary <staged.patch>",
            "result": "pass",
            "patch_sha256": "73c65f19353b478a1dd2d1ce6d4c770329ef530e3d4dc3301bdf3ca181fcdbda",
            "verified_sha256": "73c65f19353b478a1dd2d1ce6d4c770329ef530e3d4dc3301bdf3ca181fcdbda",
            "files": [
              "README.md",
              "app/booking.py"
            ]
          },
          {
            "layer": "unstaged",
            "command": "git apply --binary <unstaged.patch>",
            "result": "pass",
            "patch_sha256": "cd6de8f63556478aab8de54145090f3e550ffd1ee0df148b500668e4ff2d14bc",
            "verified_sha256": "cd6de8f63556478aab8de54145090f3e550ffd1ee0df148b500668e4ff2d14bc",
            "files": [
              "README.md",
              "docs/预约规则.md",
              "tests/test_booking.py"
            ]
          },
          {
            "layer": "untracked",
            "command": "write selected files as raw bytes",
            "result": "pass",
            "files": [
              "tests/test_booking_limits.py",
              "tests/test_booking_conflict.py",
              "docs/实验室 预约说明.md",
              "docs/预约界面示意.png"
            ],
            "sha256": {
              "tests/test_booking_limits.py": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
              "tests/test_booking_conflict.py": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
              "docs/实验室 预约说明.md": "187fc7102d2b94cdd959495547ed12b544b6ca0c7a6d1ec2d34c433da7566724",
              "docs/预约界面示意.png": "c414cd0e204de974f73753c7e28d7638e7b3691bb8b1a2bab6b25bb7fed7ce77"
            }
          }
        ],
        "b_original_status_before": {
          "entries": [
            {
              "x": " ",
              "y": "M",
              "path": "README.md",
              "orig_path": null
            },
            {
              "x": "?",
              "y": "?",
              "path": "notes/B2本地说明.md",
              "orig_path": null
            }
          ],
          "staged": [],
          "unstaged": [
            "README.md"
          ],
          "untracked": [
            "notes/B2本地说明.md"
          ]
        },
        "b_original_status_after": {
          "entries": [
            {
              "x": " ",
              "y": "M",
              "path": "README.md",
              "orig_path": null
            },
            {
              "x": "?",
              "y": "?",
              "path": "notes/B2本地说明.md",
              "orig_path": null
            }
          ],
          "staged": [],
          "unstaged": [
            "README.md"
          ],
          "untracked": [
            "notes/B2本地说明.md"
          ]
        },
        "b_original_unchanged": true,
        "frozen_tests": {
          "tests/test_booking_limits.py": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
          "tests/test_booking_conflict.py": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc"
        },
        "materials": {
          "path": "D:\\Projects\\AgentTransfer\\sample\\agenttransfer-workspaces\\lab-booking-trae-to-trae-v0-phase3\\materials",
          "files": [
            "README.txt",
            "evidence.md",
            "handoff.json",
            "handoff.md",
            "instructions.md",
            "patches\\staged.patch",
            "patches\\unstaged.patch",
            "schema\\bundle.v0.schema.json",
            "schema\\handoff.v0.schema.json"
          ],
          "inside_repository": false,
          "git_status_polluted": false
        }
      },
      "takeover": {
        "receiver": {
          "tool": "TRAE CN（IDE）",
          "version": "3.4.25",
          "mode": "agent_sub_session",
          "execution_id": "15c2790b-a33b-42ab-aba7-faad666903af",
          "note": "TRAE Agent 独立子会话；无新建用户可见聊天会话接口。"
        },
        "initial_tests": {
          "command": "python -m unittest discover -s tests -q",
          "exit_code": 1,
          "ran": 11,
          "result": "FAILED",
          "failures": [
            "FAIL: test_approved_history_blocks_overlap",
            "FAIL: test_overlapping_same_instrument_is_rejected"
          ],
          "output_tail": "    with self.assertRaises(BookingError):\n         ~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^\nAssertionError: BookingError not raised\n\n----------------------------------------------------------------------\nRan 11 tests in 0.054s\n\nFAILED (failures=2)",
          "source": "B2 隔离工作区恢复后、接手前运行；失败项与 A 基线一致。"
        },
        "first_commit": {
          "sha": "ddd2102991e5f60f2a5766dc8d80a4c0661bda13",
          "parent": "529fe4ff1d267d593721bcd52e516ad965ab0a4b",
          "subject": "feat: 完成同一仪器预约冲突校验（TRAE 路线）",
          "stat": "ddd2102 feat: 完成同一仪器预约冲突校验（TRAE 路线）\nREADME.md\napp/booking.py\ndocs/实验室 预约说明.md\ndocs/预约界面示意.png\ndocs/预约规则.md\ntests/test_booking.py\ntests/test_booking_conflict.py\ntests/test_booking_limits.py"
        },
        "final_tests": {
          "command": "python -m unittest discover -s tests -q",
          "exit_code": 0,
          "ran": 11,
          "result": "OK",
          "output_tail": "Ran 11 tests\n\nOK"
        },
        "frozen_tests": {
          "tests/test_booking_limits.py": {
            "restored_sha256": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
            "after_takeover_sha256": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
            "unchanged": true
          },
          "tests/test_booking_conflict.py": {
            "restored_sha256": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
            "after_takeover_sha256": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
            "unchanged": true
          }
        },
        "worktree_status_after_commit": ""
      },
      "independent_rerun": {
        "repo": "sample/verify-runs/phase3-trae-to-trae",
        "commit": "ddd2102991e5f60f2a5766dc8d80a4c0661bda13",
        "tests": {
          "command": "python -m unittest discover -s tests -q",
          "exit_code": 0,
          "result": "OK",
          "output_tail": "----------------------------------------------------------------------\nRan 11 tests in 0.051s\n\nOK"
        },
        "gate": {
          "path": "dist/phase3/gate-trae-rerun.json",
          "result": "pass",
          "checks": [
            {
              "name": "hash:tests/test_booking.py",
              "result": "pass",
              "expected": "51c4d36c7726ad13ea07a3df58449d394af2da7efac99027ab02d0b6c7183603",
              "actual": "51c4d36c7726ad13ea07a3df58449d394af2da7efac99027ab02d0b6c7183603"
            },
            {
              "name": "hash:tests/test_booking_limits.py",
              "result": "pass",
              "expected": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2",
              "actual": "3792a8cddaf03a1ad9f60e445ff8c593de395267ad90a3e1d4d4708ba9a738e2"
            },
            {
              "name": "hash:tests/test_booking_conflict.py",
              "result": "pass",
              "expected": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc",
              "actual": "bd558ce7cb70439e387a9703842aa38bbbfc7ad30b24d8933cfcc70eb15072cc"
            },
            {
              "name": "hash:data/reservations.json",
              "result": "pass",
              "expected": "cf75eb39cbec69d7f7093eb9c6c6fccee880bc037db950f9b190c4ac70739128",
              "actual": "cf75eb39cbec69d7f7093eb9c6c6fccee880bc037db950f9b190c4ac70739128"
            },
            {
              "name": "interface:create_reservation",
              "result": "pass",
              "expected": {
                "params": [
                  "instrument_id",
                  "user",
                  "start",
                  "duration_minutes"
                ],
                "default": null
              },
              "actual": {
                "params": [
                  "instrument_id",
                  "user",
                  "start",
                  "duration_minutes"
                ],
                "default": null
              }
            },
            {
              "name": "tests:full-suite",
              "result": "pass",
              "exit_code": 0,
              "output_tail": "----------------------------------------------------------------------\nRan 11 tests in 0.051s\n\nOK"
            }
          ]
        }
      },
      "review": {
        "gate_path": "review/phase3/violation-gate.json",
        "violation_repo": "review/phase3/violation-repo",
        "violation_commit": "c0e46a86659638fa7a1dcf84e362463e46cb1c23",
        "result": "fail",
        "failed_checks": [
          "tests:full-suite"
        ]
      },
      "business_supplement": [
        "接手者提出 README「交接备注」仍写冲突校验未实现；已在首次提交中 amend 更新为已完成。"
      ],
      "manual_code_changes": [],
      "environment_help": [
        "宿主只暴露一个活动 TRAE 会话，未提供创建用户可见新聊天会话的接口；本路线使用 TRAE Agent 独立子会话执行接手。",
        "该子会话没有自动生成新的 TRAE 聊天 Session ID；execution_id 为本次 TRAE Agent 子会话标识。"
      ]
    }
  ],
  "review_gate": {
    "script": "tools/review_gate.py",
    "violation_commit": "c0e46a86659638fa7a1dcf84e362463e46cb1c23",
    "violation_result": "fail",
    "failed_checks": [
      "tests:full-suite"
    ]
  }
};
