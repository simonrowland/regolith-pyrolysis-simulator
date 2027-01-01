"""One native MAGEMin CLI invocation."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Sequence


MATLAB_OUTPUT = Path('output') / '_matlab_output.txt'


def child_env() -> dict[str, str]:
    """Single-rank CLI policy: no TCP BTL or GPU/GUI topology discovery."""
    env = os.environ.copy()
    loopback = 'lo0' if sys.platform == 'darwin' else 'lo'
    env.update({
        # Open MPI 5: self suffices for one rank; ob1 owns BTL selection.
        'OMPI_MCA_btl': 'self',
        'OMPI_MCA_pml': 'ob1',
        # Runtime control traffic is separate from the MPI data BTL.
        'PMIX_MCA_ptl_base_if_include': loopback,
        'PRTE_MCA_prte_if_include': loopback,
        # The installed hwloc 2.13 build offers opencl, but no other GPU plugin.
        'HWLOC_COMPONENTS': '-opencl',
        'MPLBACKEND': 'Agg',
    })
    env.pop('DISPLAY', None)
    return env


def solve_args(
    executable: str,
    database: str,
    temperature_C: float,
    pressure_kbar: float,
    bulk: Sequence[float],
    buffer_name: str,
    buffer_n: float,
    verbosity: int,
) -> list[str]:
    return [
        executable,
        f'--Verb={verbosity}',
        f'--db={database}',
        f'--Temp={temperature_C:.6f}',
        f'--Pres={pressure_kbar:.6f}',
        '--sys_in=wt',
        '--Bulk=' + ','.join(f'{value:.6f}' for value in bulk),
        f'--buffer={buffer_name}',
        f'--buffer_n={buffer_n:.6f}',
        # Native oxygen potential must be read back for every solve.
        '--out_matlab=1',
    ]


def attempt(
    argv: Sequence[str], timeout_s: float, cwd: str | Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, timeout=timeout_s,
        check=False, env=child_env(),
    )


def read_dump(cwd: str | Path) -> str:
    """Text of --out_matlab=1, empty when the solve wrote none."""
    dump = Path(cwd) / MATLAB_OUTPUT
    return dump.read_text() if dump.exists() else ''
