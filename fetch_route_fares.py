#!/usr/bin/env python3
"""Fetch and publish one versioned fare document for each requested route."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
import gzip
from html.parser import HTMLParser
from html import unescape
import json
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

from citybus_requests import fetch_citybus_sources

KMB = "https://www.kmb.hk/storage/"
CITYBUS = "https://www.citybus.com.hk/"
CITYBUS_TAP_AGAIN_INFO = CITYBUS + "en/uploadedPressRelease/22170_20260311_ENG.pdf"
NLB = "https://www.nlb.com.hk/"
KMB_ROUTES = "https://data.etabus.gov.hk/v1/transport/kmb/route/"
NLB_ROUTES = "https://rt.data.gov.hk/v2/transport/nlb/route.php?action=list"
CITYBUS_ROUTES = "https://rt.data.gov.hk/v2/transport/citybus/route/CTB"
HKBUSETA_ROUTES = "https://data.hkbuseta.com/data.json.gz"
MONEY = re.compile(r"\$\s*(\d+(?:\.\d+)?)")


def fetch(url, *, optional=False):
    response = subprocess.run(
        ["curl", "--silent", "--show-error", "--location", "--retry", "9",
         "--retry-all-errors", "--max-time", "45", "--write-out", "\n%{http_code}", url],
        capture_output=True,
    )
    if response.returncode:
        raise ValueError(f"{url}: {response.stderr.decode().strip()}")
    body, status = response.stdout.rsplit(b"\n", 1)
    if status == b"404" and optional:
        return None
    if status != b"200":
        raise ValueError(f"{url} returned HTTP {status.decode()}")
    return body


def fetch_json(url, *, optional=False):
    body = fetch(url, optional=optional)
    return json.loads(body.decode("utf-8-sig")) if body is not None else None


def clean(text):
    return " ".join((text or "").split())


class FareRemark(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.hidden = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            return
        if tag in {"script", "style"}:
            self.hidden = tag
        elif tag == "a" and (tooltip := dict(attrs).get("data-title")):
            self.text.append(tooltip)
            self.hidden = tag
        elif tag in {"br", "p"}:
            self.text.append("\n")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


def fare_remark(text):
    if not text:
        return None
    if "<" in text:
        text = "".join(FareRemark(text).text)
    text = "\n".join(line.strip() for line in unescape(text).splitlines() if line.strip())
    return text if text and text != "--" else None


def dollar_cents(value):
    if value in (None, ""):
        return None
    cents = Decimal(value) * 100
    if not cents.is_finite() or cents != cents.to_integral_value():
        raise ValueError(f"Invalid HKD amount {value!r}")
    return int(cents)


def minutes(value):
    return int(value) if value and value.strip().isdigit() else None


def leg(operator=None, route=None, direction=None, bound=None, description=None):
    return {
        "operator": clean(operator).lower() or None,
        "routeNumber": clean(route) or None,
        "direction": clean(direction) or None,
        "sourceDirectionCode": clean(bound) or None,
        "description": clean(description) or None,
    }


def section(language, source, amount, description=None, *, origin=None, destination=None,
            day_description=None, conditions=None, source_fare_text=None,
            kind="twoWaySectionFare", tap_again=None):
    record = {
        "language": language, "sourceUrl": source, "kind": kind, "fareCents": amount,
        "description": description, "from": origin, "to": destination,
        "dayDescription": day_description, "conditions": conditions,
        "sourceFareText": source_fare_text,
    }
    if tap_again is not None:
        record["tapAgain"] = tap_again
    return record


def interchange(language, source, first, second, *, location=None, limit=None,
                kind=None, amounts=None, source_discount=None, conditions=None,
                max_transfers=None):
    return {
        "language": language, "sourceUrl": source,
        "firstLeg": first, "secondLeg": second,
        "location": location, "timeLimitMinutes": limit, "maxTransfers": max_transfers,
        "discount": {
            "kind": kind, "amountsCents": amounts or {}, "sourceText": source_discount,
        },
        "conditions": conditions,
    }


class PublishedTables(HTMLParser):
    """Extract plain text and table cells while retaining their published order."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.paragraphs = []
        self.blocks = []
        self.row = None
        self.cell = None
        self.paragraph = None
        # Some KMB pages use this obsolete closing spelling as a line break.
        self.feed(html.replace("</br>", "<br>"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = (int(dict(attrs).get("rowspan", "1")), [])
        elif tag in ("p", "h4") and self.cell is None:
            self.paragraph = []
        elif tag == "br":
            self.handle_data(" ")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            span, chunks = self.cell
            self.row.append((span, clean("".join(chunks))))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
                self.blocks.append(("row", self.row))
            self.row = None
        elif tag in ("p", "h4") and self.paragraph is not None:
            text = clean("".join(self.paragraph))
            if text:
                self.paragraphs.append(text)
                self.blocks.append((tag, text))
            self.paragraph = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell[1].append(data)
        elif self.paragraph is not None:
            self.paragraph.append(data)


def kmb_sections(html, language, source):
    records = {}
    group = []
    notes = []
    spans = {}
    instructions = re.search(r'<div class="inner-description">([^<]+)</div>', html)
    scheme = clean(instructions[1]) if instructions else ""
    stop_reader = re.search(r"validators? at the bus stops after alighting|下車後到指定", scheme, re.I)

    def save_group():
        for route, description, fare, raw in group:
            marked = re.search(r"[*＊]", description + raw)
            applicable_notes = [note for note in notes if marked or not note.startswith(("*", "＊"))]
            onboard = any(re.search(r"onboard validator before alighting|落車前到車頭", note, re.I)
                          for note in applicable_notes)
            reader = "onboard" if onboard else "designatedStop" if stop_reader else None
            records.setdefault(route, []).append(
                section(language, source, fare, description, conditions="\n".join(applicable_notes) or None,
                        source_fare_text=raw, tap_again={"readers": [reader], "sourceUrl": source}
                        if reader else None)
            )
        group.clear()
        notes.clear()
        spans.clear()

    for tag, value in PublishedTables(html).blocks:
        if tag == "h4":
            save_group()
        elif tag == "p" and value.startswith(("#", "*", "＃", "＊")):
            notes.append(value)
        elif tag == "row":
            if any("Boundary of" in text or "收費範圍" in text for _, text in value):
                spans.clear()
                continue
            available = iter(value)
            columns = []
            for index in range(3):
                if index in spans:
                    remaining, text = spans.pop(index)
                    if remaining > 1:
                        spans[index] = (remaining - 1, text)
                else:
                    cell = next(available, None)
                    if cell is None:
                        break
                    rowspan, text = cell
                    if rowspan > 1:
                        spans[index] = (rowspan - 1, text)
                columns.append(text)
            if len(columns) != 3 or next(available, None) is not None:
                continue
            route_label, description, fare_text = columns
            fare = MONEY.search(fare_text)
            if not fare:
                continue
            route_head = re.split(r"[(（]", route_label, maxsplit=1)[0].strip()
            routes = re.split(r"\s*[/／、,，]\s*", route_head)
            for route in routes:
                if re.fullmatch(r"[A-Z]*\d+[A-Z]*", route):
                    details = description if route_label == route else f"{route_label} · {description}"
                    group.append((route, details, dollar_cents(fare[1]), fare_text))
    save_group()
    if not records:
        raise ValueError(f"No KMB section fares parsed from {source}")
    source_note = {
        "language": language, "sourceUrl": source,
        "conditions": scheme or None,
    }
    return records, source_note


def kmb_notice_pdf_blocks(data, route):
    result = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"],
                            input=data, capture_output=True, check=True, timeout=20)
    layout = result.stdout.decode("utf-8")
    route_title = re.compile(rf"^[ \t]*(?:Route\s+|路線\s*)?{re.escape(route)}[ \t]*$", re.I | re.M)
    if route_title.search(layout) and re.search(r"Boundary of Section Fare|分段收費範圍", layout):
        yield from kmb_notice_pdf_direction_rows(layout, route)
        return
    for paragraph in re.split(r"\n\s*\n", layout):
        lines = paragraph.splitlines()
        fares = []
        for line in lines:
            row = re.fullmatch(r"\s*[•●]?\s*(.+?)\s{2,}(\$\s*[\d.]+)\s*", line)
            if row:
                fares.append(("row", [(1, row[1]), (1, row[2])]))
        if fares:
            for line in lines:
                if re.search(r"Card Reader Location|拍卡機位置", line, re.I):
                    yield "p", clean(line)
            yield from fares
        elif paragraph.strip():
            yield "p", clean(paragraph)


def kmb_notice_pdf_direction_rows(layout, route):
    headings = {"Direction Boundary of Section Fare Fare": "to", "方向 分段收費範圍 車費": "往"}
    direction = None
    notes = []
    for line in layout.splitlines():
        heading = headings.get(clean(line))
        if heading:
            direction = heading
        if notes and (not line.strip() or (notes[0].startswith("*乘客") and re.match(r"\s*Effective", line))):
            yield "p", clean(" ".join(notes))
            notes.clear()
        elif notes:
            notes.append(line.strip())
        elif direction and line.lstrip().startswith("*"):
            notes.append(line.strip())
            direction = None
        elif direction:
            cells = re.split(r"\s{2,}", line.strip())
            if len(cells) >= 3 and re.fullmatch(r"\$[\d.]+\*", cells[-1]):
                yield "p", f"{route} {direction} {cells[-3]}"
                yield "row", [(1, cells[-2]), (1, cells[-1])]
    if notes:
        yield "p", clean(" ".join(notes))


KMB_NOTICE_DIRECTION = re.compile(
    r"^(?:Route\s+|路線\s*)?([A-Z]*\d+[A-Z]*)\s+(往|to\s+|towards\s+)", re.I
)
KMB_READER_HEADER = re.compile(r"Card Reader Location|拍卡機位置", re.I)


def kmb_notice_pdf_table_blocks(data):
    # Some PDF fonts introduce spaces within words and prices in layout mode.
    result = subprocess.run(["pdftotext", "-raw", "-enc", "UTF-8", "-", "-"],
                            input=data, capture_output=True, check=True, timeout=20)
    heading = None
    labels = []
    instructions = []
    table = False
    location_table = False
    for line in [*result.stdout.decode("utf-8").splitlines(), ""]:
        line = clean(re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", line))
        if not line or KMB_NOTICE_DIRECTION.match(line):
            if instructions:
                yield "p", " ".join(instructions)
            if line:
                yield "p", line
            heading = line
            labels = []
            instructions = []
            table = location_table = False
            continue
        if not heading:
            continue
        if re.fullmatch(r"路段\s*分段收費|Section Section Fare|拍卡機位置\s*分段收費|"
                        r"Card Reader Location Section Fare", line, re.I):
            table = True
            location_table = bool(KMB_READER_HEADER.search(line))
            if location_table:
                yield "p", line
            continue
        if table and re.match(r"乘客|Passengers\b", line, re.I):
            table = False
            instructions.append(line)
        elif table:
            fare = re.fullmatch(r"(.*?)\s*(\$\s*[\d.]+)", line)
            fragment = fare[1] if fare else line
            label = fragment.strip(" •●")
            if label:
                if location_table and labels and not fragment.startswith(("•", "●")):
                    labels[-1] += " " + label
                else:
                    labels.append(label)
            if fare and labels:
                description = (" / " if location_table else " ").join(labels)
                yield "row", [(1, description), (1, fare[2])]
                labels.clear()
        elif instructions:
            instructions.append(line)


def parse_kmb_notice_sections(blocks, route, source):
    records = []
    heading = language = current_route = None
    location_table = False
    pending = []
    for tag, value in blocks:
        destination = KMB_NOTICE_DIRECTION.match(value) if tag == "p" else None
        if destination:
            heading = value
            current_route = destination[1].upper()
            language = "zh" if destination[2] == "往" else "en"
            location_table = False
            continue
        if heading and tag == "row" and len(value) == 2:
            (_, description), (_, raw_fare) = value
            if KMB_READER_HEADER.search(description):
                location_table = True
            match = MONEY.search(raw_fare)
            if match and description:
                pending.append((current_route, language, heading, description,
                                dollar_cents(match[1]), raw_fare, location_table))
        elif tag == "p" and KMB_READER_HEADER.search(value):
            location_table = True
        elif tag == "p" and pending:
            value = re.sub(r"re-\s+validate", "re-validate", value, flags=re.I)
            instruction_language = "zh" if re.search(r"[\u3400-\u9fff]", value) else "en"
            after_boarding = re.search(
                r"落車[前時後].*(?:再次|重新|確認)|下車[前時後].*(?:再次|重新|確認)|"
                r"\btap\b.*\bwhen they alight\b|\btap\b.*\bagain upon alighting\b|"
                r"(?:before|when|after) (?:alighting|getting off).*\b(?:tap|re-?validate|scan)\b|"
                r"\b(?:tap again|re-?validate)\b.*(?:alight|getting off)", value, re.I
            )
            if not after_boarding:
                continue
            readers = []
            if re.search(r"\bon[- ]?board\b|front of the bus|the same card reader|車頭|車上|同一拍卡機",
                         value, re.I):
                readers.append("onboard")
            if re.search(r"designated (?:bus )?(?:stops?|locations?)|指定(?:巴士)?(?:車站|位置|感應器)", value, re.I):
                readers.append("designatedStop")
            for number, lang, bound, description, amount, raw, location_only in pending:
                if number != route or lang != instruction_language:
                    continue
                applicable_readers = list(dict.fromkeys(readers + (["designatedStop"] if location_only else [])))
                row = section(
                    lang, source, amount, description, conditions=f"{bound}\n{value}",
                    source_fare_text=raw, tap_again={"readers": applicable_readers, "sourceUrl": source},
                )
                if location_only:
                    row["noticeLocationOnly"] = True
                records.append(row)
            pending = [entry for entry in pending if entry[1] != instruction_language]
    return records


def kmb_notice_sections(data, route, source):
    if not data.startswith(b"%PDF-"):
        return parse_kmb_notice_sections(PublishedTables(data.decode("utf-8-sig")).blocks, route, source)
    records = parse_kmb_notice_sections(kmb_notice_pdf_blocks(data, route), route, source)
    fallback = parse_kmb_notice_sections(kmb_notice_pdf_table_blocks(data), route, source)
    return fallback if len(fallback) > len(records) else records


def merge_kmb_section_fares(regional_rows, notice_rows):
    def label(text):
        text = re.sub(r"^from\s+", "", (text or "").casefold())
        return re.sub(r"[^\w]+", "", text)

    merged = list(regional_rows)
    for row in notice_rows:
        readers = row["tapAgain"]["readers"]
        same_fare = [
            existing for existing in merged
            if existing["language"] == row["language"] and existing["fareCents"] == row["fareCents"]
            and (not readers or (existing.get("tapAgain") or {}).get("readers") == readers)
        ]
        if any(label(existing["description"]) == label(row["description"]) and
               (existing["sourceUrl"] != row["sourceUrl"] or existing["conditions"] == row["conditions"])
               for existing in same_fare):
            continue
        # Validator-location notices supplement matching regional offers without adding a fare row.
        if row.get("noticeLocationOnly") and any(existing in regional_rows for existing in same_fare):
            continue
        merged.append({key: value for key, value in row.items() if key != "noticeLocationOnly"})
    return merged


def fetch_kmb(notice_data=None):
    sections = {}
    sources = []
    bindings = (("zh", "scheme_shortdistance.html"), ("en", "en.scheme_shortdistance.html"))
    for language, filename in bindings:
        url = KMB + filename
        localized, source = kmb_sections(fetch(url).decode("utf-8-sig"), language, url)
        sources.append(source)
        for route, rows in localized.items():
            sections.setdefault(route, []).extend(rows)
    for route, supplement in (notice_data or {}).items():
        if supplement["sectionFares"]:
            sections[route] = merge_kmb_section_fares(sections.get(route, []), supplement["sectionFares"])
        sources.extend(dict(source, route=route) for source in supplement["sources"])

    feeds = {}
    for direction in ("F1", "B1"):
        data = fetch_json(f"{KMB}BBI_route{direction}.js")
        if not isinstance(data, dict) or not data:
            raise ValueError(f"Unexpected KMB {direction} interchange feed")
        feeds[direction] = data
    return sections, feeds, sources


def kmb_route(route, sections, feeds, sources):
    transfers = []
    discount_kinds = {
        "減": "reduction", "兩程合共": "combinedFare",
        "付": "secondLegFare", "回贈": "rebate",
    }
    validity_codes = {"^": 30, "#": 60, "*": 90, "@": 120, "": 150}
    for direction, data in feeds.items():
        group = data.get(route)
        if group is None:
            continue
        destinations = [entry["dest"] for entry in group["bus_arr"] if entry.get("dest")]
        first = leg("kmb", route, " / ".join(destinations), direction)
        for record in group["Records"]:
            raw = record["discount_max"]
            match = MONEY.search(raw)
            kind = "freeSecondLeg" if raw == "免費" else discount_kinds.get(clean(raw.split("$")[0]))
            adult = 0 if kind == "freeSecondLeg" else dollar_cents(match[1]) if match else None
            notes = [fare_remark(record.get(key)) for key in ("detail", "spec_remark_chi", "spec_remark_eng")]
            notes = list(dict.fromkeys(note for note in notes if note))
            transfers.append(interchange(
                "zh", f"{KMB}BBI_route{direction}.js", first,
                leg(route=record["sec_routeno"], direction=record["sec_dest"]),
                location=clean(record.get("xchange")) or None,
                limit=validity_codes.get(record.get("validity")), kind=kind,
                amounts={"adult": adult} if adult is not None else None,
                source_discount=raw, conditions="\n".join(notes) or None,
                max_transfers=minutes(record.get("success_cnt")),
            ))
    route_sections = sections.get(route, [])
    section_urls = {row["sourceUrl"] for row in route_sections}
    route_sources = []
    for source in sources:
        if source.get("route") == route:
            route_sources.append({key: value for key, value in source.items() if key != "route"})
        elif "route" not in source and source["sourceUrl"] in section_urls:
            route_sources.append(source)
    return route, route_sections, transfers, route_sources


def citybus_source_urls(route):
    return (
        f"{CITYBUS}app/newfare/data/{route}.json",
        f"{CITYBUS}concessionApi/public/bbi/api/v1/route/en/{route}",
        f"{CITYBUS}concessionApi/public/bbi/api/v1/route/tc/{route}",
    )


def citybus_section_fares(route, fare_url, fare_data):
    sections = []
    for row in fare_data[route]:
        if str(row["two_way"]).lower() != "true":
            continue
        labels = {language: re.sub(r"\s*[#＃](?:\s*\d+)?\s*$", "", clean(row[f"route_desc_{language}"]))
                  for language in ("en", "zh")}
        readers = ["onboard"]
        # The additional Route 73 validators cover the Cyberport Road to Wah Fu section.
        if route == "73" and any(re.fullmatch(
            r"(?:Cyberport(?: Road)?|數碼港(?:道)?)\s*>\s*"
            r"(?:Wah Fu \(North\)|Wah Sang House|Wah Tai House|華富[（(]北[）)]|華生樓|華泰樓)"
            r"\s*#?\d*", label, re.I
        ) for label in labels.values()):
            readers.append("designatedStop")
        for language, description in labels.items():
            sections.append(section(
                language, fare_url, dollar_cents(row["fare"]), description,
                source_fare_text=row["fare"],
                tap_again={"readers": readers, "sourceUrl": CITYBUS_TAP_AGAIN_INFO},
            ))
    return sections


def citybus_route(route, allow_unavailable=False, fetched=None):
    fare_url, en_url, zh_url = citybus_source_urls(route)
    sources = []

    def read_source(url, language=None):
        try:
            result = fetched[url] if fetched is not None else fetch_json(url, optional=True)
            if isinstance(result, ValueError):
                raise result
            return result
        except (ValueError, subprocess.SubprocessError) as error:
            if not allow_unavailable:
                raise
            print(f"::warning::{str(error).splitlines()[0]}", flush=True)
            sources.append({"language": language, "sourceUrl": url, "status": "unavailable"})
            return None

    fare_data = read_source(fare_url)
    sections = citybus_section_fares(route, fare_url, fare_data) if fare_data is not None else []

    transfers = []
    for language, url in (("en", en_url), ("zh", zh_url)):
        groups = read_source(url, language)
        if groups is None or groups == []:
            continue
        for group in groups.values():
            current = leg(group["firstProvider"], group["route"], group["direction"], group["bound"])
            for row in group["ir"]:
                other = leg(row["secondProvider"], row["route"], row["direction"])
                first, second = (current, other) if str(group["legType"]) == "1" else (other, current)
                code = row["discount"].strip()
                kind = {"FR": "reduction", "FF": "reduction", "TF": "combinedFare",
                        "L1": "rebateFirstLeg", "L2": "freeSecondLeg"}.get(code)
                amounts = row["totalFare"] if code == "TF" else row["discountAmount"]
                amounts = {category: dollar_cents(value) for category, value in (amounts or {}).items()
                           if value not in (None, "")}
                transfers.append(interchange(
                    language, url, first, second, location=clean(row.get("stopName")) or None,
                    limit=minutes(row.get("timeLimit")), kind=kind, amounts=amounts,
                    source_discount=code, conditions=fare_remark(row.get("remark")),
                ))
    terms = [{"language": language, "sourceUrl": f"{CITYBUS}concession/{locale}/route/{route}"}
             for language, locale in (("en", "en"), ("zh", "tc"))]
    return route, sections, transfers, terms + sources


def citybus_documents(routes, allow_unavailable, results=None):
    urls = [url for route in routes for url in citybus_source_urls(route)]
    if results is None:
        results = fetch_citybus_sources(urls)
    elif results.keys() != set(urls):
        raise ValueError("Collected URLs do not match the complete Citybus route plan")
    return {("ctb", route): citybus_route(route, allow_unavailable, results) for route in routes}


def nlb_sections(layout, url):
    """Read complete rows from NLB's triangular adult-fare tables."""
    records = []
    previous_line = None
    stops = []
    day = None
    adult_table = False
    for line in layout.splitlines():
        text = line.strip()
        if text.startswith("Adult Fare"):
            adult_table = True
            day = re.split(r"\s{3,}", text, maxsplit=1)[0].removeprefix("Adult Fare").strip(" -") or None
            stops = []
            previous_line = None
        elif re.match(r"(?:Child|Senior|Concession(?:ary)?) Fare\b", text, re.I):
            adult_table = False
        elif adult_table and text.startswith("$"):
            prefix = re.match(r"(?:\$\s*\d+(?:\.\d+)?\s+)+", text)
            if prefix is None:
                stops = []
                continue
            amounts = MONEY.findall(prefix[0])
            destination = re.split(r"\s{3,}", text[prefix.end():].strip(), maxsplit=1)[0]
            if len(amounts) == 1:
                stops = [previous_line] if previous_line else []
            if not stops or len(stops) != len(amounts) or not re.match(r"[A-Za-z]", destination):
                stops = []
                continue
            for stop, amount in zip(stops, amounts):
                records.append(section(
                    "en", url, dollar_cents(amount),
                    origin=stop, destination=destination, day_description=day,
                    source_fare_text=f"${amount}", kind="publishedStopPairFare",
                ))
            stops.append(destination)
        elif adult_table and re.match(r"[A-Za-z]", text):
            previous_line = re.split(r"\s{3,}", text, maxsplit=1)[0]
    return records


def nlb_notice(notice_id):
    results = []
    for language, locale in (("en", "en"), ("zh", "tc")):
        url = f"{NLB}{locale}/news/{notice_id}"
        html = fetch(url).decode("utf-8-sig")
        article = re.search(r"<article\b.*?</article>", html, re.DOTALL)
        if article is None:
            raise ValueError(f"No article found at {url}")
        doc = PublishedTables(article[0])
        rows = []
        for cells in doc.rows:
            if len(cells) >= 3:
                rows.append([value for _, value in cells])
        if len(rows) < 2:
            raise ValueError(f"No NLB interchange table found at {url}")
        results.append((language, url, rows, "\n".join(doc.paragraphs)))
    return results


NLB_DISCOUNT_LABELS = {
    "adult": r"(?:Adult|成人)",
    "child": r"(?:Child|小童|兒童)",
    "student": r"(?:Student|學生)",
    "senior": r"(?:Senior|長者)",
}


def nlb_discount_amounts(text):
    amounts = {}
    for category, label in NLB_DISCOUNT_LABELS.items():
        match = re.search(label + r"(?:\s*[/／]\s*(?:Student|學生))?\s*" + MONEY.pattern,
                          text, re.I)
        if match:
            amounts[category] = dollar_cents(match[1])
    return amounts


def nlb_tap_again_fare(page, layout, route_url, fare_url):
    fare_section = re.search(r'<section\b(?:(?!</section>)[\s\S])*?aria-label="Fare table"'
                             r'(?:(?!</section>)[\s\S])*</section>', page, re.I)
    page_text = unescape(re.sub(r"<[^>]+>", " ", fare_section[0])) if fare_section else ""
    for raw_text, source in ((page_text, route_url), (layout, fare_url)):
        text = clean(raw_text)
        if not re.search(r"two[- ]way section(?:al)? fares?", text, re.I):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            if re.search(r"\b(?:not|never|no need)\b", sentence, re.I):
                continue
            repeat = r"\b(?:re[- ]?tap|tap\b[^.!?]{0,100}\bagain)\b"
            if not (re.search(rf"\b(?:must|should|required to|please)\s+{repeat}|^\s*{repeat}", sentence, re.I)
                    and re.search(r"\b(?:before|when|after|upon) (?:alighting|getting off)\b", sentence, re.I)):
                continue
            readers = []
            if re.search(r"on[- ]?board (?:reader|validator)|reader on (?:the )?bus", sentence, re.I):
                readers.append("onboard")
            if re.search(r"designated (?:bus )?stop|validator at (?:the )?(?:bus )?stop", sentence, re.I):
                readers.append("designatedStop")
            return section("en", source, None, "Two-way sectional fares", conditions=sentence,
                           tap_again={"readers": readers, "sourceUrl": source})
    return None


def nlb_route(route_id, route, notices):
    number = route["routeNo"]
    route_url = f"{NLB}en/route/{route_id}"
    url = f"{NLB}route/{route_id}/fare-table"
    page = fetch(route_url).decode("utf-8-sig")
    body = fetch(url, optional=True) if f"/route/{route_id}/fare-table" in page else None
    sections = []
    layout = ""
    sources = [{"language": "en", "sourceUrl": route_url}]
    if body is not None:
        layout = subprocess.run(
            ["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"],
            input=body, check=True, capture_output=True,
        ).stdout.decode()
        sections = nlb_sections(layout, url)
        sources.append({"language": None, "sourceUrl": url, "parsedFareRows": len(sections)})
    tap_again = nlb_tap_again_fare(page, layout, route_url, url)
    if tap_again is not None:
        sections.append(tap_again)
    transfers = []
    route_pattern = re.compile(rf"(?<![A-Z0-9]){re.escape(number)}(?![A-Z0-9])", re.I)
    for language, source, rows, conditions in notices:
        for row in rows[1:]:
            first_text, second_text, offer, *extra = row
            has_first = route_pattern.search(first_text)
            has_second = route_pattern.search(second_text)
            if not (has_first or has_second):
                continue
            location = extra[0] if extra else None
            validity = extra[1] if len(extra) > 1 else ""
            limit_match = re.search(r"(\d+)\s*(?:min(?:ute)?s?\b|分鐘)", validity, re.I)
            amounts = nlb_discount_amounts(offer)
            transfers.append(interchange(
                language, source,
                leg("nlb" if has_first else None, number if has_first else None, description=first_text),
                leg("nlb" if has_second else None, number if has_second else None, description=second_text),
                location=location, limit=int(limit_match[1]) if limit_match else None,
                amounts=amounts,
                source_discount=offer, conditions="\n".join(x for x in (conditions, validity) if x),
            ))
    return number, sections, transfers, sources


def interchange_identity(row):
    return (
        row["firstLeg"]["routeNumber"], row["secondLeg"]["routeNumber"],
        row["timeLimitMinutes"], row["discount"]["kind"],
        row["discount"]["amountsCents"].get("adult"),
    )


def localized_reports(operator, rows):
    pairs = {}
    for row in rows:
        discount = row["discount"]
        key = (
            interchange_identity(row),
            tuple((row[leg]["operator"], row[leg]["sourceDirectionCode"])
                  for leg in ("firstLeg", "secondLeg")),
            row["maxTransfers"], tuple(sorted(discount["amountsCents"].items())),
            discount["sourceText"], bool(row["conditions"]), bool(row["location"]),
        )
        languages = pairs.setdefault(key, {})
        localized = {field: row[field] for field in (
            "sourceUrl", "firstLeg", "secondLeg", "location", "conditions",
        )}
        records = languages.setdefault(row["language"], [])
        if localized not in records:
            records.append(localized)

    for key, languages in pairs.items():
        identity, _, max_transfers, amounts, source_text, _, _ = key
        # A shared structure cannot identify translations when several stops or conditions fit.
        translation_groups = (
            [{language: entries[0] for language, entries in languages.items()}]
            if all(len(entries) == 1 for entries in languages.values())
            else [{language: row} for language, entries in languages.items() for row in entries]
        )
        for translations in translation_groups:
            yield identity, {
                "sourceOperator": operator, "maxTransfers": max_transfers,
                "discount": {"kind": identity[3], "amountsCents": dict(amounts),
                             "sourceText": source_text},
                "localizations": translations,
            }


# Route-scoped aliases for termini named differently in the two concessions feeds.
CROSS_HARBOUR_TERMINUS_ALIASES = {
    ("107", "華貴邨"): "華貴",
    ("112", "北角百褔道"): "北角百福道",
    ("116", "鰂魚涌"): "鰂魚涌祐民街",
}


def cross_harbour_directions(report):
    zh = report["localizations"].get("zh")
    if zh is None:
        return None
    location = zh["location"] or ""
    if location != "海底隧道巴士轉乘站" and not re.fullmatch(r"紅隧轉車站\s*\(HH\d+\)", location):
        return None
    directions = []
    for leg in (zh["firstLeg"], zh["secondLeg"]):
        label = re.sub(r"[\s()（）]", "", leg["direction"] or "")
        directions.append(CROSS_HARBOUR_TERMINUS_ALIASES.get((leg["routeNumber"], label), label))
    return tuple(directions) if all(directions) else None


def joint_route(kmb, citybus):
    route_number = kmb[0]
    sections, groups, sources = [], [], []
    hub_groups = {}
    for operator, (_, route_sections, rows, route_sources) in (("kmb", kmb), ("ctb", citybus)):
        sections.extend(dict(row, sourceOperator=operator) for row in route_sections)
        sources.extend(dict(source, sourceOperator=operator) for source in route_sources)
        for identity, report in localized_reports(operator, rows):
            first, second, limit, discount_kind, adult_amount = identity
            directions = cross_harbour_directions(report)
            # The hub groups related offers for display. Each report retains its platform,
            # applicable operators, payment amounts and eligibility conditions.
            hub_key = (identity, directions) if directions and discount_kind and adult_amount is not None else None
            group = hub_groups.get(hub_key) if hub_key else None
            if group is None:
                group = {
                    "firstRouteNumber": first, "secondRouteNumber": second,
                    "timeLimitMinutes": limit, "discountKind": discount_kind,
                    "adultAmountCents": adult_amount,
                    "interchangeHub": "crossHarbourTunnel" if hub_key else None,
                    "reports": [],
                }
                groups.append(group)
                if hub_key:
                    hub_groups[hub_key] = group
            group["reports"].append(report)
    return route_number, sections, groups, sources


def write_document(output, operator, route_id, data, retrieved_at):
    route_number, sections, transfers, sources = data
    path = output / "fares" / operator / f"{route_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    result = {
        "schemaVersion": 1, "retrievedAt": retrieved_at,
        "route": {"operator": operator, "id": route_id, "number": route_number},
        "sectionFares": sections, "interchanges": transfers, "sources": sources,
    }
    if operator == "joint":
        result["route"]["operators"] = ["kmb", "ctb"]
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(result, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    print(path)


def joint_catalogue():
    catalogue = json.loads(gzip.decompress(fetch(HKBUSETA_ROUTES)))
    routes = {row["route"] for row in catalogue["dataSheet"]["routeList"].values()
              if row.get("kmbCtbJoint")}
    if not routes:
        raise ValueError("No joint KMB and Citybus routes found in the HKBusETA catalogue")
    return routes


def nlb_route_with_status(route_id, route, notices, allow_unavailable):
    try:
        return nlb_route(route_id, route, notices)
    except (ValueError, subprocess.SubprocessError) as error:
        if not allow_unavailable:
            raise
        print(f"::warning::NLB {route_id}: {str(error).splitlines()[0]}", flush=True)
        return route["routeNo"], [], [], [{
            "language": None, "sourceUrl": f"{NLB}en/route/{route_id}", "status": "unavailable",
        }]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="root for fares/")
    parser.add_argument("--kmb", nargs="+", default=[], metavar="ROUTE")
    parser.add_argument("--citybus", nargs="+", default=[], metavar="ROUTE")
    parser.add_argument("--joint", nargs="+", default=[], metavar="ROUTE",
                        help="joint KMB and Citybus routes to export as one file")
    parser.add_argument("--nlb", nargs="+", default=[], metavar="ROUTE_ID")
    parser.add_argument("--nlb-notice", nargs="+", default=[], metavar="NEWS_ID",
                        help="operator notices to include for the selected NLB routes")
    parser.add_argument("--kmb-notice-data", type=Path,
                        help="reuse discovered route-specific KMB fare notices")
    parser.add_argument("--all", action="store_true", help="fetch every route in the upstream catalogues")
    parser.add_argument("--citybus-batches", nargs=2, type=Path, metavar=("PLAN", "DIRECTORY"),
                        help="use a complete set of Citybus batch artifacts with --all")
    args = parser.parse_args()
    if not (args.all or args.kmb or args.citybus or args.joint or args.nlb):
        parser.error("select routes or pass --all")
    if any(not re.fullmatch(r"[A-Za-z0-9]+", route) for route in args.kmb + args.citybus + args.joint):
        parser.error("KMB and Citybus route numbers must be alphanumeric")
    if any(not re.fullmatch(r"[0-9]+", item) for item in args.nlb + args.nlb_notice):
        parser.error("NLB route IDs and notice IDs must be numeric")
    if args.nlb_notice and not (args.nlb or args.all):
        parser.error("--nlb-notice requires --nlb or --all")
    if args.citybus_batches and (not args.all or args.citybus or args.joint):
        parser.error("--citybus-batches requires --all and supplies the Citybus and joint routes")

    retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    joint = {route.upper() for route in args.joint}
    citybus_routes = {route.upper() for route in args.citybus}
    citybus_results = None
    if args.citybus_batches:
        from citybus_full_export import load_results

        citybus_routes, joint, citybus_results = load_results(*args.citybus_batches)
    elif args.all:
        joint.update(joint_catalogue())
        citybus_routes.update(item["route"] for item in fetch_json(CITYBUS_ROUTES)["data"])
    with ThreadPoolExecutor(max_workers=6) as pool, ThreadPoolExecutor(max_workers=1) as citybus_pool:
        jobs = {}
        citybus_job = None
        if args.kmb or joint or args.all:
            routes = {route.upper() for route in args.kmb} | joint
            catalogue = fetch_json(KMB_ROUTES)["data"]
            if args.kmb_notice_data:
                notice_data = json.loads(args.kmb_notice_data.read_text(encoding="utf-8"))
            else:
                from kmb_fare_notices import collect_notices

                notice_data = collect_notices(catalogue, None if args.all else routes)
            sections, feeds, sources = fetch_kmb(notice_data)
            if args.all:
                routes.update(item["route"] for item in catalogue)
                routes.update(sections)
                routes.update(route for feed in feeds.values() for route in feed)
            for route in sorted(routes):
                jobs["kmb", route] = pool.submit(kmb_route, route, sections, feeds, sources)
        if args.citybus or joint or args.all:
            citybus_job = citybus_pool.submit(
                citybus_documents, sorted(citybus_routes | joint), args.all, citybus_results
            )
        if args.nlb or args.all:
            catalogue = {str(item["routeId"]): item for item in fetch_json(NLB_ROUTES)["routes"]}
            unknown_ids = set(args.nlb) - catalogue.keys()
            if unknown_ids:
                parser.error(f"unknown NLB route IDs: {', '.join(sorted(unknown_ids))}")
            notices = [row for result in pool.map(nlb_notice, dict.fromkeys(args.nlb_notice)) for row in result]
            for route_id in sorted(catalogue if args.all else set(args.nlb)):
                jobs["nlb", route_id] = pool.submit(
                    nlb_route_with_status, route_id, catalogue[route_id], notices, args.all
                )

        documents = {key: job.result() for key, job in jobs.items()}
        if citybus_job is not None:
            documents.update(citybus_job.result())
    for route in sorted(joint):
        documents["joint", route] = joint_route(
            documents.pop(("kmb", route)), documents.pop(("ctb", route))
        )
    for (operator, route_id), document in documents.items():
        write_document(args.output, operator, route_id, document, retrieved_at)


if __name__ == "__main__":
    main()
