"""Audit the supplied CSV inventory or acquire its integrity-pinned npm archives."""

import argparse
import base64
import csv
import hashlib
import io
import json
import tarfile
from collections import Counter
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen
from zipfile import ZipFile


def inspect(archive):
    with ZipFile(archive) as source:
        tables = {name: list(csv.DictReader(io.TextIOWrapper(source.open(name), encoding="utf-8-sig")))
                  for name in source.namelist()}
    runs = tables["manifest_all_runs.csv"]
    real = tables["manifest_real_runs_only.csv"]
    groups = tables["groups_all.csv"]
    real_groups = tables["groups_real_only.csv"]
    candidates = tables["candidates_new_libraries.csv"]
    assert len({row["record_id"] for row in runs}) == len(runs)
    assert real == [row for row in runs if row["source_kind"] == "third_party_real"]
    assert real_groups == [row for row in groups if row["source_kind"] == "third_party_real"]
    assert Counter((row["cohort"], row["group_id"]) for row in runs) == Counter({
        (row["cohort"], row["group_id"]): int(row["runs"]) for row in groups
    })
    report = {
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "counts": {name: len(rows) for name, rows in tables.items()},
        "historical_missing_content_hash_by_cohort": dict(Counter(
            row["cohort"] for row in runs if not row["content_sha256"].strip())),
        "historical_real_provenance": sorted({row["provenance"] for row in real}),
        "candidate_roles": dict(Counter(row["role"] for row in candidates)),
        "candidate_missing_license": [row["package"] for row in candidates if not row["license"].strip()],
        "candidate_missing_integrity": [row["package"] for row in candidates if not row["integrity"].strip()],
        "pangram_candidates": [row["package"] for row in candidates if row["fjord_pangram"] == "1"],
        "candidate_status": {row["package"]: "unverified" for row in candidates},
    }
    return report, candidates


def acquire(row, directory):
    package, version = row["package"], row["version"]
    prefix = "sha512-"
    expected = row["integrity"]
    if not expected.startswith(prefix):
        return {"status": "acquisition failure", "reason": "No SHA-512 integrity pin"}
    stem = hashlib.sha256(f"{package}@{version}".encode()).hexdigest()[:20]
    target = directory / (stem + ".tgz")
    if target.exists():
        content = target.read_bytes()
    else:
        url = f"https://registry.npmjs.org/{quote(package, safe='@/')}/-/{quote(package.rsplit('/', 1)[-1])}-{quote(version)}.tgz"
        with urlopen(url, timeout=12) as response:
            content = response.read(100_000_001)
    actual = prefix + base64.b64encode(hashlib.sha512(content).digest()).decode()
    if len(content) > 100_000_000 or actual != expected:
        raise ValueError("Archive exceeds size limit or does not match integrity pin")
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
        metadata = json.load(archive.extractfile("package/package.json"))
        hashes = {}
        for member in archive:
            if member.isfile() and member.name.lower().endswith((".js", ".mjs", ".cjs", ".ts")):
                with archive.extractfile(member) as source:
                    hashes[member.name] = hashlib.file_digest(source, "sha256").hexdigest()
    if (metadata.get("name"), metadata.get("version")) != (package, version):
        raise ValueError("Package identity differs from the CSV pin")
    if not target.exists():
        target.write_bytes(content)
    return {"status": "acquired; source and runtime review required", "archive": target.name,
            "archive_sha256": hashlib.sha256(content).hexdigest(), "source_sha256": hashes,
            "repository": metadata.get("repository"), "license": metadata.get("license"),
            "dependencies": metadata.get("dependencies", {}), "integrity": actual}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--acquire", action="store_true")
    args = parser.parse_args()
    report, candidates = inspect(args.archive)
    if args.acquire:
        directory = args.output.parent / "npm_archives"
        directory.mkdir(parents=True, exist_ok=True)
        report["acquisition"] = {}
        for row in candidates:
            try:
                result = acquire(row, directory)
            except (OSError, ValueError, KeyError, tarfile.TarError) as error:
                result = {"status": "acquisition failure", "reason": str(error)}
            report["acquisition"][row["package"]] = result
            if isinstance(result.get("reason"), str) and "10013" in result["reason"]:
                report["network_stop"] = "Windows denied outbound access. Remaining packages were not attempted."
                break
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    print(json.dumps({k: v for k, v in report.items() if k != "acquisition"}, indent=2))


if __name__ == "__main__":
    main()
