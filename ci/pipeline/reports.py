"""Assemble pytest artifacts and validate cross-platform report integrity."""

from __future__ import annotations

import math
import platform
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter

from .io import write_json

BAD = {"failed", "error"}
STATUSES = BAD | {"passed", "skipped"}


def validate_report(data):
    if not isinstance(data, dict):
        raise ValueError("Report must be an object")
    for key in ("platform", "sha"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ValueError(f"Missing or invalid {key}")
    if data.get("complete") is not True or type(data.get("exit_code")) is not int or data["exit_code"] not in {0, 1}:
        raise ValueError("pytest did not complete normally")
    duration = data.get("duration")
    if type(duration) not in {float, int} or not math.isfinite(duration) or duration < 0:
        raise ValueError("Invalid duration")
    for key in ("problems", "collection_skips"):
        if not isinstance(data.get(key), list) or not all(isinstance(value, str) for value in data[key]):
            raise ValueError(f"Invalid {key}")
    if not isinstance(data.get("tests"), dict) or not data["tests"]:
        raise ValueError("No individual test outcomes in report")
    counts = Counter()
    for name, case in data["tests"].items():
        if not name or not isinstance(case, dict) or case.get("status") not in STATUSES:
            raise ValueError(f"Invalid test outcome: {name}")
        counts[case["status"]] += 1
    counts["skipped"] += len(data["collection_skips"])
    actual = data.get("counts")
    if (not isinstance(actual, dict) or any(key not in STATUSES or type(value) is not int or value < 0
                                          for key, value in actual.items()) or Counter(actual) != counts):
        raise ValueError("Test counts do not match individual outcomes")
    if bool(data["exit_code"]) != bool(counts["failed"] + counts["error"]):
        raise ValueError("pytest exit code does not match test outcomes")


def write_suite_report(output, results, platform_name, sha, suite, started):
    """Merge pytest shards into the raw JUnit, normalized JSON, and failure diagnostics."""
    root = ET.Element("testsuites")
    codes = {code for code, _ in results}
    problems: list[str] = []
    for _, xml in results:
        if not xml.exists():
            problems.append(f"Missing JUnit report: {xml.name}")
            continue
        try:
            root.extend(ET.parse(xml).getroot())
        except (OSError, ET.ParseError) as error:
            problems.append(f"Cannot read JUnit report {xml.name}: {error}")
    ET.ElementTree(root).write(output / "junit.xml", encoding="utf-8", xml_declaration=True)

    if problems or codes - {0, 1, 5}:
        exit_code = 2
    elif 1 in codes:
        exit_code = 1
    else:
        exit_code = 5 if next(root.iter("testcase"), None) is None else 0

    report = {
        "platform": platform_name, "sha": sha, "suite": suite,
        "python": sys.version, "system": platform.platform(),
        "exit_code": exit_code, "duration": round(time.monotonic() - started, 2),
        "complete": exit_code in {0, 1}, "counts": {}, "tests": {},
        "collection_skips": [], "problems": problems,
    }
    counts = Counter()
    failures = ["# Test failure diagnostics", ""]
    for case in root.iter("testcase"):
        name = case.attrib["name"]
        status = next((tag for tag in ("error", "failure", "skipped") if case.find(tag) is not None), "passed")
        status = "failed" if status == "failure" else status
        if status in BAD:
            detail = case.find("failure") if status == "failed" else case.find("error")
            location = case.get("file", case.get("classname", ""))
            line = int(case.get("line", "0")) + 1
            failures.extend([f"## {name}", f"Location: {location}:{line}", "",
                             "```text", detail.text or detail.get("message", ""), "```", ""])
        counts[status] += 1
        classname = case.get("classname", "")
        key = f"{classname}::{name}" if classname else name
        if not name.startswith("test_"):
            if status == "skipped":
                report["collection_skips"].append(key)
                continue
            problems.append(f"Collection problem: {key}")
        if key in report["tests"]:
            problems.append(f"Ambiguous test name: {key}")
        report["tests"][key] = {"status": status, "classname": classname}
    if not counts:
        problems.append("No test outcomes in JUnit report")
    if not report["complete"]:
        problems.append(f"pytest did not complete normally (exit {exit_code})")
    report["counts"] = dict(counts)
    if suite == "native" and set(counts) != {"passed"}:
        problems.append("Native acceptance requires executed cases with zero failures, errors and skips")
    write_json(output / "results.json", report)
    (output / "failures.md").write_text("\n".join(failures), encoding="utf-8")
    return exit_code or int(bool(problems))
