"""Measure paired pilot fixture completion time in Chromium."""

import argparse
import asyncio
import json
from statistics import median
from time import perf_counter

from playwright.async_api import async_playwright

from src.runner.pilot import CASES, execute


async def run(args):
    samples = []
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(channel=args.channel)
        try:
            for repeat in range(args.repetitions):
                for case, (_, _, expected) in CASES.items():
                    duration = {}
                    for active in (False, True) if repeat % 2 == 0 else (True, False):
                        start = perf_counter()
                        result, _ = await execute(browser, case, active, "main", f"overhead-{case}")
                        if result != expected:
                            raise ValueError(f"Unexpected pilot behavior: {case}")
                        duration[active] = (perf_counter() - start) * 1000
                    samples.append({"scenario": case, "repeat": repeat + 1,
                                    "disabled_ms": duration[False], "enabled_ms": duration[True],
                                    "slowdown_pct": 100 * (duration[True] / duration[False] - 1)})
        finally:
            await browser.close()
    print(json.dumps({"definition": "paired end-to-end fixture time including browser context and log drain",
                      "median_paired_slowdown_pct": median(row["slowdown_pct"] for row in samples),
                      "pairs": samples}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=["chrome", "msedge"])
    parser.add_argument("--repetitions", type=int, default=8)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("Repetitions must be positive")
    asyncio.run(run(args))
