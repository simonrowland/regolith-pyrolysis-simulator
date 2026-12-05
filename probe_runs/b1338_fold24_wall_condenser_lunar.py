"""b-1338 fold24 run-only probe. Not a test.

Lunar default run: lunar_mare_low_ti, 1000 kg, campaign C0, 400 h,
AUTO_APPLY, allow_fallback_vapor, allow_unmeasured_alpha_fallback.
Same setup as test_default_lunar_redox_runaway_acceptance.

Condenser inlet kg is the capture-pin inlet: the flux.species_kg_hr
passed into CondensationModel.route, summed by species and by the
melt campaign at that call.

Wall deposit kg is route()'s wall_deposit_by_species, summed the same
way. Crown hours are not given a duct axial profile. Sweep hours keep
the well-mixed exhaust partial. Duct hours use the local axial partial.

The controller runs this on the tip and on green. Do not pytest it.
"""

from __future__ import annotations

from simulator.condensation import CondensationModel
from simulator.runner import PyrolysisRun
from simulator.session import DecisionPolicy, drive_session


SPECIES = ("Fe", "Na", "K", "Mg", "SiO", "SiO2", "Cr", "Ca", "O2")


def main() -> None:
    wall_kg: dict[tuple[str, str], float] = {}
    inlet_kg: dict[tuple[str, str], float] = {}
    campaign_order: list[str] = []
    original = CondensationModel.route

    def measure(model, flux, melt):
        result = original(model, flux, melt)
        campaign = getattr(getattr(melt, "campaign", None), "name", None)
        campaign = str(campaign or getattr(melt, "campaign", "") or "")
        if campaign not in campaign_order:
            campaign_order.append(campaign)
        species = set(SPECIES)
        species.update(str(name) for name in flux.species_kg_hr)
        species.update(str(name) for name in result.wall_deposit_by_species)
        for name in species:
            key = (campaign, name)
            inlet = float(flux.species_kg_hr.get(name, 0.0) or 0.0)
            wall = float(result.wall_deposit_by_species.get(name, 0.0) or 0.0)
            if inlet == 0.0 and wall == 0.0 and name not in SPECIES:
                continue
            inlet_kg[key] = inlet_kg.get(key, 0.0) + inlet
            wall_kg[key] = wall_kg.get(key, 0.0) + wall
        return result

    CondensationModel.route = measure
    try:
        run = PyrolysisRun(
            feedstock_id="lunar_mare_low_ti",
            campaign="C0",
            hours=400,
            mass_kg=1000.0,
            allow_fallback_vapor=True,
            allow_unmeasured_alpha_fallback=True,
        )
        session = run._start_session()
        for _result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
            pass
    finally:
        CondensationModel.route = original

    seen = set(SPECIES)
    for campaign, species in list(wall_kg) + list(inlet_kg):
        seen.add(species)
        if campaign not in campaign_order:
            campaign_order.append(campaign)
    species_order = list(SPECIES) + sorted(seen - set(SPECIES))

    print("# b-1338 fold24 lunar default probe")
    print("# feedstock=lunar_mare_low_ti mass_kg=1000 campaign=C0 hours=400")
    print("# condenser_inlet_kg = sum of CondensationModel.route flux.species_kg_hr")
    print("# wall_deposit_kg = sum of route result.wall_deposit_by_species")
    print("# campaign = melt.campaign at route()")
    print("campaign\tspecies\twall_deposit_kg\tcondenser_inlet_kg")
    for campaign in campaign_order:
        for species in species_order:
            wall = wall_kg.get((campaign, species), 0.0)
            inlet = inlet_kg.get((campaign, species), 0.0)
            if wall == 0.0 and inlet == 0.0 and species not in SPECIES:
                continue
            print(f"{campaign}\t{species}\t{wall:.8g}\t{inlet:.8g}")
    print("# totals")
    for species in species_order:
        wall = sum(
            value for (campaign, name), value in wall_kg.items() if name == species
        )
        inlet = sum(
            value for (campaign, name), value in inlet_kg.items() if name == species
        )
        if wall == 0.0 and inlet == 0.0 and species not in SPECIES:
            continue
        print(f"TOTAL\t{species}\t{wall:.8g}\t{inlet:.8g}")


if __name__ == "__main__":
    main()
