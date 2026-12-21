import asyncio
import base64
import io
import json
import os
import urllib.parse
from pathlib import Path

import numpy as np
from PIL import Image
from playwright.async_api import async_playwright

GLYPHS = {
    ("01110", "10001", "10011", "10101", "11001", "10001", "01110"): "0",
    ("010", "110", "010", "010", "010", "010", "111"): "1",
    ("01110", "10001", "00001", "00010", "00100", "01000", "11111"): "2",
    ("11110", "00001", "00001", "01110", "00001", "00001", "11110"): "3",
    ("00010", "00110", "01010", "10010", "11111", "00010", "00010"): "4",
    ("11111", "10000", "10000", "11110", "00001", "00001", "11110"): "5",
    ("01110", "10000", "10000", "11110", "10001", "10001", "01110"): "6",
    ("11111", "00001", "00010", "00100", "01000", "01000", "01000"): "7",
    ("01110", "10001", "10001", "01110", "10001", "10001", "01110"): "8",
    ("01110", "10001", "10001", "01111", "00001", "00001", "01110"): "9",
}


def decode_bitmap_bytes(raw_bytes: bytes) -> int:
    im = Image.open(io.BytesIO(raw_bytes))
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, rgba).convert("L")
    else:
        im = im.convert("L")

    arr = np.array(im)
    if arr.size == 0:
        raise ValueError("Empty tooltip image")

    border = np.concatenate([arr[0, :], arr[-1, :], arr[:, 0], arr[:, -1]])
    dark_bg = float(np.median(border)) < 128.0
    mask = arr > 128 if dark_bg else arr < 128

    rows = np.where(mask.any(axis=1))[0]
    if len(rows) == 0:
        raise ValueError("Blank tooltip image")
    col_has = mask.any(axis=0)

    blocks = []
    in_block = False
    start = 0
    for x, active in enumerate(col_has):
        if active and not in_block:
            start = x
            in_block = True
        elif not active and in_block:
            blocks.append((start, x))
            in_block = False
    if in_block:
        blocks.append((start, len(col_has)))
    if not blocks:
        raise ValueError("No digit blocks found")

    r0, r1 = int(rows[0]), int(rows[-1]) + 1
    digits = []
    for s, e in blocks:
        sub = mask[r0:r1, s:e]
        h, w = sub.shape
        if h < 7 or w < 1:
            raise ValueError(f"Unexpected glyph dimensions: {h}x{w}")
        cell_h = h / 7.0
        w_cells = max(1, int(round(w / cell_h)))
        grid = tuple(
            "".join(
                "1"
                if sub[
                    min(h - 1, int((r + 0.5) * cell_h)),
                    min(w - 1, int((c + 0.5) * (w / w_cells))),
                ]
                else "0"
                for c in range(w_cells)
            )
            for r in range(7)
        )
        if grid not in GLYPHS:
            raise ValueError(f"Unknown digit glyph ({h}x{w} -> {w_cells} cols): {grid}")
        digits.append(GLYPHS[grid])
    return int("".join(digits))


def decode_bitmap_data_uri(data_uri: str) -> int:
    if "," not in data_uri:
        raise ValueError("Invalid data URI")
    b64 = data_uri.split(",", 1)[1]
    return decode_bitmap_bytes(base64.b64decode(b64))


async def _decode_img_src(page, src: str) -> int:
    if src.startswith("data:"):
        return decode_bitmap_data_uri(src)
    resp = await page.request.get(urllib.parse.urljoin(page.url, src))
    if not resp.ok:
        raise RuntimeError(f"Failed to fetch tooltip image: HTTP {resp.status}")
    return decode_bitmap_bytes(await resp.body())


def _load_url() -> str:
    url_file = Path(".chart_url")
    if url_file.exists():
        return url_file.read_text(encoding="utf-8").strip()
    env_url = os.environ.get("CHART_URL", "").strip()
    if env_url and env_url != "<CHART_URL>":
        return env_url
    raise RuntimeError("Missing .chart_url or CHART_URL env var")


async def extract_chart(url: str) -> dict:
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            page = await browser.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            ctype = (resp.headers.get("content-type", "") if resp else "").lower()
            if "application/json" in ctype:
                payload = await resp.json()
                if isinstance(payload, dict):
                    target = (
                        payload.get("url")
                        or payload.get("chartUrl")
                        or payload.get("launchUrl")
                    )
                    if target:
                        target = urllib.parse.urljoin(page.url, target)
                        await page.goto(target, wait_until="domcontentloaded", timeout=30000)
                    elif "html" in payload:
                        await page.set_content(payload["html"], wait_until="domcontentloaded")

            await page.wait_for_selector("#dates button", timeout=20000)
            try:
                await page.wait_for_selector("canvas", timeout=5000)
            except Exception:
                pass
            await asyncio.sleep(0.3)
            await page.screenshot(path="chart.png", full_page=True)

            codes = page.locator("code")
            c_count = await codes.count()
            assignment_id = ""
            for ci in range(c_count):
                cand = (await codes.nth(ci).inner_text()).strip()
                if cand and "\n" not in cand and len(cand) <= 80 and " " not in cand:
                    assignment_id = cand
                    break
            if not assignment_id and c_count > 0:
                cand = (await codes.first.inner_text()).strip()
                if cand and "\n" not in cand and len(cand) <= 80:
                    assignment_id = cand
            if not assignment_id:
                raise RuntimeError("Could not find assignment ID in <code> element")

            range_sel = page.locator("#range")
            if await range_sel.count() > 0:
                opt_vals = await range_sel.locator("option").evaluate_all(
                    "els => els.map(e => e.value)"
                )
            else:
                opt_vals = [None]

            values = {}
            for opt_val in opt_vals:
                if opt_val is not None:
                    await range_sel.select_option(opt_val)
                    await asyncio.sleep(0.15)
                    await page.wait_for_selector("#dates button", timeout=10000)

                buttons = page.locator("#dates button")
                count = await buttons.count()
                if count == 0:
                    raise RuntimeError(f"No #dates button elements found (range={opt_val})")

                prev_src = ""
                for i in range(count):
                    btn = buttons.nth(i)
                    label = (await btn.inner_text()).strip()
                    if not label:
                        raise RuntimeError(f"Empty label on button index {i}")
                    await btn.click()
                    img = page.locator("#tooltip img")
                    await img.wait_for(state="visible", timeout=10000)

                    src = ""
                    deadline_t = asyncio.get_running_loop().time() + 1.5
                    while True:
                        src = (await img.get_attribute("src") or "").strip()
                        if src and src != prev_src:
                            break
                        if asyncio.get_running_loop().time() >= deadline_t:
                            break
                        await asyncio.sleep(0.05)

                    if not src:
                        raise RuntimeError(f"Empty #tooltip img src for {label}")
                    prev_src = src
                    values[label] = await _decode_img_src(page, src)

            return {"assignment": assignment_id, "values": values}
        finally:
            await browser.close()


async def main() -> None:
    report = await extract_chart(_load_url())
    Path("report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    Path("extract.txt").write_text(
        Path(__file__).read_text(encoding="utf-8"), encoding="utf-8"
    )
    Path("README.md").write_text(
        f"# GA6 Night Chart Report ({report['assignment']})\n\n"
        "Extracted with headless Chromium (Playwright) by stepping through any `#range` date-range options, clicking each `#dates button`, "
        "waiting for the `#tooltip img` source to update, and decoding the 5x7 bitmap digits "
        "with NumPy/Pillow. No secrets or chart URLs are stored in this repository.\n",
        encoding="utf-8",
    )
    print(f"OK: {report['assignment']} ({len(report['values'])} dates)")


if __name__ == "__main__":
    asyncio.run(main())
