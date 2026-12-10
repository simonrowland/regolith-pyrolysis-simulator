import runpy, subprocess, sys
from pathlib import Path


def test_zz_t622_detail(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    real_run = subprocess.run

    def show(tag, rc, args, out, err):
        print(tag, "RC", rc, "ARGS", args)
        print("CHILD-STDOUT-TAIL\n", out[-6000:] if isinstance(out, str) else out)
        print("CHILD-STDERR-TAIL\n", err[-15000:] if isinstance(err, str) else err)

    def loud_run(*a, **k):
        try:
            p = real_run(*a, **k)
        except subprocess.CalledProcessError as e:
            show("CHILD-RAISED", e.returncode, e.cmd, e.stdout, e.stderr)
            raise
        if getattr(p, "returncode", 0):
            show("CHILD-NONZERO", p.returncode, p.args, p.stdout, p.stderr)
        return p

    monkeypatch.setattr(subprocess, "run", loud_run)
    monkeypatch.setattr(sys, "argv", ["t622", "--check", "--output", str(tmp_path / "t622.yaml")])
    try:
        runpy.run_path(str(root / "scripts" / "prove_t622_cross_revision_additivity.py"), run_name="__main__")
        rc = 0
    except SystemExit as e:
        rc = e.code
    print("T622-RC", rc)
    assert False, "probe: always fail so the captured output is printed"
