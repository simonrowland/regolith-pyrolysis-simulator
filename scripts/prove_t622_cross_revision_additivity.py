#!/usr/bin/env python3
"""Prove t-622 catalog additivity against clean revision 97969c43."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import prove_t609_cross_revision_additivity as shared  # noqa: E402


BASE_REVISION = "97969c434cb679d149756cbfd119e40220763d7a"
CANDIDATE_REVISION = "3a36e9bb6ff79a6a3f51ca969d3a2d41c4e800a9"
EVIDENCE_REVISION = "997aba7aa9a5fa80fb3812f09ccf654e80f4e32a"
EXPECTED_ADDITIONS = ("CoO_gas", "MnO_gas")
EXPECTED_CLASS_A_KEYS = (
    ('Al2', 'edge-5', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Al2', 'edge-5', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Al2', 'edge-5', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Al2', 'edge-5', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Al2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Al2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Al2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Al2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Al2O', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('Al2O', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('Al2O', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('Al2O', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('Al2O', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Al2O', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Al2O', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Al2O', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Al2O', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Al2O', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Al2O', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Al2O', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Al2O2', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('Al2O2', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('Al2O2', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('Al2O2', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('Al2O2', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Al2O2', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Al2O2', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Al2O2', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Al2O2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Al2O2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Al2O2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Al2O2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Al2O3_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('Al2O3_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('Al2O3_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('Al2O3_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('Al2O3_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Al2O3_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Al2O3_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Al2O3_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Al2O3_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Al2O3_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Al2O3_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Al2O3_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('AlO', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('AlO', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('AlO', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('AlO', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('AlO2', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('AlO2', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('AlO2', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('AlO2', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('AlO2', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('AlO2', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('AlO2', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('AlO2', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('AlO2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('AlO2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('AlO2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('AlO2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Ca2', 'edge-5', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Ca2', 'edge-5', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Ca2', 'edge-5', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Ca2', 'edge-5', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Ca2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Ca2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Ca2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Ca2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('CaO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('CaO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('CaO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('CaO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('CrO', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('CrO', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('CrO', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('CrO', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('CrO2', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('CrO2', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('CrO2', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('CrO2', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('CrO2', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('CrO2', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('CrO2', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('CrO2', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('CrO2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('CrO2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('CrO2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('CrO2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('CrO3', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('CrO3', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('CrO3', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('CrO3', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('CrO3', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('CrO3', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('CrO3', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('CrO3', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('CrO3', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('CrO3', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('CrO3', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('CrO3', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('FeO_association_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('FeO_association_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('FeO_association_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('FeO_association_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('FeO_association_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('FeO_association_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('FeO_association_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('FeO_association_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('FeO_association_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('FeO_association_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('FeO_association_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('FeO_association_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('K2', 'edge-5', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('K2', 'edge-5', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('K2', 'edge-5', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('K2', 'edge-5', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('K2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('K2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('K2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('K2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('K2O_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('K2O_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('K2O_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('K2O_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('K2O_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('K2O_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('K2O_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('K2O_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('K2O_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('K2O_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('K2O_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('K2O_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Mg2', 'edge-5', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Mg2', 'edge-5', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Mg2', 'edge-5', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Mg2', 'edge-5', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Mg2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Mg2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Mg2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Mg2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('MgO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('MgO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('MgO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('MgO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('Na2', 'edge-5', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Na2', 'edge-5', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Na2', 'edge-5', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Na2', 'edge-5', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Na2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Na2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Na2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Na2', 'interval-2-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Na2O_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('Na2O_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('Na2O_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('Na2O_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('Na2O_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Na2O_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Na2O_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Na2O_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Na2O_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Na2O_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Na2O_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Na2O_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('NiO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('NiO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('NiO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('NiO_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('NiO_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('NiO_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('NiO_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('NiO_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('NiO_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('NiO_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('NiO_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('NiO_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Si', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('Si', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('Si', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('Si', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('Si', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Si', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Si', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Si', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Si', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Si', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Si', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Si', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Si2', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('Si2', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('Si2', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('Si2', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('Si2', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Si2', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Si2', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Si2', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Si2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Si2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Si2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Si2', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('Si3', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('Si3', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('Si3', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('Si3', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('Si3', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('Si3', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('Si3', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('Si3', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('Si3', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('Si3', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('Si3', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('Si3', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('SiO2_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('SiO2_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('SiO2_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('SiO2_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('SiO2_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('SiO2_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('SiO2_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('SiO2_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('SiO2_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('SiO2_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('SiO2_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('SiO2_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
    ('TiO', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('TiO', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('TiO', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('TiO', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('TiO2_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.0000000000000p+0'),
    ('TiO2_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.12e0be826d695p-30'),
    ('TiO2_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.4484bfeebc2a0p-100'),
    ('TiO2_gas', 'edge-0', '0x1.9000000000000p+7', '0x1.9000000000000p+6'),
    ('TiO2_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.0000000000000p+0'),
    ('TiO2_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.12e0be826d695p-30'),
    ('TiO2_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.4484bfeebc2a0p-100'),
    ('TiO2_gas', 'edge-6', '0x1.3880000000000p+14', '0x1.9000000000000p+6'),
    ('TiO2_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.0000000000000p+0'),
    ('TiO2_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.12e0be826d695p-30'),
    ('TiO2_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.4484bfeebc2a0p-100'),
    ('TiO2_gas', 'interval-3-mid', '0x1.9640000000000p+13', '0x1.9000000000000p+6'),
)
DEFAULT_EVIDENCE = (
    ROOT / "validation-data" / "pin-evidence" / "t622_additivity_2026-08-12.yaml"
)


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-root", type=Path, default=ROOT)
    parser.add_argument(
        "--baseline-root",
        type=Path,
        help="optional clean detached checkout of the pinned baseline revision",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    shared.BASE_REVISION = BASE_REVISION
    shared.EXPECTED_ADDITIONS = EXPECTED_ADDITIONS
    evidence = shared._generate_evidence(
        args.candidate_root,
        args.baseline_root,
        candidate_revision=CANDIDATE_REVISION,
        candidate_materialization="catalog_blob",
        evidence_revision=EVIDENCE_REVISION,
        expected_class_a_keys=EXPECTED_CLASS_A_KEYS,
    )
    evidence["source_digests"]["candidate_openvapour_compiler_sha256"] = shared._sha256_file(
        args.candidate_root / "openvapour" / "catalog.py"
    )
    evidence["proof_id"] = "t622_cross_revision_additivity_2026-08-12"
    evidence["generated_by"] = "scripts/prove_t622_cross_revision_additivity.py"
    evidence["method"]["candidate_revision"] = CANDIDATE_REVISION
    evidence["method"]["candidate_catalog_materialization"] = "immutable_git_blob"
    evidence["method"]["comparison"] = (
        "Exact canonical compiled dataclasses and evaluations, except the closed "
        "class-A NASA-CEA domain exception list recorded below; every other case "
        "must remain exact."
    )
    evidence["method"]["bound_fit_evidence_revision_note"] = (
        "This car commit introduced the Fe effective-pressure evidence."
    )
    evidence["method"]["evidence_claim_scope"] = (
        'The proof certifies "the historic catalog compiles to identical digests '
        'under this evidence gate"; it does NOT certify "the historic revision '
        'compiled on its own".'
    )
    evidence["method"]["car_fe_evidence_admissibility"] = (
        "certifies digest identity under the car's own Fe evidence record; "
        "that record's admissibility is reviewed separately as part of the car"
    )
    evidence["method"]["historic_candidate_own_revision_finding"] = (
        "The historic candidate's own-revision compile refuses because its Fe "
        "effective_pressure_reference_fit has no admissible evidence."
    )
    evidence["method"]["de1102b1d8_d460_behavior_change"] = (
        "The zero-activity melt admission change in de1102b1d8 also carries "
        "out-of-domain NASA-CEA evaluations from typed refusal to a disclosed "
        "reciprocal-T tangent prediction. R106zf declares that side effect as "
        "a d-460 behavior change."
    )
    evidence["method"]["evidence_source_comparison"] = {
        "source_a_revision": EVIDENCE_REVISION,
        "source_a_bound_effective_fits": [
            [
                "Fe",
                "Fe",
                "FeO",
                "process.cleaned_melt",
                "monomer",
                [[9.408547, 23312.312336, 1000.0], 1400.0, 1900.0, [0.0, 1.0, None]],
                [
                    "diagnostic_admission",
                    "validation-data/pin-evidence/vaporock_engine_crosscheck_2026-08-08.yaml",
                    1750.0,
                    0.6585350200427053,
                    0.3004593572618527,
                ],
            ]
        ],
        "source_b_revision": "2c60a4b72a3d38805faf9aa93eefc189993528a0",
        "source_b_bound_effective_fits": [],
        "source_b_result": (
            "typed CatalogCompileError: Fe effective-pressure reference fit "
            "requires admissible bound evidence"
        ),
    }
    rendered = shared._render_evidence(evidence)

    if args.check:
        if (
            not args.output.is_file()
            or args.output.read_text(encoding="utf-8") != rendered
        ):
            raise shared.ProofFailure(f"evidence is stale: regenerate {args.output}")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")

    equivalence = evidence["preexisting_equivalence"]
    print(
        "PASS: "
        f"{equivalence['compiled_species_compared']} pre-existing species, "
        f"{equivalence['evaluation_cases_compared']} exact grid cases, "
        f"{evidence['t583_coverage']['total_t583_compositions_covered']} "
        "t-583 compositions covered"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_main())
    except (shared.ProofFailure, subprocess.CalledProcessError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
