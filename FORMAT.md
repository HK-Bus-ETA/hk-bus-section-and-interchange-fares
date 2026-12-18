# Route fare data

Generate static JSON that HKBusETA can fetch on demand. Each route gets one file under `fares/<operator>/<route-id>.json`. The operator keys are `kmb`, `ctb`, and `nlb`. KMB and Citybus use the public route number. NLB uses the operator's numeric route ID because each direction or variant can have its own ID.

Run with Python 3.10+ and curl. NLB PDF fare tables also require Poppler's `pdftotext`.

```sh
python3 fetch_route_fares.py --output output \
  --kmb 52X --citybus E21 --nlb 4 117 --nlb-notice 661
```

Use `--all` to enumerate KMB routes from its fare feeds, and Citybus and NLB routes from their public route catalogues. Supply reviewed NLB interchange notice IDs with `--nlb-notice`. The export preserves notice dates and conditions as published. Review their validity before displaying a notice as active.

Pass `--joint 101` for a jointly operated route. The exporter writes one file at `fares/joint/101.json` with `route.operators` listing KMB and Citybus. When publishing into a directory from an earlier export, remove the superseded per-operator 101 files from the published tree.

In a joint file, each interchange entry groups the operator reports for one display row. At the Cross Harbour Tunnel interchange, the exporter matches ordered routes, published destinations, discount kind, adult amount, and time limit. Exact destination wording can differ across feeds, so some corresponding entries may still need a reviewed alias. Each report keeps its own platform, conditions, applicable operators, and passenger-specific amounts. Unambiguous language versions share one report under `localizations`. Use the operator reports when determining eligibility.

## v1 fields

- `route` identifies the file's operator, route ID and public number. `retrievedAt` gives the export timestamp.
- `sectionFares` contains `twoWaySectionFare` entries from KMB and Citybus and `publishedStopPairFare` entries read from adult fare matrices in NLB's PDFs. A published stop pair carries the adult fare, including full fares where the matrix lists them. Display textual section boundaries and any day or tap conditions supplied with the fare.
- An optional `tapAgain` object identifies a published requirement to validate payment again when alighting. Its `readers` array can contain `onboard` for a reader used before getting off and `designatedStop` for a reader used after getting off. Both values indicate alternatives. An empty `readers` array means the requirement is confirmed and the reader location is unspecified. When a notice lists designated reader locations, the optional `locations` array contains their names in the fare language. `sourceUrl` links to the instructions.
- An optional `tellDriver` field on a two-way fare tells riders to give the driver their destination before paying. NLB route pages that explicitly advertise two-way section fares get this instruction when applicable. Use the fare's source link to check the official stop-pair prices.
- `interchanges` lists the ordered legs, published location, time limit, discount and conditions. Amounts use integer HKD cents, keyed by passenger type where published. A null discount kind indicates that the published offer still needs interpretation. Each leg can carry the operator's own direction code or a textual destination. Treat these as operator data when matching an app route or stop.
- Each record has a language and source URL. The same offer can appear once in each available language. Use `sources` for route-level terms and source material. A KMB notice that only lists validators stores their names in `tapAgain.locations`. KMB's interchange feed currently supplies Chinese route and location labels. NLB notices may describe several routes or both directions in the same table, so use the leg descriptions to determine applicability.
- Empty arrays mean the export found no usable records in the selected sources. For NLB, a PDF link can still be available under `sources` when the fare table layout yields no usable rows.

Full exports mark a source with `status: "unavailable"` when an individual route request fails. During publishing, a route with verified prior data keeps that data and gets a `refresh` object containing `status: "stale"`, the attempt time, and the unavailable sources. A failed route catalogue fetch aborts the export.

The daily GitHub Actions export fetches Citybus fares with up to 20 parallel runners and five sequential requests per runner. Each batch starts as soon as a runner is available. Each source is attempted once per export. HTTP 429 stops the export and leaves the previous snapshot live. Empty JSON and HTTP 404 are recorded as source responses. After the Citybus batches finish, the exporter refreshes KMB and NLB and publishes one complete snapshot.

Local Citybus exports fetch one source at a time, with up to ten attempts, exponential backoff, support for `Retry-After` and a 30-minute budget. Other operator fetches allow up to ten attempts.

KMB section fares come from route-specific fare notices. The exporter checks active route directions, downloads each distinct fare notice once, and includes offers with explicit tap-again instructions. Unspecified reader locations leave the `readers` array empty. The scheduled run discovers these notices while the Citybus batches run.
