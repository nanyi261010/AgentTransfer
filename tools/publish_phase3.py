"""Publish the phase-3 route records for the static handoff page."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROUTES = ROOT / "dist" / "routes" / "index.json"
BASELINE = ROOT / "dist" / "phase3" / "a-baseline.json"
OUT = ROOT / "app" / "assets" / "phase3.js"


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    index = load(ROUTES)
    baseline = load(BASELINE)
    routes = []
    for route in index["routes"]:
        routes.append(
            {
                "route_id": route["route_id"],
                "label": route["label"],
                "source": route["source"],
                "bundle": route["bundle"],
                "git_scene": route["git_scene"],
                "takeover": route["takeover"],
                "independent_rerun": route["independent_rerun"],
                "review": route["review"],
                "business_supplement": route["business_supplement"],
                "manual_code_changes": route["manual_code_changes"],
                "environment_help": route["environment_help"],
            }
        )
    payload = {
        "generated_at": index["generated_at"],
        "baseline": {
            "head": baseline["head"],
            "root_commit": baseline["root_commit"],
            "snapshot_fingerprint": baseline["snapshot_fingerprint"],
            "initial_tests": baseline["initial_tests"],
            "test_hashes": baseline["test_hashes"],
            "data_file": baseline["data_file"],
        },
        "routes": routes,
        "review_gate": index["review_gate"],
    }
    text = "window.AT_PHASE3 = " + json.dumps(payload, ensure_ascii=False, indent=2) + ";\n"
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print("wrote", OUT)


if __name__ == "__main__":
    main()
