"""Measure the 3D viewer against a live server ("Tests", which describes what
this drives, and "The limits", which is what it is measured against).

This machine has no GPU, so its numbers are indicative; the point is to
read fetch, parse and first-frame times and the tab's heap off the
viewer's own stats line, on whatever browser has a real GPU. Run it
against the hand-launched server, logging in as a real account:

    OMNICHEST_MEASURE_PASSWORD=... .venv/bin/python tools/measure_viewer.py \
        --user owner --model 12:3456 --model 12:3460

The password comes from the environment, never a command-line argument
that would land in shell history. Dev-only: needs Playwright, which the
image never installs.
"""

from __future__ import annotations

import argparse
import os
import sys

_CHROMIUM_ARGS = [
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--ignore-gpu-blocklist",
    "--enable-precise-memory-info",  # makes performance.memory usable
]


def _login(page, base, user, password):
    page.goto(f"{base}/login")
    page.fill('input[name="display_name"]', user)
    page.fill('input[name="password"]', password)
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle")


def _measure_one(page, base, pack_id, model_id):
    page.goto(f"{base}/packs/{pack_id}/models/{model_id}/view")
    start = page.query_selector("[data-viewer-start]")
    if start is None:
        return {"pack": pack_id, "model": model_id, "state": "refused"}
    start.click()
    page.wait_for_selector(
        '#viewer-root[data-viewer-state="ready"], #viewer-root[data-viewer-state="error"]',
        timeout=300_000,
    )
    state = page.get_attribute("#viewer-root", "data-viewer-state")
    stats = page.eval_on_selector(".viewer-stats", "el => Object.assign({}, el.dataset)")
    return {"pack": pack_id, "model": model_id, "state": state, **stats}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="http://127.0.0.1:9791")
    parser.add_argument("--user", required=True)
    parser.add_argument("--model", action="append", default=[], metavar="PACK:MODEL",
                        help="a pack id and model id, e.g. 12:3456; repeatable")
    args = parser.parse_args()

    password = os.environ.get("OMNICHEST_MEASURE_PASSWORD")
    if not password:
        sys.exit("set OMNICHEST_MEASURE_PASSWORD in the environment")
    pairs = [tuple(int(part) for part in spec.split(":", 1)) for spec in args.model]
    if not pairs:
        sys.exit("give at least one --model PACK:MODEL")

    from playwright.sync_api import sync_playwright

    columns = ["pack", "model", "state", "triangles", "fetchMs", "parseMs", "firstFrameMs", "heapMb"]
    print("\t".join(columns))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=_CHROMIUM_ARGS)
        page = browser.new_page()
        _login(page, args.base, args.user, password)
        for pack_id, model_id in pairs:
            row = _measure_one(page, args.base, pack_id, model_id)
            print("\t".join(str(row.get(column, "")) for column in columns))
        browser.close()


if __name__ == "__main__":
    main()
