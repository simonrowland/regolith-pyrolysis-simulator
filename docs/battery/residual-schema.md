# Battery residual serialization

Battery residuals are serialized from the typed records in
`simulator/battery/records.py` by `residual_to_plain()` and `to_plain()`.
Enum values are written as their tokens, and optional `None` fields are omitted.

`Residual.fo2_mode` and `Notice.fo2_mode` are optional typed fields:

| Token | Meaning |
|---|---|
| `engine_intrinsic` | The engine calculated its redox state without a supplied fO2. |
| `shared_ladder` | The row's resolved fO2 condition came from the shared ladder. |

The notice that establishes a mode carries the same `fo2_mode` token.
Mode-labeled residual keys include that token so records from distinct
conditions remain separate. Residuals without a resolved or requested fO2
mode omit the field.

Activity `reference_state.convention` may be `temkin` for the ideal-ionic
solution interpretation of FeO activity: the Fe²⁺ fraction on the cation
sublattice multiplied by the O²⁻ fraction on the anion sublattice, including
silicate anions. For pure FeO both fractions are one, so `a_FeO = 1`.

**Definitional exclusions.** A residual with `status = "excluded"` carries an
`exclusion` object with `kind = "definitional-identity"`, a human-readable
`reason`, and the resolved `reaction`. It has no numeric or refusal payload
and is never score eligible. This exclusion is used for elemental formation
identities whose formula, phase, canonical allotrope, and charge match that
source's reference species at the observation temperature. The canonical
allotrope is `canonical_element_allotrope`: boron `beta` and
`beta_rhombohedral` are one allotrope, and a `reference` polymorph is the
JANAF element state at that temperature. A USGS B1259 row uses that source's
element schedule at the same temperature. A USGS B1452 row resolves its
generator `reference` stamp through that JANAF lookup. A Bulletin 677 row uses
that bulletin's printed element table at the same temperature, including the
diatomic-gas reference it prints for sulfur, selenium, and tellurium
compounds. When that table names no species, the reference is the JANAF table
at the source's cited pressure. A stated-default JANAF notice stays on the row
and is not itself an exclusion. An omitted polymorph
matches the resolved species when the formula and phase match and the lookup
names a species. An unresolved lookup is not an exclusion, and the printed
magnitude is not an input. It applies to ΔfH, ΔfG, and
log Kf only; other properties for that species remain ordinary comparisons. Older residuals omit
the optional `exclusion` field and retain their existing status tokens.

For Distin, keep the measured reference distinct from that model
interpretation. The measured activity is the oxygen ratio against the
nonstoichiometric oxide saturated with liquid iron; the source then converts
it to a stoichiometric standard. The scorer's iron-saturation reference owner
uses the Darken & Gurry factor for that conversion. Its N₀ payload describes
the saturation composition and comparison band and is not an additional
activity divisor.

The `composition_binary_complement` notice records a binary composition
derived as the complement of a printed caption mole percent. Such residuals
remain visible in the `binary-complement-composition` flagged stratum.

The `composition_oxide_from_element_mass_percent` notice records oxide mole
fractions computed by stoichiometry from printed element mass percent, when
those oxides account for the whole sample. The reason carries the printed
oxide sum in wt%, read from the derivation inputs. Such residuals remain
visible in the `oxide-from-element-mass-percent-composition` flagged stratum.

The `stated_default_condensed_phase` notice records a d-460 `cr` or `l` phase
default for a condensed reservoir whose source leaves phase unstated. Its
reason names the chosen token, temperature, and melting-point source. Residuals
with this notice remain visible in the `stated-default-condensed-phase` flagged
stratum.

The `species-identified-by-composition` notice records a NASA CEA gas
prediction selected by element composition after its exact formula lookup
misses. Its reason carries the printed string, chosen CEA record, candidate
records, and size (`unsized` when no isomer gap applies).

NASA CEA gas identity notices predict with the selected record and remain in
the `nasa-cea-species-identity-inferred` flagged stratum, outside the clean
compilation aggregate. `isomer_mismatch` means the printed conformer differs
from the CEA record's conformer; `isomer_selected_by_formula_order` records a
choice from a non-Hill formula; and `isomer_default_ground_state` records the
ground-state default for an unresolved isomer. Each notice names the printed
string, selected record, candidates, and size. An unsized mismatch may include
the JANAF-printed ΔfH298 gap as context.

**Range-only NASA-9 fit points.** An accepted fit with no source-printed grid is
evaluated at `Tmin`, `Tmax`, and every interior multiple of 100 K. If that gives
more than 11 points, it is evaluated at 11 evenly spaced points including both
endpoints. The evaluator refuses temperatures outside the fit's validity range.
Each comparison carries the `evaluated_from_fit_on_declared_grid` notice; its
reason names the fit record, validity range, and grid rule. Points from one
fit quantity share a series id, so the grid is one flagged series rather than
independent measurements. NASA-9 comparison JSONL rows serialize these notices
in `notices`; excluded formation comparisons serialize their typed `exclusion`
and are counted as definitional rather than refused.

## Composition and liquidus storage rules

**Initial-charge-only compositions.** A composition with
`proxy_flag = "initial_charge_only"` is a printed starting charge, while the
datum it accompanies describes a later, depleted state. It is kept as sample
context and is never treated as the composition at the measured point. When
the source publishes no per-run composition, the point composition is stored
as unknown (missing input), and the residual carries a source-disagreement
notice that names the `initial_charge_only` role. Consumers may still predict
with the starting charge, but the residual stays flagged.

**Liquidus saturation rows.** A printed liquidus row (a liquid composition
saturated with a named solid at a printed temperature) is stored as a
`transition_temperature` quantity with subtype `liquidus`. The printed
temperature is the point value. The row's own printed liquid composition,
including any printed zero components, goes in `identity.composition`. The
saturating solid is kept in the point conditions as a cross-check. When the
source reports no starting charge, the experiment's initial composition stays
unknown and never inherits a row's liquid composition. Liquidus-temperature
prediction is an upcoming feature; until it ships, these rows are refused as
`quantity_not_predicted` before any engine is opened.
