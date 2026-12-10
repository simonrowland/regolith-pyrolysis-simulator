import difflib, runpy, sys
from pathlib import Path


def test_zz_t622_diff(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    out = tmp_path / "t622.yaml"
    monkeypatch.setattr(sys, "argv", ["t622", "--output", str(out)])
    try:
        g = runpy.run_path(str(root / "scripts" / "prove_t622_cross_revision_additivity.py"), run_name="__main__")
        rc = 0
    except SystemExit as e:
        rc = e.code
    print("T622-GEN-RC", rc)
    mod = runpy.run_path(str(root / "scripts" / "prove_t622_cross_revision_additivity.py"), run_name="probe")
    committed = Path(mod["DEFAULT_EVIDENCE"])
    a = committed.read_text().splitlines()
    b = out.read_text().splitlines() if out.exists() else ["<no output written>"]
    d = list(difflib.unified_diff(a, b, "committed", "regenerated", n=2, lineterm=""))
    print("T622-DIFF-LINES", len(d))
    for line in d[:400]:
        print("T622D", line[:300])
    assert False, "probe: always fail so the diff is printed"
