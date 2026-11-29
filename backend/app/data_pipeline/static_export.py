"""Export the public site's data: every API response the frontend reads, as files.

The public site has no server (DEC-48), so each answer it shows is a file written here
from the local API, byte for byte. The screener has a file for every session of the
window (DEC-53); `screener/dates.json` lists those sessions, so the frontend can turn a
weekend or a holiday into the session before it, which gives the same rows.

`--check` compares what an export would write with the files on disk and lists every
changed file with the JSON paths that differ (K24). It skips the screener of sessions
inside a month, which the same code computes as at month ends, because comparing every
day takes about ten minutes more; `--check --all` compares every file before a deploy.
"""

import hashlib
import json
import shutil
import time
from datetime import datetime, timezone

from app.data_pipeline.source_files import ROOT, write_json

EXPORT_DIR = ROOT / "frontend/public/data"
MANIFEST_NAME = "manifest.json"
DATES_PATH = "screener/dates.json"
DIFFERENCES = ROOT / "data/processed/static-export-differences.json"
# Enough to read in the command output; the full list is in the differences file.
SHOWN_DIFFERENCES = 30
# JSON paths listed for one changed file; the first few show what kind of change it is.
SHOWN_PATHS_PER_FILE = 10


def planned_files(tickers, sessions, ratios):
    """Every file of the export as (path in the export, API address or None), in a fixed order.

    The list of sessions has no API address: it is written from `sessions` itself.
    """
    files = [("stocks.json", "/stocks")]
    for ticker in tickers:
        files.append((f"stocks/{ticker}/prices.json", f"/stocks/{ticker}/prices"))
        files.append(
            (f"stocks/{ticker}/financials.json", f"/stocks/{ticker}/financials/annual")
        )
        files.append(
            (f"stocks/{ticker}/ratios.json", f"/stocks/{ticker}/ratios/annual")
        )
    for session in sessions:
        day = session.isoformat()
        files.append((f"screener/{day}.json", f"/screener?date={day}"))
    files.append((DATES_PATH, None))
    files.append(("backtest.json", "/backtest"))
    for ratio in ratios:
        files.append((f"backtest/{ratio}.json", f"/backtest/{ratio}"))
    return files


def last_sessions_of_months(sessions):
    """The last session of every month: the screener days a quick check compares."""
    last_by_month = {}
    for session in sessions:
        last_by_month[(session.year, session.month)] = session
    return set(last_by_month.values())


def dates_file(sessions):
    """The list of screener days, compact like the API's own answers."""
    days = [session.isoformat() for session in sessions]
    return json.dumps(days, separators=(",", ":")).encode("utf-8")


def file_content(client, path, address, sessions):
    """The bytes of one file: the API's answer, or the list of sessions."""
    if address is None:
        return dates_file(sessions)
    response = client.get(address)
    if response.status_code != 200:
        raise ValueError(f"{address} answered {response.status_code}, not 200")
    return response.content


def write_export(client, files, sessions, provenance, target=EXPORT_DIR):
    """Replace the export in `target`: the old files go, the new ones come, the manifest last.

    An interrupted run leaves no manifest, so `--check` refuses the directory and the full
    check before a deploy cannot pass on it; running the export again completes it. Returns
    the manifest: the provenance of the data and the SHA-256 and size of each file.
    """
    if target.exists():
        # A file the new export does not write (a company or day dropped) must not stay.
        shutil.rmtree(target)

    entries = {}
    for path, address in files:
        content = file_content(client, path, address, sessions)
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
        entries[path] = {
            "sha256": hashlib.sha256(content).hexdigest(),
            "bytes": len(content),
        }
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **provenance,
        "files": entries,
    }
    write_json(target / MANIFEST_NAME, manifest)
    return manifest


def json_differences(saved, current, path="$"):
    """The JSON paths where two documents differ, from the root down to the changed value."""
    if isinstance(saved, dict) and isinstance(current, dict):
        differences = []
        for key in sorted(set(saved) | set(current)):
            differences += json_differences(
                saved.get(key), current.get(key), f"{path}.{key}"
            )
        return differences
    if isinstance(saved, list) and isinstance(current, list):
        if len(saved) != len(current):
            return [f"{path} (length {len(saved)} → {len(current)})"]
        differences = []
        for index, (saved_item, current_item) in enumerate(
            zip(saved, current, strict=True)
        ):
            differences += json_differences(
                saved_item, current_item, f"{path}[{index}]"
            )
        return differences
    if saved != current:
        return [path]
    return []


def file_differences(saved_bytes, current_bytes):
    """The JSON paths of a changed file; bytes that are not JSON differ as a whole."""
    try:
        saved = json.loads(saved_bytes)
        current = json.loads(current_bytes)
    except ValueError:
        return ["$ (not JSON)"]
    paths = json_differences(saved, current)
    if not paths:
        # Same data in other bytes, for example another number format.
        return ["$ (same data, other bytes)"]
    return paths


def compare_export(client, files, sessions, target=EXPORT_DIR, compare_all=False):
    """Compare what an export would write with the files in `target`, writing nothing."""
    manifest_path = target / MANIFEST_NAME
    if not manifest_path.exists():
        raise ValueError(f"No export to compare in {target}; run export-static first")
    saved_paths = set(json.loads(manifest_path.read_text(encoding="utf-8"))["files"])

    compared_days = {
        session.isoformat() for session in last_sessions_of_months(sessions)
    }
    differences = []
    compared = 0
    skipped = 0
    for path, address in files:
        is_screener_day = path.startswith("screener/") and path != DATES_PATH
        if is_screener_day and not compare_all:
            day = path.removeprefix("screener/").removesuffix(".json")
            if day not in compared_days:
                skipped += 1
                continue
        compared += 1
        current = file_content(client, path, address, sessions)
        saved_file = target / path
        if not saved_file.exists():
            differences.append({"file": path, "paths": ["(missing on disk)"]})
            continue
        saved = saved_file.read_bytes()
        if saved != current:
            paths = file_differences(saved, current)
            differences.append(
                {
                    "file": path,
                    "changed_paths": len(paths),
                    "paths": paths[:SHOWN_PATHS_PER_FILE],
                }
            )
    planned_paths = {path for path, _ in files}
    for path in sorted(saved_paths - planned_paths):
        differences.append({"file": path, "paths": ["(no longer exported)"]})

    return {
        "status": "changed" if differences else "unchanged",
        "compared_files": compared,
        "skipped_screener_days": skipped,
        "changed_files": len(differences),
        "first_differences": differences[:SHOWN_DIFFERENCES],
        "differences": differences,
    }


def stale_fingerprints(manifest, verification):
    """The provenance fields of the manifest that no longer name the database's data.

    Files can stay the same while the database changed in what they do not hold (volume,
    the open), and the manifest would then name data the site was not made from.
    """
    stale = []
    for key in ("price_fingerprint", "metric_history_fingerprint"):
        if manifest[key] != verification[key]:
            stale.append(f"$.{key}")
    return stale


def session_dates(connection):
    """The sessions of the screener's window: the days with prices from its first date on."""
    from sqlalchemy import select

    from app.models import DailyPrice
    from app.screener import EARLIEST_VALUATION_DATE, LATEST_VALUATION_DATE

    query = (
        select(DailyPrice.date)
        .where(
            DailyPrice.date >= EARLIEST_VALUATION_DATE,
            DailyPrice.date <= LATEST_VALUATION_DATE,
        )
        .distinct()
        .order_by(DailyPrice.date)
    )
    return list(connection.execute(query).scalars())


def export_static(check=False, check_all=False):
    """Export the site's data, or with `check` compare an export with the files on disk."""
    # TestClient needs the development requirements; the API itself does not.
    from fastapi.testclient import TestClient

    from app.backtest import RATIO_LOWEST_FIRST
    from app.database import engine
    from app.main import app

    from .verification import verify_db

    started = time.perf_counter()
    verification = None
    if not check or check_all:
        # Only a verified database becomes the public site; a full check before a deploy
        # verifies it as well, a quick check before a commit does not.
        verification = verify_db()

    with engine.connect() as connection:
        sessions = session_dates(connection)
    client = TestClient(app)
    tickers = [stock["ticker"] for stock in client.get("/stocks").json()]
    files = planned_files(tickers, sessions, list(RATIO_LOWEST_FIRST))
    window = {
        "sessions": len(sessions),
        "first_session": sessions[0].isoformat(),
        "last_session": sessions[-1].isoformat(),
    }

    if check:
        result = compare_export(client, files, sessions, compare_all=check_all)
        if verification is not None:
            saved = json.loads((EXPORT_DIR / MANIFEST_NAME).read_text(encoding="utf-8"))
            stale = stale_fingerprints(saved, verification)
            if stale:
                stale_manifest = {"file": MANIFEST_NAME, "paths": stale}
                result["differences"].append(stale_manifest)
                result["first_differences"] = result["differences"][:SHOWN_DIFFERENCES]
                result["changed_files"] = len(result["differences"])
                result["status"] = "changed"
        write_json(DIFFERENCES, {"differences": result.pop("differences")})
        result["differences_file"] = DIFFERENCES.relative_to(ROOT).as_posix()
        result.update(window)
        result["seconds"] = round(time.perf_counter() - started)
        return result

    provenance = {
        "prices": verification["prices"],
        "price_fingerprint": verification["price_fingerprint"],
        "metric_versions": verification["metric_versions"],
        "metric_history_fingerprint": verification["metric_history_fingerprint"],
        **window,
    }
    manifest = write_export(client, files, sessions, provenance)
    sizes = {path: entry["bytes"] for path, entry in manifest["files"].items()}
    largest = max(sizes, key=sizes.get)
    return {
        "status": "exported",
        "directory": EXPORT_DIR.relative_to(ROOT).as_posix(),
        "files": len(sizes) + 1,
        "bytes": sum(sizes.values()),
        "largest_file": largest,
        "largest_bytes": sizes[largest],
        **window,
        "seconds": round(time.perf_counter() - started),
    }
