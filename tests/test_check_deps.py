"""Contract tests for check_deps.py. Stdlib only - no pytest, no network.

Run:  python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import check_deps  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_ZIP = os.path.join(REPO_ROOT, "chromium-lambda.zip")

ET_DYN = 3
EM_X86_64 = 62
SHT_STRTAB = 3
SHT_DYNAMIC = 6
DT_NULL = 0
DT_NEEDED = 1
DT_SONAME = 14
DT_RPATH = 15
DT_RUNPATH = 29


def build_elf(needed=(), soname=None, rpath=None, runpath=None, e_type=ET_DYN):
    """Smallest ELF64 that check_deps.read_elf can parse: .dynstr + .dynamic."""
    dynstr = bytearray(b"\x00")

    def add(text):
        offset = len(dynstr)
        dynstr.extend(text.encode("ascii") + b"\x00")
        return offset

    entries = [(DT_NEEDED, add(name)) for name in needed]
    if soname is not None:
        entries.append((DT_SONAME, add(soname)))
    if rpath is not None:
        entries.append((DT_RPATH, add(rpath)))
    if runpath is not None:
        entries.append((DT_RUNPATH, add(runpath)))

    dynamic = bytearray()
    for tag, value in entries:
        dynamic += struct.pack("<qQ", tag, value)
    dynamic += struct.pack("<qQ", DT_NULL, 0)

    header_size = 64
    shentsize = 64
    shnum = 3  # null + .dynstr + .dynamic

    dynstr_off = header_size
    dynamic_off = dynstr_off + len(dynstr)
    dynamic_off += (8 - dynamic_off % 8) % 8
    shoff = dynamic_off + len(dynamic)
    shoff += (8 - shoff % 8) % 8

    header = bytearray(64)
    header[0:4] = b"\x7fELF"
    header[4] = 2  # ELFCLASS64
    header[5] = 1  # ELFDATA2LSB
    header[6] = 1  # EV_CURRENT
    struct.pack_into("<HH", header, 16, e_type, EM_X86_64)
    struct.pack_into("<I", header, 20, 1)  # e_version
    struct.pack_into("<Q", header, 0x28, shoff)  # e_shoff
    struct.pack_into("<HHH", header, 0x3A, shentsize, shnum, 0)  # shentsize/shnum/shstrndx

    sections = bytearray()
    sections += b"\x00" * shentsize  # SHN_UNDEF
    # .dynstr
    sections += struct.pack("<IIQQQQIIQQ", 0, SHT_STRTAB, 0, 0,
                            dynstr_off, len(dynstr), 0, 0, 1, 0)
    # .dynamic, sh_link -> .dynstr
    sections += struct.pack("<IIQQQQIIQQ", 0, SHT_DYNAMIC, 0, 0,
                            dynamic_off, len(dynamic), 1, 0, 8, 16)

    blob = bytearray(header)
    blob += dynstr
    blob += b"\x00" * (dynamic_off - len(blob))
    blob += dynamic
    blob += b"\x00" * (shoff - len(blob))
    blob += sections
    return bytes(blob)


def write_tree(root, files):
    for rel, data in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)


class ReadElfTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="check-deps-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _write(self, name, data):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def test_reads_needed_and_soname(self):
        path = self._write("libfoo.so", build_elf(
            needed=["libc.so.6", "libbar.so"], soname="libfoo.so"))
        elf = check_deps.read_elf(path)
        self.assertIsNotNone(elf)
        self.assertEqual(elf.needed, ["libc.so.6", "libbar.so"])
        self.assertEqual(elf.soname, "libfoo.so")

    def test_reads_rpath_and_runpath(self):
        path = self._write("libfoo.so", build_elf(
            needed=[], soname="libfoo.so", rpath="/opt/bin/lib", runpath="$ORIGIN"))
        elf = check_deps.read_elf(path)
        self.assertEqual(elf.rpath, "/opt/bin/lib")
        self.assertEqual(elf.runpath, "$ORIGIN")

    def test_executable_without_soname(self):
        path = self._write("chromium", build_elf(needed=["libc.so.6"]))
        elf = check_deps.read_elf(path)
        self.assertIsNone(elf.soname)
        self.assertTrue(elf.is_executable)
        self.assertTrue(elf.is_x86_64)

    def test_non_elf_returns_none(self):
        self.assertIsNone(check_deps.read_elf(self._write("script.py", b"print(1)\n")))

    def test_truncated_header_returns_none(self):
        self.assertIsNone(check_deps.read_elf(self._write("short", b"\x7fELF\x02\x01")))

    def test_32bit_elf_returns_none(self):
        blob = bytearray(build_elf(needed=["libc.so.6"]))
        blob[4] = 1  # ELFCLASS32
        self.assertIsNone(check_deps.read_elf(self._write("lib32.so", bytes(blob))))

    def test_missing_file_returns_none(self):
        self.assertIsNone(check_deps.read_elf(os.path.join(self.tmp, "nope")))

    def test_elf_without_dynamic_section(self):
        path = self._write("static", build_elf(needed=[]))
        elf = check_deps.read_elf(path)
        self.assertIsNotNone(elf)
        self.assertEqual(elf.needed, [])


class AnalyzeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="check-deps-tree-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _tree(self, files, base=None):
        root = os.path.join(self.tmp, "root")
        os.makedirs(root, exist_ok=True)
        write_tree(root, files)
        return check_deps.analyze(root, base or ())

    def test_missing_soname_is_unsatisfied(self):
        result = self._tree({
            "bin/chromium": build_elf(needed=["libc.so.6", "libnspr4.so"]),
        })
        self.assertEqual(result["unsatisfied"], ["libnspr4.so"])
        self.assertEqual(result["satisfied"]["libnspr4.so"]["source"], "unsatisfied")

    def test_glibc_sonames_count_as_provided(self):
        result = self._tree({
            "bin/chromium": build_elf(needed=[
                "libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0",
                "libgcc_s.so.1", "ld-linux-x86-64.so.2"]),
        })
        self.assertEqual(result["unsatisfied"], [])
        for soname in ("libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0"):
            self.assertEqual(result["satisfied"][soname]["source"], "glibc")

    def test_bundled_lib_satisfies_and_is_walked(self):
        result = self._tree({
            "bin/chromium": build_elf(needed=["libnss3.so"]),
            "bin/lib/libnss3.so": build_elf(
                needed=["libplc4.so"], soname="libnss3.so"),
        })
        self.assertEqual(result["unsatisfied"], ["libplc4.so"])
        self.assertEqual(result["satisfied"]["libnss3.so"]["source"], "bundle")
        self.assertEqual(result["satisfied"]["libnss3.so"]["path"], "bin/lib/libnss3.so")

    def test_base_libs_dir_satisfies(self):
        base = os.path.join(self.tmp, "base")
        os.makedirs(base, exist_ok=True)
        for name in ("libnspr4.so", "libplc4.so", "libplds4.so"):
            with open(os.path.join(base, name), "wb") as fh:
                fh.write(b"")
        result = self._tree({
            "bin/chromium": build_elf(needed=["libnspr4.so", "libplc4.so", "libplds4.so"]),
        }, base=[base])
        self.assertEqual(result["unsatisfied"], [])
        self.assertEqual(result["satisfied"]["libnspr4.so"]["source"], "base-libs")

    def test_dlopen_only_bundled_lib_is_still_walked(self):
        """libsoftokn3.so is dlopen()ed by libnss3.so, never DT_NEEDED - its own
        deps must still be checked or a broken bundle passes."""
        softokn = build_elf(needed=["libsqlite3.so.0", "libplc4.so"],
                            soname="libsoftokn3.so")
        # libnss3.so references libsoftokn3.so by name only, so the name has to
        # appear in its bytes for the dlopen scan to find it.
        nss3 = build_elf(needed=["libnssutil3.so"], soname="libnss3.so") + b"libsoftokn3.so\x00"
        result = self._tree({
            "bin/chromium": build_elf(needed=["libnss3.so"]),
            "bin/lib/libnss3.so": nss3,
            "bin/lib/libnssutil3.so": build_elf(needed=[], soname="libnssutil3.so"),
            "bin/lib/libsoftokn3.so": softokn,
            "bin/lib/libsqlite3.so.0": build_elf(needed=[], soname="libsqlite3.so.0"),
        })
        self.assertIn("libsoftokn3.so", result["bundled"])
        # libsqlite3.so.0 is reachable only through libsoftokn3.so, so it being
        # in `needed` at all is proof the dlopen-only lib was walked into.
        self.assertIn("libsqlite3.so.0", result["needed"])
        self.assertEqual(result["satisfied"]["libsqlite3.so.0"]["source"], "bundle")
        # ...and libsoftokn3.so's own unsatisfied dep is reported.
        self.assertEqual(result["unsatisfied"], ["libplc4.so"])
        self.assertNotIn("libsoftokn3.so", result["unused_bundled"])

    def test_dlopen_only_lib_dep_is_caught_when_bundled(self):
        """Same walk, but the dlopen'd lib's dep is bundled - nothing leaks through."""
        softokn = build_elf(needed=["libsqlite3.so.0"], soname="libsoftokn3.so")
        nss3 = build_elf(needed=[], soname="libnss3.so") + b"libsoftokn3.so\x00"
        result = self._tree({
            "bin/chromium": build_elf(needed=["libnss3.so"]),
            "bin/lib/libnss3.so": nss3,
            "bin/lib/libsoftokn3.so": softokn,
            "bin/lib/libsqlite3.so.0": build_elf(needed=[], soname="libsqlite3.so.0"),
        })
        self.assertEqual(result["unsatisfied"], [])

    def test_unused_bundled_lib_is_reported(self):
        result = self._tree({
            "bin/chromium": build_elf(needed=["libnss3.so"]),
            "bin/lib/libnss3.so": build_elf(needed=[], soname="libnss3.so"),
            "bin/lib/libuuid.so.1": build_elf(needed=[], soname="libuuid.so.1"),
        })
        self.assertEqual(result["unused_bundled"], ["libuuid.so.1"])

    def test_entry_is_not_reported_as_unused(self):
        result = self._tree({"bin/chromium": build_elf(needed=[])})
        self.assertEqual(result["unused_bundled"], [])
        self.assertEqual(result["entry"], "bin/chromium")
        self.assertTrue(result["entry_is_x86_64"])

    def test_dlopen_only_names_listed(self):
        result = self._tree({
            "bin/chromium": build_elf(needed=["libc.so.6"]) + b"libnssckbi.so\x00",
        })
        self.assertIn("libnssckbi.so", result["dlopen_only"])

    def test_rpath_absence_is_flagged(self):
        result = self._tree({
            "bin/chromium": build_elf(needed=["libnss3.so"]),
            "bin/lib/libnss3.so": build_elf(needed=[], soname="libnss3.so"),
        })
        self.assertFalse(result["has_rpath"])

    def test_rpath_presence_is_flagged(self):
        result = self._tree({
            "bin/chromium": build_elf(needed=[], rpath="$ORIGIN/lib"),
        })
        self.assertTrue(result["has_rpath"])

    def test_non_elf_files_are_ignored(self):
        result = self._tree({
            "bin/chromium": build_elf(needed=[]),
            "bin/tqdm": b"#!/var/lang/bin/python3.11\nimport sys\n",
            "bin/.DS_Store": b"\x00\x01\x02",
        })
        self.assertEqual(result["elf_count"], 1)

    def test_base_lib_dir_missing_raises(self):
        root = os.path.join(self.tmp, "root")
        os.makedirs(root, exist_ok=True)
        write_tree(root, {"bin/chromium": build_elf(needed=[])})
        with self.assertRaises(OSError):
            check_deps.analyze(root, [os.path.join(self.tmp, "does-not-exist")])


class ZipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="check-deps-zip-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _zip(self, files, name="bundle.zip"):
        path = os.path.join(self.tmp, name)
        with zipfile.ZipFile(path, "w") as zf:
            for rel, data in files.items():
                zf.writestr(rel, data)
        return path

    def test_analyzes_a_zip(self):
        path = self._zip({
            "bin/chromium": build_elf(needed=["libnss3.so", "libnspr4.so"]),
            "bin/lib/libnss3.so": build_elf(needed=[], soname="libnss3.so"),
        })
        result = check_deps.analyze(path)
        self.assertEqual(result["unsatisfied"], ["libnspr4.so"])
        self.assertEqual(result["entry"], "bin/chromium")

    def test_rejects_path_traversal(self):
        path = self._zip({"../escape": b"x"})
        with self.assertRaises(ValueError):
            check_deps.analyze(path)

    def test_rejects_absolute_member(self):
        path = self._zip({"/etc/passwd": b"x"})
        with self.assertRaises(ValueError):
            check_deps.analyze(path)

    def test_rejects_non_zip(self):
        path = os.path.join(self.tmp, "notazip")
        with open(path, "wb") as fh:
            fh.write(b"definitely not a zip")
        with self.assertRaises(ValueError):
            check_deps.analyze(path)

    def test_zip_extraction_leaves_no_temp_dir(self):
        before = set(os.listdir(tempfile.gettempdir()))
        check_deps.analyze(self._zip({"bin/chromium": build_elf(needed=[])}))
        after = set(os.listdir(tempfile.gettempdir()))
        self.assertEqual(
            [n for n in after - before if n.startswith("check-deps-")], [])


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="check-deps-cli-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.script = os.path.join(REPO_ROOT, "check_deps.py")

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, self.script] + list(args),
            capture_output=True, text=True)

    def _ok_tree(self):
        root = os.path.join(self.tmp, "ok")
        write_tree(root, {
            "bin/chromium": build_elf(needed=["libnss3.so"]),
            "bin/lib/libnss3.so": build_elf(needed=[], soname="libnss3.so"),
        })
        return root

    def _broken_tree(self):
        root = os.path.join(self.tmp, "broken")
        write_tree(root, {"bin/chromium": build_elf(needed=["libnspr4.so"])})
        return root

    def test_exit_0_when_resolved(self):
        proc = self._run(self._ok_tree())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("OK: every DT_NEEDED soname is provided", proc.stdout)

    def test_exit_1_when_unsatisfied(self):
        proc = self._run(self._broken_tree())
        self.assertEqual(proc.returncode, 1)
        self.assertIn("libnspr4.so", proc.stdout)
        self.assertIn("error while loading shared libraries", proc.stdout)

    def test_report_flag_always_exits_0(self):
        proc = self._run(self._broken_tree(), "--report")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("NOT PROVIDED", proc.stdout)

    def test_exit_2_on_missing_target(self):
        proc = self._run(os.path.join(self.tmp, "nope.zip"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("no such file or directory", proc.stderr)

    def test_json_output_parses(self):
        proc = self._run(self._broken_tree(), "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["unsatisfied"], ["libnspr4.so"])
        self.assertEqual(payload["entry"], "bin/chromium")

    def test_base_libs_flag_resolves(self):
        base = os.path.join(self.tmp, "base")
        os.makedirs(base, exist_ok=True)
        with open(os.path.join(base, "libnspr4.so"), "wb") as fh:
            fh.write(b"")
        proc = self._run(self._broken_tree(), "--base-libs", base)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


@unittest.skipUnless(os.path.exists(REAL_ZIP), "chromium-lambda.zip not present")
class RealBundleTest(unittest.TestCase):
    """Pins the shipped artifact's actual dependency state.

    These assertions describe the zip as it exists today. If the bundle is
    repacked with the missing libraries added, update them deliberately -
    that is the point of the test.
    """

    @classmethod
    def setUpClass(cls):
        cls.result = check_deps.analyze(REAL_ZIP)

    def test_entry_is_the_bundled_chromium(self):
        self.assertEqual(self.result["entry"], "bin/chromium")
        self.assertTrue(self.result["entry_is_x86_64"])

    def test_bundle_ships_seven_elfs(self):
        self.assertEqual(self.result["elf_count"], 7)

    def test_no_bundled_elf_carries_an_rpath(self):
        self.assertFalse(self.result["has_rpath"])

    def test_nspr_is_not_bundled(self):
        for soname in ("libnspr4.so", "libplc4.so", "libplds4.so"):
            self.assertNotIn(soname, self.result["bundled"])

    def test_nspr_is_required_by_dt_needed(self):
        self.assertEqual(
            self.result["unsatisfied"],
            ["libnspr4.so", "libplc4.so", "libplds4.so"])

    def test_nss_stack_is_bundled(self):
        for soname in ("libnss3.so", "libnssutil3.so", "libsoftokn3.so"):
            self.assertIn(soname, self.result["bundled"])

    def test_softokn_deps_are_walked(self):
        # libsqlite3.so.0 is only reachable through libsoftokn3.so, which is
        # dlopen()ed rather than linked - it must show up as satisfied.
        self.assertIn("libsqlite3.so.0", self.result["needed"])
        self.assertEqual(
            self.result["satisfied"]["libsqlite3.so.0"]["source"], "bundle")

    def test_libuuid_is_unreferenced(self):
        self.assertEqual(self.result["unused_bundled"], ["libuuid.so.1"])

    def test_cli_fails_on_the_shipped_zip(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(REPO_ROOT, "check_deps.py"), REAL_ZIP],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("libnspr4.so", proc.stdout)


if __name__ == "__main__":
    unittest.main()
