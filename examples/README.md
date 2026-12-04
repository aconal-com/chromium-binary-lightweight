# Examples

Runnable versions of the README snippets, plus a Lambda handler matching the
README's Dockerfile `CMD`. Every script resolves the Chromium binary from
`$CHROMIUM_PATH`, falling back to `./bin/chromium` (Lambda handler:
`/opt/bin/chromium`, the layer path).

Before running anything locally:

```bash
unzip chromium-lambda.zip   # from the repo root
chmod +x bin/chromium       # the zip stores the binary without the exec bit
pip install -r examples/requirements.txt
```

The zip also carries macOS junk (`__MACOSX/`, `.DS_Store`) — harmless to
extract, but strip it if you repack the tree into a Lambda layer.

## Scripts

| Script | What it shows |
|---|---|
| `playwright_pdf.py` | Render a URL to PDF with Playwright (recommended) |
| `pyppeteer_pdf.py` | Same, via pyppeteer (legacy — unmaintained upstream) |
| `lambda_handler.py` | AWS Lambda handler: event in, base64 PDF out |

```bash
python examples/playwright_pdf.py https://example.com example.pdf
python examples/pyppeteer_pdf.py  https://example.com example.pdf
```

## Lambda handler

`lambda_handler.py` matches the Dockerfile example in the repo README:
copy it to `app/lambda_handler.py` in that build context and the image CMD
(`lambda_handler.handler`) resolves to `handler()`.

Event contract:

```json
{"url": "https://example.com", "format": "A4", "landscape": false}
```

- `200` — `body` is the PDF, base64-encoded (`isBase64Encoded: true`)
- `400` — no `url` in the event
- `500` — launch/navigation failed; `body.error` carries the message

Environment overrides: `CHROMIUM_PATH` (binary location),
`CHROMIUM_LIB_DIR` (shared library dir, default `/opt/bin/lib`). The handler
sets `HOME=/tmp` and prepends the lib dir to `LD_LIBRARY_PATH` on every
invocation — Lambda's filesystem is read-only outside `/tmp`.

## Why these exist

The README snippets on `main` don't run as pasted: the Pyppeteer one uses
`await` at module level (SyntaxError), the Playwright one defines `main()`
and never calls it. These scripts are the corrected copies; keep them in
sync if the snippets change.
