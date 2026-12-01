"""Report-viewer consumption of emitted terminal.confidence.

The run-level grade is copied as text by provenanceSection. P9 defers and
does not compute a tier. No min()-fold, no purity-CSS remap.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from simulator.accounting.run_artifact import build_run_artifact
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.runner import PyrolysisRun
from simulator.session import SimSession


ROOT = Path(__file__).resolve().parents[1]
VIEWER = ROOT / "web" / "report_viewer"
SCRIPT = VIEWER / "report-viewer.js"
LABELS = VIEWER / "labels.js"
P9 = VIEWER / "panels" / "p9-provenance.js"


def _minimal_artifact(confidence=None, *, include_confidence_key: bool = True) -> dict:
    terminal = {
        "run_metadata": {},
        "mass_balance_closure": {},
    }
    if include_confidence_key:
        terminal["confidence"] = confidence
    return {
        "artifact_schema_version": "0.6",
        "header": {"engine_identity": {}},
        "terminal": terminal,
    }


def _render_surfaces(artifact: object) -> dict:
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const artifact = JSON.parse(process.argv[5]);
const context = {
  console,
  document: { querySelector: () => ({ innerHTML: "" }) },
  fetch: () => new Promise(() => {}),
  URLSearchParams,
  window: { location: { search: "" } },
};
context.globalThis = context;
context.__artifact = artifact;
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);
vm.runInContext(fs.readFileSync(process.argv[3], "utf8"), context);
vm.runInContext(
  fs.readFileSync(process.argv[4], "utf8") + `
globalThis.__qaResult = {
  provenance: provenanceSection(globalThis.__artifact),
  p9: globalThis.ReportPanels.find((panel) => panel.id === "sec-p9-provenance")
    .render(globalThis.__artifact, [], [], {}),
};
`,
  context,
);
process.stdout.write(JSON.stringify(context.__qaResult));
"""
    completed = subprocess.run(
        [
            "node",
            "-",
            str(LABELS),
            str(P9),
            str(SCRIPT),
            json.dumps(artifact),
        ],
        input=harness,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _render_diagnostics(artifact: dict) -> dict:
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const makeNode = (tagName) => ({
  tagName,
  children: [],
  textContent: "",
  innerHTML: undefined,
  className: "",
  appendChild(child) { this.children.push(child); },
  addEventListener() {},
});
const root = makeNode("root");
const context = {
  console,
  document: {
    querySelector: () => root,
    querySelectorAll: () => [],
    createElement: makeNode,
  },
  fetch: () => new Promise(() => {}),
  URLSearchParams,
  window: { location: { search: "" } },
};
context.globalThis = context;
context.__artifact = JSON.parse(process.argv[4]);
context.__root = root;
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);
vm.runInContext(fs.readFileSync(process.argv[3], "utf8"), context);
vm.runInContext(`render(globalThis.__artifact);
(() => {
  const section = globalThis.__root.children.find((child) => child.tagName === "section");
  if (!section) {
    globalThis.__diagnostics = { title: null, lines: [], itemChildCounts: [], itemHtml: [] };
    return;
  }
  const list = section.children.find((child) => child.tagName === "ul");
  globalThis.__diagnostics = {
    title: section.children[0].textContent,
    lines: list.children.map((item) => item.textContent),
    itemChildCounts: list.children.map((item) => item.children.length),
    itemHtml: list.children.map((item) => item.innerHTML ?? null),
  };
})();`, context);
process.stdout.write(JSON.stringify(context.__diagnostics));
"""
    completed = subprocess.run(
        ["node", "-", str(LABELS), str(SCRIPT), json.dumps(artifact)],
        input=harness,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _confidence_note(html: str) -> str | None:
    match = re.search(
        r'<div class="note" data-run-level-confidence="emitted">.*?</div>',
        html,
        flags=re.S,
    )
    return match.group(0) if match else None


def test_grade_string_is_copied_verbatim_not_min_folded() -> None:
    artifact = _minimal_artifact({
        "grade": "copied-verbatim-grade-token",
        "reasons": ["reason-alpha", "reason-beta"],
        # Decoys a 7-axis min()-fold would collapse. The viewer must ignore them.
        "quantities": {"Fe": "low", "SiO": "low"},
        "panels": {"p1": "low", "p10": "low"},
    })
    rendered = _render_surfaces(artifact)
    note = _confidence_note(rendered["provenance"])
    assert note is not None
    assert ">copied-verbatim-grade-token<" in note
    assert "<li>reason-alpha</li>" in note
    assert "<li>reason-beta</li>" in note
    assert "low" not in note
    assert rendered["p9"].count("copied-verbatim-grade-token") == 0
    assert "reason-alpha" not in rendered["p9"]


def test_grade_is_not_mapped_onto_purity_css_bands() -> None:
    for grade, purity_class in (
        ("high", "pure"),
        ("medium", "mixed"),
        ("low", "contaminated"),
    ):
        rendered = _render_surfaces(_minimal_artifact({
            "grade": grade,
            "reasons": [f"{grade}-reason"],
        }))
        note = _confidence_note(rendered["provenance"])
        assert note is not None
        assert f">{grade}<" in note
        assert f"<li>{grade}-reason</li>" in note
        assert "verdict" not in note
        assert f"class=\"{purity_class}\"" not in note
        assert f" {purity_class}" not in note
        assert purity_class.upper() not in note


def test_absent_confidence_key_renders_no_banner() -> None:
    rendered = _render_surfaces(_minimal_artifact(include_confidence_key=False))
    html = rendered["provenance"]
    assert _confidence_note(html) is None
    assert "data-run-level-confidence" not in html
    assert "Emitted run-level grade" not in html
    assert "Pending confidence" not in html
    assert "Confidence not emitted" not in html
    assert "No confidence tier is computed" in rendered["p9"]
    assert not re.search(r"\bConfidence\b", rendered["p9"].split("<details", 1)[0])


def test_exactly_one_provenance_surface_renders_the_run_level_grade() -> None:
    artifact = _minimal_artifact({
        "grade": "medium",
        "reasons": ["mass-balance residual 1e-13% within 5e-12% closure gate"],
    })
    rendered = _render_surfaces(artifact)
    provenance = rendered["provenance"]
    p9 = rendered["p9"]
    assert _confidence_note(provenance) is not None
    assert ">medium<" in _confidence_note(provenance)
    assert p9.count("medium") == 0
    assert "data-run-level-confidence" not in p9
    assert "No confidence tier is computed" in p9
    assert "deferred to the report provenance section" in p9


def test_viewer_source_does_not_fold_or_alias_confidence() -> None:
    viewer = SCRIPT.read_text()
    p9 = P9.read_text()
    assert "confidence_rollup" not in viewer
    assert "confidence_rollup" not in p9
    assert '({ high: "pure", medium: "mixed", low: "contaminated" })' not in viewer
    assert "terminal.confidence" not in p9
    assert "function confidence_rollup" not in (ROOT / "simulator" / "accounting" / "run_artifact.py").read_text()


def test_run_and_campaign_flags_render_as_text_content() -> None:
    artifact = _minimal_artifact()
    artifact["timesteps"] = []
    artifact["terminal"]["run_metadata"] = {
        "run_flags": [{
            "kind": "run_diagnostic",
            "code": "run_hour_budget_exhausted_mid_campaign",
            "detail": {"campaign": "C2A", "label": "<script>text</script>"},
        }, {
            "kind": "run_diagnostic",
            "code": "diagnostic_unresolved",
            "error_type": "TypeError",
            "message": "<script>legacy</script>",
        }],
        "campaign_stops": [{
            "campaign": "C4",
            "flags": [{
                "kind": "campaign_stop",
                "code": "c4_time_capped_without_na_endpoint",
                "detail": {"residual_Na_kg": 0.25},
            }],
        }],
    }

    rendered = _render_diagnostics(artifact)

    assert rendered["title"] == "Run diagnostics"
    assert "run_hour_budget_exhausted_mid_campaign" in rendered["lines"][0]
    assert "<script>text</script>" in rendered["lines"][0]
    assert rendered["lines"][1] == (
        '{"kind":"run_diagnostic","code":"diagnostic_unresolved",'
        '"error_type":"TypeError","message":"<script>legacy</script>"}'
    )
    assert "C4 · c4_time_capped_without_na_endpoint" in rendered["lines"][2]
    assert all(count == 0 for count in rendered["itemChildCounts"])
    assert rendered["itemHtml"] == [None, None, None]


def test_malformed_stop_run_flag_is_visible_through_viewer_metadata_path() -> None:
    artifact = _minimal_artifact()
    artifact["timesteps"] = []
    artifact["terminal"]["run_metadata"] = {
        "run_flags": [{
            "kind": "run_diagnostic",
            "code": "diagnostic_unresolved",
            "error_type": "TypeError",
            "index": 1,
        }],
    }

    rendered = _render_diagnostics(artifact)

    assert rendered["lines"] == [
        '{"kind":"run_diagnostic","code":"diagnostic_unresolved",'
        '"error_type":"TypeError","index":1}'
    ]


def test_real_run_diagnostics_survive_artifact_and_viewer() -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C4",
        hours=1,
        mass_kg=1000,
        backend_name="internal-analytical",
        setpoints_patch={"furnace_max_T_C": 1200},
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        run_metadata_overrides={
            "started_at_utc": "2026-12-01T00:00:00Z",
            "kernel_commit_sha": "diagnostic-artifact-viewer-test",
        },
    )
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    session = SimSession()
    session.start(run._session_config(), backend=backend)
    session.simulator.record.branch = "two"
    session.simulator.campaign_mgr.campaigns["C4"][
        "max_target_acquisition_hr"
    ] = 1.0

    runner_payload = run._run_session(session)
    runner_metadata = runner_payload["run_metadata"]
    runner_codes = {
        flag.get("code")
        for flag in runner_metadata.get("run_flags", [])
    }
    runner_codes.update(
        flag.get("code")
        for stop in runner_metadata.get("campaign_stops", [])
        for flag in stop.get("flags", [])
    )
    expected_codes = {
        "campaign_time_cap_unconverged",
        "run_hour_budget_exhausted_mid_campaign",
    }
    assert expected_codes <= runner_codes

    artifact = build_run_artifact(runner_payload, run_id="diagnostic-run")
    artifact_metadata = artifact["terminal"]["run_metadata"]
    assert artifact_metadata == runner_metadata
    rendered = _render_diagnostics(artifact)
    visible_lines = "\n".join(rendered["lines"])
    for code in expected_codes:
        assert code in visible_lines
