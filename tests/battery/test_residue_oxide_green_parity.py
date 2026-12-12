"""write=False residue migrations match the frozen green 0418c0fd9 baseline."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
GREEN_FIXTURE = (
    REPO
    / "tests/fixtures/battery/residue_oxide_green_parity_0418c0fd9.json"
)
SOURCES = (
    "ivanova-2018-spinel-rich-cai-evaporation",
    "kems-026-markova-1984",
    "kems-015-hashimoto-1983",
    "kems-012-sossi-2019",
    "kems-024-gibson-hubbard-1972",
    "kang-2007-sio2-activity-cas-low-silica",
)

# Gibson & Hubbard (1972), physical p. 3 / published p. 2005, Table 2:
# the 14163 1050°C K and Na residue points already exist in the green fixture.
# Adding the separately located initial-aliquot ppm condition to each point
# changes its generated observation key; it does not add a measured residue
# value. Pin both sides of those eight key replacements below.
DECLARED_KEY_REPLACEMENTS = {
    (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_k_14163_1050c_residue_series::T=1323.15:"
        "row=k-row;-14163-1050°c-1-hr-column:h=2186ede236fe"
    ): (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_k_14163_1050c_residue_series::T=1323.15:"
        "row=k-row;-14163-1050°c-1-hr-column:h=34c4efde55c8"
    ),
    (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_k_14163_1050c_residue_series::T=1323.15:"
        "row=k-row;-14163-1050°c-6-hr-column:h=5bb5bda06fe4"
    ): (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_k_14163_1050c_residue_series::T=1323.15:"
        "row=k-row;-14163-1050°c-6-hr-column:h=81519eb34100"
    ),
    (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_k_14163_1050c_residue_series::T=1323.15:"
        "row=k-row;-14163-1050°c-72-hr-column:h=dc7443d5d14a"
    ): (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_k_14163_1050c_residue_series::T=1323.15:"
        "row=k-row;-14163-1050°c-72-hr-column:h=e3f7f29a803e"
    ),
    (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_k_14163_1050c_residue_series::T=1323.15:"
        "row=k-row;-14163-1050°c-instantaneous-column:h=fa9e2b94082c"
    ): (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_k_14163_1050c_residue_series::T=1323.15:"
        "row=k-row;-14163-1050°c-instantaneous-column:h=7047cdc5252f"
    ),
    (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_na_14163_1050c_residue_series::T=1323.15:"
        "row=na-row;-14163-1050°c-1-hr-column:h=8a94209c3035"
    ): (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_na_14163_1050c_residue_series::T=1323.15:"
        "row=na-row;-14163-1050°c-1-hr-column:h=d9dff86ca9e7"
    ),
    (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_na_14163_1050c_residue_series::T=1323.15:"
        "row=na-row;-14163-1050°c-6-hr-column:h=44e6a5e22b28"
    ): (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_na_14163_1050c_residue_series::T=1323.15:"
        "row=na-row;-14163-1050°c-6-hr-column:h=54036fe26dbb"
    ),
    (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_na_14163_1050c_residue_series::T=1323.15:"
        "row=na-row;-14163-1050°c-72-hr-column:h=fef5d179c6b3"
    ): (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_na_14163_1050c_residue_series::T=1323.15:"
        "row=na-row;-14163-1050°c-72-hr-column:h=adfaebed4d71"
    ),
    (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_na_14163_1050c_residue_series::T=1323.15:"
        "row=na-row;-14163-1050°c-instantaneous-column:h=741c7948e873"
    ): (
        "kems-024-gibson-hubbard-1972::"
        "gibson_hubbard_1972_na_14163_1050c_residue_series::T=1323.15:"
        "row=na-row;-14163-1050°c-instantaneous-column:h=9cfce0d35cb5"
    ),
}


def _dec(value: object) -> str | None:
    if value is None:
        return None
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    return format(number.normalize(), "f")


def _raw_dec(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _pairs(rows: object, *, raw: bool) -> list[list[str | None]] | None:
    if rows is None:
        return None
    cast = _raw_dec if raw else _dec
    return [[cast(left), cast(right)] for left, right in rows]


def fingerprint(result) -> list[dict[str, object]]:
    rows = []
    for obs in result.observations.values():
        quantity = obs.identity.quantity
        if quantity.is_value:
            quantity_label = quantity.value.value
        else:
            quantity_label = f"{quantity.tag.value}:{quantity.reason}"
        value = obs.value
        numeric = {
            "kind": value.kind.value,
            "point": _dec(value.point),
            "series": _pairs(value.series, raw=False),
            "bound_operator": value.bound_operator,
            "bound_value": _dec(value.bound_value),
            "interval_low": _dec(value.interval_low),
            "interval_high": _dec(value.interval_high),
            "ordering": list(value.ordering) if value.ordering else None,
            "categorical": value.categorical,
            "relative_series": _pairs(value.relative_series, raw=False),
            "relative_normalization": value.relative_normalization,
            "expression_text": value.expression_text,
            "expression_parameters": [
                [name, _dec(amount)] for name, amount in value.expression_parameters
            ]
            if value.expression_parameters
            else None,
            "expression_domain": value.expression_domain,
            "unavailable_reason": value.unavailable_reason,
            "approximate": value.approximate,
        }
        text = {
            "point": _raw_dec(value.point),
            "series": _pairs(value.series, raw=True),
            "bound_value": _raw_dec(value.bound_value),
            "interval_low": _raw_dec(value.interval_low),
            "interval_high": _raw_dec(value.interval_high),
            "relative_series": _pairs(value.relative_series, raw=True),
            "expression_parameters": [
                [name, _raw_dec(amount)]
                for name, amount in value.expression_parameters
            ]
            if value.expression_parameters
            else None,
        }
        composition = obs.identity.composition
        identity_composition = None
        identity_composition_text = None
        if composition is not None:
            if composition.is_value:
                value = composition.value
                ordered_components = sorted(value.components)
                identity_composition = {
                    "tag": composition.tag.value,
                    "basis": value.basis,
                    "amount_basis": value.amount_basis.value,
                    "components": [
                        [name, _dec(amount)] for name, amount in ordered_components
                    ],
                    "proxy_flag": value.proxy_flag,
                }
                identity_composition_text = [
                    [name, _raw_dec(amount)] for name, amount in ordered_components
                ]
            else:
                identity_composition = {
                    "tag": composition.tag.value,
                    "reason": composition.reason,
                }
                identity_composition_text = identity_composition
        rows.append(
            {
                "id": obs.observation_id,
                "quantity": quantity_label,
                "species": obs.identity.species.formula,
                "identity_composition": identity_composition,
                "identity_composition_text": identity_composition_text,
                "value": numeric,
                "value_text": text,
                "admission": obs.admission.status.value,
                "admission_reason": obs.admission.reason,
            }
        )
    rows.sort(key=lambda row: str(row["id"]))
    return rows


def migrate_sources(root_base: Path) -> dict[str, list[dict[str, object]]]:
    from simulator.battery.migrate import migrate

    out: dict[str, list[dict[str, object]]] = {}
    for source_id in SOURCES:
        name = f"{source_id}.yaml"
        src = REPO / "data" / "literature" / "extracts" / name
        root = root_base / source_id
        extracts = root / "data" / "literature" / "extracts"
        extracts.mkdir(parents=True)
        (root / "data" / "literature" / "compilations").mkdir(parents=True)
        doc = yaml.safe_load(src.read_text(encoding="utf-8"))
        source = doc.get("source") if isinstance(doc.get("source"), dict) else {}
        index = {
            "schema_version": "literature_index.v1",
            "sources": [
                {
                    "source_id": source_id,
                    "citation": source.get("citation") or source_id,
                    "doi": source.get("doi"),
                }
            ],
        }
        (root / "data" / "literature" / "INDEX.yaml").write_text(
            yaml.safe_dump(index, sort_keys=False),
            encoding="utf-8",
        )
        (extracts / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        out[source_id] = fingerprint(migrate(root, write=False))
    return out


def _without_text(row: dict[str, object]) -> dict[str, object]:
    return {
        key: value
        for key, value in row.items()
        if key not in {"value_text", "identity_composition_text"}
    }


def _brief(row: dict[str, object]) -> str:
    value = row["value"]
    point = value.get("point") if isinstance(value, dict) else None
    kind = value.get("kind") if isinstance(value, dict) else None
    return (
        f"quantity={row['quantity']} species={row['species']} "
        f"kind={kind} point={point} admission={row['admission']} "
        f"reason={row['admission_reason']}"
    )


def diff_payloads(
    tip: dict[str, list[dict[str, object]]],
    green: dict[str, list[dict[str, object]]],
) -> dict[str, object]:
    report: dict[str, object] = {}
    real_total = 0
    identity_composition_changes_total = 0
    text_total = 0
    first: str | None = None
    for source_id in SOURCES:
        tip_rows = {str(row["id"]): row for row in tip[source_id]}
        green_rows = {str(row["id"]): row for row in green[source_id]}
        only_tip = sorted(set(tip_rows) - set(green_rows))
        only_green = sorted(set(green_rows) - set(tip_rows))
        real = []
        identity_composition_changes = []
        text_only = []
        for obs_id in sorted(set(tip_rows) & set(green_rows)):
            left = tip_rows[obs_id]
            right = green_rows[obs_id]
            left_without_identity_composition = {
                key: value
                for key, value in _without_text(left).items()
                if key != "identity_composition"
            }
            right_without_identity_composition = {
                key: value
                for key, value in _without_text(right).items()
                if key != "identity_composition"
            }
            if left_without_identity_composition != right_without_identity_composition:
                real.append(obs_id)
                if first is None:
                    first = (
                        f"{source_id} {obs_id}\n"
                        f"tip   {_brief(left)}\n"
                        f"green {_brief(right)}"
                    )
            elif left["identity_composition"] != right["identity_composition"]:
                identity_composition_changes.append(obs_id)
            elif (
                left["value_text"] != right["value_text"]
                or left["identity_composition_text"]
                != right["identity_composition_text"]
            ):
                text_only.append(obs_id)
        real_total += len(real) + len(only_tip) + len(only_green)
        identity_composition_changes_total += len(identity_composition_changes)
        text_total += len(text_only)
        if first is None and only_tip:
            missing = tip_rows[only_tip[0]]
            first = f"{source_id} only tip {only_tip[0]}\n{_brief(missing)}"
        elif first is None and only_green:
            missing = green_rows[only_green[0]]
            first = f"{source_id} only green {only_green[0]}\n{_brief(missing)}"
        report[source_id] = {
            "tip": len(tip_rows),
            "green": len(green_rows),
            "only_tip": only_tip[:8],
            "only_green": only_green[:8],
            "real": real[:8],
            "identity_composition_changes": identity_composition_changes[:8],
            "decimal_text_only": len(text_only),
        }
    report["real_total"] = real_total
    report["identity_composition_changes_total"] = identity_composition_changes_total
    report["decimal_text_only_total"] = text_total
    report["first"] = first
    return report


def test_printed_residue_migrations_match_green_0418c0fd9(tmp_path: Path) -> None:
    tip = migrate_sources(tmp_path / "tip")
    green_fixture = json.loads(GREEN_FIXTURE.read_text(encoding="utf-8"))
    report = diff_payloads(tip, green_fixture["sources"])
    assert report["real_total"] == 2 * len(DECLARED_KEY_REPLACEMENTS), (
        report.get("first") or report
    )
    assert report["identity_composition_changes_total"] == 0, report
    assert report["decimal_text_only_total"] == 0, report
    assert all(
        report[source]["only_green"] == []
        for source in SOURCES
        if source != "kems-024-gibson-hubbard-1972"
    )
    assert report["kems-024-gibson-hubbard-1972"]["only_tip"] == sorted(
        DECLARED_KEY_REPLACEMENTS.values()
    )
    assert report["kems-024-gibson-hubbard-1972"]["only_green"] == sorted(
        DECLARED_KEY_REPLACEMENTS
    )
    new_rows = {
        str(row["id"]): row
        for row in tip["kems-024-gibson-hubbard-1972"]
    }
    green_rows = {
        str(row["id"]): row
        for row in green_fixture["sources"]["kems-024-gibson-hubbard-1972"]
    }
    for old_id, new_id in DECLARED_KEY_REPLACEMENTS.items():
        assert (
            green_rows[old_id]["species"],
            green_rows[old_id]["value"]["point"],
        ) == (
            new_rows[new_id]["species"],
            new_rows[new_id]["value"]["point"],
        )
    composition_changes = {
        source_id: source_report["identity_composition_changes"]
        for source_id, source_report in report.items()
        if isinstance(source_report, dict)
        and source_report["identity_composition_changes"]
    }
    row_id = (
        "kems-015-hashimoto-1983::"
        "hashimoto_1983_table1_starting_composition"
    )
    assert composition_changes == {}, composition_changes
    tip_rows = {str(row["id"]): row for row in tip["kems-015-hashimoto-1983"]}
    green_rows = {
        str(row["id"]): row
        for row in green_fixture["sources"]["kems-015-hashimoto-1983"]
    }
    # Green leaves Hashimoto's starting_Ave_ row out of identity composition;
    # an accepted printed mass map does not add a composition identity axis.
    assert tip_rows[row_id]["identity_composition"] is None
    assert green_rows[row_id]["identity_composition"] is None
    assert report["decimal_text_only_total"] == 0, report
