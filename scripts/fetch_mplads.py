#!/usr/bin/env python3
"""Pull MPLADS export CSVs from api.empoweredindian.in for both Lok Sabha terms.

The API defaults to ls_term=18, which is how the first dump ended up being half
the data. This fetches 17 and 18 explicitly and merges each dataset into one
file with an added ls_term column.

Usage:
    python3 scripts/fetch_mplads.py                # fetch all, skip existing
    python3 scripts/fetch_mplads.py --force        # re-fetch even if present
    python3 scripts/fetch_mplads.py --only mp-summary
    python3 scripts/fetch_mplads.py --self-check   # no network, tests merge logic
"""

import argparse
import csv
import datetime
import http.client
import io
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.empoweredindian.in/api/export"
TERMS = (17, 18)
USER_AGENT = "mplads-risk-monitor/1.0 (SIH26102 research fetch)"
DATASETS = {
    "completed-works": "mplads_completed_works",
    "recommended-works": "mplads_recommended_works",
    "expenditures": "mplads_expenditures",
    "mp-summary": "mplads_mp_summary",
}
OUT_DIR = pathlib.Path(__file__).resolve().parent.parent / "MPLADS DATA"

# csv fields hold long work descriptions; the default 128KB limit is fine today
# but the cost of not caring is a hard crash mid-download.
csv.field_size_limit(10 * 1024 * 1024)


def open_export(endpoint, ls_term, state=None, attempts=3):
    """GET one export as a streaming text handle. Retries on transient errors."""
    query = {"ls_term": ls_term, **({"state": state} if state else {})}
    url = f"{API}/{endpoint}?{urllib.parse.urlencode(query)}"
    # The API 403s urllib's default User-Agent.
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, attempts + 1):
        try:
            resp = urllib.request.urlopen(req, timeout=180)
            return io.TextIOWrapper(resp, encoding="utf-8", newline="")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            # A 4xx other than 429 is the API's answer, not a glitch.
            permanent = (isinstance(exc, urllib.error.HTTPError)
                         and 400 <= exc.code < 500 and exc.code != 429)
            if attempt == attempts or permanent:
                raise
            print(f"    retry {attempt}/{attempts - 1} after {exc}", file=sys.stderr)
            time.sleep(2 * attempt)


def term_states(ls_term):
    """State names for a term, read from mp-summary (one row per MP, small)."""
    with open_export("mp-summary", ls_term) as stream:
        return sorted({row["State"] for row in csv.DictReader(stream) if row["State"]})


def term_chunks(endpoint, ls_term):
    """Yield (state, stream) pairs covering the whole term.

    Since 2026-12-12 the API refuses exports over 50,000 rows with a 413, which
    completed-works and expenditures exceed. Those are fetched state by state.
    """
    try:
        stream = open_export(endpoint, ls_term)
    except urllib.error.HTTPError as exc:
        if exc.code != 413:
            raise
    else:
        yield None, stream
        return
    # ponytail: rows whose State is absent from mp-summary would be skipped;
    # add a total-count check if the API ever exposes one.
    for state in term_states(ls_term):
        try:
            stream = open_export(endpoint, ls_term, state)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:  # no rows for this state
                continue
            raise
        yield state, stream


def merge_terms(endpoint, out_path):
    """Write one CSV combining every term, with ls_term as the last column."""
    rows_written = 0
    header = None
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, quoting=csv.QUOTE_ALL)
        for term in TERMS:
            print(f"  ls_term={term} ...", end="", flush=True)
            term_rows = 0
            for state, stream in term_chunks(endpoint, term):
                with stream:
                    reader = csv.reader(stream)
                    incoming_header = next(reader)
                    if header is None:
                        header = incoming_header + ["ls_term"]
                        writer.writerow(header)
                    elif incoming_header + ["ls_term"] != header:
                        raise SystemExit(
                            f"{endpoint}: header changed between terms\n"
                            f"  expected {header}\n  got      {incoming_header}"
                        )
                    col = incoming_header.index("State") if state else None
                    for row in reader:
                        # The state filter is case-insensitive; keep only exact
                        # matches so a loose match can't double-count rows.
                        if state and row[col].casefold() != state.casefold():
                            continue
                        writer.writerow(row + [term])
                        term_rows += 1
            rows_written += term_rows
            print(f" {term_rows} rows" + (" (by state)" if state else ""))
    return header, rows_written


def verify(out_path):
    """Every row has a known ls_term and the right field count."""
    with out_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        width = len(header)
        seen = set()
        count = 0
        for n, row in enumerate(reader, start=2):
            if len(row) != width:
                raise SystemExit(f"{out_path.name}:{n}: {len(row)} fields, want {width}")
            seen.add(row[-1])
            count += 1
    if seen != {str(t) for t in TERMS}:
        raise SystemExit(f"{out_path.name}: ls_term values {sorted(seen)}, want {list(TERMS)}")
    return count


def fetch_verified(endpoint, out_path, attempts=3):
    """merge_terms + verify, refetching the whole dataset if either fails.

    The source sits behind Cloudflare, which can end a 200 response early: on
    2026-11-04 term 18 stopped after 261 rows, mid-row. open_export's retries
    never see that, so the nightly run died on a glitch gone a minute later.
    """
    for attempt in range(1, attempts + 1):
        try:
            _, rows = merge_terms(endpoint, out_path)
            return rows, verify(out_path)
        except (SystemExit, OSError, csv.Error, http.client.HTTPException) as exc:
            if attempt == attempts:
                raise
            print(f"\n  attempt {attempt} failed ({exc}); refetching", file=sys.stderr)
            time.sleep(30 * attempt)


def self_check():
    """Merge logic survives quoted commas and embedded newlines. No network."""
    sample = '"Work ID","Work Description"\r\n1,"Road, phase 2\nsecond line"\r\n'

    real_open = globals()["open_export"]
    globals()["open_export"] = lambda endpoint, ls_term, state=None, attempts=3: io.StringIO(sample)
    try:
        tmp = OUT_DIR.parent / ".fetch_mplads_selfcheck.csv"
        header, rows = merge_terms("fake", tmp)
        assert header == ["Work ID", "Work Description", "ls_term"], header
        assert rows == len(TERMS), rows
        assert verify(tmp) == len(TERMS)
        with tmp.open(encoding="utf-8", newline="") as fh:
            body = list(csv.reader(fh))
        assert body[1][1] == "Road, phase 2\nsecond line", body[1]
        assert body[1][2] == "17" and body[2][2] == "18", body

        # A stream cut mid-row is refetched, not fatal.
        cut = sample[:sample.index("\r\n") + 3]  # header, then one field of a row
        streams = iter([cut, sample, sample, sample])
        globals()["open_export"] = lambda endpoint, ls_term, state=None, attempts=3: io.StringIO(next(streams))
        real_sleep, time.sleep = time.sleep, lambda s: None
        try:
            assert fetch_verified("fake", tmp) == (len(TERMS), len(TERMS))
        finally:
            time.sleep = real_sleep

        # Over the API's 50k-row cap: 413, then fetched per state listed in
        # mp-summary. 404 = state has no rows; loose matches are dropped.
        def capped(endpoint, ls_term, state=None, attempts=3):
            if endpoint == "mp-summary":
                return io.StringIO('"MP Name","State"\r\na,Goa\r\nb,Kerala\r\n')
            if state is None:
                raise urllib.error.HTTPError("u", 413, "Payload Too Large", None, None)
            if state == "Kerala":
                raise urllib.error.HTTPError("u", 404, "Not Found", None, None)
            return io.StringIO('"Work ID","State"\r\n1,Goa\r\n2,GOA\r\n3,North Goa\r\n')
        globals()["open_export"] = capped
        real_sleep, time.sleep = time.sleep, lambda s: None
        try:
            assert fetch_verified("fake", tmp) == (2 * len(TERMS), 2 * len(TERMS))
        finally:
            time.sleep = real_sleep
        tmp.unlink()
    finally:
        globals()["open_export"] = real_open
    print("self-check ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="overwrite existing output")
    ap.add_argument("--only", choices=sorted(DATASETS), help="fetch one dataset")
    ap.add_argument("--self-check", action="store_true", help="test merge logic offline")
    # The nightly workflow fetches into the directory it hands the loader,
    # rather than into the repository's own data folder.
    ap.add_argument("--out", type=pathlib.Path, default=OUT_DIR,
                    help=f"where to write the CSVs (default: {OUT_DIR})")
    args = ap.parse_args()

    if args.self_check:
        self_check()
        return

    out_dir = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.date.today().isoformat()
    wanted = [args.only] if args.only else list(DATASETS)

    for endpoint in wanted:
        out_path = out_dir / f"{DATASETS[endpoint]}_{stamp}.csv"
        if out_path.exists() and not args.force:
            print(f"{endpoint}: {out_path.name} exists, skipping (--force to redo)")
            continue
        print(f"{endpoint}:")
        rows, verified = fetch_verified(endpoint, out_path)
        size_mb = out_path.stat().st_size / 1e6
        print(f"  -> {out_path.name}  {verified} rows  {size_mb:.1f} MB")
        assert verified == rows, (verified, rows)


if __name__ == "__main__":
    main()
