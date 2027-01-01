#!/usr/bin/env python3
"""Export stored station visits as a Camtrap DP 1.0.2 package (docs/camtrap-dp.md).

Usage: python -I tools/export_camtrap_dp.py --store <dir> --config <file.json> --out <dir>

<dir> is the store of tools/mock_server.py (or any server that keeps the same layout:
<store>/<visit_id>/visit.json and <store>/<visit_id>/<n>.jpg). The config file holds what the
station does not know: package metadata, deployments and the tag-to-animal mapping. The exporter
never invents a timestamp, a coordinate or an animal; a record it cannot export is skipped and
listed in the report on stderr.
"""
import argparse
import csv
import datetime
import json
import math
import os
import re
import shutil
import sys

PROFILE = "https://raw.githubusercontent.com/tdwg/camtrap-dp/1.0.2/camtrap-dp-profile.json"
SCHEMA = "https://raw.githubusercontent.com/tdwg/camtrap-dp/1.0.2/%s-table-schema.json"
GENERATOR = "esp32-photostation"

# Every column of the Camtrap DP 1.0.2 table schemas, in schema order: validators such as
# Frictionless report a missing column, so the exporter writes all of them and leaves unused ones empty.
DEPLOYMENT_FIELDS = [
    "deploymentID", "locationID", "locationName", "latitude", "longitude",
    "coordinateUncertainty", "deploymentStart", "deploymentEnd", "setupBy", "cameraID",
    "cameraModel", "cameraDelay", "cameraHeight", "cameraDepth", "cameraTilt", "cameraHeading",
    "detectionDistance", "timestampIssues", "baitUse", "featureType", "habitat",
    "deploymentGroups", "deploymentTags", "deploymentComments",
]
MEDIA_FIELDS = [
    "mediaID", "deploymentID", "captureMethod", "timestamp", "filePath", "filePublic",
    "fileName", "fileMediatype", "exifData", "favorite", "mediaComments",
]
OBSERVATION_FIELDS = [
    "observationID", "deploymentID", "mediaID", "eventID", "eventStart", "eventEnd",
    "observationLevel", "observationType", "cameraSetupType", "scientificName", "count",
    "lifeStage", "sex", "behavior", "individualID", "individualPositionRadius",
    "individualPositionAngle", "individualSpeed", "bboxX", "bboxY", "bboxWidth", "bboxHeight",
    "classificationMethod", "classifiedBy", "classificationTimestamp",
    "classificationProbability", "observationTags", "observationComments",
]
# Optional deployment columns a config entry may carry through unchanged.
DEPLOYMENT_PASSTHROUGH = [
    "locationID", "locationName", "coordinateUncertainty", "setupBy", "cameraModel",
    "cameraHeight", "cameraTilt", "cameraHeading", "deploymentComments",
]
VISIT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


class ConfigError(Exception):
    def __init__(self, message, report=()):
        super().__init__(message)
        self.report = list(report)  # skipped records collected before the failure


def parse_time(value, what):
    """Parse an ISO-8601 time with an explicit zone and return aware UTC; None for null."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("%s is not a string" % what)
    try:
        # fromisoformat accepts a trailing Z only from Python 3.11; the tools support 3.9.
        t = datetime.datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        raise ValueError("%s is not ISO-8601: %r" % (what, value)) from None
    if t.tzinfo is None:
        raise ValueError("%s has no time zone: %r" % (what, value))
    return t.astimezone(datetime.timezone.utc)


def fmt_time(t):
    """Camtrap DP wants %Y-%m-%dT%H:%M:%S%z; UTC with Z matches what the station sends."""
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _need(cond, msg):
    if not cond:
        raise ConfigError(msg)


def _windows_overlap(start_a, end_a, start_b, end_b):
    """Whether inclusive time windows overlap; None denotes an open endpoint."""
    return (end_a is None or start_b is None or start_b <= end_a) and \
        (end_b is None or start_a is None or start_a <= end_b)


def _finite_number(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def load_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as e:
        raise ConfigError("cannot read config %s: %s" % (path, e)) from None
    _need(isinstance(cfg, dict), "config must be a JSON object")
    return validate_config(cfg)


def validate_config(cfg):
    _need(isinstance(cfg, dict), "config must be a JSON object")
    pkg = cfg.get("package")
    _need(isinstance(pkg, dict), "config.package must be an object")
    _need(isinstance(pkg.get("contributors"), list) and pkg["contributors"],
          "config.package.contributors must be a non-empty list")
    for i, contributor in enumerate(pkg["contributors"]):
        where = "config.package.contributors[%d]" % i
        _need(isinstance(contributor, dict), where + " must be an object")
        _need(isinstance(contributor.get("title"), str) and contributor["title"].strip(),
              where + ".title must be a non-empty string")
    project = pkg.get("project")
    _need(isinstance(project, dict), "config.package.project must be an object")
    _need(isinstance(project.get("title"), str) and project["title"].strip(),
          "config.package.project.title must be a non-empty string")
    _need(project.get("samplingDesign") in (
        "simpleRandom", "systematicRandom", "clusteredRandom", "experimental", "targeted",
        "opportunistic"), "config.package.project.samplingDesign is missing or not a Camtrap DP value")
    _need(isinstance(project.get("individualAnimals"), bool),
          "config.package.project.individualAnimals must be true or false")
    licenses = pkg.get("licenses")
    _need(isinstance(licenses, list), "config.package.licenses must be a list")
    scopes = set()
    for i, license_item in enumerate(licenses):
        where = "config.package.licenses[%d]" % i
        _need(isinstance(license_item, dict), where + " must be an object")
        _need(isinstance(license_item.get("name"), str) and license_item["name"].strip(),
              where + ".name must be a non-empty string")
        scope = license_item.get("scope")
        _need(isinstance(scope, str) and scope in ("data", "media"),
              where + ".scope must be data or media")
        scopes.add(scope)
    _need({"data", "media"} <= scopes, "config.package.licenses needs one license each for scope data and media")

    deployments = cfg.get("deployments")
    _need(isinstance(deployments, list) and deployments, "config.deployments must be a non-empty list")
    seen = set()
    parsed = []
    windows_by_station = {}
    for i, d in enumerate(deployments):
        where = "config.deployments[%d]" % i
        _need(isinstance(d, dict), where + " must be an object")
        for key in ("latitude", "longitude", "deploymentStart", "deploymentEnd"):
            _need(d.get(key) not in (None, ""), "%s.%s is required" % (where, key))
        deployment_id = d.get("deploymentID")
        _need(isinstance(deployment_id, str) and deployment_id.strip(),
              where + ".deploymentID must be a non-empty string")
        station_id = d.get("station_id")
        _need(isinstance(station_id, str) and station_id.strip(),
              where + ".station_id must be a non-empty string")
        _need(deployment_id not in seen, "%s.deploymentID %r is not unique" % (where, deployment_id))
        seen.add(deployment_id)
        for key, lo, hi in (("latitude", -90, 90), ("longitude", -180, 180)):
            v = d[key]
            _need(_finite_number(v) and lo <= v <= hi,
                  "%s.%s must be a number from %d to %d" % (where, key, lo, hi))
        try:
            start = parse_time(d["deploymentStart"], where + ".deploymentStart")
            end = parse_time(d["deploymentEnd"], where + ".deploymentEnd")
        except ValueError as e:
            raise ConfigError(str(e)) from None
        _need(start <= end, where + ": deploymentEnd is before deploymentStart")
        for previous_id, previous_start, previous_end in windows_by_station.get(station_id, []):
            _need(not _windows_overlap(start, end, previous_start, previous_end),
                  "%s overlaps deployment %r for station %r" % (where, previous_id, station_id))
        windows_by_station.setdefault(station_id, []).append((deployment_id, start, end))
        parsed.append((start, end))
        for key, lo, hi in (("cameraTilt", -90, 90), ("cameraHeading", 0, 360)):
            value = d.get(key)
            if value is not None:
                _need(isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi,
                      "%s.%s must be an integer from %d to %d" % (where, key, lo, hi))
        value = d.get("cameraHeight")
        if value is not None:
            _need(_finite_number(value) and value >= 0,
                  where + ".cameraHeight must be a non-negative number")
        value = d.get("coordinateUncertainty")
        if value is not None:
            _need(isinstance(value, int) and not isinstance(value, bool) and value >= 1,
                  where + ".coordinateUncertainty must be an integer of at least 1")
    cfg["_deployment_times"] = parsed

    tags = cfg.get("tags", [])
    _need(isinstance(tags, list), "config.tags must be a list")
    tag_times = []
    windows_by_mac = {}
    for i, t in enumerate(tags):
        where = "config.tags[%d]" % i
        _need(isinstance(t, dict), where + " must be an object")
        _need(isinstance(t.get("mac"), str) and MAC_RE.match(t["mac"]),
              where + ".mac must be an uppercase colon-separated address")
        _need(isinstance(t.get("individualID"), str) and t["individualID"], where + ".individualID is required")
        # Camtrap DP wants a scientific name on an animal observation, so a tag must give one.
        _need(isinstance(t.get("scientificName"), str) and t["scientificName"],
              where + ".scientificName is required")
        try:
            frm = parse_time(t.get("validFrom"), where + ".validFrom")
            to = parse_time(t.get("validTo"), where + ".validTo")
        except ValueError as e:
            raise ConfigError(str(e)) from None
        _need(frm is None or to is None or frm <= to, where + ": validTo is before validFrom")
        for previous_index, previous_from, previous_to in windows_by_mac.get(t["mac"], []):
            _need(not _windows_overlap(frm, to, previous_from, previous_to),
                  "%s overlaps tag mapping %d for MAC %s" % (where, previous_index, t["mac"]))
        windows_by_mac.setdefault(t["mac"], []).append((i, frm, to))
        tag_times.append((frm, to))
    cfg["_tag_times"] = tag_times
    return cfg


def read_visits(store, report):
    """Yield (visit_id, record, directory) for every readable visit in the store, sorted."""
    for name in sorted(os.listdir(store)):
        vdir = os.path.join(store, name)
        if not os.path.isdir(vdir) or not VISIT_ID_RE.match(name):
            continue  # heartbeat.jsonl and other server files
        path = os.path.join(vdir, "visit.json")
        if not os.path.exists(path):
            report.append((name, "no visit.json (photos only; the station may have rebooted mid-visit)"))
            continue
        try:
            with open(path, encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            report.append((name, "visit.json is unreadable"))
            continue
        if not isinstance(rec, dict) or rec.get("visit_id") != name or not isinstance(rec.get("photos"), list):
            report.append((name, "visit.json is malformed or does not match its directory"))
            continue
        yield name, rec, vdir


def match_deployment(cfg, station_id, ref):
    for d, (start, end) in zip(cfg["deployments"], cfg["_deployment_times"]):
        if d["station_id"] == station_id and start <= ref <= end:
            return d
    return None


def match_tag(cfg, mac, ref):
    for t, (frm, to) in zip(cfg.get("tags", []), cfg["_tag_times"]):
        if t["mac"] != mac:
            continue
        if (frm is not None or to is not None) and ref is None:
            continue  # a dated mapping cannot be checked without a time
        if frm is not None and ref < frm or to is not None and ref > to:
            continue
        return t
    return None


def _time_or_none(value, what):
    try:
        return parse_time(value, what)
    except ValueError:
        return None


def build_rows(cfg, store, report):
    media, observations, used = [], [], {}
    for visit_id, rec, vdir in read_visits(store, report):
        started = _time_or_none(rec.get("started_at"), "started_at")
        ended = _time_or_none(rec.get("ended_at"), "ended_at")
        photos = {}
        for i, p in enumerate(rec["photos"]):
            n = p.get("n") if isinstance(p, dict) else None
            if not (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 5):
                report.append(("%s/photos[%d]" % (visit_id, i), "photo skipped: n is not an integer from 1 to 5"))
            elif n in photos:
                report.append(("%s/%d" % (visit_id, n), "photo skipped: n is listed twice"))
            else:
                photos[n] = _time_or_none(p.get("captured_at"), "captured_at")
        # The deployment is looked up by the first real time the visit has; with none, the
        # exporter cannot tell which deployment the visit belongs to and does not guess.
        ref = next((t for t in [started, ended] + list(photos.values()) if t is not None), None)
        station = rec.get("station_id")
        if ref is None:
            report.append((visit_id, "no usable timestamp, so the deployment cannot be chosen"))
            continue
        dep = match_deployment(cfg, station, ref)
        if dep is None:
            report.append((visit_id, "no deployment for station %r at %s" % (station, fmt_time(ref))))
            continue
        dep_id = dep["deploymentID"]
        used[dep_id] = dep

        for n, captured in sorted(photos.items()):
            if captured is None:
                report.append(("%s/%d" % (visit_id, n), "photo skipped: captured_at is null or not a zoned ISO-8601 time"))
                continue
            src = os.path.join(vdir, "%d.jpg" % n)
            if not os.path.exists(src):
                report.append(("%s/%d" % (visit_id, n), "photo skipped: %d.jpg is not in the store" % n))
                continue
            media.append({
                "mediaID": "%s-%d" % (visit_id, n),
                "deploymentID": dep_id,
                "captureMethod": "activityDetection",
                "timestamp": fmt_time(captured),
                "filePath": "media/%s/%d.jpg" % (visit_id, n),
                "filePublic": "false",
                "fileName": "%d.jpg" % n,
                "fileMediatype": "image/jpeg",
                "_src": src,
            })

        if started is None or ended is None or ended < started:
            report.append((visit_id, "observation skipped: started_at or ended_at is missing or inconsistent"))
            continue
        observations.append(observation_row(cfg, rec, visit_id, dep_id, started, ended))
    return media, observations, used


def observation_row(cfg, rec, visit_id, dep_id, started, ended):
    ident = rec.get("identification") if isinstance(rec.get("identification"), dict) else {}
    row = {
        "observationID": visit_id + "-obs",
        "deploymentID": dep_id,
        "eventID": visit_id,
        "eventStart": fmt_time(started),
        "eventEnd": fmt_time(ended),
        "observationLevel": "event",
        "observationType": "unclassified",
    }
    mac = ident.get("tag_mac")
    if ident.get("decision") == "tag" and isinstance(mac, str):
        tags = ["tagMac:%s" % mac]
        for key, name in (("threshold_dbm", "thresholdDbm"), ("margin_db", "marginDb")):
            if isinstance(ident.get(key), int) and not isinstance(ident.get(key), bool):
                tags.append("%s:%d" % (name, ident[key]))
        row["observationTags"] = " | ".join(tags)
        tag = match_tag(cfg, mac, started)
        if tag is not None:
            row.update({
                "observationType": "animal",
                "individualID": tag["individualID"],
                "scientificName": tag["scientificName"],
                "classificationMethod": "machine",
                "classifiedBy": GENERATOR,
            })
        # An unmapped tag stays unclassified: the exporter does not guess an animal.
    return row


def deployment_rows(used):
    rows = []
    for dep_id in sorted(used):
        d = used[dep_id]
        row = {k: d[k] for k in DEPLOYMENT_PASSTHROUGH if d.get(k) is not None}
        row.update({
            "deploymentID": dep_id,
            "latitude": d["latitude"],
            "longitude": d["longitude"],
            "deploymentStart": fmt_time(parse_time(d["deploymentStart"], "deploymentStart")),
            "deploymentEnd": fmt_time(parse_time(d["deploymentEnd"], "deploymentEnd")),
            "cameraID": d["station_id"],  # protocol.md: cameraID is the station id
        })
        rows.append(row)
    return rows


def write_csv(path, fields, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def spatial(deps):
    lats = [d["latitude"] for d in deps]
    lons = [d["longitude"] for d in deps]
    if min(lats) == max(lats) and min(lons) == max(lons):
        return {"type": "Point", "coordinates": [lons[0], lats[0]]}
    w, s, e, n = min(lons), min(lats), max(lons), max(lats)
    return {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


def taxonomic(observations):
    names = sorted({o["scientificName"] for o in observations if o.get("scientificName")})
    return [{"scientificName": n} for n in names]


def build_datapackage(cfg, deps, observations, created):
    pkg = {k: v for k, v in cfg["package"].items()}
    project = dict(pkg["project"])
    project.setdefault("captureMethod", ["activityDetection"])
    project.setdefault("observationLevel", ["event"])
    pkg["project"] = project
    pkg["resources"] = [
        {"name": name, "path": name + ".csv", "profile": "tabular-data-resource", "format": "csv",
         "mediatype": "text/csv", "encoding": "utf-8", "schema": SCHEMA % name}
        for name in ("deployments", "media", "observations")
    ]
    pkg["profile"] = PROFILE
    pkg["created"] = created
    pkg["spatial"] = spatial(deps)
    starts = [parse_time(d["deploymentStart"], "deploymentStart") for d in deps]
    ends = [parse_time(d["deploymentEnd"], "deploymentEnd") for d in deps]
    pkg["temporal"] = {"start": min(starts).date().isoformat(), "end": max(ends).date().isoformat()}
    pkg["taxonomic"] = taxonomic(observations)
    return pkg


def export(store, cfg, out, created=None):
    """Write the package to out and return (counts, report). The report lists skipped records."""
    report = []
    media, observations, used = build_rows(cfg, store, report)
    if not used:
        raise ConfigError("nothing to export: no visit matched a deployment", report)
    if os.path.exists(out) and os.listdir(out):
        raise ConfigError("output directory %s is not empty" % out)
    os.makedirs(out, exist_ok=True)
    configured = {d["deploymentID"]: d for d in cfg["deployments"]}
    deps = deployment_rows(configured)
    for m in media:
        dst = os.path.join(out, m["filePath"])
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(m.pop("_src"), dst)
    write_csv(os.path.join(out, "deployments.csv"), DEPLOYMENT_FIELDS, deps)
    write_csv(os.path.join(out, "media.csv"), MEDIA_FIELDS, media)
    write_csv(os.path.join(out, "observations.csv"), OBSERVATION_FIELDS, observations)
    if created is None:
        created = fmt_time(datetime.datetime.now(datetime.timezone.utc))
    pkg = build_datapackage(cfg, [configured[k] for k in sorted(configured)], observations, created)
    with open(os.path.join(out, "datapackage.json"), "w", encoding="utf-8") as f:
        json.dump(pkg, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return {"deployments": len(deps), "media": len(media), "observations": len(observations)}, report


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--store", required=True, help="server store: <store>/<visit_id>/visit.json")
    ap.add_argument("--config", required=True, help="package metadata, deployments and tag mapping (JSON)")
    ap.add_argument("--out", required=True, help="new or empty output directory")
    ap.add_argument("--created", help="package creation time (ISO-8601 UTC); default now. Fix it for a repeatable export.")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
        created = None
        if args.created:
            created = fmt_time(parse_time(args.created, "--created"))
        if not os.path.isdir(args.store):
            raise ConfigError("store %s is not a directory" % args.store)
        counts, report = export(args.store, cfg, args.out, created)
    except (ConfigError, ValueError, OSError) as e:
        for what, why in getattr(e, "report", ()):
            print("skipped %s: %s" % (what, why), file=sys.stderr)
        print("error: %s" % e, file=sys.stderr)
        return 2
    for what, why in report:
        print("skipped %s: %s" % (what, why), file=sys.stderr)
    print("exported %(deployments)d deployments, %(media)d media, %(observations)d observations" % counts,
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
