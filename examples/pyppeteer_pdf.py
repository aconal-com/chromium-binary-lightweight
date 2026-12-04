"""Render a page to PDF with pyppeteer and the bundled Chromium.

Runnable version of the README's "With Pyppeteer" snippet. Usage::

    unzip chromium-lambda.zip
    python examples/pyppeteer_pdf.py [url] [out.pdf]

Defaults: url https://example.com, output example.pdf. The binary is taken
from $CHROMIUM_PATH, else ./bin/chromium (where the unzip step puts it).

Note: pyppeteer is unmaintained (last release 2.0.0, Feb 2024; its own
maintainer points at Playwright). This example is kept for existing
integrations — new code should start from playwright_pdf.py.
"""

import asyncio
import os
import sys

from pyppeteer import launch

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
    browser = await launch(executablePath=chromium_executable(), args=LAMBDA_ARGS)
    try:
        page = await browser.newPage()
        await page.goto(url)
        await page.pdf({"path": out, "format": "A4"})
    finally:
        await browser.close()
    return out


if __name__ == "__main__":
    written = asyncio.run(main(*sys.argv[1:3]))
    print("wrote", written)
