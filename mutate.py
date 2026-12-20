"""Break every check on purpose, and report any that did not notice.

A check that cannot fail is worth less than no check, because it reads as
coverage. This harness applies one wrong edit at a time to a module under src/,
runs that module's own `--check`, and reports any mutation that still exits 0.

Each module's checks are run against mutations of that module and no other. A
defect in `hazard.py` that only `pipeline.py` notices is a hole in hazard's own
suite, and running the downstream check would hide it rather than report it.

Self-contained on purpose: it takes its own backup of the live file and restores
it in a `finally`, covering ordinary exceptions and `KeyboardInterrupt`. A forced
process kill cannot execute Python's `finally`; in that case the adjacent
`.mutation-backup` deliberately survives for manual recovery. An earlier version
kept its backup inside a scratch job directory, which meant the recovery copy
disappeared when that directory was cleaned up.

    python mutate.py

Every entry is an edit that makes the module WRONG, not merely different. A
rewrite that produces the same answers is not a mutation and does not belong
here -- it would be reported as a survivor and read as a missing check.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
if not PYTHON.exists():
    PYTHON = pathlib.Path(sys.executable)

MODULE_IMPORTS: dict[str, str] = {
    "transfer": "experiments.transfer",
    "redact": "experiments.redact",
    "cohort": "experiments.cohort",
    "report": "experiments.report",
}

CHECKED_BY: dict[str, str] = {
    "acquire": "faults",
    "agent": "tools",
    "verify": "tools",
}
"""A module whose own `--check` cannot be the one mutations are judged by.

`acquire --check` is live by design: every check in it is a real request to a
public service, and a mutation sweep that sent hundreds of them would be the
abuse `experiments/faults.py` exists to avoid. `acquire`'s failure handling --
the retry, the count check, the CRS re-request, the extent checks -- is checked
offline by `faults --check` against a loopback service, so that is the suite
that has to notice an acquire mutation. Every other module is judged by its own.
"""

CHECK_TIMEOUT_S = 1800
"""How long one `--check` may run under a mutation before it counts as failing.

A mutation that removes a retry bound does not fail a check, it hangs one: the
call it bounded now retries forever. Without this the sweep would hang with it
and never report the mutation as caught."""


def import_of(module: str) -> str:
    """Resolve a mutation target name to its import path below ``src``."""
    return MODULE_IMPORTS.get(module, module)


def source_of(module: str) -> pathlib.Path:
    return (ROOT / "src").joinpath(*import_of(module).split(".")).with_suffix(".py")


def backup_of(module: str) -> pathlib.Path:
    source = source_of(module)
    return source.with_name(source.name + ".mutation-backup")


ALIGN_MUTATIONS: list[tuple[str, str, str]] = [
    # -- the metric CRS choke point ----------------------------------------
    ("to_working_crs never reprojects",
     "        return obj.to_crs(target)",
     "        return obj"),
    ("to_working_crs defaults a missing CRS instead of raising",
     "        if obj.crs is None:",
     "        if obj.crs is None and False:"),
    ("a metric operation added outside the CRS helper",
     "        target = CRS.from_user_input(self.working_crs)",
     "        _bypass = obj.buffer(0)\n        target = CRS.from_user_input(self.working_crs)"),

    # -- geometry repair ----------------------------------------------------
    ("repair_geometry always reports zero repaired",
     "        evidence.repaired = int((invalid & recovered).sum())",
     "        evidence.repaired = 0"),
    ("repair_geometry never drops a missing geometry",
     "        evidence.missing = int(missing.sum())",
     "        evidence.missing = 0"),
    ("repair_geometry keeps a geometry that make_valid could not fix",
     "        return frame.loc[~(invalid & ~recovered)].copy(), evidence",
     "        return frame.copy(), evidence"),
    ("collapsed geometries counted as repairs",
     "        evidence.collapsed = int((invalid & usable & ~kept_area).sum())",
     "        evidence.collapsed = 0"),
    ("repair keeps a geometry that stopped enclosing area",
     "        recovered = usable & kept_area",
     "        recovered = usable"),
    ("make_valid failure ends the run instead of dropping one feature",
     "        fixed.loc[invalid] = _make_valid(geometry.loc[invalid])",
     "        fixed.loc[invalid] = geometry.loc[invalid].make_valid()"),

    # -- sentinel scrubbing -------------------------------------------------
    ("scrub only removes values on the pasted jam list",
     "            negative = numeric.notna() & (numeric < 0)",
     "            negative = numeric.isin(list(JAM_VALUES))"),
    ("scrub removes nothing",
     "            negative = numeric.notna() & (numeric < 0)",
     "            negative = numeric.notna() & (numeric < -1e30)"),
    ("scrub counts an unparseable value as a sentinel",
     "            unparsed = int((present & numeric.isna()).sum())",
     "            unparsed = 0"),

    # -- the GEOID audit ----------------------------------------------------
    ("join reports the two unmatched sides transposed",
     "        report = AlignmentReport(unmatched_left=unmatched_left, unmatched_right=unmatched_right)",
     "        report = AlignmentReport(unmatched_left=unmatched_right, unmatched_right=unmatched_left)"),
    ("join reports nothing unmatched",
     "        unmatched_left = tuple(sorted(left_ids - right_ids))",
     "        unmatched_left = ()"),
    ("join tolerates a repeated GEOID and fans out",
     "            if repeated:",
     "            if repeated and False:"),
    ("numeric-dtype GEOID silently cast back",
     "    if pd.api.types.is_numeric_dtype(values.dtype):",
     "    if pd.api.types.is_numeric_dtype(values.dtype) and False:"),
    ("object-dtype numeric GEOID accepted",
     "    if len(present) and all(isinstance(value, (int, float, np.number)) for value in present):",
     "    if len(present) and False:"),
    ("a GEOID width no census geography uses is accepted",
     "    if unpublished:",
     "    if unpublished and False:"),

    # -- provenance is quoted, never invented -------------------------------
    ("temporal_span invented instead of read from provenance",
     "            report.temporal_span[record.name] = record_prov.vintage",
     "            report.temporal_span[record.name] = 'current'"),
    ("reprojected invented here instead of quoted from provenance",
     '                f"{record_prov.declared_crs} -> {record_prov.working_crs}"',
     '                "EPSG:4326 -> EPSG:5070"'),
    ("the degraded predicate itself reads the row count",
     '    return record.request_params.get(DEGRADED_KEY) == "true"',
     "    return record.feature_count == 0"),
    ("align_snapshot bypasses the predicate and reads the row count",
     "            if is_degraded(record_prov):",
     '            if record_prov.feature_count == 0 and record.kind == "vector":'),
    ("degraded reason written here instead of quoted from provenance",
     '                evidence.degraded[record.name] = f"{reason} {detail}".strip()',
     '                evidence.degraded[record.name] = "the service was unavailable"'),

    # -- derived ACS columns ------------------------------------------------
    ("derived percentage divides by the wrong thing",
     "                share = total / base.where(base > 0)",
     "                share = total / (base.where(base > 0) * 2.0)"),
    ("derived percentage never defined, whole column null",
     "                share = total / base.where(base > 0)",
     "                share = total / base.where(base < 0)"),
    ("sentinel summed into the derived indicator instead of propagating",
     "            total = out[numerators].sum(axis=1, min_count=len(numerators))",
     "            total = out[numerators].sum(axis=1, min_count=1)"),
    ("numerator over-matched, summing every leaf twice",
     "            numerators = list(acquire.acs_numerator_ids(spec))",
     "            numerators = list(acquire.acs_numerator_ids(spec)) * 2"),
    ("nulls made by dividing go uncounted",
     "            if made_null:",
     "            if made_null and False:"),
    ("a share narrowed to Int64 when the county happens to allow it",
     '                out[name] = pd.to_numeric(share * 100.0, errors="coerce").astype("Float64")',
     '                out[name] = _as_narrow_numeric(pd.to_numeric(share * 100.0, errors="coerce"))'),
    ("population derived off by one",
     '                derived[name] = f"sum of {len(numerators)} estimate(s) = {spec}"',
     '                out[name] = out[name] + 1\n                derived[name] = f"sum of {len(numerators)} estimate(s) = {spec}"'),
    ("acs value columns guessed from the frame instead of read from provenance",
     "        wanted = estimates + margins",
     "        wanted = [column for column in frame.columns if column.endswith('E')][:1]"),
    ("coordinate columns left in the joined layer",
     '            frames[f"{geometry_name}{JOINED_SUFFIX}"] = joined[keep]',
     '            frames[f"{geometry_name}{JOINED_SUFFIX}"] = joined'),

    # -- session 7: zonal statistics ---------------------------------------
    ("a cell is claimed by every polygon its boundary clips, not the one it centres in",
     "ALL_TOUCHED = False",
     "ALL_TOUCHED = True"),
    ("nodata cells are averaged in as if they were elevations",
     "        return data[inside & ~nodata & finite]",
     "        return data[inside]"),
    ("a non-finite cell is kept and poisons the mean",
     "        return data[inside & ~nodata & finite]",
     "        return data[inside & ~nodata]"),
    ("nodata inside a polygon is not counted apart from ground outside it",
     "        evidence.nodata_cells += int((inside & nodata).sum())",
     "        evidence.nodata_cells += 0"),
    ("the shape mask is inverted, so every statistic describes the wrong ground",
     "            invert=False,\n        )\n        nodata = np.ma.getmaskarray(band)",
     "            invert=True,\n        )\n        nodata = np.ma.getmaskarray(band)"),
    ("the mean is computed over the minimum",
     '        if name == "mean":\n            return float(values.mean())',
     '        if name == "mean":\n            return float(values.min())'),
    ("the maximum is computed over the minimum",
     '        if name == "max":\n            return float(values.max())',
     '        if name == "max":\n            return float(values.min())'),
    ("a polygon the raster does not cover reports zero rather than nothing",
     "        if values.size == 0:\n            return None",
     "        if values.size == 0:\n            return 0.0"),
    ("nothing is ever flagged as below the cell threshold",
     "                1 for count in counts if count < MIN_RASTER_CELLS",
     "                1 for count in counts if count < 0"),
    ("every polygon is flagged as below the cell threshold",
     "                1 for count in counts if count < MIN_RASTER_CELLS",
     "                1 for count in counts if count < 10 ** 9"),
    ("a polygon that misses the raster ends the run instead of being recorded",
     "        except ValueError as exc:\n            if RASTER_NO_OVERLAP not in str(exc):",
     "        except ZeroDivisionError as exc:\n            if RASTER_NO_OVERLAP not in str(exc):"),
    ("a raster in the wrong CRS is used as if it were in the working one",
     "            if raster_crs != CRS.from_user_input(self.working_crs):",
     "            if raster_crs != CRS.from_user_input(self.working_crs) and False:"),
    ("a statistic this module does not compute is accepted and returned empty",
     "        if unsupported:",
     "        if unsupported and False:"),
    ("the result is indexed by position rather than by GEOID",
     "        return pd.DataFrame(built, index=pd.Index(geoids.to_numpy(), name=Col.GEOID)), evidence",
     "        return pd.DataFrame(built), evidence"),
    ("a repeated GEOID is tolerated, so a unit silently overwrites another",
     "        if repeated:\n            raise ValueError(\n                f\"{label}: {repeated} of {len(frame)} rows repeat a {Col.GEOID}, so the \"",
     "        if repeated and False:\n            raise ValueError(\n                f\"{label}: {repeated} of {len(frame)} rows repeat a {Col.GEOID}, so the \""),
    ("the threshold count reports polygons measured instead of polygons flagged",
     "                report.units_below_cell_threshold += zonal.below_threshold",
     "                report.units_below_cell_threshold += zonal.polygons"),
    ("the elevation columns never reach the joined layers",
     "                if record.name == acquire.DATASET_ELEVATION:",
     "                if record.name == acquire.DATASET_ELEVATION and False:"),

    # -- session 7: apportionment ------------------------------------------
    ("the rollup takes the wrong number of GEOID characters",
     "        parent = fine_frame[Col.GEOID].str[:coarse_width]",
     "        parent = fine_frame[Col.GEOID].str[: coarse_width - 1]"),
    ("population_weighted ignores the weights and just sums",
     "                rolled = numerator / denominator.where(denominator > 0)",
     "                rolled = value.groupby(parent).sum(min_count=1)"),
    ("weighting a population by itself is answered instead of refused",
     "            if any(column == weight_column for column in columns):",
     "            if any(column == weight_column for column in columns) and False:"),
    ("the error is the county total, which lets opposite errors cancel",
     '                relative = 100.0 * difference[defined] / pair.loc[defined, "published"].abs()\n                evidence.error[column] = float(relative.max())',
     '                evidence.error[column] = float(\n                    100.0\n                    * abs(pair["aggregated"].sum() - pair["published"].sum())\n                    / abs(pair["published"].sum())\n                )'),
    ("the error is the best unit rather than the worst",
     "                evidence.error[column] = float(relative.max())",
     "                evidence.error[column] = float(relative.min())"),
    ("the error divides by the aggregate instead of the published value",
     '                relative = 100.0 * difference[defined] / pair.loc[defined, "published"].abs()',
     '                relative = 100.0 * difference[defined] / pair.loc[defined, "aggregated"].abs()'),
    ("a unit publishing zero is fed into the relative error as a division by zero",
     '            defined = pair["published"] != 0',
     '            defined = pair["published"].notna()'),
    ("a suppressed child is dropped, so its parent reports a partial sum",
     "            aggregated[column] = pd.to_numeric(\n                rolled.where(complete), errors=\"coerce\"\n            ).astype(\"Float64\")",
     "            aggregated[column] = pd.to_numeric(rolled, errors=\"coerce\").astype(\"Float64\")"),
    ("a child whose parent is absent goes uncounted",
     "            orphan_children=int((~parent.isin(published_ids)).sum()),",
     "            orphan_children=0,"),
    ("a coarse frame apportioned into a finer one is accepted",
     "        if fine_width <= coarse_width:",
     "        if fine_width <= coarse_width and False:"),
    ("a frame holding two geographic levels is accepted and rolled up anyway",
     "            if len(widths) != 1:",
     "            if len(widths) != 1 and False:"),
    ("a repeated coarse GEOID is tolerated, so there is no single published value",
     "        repeated = int(coarse_frame[Col.GEOID].duplicated().sum())\n        if repeated:",
     "        repeated = int(coarse_frame[Col.GEOID].duplicated().sum())\n        if repeated and False:"),
    ("the apportionment error never reaches the frozen report",
     "            report.apportionment_error.update(apportion.error)",
     "            report.apportionment_error.update({})"),
    ("the apportioned columns never reach the frozen report",
     "            for column in apportion.columns:\n                report.apportioned[column] = apportion.method_note",
     "            for column in ():\n                report.apportioned[column] = apportion.method_note"),
    ("the units compared are counted before the unmatched ones are dropped",
     '            evidence.units_compared[column] = len(pair)',
     '            evidence.units_compared[column] = len(published_frame)'),

    # -- the invariant reviewer's findings, each now load-bearing ------------
    ("an empty frame is called a granularity mismatch again",
     "            if not len(frame):",
     "            if not len(frame) and False:"),
    ("the no-overlap message no longer matches, so a real gap in coverage crashes",
     'RASTER_NO_OVERLAP = "do not overlap raster"',
     'RASTER_NO_OVERLAP = "a message rasterio never emits"'),
    ("any rasterio failure is attributed to the polygon being outside the raster",
     "            if RASTER_NO_OVERLAP not in str(exc):\n                raise",
     "            if False:\n                raise"),
    ("apportionment is skipped and nothing says so",
     "        if apportionable:",
     "        if apportionable and False:"),
    # Two entries were removed here rather than left to survive. One deleted
    # *EVIDENCE_RECORDS from the scan tuple; the other reverted counts_agree to its
    # vacuous form. Neither changes any number this county produces, so neither can
    # be caught, and neither is a defect -- a mutation has to make the module wrong.
    # The scan widening is proven instead by the entry immediately below, which
    # writes a metric operation into a record and is caught only because the record
    # is now scanned. See docs/failures.md for what suite-level mutation cannot see.
    ("a metric operation hidden inside an evidence record goes unseen",
     "    @property\n    def valid_cells(self) -> int:",
     '    @property\n    def valid_cells(self) -> int:\n        _bypass = "".centroid if False else 0'),
    # Units disagree, the county total does not. This is the exact shape the
    # invariant reviewer showed the old biconditional-plus-total check could not
    # see: two errors of opposite sign cancel in the sum, and both sides of the
    # biconditional move together. Only a per-unit assertion catches it.
    ("aggregates are attached to the wrong parents, leaving the county total correct",
     "                rolled = value.groupby(parent).sum(min_count=1)",
     "                _r = value.groupby(parent).sum(min_count=1)\n                rolled = pd.Series(_r.to_numpy()[::-1], index=_r.index)"),
]

HAZARD_MUTATIONS: list[tuple[str, str, str]] = [
    # -- the bathtub arithmetic ---------------------------------------------
    ("depth is not clipped at zero, so dry ground reports negative water",
     "        depth = np.where(usable, np.maximum(0.0, surge_height_m - elevation), np.nan)",
     "        depth = np.where(usable, surge_height_m - elevation, np.nan)"),
    ("the surge is subtracted the wrong way round",
     "        depth = np.where(usable, np.maximum(0.0, surge_height_m - elevation), np.nan)",
     "        depth = np.where(usable, np.maximum(0.0, elevation - surge_height_m), np.nan)"),
    ("a cell exactly at the surge height counts as wet",
     "        wet = np.where(usable, np.where(depth > 0.0, WET, DRY), np.nan)",
     "        wet = np.where(usable, np.where(depth >= 0.0, WET, DRY), np.nan)"),
    ("the wet mask is the depth itself, so the mean is not a fraction",
     "        wet = np.where(usable, np.where(depth > 0.0, WET, DRY), np.nan)",
     "        wet = np.where(usable, depth, np.nan)"),
    ("a hole in the wet mask is filled with dry instead of carried forward",
     "        wet = np.where(usable, np.where(depth > 0.0, WET, DRY), np.nan)",
     "        wet = np.where(usable, np.where(depth > 0.0, WET, DRY), DRY)"),
    # -- nodata is not sea level --------------------------------------------
    ("the nodata sentinel is treated as ground at -9999 m",
     "            usable &= elevation != source_nodata",
     "            usable &= elevation == elevation"),
    ("a non-finite elevation is treated as usable",
     "        usable = np.isfinite(elevation)",
     "        usable = np.ones(elevation.shape, dtype=bool)"),
    ("the derived raster is written with no nodata, so a hole reads as -9999 m of water",
     '        out["nodata"] = nodata',
     '        out["nodata"] = None'),
    # -- the column map -----------------------------------------------------
    ("mean and max depth are mapped onto each other's columns",
     '    "mean": Col.INUNDATION_MEAN_M,\n    "max": Col.INUNDATION_MAX_M,',
     '    "mean": Col.INUNDATION_MAX_M,\n    "max": Col.INUNDATION_MEAN_M,'),
    ("the inundation pass remaps count onto the column align already fills",
     'WET_STAT_COLUMNS: dict[str, str] = {"mean": Col.INUNDATED_FRACTION}',
     'WET_STAT_COLUMNS: dict[str, str] = {"mean": Col.INUNDATED_FRACTION, "count": Col.RASTER_CELLS}'),
    # -- the denominators have to agree -------------------------------------
    ("the two rasters' cell counts are compared in total rather than per unit",
     "        matched = depth_counts.eq(wet_counts).fillna(False)",
     "        matched = pd.Series(\n            depth_counts.sum() == wet_counts.sum(), index=depth_counts.index\n        )"),
    ("the derived cell counts are never compared against the elevation pass",
     "        if Col.RASTER_CELLS not in frame.columns:",
     "        if True:"),
    ("the inundated fraction is never bounds-checked",
     "        outside = fraction.notna() & ((fraction < 0.0) | (fraction > 1.0))",
     "        outside = fraction.notna() & (fraction < -1e30)"),
    # -- a degraded layer is not an absent hazard ---------------------------
    ("a failed flood-zone retrieval is reported as an absence of flood risk",
     "            if align.is_degraded(record.provenance):\n                status[name] = (",
     "            if False:\n                status[name] = ("),
    ("the degraded flood layer is recognised by its row count instead of its flag",
     "            if align.is_degraded(record.provenance):\n                status[name] = (\n                    f\"{name}: retrieval degraded, so the hazard in this table is the \"",
     "            if record.provenance.feature_count == 0:\n                status[name] = (\n                    f\"{name}: retrieval degraded, so the hazard in this table is the \""),
    # -- refusals -----------------------------------------------------------
    ("a negative surge height is accepted and reports a dry county",
     "        if scenario.surge_height_m < 0:",
     "        if scenario.surge_height_m < -1e30:"),
    ("deriving a surface from a degraded or non-raster dataset is allowed",
     "        if align.is_degraded(record.provenance):\n            raise ValueError(",
     "        if False:\n            raise ValueError("),
]

VULNERABILITY_MUTATIONS: list[tuple[str, str, str]] = [
    # -- the percentile rule ------------------------------------------------
    ("the stated direction is ignored and every indicator ranks ascending",
     '    return numeric.rank(pct=True, ascending=direction == MORE_IS_WORSE).astype("Float64")',
     '    return numeric.rank(pct=True, ascending=True).astype("Float64")'),
    ("a missing value is ranked as a zero, making the unit the least vulnerable",
     '    return numeric.rank(pct=True, ascending=direction == MORE_IS_WORSE).astype("Float64")',
     '    return numeric.fillna(0).rank(pct=True, ascending=direction == MORE_IS_WORSE).astype("Float64")'),
    ("the rank denominator is the row count rather than the published count",
     '    return numeric.rank(pct=True, ascending=direction == MORE_IS_WORSE).astype("Float64")',
     '    return (numeric.rank(ascending=direction == MORE_IS_WORSE) / len(numeric)).astype("Float64")'),
    ("ties are broken by row order instead of sharing the average rank",
     '    return numeric.rank(pct=True, ascending=direction == MORE_IS_WORSE).astype("Float64")',
     '    return numeric.rank(pct=True, ascending=direction == MORE_IS_WORSE, method="first").astype("Float64")'),
    # -- the null policy ----------------------------------------------------
    ("a unit missing an indicator is scored on the ones it does publish",
     "        complete = ranked.notna().all(axis=1)",
     "        complete = ranked.notna().any(axis=1)"),
    # Deleting `.where(complete)` outright is NOT a mutation: a Float64 weighted sum
    # already propagates pd.NA, so removing it produces byte-identical answers and
    # survives as a no-op rather than as a defect. What the line actually defends
    # against is somebody deciding a null should score zero, so that is the edit.
    ("a unit missing an indicator is scored zero instead of left unscored",
     '        scored = pd.Series(weighted, index=frame.index, dtype="Float64").where(complete)',
     '        scored = pd.Series(weighted, index=frame.index, dtype="Float64").fillna(0.0)'),
    # -- weights are arguments, and are validated ---------------------------
    ("weights are not normalised, so their units change the ranking",
     "    return {key: value / total for key, value in used.items()}",
     "    return dict(used)"),
    ("a weighting missing an indicator silently drops it",
     "    missing = [key for key in keys if key not in weights]",
     "    missing = []"),
    ("a misspelled weight key is ignored instead of refused",
     "    unknown = [key for key in weights if key not in WEIGHT_KEYS]",
     "    unknown = []"),
    ("a negative weight smuggles a direction past INDICATOR_DIRECTION",
     "    negative = {key: value for key, value in used.items() if value < 0}",
     "    negative = {}"),
    ("the preset's weights are ignored and every call uses the default",
     "            dict(weights if weights is not None else preset.weights), self.indicators",
     "            dict(DEFAULT_PRESET.weights), self.indicators"),
    # -- the rationale friction ---------------------------------------------
    ("an indicator can join the index without a sentence saying why",
     "        unexplained = [name for name in indicators if name not in INDICATOR_RATIONALE]",
     "        unexplained = []"),
    ("a preset loses its published origin url",
     '        origin_url=SVI_URL,\n    ),\n    WeightPreset(\n        name="svi_themes",',
     '        origin_url="",\n    ),\n    WeightPreset(\n        name="svi_themes",'),
    ("the two published presets are given identical indicator weights",
     "            Col.PCT_POVERTY: 1 / 3,\n            Col.PCT_AGE_65_PLUS: 1 / 9,\n            Col.PCT_DISABILITY: 1 / 9,\n            Col.PCT_LIMITED_ENGLISH: 1 / 9,\n            Col.PCT_NO_VEHICLE: 1 / 3,",
     "            Col.PCT_POVERTY: 0.2,\n            Col.PCT_AGE_65_PLUS: 0.2,\n            Col.PCT_DISABILITY: 0.2,\n            Col.PCT_LIMITED_ENGLISH: 0.2,\n            Col.PCT_NO_VEHICLE: 0.2,"),
]

RISK_MUTATIONS: list[tuple[str, str, str]] = [
    # -- the four components ------------------------------------------------
    ("resilience raises the risk score instead of lowering it",
     "    Col.RESILIENCE: MORE_IS_BETTER,",
     "    Col.RESILIENCE: MORE_IS_WORSE,"),
    ("exposed population is the population NOT on flooded land",
     "        fine[Col.EXPOSED_POPULATION] = (\n            fine[Col.POPULATION] * fine[Col.INUNDATED_FRACTION]\n        )",
     "        fine[Col.EXPOSED_POPULATION] = (\n            fine[Col.POPULATION] * (1.0 - fine[Col.INUNDATED_FRACTION])\n        )"),
    ("exposure is the whole population wherever any of the unit floods",
     "        fine[Col.EXPOSED_POPULATION] = (\n            fine[Col.POPULATION] * fine[Col.INUNDATED_FRACTION]\n        )",
     "        fine[Col.EXPOSED_POPULATION] = fine[Col.POPULATION] * (\n            fine[Col.INUNDATED_FRACTION] > 0\n        ).astype(float)"),
    ("the coarse tract-uniform estimate is reported instead of the block-group rollup",
     "        exposed = pd.to_numeric(\n            aggregated[Col.EXPOSED_POPULATION].reindex(coarse[Col.GEOID].to_numpy()),\n            errors=\"coerce\",\n        ).astype(\"Float64\")",
     "        exposed = pd.to_numeric(\n            coarse[Col.EXPOSED_POPULATION], errors=\"coerce\"\n        ).astype(\"Float64\")"),
    ("a tract reporting more exposed residents than residents is allowed through",
     "        if evidence.units_over_population:",
     "        if False:"),
    # -- resilience ---------------------------------------------------------
    # The metric-bypass scan cannot see either of these: `resilience` mentions
    # to_working_crs twice, so removing ONE call leaves the name in the function and
    # the scan satisfied. Only a fixture that hands the frame over in degrees
    # notices, and the review found there was one for `units` and none for
    # `facilities` -- so this second entry survived until _resilience_checks grew
    # the matching case. gpd.sjoin does not raise on a CRS mismatch; it warns and
    # returns nothing, which reads as every unit reaching no facility.
    ("the units are buffered in whatever CRS they arrive in, not the metric one",
     "        placed = self.aligner.to_working_crs(units)",
     "        placed = units"),
    ("the facilities are joined in whatever CRS they arrive in",
     "        points = self.aligner.to_working_crs(facilities)",
     "        points = facilities"),
    ("the reach radius is applied in kilometres, so every unit reaches almost nothing",
     "            reach, geometry=placed.geometry.buffer(radius_m), crs=placed.crs",
     "            reach, geometry=placed.geometry.buffer(radius_m / 1000.0), crs=placed.crs"),
    ("the facility count is ranked as though more facilities were worse",
     "        ranked = percentile_rank(counts, direction=MORE_IS_WORSE)",
     "        ranked = percentile_rank(counts, direction=MORE_IS_BETTER)"),
    ("the facility tag is written here instead of read from the retrieval",
     "        keys = [key for key in tags if isinstance(key, str)]",
     '        keys = ["shop"]'),
    ("a zero or negative reach radius is accepted",
     "        if radius_m <= 0:",
     "        if radius_m < -1e30:"),
    ("a metric operation is written into combine, which never routes through the helper",
     "        absent = [name for name in components if name not in frame.columns]",
     '        _bypass = "".buffer(1) if False else 0\n        absent = [name for name in components if name not in frame.columns]'),
    # -- the score ----------------------------------------------------------
    # The sibling of the vulnerability entry above, and for the same reason:
    # deleting `.where(complete)` is a no-op because a Float64 weighted sum already
    # propagates pd.NA. Scoring the null as zero is the edit the line defends against.
    ("a unit missing a component is scored zero instead of left unscored",
     '        out[Col.RISK_SCORE] = pd.Series(score, index=frame.index, dtype="Float64").where(complete)',
     '        out[Col.RISK_SCORE] = pd.Series(score, index=frame.index, dtype="Float64").fillna(0.0)'),
    ("a unit missing a component is scored on the components it has",
     "        complete = ranks.notna().all(axis=1)",
     "        complete = ranks.notna().any(axis=1)"),
    ("priority rank 1 goes to the lowest risk score",
     '            out[Col.RISK_SCORE].rank(ascending=False, method="min").astype("Int64")',
     '            out[Col.RISK_SCORE].rank(ascending=True, method="min").astype("Int64")'),
    ("every preset is scored under the default weighting, so the ranking cannot move",
     "            dict(weights if weights is not None else preset.weights), components",
     "            dict(vulnerability.DEFAULT_PRESET.weights), components"),
    ("the index is not recomputed per preset, so indicator weights cannot move anything",
     "            if units is not None:",
     "            if False:"),
    ("every preset is compared under the first preset's index",
     "                index, _ = self.index.index(units, preset=preset)",
     "                index, _ = self.index.index(units, preset=vulnerability.DEFAULT_PRESET)"),

    # -- who loses ----------------------------------------------------------
    ("the trade-off table reports that no weighting displaces anybody",
     "                    displaced_geoids=tuple(sorted(elsewhere - set(top))),",
     "                    displaced_geoids=(),"),
    ("who loses is the units this preset picked rather than the ones it dropped",
     "                    displaced_geoids=tuple(sorted(elsewhere - set(top))),",
     "                    displaced_geoids=tuple(sorted(set(top))),"),
]

PIPELINE_MUTATIONS: list[tuple[str, str, str]] = [
    ("the written table carries whatever columns the frame happened to hold",
     "    return frame[list(REPORTED_COLUMNS)]",
     "    return frame"),
    ("a promised column missing upstream writes a shorter file instead of failing",
     "    if absent:",
     "    if False:"),
    ("a coordinate-bearing column is written into the deliverable",
     "    if leaking:",
     "    if False:"),
    ("every scenario is scored against the shallowest surface",
     "        surface = hazard_report.surfaces[scenario.name]",
     "        surface = list(hazard_report.surfaces.values())[0]"),
    ("the trade-off comparison uses one preset rather than every one",
     "                presets=presets,\n                priority_units=priority_units,",
     "                presets=presets[:1],\n                priority_units=priority_units,"),
    ("the trade-off comparison forgets the layer the index has to be rebuilt from",
     "                units=tracts,",
     "                units=None,"),
    ("running with no scenario at all is allowed and writes nothing",
     '        raise ValueError("the pipeline was given no hazard scenario to run")',
     "        scenarios = HAZARD_SCENARIOS"),
]

SCHEMAS_MUTATIONS: list[tuple[str, str, str]] = [
    # -- the frozen surface --------------------------------------------------
    ("a tool is advertised under a name the contract does not carry",
     '    "validate_answer": ValidateAnswerArgs,',
     '    "validate_answer_typo": ValidateAnswerArgs,'),
    # Replaces the WHOLE entry. An earlier version replaced only the first of the
    # five implicitly concatenated strings, which left a description still well
    # over the length the check tests -- a mutation too weak to be wrong, reported
    # as a survivor.
    ("a tool description is a placeholder rather than a sentence",
     '    "list_datasets": (\n'
     '        "List every retrieved dataset with its source URL, retrieval timestamp, "\n'
     '        "vintage, feature count, licence, declared and working CRS, and whether "\n'
     '        "its retrieval was degraded. Call this first: it is the only way to learn "\n'
     '        "which layer names the other tools accept, and it is where the citations "\n'
     '        "for your answer come from."\n'
     "    ),",
     '    "list_datasets": "tbd",'),

    # -- invariant 4 ---------------------------------------------------------
    ("the forbidden-keyword list is empty, so the flatness scan looks for nothing",
     'FORBIDDEN_KEYWORDS: tuple[str, ...] = ("$ref", "$defs", "anyOf", "allOf", "oneOf")',
     "FORBIDDEN_KEYWORDS: tuple[str, ...] = ()"),
    ("the emitted spec drops the list of required arguments",
     '    schema.setdefault("properties", {})',
     '    schema.pop("required", None)\n    schema.setdefault("properties", {})'),

    # -- the unset sentinel --------------------------------------------------
    ("the unset sentinel is a weight the index would accept",
     "UNSET_WEIGHT = -1.0",
     "UNSET_WEIGHT = 0.5"),
    ("a weight argument is named the same thing for every indicator",
     '    return f"{WEIGHT_ARG_PREFIX}{indicator}"',
     '    return f"{WEIGHT_ARG_PREFIX}weight"'),
    ("an argument name reads back as the wrong indicator",
     "    return argument[len(WEIGHT_ARG_PREFIX):]",
     "    return argument[len(WEIGHT_ARG_PREFIX) + 1:]"),

    # -- bounds and defaults -------------------------------------------------
    ("a default is outside the bound declared beside it",
     "DEFAULT_TOP_N = 10",
     "DEFAULT_TOP_N = 100"),
    ("the upper bound on a ranking length is dropped",
     "class HazardExposureArgs(BaseModel):\n"
     "    scenario: str = Field(default=UNSET_NAME, description=_SCENARIO_HELP)\n"
     "    top_n: int = Field(default=DEFAULT_TOP_N, ge=1, le=MAX_TOP_N, description=_TOP_N_HELP)",
     "class HazardExposureArgs(BaseModel):\n"
     "    scenario: str = Field(default=UNSET_NAME, description=_SCENARIO_HELP)\n"
     "    top_n: int = Field(default=DEFAULT_TOP_N, ge=1, description=_TOP_N_HELP)"),

    # -- what the model is told ----------------------------------------------
    ("a pending tool is not marked, so the model learns it by wasting a turn",
     "    unavailable = set(pending)",
     "    unavailable = set()"),
    ("every tool is marked pending, including the ones that work",
     '+ (PENDING_SUFFIX if name in unavailable else "")',
     "+ PENDING_SUFFIX"),
    ("the legal scenario names are written down instead of read from the module",
     "SCENARIO_NAMES: tuple[str, ...] = tuple(item.name for item in HAZARD_SCENARIOS)",
     'SCENARIO_NAMES: tuple[str, ...] = ("surge_1_5m",)'),
    ("the default weighting is no longer named as the default",
     'f"{DEFAULT_PRESET.name} is the default and is the one with a published origin. "',
     '"one of them is the default. "'),

    # -- a person's own words as weights -------------------------------------
    ("the risk tools weight the indicators only, so an objective preference has nowhere to go",
     "RISK_WEIGHT_KEYS: tuple[str, ...] = vulnerability.WEIGHT_KEYS",
     "RISK_WEIGHT_KEYS: tuple[str, ...] = VULNERABILITY_INDICATORS"),
    ("a misspelled weight is dropped before the risk tools can refuse it",
     '_EXTRAS_REACH_THE_TOOL = ConfigDict(extra="allow")',
     '_EXTRAS_REACH_THE_TOOL = ConfigDict(extra="ignore")'),
    ("the vulnerability index drops a misspelled weight before it can refuse it",
     '    "VulnerabilityIndexArgs",\n    __config__=_EXTRAS_REACH_THE_TOOL,\n',
     '    "VulnerabilityIndexArgs",\n'),
    ("the risk tools' wire schema invites arguments nobody declared",
     '    schema.pop("additionalProperties", None)\n',
     ""),
    ("a weight's description drops the sentence the model maps words onto",
     'f"Weight on {name}, one of the {half}: {WEIGHT_RATIONALE[name]}. Relative, "',
     'f"Weight on {name}, one of the {half}. Relative, "'),
    ("the trade-off description calls the median population vulnerable residents again",
     '        f"{vulnerable_population_label()} among them, and WHICH UNITS EACH "',
     '        "vulnerable residents among them, and WHICH UNITS EACH "'),
    ("every quantile is labelled the median",
     "    if quantile == 0.5:",
     "    if True:"),
    ("a ranking writes map files unless the model says not to",
     "    export_map=(bool, Field(default=False, description=_EXPORT_MAP_HELP)),",
     "    export_map=(bool, Field(default=True, description=_EXPORT_MAP_HELP)),"),
    ("the label says above where the rule is at or above",
     '        return "population in tracts at or above the county median vulnerability"',
     '        return "population in tracts above the county median vulnerability"'),
    ("the scenario help promises the deepest scenario for an empty name again",
     '    f"{_named(SCENARIO_NAMES)}. Leave empty for {SCENARIO_NAMES[0]}, the shallowest. "',
     '    f"{_named(SCENARIO_NAMES)}. Leave empty for the deepest one that is not the only one. "'),
]


TOOLS_MUTATIONS: list[tuple[str, str, str]] = [
    # -- invariant 3: no coordinate reaches a model message ------------------
    ("a key that names a coordinate passes the guard",
     "            if COORDINATE_PATTERN.search(str(key)):",
     "            if COORDINATE_PATTERN.search(str(key)) and False:"),
    ("a column name that names a coordinate passes inside a value",
     "        if BARE_TOKEN.match(payload) and COORDINATE_PATTERN.search(payload):",
     "        if BARE_TOKEN.match(payload) and COORDINATE_PATTERN.search(payload) and False:"),
    ("a list of numbers is allowed, which is the shape of a coordinate list",
     '                faults.append(f"{here}: list holds a number, which is a coordinate shape")',
     "                pass"),
    ("describe_layer lists the coordinate columns TIGERweb ships instead of withholding them",
     "        (withheld if COORDINATE_PATTERN.search(name) else kept).append(name)",
     "        kept.append(name)"),
    # Found by the invariant reviewer, not by a check: a retrieval note spells the
    # study bounding box out in prose, which is neither a key, a bare token, nor a
    # list of numbers. These two break the rule that closed it.
    ("a coordinate spelled out inside a sentence passes the guard",
     "        if COORDINATE_TEXT.search(payload):",
     "        if COORDINATE_TEXT.search(payload) and False:"),
    ("a retrieval note carrying a coordinate is forwarded into a model message",
     "        safe = [note for note in source.notes if not COORDINATE_TEXT.search(note)]",
     "        safe = list(source.notes)"),
    ("only one layer is scanned for a coordinate instead of every registered one",
     "    every = {name: describe_layer(name=name) for name in found.names()}",
     "    every = {acquire.DATASET_TRACTS: describe_layer(name=acquire.DATASET_TRACTS)}"),

    # -- the surface guard itself --------------------------------------------
    ("a tool is registered under a name nothing advertises",
     "    TOOL_FUNCTIONS[fn.__name__] = logged",
     '    TOOL_FUNCTIONS[fn.__name__ + "_"] = logged'),
    ("the guard stops reporting a tool the model is offered and nothing can run",
     "    unrunnable = sorted(advertised - executable)",
     "    unrunnable = []"),
    ("the probe reports every module as present, so nothing is ever pending",
     '        return importlib.util.find_spec(f"{__package__}.{name}") is not None',
     "        return True"),
    ("pending is reported as empty while a backing module is still missing",
     "        if not module_present(module)",
     "        if False"),

    # -- one weighting, both halves ------------------------------------------
    ("the trade-off table drops the units argument and compares half of each weighting",
     "            units=state.units,",
     "            units=None,"),
    ("the score is combined under the default weighting whatever was asked for",
     "        frame, scenario=scenario, preset=preset, dataset=TRACT_KEY",
     "        frame, scenario=scenario, preset=DEFAULT_PRESET, dataset=TRACT_KEY"),
    ("the index is taken under the default weighting whatever was asked for",
     "        state.units, preset=preset, weights=weights, dataset=TRACT_KEY",
     "        state.units, preset=DEFAULT_PRESET, weights=weights, dataset=TRACT_KEY"),
    ("the unset sentinel is applied as though it were a weight somebody chose",
     "        if value != schemas.UNSET_WEIGHT",
     "        if True"),

    # -- reporting the pipeline's number, not another one --------------------
    ("the headline exposed population is the coarse estimate, not the reported one",
     '                "exposed_population": exposure.fine_total,',
     '                "exposed_population": exposure.coarse_total,'),
    ("the ranking is ordered worst-last",
     "    ordered = usable.sort_values(by, ascending=False)",
     "    ordered = usable.sort_values(by, ascending=True)"),
    ("a source URL is written here instead of quoted from the retrieval",
     '        "source_url": source.source_url,',
     '        "source_url": "https://example.invalid/service",'),

    # -- saying what was left out --------------------------------------------
    ("a unit with no value is ranked rather than counted as unscored",
     "    usable = frame.dropna(subset=[by])",
     "    usable = frame"),
    ("the scored and unscored counts are transposed",
     '        "units_scored": evidence_units - unscored,',
     '        "units_scored": unscored,'),
    ("a truncated list reports nothing truncated",
     '        "not_listed": max(0, len(listed) - limit),',
     '        "not_listed": 0,'),
    ("a missing value is rendered as a zero",
     "    if value is None:\n        return None",
     "    if value is None:\n        return 0"),

    # -- the shared run ------------------------------------------------------
    ("a live retrieval leaves the previous analysis in place, so answers go stale",
     "    _ANALYSIS = None",
     "    pass"),
    # The call site as well as the function. Deleting this one line left the whole
    # suite green until the check was rewritten to drive acquire_dataset itself.
    ("acquire_dataset stops invalidating the run it just made stale",
     "    invalidate()",
     "    pass"),
    ("a tool result is not recorded, so no number can be traced back to it",
     "        CALLS.append(",
     "        [].append("),

    # -- a person's own words as weights -------------------------------------
    ("a misspelled weight is ignored rather than refused by name",
     "        if argument not in legal:\n            misspelled.append(argument)",
     "        if argument not in legal:\n            continue"),
    ("the unset sentinel is applied as a weight the person chose",
     "        elif value != schemas.UNSET_WEIGHT:",
     "        else:"),
    ("a NaN or infinite weight ranks every unit on a number that means nothing",
     "    if unreadable:\n        raise ValueError(",
     "    if False:\n        raise ValueError("),
    ("weights with no sentence rank anyway, credited to nobody",
     "    if not stated:\n        raise ValueError(",
     "    if False:\n        raise ValueError("),
    ("a sentence with no weight ranks under the default as though it were theirs",
     "        if stated:\n            raise ValueError(",
     "        if False:\n            raise ValueError("),
    ("the person's weighting carries the base weighting's origin, not their sentence",
     "        origin_note=stated,",
     "        origin_note=base.origin_note,"),
    ("risk_scenario ranks under the named weighting whatever the person said",
     "    weighting = user or chosen_preset",
     "    weighting = chosen_preset"),
    ("the comparison leaves the person's weighting out",
     "    compared = WEIGHT_PRESETS if user is None else (user, *WEIGHT_PRESETS)",
     "    compared = WEIGHT_PRESETS"),
    ("a pair pools every other weighting's units instead of naming the one it is against",
     "        dropped = [geoid for geoid in row.top_geoids if geoid not in mine]",
     "        dropped = [geoid for geoid in row.displaced_geoids if geoid not in mine]"),
    ("any reply on record traces a sentence, whatever words it held",
     '            and _comparable(str(result.get("stated_preference") or "")) == stated',
     '            and result.get("stated_preference") is not None'),
    ("a person's sentence is dropped and the default stands",
     "        schemas.USER_WEIGHTING,\n        text,\n",
     '        default,\n        "",\n'),
    ("words carrying a coordinate are quoted back into a model message",
     "    refusal = coordinate_refusal(text)",
     '    refusal = ""'),
    ("the free-text guard reads the string rule only, missing WKT and GeoJSON",
     "    if any(sandbox.output_faults(line) for line in text.splitlines() or [text]):",
     "    if False:"),
    ("the guard blames the words when it could not be loaded",
     "        return GUARD_UNAVAILABLE",
     "        return CARRIES_COORDINATE"),
    ("a preference passed to a risk tool is echoed with a coordinate in it",
     "    refusal = coordinate_refusal(stated)",
     '    refusal = ""'),
    ("a weighting is ranked under words nobody on this question stated",
     '    if trace["answered_by"] is None:',
     "    if False:"),
    ("words from the question are not traced to it",
     "    if _quoted_from_question(stated):",
     "    if False:"),
    ("a single word of the question traces to it",
     "    if len(stated.split()) < MIN_QUOTED_WORDS:\n        return False",
     "    if False:\n        return False"),
    ("a broken word of the question traces to it",
     '    pattern = rf"(?<!\\w){re.escape(stated)}(?!\\w)"',
     "    pattern = re.escape(stated)"),
    ("a refused reply is not asked again",
     "    for attempt in (1, 2):",
     "    for attempt in (1,):"),
    ("an imposed default is reported as the person's choice",
     '        if not used:\n            return "a person at a terminal was asked',
     '        if False:\n            return "a person at a terminal was asked'),
    ("the index drops a misspelled weight instead of refusing it",
     '    if unknown:\n        return {\n            "error": "invalid weighting",',
     '    if False:\n        return {\n            "error": "invalid weighting",'),
    ("a scripted reply is passed off as a person's answer",
     "            asked = SCRIPTED",
     "            asked = True"),
    ("the terminal is read even though a script answers",
     "    if script is not None:\n        channel = \"script\"",
     "    if script is not None and not interactive_channel():\n        channel = \"script\""),
    ("the scripted-reply cursor is never reset between questions",
     "    CALLS.clear()\n    _SCRIPT_POSITION = 0",
     "    CALLS.clear()"),
    ("the comparison stops saying in words what its median population counts",
     '        "vulnerable_population_in_priority_means": f"{schemas.vulnerable_population_label()} in the priority set",\n',
     ""),
    ("a map request is ignored, so no file is written",
     "    if export_map:\n",
     "    if False:\n"),
    ("every ranking writes a map, asked for or not",
     "    if export_map:\n",
     "    if True:\n"),
    ("the map is drawn from the pipeline's default table rather than the ranking asked for",
     "    ranked = pipeline.reported(frame).copy()\n",
     "    ranked = pipeline.reported(analysis().result.tables[scenario.name].frame).copy()\n"),
    ("the map paths come back as machine paths rather than project paths",
     '    return {"geopackage": pipeline.shown_path(package), "png": pipeline.shown_path(picture)}\n',
     '    return {"geopackage": str(package), "png": str(picture)}\n'),
    ("a failed map write hands the model the machine's own path",
     '                "detail": f"{type(exc).__name__} while writing under {pipeline.shown_path(MAP_DIRECTORY)}",\n',
     '                "detail": str(exc),\n'),
    ("an empty scenario name gets the deepest scenario while the help still says the shallowest",
     'DEFAULT_SCENARIO: HazardScenario = HAZARD_SCENARIOS[0]',
     'DEFAULT_SCENARIO: HazardScenario = HAZARD_SCENARIOS[-1]'),
    ("the re-scoring note says again that risk_scenario made the call",
     '            "ask_user_preferences re-scored these units under the weighting named above. "\n',
     '            "these units were re-scored through the same call risk_scenario makes. "\n'),
    ("repair off never refuses a code run",
     "    if CODE_ATTEMPTS is not None and _FAILED_CODE_RUNS >= CODE_ATTEMPTS:",
     "    if False:"),
    ("a failed code run is never counted, so repair off never trips",
     "    _FAILED_CODE_RUNS = 0 if run.exit_code == 0 else _FAILED_CODE_RUNS + 1",
     "    _FAILED_CODE_RUNS = 0"),
    ("validate_answer still checks drafts with the critic off",
     "    if not CRITIC_ENABLED:",
     "    if False:"),
    ("a new run inherits the last run's failed code runs",
     "    CRITIC_ENABLED = bool(critic_enabled)\n    _FAILED_CODE_RUNS = 0",
     "    CRITIC_ENABLED = bool(critic_enabled)"),
]


SANDBOX_MUTATIONS: list[tuple[str, str, str]] = [
    # -- the deadline, and what is left running behind it --------------------
    # Every entry here breaks the KILL or the VERDICT, never the WAIT. `run_check`
    # above calls subprocess.run with no timeout of its own, so a mutation that
    # lengthened a deadline would hang this harness silently rather than being
    # reported. These all fail inside the fixture's own settle window.
    ("a run that outlives its deadline is abandoned rather than killed",
     "            if timed_out:\n                kill_tree(process)",
     "            if timed_out:\n                pass"),
    ("the kill stops at the child, so a grandchild survives it",
     '                ["taskkill", "/F", "/T", "/PID", str(process.pid)],',
     '                ["taskkill", "/F", "/PID", str(process.pid)],'),
    ("a run that ran out of time is not recognised as one",
     "            timed_out = process.poll() is None",
     "            timed_out = False"),
    ("a killed run reports exit zero, so a timeout reads as a success",
     "            exit_code = process.returncode if process.returncode is not None else TIMEOUT_EXIT_CODE",
     "            exit_code = 0"),

    # -- invariant 3 on the child's stdout -----------------------------------
    ("the output guard passes every line through untouched",
     "        faults = output_faults(line)",
     "        faults = []"),
    # The three rules the invariant reviewer added. Each was invisible to the
    # first rule set and each has one fixture that only it can catch.
    ("the rule that sees a bare coordinate pair is dropped",
     '    ("two decimal numbers side by side", BARE_PAIR),',
     '    ("two decimal numbers side by side", GEOMETRY_TEXT),'),
    ("the rule that sees a labelled projected pair is dropped",
     '    ("two large decimal numbers with a label between them", LABELLED_PAIR),',
     '    ("two large decimal numbers with a label between them", BARE_PAIR),'),
    ("a name that labels a coordinate stops being tested",
     '            faults.append("a name that could label a coordinate, in front of a number")',
     "            pass"),
    ("a quoted coordinate column name stops being tested",
     '            faults.append("a quoted name that could be a coordinate column")',
     "            pass"),
    ("the child stops guarding what it prints",
     "builtins.print = guarded_print",
     "pass"),
    ("a stream longer than the bound is sent whole, crowding the run's turns",
     "    if len(joined) <= STREAM_LIMIT:",
     "    if True:"),

    # -- the traceback the model repairs from --------------------------------
    ("the traceback is reduced to its last line, so no frame reaches the model",
     '        sys.stderr.write("".join(traceback.format_exception(kind, value, tb.tb_next or tb)))',
     '        sys.stderr.write("".join(traceback.format_exception(kind, value, None)))'),
    ("the sandbox's own frame is left on top of the model's traceback",
     '        sys.stderr.write("".join(traceback.format_exception(kind, value, tb.tb_next or tb)))',
     '        sys.stderr.write("".join(traceback.format_exception(kind, value, tb)))'),

    # -- what a failure tells the model ---------------------------------------
    # The S10 demo failed here: the tool ran, the model did not know what the
    # layers were called, and a true and complete NameError was useless.
    ("a failed run stops saying what names it had bound",
     '            raw_err = raw_err + "\\n" + available_names(space) + "\\n"',
     "            pass"),
    ("the failure is classified after the inventory, so the last line is not the error",
     '        failed_as = classify(int(exit_code), raw_err, timed_out)\n'
     '        if exit_code != 0:\n'
     '            raw_err = raw_err + "\\n" + available_names(space) + "\\n"',
     '        if exit_code != 0:\n'
     '            raw_err = raw_err + "\\n" + available_names(space) + "\\n"\n'
     '        failed_as = classify(int(exit_code), raw_err, timed_out)'),

    # -- the error taxonomy, which is the half of criterion IR worth reporting -
    ("every failure is classified as the same thing",
     "    return short",
     '    return "Error"'),
    ("a shape mismatch is reported as a bare ValueError",
     '    if short == "ValueError" and SHAPE_MISMATCH.search(stderr):',
     "    if False:"),

    # -- the dump the child reads --------------------------------------------
    ("the dump survives a retrieval that replaced the snapshot it came from",
     "    if _WORKSPACE is None or _WORKSPACE.built_from is not state:",
     "    if _WORKSPACE is None:"),
    ("only the head of each layer is dumped, so the child measures a sample",
     "    frame.to_parquet(path)",
     "    frame.head(5).to_parquet(path)"),
    ("a degraded layer is offered to the model as an ordinary one",
     '        layers[name]["degraded"] = base in degraded',
     '        layers[name]["degraded"] = False'),
    ("the child runs outside the scratch directory the sandbox owns",
     "                        cwd=run_directory,",
     "                        cwd=tempfile.gettempdir(),"),

    # -- the repair loop, at its call sites -----------------------------------
    ("the loop asks again without showing the model the traceback",
     '            messages.append({"role": "user", "content": repair_message(run)})',
     '            messages.append({"role": "user", "content": "try again"})'),
    ("every attempt is reported as the first one",
     "            run.attempt = attempt",
     "            run.attempt = 1"),
    ("the loop keeps going after the code works",
     "            if run.exit_code == 0:",
     "            if False:"),

    # -- the instrumentation --------------------------------------------------
    ("a run is not recorded, so nothing can be measured over it",
     "    RUNS.append(run)",
     "    [].append(run)"),
    ("the repair rate is taken over every session, not the ones that failed first",
     "            round(len(repaired) / len(first_failed), 3) if first_failed else 0.0",
     "            round(len(repaired) / len(sessions), 3) if sessions else 0.0"),
]


CRITIC_MUTATIONS: list[tuple[str, str, str]] = [
    # -- what counts as a claim ----------------------------------------------
    # Every entry here makes the critic fire on a correct answer, which is the
    # worse of the two failure directions: the revision cycle then rewrites a
    # right answer into a wrong one and logs it as a success.
    ("a markdown list marker is read as a quantity",
     '    ("a list marker", LIST_MARKER),',
     '    # mutated: the list-marker mask is gone'),
    ("an eleven-digit identifier is read as a quantity",
     '    ("an identifier of ten digits or more", LONG_DIGITS),',
     '    # mutated: the identifier mask is gone'),
    ("a long fraction is masked as an identifier, so the claim becomes its integer part",
     r'LONG_DIGITS = re.compile(r"(?<![\d.])\d{10,}(?!\d)")',
     r'LONG_DIGITS = re.compile(r"(?<!\d)\d{10,}(?!\d)")'),
    ("a dataset vintage is read as two quantities",
     '    ("a dataset vintage", YEAR_RANGE),',
     '    # mutated: the vintage mask is gone'),
    ("a URL is read as a quantity",
     '    ("a URL", URL_SPAN),',
     '    # mutated: the URL mask is gone'),
    ("a scenario name spelling its own surge height is read as a quantity",
     "        if any(character.isdigit() for character in token):",
     "        if False:"),

    # -- what counts as a match ----------------------------------------------
    # NOT a mutation, and removed after it survived: dropping the lookbehind from
    # NUMBER changes nothing a check can see, because the substring guarantee comes
    # from `finditer` scanning without overlapping rather than from the lookaround.
    # Replaced with the two edits that DO change what is read as a number.
    ("a version string donates its components as quantities",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)")'),
    ("every number after the first in a comma-separated run stops being a claim",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.,])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")'),
    ("a hyphen after a word is read as a minus sign again",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.])-?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")'),
    ("a negative number loses its sign",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.])\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")'),
    ("an exponent's minus is read as a hyphen, so 3.2e-05 claims 5",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?<![^\W\d_])-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")'),
    ("only ASCII letters make a hyphen, so cafe-10 with an accent reads negative",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![A-Za-z])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")'),
    ("only lower-case letters make a hyphen, so I-26 and TOP-10 read negative",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![a-z])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")'),
    ("an underscore makes a hyphen too, so _-0.3_ loses its sign",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")'),
    ("a minus counts only after whitespace or a bracket, so x=-1.5 loses its sign",
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?:(?<![^\W\d_])|(?<=\d[eE]))-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")',
     r'NUMBER = re.compile(r"(?<![\d.])(?:(?<![^\s(])-)?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)")'),
    ("the tool-result scan keeps the old minus rule",
     "    for match in NUMBER.finditer(text[:MAX_TEXT_SCAN]):",
     r'    for match in re.compile(r"(?<![\d.])-?\d[\d,]*(?:\.\d+)?(?!\d)(?!\.\d)").finditer(text[:MAX_TEXT_SCAN]):'),
    ("backtick spans pair out of phase again, so a name after a backticked GEOID loses its span",
     r'CODE_SPAN = re.compile(r"`[^`\n]*`")',
     r'CODE_SPAN = re.compile(r"`[^`\n]*[A-Za-z][^`\n]*`")'),
    ("the list-marker mask widens to every number, so a real answer is fully masked",
     r'LIST_MARKER = re.compile(r"(?m)^[ \t]*(?:[-*+][ \t]*)?\d+[.)](?=[ \t])")',
     r'LIST_MARKER = re.compile(r"\d[\d,]*(?:\.\d+)?")'),
    ("a fully masked answer passes when every mask that hid it is a name, a vintage or a URL",
     "        if self.numerals_seen > 0 and not found:",
     '        if set(self.numerals_masked) - {"a name in backticks", NAME_WITH_DIGIT, "a dataset vintage", "a URL"} and not found:'),
    ("an answer whose only numerals sit in a URL passes as though nothing were masked",
     "        if self.numerals_seen > 0 and not found:",
     '        if set(self.numerals_masked) - {"a URL"} and not found:'),
    ("the numeral count goes back to the raw scan, so checked plus masked can exceed it",
     "    return len(found) + sum(by_reason.values()), by_reason",
     "    return len(NUMBER.findall(answer)), by_reason"),
    ("the zero-coverage finding stops telling an answer with no quantity what to drop",
     '            advice += " If there is none, drop those digits."',
     '            advice += ""'),
    ("a fully masked list of identifiers is told to drop its identifiers",
     "        if set(self.numerals_masked) <= LABEL_MASKS:",
     "        if True:"),
    ("a fully masked answer passes because the zero-coverage finding is gone",
     "        if self.numerals_seen > 0 and not found:",
     "        if False:"),
    ("the decimal places a claim is written to no longer set the tolerance",
     '        return 10.0 ** -len(digits.split(".", 1)[1])',
     '        return 1.0'),
    ("the tolerance becomes slack rather than the rounding",
     "    tolerance = 0.5 * unit + FLOAT_SLACK * max(1.0, abs(claim.value))",
     "    tolerance = 5.0 * unit + FLOAT_SLACK * max(1.0, abs(claim.value))"),
    ("an integer with two trailing zeros is read as rounded",
     "SIGNIFICANT_ZEROS = 3",
     "SIGNIFICANT_ZEROS = 2"),
    ("a percent claim can no longer trace to the same quantity as a fraction",
     "    return claim.percent and abs(value * PERCENT_SCALE - claim.value) <= tolerance",
     "    return False"),

    # -- the two step shapes, and what is evidence ---------------------------
    ("the agent's own log shape stops being recognised",
     '        if "payload" in step and "step" in step:',
     "        if False:"),
    ("any step carrying a result becomes evidence, not only a tool result",
     '            if step.get("step") != TOOL_RESULT_STEP:',
     "            if False:"),
    ("a number the model passed as an argument becomes evidence for it",
     '                "result": payload.get("result"),',
     '                "result": [payload.get("result"), payload.get("arguments")],'),
    ("a boolean in a result is counted as the number one",
     "    if isinstance(payload, bool):\n        return",
     "    if False:\n        return"),

    # -- invariant 3 on the report -------------------------------------------
    ("a finding quotes the answer without passing it through the output guard",
     "    return sandbox.guard_stream(text[:MAX_EVIDENCE], GUARD_STREAM).strip()",
     "    return text[:MAX_EVIDENCE].strip()"),

    # -- the domain rules ----------------------------------------------------
    # Each of these is invisible on the real county, where every rule already
    # holds, and is reachable only from a fixture frame built to break it.
    ("the exposure rule fires on the units that satisfy it",
     "        (exposed > population + POPULATION_SLACK) & (population >= 0.0),",
     "        (exposed < population + POPULATION_SLACK) & (population >= 0.0),"),
    ("an index below zero stops being a violation",
     "        (values < -UNIT_SLACK) | (values > 1.0 + UNIT_SLACK),",
     "        (values > 1.0 + UNIT_SLACK),"),
    ("an index above one stops being a violation",
     "        (values < -UNIT_SLACK) | (values > 1.0 + UNIT_SLACK),",
     "        (values < -UNIT_SLACK),"),
    ("the rank is required to be dense over all units rather than the scored ones",
     "    scored = int(numeric(frame, Col.RISK_SCORE).notna().sum())",
     "    scored = len(frame)"),
    ("two units sharing one rank stops being a violation",
     "    if seen != expected:",
     "    if False:"),
    ("the depth rule fires on the units that satisfy it",
     '        frame, mean > peak + UNIT_SLACK, "floods deeper on average than at its deepest"',
     '        frame, mean < peak + UNIT_SLACK, "floods deeper on average than at its deepest"'),
    ("the elevation rule fires on the units that satisfy it",
     '        frame, lowest > mean + UNIT_SLACK, "sits lower on average than at its lowest point"',
     '        frame, lowest < mean + UNIT_SLACK, "sits lower on average than at its lowest point"'),
    ("a rule whose columns are absent is run anyway rather than skipped",
     "            if not present.issuperset(rule.columns):",
     "            if False:"),
    ("check() stops consulting the frame, so the domain rules never reach the model",
     "        if not tools.analysis_built():",
     "        if True:"),

    # -- the trade-off rule, which is criterion SG enforced -------------------
    ("an answer that orders nothing is asked for a weighting anyway",
     "        if not ORDERING_LANGUAGE.search(answer) or not (names_units(answer) or ranked_in_run(calls)):",
     "        if False:"),
    ("ordering words alone fire the gate again, without a named unit",
     "        if not ORDERING_LANGUAGE.search(answer) or not (names_units(answer) or ranked_in_run(calls)):",
     "        if not ORDERING_LANGUAGE.search(answer):"),
    ("a list of GEOIDs no longer counts as naming units",
     "    return bool(LONG_DIGITS.search(answer)) or bool(TRACT_NAME.search(answer))",
     "    return bool(TRACT_NAME.search(answer))"),
    ("a tract named by number no longer counts as naming units",
     "    return bool(LONG_DIGITS.search(answer)) or bool(TRACT_NAME.search(answer))",
     "    return bool(LONG_DIGITS.search(answer))"),
    ("a ranking call no longer counts, so an ordering that names no unit escapes",
     "        if not ORDERING_LANGUAGE.search(answer) or not (names_units(answer) or ranked_in_run(calls)):",
     "        if not ORDERING_LANGUAGE.search(answer) or not names_units(answer):"),
    ("any tool call counts as a ranking, so a provenance note is sent back",
     '    return any(call.get("tool") in RANKING_TOOLS for call in calls)',
     '    return bool(calls)'),
    ("an ordering that names no weighting stops being a finding",
     "        if not WEIGHTING_LANGUAGE.search(answer):",
     "        if False:"),
    ("an ordering that hides who loses stops being a finding",
     "        if not TRADEOFF_LANGUAGE.search(answer):",
     "        if False:"),
    ("the wording added for who loses is gone, so five drafts that said who loses are sent back",
     r'    "|" + WOULD_NOT_PRIORITISE + "|" + LEFT_OUT_UNITS + r")\b",',
     r'    r")\b",'),
    ("a bare left out counts as naming who loses, so a dropped data layer passes",
     '    LEFT_OUT + WITHIN_THREE_WORDS + UNIT_WORD + "|" + UNIT_WORD + WITHIN_THREE_WORDS + LEFT_OUT',
     '    LEFT_OUT'),
    ("would not must sit next to prioritised again, so would not have prioritised is sent back",
     r'WOULD_NOT_PRIORITISE = r"would\s+not\s+(?:\w+\s+){0,2}prioriti[sz]\w*"',
     r'WOULD_NOT_PRIORITISE = r"would\s+not\s+prioriti[sz]\w*"'),
    ("the three words may span a line break, so a heading's unit word excuses a dropped layer",
     r'''WITHIN_THREE_WORDS = r"[^\S\n]+(?:\w[\w'\u2019-]*[^\S\n]+){0,2}"''',
     r'''WITHIN_THREE_WORDS = r"\s+(?:\w[\w'\u2019-]*\s+){0,2}"'''),
    ("a lone dash counts as a word, so left out - tracts excuses a dropped layer",
     r'''WITHIN_THREE_WORDS = r"[^\S\n]+(?:\w[\w'\u2019-]*[^\S\n]+){0,2}"''',
     r'''WITHIN_THREE_WORDS = r"[^\S\n]+(?:[\w'\u2019-]+[^\S\n]+){0,2}"'''),
    ("any number of words may sit between left out and a unit word",
     r'''WITHIN_THREE_WORDS = r"[^\S\n]+(?:\w[\w'\u2019-]*[^\S\n]+){0,2}"''',
     r'''WITHIN_THREE_WORDS = r"[^\S\n]+(?:\w[\w'\u2019-]*[^\S\n]+)*"'''),
    ("a unit word may run on into a hyphen, so tract-level excuses a dropped layer",
     r'''UNIT_WORD = r"(?<![\w'\u2019-])(?:communit(?:y|ies)|tracts?|units?|neighbou?rhoods?)(?![\w'\u2019-])"''',
     r'''UNIT_WORD = r"(?<![\w'\u2019-])(?:communit(?:y|ies)|tracts?|units?|neighbou?rhoods?)\b"'''),
    ("a unit word may follow a hyphen, so census-tract excuses a dropped layer",
     r'''UNIT_WORD = r"(?<![\w'\u2019-])(?:communit(?:y|ies)|tracts?|units?|neighbou?rhoods?)(?![\w'\u2019-])"''',
     r'''UNIT_WORD = r"\b(?:communit(?:y|ies)|tracts?|units?|neighbou?rhoods?)(?![\w'\u2019-])"'''),
    ("units and neighbourhoods stop counting as unit words",
     r'''UNIT_WORD = r"(?<![\w'\u2019-])(?:communit(?:y|ies)|tracts?|units?|neighbou?rhoods?)(?![\w'\u2019-])"''',
     r'''UNIT_WORD = r"(?<![\w'\u2019-])(?:communit(?:y|ies)|tracts?)(?![\w'\u2019-])"'''),
    ("any number of words may sit between would not and prioritise",
     r'''WOULD_NOT_PRIORITISE = r"would\s+not\s+(?:\w+\s+){0,2}prioriti[sz]\w*"''',
     r'''WOULD_NOT_PRIORITISE = r"would\s+not\s+(?:\w+\s+)*prioriti[sz]\w*"'''),

    # -- what the report says about itself -----------------------------------
    ("a cleared call log costs one finding per number rather than one finding",
     "        if found and not calls:",
     "        if False:"),
    ("the report counts every number as traceable rather than the traced ones",
     "            numbers_traceable=len(self.traced),",
     "            numbers_traceable=len(found),"),
    ("a report grows without bound, so a finding crowds the turns that are left",
     "        if len(findings) <= MAX_FINDINGS:",
     "        if True:"),
    ("a backtick span is masked whole again, so the weights inside it are never checked",
     '    if rule is not CODE_SPAN:',
     '    if True:'),
    ("any word matching a tool name counts as a credit, so a weight named vulnerability_index is flagged",
     r'    name: re.compile(rf"`{name}`|\b{name}\s+tool\b") for name in contracts.TOOL_NAMES',
     r'    name: re.compile(rf"\b{name}\b") for name in contracts.TOOL_NAMES'),
    ("a code joined to a name in backticks leaks its digits as a claim again",
     r'SPAN_NAME = re.compile(r"[\w.:=/-]*[A-Za-z_][\w.:=/-]*")',
     r'SPAN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")'),
    ("a span token needs no letter, so a number in backticks is erased as a name",
     r'SPAN_NAME = re.compile(r"[\w.:=/-]*[A-Za-z_][\w.:=/-]*")',
     r'SPAN_NAME = re.compile(r"[\w.:=/-]+")'),
    ("a number with a unit in backticks is masked as though it were a name",
     '        and not QUANTITY_WITH_UNIT.fullmatch(token.group(0))',
     '        and True'),
    ("the real-answer checks read the newest run on disk again",
     "    return transcript_of(REAL_RUN_FIXTURE)",
     "    return real_run()"),
]


ACQUIRE_MUTATIONS: list[tuple[str, str, str]] = [
    # -- every page against the service's own count --------------------------
    ("a page that disagrees with the count is returned anyway",
     "    if received != expected:\n",
     "    if False:\n"),
    ("a count mismatch is never asked again",
     "    retry=retry_if_exception_type(FeatureCountMismatch),\n",
     "    retry=retry_if_exception_type(CRSMismatch),\n"),
    ("an unusable count reply lets that attempt's pages through unchecked",
     '    if expected is None:\n        ledger.outcomes.append("unusable")\n',
     '    if expected is None:\n        return payload, pages, None, note\n        ledger.outcomes.append("unusable")\n'),
    ("an explicit refusal to count is treated as a bad reply, so no layer comes back",
     "        if exc.code is not None and 400 <= exc.code < 500 and exc.code not in _RETRYABLE_STATUS:\n",
     "        if False:\n"),
    ("a 429 count reply is taken as a refusal to count instead of a busy service",
     "        if exc.code is not None and 400 <= exc.code < 500 and exc.code not in _RETRYABLE_STATUS:\n",
     "        if exc.code is not None and 400 <= exc.code < 500:\n"),
    ("one refusal is believed without asking the count again",
     "    for asked in range(1, config.MAX_RETRIES + 1):\n",
     "    for asked in range(1, 2):\n"),
    ("a count the service already gave is not used to check a later attempt",
     "        if ledger.known is not None:\n            # The service counted earlier",
     "        if False:\n            # The service counted earlier"),
    ("the re-request forgets the count the first attempt gave",
     "            base, layer_id, params, timeout_s=timeout_s, oid_field=oid_field, ledger=ledger\n        )\n        count_attempts.append(attempts)\n",
     "            base, layer_id, params, timeout_s=timeout_s, oid_field=oid_field, ledger=CountLedger()\n        )\n        count_attempts.append(attempts)\n"),
    ("the count request drops the query's filter and counts the whole layer",
     'COUNT_FILTER_PARAMS: tuple[str, ...] = ("where", "geometry", "geometryType", "inSR", "spatialRel")\n',
     "COUNT_FILTER_PARAMS: tuple[str, ...] = ()\n"),
    ("a feature the parser drops is returned one short",
     "    if counted is not None and len(gdf) != counted:\n",
     "    if False:\n"),
    # -- the reference the response declares ---------------------------------
    ("a mislabelled response is refused without the one re-request",
     "    except CRSMismatch:\n        # One re-request",
     "    except CRSMismatch:\n        raise\n        # One re-request"),
    ("coordinates are never held to the declared reference's range",
     "    crs_notes.append(_assert_plausible_extent(gdf, declared_crs, query_url))\n",
     "    crs_notes.append('range not checked')\n"),
    ("the range check never compares the west edge",
     "        minx < xmin - slack_x\n",
     "        False\n"),
    ("the range check never compares the east edge",
     "        or maxx > xmax + slack_x\n",
     "        or False\n"),
    ("the range check never compares the south edge",
     "        or miny < ymin - slack_y\n",
     "        or False\n"),
    ("the range check never compares the north edge",
     "        or maxy > ymax + slack_y\n",
     "        or False\n"),
    ("a layer with no geometry is reported as inside the range",
     "    if not all(math.isfinite(value) for value in (minx, miny, maxx, maxy)):\n",
     "    if False:\n"),
    ("a reference crossing the antimeridian refuses every one of its own coordinates",
     "    if usable.west > usable.east and reference.is_geographic:\n",
     "    if False:\n"),
    ("a projected reference crossing the antimeridian loses its range check",
     "    if usable.west > usable.east and reference.is_geographic:\n",
     "    if usable.west > usable.east:\n"),
    ("any longitude passes under a reference whose area of use crosses 180",
     "        value >= usable.west - slack_x or value <= usable.east + slack_x\n",
     "        True\n"),
    ("refusals after a reply that was not one are believed",
     '        elif all(outcome == "refused" for outcome in ledger.outcomes):\n',
     "        elif True:\n"),
    ("a count that changes between attempts is adopted",
     "    if ledger.known is not None and expected != ledger.known:\n",
     "    if False:\n"),
    # -- every layer after tracts reaches the tracts --------------------------
    ("every extent meets every other",
     "    return bool(box(*mine.total_bounds).intersects(box(*theirs.total_bounds)))\n",
     "    return True\n"),
    ("extents are compared in whatever CRS each arrived in",
     "    mine = aligner.to_working_crs(frame)\n",
     "    mine = frame\n"),
    ("a layer that lands elsewhere is accepted",
     "    if not meets_extent(frame, tracts, align.Alignment(registry)):\n",
     "    if False:\n"),
    ("no tract layer reads as a passed extent check",
     '        return f"{dataset}: no tract layer is registered yet, so its extent was not compared"\n',
     '        return f"{dataset}: its extent meets the tract layer\'s"\n'),
    ("a refused raster is left on disk for the old record to read",
     "        # compared is as unsafe to leave for the old record as one that was refused.\n        path.unlink(missing_ok=True)\n",
     "        # compared is as unsafe to leave for the old record as one that was refused.\n"),
    ("a raster that could not be compared is left on disk",
     "    except Exception:\n        # Any failure here, not only a refusal",
     "    except CRSMismatch:\n        # Any failure here, not only a refusal"),
    # -- what an error message may carry -------------------------------------
    ("a transport error keeps its query string, and with it the encoded extent",
     '    return QUERY_STRING.sub("?<query withheld>", text)\n',
     "    return text\n"),
    ("one edge centre past the bbox refuses the whole layer again",
     "    return outside * 2 > total",
     "    return outside > 0"),
    ("exactly half the layer outside counts as most of it",
     "    return outside * 2 > total",
     "    return outside * 2 >= total"),
    ("a layer that lies somewhere else is no longer refused",
     "    if _mostly_outside(outside, len(gdf)):",
     "    if False:"),
    ("the containment note says every point is inside when some are not",
     "    if outside:\n        containment = (",
     "    if False:\n        containment = ("),
    ("an empty Overpass answer is noted as every point inside",
     "    elif len(gdf):",
     "    elif True:"),
]


FAULTS_MUTATIONS: list[tuple[str, str, str]] = [
    ('the injector is armed at import, when nobody asked for it',
     '_ACTIVE: FaultPlan | None = None\n',
     '_ACTIVE: FaultPlan | None = FaultPlan(settings=FaultConfig(kind="empty", rate=1.0, seed=0))\n'),
    ('the injector fires on every call regardless of the configured rate',
     '        if not plan.decide(kwargs.get("timeout")):\n',
     '        if False:\n'),
    ('the guard reports the injector off while it is installed',
     '    return _ACTIVE is not None\n',
     '    return False\n'),
    ("the block leaves acquire's session replaced after it exits",
     '        acquire._SESSION = inner\n        _ACTIVE = None\n',
     '        _ACTIVE = None\n'),
    ('a second fault session may open inside the first',
     '    if _ACTIVE is not None:\n        raise RuntimeError(\n',
     '    if False:\n        raise RuntimeError(\n'),
    ('the seed is ignored, so a run is not reproducible',
     '        self.rng.seed(self.settings.seed)\n',
     '        self.rng.seed()\n'),
    ('every seed produces the same sequence, so the seed does nothing',
     '        self.rng.seed(self.settings.seed)\n',
     '        self.rng.seed(0)\n'),
    ('an injected timeout is raised as a failure acquire will not retry',
     '            raise requests.exceptions.Timeout(f"injected {kind} for {url}")\n',
     '            raise acquire.ServiceError(f"injected {kind} for {url}")\n'),
    ('the harness strips the timeout off every call it lets through',
     '        if not plan.decide(kwargs.get("timeout")):\n',
     '        kwargs.pop("timeout", None)\n        if not plan.decide(kwargs.get("timeout")):\n'),
    ('the empty kind raises instead of returning a response',
     '        payload[FEATURE_KEY] = []\n',
     '        raise acquire.TransientError("injected empty")\n'),
    ('a truncated page keeps every feature, so the fault is invisible',
     '        payload[FEATURE_KEY] = features[: len(features) // 2]\n        payload.pop(LIMIT_KEY, None)\n',
     '        payload[FEATURE_KEY] = features\n        payload.pop(LIMIT_KEY, None)\n'),
    ('a truncated page keeps the transfer-limit flag, so paging notices',
     '        payload[FEATURE_KEY] = features[: len(features) // 2]\n        payload.pop(LIMIT_KEY, None)\n',
     '        payload[FEATURE_KEY] = features[: len(features) // 2]\n'),
    ('the wrong-CRS substitute is the CRS that was requested',
     '    return 4326 if requested != 4326 else 3857\n',
     '    return requested\n'),
    ('wrong_crs declares the requested reference back unchanged',
     '        substitute = other_sr(out_sr)\n',
     '        substitute = out_sr\n'),
    ('a run that completed with the wrong numbers counts as recovered',
     '        correct=completed and features == expect_features and crs == expect_crs,\n',
     '        correct=completed,\n'),
    ('extra turns are reported as zero however many attempts were spent',
     '        extra_turns=max(0, attempts - clean_attempts),\n',
     '        extra_turns=0,\n'),
    ('an attempt no fault could corrupt is counted as an injection',
     '        except FaultNotApplicable:\n            plan.not_applicable += 1\n',
     '        except FaultNotApplicable:\n            plan.injected += 1\n'),
    ('the choke-point scan looks for a pattern acquire does not contain',
     '    call_sites = len(re.findall(r"_session\\(\\)\\.request\\(", source))\n',
     '    call_sites = len(re.findall(r"_no_such_call_site\\(", source))\n'),

    # -- the standing faults the count, CRS and extent checks are tested on --
    ('the fixture tells the truth about its count when told to disagree',
     '            elif settings.count_reported is not None:\n',
     '            elif False:\n'),
    ('the fixture counts when told it cannot',
     '            if scripted == REFUSE or (scripted is None and settings.refuse_count):\n',
     '            if scripted == REFUSE:\n'),
    ('the fixture serves degrees when told to serve metres under a degree label',
     '                SAMPLE_FEATURE_COUNT, out_sr, offset, page, metres=settings.metres\n',
     '                SAMPLE_FEATURE_COUNT, out_sr, offset, page, metres=False\n'),
    ('empty no longer reaches a count reply, so the bad count is never injected',
     '    if isinstance(payload, dict) and COUNT_KEY in payload and FEATURE_KEY not in payload:\n',
     '    if False:\n'),
    ('truncated halves a count reply too, so a second wrong number can agree by chance',
     '        if kind != "empty":\n            raise FaultNotApplicable(f"{kind} has nothing to corrupt in a count reply")\n',
     ''),
    ('the fixture answers a scripted refusal with a real count',
     '            if scripted == REFUSE or (scripted is None and settings.refuse_count):\n',
     '            if scripted is None and settings.refuse_count:\n'),
]


TRANSFER_MUTATIONS: list[tuple[str, str, str]] = [
    (
        "the isolated snapshot is redirected to the saved primary snapshot",
        "        config.SNAPSHOT_DIR = paths.snapshot_dir\n",
        '        config.SNAPSHOT_DIR = originals["SNAPSHOT_DIR"]\n',
    ),
    (
        "the production transfer dispatch uses the primary study area",
        "    area = config.TRANSFER_AREA\n",
        "    area = config.STUDY_AREA\n",
    ),
    (
        "the isolation context restores only four of the five config paths",
        (
            "    finally:\n"
            "        for name in CONFIG_PATHS:\n"
            "            setattr(config, name, originals[name])\n"
        ),
        (
            "    finally:\n"
            "        for name in CONFIG_PATHS[:-1]:\n"
            "            setattr(config, name, originals[name])\n"
        ),
    ),
    (
        "a failed transfer attempt is declared completed",
        '        report["status"] = "failed"\n',
        '        report["status"] = "completed"\n',
    ),
]


AGENT_MUTATIONS: list[tuple[str, str, str]] = [
    ("the rules stop telling the model to name only the tools it called",
     "  Name only the tools you called in this run.\"\"\"",
     "  \"\"\""),
    ("critic off still runs the critic over every draft",
     "    critic = critic_module() if use_critic else None",
     "    critic = critic_module()"),
    ("the loop never hands its switches to the tools",
     "    tools.configure_run(code_attempts=code_attempts, critic_enabled=use_critic)",
     "    tools.configure_run()"),
    ("run_start records the critic as on whatever the run did",
     '            "use_critic": use_critic,',
     '            "use_critic": True,'),
    ("a caller's run id is ignored, so a crash cannot be matched to its cell",
     '    run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")',
     '    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")'),
]


VERIFY_MUTATIONS: list[tuple[str, str, str]] = [
    ("scratch builds leave the build directories where they were",
     "                setattr(config, name, scratch / value.name)",
     "                setattr(config, name, value)"),
    ("scratch builds never put the build directories back",
     "        finally:\n            for name, value in saved.items():\n                setattr(config, name, value)",
     "        finally:\n            pass"),
    ("a rewrite with identical bytes leaves the stamp unchanged",
     "        path.as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)",
     "        path.as_posix(): (path.stat().st_size, 0)"),
    ("a changed file is never reported as moved",
     "    moved = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))",
     "    moved: list[str] = []"),
    ("a watch over no file passes",
     "         bool(before) and not moved and not appeared),",
     "         not moved and not appeared),"),
]


REDACT_MUTATIONS: list[tuple[str, str, str]] = [
    ("any projects/ folder is read as a Vertex project",
     r'PROJECT_SEGMENT = re.compile(r"aiplatform\.googleapis\.com/[^/\s\"' + "'" + r']+/projects/([^/\s\"' + "'" + r'?#]+)")',
     r'PROJECT_SEGMENT = re.compile(r"projects/([^/\s\"' + "'" + r'?#]+)")'),
    ("dictionary keys keep the project id",
     "            return {clean(key) if isinstance(key, str) else key: walk(value) for key, value in item.items()}",
     "            return {key: walk(value) for key, value in item.items()}"),
    ("a secret the environment names is never replaced",
     "    replacements.update(secrets or {})",
     "    replacements.update({})"),
    ("each string counts one replacement however many it held",
     "                counts[placeholder] = counts.get(placeholder, 0) + hits",
     "                counts[placeholder] = counts.get(placeholder, 0) + 1"),
    ("an unredacted project id is never reported",
     "    if project_ids(payload):",
     "    if False:"),
    ("a redacted transcript is written with CRLF on every platform",
     '    return json.dumps(payload, indent=2, default=str).encode("utf-8")',
     '    return json.dumps(payload, indent=2, default=str).replace("\\n", "\\r\\n").encode("utf-8")'),
    ("an AWS account id stays in an access refusal",
     "    replacements.update({name: ARN_PLACEHOLDER for name in account_arns(payload)})",
     "    replacements.update({})"),
    ("an AWS account id left in a transcript goes unreported",
     "    if account_arns(payload):",
     "    if False:"),
]


COHORT_MUTATIONS: list[tuple[str, str, str]] = [
    ("a checkout with a tracked change may be declared",
     "        blocking.append(line)",
     "        pass"),
    ("untracked code under src/ may be declared",
     '        if line.startswith("??") and not path.startswith("src/"):',
     '        if line.startswith("??"):'),
    ("a cohort with runs may be declared again",
     '        if existing.get("runs"):',
     "        if False:"),
    ("a run that raised stops the cohort instead of being recorded",
     "        except Exception as exc:",
     "        except ZeroDivisionError as exc:"),
    ("--resume reruns cells that already finished",
     "        if key in done:\n            continue",
     "        if False:\n            continue"),
    ("an interrupted entry is left as started",
     '            entry["status"] = "interrupted"',
     "            pass"),
    ("an edited frozen file goes unnoticed",
     "        if not (paths.root / name).is_file() or fingerprint(paths.root / name) != digest",
     "        if False"),
    ("a cell with no replies inherits whatever script was set before it",
     "            os.environ.pop(tools.SCRIPTED_REPLIES_ENV, None)\n        options = {",
     "            pass\n        options = {"),
    ("the declaration is checked once, so an edit mid-run reaches later cells",
     '        problems = checks(manifest, paths)\n        if problems:\n            write_json(paths.manifest, manifest)\n            raise ValueError("refusing to run: " + "; ".join(problems))\n        condition = condition_named(cell["condition"])',
     '        condition = condition_named(cell["condition"])'),
    ("a cell that moves the committed snapshot does not stop the cohort",
     '        if not entry["primary_snapshot_unchanged"]:',
     "        if False:"),
    ("primary cells run on the committed snapshot",
     "            with snapshot_copy():",
     "            with contextlib.nullcontext():"),
    ("an unscripted cell may prompt a terminal",
     "        tools.ELICIT = False\n        try:",
     "        try:"),
    ("the manifest's question copies are trusted without comparison",
     '        if manifest.get("questions") != document["questions"]:',
     "        if False:"),
    ("only the model id is compared, not the other model settings",
     "    if declared != current:",
     '    if declared.get("model") != current.get("model"):'),
    ("the loop bounds go unchecked",
     '    if manifest.get("bounds") != loop_bounds():',
     "    if False:"),
    ("edited code under src/ is never named against the declared commit",
     '    return [f"{name} differs from the declared commit" for name in changed.stdout.split()] + [',
     "    return [] + ["),
    ("the declared temperature is a fixed value, not the configured one",
     '        "temperature": config.MODEL_TEMPERATURE,',
     '        "temperature": 0.0,'),
    ("the declared client timeout is a fixed value, not the configured one",
     '        "client_timeout_s": config.MODEL_TIMEOUT_S,',
     '        "client_timeout_s": 300.0,'),
    ("the declared retry bound is a fixed value, not the configured one",
     '        "client_max_retries": config.MODEL_MAX_RETRIES,',
     '        "client_max_retries": 2,'),
]


REPORT_MUTATIONS: list[tuple[str, str, str]] = [
    ("a session whose runs all failed counts as a repair success",
     '            session[0]["exit_code"] != 0 and any(item["exit_code"] == 0 for item in session[1:])',
     '            session[0]["exit_code"] != 0'),
    ("the leader's GEOID counts as naming who loses",
     '        "named_displaced": bool(named & displaced),',
     '        "named_displaced": bool(named & ranked),'),
    ("a run with no final answer passes the critic",
     '        "final_draft_passed": answered and report.passed,',
     '        "final_draft_passed": report.passed,'),
    ("a zero weight counts as a stated weight",
     "        if isinstance(value, (int, float)) and not isinstance(value, bool) and float(value) != 0.0",
     "        if isinstance(value, (int, float)) and not isinstance(value, bool)"),
    ("a number in a sentence that names no weight counts as a weight",
     "            critic.rounds_to(claim, value) and _names_weight(_sentence_at(final, claim.start), key)",
     "            critic.rounds_to(claim, value)"),
    ("a partial cohort clears the agent keys from missing_evidence",
     '    if complete:\n        return block, [], ""',
     '    if True:\n        return block, [], ""'),
    ("a critic edited after the declaration is accepted",
     "    if not critic_path.is_file() or cohort.fingerprint(critic_path) != declared_critic:",
     "    if False:"),
    ("a transfer report with a status nobody defined is read",
     "        if status not in TRANSFER_REPORT_STATUSES:",
     "        if False:"),
    ("a completed transfer report whose outputs are missing is read",
     "            if missing:\n                raise EvidenceError(",
     "            if False:\n                raise EvidenceError("),
    ("a pair whose full run failed a code run counts as noise",
     '        if by_cell[(question, full)]["failed_code_runs"] == 0\n        and by_cell[(question, repair)]["failed_code_runs"] == 0',
     '        if by_cell[(question, repair)]["failed_code_runs"] == 0'),
    ("a pair whose repair_off run failed a code run counts as noise",
     '        if by_cell[(question, full)]["failed_code_runs"] == 0\n        and by_cell[(question, repair)]["failed_code_runs"] == 0',
     '        if by_cell[(question, full)]["failed_code_runs"] == 0'),
    ("a pair where only one run ranked counts in the top-ten share",
     'if first["top_ten"] and second["top_ten"]',
     'if first["top_ten"] or second["top_ten"]'),
    ("the top-ten set keeps rank order, so a reordering counts as a difference",
     '        "top_ten": frozenset(rankings[-1][:TOP_TEN]) if rankings else None,',
     '        "top_ten": tuple(rankings[-1][:TOP_TEN]) if rankings else None,'),
    ("the first ranking is read instead of the last",
     '        "top_ten": frozenset(rankings[-1][:TOP_TEN]) if rankings else None,',
     '        "top_ten": frozenset(rankings[0][:TOP_TEN]) if rankings else None,'),
    ("every GEOID of a ranking counts, not the first ten",
     '        "top_ten": frozenset(rankings[-1][:TOP_TEN]) if rankings else None,',
     '        "top_ten": frozenset(rankings[-1]) if rankings else None,'),
    ("a refusal after a ranking empties the run's top-ten set",
     '        for geoids in [_ranked_geoids(str(item.get("tool")), item.get("arguments") or {}, item.get("result") or {})]\n        if geoids\n',
     '        for geoids in [_ranked_geoids(str(item.get("tool")), item.get("arguments") or {}, item.get("result") or {})]\n'),
    ("compare_scenarios gives its first row instead of the row the call ranked by",
     '        own = [row for row in rows if "answered_by" in row] or [row for row in rows if row.get("preset") == named]',
     '        own = rows[:1]'),
    ("a stated weighting's row is passed over for the preset argument's row",
     '        own = [row for row in rows if "answered_by" in row] or [row for row in rows if row.get("preset") == named]',
     '        own = [row for row in rows if row.get("preset") == named]'),
    ("a menu pick is read as the default preset",
     '        named = str(arguments.get("preset") or vulnerability.DEFAULT_PRESET.name)',
     '        named = vulnerability.DEFAULT_PRESET.name'),
    ("the noise keys leave missing_evidence before the cohort finishes",
     '    return list(AGENT_METRICS) + [f"run_to_run_noise.{name}" for name in NOISE_METRICS]',
     '    return list(AGENT_METRICS)'),
]


LLM_CLIENT_MUTATIONS: list[tuple[str, str, str]] = [
    ("the request carries no temperature",
     '        "messages": messages,\n        "temperature": config.MODEL_TEMPERATURE,',
     '        "messages": messages,'),
    ("the request carries a temperature config never set",
     '        "temperature": config.MODEL_TEMPERATURE,',
     '        "temperature": 1.0,'),
    ("the request carries temperature 0.0 whatever config says",
     '        "temperature": config.MODEL_TEMPERATURE,',
     '        "temperature": 0.0,'),
    ("a request overrides the client's timeout with its own",
     '    response = client.chat.completions.create(**request)',
     '    response = client.chat.completions.create(**request, timeout=600.0)'),
    ("the client keeps the SDK's default timeout",
     '        api_key=api_key(),\n        timeout=config.MODEL_TIMEOUT_S,',
     '        api_key=api_key(),'),
    ("the client keeps the SDK's default retry bound",
     '        timeout=config.MODEL_TIMEOUT_S,\n        max_retries=config.MODEL_MAX_RETRIES,',
     '        timeout=config.MODEL_TIMEOUT_S,'),
    ("a request with tools leaves tool_choice to the server",
     '        request["tool_choice"] = "auto"',
     '        pass'),
    ("the Vertex branch sends no minted token",
     '        return vertex_access_token()',
     '        return config.API_KEY or "not-needed"'),
    ("the Bedrock branch sends no minted token",
     '        return bedrock_access_token()',
     '        return config.API_KEY or "not-needed"'),
    ("the Bedrock token is signed for a region config never set",
     '        aws_cli_credentials(), config.BEDROCK_REGION, datetime.now(timezone.utc), config.BEDROCK_TOKEN_LIFETIME_S',
     '        aws_cli_credentials(), "us-east-1", datetime.now(timezone.utc), config.BEDROCK_TOKEN_LIFETIME_S'),
    ("the Bedrock token outlives the configured lifetime",
     '        "X-Amz-Expires": str(lifetime_s),',
     '        "X-Amz-Expires": "43200",'),
    ("a temporary login's session token is left out of the signature",
     '    if credentials.get("SessionToken"):',
     '    if False:'),
    ("the signing key skips the service",
     '    for part in (day, region, service, "aws4_request"):',
     '    for part in (day, region, "aws4_request"):'),
    ("the stray tool-call marker stays in the text",
     '        drop_stray_marker(choice.message)',
     '        pass'),
    ("the marker is dropped even when the tool call was lost",
     '    if getattr(message, "tool_calls", None) and message.content:',
     '    if message.content:'),
    ("the Bedrock token is signed for GET, which the endpoint refuses",
     '        ("POST", "/", canonical,',
     '        ("GET", "/", canonical,'),
    ("the canonical request loses the blank line after its headers",
     'f"host:{BEDROCK_TOKEN_HOST}", "", "host",',
     'f"host:{BEDROCK_TOKEN_HOST}", "host",'),
    ("an AWS CLI that hangs is waited on forever",
     "text=True, timeout=AWS_CLI_TIMEOUT_S,",
     "text=True,"),
    ("an AWS CLI failure is not reported as one",
     "    if exported.returncode != 0:",
     "    if False:"),
]


TARGETS: dict[str, list[tuple[str, str, str]]] = {
    "llm_client": LLM_CLIENT_MUTATIONS,
    "report": REPORT_MUTATIONS,
    "verify": VERIFY_MUTATIONS,
    "redact": REDACT_MUTATIONS,
    "cohort": COHORT_MUTATIONS,
    "agent": AGENT_MUTATIONS,
    "align": ALIGN_MUTATIONS,
    "hazard": HAZARD_MUTATIONS,
    "vulnerability": VULNERABILITY_MUTATIONS,
    "risk": RISK_MUTATIONS,
    "pipeline": PIPELINE_MUTATIONS,
    "schemas": SCHEMAS_MUTATIONS,
    "tools": TOOLS_MUTATIONS,
    "sandbox": SANDBOX_MUTATIONS,
    "critic": CRITIC_MUTATIONS,
    "faults": FAULTS_MUTATIONS,
    "acquire": ACQUIRE_MUTATIONS,
    "transfer": TRANSFER_MUTATIONS,
}
"""Which module each mutation edits, and therefore which `--check` runs.

A module listed here with no mutations is a module whose checks have never been
broken on purpose, which is the state this harness exists to make visible. The
run prints a per-module count so an empty list reads as `0/0 caught` rather than
disappearing into a healthy-looking total."""


def run_check(module: str) -> tuple[int, list[str]]:
    checker = import_of(CHECKED_BY.get(module, module))
    try:
        proc = subprocess.run(
            [str(PYTHON), "-m", f"src.{checker}", "--check"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return 1, [f"(timed out after {CHECK_TIMEOUT_S} s: the check hung)"]
    failing = [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip().startswith("[FAIL]")
    ]
    if not failing and proc.returncode != 0:
        tail = proc.stderr.strip().splitlines()
        failing = ["(crashed: " + (tail[-1][:110] if tail else "no stderr") + ")"]
    return proc.returncode, failing


def mutate_module(module: str) -> list[tuple[str, object, list[str]]]:
    """Apply every mutation for one module, restoring the file in a finally."""
    source = source_of(module)
    backup = backup_of(module)
    original = source.read_text(encoding="utf-8")
    try:
        with backup.open("x", encoding="utf-8") as stream:
            stream.write(original)
    except FileExistsError:
        raise SystemExit(
            f"REFUSING TO OVERWRITE RECOVERY BACKUP {backup.relative_to(ROOT).as_posix()}\n"
            "compare it with the live source and recover or remove it deliberately"
        ) from None

    baseline_code, baseline_failing = run_check(module)
    if baseline_code != 0:
        backup.unlink(missing_ok=True)
        raise SystemExit(
            f"BASELINE IS NOT GREEN for {source.relative_to(ROOT).as_posix()} "
            "-- fix that before mutating\n"
            + "\n".join(f"  {line}" for line in baseline_failing)
        )

    results: list[tuple[str, object, list[str]]] = []
    try:
        for label, needle, replacement in TARGETS[module]:
            if needle not in original:
                results.append((label, "NEEDLE NOT FOUND", []))
                continue
            source.write_text(original.replace(needle, replacement, 1), encoding="utf-8")
            code, failing = run_check(module)
            results.append((label, code, failing))
    finally:
        source.write_text(original, encoding="utf-8")
        backup.unlink(missing_ok=True)
    return results


def main() -> int:
    wanted = [arg for arg in sys.argv[1:] if not arg.startswith("-")] or list(TARGETS)
    unknown = [module for module in wanted if module not in TARGETS]
    if unknown:
        print(f"no mutations defined for {unknown}; known modules: {list(TARGETS)}")
        return 2

    print("MUTATION RESULTS -- a mutation that exits 0 is a check that cannot fail\n")
    survivors: list[str] = []
    total = 0
    for module in wanted:
        results = mutate_module(module)
        total += len(results)
        module_survivors = 0
        relative_source = source_of(module).relative_to(ROOT).as_posix()
        print(
            f"-- {relative_source}, checked by "
            f"`python -m src.{import_of(CHECKED_BY.get(module, module))} --check`"
        )
        for label, code, failing in results:
            caught = code == 1 and bool(failing)
            print(f"[{'CAUGHT  ' if caught else 'SURVIVED'}] exit={code}  {label}")
            for line in failing[:2]:
                print(f"           {line}")
            if not caught:
                survivors.append(f"{module}: {label}")
                module_survivors += 1
        print(
            f"   {len(results) - module_survivors}/{len(results)} caught in {module}\n"
        )

    print(f"{total - len(survivors)}/{total} mutations caught across {len(wanted)} module(s)")
    for label in survivors:
        print(f"  SURVIVOR: {label}")
    return 0 if not survivors else 1


if __name__ == "__main__":
    raise SystemExit(main())
