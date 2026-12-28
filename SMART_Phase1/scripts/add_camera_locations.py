"""
Add new DERQ camera locations to the SMART Traffic Camera feature class in SDE.

Run this ON THE SERVER (or any machine with an SDE connection) inside the
arcgispro-py3 environment -- it writes with arcpy so GlobalID, editor tracking,
and projection are handled natively by the geodatabase, rather than pushing
features through the REST endpoint.

Idempotent: it reads the LocationIds already in the feature class and inserts
only cameras that are missing, so running it twice adds nothing twice.

Candidate cameras come from metadata/derq_roster_snapshot.csv by default (a
tracked snapshot of the DERQ /locations roster, refreshed from the workstation
that holds the API key). Pass --source derq to query the API live instead,
on a machine with the derq-api-key environment variable.

--fc takes the camera feature class path OR the feature dataset that holds it
(the script finds the one feature class with LocationId/LocationName fields).
The default is the server's SDE connection:

    F:\\GIS\\DB_CONNECT\\Collection.sde\\SDE.Transportation_Planning

Usage (dry run first -- shows what would be inserted, writes nothing):

    python add_camera_locations.py

Then apply:

    python add_camera_locations.py --apply

The camera layer is the pipeline's roster of record: anything inserted here is
fetched by the ETL on its next run. After applying, re-run stage_backfill.py
(or the scheduled ETL) so the new cameras' history is pulled from DERQ.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "metadata" / "derq_roster_snapshot.csv"

# Fields written on insert. GlobalID, OBJECTID, created_user/date and
# last_edited_user/date are populated by the geodatabase itself.
INSERT_FIELDS = ["LocationId", "LocationName", "Latitude", "Longitude",
                 "Status", "SHAPE@"]

WGS84 = 4326

DEFAULT_FC = r"F:\GIS\DB_CONNECT\Collection.sde\SDE.Transportation_Planning"

# Fields that identify the camera feature class inside a feature dataset.
ROSTER_FIELDS = {"locationid", "locationname"}


def resolve_feature_class(path: str, arcpy) -> str:
    """Accept a feature class path or a feature dataset containing one.

    When given a feature dataset, find the single feature class that has
    LocationId and LocationName fields; error if none or several match.
    """
    describe = arcpy.Describe(path)
    if describe.dataType != "FeatureDataset":
        return path

    matches = []
    for child in describe.children:
        if child.dataType != "FeatureClass":
            continue
        fields = {f.name.lower() for f in child.fields}
        if ROSTER_FIELDS <= fields:
            matches.append(child.catalogPath)

    if len(matches) == 1:
        return matches[0]
    if not matches:
        sys.exit(f"No feature class with LocationId/LocationName fields found "
                 f"in {path}. Pass --fc with the camera feature class path.")
    sys.exit("Multiple candidate feature classes found:\n  "
             + "\n  ".join(matches)
             + "\nPass --fc with the exact one.")


def load_candidates(source: str) -> list[dict]:
    """The full DERQ roster, from the tracked snapshot or the live API."""
    if source == "derq":
        from derq_client import DerqClient
        from smart_config import load_settings

        roster = DerqClient(load_settings()).get_locations()
        return roster.to_dict("records")

    if not SNAPSHOT.exists():
        sys.exit(f"Snapshot not found: {SNAPSHOT}. Pass --source derq, or refresh "
                 "the snapshot from a machine with the derq-api-key set.")
    with SNAPSHOT.open(encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--fc", default=DEFAULT_FC,
        help="Path to the SMART Traffic Camera feature class, or the feature "
             "dataset that holds it (default: %(default)s).",
    )
    parser.add_argument(
        "--source", choices=["snapshot", "derq"], default="snapshot",
        help="Where the candidate roster comes from (default: the tracked "
             "metadata/derq_roster_snapshot.csv).",
    )
    parser.add_argument(
        "--status", default="Temporary",
        help="Status value for inserted cameras (default: %(default)s). The "
             "ETL fetches both Permanent and Temporary per config.yaml.",
    )
    parser.add_argument(
        "--only", nargs="*",
        help="Restrict to these LocationIds (default: every missing camera).",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Actually insert. Without this flag the script is a dry run.",
    )
    args = parser.parse_args(argv)

    import arcpy  # deferred: requires the arcgispro-py3 environment

    if not arcpy.Exists(args.fc):
        sys.exit(f"Feature class not found or not reachable: {args.fc}")

    fc = resolve_feature_class(args.fc, arcpy)
    args.fc = fc

    describe = arcpy.Describe(args.fc)
    target_sr = describe.spatialReference
    print(f"Target: {args.fc}")
    print(f"  spatial reference: {target_sr.name} ({target_sr.factoryCode})")
    print(f"  versioned: {getattr(describe, 'isVersioned', False)}")

    existing = {
        row[0]
        for row in arcpy.da.SearchCursor(args.fc, ["LocationId"])
        if row[0]
    }
    print(f"  existing cameras: {len(existing)}")

    candidates = load_candidates(args.source)
    missing = [c for c in candidates if c["LocationId"] not in existing]
    if args.only:
        missing = [c for c in missing if c["LocationId"] in set(args.only)]

    if not missing:
        print("Nothing to add -- every roster camera is already in the feature class.")
        return 0

    print(f"\n{len(missing)} camera(s) to insert (Status='{args.status}'):")
    for cam in missing:
        print(f"  {cam['LocationId']}  {cam['LocationName']}  "
              f"({cam['Latitude']}, {cam['Longitude']})")

    if not args.apply:
        print("\nDry run -- nothing written. Re-run with --apply to insert.")
        return 0

    wgs84 = arcpy.SpatialReference(WGS84)
    inserted = 0

    def do_inserts():
        nonlocal inserted
        with arcpy.da.InsertCursor(args.fc, INSERT_FIELDS) as cursor:
            for cam in missing:
                lat, lon = float(cam["Latitude"]), float(cam["Longitude"])
                point = arcpy.PointGeometry(arcpy.Point(lon, lat), wgs84)
                cursor.insertRow([
                    cam["LocationId"], cam["LocationName"], lat, lon,
                    args.status, point.projectAs(target_sr),
                ])
                inserted += 1
                print(f"  inserted {cam['LocationName']}")

    if getattr(describe, "isVersioned", False):
        workspace = str(Path(args.fc).parent)
        if workspace.lower().endswith((".gdb", ".sde")) is False:
            # Feature class may sit under a feature dataset; walk up to the .sde.
            parts = Path(args.fc).parts
            workspace = str(Path(*parts[: next(
                i for i, p in enumerate(parts) if p.lower().endswith(".sde")
            ) + 1]))
        editor = arcpy.da.Editor(workspace)
        editor.startEditing(with_undo=False, multiuser_mode=True)
        editor.startOperation()
        try:
            do_inserts()
            editor.stopOperation()
            editor.stopEditing(save_changes=True)
        except Exception:
            editor.stopOperation()
            editor.stopEditing(save_changes=False)
            raise
    else:
        do_inserts()

    print(f"\nDone: {inserted} camera(s) inserted.")
    print("Next: re-run the staging (stage_backfill.py --resume) or the scheduled "
          "ETL so the new cameras' history is fetched from DERQ.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
