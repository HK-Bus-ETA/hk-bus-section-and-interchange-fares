#!/usr/bin/env python3
"""Discover and extract section fares from KMB's published route notices."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
import json
from pathlib import Path
import re
import subprocess
from threading import Event, Lock
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from fetch_route_fares import KMB_ROUTES, fetch_json, kmb_notice_sections

KMB_WEB = "https://search.kmb.hk/KMBWebSite/"
NOTICE_TITLE = re.compile(r"\bsection(?:al)? fares?\b|分段收費", re.I)
NOTICE_FILENAME = re.compile(r"[A-Za-z0-9_-]+\.(?:html?|pdf)", re.I)
REQUEST_INTERVAL = 0.5
MAX_ATTEMPTS = 10
MAX_DOCUMENT_SIZE = 5 * 1024 * 1024


class NoticeRequests:
    def __init__(self):
        self.lock = Lock()
        self.stopped = Event()
        self.next_request = 0.0

    def get(self, url):
        for attempt in range(MAX_ATTEMPTS):
            try:
                return self.get_once(url)
            except HTTPError as error:
                if error.code == 429:
                    self.stopped.set()
                if error.code not in {408, 500, 502, 503, 504} or attempt + 1 == MAX_ATTEMPTS:
                    raise
            except (OSError, HTTPException) as error:
                if self.stopped.is_set() or attempt + 1 == MAX_ATTEMPTS:
                    raise OSError(str(error)) from error
            self.stopped.wait(min(2 ** attempt, 30))

    def get_once(self, url):
        with self.lock:
            self.stopped.wait(max(0, self.next_request - time.monotonic()))
            if self.stopped.is_set():
                raise OSError("KMB requested a pause with HTTP 429")
            self.next_request = time.monotonic() + REQUEST_INTERVAL
        with urlopen(url, timeout=12) as response:
            body = response.read(MAX_DOCUMENT_SIZE + 1)
        if len(body) > MAX_DOCUMENT_SIZE:
            raise ValueError("KMB notice exceeds the document size limit")
        return body


def list_fare_notices(requests, route, bound):
    query = urlencode({"action": "getAnnounce", "route": route, "bound": bound})
    url = f"{KMB_WEB}Function/FunctionRequest.ashx?{query}"
    body = json.loads(requests.get(url))
    if body.get("result") is not True or not isinstance(body.get("data"), list):
        raise ValueError("Unexpected KMB route notice list")
    matches = set()
    for notice in body["data"]:
        titles = " ".join(notice.get(key) or "" for key in ("kpi_title", "kpi_title_chi"))
        filename = notice.get("kpi_noticeimageurl") or ""
        if NOTICE_TITLE.search(titles) and NOTICE_FILENAME.fullmatch(filename):
            matches.add(f"{KMB_WEB}AnnouncementPicture.ashx?{urlencode({'url': filename})}")
    return matches


def collect_notices(catalogue, routes=None):
    requested = {(row["route"], {"O": "1", "I": "2"}[row["bound"]])
                 for row in catalogue if row["bound"] in {"O", "I"}
                 and (routes is None or row["route"] in routes)}
    requests = NoticeRequests()
    by_route = {}
    document_urls = set()
    problems = set()
    with ThreadPoolExecutor(max_workers=3) as pool:
        listings = {entry: pool.submit(list_fare_notices, requests, *entry) for entry in sorted(requested)}
        for (route, bound), result in listings.items():
            try:
                urls = result.result()
            except (OSError, ValueError) as error:
                problems.add(route)
                if not requests.stopped.is_set():
                    print(f"::warning::KMB {route} direction {bound} notice list: {error}", flush=True)
                continue
            for url in urls:
                by_route.setdefault(route, set()).add(url)
                document_urls.add(url)
        downloads = {url: pool.submit(requests.get, url) for url in sorted(document_urls)}
        output = {}
        unparsed = set()
        for route in sorted(set(by_route) | problems):
            rows, sources = [], []
            if route in problems:
                sources.append({"sourceUrl": f"{KMB_WEB}?{urlencode({'action':'routesearch','route':route})}",
                                "status": "unavailable"})
            for url in sorted(by_route.get(route, ())):
                source = {"sourceUrl": url}
                try:
                    body = downloads[url].result()
                    parsed = kmb_notice_sections(body, route, url)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    source["status"] = "unavailable"
                    print(f"::warning::KMB {route} fare notice: {error}", flush=True)
                else:
                    rows.extend(parsed)
                    if not parsed:
                        unparsed.add(url)
                sources.append(source)
            output[route] = {"sectionFares": rows, "sources": sources}
    if requests.stopped.is_set():
        print("::warning::KMB returned HTTP 429. Remaining notice requests were skipped.", flush=True)
    confirmed = sum(bool(entry["sectionFares"]) for entry in output.values())
    print(f"KMB fare notices: {len(requested)} route directions, {len(document_urls)} documents, "
          f"{confirmed} routes with extracted fares, {len(unparsed)} documents without an extracted offer, "
          f"{len(problems)} routes with incomplete notice lists.", flush=True)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("routes", nargs="*")
    args = parser.parse_args()
    catalogue = fetch_json(KMB_ROUTES)["data"]
    requested = {route.upper() for route in args.routes} or None
    result = collect_notices(catalogue, requested)
    with args.output.open("w", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False)


if __name__ == "__main__":
    main()
