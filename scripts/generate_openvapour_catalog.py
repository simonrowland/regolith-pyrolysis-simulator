"""Regenerate the standalone pressure resource from admitted catalogue inputs."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from simulator.vapour_rail import catalog
from simulator.yaml_cache import load_cached_safe_yaml

SOURCE = ROOT / "data/vapor_pressures.yaml"
OUTPUT = ROOT / "openvapour/pressure_models.json"


# Match the complete source text so a revised derivation requires a fresh review.
_PHYSICAL_TEXT = (
    (
        ("SO2", "N2"),
        ("reaction", "basis"),
        "Landed literature pure-component correlation evaluated as a Stage-0 overhead disposition "
        "carrier.",
        "Literature pure-component saturation correlation.",
    ),
    (
        ("SO2", "N2"),
        ("reaction", "derivation"),
        "Premise: the condensed and gas formulas are identical and no O2 participates. Algebra: "
        "p_v=P_sat(T), activity is the explicit pure-condensed value one, and pO2 "
        "exponent=-nu_O2/nu_vapor=0/1=0. Unit check: tabulated pressure is Pa. Sanity: phase "
        "transfer conserves every atom and cannot debit the cleaned melt.",
        "Premise: the condensed and gas formulas are identical and no O2 participates. Algebra: "
        "p_v=P_sat(T), activity is the explicit pure-condensed value one, and pO2 "
        "exponent=-nu_O2/nu_vapor=0/1=0. Unit check: tabulated pressure is Pa. Sanity: phase "
        "transfer conserves every atom.",
    ),
    (
        ("Na", "Fe"),
        ("backsolve", "provenance", "composition_basis"),
        "VapoRock-supported silicate oxides; unsupported Stage 0 foulants removed, remaining "
        "oxides renormalized to 100 wt%",
        "VapoRock-supported silicate oxides, renormalized to 100 wt% after removing unsupported "
        "constituents.",
    ),
    (
        ("Fe",),
        ("provenance_disclosure", "source_citation", "references", 1, "citation"),
        "NIST Chemistry WebBook (REF-012), recorded for the separate pure_component_antoine Fe "
        "sidecar (1809-3134 K support). The vapour-rail compiler selects pressure_models[0], the "
        "VapoRock back-solved fit; in the builtin vapor-pressure runtime, REF-012 "
        "pure_component_antoine serves Fe through its 3133.345 K boiling point, then gas_fugacity "
        "at standard pressure applies above it.",
        "NIST Chemistry WebBook (REF-012), separate pure-component Fe Antoine fit (1809-3134 K "
        "support, boiling point 3133.345 K).",
    ),
    (
        ("H2O", "CO2", "CO", "CH4", "NH3", "HCN", "H2S", "HCHO", "C2H6", "HNCO"),
        ("pressure_models", 0, "derivation"),
        "Points are direct evaluations of the named literature correlation in its native pressure "
        "units, converted to Pa. Interpolation is log-pressure versus temperature; outside the "
        "source window the shared consequence-aware continuation computes and marks a "
        "non-certifying value instead of dropping the carrier.",
        "Points are direct evaluations of the named literature correlation in its native pressure "
        "units, converted to Pa. Interpolation is log-pressure versus temperature. Values outside "
        "the source window are marked extrapolations.",
    ),
    (
        ("K2",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 1.0 mol K2O per mol K2. Algebra gives 1.2045996884775 kg "
        "parent/kg vapor and 0.204599688477504 kg O2/kg vapor. Unit check: kg/kg. Sanity: "
        "1.2045996884775 = 1 + 0.204599688477504.",
        "Premise: parent stoichiometry is 1.0 mol K2O per mol K2. Algebra gives 1.2045996884775 "
        "kg parent/kg vapor and 0.204599688477504 kg O2/kg vapor. Unit check: kg/kg. Sanity: "
        "1.2045996884775 = 1 + 0.204599688477504.",
    ),
    (
        ("K2O_gas",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 1.0 mol K2O per mol K2O. Algebra gives 1 kg parent/kg vapor and "
        "0 kg O2/kg vapor. Unit check: kg/kg. Sanity: 1 = 1 + 0.",
        "Premise: parent stoichiometry is 1.0 mol K2O per mol K2O. Algebra gives 1 kg parent/kg "
        "vapor and 0 kg O2/kg vapor. Unit check: kg/kg. Sanity: 1 = 1 + 0.",
    ),
    (
        ("Mg2",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 2.0 mol MgO per mol Mg2. Algebra gives 1.65825961736268 kg "
        "parent/kg vapor and 0.658259617362683 kg O2/kg vapor. Unit check: kg/kg. Sanity: "
        "1.65825961736268 = 1 + 0.658259617362683.",
        "Premise: parent stoichiometry is 2.0 mol MgO per mol Mg2. Algebra gives 1.65825961736268 "
        "kg parent/kg vapor and 0.658259617362683 kg O2/kg vapor. Unit check: kg/kg. Sanity: "
        "1.65825961736268 = 1 + 0.658259617362683.",
    ),
    (
        ("MgO_gas",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 1.0 mol MgO per mol MgO. Algebra gives 1 kg parent/kg vapor and "
        "0 kg O2/kg vapor. Unit check: kg/kg. Sanity: 1 = 1 + 0.",
        "Premise: parent stoichiometry is 1.0 mol MgO per mol MgO. Algebra gives 1 kg parent/kg "
        "vapor and 0 kg O2/kg vapor. Unit check: kg/kg. Sanity: 1 = 1 + 0.",
    ),
    (
        ("Na2",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 1.0 mol Na2O per mol Na2. Algebra gives 1.34795912488601 kg "
        "parent/kg vapor and 0.347959124886007 kg O2/kg vapor. Unit check: kg/kg. Sanity: "
        "1.34795912488601 = 1 + 0.347959124886007.",
        "Premise: parent stoichiometry is 1.0 mol Na2O per mol Na2. Algebra gives "
        "1.34795912488601 kg parent/kg vapor and 0.347959124886007 kg O2/kg vapor. Unit check: "
        "kg/kg. Sanity: 1.34795912488601 = 1 + 0.347959124886007.",
    ),
    (
        ("Na2O_gas",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 1.0 mol Na2O per mol Na2O. Algebra gives 1 kg parent/kg vapor "
        "and 0 kg O2/kg vapor. Unit check: kg/kg. Sanity: 1 = 1 + 0.",
        "Premise: parent stoichiometry is 1.0 mol Na2O per mol Na2O. Algebra gives 1 kg parent/kg "
        "vapor and 0 kg O2/kg vapor. Unit check: kg/kg. Sanity: 1 = 1 + 0.",
    ),
    (
        ("Si2",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 2.0 mol SiO2 per mol Si2. Algebra gives 2.13932704290547 kg "
        "parent/kg vapor and 1.13932704290547 kg O2/kg vapor. Unit check: kg/kg. Sanity: "
        "2.13932704290547 = 1 + 1.13932704290547.",
        "Premise: parent stoichiometry is 2.0 mol SiO2 per mol Si2. Algebra gives "
        "2.13932704290547 kg parent/kg vapor and 1.13932704290547 kg O2/kg vapor. Unit check: "
        "kg/kg. Sanity: 2.13932704290547 = 1 + 1.13932704290547.",
    ),
    (
        ("Si3",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 3.0 mol SiO2 per mol Si3. Algebra gives 2.13932704290547 kg "
        "parent/kg vapor and 1.13932704290547 kg O2/kg vapor. Unit check: kg/kg. Sanity: "
        "2.13932704290547 = 1 + 1.13932704290547.",
        "Premise: parent stoichiometry is 3.0 mol SiO2 per mol Si3. Algebra gives "
        "2.13932704290547 kg parent/kg vapor and 1.13932704290547 kg O2/kg vapor. Unit check: "
        "kg/kg. Sanity: 2.13932704290547 = 1 + 1.13932704290547.",
    ),
    (
        ("SiO2_gas",),
        ("stoichiometry_derivation",),
        "Premise: parent debit is 1.0 mol SiO2 per mol SiO2. Algebra gives 1 kg parent/kg vapor "
        "and 0 kg O2/kg vapor. Unit check: kg/kg. Sanity: 1 = 1 + 0.",
        "Premise: parent stoichiometry is 1.0 mol SiO2 per mol SiO2. Algebra gives 1 kg parent/kg "
        "vapor and 0 kg O2/kg vapor. Unit check: kg/kg. Sanity: 1 = 1 + 0.",
    ),
    (
        ("FeO_association_gas",),
        ("stoichiometry_derivation",),
        "Ledger transfer is one mol FeO parent to one mol FeO vapor, so parent/vapor mass ratio "
        "is 1 kg/kg and no O2 coproduct is booked. The gas-association reaction below controls "
        "pressure only; it does not double-book the oxygen already present in the FeO debit.",
        "One mol FeO parent transfers to one mol FeO vapor, giving a parent/vapor mass ratio of 1 "
        "kg/kg and no O2 coproduct. The gas-association reaction controls pressure only.",
    ),
)


def _physical_rows(payload):
    rows = {key: row for family in payload["families"].values()
            for key, row in family["physical_properties"]["species"].items()}
    for species, path, before, after in _PHYSICAL_TEXT:
        for key in species:
            target = rows[key] = deepcopy(rows[key])
            for part in path[:-1]:
                target = target[part]
            if target[path[-1]] != before:
                raise ValueError(f"Review changed physical text for {key} at {path}")
            target[path[-1]] = after
    return rows


def _select(record, fields):
    return {key: value for key, value in record.items() if key in fields}


def _provenance(item):
    result = _select(item, {
        "source", "source_id", "observation_id", "observation_ids", "status",
        "law_provenance", "role", "phase_branch", "species_id", "species",
        "citation", "fit_residual_dex", "K_p_1300K_atm", "evidence_tier",
    })
    if result.get("source", "").startswith((
        "internal review", "private research", "vp-acquire-", "VR-7 ", "U0 ",
    )):
        del result["source"]
    return result


def _row(row):
    physical = _select(row, {
        "formula", "molar_mass_g_mol", "parent_oxide", "reaction", "stoichiometry_derivation",
        "source_activity_basis", "stoich_oxide_per_vapor", "stoich_O2_per_vapor",
        "source_oxide_mol_per_vapor_mol", "source_O2_mol_per_vapor_mol",
        "oxide_activity_exponent", "pO2_exponent", "pO2_reference_bar", "fit_target",
        "pure_component_antoine", "pure_component_saturation", "liquid_oxide_standard_reaction",
        "thermochemistry_uncertainty", "residual_dex", "source_drift_dex", "gamma_domain_K",
        "gas_thermo_fit_domain_K", "confidence_tier", "authority_class",
    })
    disclosure = row["provenance_disclosure"]
    physical["temperature_domain"] = disclosure["temperature_domain"]
    if "value" in disclosure["fit_kind"]:
        physical["fit_kind"] = disclosure["fit_kind"]["value"]
    physical["source_reactions"] = []
    for reaction in row["source_reactions"]:
        terms = _select(reaction, {"id", "reactants", "products", "thermodynamic_standard_state"})
        if "activity_input" in reaction:
            terms["activity_input"] = _select(reaction["activity_input"], {
                "component_id", "standard_state", "activity_model",
            })
        physical["source_reactions"].append(terms)
    if "backsolve" in row:
        physical["backsolve"] = _select(row["backsolve"], {
            "feedstock_grid", "fO2_convention", "activity_formula", "target", "residual_dex",
        })
        physical["backsolve"]["provenance"] = _select(row["backsolve"]["provenance"], {
            "temperature_K", "composition_basis", "fit_objective", "n_samples", "generated_by",
        })
    if isinstance(physical.get("reaction"), dict):
        reaction = _select(row["reaction"], {
            "formula", "basis", "exponent_oxide", "exponent_pO2", "activity_basis",
            "fit_form", "pressure_standard_Pa", "standard_pressure_Pa", "pO2_reference_bar",
            "source", "source_urls", "source_table_values", "fit_residual_dex",
            "source_table_log10_P_ref_Pa", "derivation",
        })
        if "source" in reaction:
            reaction["source"] = reaction["source"].removesuffix("; verified extraction private research note")
        physical["reaction"] = reaction
    if "pure_component_antoine" in physical:
        physical["pure_component_antoine"] = _select(row["pure_component_antoine"], {
            "A", "B", "C", "source", "valid_range_K", "fit_range_K", "source_certified_range_K",
            "construction_support_range_K", "segments", "default_segment", "source_urls",
            "source_equation", "source_equation_range_K", "fit_source_phase", "source_basis", "provenance_class",
            "max_abs_log10_residual_vs_source", "max_table_residual_fraction",
        })
        if "segments" in physical["pure_component_antoine"]:
            physical["pure_component_antoine"]["segments"] = [
                {k: v for k, v in segment.items() if k != "source_certification"}
                for segment in row["pure_component_antoine"]["segments"]
            ]
    if "pure_component_saturation" in physical:
        physical["pure_component_saturation"] = {
            k: v for k, v in row["pure_component_saturation"].items() if k != "source_certification"
        }
    physical["source_citation_status"] = disclosure["source_citation"]["status"]
    references = disclosure["source_citation"].get("references", [])
    if references:
        physical["references"] = [
            _select(ref, {"source_id", "citation", "locus", "measurement_surface", "role"})
            for ref in references
        ]
    model, = row["pressure_models"]
    pressure = _select(model, {
        "fit_target", "pressure_kind", "species_basis", "valid_domain", "provenance",
        "evaluator_family", "source_reaction_id", "activity_semantics", "oxygen_fugacity_channel",
        "reference_pressure_model", "activity_exponent", "pO2_exponent", "pO2_reference_bar",
        "anchor_disagreement", "coefficients", "base_reference_pressure_model", "base_vapor_formula",
        "gas_exchange_reaction", "species_thermo", "pure_condensed_phase_identity", "points",
        "availability", "reference_pressure_Pa", "composition_mode", "pO2_exponent_derivation",
    })
    pressure["provenance"] = [entry for item in model["provenance"] if (entry := _provenance(item))]
    if "pure_condensed_phase_identity" in pressure:
        pressure["pure_condensed_phase_identity"] = _select(
            model["pure_condensed_phase_identity"], {"component_id", "phase"}
        )
    if "derivation" in model:
        pressure["derivation"] = model["derivation"].replace(
            " (internal review reference retarget; was retired activity-folded pseudo_psat)", ""
        ).partition(" Do not restore")[0]
    if "reference_pressure_model" in pressure:
        pressure["reference_pressure_model"] = _select(
            model["reference_pressure_model"], {"evaluator_family", "coefficients"}
        )
        reference = model["reference_pressure_model"]
        if "derivation" in reference:
            pressure["reference_pressure_model"]["derivation"] = reference["derivation"][reference["derivation"].index("Premise:"):]
    if "marked_extrapolation" in pressure["valid_domain"]:
        marked = pressure["valid_domain"]["marked_extrapolation"]
        pressure["valid_domain"] = dict(pressure["valid_domain"], marked_extrapolation=_select(
            marked, {"base_fit_domain_K", "max_base_incoherence_dex_at_2073_K"}
        ))
    if "t431_correlations" in row and pressure["evaluator_family"] in {"antoine", "standard_reaction_term"}:
        physical["source_uncertainty"] = row["t431_uncertainty"].partition("; published 0.8")[0]
        physical["source_correlations"] = [
            _select(item, {"id", "gas_species", "condensed_reservoir", "reaction", "source_form",
                           "pressure_form", "runtime_form", "standard_pressure", "valid_range_K",
                           "coefficient_uncertainty", "source"})
            for item in row["t431_correlations"]
        ]
    return physical, pressure


def _observations(source, extract, ids):
    records = {
        obs["observation_id"]: obs
        for row in extract["species"].values()
        for obs in row["observations"]
    }
    for oid in ids:
        observation = records[oid]
        values = catalog._thermo_extract_observation(
            {"source_id": source, "observation_id": oid}, field=source
        )
        if "citation" in values:
            values["citation"] = values["citation"].removesuffix("; HT-C8 Wave-2 reviewed candidate row")
        values["locator"] = _select(observation["locator"], {
            "table", "record", "authors", "page_date", "url", "source_path",
        })
        values.update(_select(observation, {"phase", "T_range_K", "units", "uncertainty"}))
        values["reference_state"] = observation["standard_state"]
        yield oid, values


def projection():
    raw = SOURCE.read_bytes()
    payload = load_cached_safe_yaml(raw)
    rail = catalog.compile_vapour_rail_catalog(payload, emit_u0_request_rules=False)
    extracts = {}
    for source, dependency in catalog._thermo_extract_dependencies(payload).items():
        extract = catalog._load_thermo_extract(source, field=source)
        extracts[source] = {
            "source": _select(extract["source"], {"citation", "url", "year"}),
            "file": (catalog._THERMO_EXTRACT_DIR / f"{source}.yaml").relative_to(ROOT).as_posix(),
            "sha256": dependency["extract_sha256"],
            "observations": dict(_observations(source, extract, dependency["observation_ids"])),
        }
    rows = _physical_rows(payload)
    models = {}
    for family_id, family in payload["families"].items():
        for species in family["physical_properties"]["species"]:
            compiled = rail.species[species]
            row, model = _row(rows[species])
            models[species] = {
                "family_id": family_id,
                "validation_status": compiled.validation_status.value,
                "row": row,
                "model": model,
                "kinetics": _select(family["vaporisation_coefficients"], {
                    "extrapolation_policy", "out_of_range_status", "acquisition_flag",
                }),
            }
    return {
        "file": SOURCE.relative_to(ROOT).as_posix(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "extracts": extracts,
        "models": models,
    }


def render(data):
    return (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()


if __name__ == "__main__":
    OUTPUT.write_bytes(render(projection()))
