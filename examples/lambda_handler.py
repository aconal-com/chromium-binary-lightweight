"""AWS Lambda handler: render a URL to PDF with the bundled Chromium.

Matches the Dockerfile example in the repo README — copy this file to
``app/lambda_handler.py`` and the image CMD (``lambda_handler.handler``)
resolves to the ``handler`` function below.

Event contract::

    {"url": "https://example.com", "format": "A4", "landscape": false}
      -> 200, PDF bytes base64-encoded in the body
    missing or empty "url"
      -> 400, JSON error body

The handler never returns a partially rendered document: a launch or
navigation failure comes back as a 500 with the error message, so the
caller sees the failure instead of a corrupt PDF.
"""

import asyncio
import base64
import json
import os

from playwright.async_api import async_playwright

# Where the layer / container image puts the binary and its shared libraries.
DEFAULT_CHROMIUM_PATH = "/opt/bin/chromium"
DEFAULT_LIB_DIR = "/opt/bin/lib"

# Launch flags for the Lambda sandbox. --single-process / --no-zygote keep
# memory flat; --no-sandbox is required because Lambda runs as root.
LAMBDA_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--single-process",
    "--no-zygote",
]


def prepare_env():
    """Point the browser at writable dirs and the layer's shared libraries.

    Idempotent — safe to call on every invocation.
    """
    os.environ.setdefault("HOME", "/tmp")
    os.environ.setdefault("XDG_CACHE_HOME", "/tmp/.cache")
    lib_dir = os.environ.get("CHROMIUM_LIB_DIR", DEFAULT_LIB_DIR)
    entries = [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(":") if p]
    if lib_dir not in entries:
        os.environ["LD_LIBRARY_PATH"] = ":".join([lib_dir] + entries)


def chromium_executable():
    """Absolute path to the Chromium binary (override with CHROMIUM_PATH)."""
    return os.environ.get("CHROMIUM_PATH", DEFAULT_CHROMIUM_PATH)


async def render_pdf(url, page_format="A4", landscape=False):
    """Render ``url`` to PDF bytes with the bundled Chromium."""
    prepare_env()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            executable_path=chromium_executable(),
            args=LAMBDA_ARGS,
        )
        try:
            page = await browser.new_page()
            await page.goto(url, wait_until="load", timeout=30_000)
            return await page.pdf(format=page_format, landscape=landscape)
        finally:
            await browser.close()


def response(status_code, payload):
    """JSON response body in the API Gateway / Lambda proxy shape."""
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "isBase64Encoded": False,
        "body": json.dumps(payload),
    }


def handler(event, context):
    """Lambda entry point. See module docstring for the event contract."""
    event = event or {}
    url = event.get("url")
    if not isinstance(url, str) or not url.strip():
        return response(400, {"error": "event must include a non-empty 'url'"})

    try:
        pdf = asyncio.run(
            render_pdf(
                url,
                page_format=event.get("format", "A4"),
                landscape=bool(event.get("landscape")),
            )
        )
    except Exception as exc:
        return response(500, {"error": str(exc)})

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/pdf"},
        "isBase64Encoded": True,
        "body": base64.b64encode(pdf).decode("ascii"),
    }
