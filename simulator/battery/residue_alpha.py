"""Independent vacuum-melt evaporation coefficients for residue and yield (d-277)."""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
import json
import os
from statistics import median

from simulator.alpha_kinetics import _evaluate_extracted_arrhenius_alpha
from simulator.physical_constants import CELSIUS_TO_KELVIN_OFFSET


def _points(row, donor):
    """Read the printed fields, never the quoted alternative reductions."""
    values = row["values"]
    if isinstance(values, list):  # Fedkin Table 3, "This work"
        for series in values:
            for point in series["temperature_values"]:
                yield series["gas_species"].removesuffix("(g)"), point["T_K"], point["alpha"]
    elif "rows" in values:  # Richter Table 1 also contains H2 runs.
        for run in values["rows"]:
            conditions = run.get("point_conditions")
            if conditions and conditions["atmosphere"]["state"]["value"].startswith("vacuum"):
                temperature = conditions["temperature_K"]["state"]["value"]["point"]
                yield run["element"], temperature, run["values"]["alpha"]
    elif "alpha_form" in values:
        # An Arrhenius fit is exactly linear in ln(alpha) versus 1/T.
        for temperature in donor["vacuum_range_K"]:
            alpha, _ = _evaluate_extracted_arrhenius_alpha(values["alpha_form"], temperature)
            yield values["gas_species"].removesuffix("(g)"), temperature, alpha
    elif "equal_components" in donor:
        # A component range is not a temperature trend (d-534).
        alpha = median(map(float, values["alpha_range"]))
        for species in donor["equal_components"]:
            for temperature in row["T_range_K"]:
                yield species, temperature, alpha


@lru_cache(maxsize=2048)
def _declared_extract(path, mtime_ns):
    # Avoid parsing the entire literature store to discover four declarations.
    payload = path.read_bytes()
    return payload if b"alpha_donor" in payload else None


def donor_pool():
    from pathlib import Path
    from simulator.battery.migrate import LITERATURE

    with os.scandir(LITERATURE / "extracts") as entries:
        payloads = tuple(
            payload for entry in sorted(entries, key=lambda e: e.name)
            if entry.name.endswith(".yaml")
            if (payload := _declared_extract(Path(entry.path), entry.stat().st_mtime_ns))
        )
    return _donors(payloads, (LITERATURE / "works/ALIASES.yaml").read_bytes())


@lru_cache(maxsize=2)
def _donors(payloads, alias_payload):
    from simulator.battery.migrate import _load_yaml_text

    aliases = _load_yaml_text(alias_payload)["aliases"]
    donors = []
    rejected = []
    for payload in payloads:
        doc = _load_yaml_text(payload)
        donor = doc.get("extraction", {}).get("alpha_donor")
        if not donor:
            continue
        paper = doc["source_id"]
        owners = donor.get("data_owners")
        if (not isinstance(owners, list) or not owners
                or any(not isinstance(o, str) or o not in aliases for o in owners)):
            rejected.append((donor["family"], f"{paper}: missing, empty or unknown data_owners"))
            continue
        records = {
            row["observation_id"]: row
            for block in doc["species"].values()
            for section in ("context", "observations")
            for row in block.get(section) or ()
            if row.get("observation_id") in donor["records"]
        }
        for key in donor["records"]:
            row = records[key]
            runs = defaultdict(lambda: defaultdict(list))
            for species, temperature, alpha in _points(row, donor):
                runs[species][float(temperature)].append(float(alpha))
            for species, temperatures in runs.items():
                points = {t: median(alphas) for t, alphas in temperatures.items()}
                donors.append((paper, donor, species, key, row["locator"], points))
    # A joint fit already represents its contributing papers. If excluded,
    # the independent subset (e.g. 2002 vacuum for 2007) remains eligible.
    donors.sort(key=lambda item: -len(item[1]["data_owners"]))
    return aliases, donors, rejected


def alpha_cache_key(observation, experiment=None):
    extraction = (observation.provenance or {}).get("residue_alpha", {})
    families = extraction.get("starting_melt_families")
    if not families:
        return None
    inputs = (extraction, donor_pool(), getattr(experiment, "work_id", None))
    return sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _interpolate(points, temperature, rounded):
    # Fedkin reports integer K for Celsius setpoints. Match those exact
    # setpoints but retain printed K for off-grid distances and interpolation.
    if rounded and round(temperature) in points:
        celsius = round(temperature - CELSIUS_TO_KELVIN_OFFSET)
        if temperature == celsius + CELSIUS_TO_KELVIN_OFFSET:
            return points[round(temperature)], 0.0
    t = min(max(temperature, min(points)), max(points))
    if t in points:
        return points[t], abs(temperature - t)
    lo = max(k for k in points if k < t)
    hi = min(k for k in points if k > t)
    weight = (1 / t - 1 / lo) / (1 / hi - 1 / lo)
    return points[lo] * (points[hi] / points[lo]) ** weight, 0.0


def independent_alphas(document, experiment_id, temperature_K, *, vacuum, sample=None,
                       inventory=None, flags=None, work_id=None):
    families = document.get("extraction", {}).get("starting_melt_families", {})
    target = families.get(experiment_id.rsplit("::", 1)[-1], families.get("all"))
    if not target or not vacuum:
        return {}
    pool = defaultdict(list)
    counted = defaultdict(set)
    aliases, candidates, rejected = inventory or donor_pool()
    if flags is not None:
        for family, reason in rejected:
            if family in target:
                flags.add(f"mass_loss_alpha_ineligible: {reason}")
    source = aliases.get(document.get("source_id"))
    if not source and not work_id:
        if flags is not None:
            flags.add("mass_loss_alpha_ineligible: unresolved target work identity")
        return {}
    phase = document["extraction"].get("run_phases", {}).get(sample)
    for paper, donor, species, key, locator, points in candidates:
        owners = {aliases.get(paper, paper), *(aliases[o] for o in donor["data_owners"])}
        if (donor["phase"] != "melt" or donor["gas"] != "vacuum"
                or donor["family"] not in target or source in owners or work_id in owners
                or counted[species] & owners):
            continue
        counted[species].update(owners)
        alpha, distance = _interpolate(points, temperature_K, donor.get("rounded_kelvin"))
        pool[species].append({
            "paper": paper, "data_owners": donor["data_owners"], "record": key,
            "family": donor["family"], "pressure_model": donor["pressure_model"],
            "locator": locator, "alpha": alpha, "T_range_K": [min(points), max(points)],
            "held_distance_K": distance,
            **{k: donor[k] for k in ("assumption", "evidence", "limit") if k in donor},
        })
    fits = {}
    for species, donors in pool.items():
        values = [d["alpha"] for d in donors]
        fits[species] = {
            "alpha": median(values), "donors": donors,
            "band": [min(values), max(values) if len(values) > 1 else 1.0],
            "source_observation_id": " + ".join(d["record"] for d in donors),
            "temperature_K": temperature_K, "alpha_form_type": "independent_median",
        }
        if phase and phase["state"]["value"] == "partly_molten":
            fits[species]["band"] = [phase["lower_alpha"], 1.0]
            fits[species]["phase"] = phase
    return fits
