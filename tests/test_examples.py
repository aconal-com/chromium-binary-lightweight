"""Contract tests for examples/.

Stdlib only — run with either:

    python -m unittest discover -s tests -v
    python -m pytest tests/ -q

They pin what the README snippets get wrong: every example must compile,
no `await` outside an async function, and each CLI script must actually
invoke its main(). The Lambda handler is exercised against a stubbed
playwright module (the bundled binary is Linux x86_64 and cannot run on
every dev machine).
"""

import ast
import base64
import importlib.util
import json
import os
import sys
import types
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLES_DIR = os.path.join(REPO_ROOT, "examples")

LAMBDA_FLAGS = ["--no-sandbox", "--single-process", "--no-zygote"]


def example_paths():
    return sorted(
        os.path.join(EXAMPLES_DIR, name)
        for name in os.listdir(EXAMPLES_DIR)
        if name.endswith(".py")
    )


def load_example(filename, stubs):
    """Import examples/<filename> with fake dependency modules installed."""
    path = os.path.join(EXAMPLES_DIR, filename)
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location(filename[:-3], path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


class Recorder:
    """Captures calls made through the stubbed browser drivers."""

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def record(self, name, **kwargs):
        self.calls.append((name, kwargs))

    def first(self, name):
        for call_name, kwargs in self.calls:
            if call_name == name:
                return kwargs
        raise AssertionError("no %r call recorded; got %r" % (name, self.calls))


def playwright_stub(rec, pdf_bytes=b"%PDF-1.4 stub"):
    package = types.ModuleType("playwright")
    api = types.ModuleType("playwright.async_api")

    class Page:
        async def goto(self, url, **kwargs):
            rec.record("goto", url=url, **kwargs)

        async def pdf(self, **kwargs):
            rec.record("pdf", **kwargs)
            return pdf_bytes

    class Browser:
        async def new_page(self):
            rec.record("new_page")
            return Page()

        async def close(self):
            rec.record("close")

    class Chromium:
        async def launch(self, **kwargs):
            rec.record("launch", **kwargs)
            if rec.fail:
                raise RuntimeError("launch failed (stub)")
            return Browser()

    class Playwright:
        chromium = Chromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    def async_playwright():
        return Playwright()

    api.async_playwright = async_playwright
    package.async_api = api
    return {"playwright": package, "playwright.async_api": api}


def pyppeteer_stub(rec, pdf_bytes=b"%PDF-1.4 stub"):
    package = types.ModuleType("pyppeteer")

    class Page:
        async def goto(self, url, **kwargs):
            rec.record("goto", url=url)

        async def pdf(self, options):
            rec.record("pdf", **options)

    class Browser:
        async def newPage(self):
            rec.record("new_page")
            return Page()

        async def close(self):
            rec.record("close")

    async def launch(**kwargs):
        rec.record("launch", **kwargs)
        return Browser()

    package.launch = launch
    return {"pyppeteer": package}


class TestExampleSource(unittest.TestCase):
    def test_every_example_compiles(self):
        paths = example_paths()
        self.assertGreaterEqual(len(paths), 3, "expected the three shipped examples")
        for path in paths:
            with open(path) as handle:
                source = handle.read()
            compile(source, path, "exec")  # raises SyntaxError on failure

    def test_no_await_outside_async_functions(self):
        # The README's Pyppeteer snippet puts `await` at module level, which
        # is a SyntaxError. No shipped example may repeat that.
        class AwaitScope(ast.NodeVisitor):
            def __init__(self):
                self.violations = []
                self.async_depth = 0

            def visit_AsyncFunctionDef(self, node):
                self.async_depth += 1
                self.generic_visit(node)
                self.async_depth -= 1

            def visit_Await(self, node):
                if self.async_depth == 0:
                    self.violations.append(node.lineno)
                self.generic_visit(node)

        for path in example_paths():
            with open(path) as handle:
                tree = ast.parse(handle.read(), path)
            visitor = AwaitScope()
            visitor.visit(tree)
            self.assertEqual(
                visitor.violations, [], "%s awaits outside async functions" % path
            )

    def test_cli_examples_invoke_main(self):
        # The README's Playwright snippet defines main() and never calls it.
        for filename in ("playwright_pdf.py", "pyppeteer_pdf.py"):
            path = os.path.join(EXAMPLES_DIR, filename)
            with open(path) as handle:
                tree = ast.parse(handle.read(), path)

            guards = [
                node
                for node in tree.body
                if isinstance(node, ast.If)
                and isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Name)
                and node.test.left.id == "__name__"
            ]
            self.assertEqual(len(guards), 1, "%s: expected one __main__ guard" % filename)

            runs_main = False
            for node in ast.walk(guards[0]):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "run" and node.args:
                    target = node.args[0]
                    if isinstance(target, ast.Call) and isinstance(target.func, ast.Name):
                        runs_main = runs_main or target.func.id == "main"
            self.assertTrue(runs_main, "%s: __main__ guard never runs main()" % filename)


class TestLambdaHandler(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()
        self.mod = load_example("lambda_handler.py", playwright_stub(self.rec))

    def call(self, event):
        return self.mod.handler(event, None)

    def test_missing_url_returns_400(self):
        for event in (None, {}, {"url": ""}, {"url": "   "}, {"url": 42}):
            result = self.call(event)
            self.assertEqual(result["statusCode"], 400, event)
            self.assertIn("error", json.loads(result["body"]))

    def test_success_returns_base64_pdf(self):
        result = self.call({"url": "https://example.com"})
        self.assertEqual(result["statusCode"], 200)
        self.assertTrue(result["isBase64Encoded"])
        self.assertEqual(result["headers"]["Content-Type"], "application/pdf")
        self.assertEqual(base64.b64decode(result["body"]), b"%PDF-1.4 stub")

    def test_launch_uses_layer_paths_and_lambda_args(self):
        self.call({"url": "https://example.com"})
        launch = self.rec.first("launch")
        self.assertEqual(launch["executable_path"], "/opt/bin/chromium")
        for flag in LAMBDA_FLAGS:
            self.assertIn(flag, launch["args"])

    def test_chromium_path_env_override(self):
        previous = os.environ.get("CHROMIUM_PATH")
        os.environ["CHROMIUM_PATH"] = "/custom/chromium"
        try:
            self.call({"url": "https://example.com"})
            self.assertEqual(self.rec.first("launch")["executable_path"], "/custom/chromium")
        finally:
            if previous is None:
                os.environ.pop("CHROMIUM_PATH", None)
            else:
                os.environ["CHROMIUM_PATH"] = previous

    def test_pdf_options_follow_event(self):
        self.call({"url": "https://example.com", "format": "Letter", "landscape": True})
        pdf = self.rec.first("pdf")
        self.assertEqual(pdf["format"], "Letter")
        self.assertTrue(pdf["landscape"])

        self.rec = Recorder()
        self.mod = load_example("lambda_handler.py", playwright_stub(self.rec))
        self.call({"url": "https://example.com"})
        pdf = self.rec.first("pdf")
        self.assertEqual(pdf["format"], "A4")
        self.assertFalse(pdf["landscape"])

    def test_render_failure_returns_500(self):
        mod = load_example("lambda_handler.py", playwright_stub(Recorder(fail=True)))
        result = mod.handler({"url": "https://example.com"}, None)
        self.assertEqual(result["statusCode"], 500)
        self.assertIn("launch failed (stub)", json.loads(result["body"])["error"])

    def test_prepare_env_is_idempotent(self):
        keys = ("LD_LIBRARY_PATH", "XDG_CACHE_HOME")
        saved = {key: os.environ.get(key) for key in keys}
        try:
            os.environ.pop("LD_LIBRARY_PATH", None)
            os.environ.pop("XDG_CACHE_HOME", None)

            self.mod.prepare_env()
            self.mod.prepare_env()
            self.assertEqual(os.environ["LD_LIBRARY_PATH"], "/opt/bin/lib")
            self.assertEqual(os.environ["XDG_CACHE_HOME"], "/tmp/.cache")

            os.environ["LD_LIBRARY_PATH"] = "/already:/opt/bin/lib"
            self.mod.prepare_env()
            self.assertEqual(os.environ["LD_LIBRARY_PATH"], "/already:/opt/bin/lib")

            os.environ["LD_LIBRARY_PATH"] = "/already"
            self.mod.prepare_env()
            self.assertEqual(os.environ["LD_LIBRARY_PATH"], "/opt/bin/lib:/already")
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class TestCliExamples(unittest.TestCase):
    def test_playwright_example_writes_pdf(self):
        import asyncio

        rec = Recorder()
        mod = load_example("playwright_pdf.py", playwright_stub(rec))
        written = asyncio.run(mod.main("https://example.com", "out.pdf"))
        self.assertEqual(written, "out.pdf")
        expected = os.path.join(os.getcwd(), "bin", "chromium")
        self.assertEqual(rec.first("launch")["executable_path"], expected)
        self.assertEqual(rec.first("pdf")["path"], "out.pdf")

    def test_pyppeteer_example_writes_pdf(self):
        import asyncio

        rec = Recorder()
        mod = load_example("pyppeteer_pdf.py", pyppeteer_stub(rec))
        written = asyncio.run(mod.main("https://example.com", "out.pdf"))
        self.assertEqual(written, "out.pdf")
        launch = rec.first("launch")
        self.assertEqual(launch["executablePath"], os.path.join(os.getcwd(), "bin", "chromium"))
        self.assertIn("--no-sandbox", launch["args"])
        self.assertEqual(rec.first("pdf")["path"], "out.pdf")

    def test_executable_env_override(self):
        os.environ["CHROMIUM_PATH"] = "/env/chromium"
        try:
            for filename, stub in (
                ("playwright_pdf.py", playwright_stub(Recorder())),
                ("pyppeteer_pdf.py", pyppeteer_stub(Recorder())),
            ):
                mod = load_example(filename, stub)
                self.assertEqual(mod.chromium_executable(), "/env/chromium", filename)
        finally:
            os.environ.pop("CHROMIUM_PATH", None)


class TestRequirements(unittest.TestCase):
    def test_requirements_cover_both_drivers(self):
        path = os.path.join(EXAMPLES_DIR, "requirements.txt")
        with open(path) as handle:
            content = handle.read()
        self.assertIn("playwright", content)
        self.assertIn("pyppeteer", content)


if __name__ == "__main__":
    unittest.main()
