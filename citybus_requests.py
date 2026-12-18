"""Fetch Citybus JSON serially while scheduling retries between other requests."""

from datetime import timezone
from email.utils import parsedate_to_datetime
import heapq
import json
import subprocess
from time import monotonic, sleep, time

MAX_ATTEMPTS = 10
BATCH_TIME_LIMIT = 30 * 60
RETRYABLE_STATUS = {"408", "429", "500", "502", "503", "504"}
CONNECTION_FAILURES = {7, 28, 35, 52, 55, 56}


def retry_after(value):
    if value.isdigit():
        return int(value)
    if not value:
        return 0
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp() - time())
    except (ValueError, TypeError, OverflowError):
        return 0


def request_json(url, timeout):
    response = subprocess.run(
        ["curl", "--silent", "--show-error", "--location", "--max-time", str(timeout),
         "--write-out", "\n%{http_code}\n%header{retry-after}", url],
        capture_output=True,
    )
    if response.returncode:
        detail = response.stderr.decode(errors="replace").strip()
        return (None, ValueError(f"{url}: {detail}"), True, 0, False,
                response.returncode in CONNECTION_FAILURES)

    body, status, header = response.stdout.rsplit(b"\n", 2)
    code = status.decode()
    if code == "404":
        return None, None, False, 0, False, False
    if code == "200":
        try:
            return json.loads(body.decode("utf-8-sig")), None, False, 0, False, False
        except (ValueError, UnicodeError) as error:
            return None, ValueError(f"{url}: {error}"), True, 0, False, False
    return (None, ValueError(f"{url} returned HTTP {code}"), code in RETRYABLE_STATUS,
            retry_after(header.decode().strip()), code == "429", False)


def fetch_citybus_sources(urls):
    started_at = monotonic()
    deadline = started_at + BATCH_TIME_LIMIT
    pending = [(started_at, position, url, 1) for position, url in enumerate(urls)]
    heapq.heapify(pending)
    results = {}
    attempts = 0
    host_ready_at = started_at
    consecutive_connection_failures = 0
    while pending:
        ready_at, position, url, attempt = pending[0]
        next_request = max(ready_at, host_ready_at)
        remaining = deadline - monotonic()
        if remaining < 1 or next_request >= deadline:
            break
        heapq.heappop(pending)
        sleep(max(0, next_request - monotonic()))
        value, error, retryable, retry_delay, rate_limited, connection_failed = request_json(
            url, min(45, max(1, int(deadline - monotonic())))
        )
        attempts += 1
        now = monotonic()
        ready_at = now + max(2 ** (attempt - 1), retry_delay)
        consecutive_connection_failures = consecutive_connection_failures + 1 if connection_failed else 0
        if consecutive_connection_failures >= 3:
            cooldown = min(120, 10 * 2 ** min(consecutive_connection_failures - 3, 4))
            host_ready_at = now + cooldown
            print(f"Citybus: {consecutive_connection_failures} consecutive connection failures; "
                  f"pausing requests for {cooldown}s", flush=True)
        elif rate_limited:
            host_ready_at = ready_at
        if retryable and attempt < MAX_ATTEMPTS:
            heapq.heappush(pending, (ready_at, position, url, attempt + 1))
        else:
            results[url] = error if error is not None else value
        if attempts % 50 == 0:
            print(f"Citybus: {len(results)}/{len(urls)} sources resolved after {attempts} requests",
                  flush=True)

    if pending:
        print(f"::warning::Citybus fetch budget reached with {len(pending)} sources unresolved",
              flush=True)
        for _, _, url, _ in pending:
            results[url] = ValueError(f"{url}: Citybus fetch budget reached")
    return results
