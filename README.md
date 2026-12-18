# Hong Kong Bus Section Fares and Interchange Discounts

Daily updates for KMB, Citybus and New Lantao Bus section fares and interchange discounts in Hong Kong.

## Data

The [data branch](../../tree/data) is published at [bussifares.hkbuseta.com](https://bussifares.hkbuseta.com). Each route has one JSON file.

- KMB: `/fares/kmb/<route-number>.json`
- Citybus: `/fares/ctb/<route-number>.json`
- Joint KMB and Citybus: `/fares/joint/<route-number>.json`
- New Lantao Bus: `/fares/nlb/<route-id>.json`

GitHub Actions refreshes the data daily at **04:00 Hong Kong time (20:00 UTC the previous day)**.

## Source and format

Fare data comes from [KMB](https://www.kmb.hk/), [Citybus](https://www.citybus.com.hk/), and [New Lantao Bus](https://www.nlb.com.hk/). The HKBusETA route catalogue identifies jointly operated services. NLB interchange notices are maintained in [nlb-notices.txt](nlb-notices.txt).

See [the JSON format and local export instructions](FORMAT.md).

## License

The code is licensed under the [GNU General Public License v3.0](LICENSE). The route files retain links to the original operator sources.
