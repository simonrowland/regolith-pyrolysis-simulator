# Engine patches

Local fixes and features for the third-party thermodynamic engines, held here **pending
upstream adoption**. The engine checkouts live outside this repo and may be editable installs
anywhere on disk, so their working trees are not version-controlled by us — which means an
unpatched local edit is invisible drift. This directory is the tracked record.

**Rule: no engine edit lives only in a sibling working tree.** If it matters, it is a patch here.

## Why this exists

On 2026-08-08 an audit found four species added to VapoRock's gas CSVs and a matching
`equil.py` edit sitting uncommitted in `../VapoRock`, with no record anywhere in this repo. A
measurement written against the *upstream* table reported a defect the working tree had already
fixed. That is the failure mode this directory prevents.

## Layout

```
patches/
  <engine>/
    UPSTREAM.pin                 # remote URL + base SHA the patches apply to
    NNNN-<slug>.patch            # ordered, each independently revertible
  scripts/enginepatch.sh         # one tool, three verbs: apply | refresh | verify
```

`mace/` differs from the checkout-based engines: its patches target the pip-installed
package (site-packages of a named venv), pinned by released version rather than git SHA.
Same rule applies — an edited site-packages with no patch here is invisible drift.

Patches are ordered and cumulative. Apply `0001` before `0002`.

The lock in `openvapour/install/engines.lock.toml` lists the patches for each
locked build. The relative links here are navigation aids. Shell `apply` and
`verify` read each named patch from `openvapour/install/patches/<engine>/` when
present, falling back to the local patch file. Edit locked patches in the package.
Both shell commands use the checkout-specific STATUS here, so the sibling
MAGEMin checkout gets only 0002. The installer uses all four locked patches.
For a fresh editable VapoRock checkout, run `patches/scripts/enginepatch.sh apply vaporock`
then `patches/scripts/enginepatch.sh verify vaporock`. The installer alone leaves
VapoRock unpatched.

## Checkout resolution

`patches/scripts/enginepatch.sh` resolves checkout-based engines from the interpreter that
runs the simulator. Use `--python PATH` to select it; without that option the tool tries the
repo's `.venv/bin/python`, the main checkout's `.venv/bin/python` when running from a pooled
worktree, then `python3`. It uses import-spec lookup for the engine's top-level package and
walks from the package source to the Git toplevel, so editable installs are checked where the
simulator actually loads them. Every `status` and `verify` line prints `RESOLVED=...`. During
`verify`, a located tree that differs from the `UPSTREAM.pin` `checkout:` path emits a warning
naming both paths and states that the located tree is the one being verified. Path-valued
`KEY=value` fields use single-quoted shell values, keeping paths with spaces in one
value. If spec lookup finds nothing, `verify` reports `NOT-LOADED` and keeps its
historical fallback selection;
`UPSTREAM.pin` `checkout:` is not a verification target. Relative `checkout:` paths used for
the warning are resolved from the main checkout, not a pooled worktree.

If a package is not importable, set its explicit checkout override:
`VAPOROCK_CHECKOUT`, `THERMOENGINE_CHECKOUT`, `PYSULFSAT_CHECKOUT`, or `SULFLIQ_CHECKOUT`
(the latter retains its `~/Repos/sulfliq` default). `status` and `verify` fail when an importable checkout is not a
Git tree at its pinned `UPSTREAM.pin` `base_sha`; `status` retains its normal checkout resolution,
and `verify` does not use the pin checkout when spec lookup finds no package.
`apply` and `refresh` act on the resolved tree and refuse an override path the selected
interpreter does not load unless `--force-path` is supplied.

`verify` reports the resolution and patch state separately:

| status | meaning | exit 0 |
|---|---|---|
| `MATCH` | Interpreter import, pinned base, and patch set all match. | yes |
| `ASSERTED` | Tree came from an explicit `*_CHECKOUT` override; `PATCH=MATCH` or `PATCH=DRIFT` is printed, but import was not verified. | only with `--allow-asserted` and `PATCH=MATCH` |
| `NOT-LOADED` | Engine is not importable; the historical fallback state is printed as `FALLBACK=...`. | with `--allow-not-loaded` when `FALLBACK=MATCH` or `FALLBACK=UNRESOLVED` |
| `DRIFT` / `MISSING` / `FAILED` | Patch contents, checkout, or validation failed. | no |

## Inventory

### vaporock — package `vaporock` @ `0159678`

| # | patch | STATUS | note |
|---|---|---|---|
| 0001 | `mn-ni-co-carriers` | **applied** | local, not submitted |
| 0002 | `janaf-multi-interval-closure` | **applied** | local, **submit upstream** |
| 0003 | `condensate-na2o-al2o3-liquid-rows` | **unapplied** | data-table correction |
| 0004 | `gas-rows-from-openimcc-janaf` | **unapplied** | gas-table refresh |
| 0005 | `na2o-liquid-janaf` | **unapplied** | supersedes the Na₂O(l) row of 0003 |

**0001 — Mn/Ni/Co/NiO gas carriers.** Adds Mn/Ni/Co to `Vapor.atom_mass`, the four gas rows to
all three JANAF CSVs, and MnO/NiO/CoO to `_get_melt_oxides_comp`. MELTS already carries
`MnSi0.5O2`, `NiSi0.5O2`, `CoSi0.5O2` endmembers, so no new mixing parameters were needed —
this is gas-side data plus the melt-oxide basis rows. Verified: atom balance clean across all
three databases (13 oxides, zero unbalanced species). **Both halves are load-bearing** — adding
the CSV rows without the oxide-basis rows makes `_get_rxn_coefs`' `lstsq` return an
atom-unbalanced reaction with residual 1.0, silently, because VapoRock keeps `out[0]` and
discards `out[1]`.

**0002 — multi-interval Shomate closure.** `_calc_gibbs_species_JANAF` built its
`np.piecewise` branches as `lambda T: self._janaf_G(T, icoef)` inside the interval loop. Python
closures capture the variable, so every branch resolved to the **last** interval's
coefficients. Harmless for single-interval `JANAF0`; corrupting for the multi-interval
`JANAF`/`JANAF-full` databases — i.e. exactly the rows carrying coverage above ~2000 K. Fixed
with default-argument capture. Also removes a leftover `Mg2(g)` debug `print`.

Verified on all 11 multi-interval species (`O2, Mg, Mg2, AlO, AlO2, SiO, Si2, K, CrO, CrO2,
CrO3`): 0 of 11 now evaluate to the wrong interval. Pre-fix `Mg2(g)` worst absolute error: **5.838 MJ/mol** (re-verified 2026-08-09).

**0003 — condensate Na₂O(l) and Al₂O₃(l) rows.** Fixes two transcription defects in
VapoRock's `data/condensate-thermo-data.csv`. VapoRock's own solver does not read this file, so
its results are unchanged; the correction matters to consumers that use the file as a
Lamoreaux liquid-oxide table (for example openimcc's gas layer), where those rows set the Na and
Al gas pressures.

**0004 — gas rows from openimcc JANAF.** Replaces the JANAF-fitted gas rows for 35 species with
openimcc's packaged JANAF Shomate rows, splitting the base rows at the source interval bounds.
Na₂O(g) and K₂O(g) are excluded because their openimcc provenance is not JANAF.

**0005 — Na₂O(l) from JANAF.** Replaces the Na₂O(l) row introduced by 0003 with the two JANAF
(4th ed.) rows packaged by openimcc. The Al₂O₃(l) row from 0003 is unchanged.

`patches/vaporock/tools/` holds the build and validation scripts for 0004 and 0005.

### thermoengine — package `thermoengine` @ `df7a5f4`

| # | patch | STATUS | note |
|---|---|---|---|
| 0001 | `comp-hashability` | **applied** | local, not submitted |
| 0002 | `mu-lifetime` | **unapplied** | see finding below |

**0001** adds `__hash__` to `chem_library.Atom` and `unsafe_hash=True` to the `Comp` dataclass
family, so compositions can be used as dict keys / set members.

**0002 — found unapplied when this directory was created (2026-08-08).** The first `verify`
run flagged it. Checked against the checkout at `df7a5f4`: `muComponentsWrapper` (the patched
form) appears **0 times**, so the fix is neither applied locally nor adopted upstream. The
patch itself covers **all 11 `.m` files** carrying the unfixed `double *muComponents = [[self
getChemicalPotential…]]` pattern (an earlier revision of this note wrongly called it partial —
verified 2026-08-09 by reading the patch hunks: 11 distinct `+++ b/src/*.m` targets).

Left unapplied deliberately. These are ObjC sources behind a shipped compiled extension, so
applying the patch without rebuilding PhaseObjC changes nothing, and a rebuild is a larger
decision than a patch-directory tidy-up. Recorded rather than silently "fixed". If PhaseObjC
is ever rebuilt, apply this first. (2026-08-09 upstream recon: ObjC rebuilds are a dying path —
ThermoEngineLite is the active successor — so the realistic upstream play is filing the defect
writeup as an issue, keeping this patch as our local record.)

Narrative for both, plus the oxygen-buffer defect, stays in `docs/thermoengine-patches.md` —
that file is the upstream **contribution writeup**; this directory holds the applicable diffs.

### STATUS files

Each engine dir carries a `STATUS` file mapping patch → `applied | unapplied | upstreamed`.
`apply` and `verify` skip anything marked `unapplied`, so a deliberately-parked patch does not cry wolf
forever — but the state is explicit and reviewable rather than implied by absence.

### pysulfsat — package `PySulfSat` @ `ed7c4a0`

Clean. No local patches.

### magemin — v1.9.6 / upstream `40ed109`

Four fixes held as patches pending upstream (not yet filed): `0001`-`0003` share the draft
pull-request description in `patches/magemin/UPSTREAM-PR.md`; `0004` has its own draft in
`patches/magemin/UPSTREAM-SUBMISSION.md`:

- `0001` THERMOCALC `aMgO`: the `tc` branch of `compute_activities()` never stored the periclase
  `gbase`, so `aMgO` printed `exp(Gamma_MgO/RT)` (~1e-21). Until the adapter-side recompute
  ships, the simulator's MAGEMin adapter takes that printed `aMgO` as is, so an unpatched build
  passes the ~1e-21 value through; the planned fix recomputes `aMgO` from the same run's
  `Gamma_MgO` and periclase energy.
- `0002` LP loop: the iteration cap also required `PC_checked == 2`, so the loop could fail to
  terminate and overrun its diagnostic arrays. Found as an unrecorded edit in the sibling
  `../MAGEMin` checkout and recorded here; not reproduced in a 164-point sweep.
- `0003` sb21 `aFeO`: the four-cation wustite scaling was computed and then overwritten
  (printed aFeO ~5.6e25 for a basaltic sb21 bulk; 0.473 after). sb24 has no `FeO` oxide; its
  `aFeO` comes from the later Fe+O block, which already divides by 4 and is not touched.
- `0004` headless singleton MPI defaults: exclude hwloc's unused OpenCL probe and set local
  transport defaults for standalone MPI launches. Draft issue and PR text are in
  `patches/magemin/UPSTREAM-SUBMISSION.md`.

The patch files keep MAGEMin's CRLF line endings: apply them with `git am --keep-cr` (or `git apply`),
and edit them byte-safely. `enginepatch.sh` maps
`magemin` to `../MAGEMin` (override with `MAGEMIN_CHECKOUT`); `STATUS` describes that sibling
checkout. Studio runtime build C uses the engine lock and `install-engines.py` to apply patches
0001–0004 in order. C adds 0001 and 0003 to B. Physics d-392 found C production-neutral: empty
golden regen, byte-identical `sio_yield`, and zero scored battery rows move. It changes only
native MAGEMin `aMgO` (Kume305: 1.287e-21 -> 0.466, measured 0.327), which only the battery
scorer reads.

### alphamelts — bundled 2.3.1 arm64 artifact / upstream `957b8f5`

The bundled executable crashes on Fe-free melts with an imposed absolute
fO2 (the two-component Na2O-SiO2 / K2O-SiO2 files are one instance, not
the predicate). `patches/alphamelts/` holds the pinned minimal reproduction
and an upstream bug-report draft. No engine patch exists: the
upstream source is public, but no source checkout is present beside this repo;
the local install is the compiled `alphamelts-app-2.3.1-macos-arm64` bundle.
The simulator refuses that measured crash family before launch (typed as
engine-crash, not out-of-domain) and catches other signal exits as typed
diagnostics.

alphaMELTS is AGPL-3.0. Redistribution of a patched alphaMELTS build is not
planned for this release.

### mace — pip 0.3.16 (venv site-packages; no checkout)

- `0001-mps-device-aware-energy-accumulation.patch` — MPS has no float64; the
  energy-accumulation dtype follows the device. Verify per environment with
  `patches/mace/verify-applied.sh <venv-python>` (0 applied / 1 absent /
  2 cannot-determine, and 2 refuses on purpose).

### sulfliq — `~/Repos/sulfliq` @ `89d345a`

| # | patch | STATUS | note |
|---|---|---|---|
| 0001 | `cmake-python-executable` | **applied** (local checkout) | setup.py must pass `Python_EXECUTABLE` so FindPython does not link newest Homebrew CPython |

**0001** fixes the ABI mismatch class (PyPI wheel / naive `pip install .` on multi-Python macOS hosts produces `SulfLiq.cpython-314` under a 3.12 site-packages tree). Same pain as ThermoEngine issues #9/#12/#27. Submit upstream to ENKI-portal/sulfliq.

Provider status: **staged** — `simulator/melt_backend/sulfliq_matte.py` (a_FeS) is ready for its
consumer, sulfur routing, which is an upcoming feature. It has no runtime caller yet, so do not
read its presence as a wired capability.

## Two-install policy: reference vs production

Two VapoRock installs live side by side:

- **production** — the full high-T fork: all patches, the fitted mid-band tables, raised
  temperature bands. This is what the simulator runs; the whole point is useful numbers
  above 1950 K.
- **reference** — upstream at pin + **bugfix patches only**. It exists to backcheck the fork
  over the mainline-supported band (1350–1950 K). A *pristine* reference would be the wrong
  reference: the fork differs from mainline by both correctness fixes and capability
  extensions, and pristine A/B conflates "we fixed a bug" with "we extended the range" —
  the capability delta is the only thing the A/B should isolate.

**Classification rule:** a patch belongs in the REFERENCE install **iff** it corrects
incorrect behaviour in something mainline already claims to do; it stays
**PRODUCTION-ONLY iff** it extends what mainline does.

Current classification (confirm at build time):

| patch | install class | rationale |
|---|---|---|
| vaporock 0002 `janaf-multi-interval-closure` | reference | bugfix — mainline claims multi-interval evaluation |
| vaporock 0003 `condensate-na2o-al2o3-liquid-rows` | reference | bugfix — corrects two transcribed rows of a table mainline ships |
| vaporock 0004 `gas-rows-from-openimcc-janaf` | not yet classified | source replacement of gas fits; classify before it enters either build |
| vaporock 0005 `na2o-liquid-janaf` | not yet classified | source replacement of the 0003 Na₂O(l) row; classify with 0004 |
| a future `tmax-domain-check` patch | reference | makes mainline enforce its own declared limits; raises none |
| thermoengine 0001 `comp-hashability` | **neither as-is** | the classic `unsafe_hash=True` form raises `RecursionError` on `hash(OxideMolComp)`/`hash(ElemMolComp)` through the `elem_comp=self` self-reference (verified live). The reference (and eventually production) build needs a `0001b` explicit-`__hash__` variant that hashes the non-zero composition payload only. Classic 0001 stays applied locally as a historical record but must not enter the reference build or the upstream bundle |
| thermoengine 0002 `mu-lifetime` | reference, once an ObjC rebuild is scheduled | bugfix |
| thermoengine spinel fix | reference | bugfix — silent infinite spin |
| sulfliq 0001 `cmake-python-executable` | reference | build fix |
| vaporock 0001 `mn-ni-co-carriers` | **production-only** | adds species mainline does not have |
| fitted mid-band tables (11 rock-formers) | **production-only** | capability extension |
| `VAPOROCK_T_MAX_K` raises | **production-only** | capability extension |

**A/B invariant — required artifact of every raise:** every VapoRock band raise (1950→2200→2500→3000)
includes a fork-vs-reference A/B over 1350–1950 K on the rail crosscheck fixtures, proving the
band we have always trusted did not move. Honest consequence of the classification: **Mn/Ni/Co
cannot be A/B'd at all** — the reference has no such rows. The A/B artifact must state that
limit explicitly, never report those species as silently agreeing.

**Identity/isolation:** register **one engine at a time** and diff the A/B **outside the software**: run the fork, capture
artifacts; swap the registration in `engines/engines.local.toml`; run the reference; diff
externally. This *deletes* the isolation problem rather than solving it — no dual registration,
no namespaces, no in-software parity harness. (History, kept so neither error recurs: version
strings were first proposed as isolation — WRONG, the cache-identity contract makes engine version
metadata and FORBIDDEN key material, so they isolate nothing; namespace/store separation was then
proposed — correct but heavier than needed once single-registration retired dual installs.)

**The one surviving constraint (a runbook step, not architecture):** because the
engine-result cache key is the melt input vector ONLY, *sequential* A/B legs sharing one cache
store collide — the second leg gets served the first engine's cached rows and the A/B silently
compares an engine against itself. **Procedure: before each A/B leg, delete the engine
result cache by hand** — the store at `CachedRealConfig.db_path` (`simulator/backends.py`;
`reduced_real_cache.db_path` in config, plus optional `read_only_base_db_path` layering) — then
register the leg's engine, run, capture artifacts, and diff externally. (Pointing legs at separate
db_paths achieves the same isolation and is acceptable where hand-deletion is impractical, e.g.
scripted runs — but manual deletion is the canonical form.)
This section is the canonical A/B runbook.

## Working rules

1. **Capture before you measure.** Any script that reproduces engine internals by hand (a
   constant table, a species list) must import the live module instead, or it will measure the
   upstream version and report phantom defects.
2. **Pin the base.** `UPSTREAM.pin` records the SHA the patch applies to. On engine upgrade,
   re-apply, resolve, and re-capture — do not carry a patch forward blind.
3. **Each patch does one thing** and is independently revertible, so a rejected upstream
   submission does not strand the rest.
4. **Record submission status** in the table above. A patch that has been upstreamed and
   released gets deleted here, not left to rot.
5. **Physics-affecting patches get their own tracked issue** and the usual review gate.

## Known gap this directory does not close

VapoRock **does not enforce its own declared `T_max`**. Single-interval species extrapolate
their Shomate polynomial silently — `O2(g)`, declared to 2000 K, returns a smooth finite
−3,195,034 J/mol at 10,000 K. This is the mechanism behind the 2026-07-31 probe's
"fabricates, does not refuse" verdict, and it is why `VAPOROCK_T_MIN_K/T_MAX_K = 1350/1950`
exists as an external gate in `simulator/melt_backend/vaporock.py`. A future patch should make
out-of-domain evaluation typed rather than silent; until then the external gate is the only
guard against silently extrapolated values.

### openmolcas — v26.06 (local build)

No patch. One **known gap** recorded here so nobody in this project reaches for the wrong tool.

**RASSI silently computes cross-geometry overlaps in the wrong basis.** RASSI reads a
single `RUNFILE`, hence one geometry and one AO basis. Given `JobIph` files from *different*
geometries it does not compare, warn, or refuse — it runs clean (`rc=0`, "Happy landing") and prints
a plausible state-overlap matrix. Measured on this build: a cross-geometry overlap of `0.998` that
would pass any sane continuity gate, while its own reported state energies fail to reproduce the
source RASSCF values (one of four matched; worst case 9.43 Eh off), and a printed MO-overlap
diagonal reaches `1.00005` — impossible for normalized orbitals under a consistent metric.

This is the same **"fabricates, does not refuse"** class as the VapoRock `T_max` gap above. Do not
use RASSI to measure state continuity across a potential-energy scan; the wavefunction overlap must
be constructed with the cross-geometry AO overlap, which RASSI does not form.
