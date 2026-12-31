import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from openvapour.engines import magemin


def test_solve_args_match_first_mare_launch():
    fixture = Path(__file__).parent / "fixtures/magemin/mare_1200_corrected.json"
    expected = json.loads(fixture.read_text())["starts"][0]["argv"]
    bulk = (45.294414, 11.071968, 11.071968, 10.065425, 16.994904,
            0.050327, 0.402617, 2.516356, 2.129404, 0.402617, 0.0)
    assert magemin.solve_args(
        "MAGEMin", "ig", 1200.0, 0.001, bulk, "qfm", -0.575622, 0,
    ) == expected


@pytest.mark.parametrize("platform, loopback", [("darwin", "lo0"), ("linux", "lo")])
def test_child_env(monkeypatch, platform, loopback):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("OMPI_MCA_btl", "tcp")
    parent = os.environ.copy()
    expected = parent.copy()
    del expected["DISPLAY"]
    expected.update(
        OMPI_MCA_btl="self", OMPI_MCA_pml="ob1",
        PMIX_MCA_ptl_base_if_include=loopback, PRTE_MCA_prte_if_include=loopback,
        HWLOC_COMPONENTS="-opencl", MPLBACKEND="Agg",
    )
    assert magemin.child_env() == expected
    assert os.environ == parent


def test_failed_attempt_keeps_streams_and_dump(tmp_path):
    program = """
from pathlib import Path
import sys
Path("output").mkdir()
Path("output/_matlab_output.txt").write_text("dump")
print("partial")
print("failed", file=sys.stderr)
sys.exit(7)
"""
    done = magemin.attempt([sys.executable, "-c", program], 10, tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (7, "partial\n", "failed\n")
    assert magemin.read_dump(tmp_path) == "dump"


def test_no_dump_reads_as_empty(tmp_path):
    assert magemin.read_dump(tmp_path) == ""


def test_attempt_propagates_timeout(tmp_path):
    with pytest.raises(subprocess.TimeoutExpired):
        magemin.attempt([sys.executable, "-c", "import time; time.sleep(10)"], 0.1, tmp_path)
