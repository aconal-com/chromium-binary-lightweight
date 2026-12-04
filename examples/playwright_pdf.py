"""Render a page to PDF with Playwright and the bundled Chromium.

Runnable version of the README's "With Playwright" snippet. Usage::

    unzip chromium-lambda.zip
    python examples/playwright_pdf.py [url] [out.pdf]

Defaults: url https://example.com, output example.pdf. The binary is taken
from $CHROMIUM_PATH, else ./bin/chromium (where the unzip step puts it).
"""

import asyncio
import os
import sys

from playwright.async_api import async_playwright

LAMBDA_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--single-process",
    "--no-zygote",
]


def chromium_executable():
    """Absolute path to the Chromium binary (override with CHROMIUM_PATH)."""
    return os.environ.get("CHROMIUM_PATH") or os.path.join(
        os.getcwd(), "bin", "chromium"
    )


async def main(url="https://example.com", out="example.pdf"):
    """Render ``url`` to ``out``. Returns the path written."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=chromium_executable(),
            args=LAMBDA_ARGS,
        )
        try:
            page = await browser.new_page()
            await page.goto(url, wait_until="load")
            await page.pdf(path=out, format="A4")
        finally:
            await browser.close()
    return out


if __name__ == "__main__":
    written = asyncio.run(main(*sys.argv[1:3]))
    print("wrote", written)
