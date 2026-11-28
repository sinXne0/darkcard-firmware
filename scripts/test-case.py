#!/usr/bin/env python3
"""Host-side checks for DarkCard case, job and report state.

Run with: python3 scripts/test-case.py
All writes go to a throwaway DARKCARD_DATA directory.
"""

import hashlib
import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path

_TMP = tempfile.TemporaryDirectory(prefix="darkcard-case-test-")
os.environ["DARKCARD_DATA"] = _TMP.name

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "darkcard"))

import case  # noqa: E402
import jobs  # noqa: E402
import reports  # noqa: E402

DATA = Path(os.environ["DARKCARD_DATA"])


def check(label, got, expected):
    assert got == expected, f"{label}: expected {expected!r}, got {got!r}"
    print(f"ok  {label}: {got!r}")


def raises(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type as exc:
        return exc
    except Exception as exc:
        raise AssertionError(
            f"expected {exc_type.__name__}, got {type(exc).__name__}: {exc}")
    raise AssertionError(f"expected {exc_type.__name__}, nothing raised")


def wait_for(predicate, seconds=10.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


check("data override", case.DATA, DATA)
check("import creates no cases dir", (DATA / "cases").exists(), False)

initial_scope = {
    "ssid": ["LabNet"],
    "bssid": ["AA:BB:CC"],
    "ip": ["192.168.1.0/24", "10.0.0.5"],
    "mac": ["de:ad:be:ef"],
}
opened = case.start("Demo Case", "tester", initial_scope)
check("start name", opened["name"], "Demo Case")
check("start operator", opened["operator"], "tester")
check("active", case.active(), True)
check("current name", case.current()["name"], "Demo Case")
case_dir = case.path()
check("case dir under data", DATA in case_dir.parents, True)
check("case dir exists", case_dir.is_dir(), True)

# Scope: exact, CIDR, prefix and empty-scope behaviour.
check("scope cidr hit", case.in_scope("ip", "192.168.1.42"), True)
check("scope cidr miss", case.in_scope("ip", "192.168.2.1"), False)
check("scope ip exact", case.in_scope("ip", "10.0.0.5"), True)
check("scope bssid prefix", case.in_scope("bssid", "aa:bb:cc:11:22:33"), True)
check("scope bssid miss", case.in_scope("bssid", "aa:bb:dd:11:22:33"), False)
check("scope mac compact prefix", case.in_scope("mac", "DE:AD:BE:EF:00:01"), True)
check("scope mac miss", case.in_scope("mac", "de:ad:be:ee:00:01"), False)
check("scope ssid exact", case.in_scope("ssid", "LabNet"), True)
check("scope ssid miss", case.in_scope("ssid", "OtherNet"), False)

# add_scope appends once, set_scope replaces everything.
added = case.add_scope("ip", "172.16.0.0/12")
check("add_scope value", added["ip"][-1], "172.16.0.0/12")
check("add_scope match", case.in_scope("ip", "172.20.1.1"), True)
again = case.add_scope("ip", "172.16.0.0/12")
check("add_scope dedupe", again["ip"].count("172.16.0.0/12"), 1)
case.add_scope("ssid", "Guest")
check("add_scope ssid", case.in_scope("ssid", "Guest"), True)

replacement = {"ip": ["10.0.0.0/8"], "ssid": ["NewNet"]}
replaced = case.set_scope(replacement)
check("set_scope ip", replaced["ip"], ["10.0.0.0/8"])
check("set_scope clears others", replaced["bssid"], [])
check("set_scope persisted", case.current()["scope"], replaced)
check("set_scope old ip removed", case.in_scope("ip", "192.168.1.42"), False)
check("set_scope new ip", case.in_scope("ip", "10.1.2.3"), True)
check("set_scope old ssid removed", case.in_scope("ssid", "LabNet"), False)
check("set_scope new ssid", case.in_scope("ssid", "NewNet"), True)
check("empty kind scope allowed", case.in_scope("bssid", "aa:bb:cc:11:22:33"), True)
raises(ValueError, case.add_scope, "bogus", "x")

# Evidence: copy, hash, logs and bundle contents.
case.notes("checked authorization")
source = DATA / "source.txt"
source.write_text("evidence payload\n", encoding="utf-8")
entry = case.record("scan", source, {"tool": "test"})
digest = hashlib.sha256(source.read_bytes()).hexdigest()
check("record sha256", entry["sha256"], digest)
check("record copied", Path(entry["path"]).read_text(encoding="utf-8"),
      "evidence payload\n")
check("manifest evidence", case.manifest()["evidence"][0]["sha256"], digest)
check("evidence jsonl", len(case.path("evidence.jsonl").read_text(
      encoding="utf-8").splitlines()), 1)
check("notes file", "checked authorization" in case.path(
      "notes.txt").read_text(encoding="utf-8"), True)

bundle = case.bundle()
with zipfile.ZipFile(bundle) as archive:
    names = archive.namelist()
    check("bundle zip", bundle.is_file(), True)
    check("bundle manifest", "manifest.json" in names, True)
    check("bundle hash", "manifest.sha256" in names, True)
    check("bundle notes", "notes.txt" in names, True)
    check("bundle evidence", entry["relpath"] in names, True)
manifest_bytes = case.path("manifest.json").read_bytes()
expected_checksum = hashlib.sha256(manifest_bytes).hexdigest()
written = case.path("manifest.sha256").read_text(encoding="utf-8").split()[0]
check("manifest.sha256 content", written, expected_checksum)

# Jobs: real subprocess, captured output, status and case evidence.
job_id = jobs.start(
    "hello", [sys.executable, "-c", "print('hello from job')"],
    timeout=10, evidence_kind="job-output",
)
check("job queued or running", jobs.get(job_id)["status"] in ("queued", "running"),
      True)
check("job done", wait_for(lambda: jobs.get(job_id)["status"] == "done"), True)
check("job output", "hello from job" in jobs.output(job_id), True)
check("job listed", any(item["id"] == job_id for item in jobs.all()), True)
check("job pid", isinstance(jobs.get(job_id)["pid"], int), True)
check("job cancel after done", jobs.cancel(job_id), False)
check("job evidence", wait_for(lambda: any(
      item["kind"] == "job-output" for item in case.manifest()["evidence"])), True)

sleeper = jobs.start("sleeper", [sys.executable, "-c", "import time; time.sleep(30)"],
                     timeout=40)
check("cancel accepted", jobs.cancel(sleeper), True)
check("cancel status", wait_for(
      lambda: jobs.get(sleeper)["status"] == "cancelled"), True)
check("cancel finished", wait_for(
      lambda: jobs.get(sleeper)["returncode"] is not None), True)
jobs.prune()
check("recent job kept after prune", jobs.get(job_id) is not None, True)

# Reports: all three formats, with case/scop/evidence/job content.
built = {fmt: reports.build(fmt) for fmt in ("md", "html", "pdf")}
check("md magic", built["md"].read_bytes()[:2], b"# ")
check("html magic", built["html"].read_bytes()[:15], b"<!doctype html>")
check("pdf magic", built["pdf"].read_bytes()[:4], b"%PDF")
check("reports under case", case.path("reports") in built["md"].parents, True)
md_text = built["md"].read_text(encoding="utf-8")
html_text = built["html"].read_text(encoding="utf-8")
check("md case details", "Demo Case" in md_text and "tester" in md_text, True)
check("md scope", "10.0.0.0/8" in md_text, True)
check("md evidence sha", digest in md_text, True)
check("md job summary", "hello" in md_text, True)
check("html evidence sha", digest in html_text, True)
check("html job summary", "hello" in html_text, True)
custom = reports.build("md", destination=DATA / "custom-report.md")
check("custom destination", custom, DATA / "custom-report.md")
check("custom report exists", custom.is_file(), True)

# Closing the case clears active state and disables case-bound APIs.
closed = case.stop()
check("stop name", closed["name"], "Demo Case")
check("stop timestamp", bool(closed["stopped_at"]), True)
check("inactive", case.active(), False)
check("current cleared", case.current(), None)
check("empty scope allows all", case.in_scope("ip", "8.8.8.8"), True)
raises(RuntimeError, case.path)
raises(RuntimeError, case.bundle)
raises(RuntimeError, reports.build)
raises(RuntimeError, case.add_scope, "ip", "1.2.3.4")
raises(RuntimeError, case.set_scope, {})
check("cancel unknown job", jobs.cancel("does-not-exist"), False)
check("output unknown job", jobs.output("does-not-exist"), "")

print("all case checks passed")
