"""
Load the staged SMART CSVs into the SDE tables, server-side with arcpy.

Run this ON THE SERVER inside an ArcGIS Pro Python environment, after
copying the data/staging folder from the workstation that ran
stage_backfill.py (the folder is gitignored, so git does not carry it).

Default is the recommended truncate/append: every row in each target
table is deleted and the matching CSV from staging/full is inserted,
regenerating the history with consistent conventions. Pass
--variant append_only to instead append staging/append_only (rows after
the original load) without deleting anything.

Target tables are found inside the SDE workspace by name and field
signature: a table qualifies when it contains every CSV column, and
the best name match wins. The dry run prints the resolution -- check it
before running with --apply.

Date fields are written as naive datetimes exactly as staged (UTC
convention, no timezone conversion), matching the monthly ETL.

Usage (dry run first -- shows what would be loaded, writes nothing):

    python load_staged_to_sde.py --staging <path to copied staging folder>

Then apply:

    python load_staged_to_sde.py --staging <same path> --apply
"""

from __future__ import annotations

import argparse
import csv
import sys
# Aliased import: importing arcpy can inject a `datetime` module reference
# into the running script's namespace, clobbering `from datetime import
# datetime`. The underscored alias is safe from that.
from datetime import datetime as _datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_DB = r"F:\GIS\DB_CONNECT\Collection.sde"
DEFAULT_STAGING = ROOT / "data" / "staging"

# CSV stem -> normalized name fragment used to pick among candidate tables.
# Resolved longest-fragment first so Daily Vehicle Counts claims its table
# before Vehicle Counts is matched.
DATASETS = {
    "TTD_SMART_DailyVehicleCounts": "dailyvehiclecounts",
    "TTD_SMART_VehicleCounts": "vehiclecounts",
    "TTD_SMART_VRUCounts": "vrucounts",
    "TTD_SMART_SafetyInsights": "safetyinsights",
}

PROGRESS_EVERY = 100_000


def normalize(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


def read_csv(path: Path) -> tuple[list[str], list[dict]]:
    # utf-8-sig: the staged CSVs carry a BOM, which would otherwise glue
    # itself onto the first column name and break field matching.
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
    return list(reader.fieldnames), rows


def resolve_tables(db: str, csv_columns: dict[str, list[str]], arcpy) -> dict[str, str]:
    """Map each CSV stem to the one SDE table that fits it."""
    arcpy.env.workspace = db
    tables = arcpy.ListTables() or []
    fields_by_table = {}
    for table in tables:
        if "smart" not in normalize(table):
            continue
        fields_by_table[table] = {
            f.name for f in arcpy.ListFields(str(Path(db) / table))
        }

    resolved, claimed = {}, set()
    # Longest fragment first: "dailyvehiclecounts" before "vehiclecounts".
    for stem in sorted(csv_columns, key=lambda s: -len(DATASETS[s])):
        fragment = DATASETS[stem]
        needed = set(csv_columns[stem])
        candidates = [
            t for t, fields in fields_by_table.items()
            if t not in claimed and needed <= fields and fragment in normalize(t)
        ]
        if len(candidates) != 1:
            listing = "\n  ".join(candidates) or "(none)"
            sys.exit(
                f"Could not resolve the table for {stem}.csv in {db}.\n"
                f"Need a table containing fields {sorted(needed)} with "
                f"'{fragment}' in its name. Candidates:\n  {listing}"
            )
        resolved[stem] = candidates[0]
        claimed.add(candidates[0])
    return resolved


def converters_for(table_path: str, columns: list[str], arcpy):
    """Per-column converter from CSV string to the table's field type."""
    types = {f.name: f.type for f in arcpy.ListFields(table_path)}
    convs = {}
    for col in columns:
        ftype = types[col]
        if ftype == "Date":
            convs[col] = lambda v: _datetime.fromisoformat(v) if v else None
        elif ftype in ("Integer", "SmallInteger", "BigInteger"):
            convs[col] = lambda v: int(float(v)) if v else None
        elif ftype in ("Double", "Single"):
            convs[col] = lambda v: float(v) if v else None
        else:
            convs[col] = lambda v: v if v != "" else None
    return convs


def load_table(table_path: str, columns: list[str], rows: list[dict],
               truncate: bool, arcpy) -> None:
    describe = arcpy.Describe(table_path)
    versioned = getattr(describe, "isVersioned", False)
    convs = converters_for(table_path, columns, arcpy)

    # The delete runs outside the insert's edit session: DeleteRows and
    # TruncateTable are geoprocessing tools that manage their own edits.
    if truncate:
        if versioned:
            print("  deleting existing rows (versioned table)...")
            arcpy.management.DeleteRows(table_path)
        else:
            print("  truncating...")
            arcpy.management.TruncateTable(table_path)

    def do_load():
        print(f"  inserting {len(rows):,} rows...")
        with arcpy.da.InsertCursor(table_path, columns) as cursor:
            for i, row in enumerate(rows, 1):
                cursor.insertRow([convs[c](row[c]) for c in columns])
                if i % PROGRESS_EVERY == 0:
                    print(f"    {i:,} / {len(rows):,}")

    if versioned:
        parts = Path(table_path).parts
        workspace = str(Path(*parts[: next(
            i for i, p in enumerate(parts) if p.lower().endswith(".sde")
        ) + 1]))
        editor = arcpy.da.Editor(workspace)
        editor.startEditing(with_undo=False, multiuser_mode=True)
        editor.startOperation()
        try:
            do_load()
            editor.stopOperation()
            editor.stopEditing(save_changes=True)
        except Exception:
            editor.abortOperation()
            editor.stopEditing(save_changes=False)
            raise
    else:
        do_load()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--staging", default=str(DEFAULT_STAGING),
        help="Path to the copied staging folder, the one holding full/ and "
             "append_only/ (default: %(default)s).",
    )
    parser.add_argument(
        "--db", default=DEFAULT_DB,
        help="SDE connection the SMART tables live in (default: %(default)s).",
    )
    parser.add_argument(
        "--variant", choices=["full", "append_only"], default="full",
        help="full = truncate/append the complete history (default, "
             "recommended); append_only = append new rows, delete nothing.",
    )
    parser.add_argument(
        "--only", nargs="*",
        help="Restrict to these CSV stems, e.g. TTD_SMART_VRUCounts "
             "(default: every staged CSV).",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Actually load. Without this flag the script is a dry run.",
    )
    args = parser.parse_args(argv)

    staging = Path(args.staging) / args.variant
    if not staging.is_dir():
        sys.exit(f"Staging folder not found: {staging}")

    import arcpy  # deferred: requires an ArcGIS Pro Python environment

    if not arcpy.Exists(args.db):
        sys.exit(f"SDE connection not reachable: {args.db}")

    stems = [s for s in DATASETS if (staging / f"{s}.csv").exists()]
    if args.only:
        stems = [s for s in stems if s in set(args.only)]
    if not stems:
        sys.exit(f"No staged CSVs found in {staging}")

    print(f"Reading CSVs from {staging} ...")
    columns, rows = {}, {}
    for stem in stems:
        columns[stem], rows[stem] = read_csv(staging / f"{stem}.csv")
        print(f"  {stem}.csv: {len(rows[stem]):,} rows")

    tables = resolve_tables(args.db, columns, arcpy)
    truncate = args.variant == "full"

    print(f"\nPlan ({'truncate/append' if truncate else 'append only'}):")
    for stem in stems:
        table_path = str(Path(args.db) / tables[stem])
        existing = int(arcpy.management.GetCount(table_path)[0])
        action = "replace" if truncate else "append onto"
        print(f"  {stem}.csv ({len(rows[stem]):,} rows) -> {action} "
              f"{tables[stem]} ({existing:,} rows now)")

    if not args.apply:
        print("\nDry run -- nothing written. Re-run with --apply to load.")
        return 0

    for stem in stems:
        table_path = str(Path(args.db) / tables[stem])
        print(f"\n{stem} -> {tables[stem]}")
        load_table(table_path, columns[stem], rows[stem], truncate, arcpy)
        final = int(arcpy.management.GetCount(table_path)[0])
        print(f"  done: table now has {final:,} rows")

    print("\nAll loaded. Next: python scripts/run_etl.py --preflight, then the "
          "QA notebook (notebooks/Data_QAQC.ipynb) sections 2 and 4.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
