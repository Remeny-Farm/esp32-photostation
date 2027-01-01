import csv
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import export_camtrap_dp as ex  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 20
MAC1 = "AA:BB:CC:DD:EE:01"
MAC2 = "AA:BB:CC:DD:EE:02"
CREATED = "2026-12-01T00:00:00Z"

# Required fields of the Camtrap DP 1.0.2 table schemas; the column list itself comes from the exporter.
REQUIRED = {
    "deployments": ["deploymentID", "latitude", "longitude", "deploymentStart", "deploymentEnd"],
    "media": ["mediaID", "deploymentID", "timestamp", "filePath", "filePublic", "fileMediatype"],
    "observations": ["observationID", "deploymentID", "eventStart", "eventEnd",
                     "observationLevel", "observationType"],
}
COLUMNS = {"deployments": ex.DEPLOYMENT_FIELDS, "media": ex.MEDIA_FIELDS,
           "observations": ex.OBSERVATION_FIELDS}
OBS_TYPES = {"animal", "human", "vehicle", "blank", "unknown", "unclassified"}


def config(**over):
    cfg = {
        "package": {
            "name": "ps-test",
            "contributors": [{"title": "Example Farm", "role": "contact"}],
            "licenses": [{"name": "CC0-1.0", "scope": "data"},
                         {"name": "CC-BY-4.0", "scope": "media"}],
            "project": {"title": "Farm cats", "samplingDesign": "opportunistic",
                        "individualAnimals": True},
        },
        "deployments": [{
            "deploymentID": "ps-01-2026-11", "station_id": "ps-01",
            "latitude": 47.5, "longitude": 19.04,
            "deploymentStart": "2026-11-01T00:00:00Z", "deploymentEnd": "2026-11-30T23:59:59Z",
        }],
        "tags": [{"mac": MAC1, "individualID": "cat-tom", "scientificName": "Felis catus"}],
    }
    cfg.update(over)
    return ex.validate_config(cfg)


def visit(vid, started="2026-11-03T10:15:00Z", ended="2026-11-03T10:16:10Z", photos=None,
          decision="tag", mac=MAC1, station="ps-01"):
    if photos is None:
        photos = [{"n": 1, "captured_at": "2026-11-03T10:15:02Z", "bytes": 20, "width": 1600,
                   "height": 1200}]
    return {
        "station_id": station, "visit_id": vid, "started_at": started, "ended_at": ended,
        "time_synced": started is not None, "photos": photos, "firmware": "0.3.0",
        "identification": {"decision": decision, "tag_mac": mac if decision == "tag" else None,
                           "tag_name": None,
                           "candidates": [{"mac": MAC1, "median": -48, "count": 12, "min": -54,
                                           "max": -45}],
                           "threshold_dbm": -60, "margin_db": 8},
    }


def read_csv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


class ExportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.store = os.path.join(self.root, "store")
        os.makedirs(self.store)
        self.n_out = 0

    def tearDown(self):
        self._tmp.cleanup()

    def add(self, rec, jpgs=(1,)):
        d = os.path.join(self.store, rec["visit_id"])
        os.makedirs(d)
        with open(os.path.join(d, "visit.json"), "w") as f:
            json.dump(rec, f)
        for n in jpgs:
            with open(os.path.join(d, "%d.jpg" % n), "wb") as f:
                f.write(JPEG)

    def run_export(self, cfg=None):
        self.n_out += 1
        out = os.path.join(self.root, "out%d" % self.n_out)
        counts, report = ex.export(self.store, cfg or config(), out, created=CREATED)
        return out, counts, report

    def test_known_tag_becomes_animal_with_references_and_spec_fields(self):
        self.add(visit("ps-01-20261103T101500Z-0042"))
        out, counts, report = self.run_export()
        self.assertEqual(report, [])
        self.assertEqual(counts, {"deployments": 1, "media": 1, "observations": 1})
        tables = {n: read_csv(os.path.join(out, n + ".csv")) for n in COLUMNS}
        for name, rows in tables.items():
            for row in rows:
                self.assertEqual(list(row), COLUMNS[name])
                for key in REQUIRED[name]:
                    self.assertTrue(row[key], "%s.%s is empty" % (name, key))
        dep = tables["deployments"][0]
        self.assertEqual(dep["cameraID"], "ps-01")
        media = tables["media"][0]
        self.assertEqual(media["deploymentID"], dep["deploymentID"])
        self.assertEqual(media["mediaID"], "ps-01-20261103T101500Z-0042-1")
        self.assertEqual(media["timestamp"], "2026-11-03T10:15:02Z")
        self.assertEqual(media["filePublic"], "false")
        self.assertTrue(os.path.exists(os.path.join(out, media["filePath"])))
        obs = tables["observations"][0]
        self.assertEqual(obs["deploymentID"], dep["deploymentID"])
        self.assertIn(obs["observationType"], OBS_TYPES)
        self.assertEqual(obs["observationType"], "animal")
        self.assertEqual(obs["individualID"], "cat-tom")
        self.assertEqual(obs["scientificName"], "Felis catus")
        self.assertEqual(obs["classificationMethod"], "machine")
        self.assertEqual(obs["eventStart"], "2026-11-03T10:15:00Z")
        self.assertEqual(obs["observationTags"],
                         "tagMac:%s | thresholdDbm:-60 | marginDb:8" % MAC1)

    def test_datapackage_required_properties(self):
        self.add(visit("ps-01-20261103T101500Z-0042"))
        out, _, _ = self.run_export()
        with open(os.path.join(out, "datapackage.json"), encoding="utf-8") as f:
            pkg = json.load(f)
        for key in ("resources", "profile", "created", "contributors", "project", "spatial",
                    "temporal", "taxonomic"):
            self.assertIn(key, pkg)
        self.assertIn("1.0.2", pkg["profile"])
        self.assertEqual([r["name"] for r in pkg["resources"]],
                         ["deployments", "media", "observations"])
        self.assertEqual(pkg["project"]["captureMethod"], ["activityDetection"])
        self.assertEqual(pkg["project"]["observationLevel"], ["event"])
        self.assertEqual(pkg["spatial"], {"type": "Point", "coordinates": [19.04, 47.5]})
        self.assertEqual(pkg["temporal"], {"start": "2026-11-01", "end": "2026-11-30"})
        self.assertEqual(pkg["taxonomic"], [{"scientificName": "Felis catus"}])

    def test_all_configured_deployments_are_exported(self):
        cfg = config()
        cfg["deployments"].append({
            "deploymentID": "ps-02-2026-12", "station_id": "ps-02",
            "latitude": 48.5, "longitude": 20.0,
            "deploymentStart": "2026-12-01T00:00:00Z", "deploymentEnd": "2026-12-31T23:59:59Z",
        })
        ex.validate_config(cfg)
        self.add(visit("ps-01-20261103T101500Z-0042"))

        out, counts, _ = self.run_export(cfg)

        self.assertEqual(counts["deployments"], 2)
        self.assertEqual(
            [row["deploymentID"] for row in read_csv(os.path.join(out, "deployments.csv"))],
            ["ps-01-2026-11", "ps-02-2026-12"],
        )
        with open(os.path.join(out, "datapackage.json"), encoding="utf-8") as f:
            pkg = json.load(f)
        self.assertEqual(pkg["spatial"]["type"], "Polygon")
        self.assertEqual(pkg["temporal"], {"start": "2026-11-01", "end": "2026-12-31"})

    def test_unknown_decision_and_unmapped_tag_stay_unclassified(self):
        self.add(visit("ps-01-20261103T101500Z-0001", decision="unknown"))
        self.add(visit("ps-01-20261103T111500Z-0002", mac=MAC2,
                       started="2026-11-03T11:15:00Z", ended="2026-11-03T11:16:00Z",
                       photos=[]), jpgs=())
        out, _, _ = self.run_export()
        rows = {r["eventID"]: r for r in read_csv(os.path.join(out, "observations.csv"))}
        a = rows["ps-01-20261103T101500Z-0001"]
        self.assertEqual((a["observationType"], a["individualID"]), ("unclassified", ""))
        self.assertEqual(a["observationTags"], "")
        b = rows["ps-01-20261103T111500Z-0002"]
        self.assertEqual(b["observationType"], "unclassified")
        self.assertEqual(b["individualID"], "")
        self.assertIn(MAC2, b["observationTags"])

    def test_tag_validity_window(self):
        cfg = config(tags=[
            {"mac": MAC1, "individualID": "cat-old", "scientificName": "Felis catus",
             "validTo": "2026-11-01T23:59:59Z"},
            {"mac": MAC1, "individualID": "cat-new", "scientificName": "Felis catus", "validFrom": "2026-11-02T00:00:00Z"},
        ])
        self.add(visit("ps-01-20261103T101500Z-0042"))
        out, _, _ = self.run_export(cfg)
        obs = read_csv(os.path.join(out, "observations.csv"))[0]
        self.assertEqual(obs["individualID"], "cat-new")

    def test_overlapping_deployment_windows_are_rejected_at_inclusive_boundary(self):
        cfg = config()
        cfg["deployments"].append({
            "deploymentID": "ps-01-2026-12", "station_id": "ps-01",
            "latitude": 47.5, "longitude": 19.04,
            "deploymentStart": "2026-11-30T23:59:59Z", "deploymentEnd": "2026-12-31T23:59:59Z",
        })

        with self.assertRaises(ex.ConfigError):
            ex.validate_config(cfg)

    def test_deployment_pass_through_accepts_schema_boundaries(self):
        cfg = config()
        cfg["deployments"][0].update({
            "coordinateUncertainty": 1,
            "cameraHeight": 0,
            "cameraTilt": -90,
            "cameraHeading": 360,
        })

        ex.validate_config(cfg)

    def test_overlapping_tag_windows_are_rejected_including_open_ended_windows(self):
        cfg = config()
        cfg["tags"] = [
            {"mac": MAC1, "individualID": "cat-old", "scientificName": "Felis catus",
             "validTo": "2026-11-02T00:00:00Z"},
            {"mac": MAC1, "individualID": "cat-new", "scientificName": "Felis catus",
             "validFrom": "2026-11-02T00:00:00Z"},
        ]

        with self.assertRaises(ex.ConfigError):
            ex.validate_config(cfg)

        cfg["tags"] = [
            {"mac": MAC1, "individualID": "cat-open", "scientificName": "Felis catus"},
            {"mac": MAC1, "individualID": "cat-later", "scientificName": "Felis catus",
             "validFrom": "2026-11-02T00:00:00Z"},
        ]
        with self.assertRaises(ex.ConfigError):
            ex.validate_config(cfg)

    def test_missing_deployment_is_skipped_and_reported(self):
        self.add(visit("ps-01-20261203T101500Z-0001", started="2026-12-03T10:15:00Z",
                       ended="2026-12-03T10:16:00Z",
                       photos=[{"n": 1, "captured_at": "2026-12-03T10:15:02Z"}]))
        self.add(visit("ps-02-20261103T101500Z-0001", station="ps-02"))
        self.add(visit("ps-01-20261103T101500Z-0042"))
        out, counts, report = self.run_export()
        self.assertEqual(counts["observations"], 1)
        skipped = dict(report)
        self.assertIn("no deployment", skipped["ps-01-20261203T101500Z-0001"])
        self.assertIn("no deployment", skipped["ps-02-20261103T101500Z-0001"])

    def test_null_timestamps_are_skipped_not_invented(self):
        # Mixed: the clock synced mid-visit, so started_at and photo 1 are null.
        mixed = visit("ps-01-B3-0007", started=None, photos=[
            {"n": 1, "captured_at": None}, {"n": 2, "captured_at": "2026-11-03T10:15:09Z"}])
        self.add(mixed, jpgs=(1, 2))
        # Fully unsynced: nothing to match a deployment on.
        self.add(visit("ps-01-B3-0008", started=None, ended=None,
                       photos=[{"n": 1, "captured_at": None}]))
        out, counts, report = self.run_export()
        self.assertEqual(counts["media"], 1)
        self.assertEqual(counts["observations"], 0)
        self.assertEqual([m["mediaID"] for m in read_csv(os.path.join(out, "media.csv"))],
                         ["ps-01-B3-0007-2"])
        reasons = dict(report)
        self.assertIn("captured_at is null", reasons["ps-01-B3-0007/1"])
        self.assertIn("observation skipped", reasons["ps-01-B3-0007"])
        self.assertIn("no usable timestamp", reasons["ps-01-B3-0008"])

    def test_missing_photo_file_and_missing_visit_json(self):
        self.add(visit("ps-01-20261103T101500Z-0042"), jpgs=())
        os.makedirs(os.path.join(self.store, "ps-01-20261103T121500Z-0043"))
        with open(os.path.join(self.store, "heartbeat.jsonl"), "w") as f:
            f.write("{}\n")
        out, counts, report = self.run_export()
        self.assertEqual(counts["media"], 0)
        reasons = dict(report)
        self.assertIn("not in the store", reasons["ps-01-20261103T101500Z-0042/1"])
        self.assertIn("no visit.json", reasons["ps-01-20261103T121500Z-0043"])

    def test_csv_escaping(self):
        cfg = config()
        cfg["deployments"][0]["locationName"] = 'North "fence", east\nside'
        self.add(visit("ps-01-20261103T101500Z-0042"))
        out, _, _ = self.run_export(cfg)
        row = read_csv(os.path.join(out, "deployments.csv"))[0]
        self.assertEqual(row["locationName"], 'North "fence", east\nside')
        with open(os.path.join(out, "deployments.csv"), encoding="utf-8") as f:
            self.assertIn('"North ""fence"", east\nside"', f.read())

    def test_repeat_export_is_identical(self):
        self.add(visit("ps-01-20261103T101500Z-0042"))
        self.add(visit("ps-01-20261103T111500Z-0043", started="2026-11-03T11:15:00Z",
                       ended="2026-11-03T11:16:00Z",
                       photos=[{"n": 1, "captured_at": "2026-11-03T11:15:02Z"}]))
        a, _, _ = self.run_export()
        b, _, _ = self.run_export()
        for name in ("datapackage.json", "deployments.csv", "media.csv", "observations.csv"):
            with open(os.path.join(a, name), "rb") as fa, open(os.path.join(b, name), "rb") as fb:
                self.assertEqual(fa.read(), fb.read(), name)

    def test_odd_photo_entries_are_reported_not_fatal(self):
        rec = visit("ps-01-20261103T101500Z-0042", photos=[
            {"n": 1, "captured_at": None}, {"n": 1, "captured_at": "2026-11-03T10:15:02Z"},
            {"n": 6, "captured_at": "2026-11-03T10:15:03Z"}, "junk",
            {"n": 2, "captured_at": "2026-11-03T10:15:09+00:00"}])
        self.add(rec, jpgs=(1, 2))
        out, counts, report = self.run_export()
        self.assertEqual(counts["media"], 1)  # photo 1: first entry has a null time and wins
        reasons = dict(report)
        self.assertTrue(any("listed twice" in why for what, why in report
                            if what == "ps-01-20261103T101500Z-0042/1"))
        self.assertIn("1 to 5", reasons["ps-01-20261103T101500Z-0042/photos[2]"])
        self.assertIn("1 to 5", reasons["ps-01-20261103T101500Z-0042/photos[3]"])

    def test_nothing_matching_lists_the_skips(self):
        self.add(visit("ps-01-B3-0008", started=None, ended=None,
                       photos=[{"n": 1, "captured_at": None}]))
        cfg_path = os.path.join(self.root, "cfg.json")
        with open(cfg_path, "w") as f:
            json.dump({k: v for k, v in config().items() if not k.startswith("_")}, f)
        err = io.StringIO()
        with redirect_stderr(err):
            code = ex.main(["--store", self.store, "--config", cfg_path,
                            "--out", os.path.join(self.root, "none")])
        self.assertEqual(code, 2)
        self.assertIn("skipped ps-01-B3-0008", err.getvalue())
        self.assertIn("nothing to export", err.getvalue())

    def test_output_directory_must_be_empty(self):
        self.add(visit("ps-01-20261103T101500Z-0042"))
        out, _, _ = self.run_export()
        with self.assertRaises(ex.ConfigError):
            ex.export(self.store, config(), out, created=CREATED)

    def test_config_errors(self):
        bad = config()
        for mutate in (
            lambda c: c["package"].pop("contributors"),
            lambda c: c["package"]["licenses"].pop(),
            lambda c: c["package"].update(licenses=5),
            lambda c: c["package"]["licenses"][0].update(scope=[]),
            lambda c: c["package"].update(contributors=[5]),
            lambda c: c["deployments"][0].pop("latitude"),
            lambda c: c["deployments"][0].update(latitude=91),
            lambda c: c["deployments"][0].update(deploymentID=[]),
            lambda c: c["deployments"][0].update(cameraTilt=91),
            lambda c: c["deployments"][0].update(cameraHeading=True),
            lambda c: c["deployments"][0].update(cameraHeight=-1),
            lambda c: c["deployments"][0].update(coordinateUncertainty=0),
            lambda c: c["deployments"][0].update(deploymentStart="2026-11-01T00:00:00"),
            lambda c: c["deployments"][0].update(deploymentEnd="2026-10-01T00:00:00Z"),
            lambda c: c["deployments"].append(dict(c["deployments"][0])),
            lambda c: c["tags"][0].update(mac="aa:bb"),
            lambda c: c["tags"][0].pop("scientificName"),
            lambda c: c["tags"][0].update(validFrom="2026-11-02T00:00:00Z", validTo="2026-11-01T00:00:00Z"),
            lambda c: c["package"].update(licenses=None),
        ):
            cfg = json.loads(json.dumps({k: v for k, v in bad.items() if not k.startswith("_")}))
            mutate(cfg)
            with self.assertRaises(ex.ConfigError):
                ex.validate_config(cfg)

    def test_cli_returns_exit_two_for_wrong_config_types_without_traceback(self):
        cfg = config()
        cfg["package"]["licenses"] = 5
        cfg_path = os.path.join(self.root, "bad-cfg.json")
        with open(cfg_path, "w") as f:
            json.dump({k: v for k, v in cfg.items() if not k.startswith("_")}, f)
        err = io.StringIO()

        with redirect_stderr(err):
            code = ex.main(["--store", self.store, "--config", cfg_path,
                            "--out", os.path.join(self.root, "bad")])

        self.assertEqual(code, 2)
        self.assertIn("config.package.licenses must be a list", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_cli_reports_skips_and_exit_code(self):
        self.add(visit("ps-01-20261103T101500Z-0042"))
        self.add(visit("ps-01-B3-0008", started=None, ended=None,
                       photos=[{"n": 1, "captured_at": None}]))
        cfg_path = os.path.join(self.root, "cfg.json")
        with open(cfg_path, "w") as f:
            json.dump({k: v for k, v in config().items() if not k.startswith("_")}, f)
        out = os.path.join(self.root, "cli-out")
        err = io.StringIO()
        with redirect_stderr(err):
            code = ex.main(["--store", self.store, "--config", cfg_path, "--out", out,
                            "--created", CREATED])
        self.assertEqual(code, 0)
        self.assertIn("skipped ps-01-B3-0008", err.getvalue())
        self.assertIn("exported 1 deployments, 1 media, 1 observations", err.getvalue())
        with redirect_stderr(io.StringIO()):
            self.assertEqual(ex.main(["--store", self.store, "--config", cfg_path, "--out", out]), 2)


if __name__ == "__main__":
    unittest.main()
