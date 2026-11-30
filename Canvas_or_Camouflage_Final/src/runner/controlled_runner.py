"""Generate and collect deterministic controlled variants."""

import argparse
import asyncio
import hashlib
import html
import json
import random
from pathlib import Path

from src.runner.browser import observe, require_pilot

ROOT = Path(__file__).resolve().parents[2]
FAMILIES = ROOT / "metadata/families.json"
FIXTURE = ROOT / "scenarios/controlled.js"


def variants():
    families = json.loads(FAMILIES.read_text(encoding="utf-8"))
    for index, family in enumerate(families):
        for variant in range(1, 9):
            seed = 37000 + 100 * index + variant
            rng = random.Random(seed)
            yield {
                **family, "label": int(family["label"]), "variant_id": variant, "seed": seed,
                "run_id": f'{family["family_id"]}-v{variant:02}',
                "width": rng.choice([96, 128, 180, 240]), "height": rng.choice([36, 48, 64]),
                "font": rng.choice(["Arial", "serif", "monospace"]),
                "color": rng.choice(["#204080", "#902044", "#106050"]),
                "offset": rng.randint(1, 5), "delay": rng.choice([0, 25, 80, 200]),
                "interaction_required": variant % 2 == 0,
            }


def write_catalog(path):
    path.write_text(json.dumps(list(variants()), indent=2) + "\n", encoding="utf-8")


def render_page(row, fixture):
    config_fields = ("scenario", "width", "height", "font", "color",
                     "offset", "delay", "interaction_required")
    config = json.dumps({key: row[key] for key in config_fields}).replace("<", "\\u003c")
    return ('<!doctype html>\n<html lang="en">\n<meta charset="utf-8">\n'
            f'<title>Canvas study | {html.escape(row["run_id"])}</title>\n'
            '<button id="action" type="button">Run</button>\n'
            f'<script>\nconst config = {config};\n{fixture}</script>\n</html>\n')


def write_pages(path):
    """Export the exact browser fixtures and a deterministic inventory."""
    path.mkdir(parents=True, exist_ok=False)
    fixture = FIXTURE.read_text(encoding="utf-8")
    inventory = []
    for row in variants():
        relative = Path(row["split"]) / row["family_id"] / f'{row["run_id"]}.html'
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        page = render_page(row, fixture).encode("utf-8")
        target.write_bytes(page)
        inventory.append({"run_id": row["run_id"], "page": relative.as_posix(),
                          "sha256": hashlib.sha256(page).hexdigest()})
    (path / "inventory.json").write_text(json.dumps(inventory, indent=2) + "\n", encoding="utf-8")


async def collect(args):
    require_pilot(args.pilot)
    frozen = None
    if args.split == "sealed":
        from src.validation.freeze import load_frozen
        frozen, _ = load_frozen(args.freeze)
    fixture = FIXTURE.read_text(encoding="utf-8")
    from playwright.async_api import async_playwright
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(channel=args.channel)
        try:
            if frozen and browser.version != frozen["browser_version"]:
                raise ValueError("Browser differs from the development browser")
            args.output.mkdir(parents=True, exist_ok=False)
            with (args.output / "manifest.jsonl").open("w", encoding="utf-8") as manifest:
                for row in variants():
                    if row["split"] != args.split:
                        continue
                    page = render_page(row, fixture)
                    record = await observe(browser, row["run_id"], args.output, html=page,
                                           selector="#action" if row["interaction_required"] else None,
                                           ready="window.studyDone === true")
                    manifest.write(json.dumps({**row, **record, "page_sha256":
                                               hashlib.sha256(page.encode("utf-8")).hexdigest()}) + "\n")
                    manifest.flush()
        finally:
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--export-pages", type=Path)
    parser.add_argument("--split", choices=["development", "sealed"])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pilot", type=Path)
    parser.add_argument("--freeze", type=Path)
    parser.add_argument("--channel", choices=["chrome", "msedge"])
    options = parser.parse_args()
    if options.catalog:
        write_catalog(options.catalog)
    elif options.export_pages:
        write_pages(options.export_pages)
    elif options.split and options.output and options.pilot and (
        options.split == "development" or options.freeze
    ):
        asyncio.run(collect(options))
    else:
        parser.error("provide --catalog or --split with --output and --pilot. Sealed requires --freeze")
