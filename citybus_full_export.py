#!/usr/bin/env python3
"""Plan, fetch and assemble a Citybus-only update of the fare snapshot."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import time

from citybus_requests import request_json
from fetch_route_fares import (
    CITYBUS_ROUTES, citybus_route, citybus_source_urls, fetch_json, fetch_kmb,
    joint_catalogue, joint_route, kmb_route, write_document,
)

REQUESTS_PER_RUNNER = 5
RUNNERS_PER_WAVE = 10
WAVE_INTERVAL = 240
FIRST_WAVE_DELAY = 300
MINIMUM_WAIT = 120


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def prepare():
    citybus = {row["route"].upper() for row in fetch_json(CITYBUS_ROUTES)["data"]}
    joint = {route.upper() for route in joint_catalogue()}
    if not citybus or any(not re.fullmatch(r"[A-Z0-9]+", route) for route in citybus | joint):
        raise ValueError("Citybus and joint route numbers must be nonempty and alphanumeric")
    routes = sorted(citybus | joint)
    urls = [url for route in routes for url in citybus_source_urls(route)]
    batches = [
        {"batch": offset // REQUESTS_PER_RUNNER + 1,
         "urls": urls[offset:offset + REQUESTS_PER_RUNNER]}
        for offset in range(0, len(urls), REQUESTS_PER_RUNNER)
    ]
    if len(batches) > 256:
        raise ValueError(f"{len(batches)} fetch jobs exceed the GitHub Actions matrix limit")
    waves = (len(batches) + RUNNERS_PER_WAVE - 1) // RUNNERS_PER_WAVE
    write_json(Path("citybus-plan.json"), {
        "routes": routes, "joint": sorted(joint), "batches": batches,
    })
    print(f"Planned {len(routes)} routes ({len(joint)} joint), {len(urls)} URLs, "
          f"{len(batches)} runners and {waves} waves.", flush=True)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("matrix=" + json.dumps({"include": batches}, separators=(",", ":")), file=output)
        print(f"anchor={int(time.time())}", file=output)


def fetch_batch(batch, anchor, urls):
    if not 1 <= len(urls) <= REQUESTS_PER_RUNNER or len(urls) != len(set(urls)):
        raise ValueError("A runner must have one to five distinct URLs")
    wave = (batch - 1) // RUNNERS_PER_WAVE + 1
    release = anchor + FIRST_WAVE_DELAY + (wave - 1) * WAVE_INTERVAL
    wait = release - time.time()
    results = {}
    if wait < MINIMUM_WAIT:
        error = f"Runner arrived too late for wave {wave} and its quiet period"
        print(f"::warning::{error}", flush=True)
        results = {url: {"status": "missed", "error": error} for url in urls}
    else:
        print(f"Wave {wave}, batch {batch}, sleeping {wait:.1f}s", flush=True)
        time.sleep(wait)
        for url in urls:
            print(f"{timestamp()} Requesting {url}", flush=True)
            value, error, _, retry_delay, limited, connection_failed = request_json(url, 20)
            if limited:
                raise SystemExit(f"HTTP 429. Stopping this export. Retry-After {retry_delay}s.")
            if error:
                status = "connection failure" if connection_failed else "request failure"
                results[url] = {"status": status, "error": str(error)}
                print(f"::warning::{str(error).splitlines()[0]}", flush=True)
            else:
                status = "not found" if value is None else ("JSON" if value else "empty JSON")
                results[url] = {"status": status, "value": value or None}
                print(f"{timestamp()} {status}: {url}", flush=True)
    write_json(Path(f"batch-{batch:04}.json"), results)


def assemble(plan_path, fragments, previous, output):
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    joint = set(plan["joint"])
    received = {}
    for batch in plan["batches"]:
        path = fragments / f"batch-{batch['batch']:04}.json"
        results = json.loads(path.read_text(encoding="utf-8"))
        if set(results) != set(batch["urls"]) or received.keys() & results.keys():
            raise ValueError(f"Unexpected or duplicate URLs in {path}")
        received.update(results)
    expected = {url for route in plan["routes"] for url in citybus_source_urls(route)}
    if received.keys() != expected:
        raise ValueError("Collected URLs do not match the complete Citybus route plan")
    statuses = Counter(result["status"] for result in received.values())
    if not statuses["JSON"] and not statuses["empty JSON"]:
        raise ValueError("No Citybus endpoints returned usable JSON")
    fetched = {
        url: ValueError(result["error"]) if "error" in result else result["value"]
        for url, result in received.items()
    }
    # The data branch is a full snapshot, including other operators.
    shutil.copytree(previous, output / "fares")
    kmb_sources = fetch_kmb() if joint else ()
    retrieved_at = timestamp()
    stale = unavailable = 0
    for route in plan["routes"]:
        operator = "joint" if route in joint else "ctb"
        citybus = citybus_route(route, allow_unavailable=True, fetched=fetched)
        if any(source.get("status") == "unavailable" for source in citybus[3]):
            unavailable += 1
            old_path = previous / operator / f"{route}.json"
            if old_path.is_file():
                old = json.loads(old_path.read_text(encoding="utf-8"))
                stale += bool(old["sectionFares"] or old["interchanges"])
        document = joint_route(kmb_route(route, *kmb_sources), citybus) if route in joint else citybus
        write_document(output, operator, route, document, retrieved_at)
    summary = [f"Citybus routes: {len(plan['routes'])} ({len(joint)} joint)",
               f"Source URLs accounted for: {len(received)}",
               *(f"{status}: {count}" for status, count in sorted(statuses.items())),
               f"Routes with unavailable sources: {unavailable}",
               f"Route documents retaining previous fares: {stale}"]
    print("\n".join(summary), flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as file:
            file.write("## Citybus export\n\n" + "\n".join(f"- {item}" for item in summary) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    batch = commands.add_parser("batch")
    batch.add_argument("number", type=int)
    batch.add_argument("anchor", type=int)
    batch.add_argument("urls", type=json.loads)
    merge = commands.add_parser("assemble")
    for name in ("plan", "fragments", "previous", "output"):
        merge.add_argument(name, type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    elif args.command == "batch":
        fetch_batch(args.number, args.anchor, args.urls)
    else:
        assemble(args.plan, args.fragments, args.previous, args.output)


if __name__ == "__main__":
    main()
