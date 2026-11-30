"""Collect pinned offline external demos or passive public homepage visits."""

import argparse
import asyncio
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import quote, urlsplit

from src.runner.browser import ROOT, SYNTHETIC, observe
from src.validation.freeze import digest, load_frozen


def input_rows(path):
    return json.loads(path.read_text(encoding="utf-8"))


def prepare_external(rows):
    specifications = []
    for row in rows:
        if any(not row[key] for key in ("implementation_id", "repository", "license", "justification")):
            raise ValueError("Each external entry requires provenance and prewritten justification")
        if row["label"] not in {0, 1, "ambiguous"}:
            raise ValueError("External label must be 0, 1, or ambiguous")
        root = (ROOT / "external/sources" / row["root"]).resolve()
        if not root.is_relative_to(ROOT / "external/sources") or not re.fullmatch(r"[0-9a-f]{40}", row["commit"]):
            raise ValueError("External source must be pinned under external/sources")
        if not (root / row["entry"]).resolve().is_relative_to(root) or not (root / row["entry"]).is_file():
            raise ValueError("External entry file must be under its repository root")
        def git(*args):
            return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()
        if git("rev-parse", "HEAD") != row["commit"] or git("status", "--porcelain", "--untracked-files=all"):
            raise ValueError(f"Wrong or modified checkout: {root}")
        specifications.append((row, root))
    independent = {row["implementation_id"] for row, _ in specifications
                   if row["label"] != "ambiguous"}
    if not 15 <= len(independent) <= 20 or not {0, 1} <= {row["label"] for row, _ in specifications}:
        raise ValueError("External benchmark needs 15–20 independent labeled implementations and both classes")
    return specifications


async def run(args):
    receipt, _ = load_frozen(args.freeze)
    source = ROOT / ("external/provenance.json" if args.mode == "external" else "crawl/targets.json")
    rows = input_rows(source)
    provenance_hash = digest(source)
    key = "external_id" if args.mode == "external" else "target_id"
    ids = [row[key] for row in rows]
    if len(ids) != len(set(ids)) or not all(re.fullmatch("[A-Za-z0-9_-]+", item) for item in ids):
        raise ValueError("Unsafe or duplicate field-run IDs")
    if args.mode == "external":
        specifications = prepare_external(rows)
    else:
        if any(urlsplit(row["url"]).scheme != "https" or urlsplit(row["url"]).path not in {"", "/"} or
               urlsplit(row["url"]).query or urlsplit(row["url"]).fragment or
               urlsplit(row["url"]).username for row in rows):
            raise ValueError("Crawl targets must be plain HTTPS homepages")
        specifications = [(row, None) for row in rows]
    from playwright.async_api import async_playwright
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(channel=args.channel)
        try:
            if browser.version != receipt["browser_version"]:
                raise ValueError("Browser differs from frozen experiment")
            args.output.mkdir(parents=True, exist_ok=False)
            (args.output / "input.json").write_bytes(source.read_bytes())
            with (args.output / "manifest.jsonl").open("w", encoding="utf-8") as handle:
                for row, root in specifications:
                    for repeat in range(1, 4 if root else 2):
                        run_id = f"{row[key]}-r{repeat}"
                        kwargs = ({"local_root": root, "url": SYNTHETIC + quote(row["entry"]),
                                   "selector": row["selector"] or None} if root else {"url": row["url"]})
                        record = await observe(browser, run_id, args.output, **kwargs)
                        metadata = {"split": args.mode, "family_id": row.get("implementation_id", row[key]),
                                    "input_sha256": provenance_hash}
                        if root:
                            metadata["label"] = int(row["label"]) if row["label"] != "ambiguous" else None
                        handle.write(json.dumps({**row, **metadata, **record}) + "\n")
                        handle.flush()
        finally:
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["external", "crawl"])
    parser.add_argument("--freeze", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--channel", choices=["chrome", "msedge"])
    args = parser.parse_args()
    if args.preflight:
        if args.mode != "external":
            parser.error("Preflight is for the pinned external benchmark")
        try:
            entries = prepare_external(input_rows(ROOT / "external/provenance.json"))
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            parser.error(str(error))
        print(f"Verified {len(entries)} external entries.")
    elif args.freeze and args.output:
        asyncio.run(run(args))
    else:
        parser.error("Capture requires --freeze and --output")
