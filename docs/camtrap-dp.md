# Camtrap DP mapping and exporter

[Camtrap DP](https://camtrap-dp.tdwg.org/) 1.0.2 (TDWG, endorsed by GBIF) is the standard exchange
format for camera-trap data. The station does not speak it: the upload contract in
[protocol.md](protocol.md) and the visit JSON ([architecture.md section 5.5](architecture.md#55-visit-json))
stay as they are. `tools/export_camtrap_dp.py` turns the visits a server has stored into a Camtrap DP
package, so the data loads into TRAPPER, GBIF tools, camtrapR and similar software.

## Input

- `--store`: the server store. The exporter reads `<store>/<visit_id>/visit.json` and
  `<store>/<visit_id>/<n>.jpg`, the layout `tools/mock_server.py` writes. A production server with
  another layout needs its own reader; the mapping below still applies.
- `--config`: a JSON file with what the station does not know (see below).
- `--out`: a new or empty directory. The exporter refuses a non-empty one.
- `--created`: package creation time. It defaults to now; fix it to get a byte-identical repeat export.

Run it as `python -I tools/export_camtrap_dp.py --store ... --config ... --out ...`. It needs only the
Python standard library (3.9 or newer).

## Config file

```json
{
  "package": {
    "name": "farm-cats",
    "title": "Farm cats",
    "contributors": [{"title": "Example Farm", "role": "contact"}],
    "licenses": [{"name": "CC0-1.0", "scope": "data"}, {"name": "CC-BY-4.0", "scope": "media"}],
    "project": {"title": "Farm cats", "samplingDesign": "opportunistic", "individualAnimals": true}
  },
  "deployments": [
    {
      "deploymentID": "ps-01-2026-11", "station_id": "ps-01",
      "latitude": 47.5, "longitude": 19.04,
      "deploymentStart": "2026-11-01T00:00:00Z", "deploymentEnd": "2026-11-30T23:59:59Z"
    }
  ],
  "tags": [
    {"mac": "AA:BB:CC:DD:EE:01", "individualID": "cat-tom", "scientificName": "Felis catus",
     "validFrom": "2026-11-01T00:00:00Z", "validTo": null}
  ]
}
```

- `package` is copied into `datapackage.json`. The exporter adds `resources`, `profile`, `created`,
  `spatial`, `temporal` and `taxonomic`, and defaults `project.captureMethod` to
  `["activityDetection"]` and `project.observationLevel` to `["event"]`. The config must give
  `contributors`, `project.title`, `project.samplingDesign`, `project.individualAnimals` and a
  `data` and a `media` license.
- `deployments`: where and when each station stood. Coordinates and dates are not in the visit JSON,
  so the operator supplies them. `station_id` is matched against the visit's `station_id`.
  `latitude`, `longitude`, `deploymentStart` and `deploymentEnd` are required, and times need a zone.
  Optional keys `locationID`, `locationName`, `coordinateUncertainty`, `setupBy`, `cameraModel`,
  `cameraHeight`, `cameraTilt`, `cameraHeading` and `deploymentComments` pass through.
  `coordinateUncertainty` must be an integer of at least 1; `cameraHeight` must be a non-negative
  number; `cameraTilt` must be an integer from -90 to 90; and `cameraHeading` must be an integer
  from 0 to 360.
- `tags`: the tag-to-animal mapping. `mac`, `individualID` and `scientificName` are required (Camtrap DP
  wants a scientific name on an animal observation). `validFrom` and `validTo` are optional; a tag can move to another
  animal ([protocol.md, server-side advice](protocol.md#server-side-advice)).

Deployment windows for one station and tag windows for one MAC are inclusive and must not overlap.
The exporter stops with exit code 2 and a message on an invalid config.

## Mapping

| Camtrap DP | esp32-photostation |
|---|---|
| `deployments.deploymentID` | config `deployments[].deploymentID` |
| `deployments.cameraID` | `station_id` |
| `deployments.latitude`, `longitude`, `deploymentStart`, `deploymentEnd` | config only |
| `media.mediaID` | `<visit_id>-<n>` |
| `media.timestamp` | `photos[].captured_at` |
| `media.captureMethod` | `activityDetection` |
| `media.filePath`, `fileName` | `media/<visit_id>/<n>.jpg`, copied into the package; `filePublic` is `false` |
| `media.fileMediatype` | `image/jpeg` |
| `observations.observationID` | `<visit_id>-obs` |
| `observations.eventID` | `visit_id` |
| `observations.eventStart`, `eventEnd` | `started_at`, `ended_at` |
| `observations.observationLevel` | `event` (`mediaID` stays empty) |
| `observations.observationType` | `animal` when `decision` is `tag` and the tag is mapped; otherwise `unclassified` |
| `observations.individualID`, `scientificName` | the mapped tag |
| `observations.classificationMethod`, `classifiedBy` | `machine`, `esp32-photostation` (mapped tags only) |
| `observations.observationTags` | `tagMac:<mac> \| thresholdDbm:<n> \| marginDb:<n>` when `decision` is `tag` |

All columns of the three Camtrap DP table schemas are written, in schema order, with unused ones empty.
Times are UTC with `Z`, as the station sends them.

Choices worth knowing:

- `unclassified`, not `unknown`: the station cannot tell what triggered the visit, and nobody has
  looked at the photos yet. `unknown` would say a person judged the animal unidentifiable. A tag the
  config does not map also stays `unclassified`; the exporter never guesses an animal.
- `candidates[]` is not exported. Camtrap DP has no field for per-tag RSSI statistics, and
  `observationTags` would be misused as a table. The threshold and margin the decision used are
  exported; tune them from the stored `visit.json` files.

## Records the exporter skips

The exporter never invents a timestamp, a coordinate or an animal. It skips what it cannot export,
prints one `skipped <what>: <reason>` line per record on stderr and exits 0:

| Case | Result |
|---|---|
| `visit.json` missing, unreadable or not matching its directory (the station rebooted mid-visit) | whole visit skipped |
| no usable time (`started_at`, `ended_at` and every `captured_at` are `null`) | whole visit skipped: the deployment cannot be chosen |
| no deployment for the station at the visit's first real time | whole visit skipped |
| `captured_at` is `null`, or the JPEG is not in the store | that photo has no `media` row |
| `started_at` or `ended_at` is `null`, or the end is before the start | no `observations` row; the photos with a real time still get `media` rows |

A `visit.json` that lists a photo twice, or with an `n` outside 1 to 5, is reported per photo; the first
entry for an `n` wins.

A visit whose clock synced in the middle is the typical mixed case: `started_at` is `null`, so it has
media but no observation. If nothing at all matches a deployment, the exporter fails with exit code 2
and writes no package. When at least one visit matches, every configured deployment is included in
`deployments.csv` and contributes to the package's `spatial` and `temporal` metadata, including
deployments with no matching visits. This preserves zero-detection deployments for occupancy analysis.

## Validation

The 1.0.2 table schemas and profile were read from the
[tdwg/camtrap-dp](https://github.com/tdwg/camtrap-dp/tree/1.0.2) repository. A generated package
passed `frictionless validate datapackage.json` (all three resources and their foreign keys) and the
profile's own JSON schema. The tests in `tools/test_export_camtrap_dp.py` check column order,
required fields, references, skip reporting and repeatable output; they do not need the network.
