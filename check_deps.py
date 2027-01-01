#!/usr/bin/env python3
"""Report which shared libraries the bundled Chromium needs, and where each one comes from.

Reads DT_NEEDED / DT_SONAME out of every ELF in the zip (or an extracted
directory), follows the dependency closure from bin/chromium, and reports which
sonames the bundle satisfies, which the base image has to supply, and which are
not satisfied at all.

Pure stdlib, no objdump/readelf/ldd required - runs on macOS and Linux.

    python3 check_deps.py chromium-lambda.zip
    python3 check_deps.py chromium-lambda.zip --base-libs /usr/lib64
    python3 check_deps.py chromium-lambda.zip --json

Exit codes: 0 every DT_NEEDED resolved, 1 something unsatisfied, 2 usage/IO error.
"""

import argparse
import json
import os
import re
import struct
import sys
import tempfile
import zipfile

# glibc + libgcc: present on every Lambda base image (AL2 glibc 2.26 / AL2023 glibc 2.34).
BASE_SONAMES = frozenset({
    "ld-linux-x86-64.so.2",
    "libc.so.6",
    "libdl.so.2",
    "libgcc_s.so.1",
    "libm.so.6",
    "libpthread.so.0",
    "libresolv.so.2",
    "librt.so.1",
    "libutil.so.1",
})

# Names a binary loads at runtime via dlopen() instead of at link time. They
# never show up in DT_NEEDED, so they cannot make the check fail - but a missing
# one breaks TLS or crypto at runtime, so they are listed.
DLOPEN_RE = re.compile(rb"(?<![A-Za-z0-9_])lib[A-Za-z0-9_+-]{2,30}\.so(?:\.[0-9]+)*")

SHT_DYNAMIC = 6
SHT_STRTAB = 3
DT_NULL = 0
DT_NEEDED = 1
DT_SONAME = 14
DT_RPATH = 15
DT_RUNPATH = 29

ELF_MAGIC = b"\x7fELF"
ET_EXEC = 2
ET_DYN = 3
EM_X86_64 = 62


class Elf:
    """Dynamic-section facts of one ELF file."""

    def __init__(self, path, relpath, needed, soname, rpath, runpath, e_type, e_machine):
        self.path = path
        self.relpath = relpath
        self.needed = needed
        self.soname = soname
        self.rpath = rpath
        self.runpath = runpath
        self.e_type = e_type
        self.e_machine = e_machine

    @property
    def is_x86_64(self):
        return self.e_machine == EM_X86_64

    @property
    def is_executable(self):
        return self.e_type in (ET_EXEC, ET_DYN)


def _cstr(blob, offset):
    end = blob.find(b"\x00", offset)
    if end == -1:
        end = len(blob)
    return blob[offset:end].decode("utf-8", "replace")


def read_elf(path, relpath=None):
    """Return an Elf for path, or None when the file is not a 64-bit little-endian ELF."""
    relpath = relpath if relpath is not None else os.path.basename(path)
    try:
        with open(path, "rb") as fh:
            header = fh.read(64)
            if len(header) < 64 or header[:4] != ELF_MAGIC:
                return None
            if header[4] != 2 or header[5] != 1:  # ELFCLASS64, ELFDATA2LSB
                return None
            e_type, e_machine = struct.unpack_from("<HH", header, 16)
            e_shoff, = struct.unpack_from("<Q", header, 0x28)
            e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", header, 0x3A)
            if e_shoff == 0 or e_shnum == 0 or e_shentsize < 64:
                return None

            sections = []
            for i in range(e_shnum):
                fh.seek(e_shoff + i * e_shentsize)
                raw = fh.read(64)
                if len(raw) < 64:
                    return None
                (_name, sh_type, _flags, _addr, sh_offset, sh_size,
                 sh_link, _info, _align, sh_entsize) = struct.unpack("<IIQQQQIIQQ", raw)
                sections.append((sh_type, sh_offset, sh_size, sh_link, sh_entsize))

            dynamic = next((s for s in sections if s[0] == SHT_DYNAMIC), None)
            if dynamic is None:
                return Elf(path, relpath, [], None, None, None, e_type, e_machine)

            _type, dyn_offset, dyn_size, dyn_link, _entsize = dynamic
            if dyn_link >= len(sections):
                return Elf(path, relpath, [], None, None, None, e_type, e_machine)
            str_type, str_offset, str_size, _l, _e = sections[dyn_link]
            if str_type != SHT_STRTAB:
                return Elf(path, relpath, [], None, None, None, e_type, e_machine)

            fh.seek(str_offset)
            dynstr = fh.read(str_size)
            fh.seek(dyn_offset)
            dyn = fh.read(dyn_size)

            needed, soname, rpath, runpath = [], None, None, None
            for i in range(len(dyn) // 16):
                tag, val = struct.unpack_from("<qQ", dyn, i * 16)
                if tag == DT_NULL:
                    break
                if tag == DT_NEEDED:
                    needed.append(_cstr(dynstr, val))
                elif tag == DT_SONAME:
                    soname = _cstr(dynstr, val)
                elif tag == DT_RPATH:
                    rpath = _cstr(dynstr, val)
                elif tag == DT_RUNPATH:
                    runpath = _cstr(dynstr, val)
            return Elf(path, relpath, needed, soname, rpath, runpath, e_type, e_machine)
    except OSError:
        return None


def scan_dlopen_names(path):
    """Sonames a binary refers to by name (dlopen) rather than by DT_NEEDED."""
    found = set()
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(4 * 1024 * 1024)
                if not chunk:
                    break
                for match in DLOPEN_RE.findall(chunk):
                    found.add(match.decode("ascii", "replace"))
    except OSError:
        return found
    return found


def _safe_members(zf):
    """Reject absolute paths and traversal before extracting an untrusted zip."""
    for info in zf.infolist():
        name = info.filename
        if name.startswith("/") or os.path.isabs(name):
            raise ValueError("absolute path in zip: %s" % name)
        parts = name.replace("\\", "/").split("/")
        if ".." in parts:
            raise ValueError("path traversal in zip: %s" % name)
        yield info


def _collect(root):
    elves = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in sorted(filenames):
            full = os.path.join(dirpath, filename)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            elf = read_elf(full, rel)
            if elf is not None:
                elves[rel] = elf
    return elves


def _base_lib_index(dirs):
    index = {}
    for directory in dirs:
        if not os.path.isdir(directory):
            raise OSError("base lib dir not found: %s" % directory)
        for dirpath, _dirnames, filenames in os.walk(directory):
            for filename in filenames:
                index.setdefault(filename, os.path.join(dirpath, filename))
    return index


def analyze(target, base_lib_dirs=()):
    """Analyze a zip or an extracted directory. Returns a plain dict."""
    tmp = None
    try:
        if os.path.isdir(target):
            root = target
        else:
            if not zipfile.is_zipfile(target):
                raise ValueError("not a zip file: %s" % target)
            tmp = tempfile.TemporaryDirectory(prefix="check-deps-")
            root = tmp.name
            with zipfile.ZipFile(target) as zf:
                for info in _safe_members(zf):
                    zf.extract(info, root)

        elves = _collect(root)

        bundled = {}
        for rel, elf in sorted(elves.items()):
            key = elf.soname or os.path.basename(rel)
            bundled.setdefault(key, rel)

        roots = []
        if "bin/chromium" in elves:
            roots = ["bin/chromium"]
        else:
            roots = sorted(rel for rel, elf in elves.items() if elf.soname is None)

        base_index = _base_lib_index(base_lib_dirs)

        satisfied, unsatisfied, needed_all = {}, [], set()
        dlopen_names, seen, queue = set(), set(), list(roots)
        while queue:
            rel = queue.pop(0)
            if rel in seen:
                continue
            seen.add(rel)
            elf = elves.get(rel)
            if elf is None:
                continue

            # DT_NEEDED has to resolve or the binary will not exec at all.
            for soname in elf.needed:
                needed_all.add(soname)
                if soname in bundled:
                    satisfied[soname] = {"source": "bundle", "path": bundled[soname]}
                    queue.append(bundled[soname])
                elif soname in base_index:
                    satisfied[soname] = {"source": "base-libs", "path": base_index[soname]}
                elif soname in BASE_SONAMES:
                    satisfied[soname] = {"source": "glibc", "path": None}
                else:
                    satisfied[soname] = {"source": "unsatisfied", "path": None}
                    if soname not in unsatisfied:
                        unsatisfied.append(soname)

            # A bundled lib that is only dlopen()ed still has its own DT_NEEDED,
            # so walk into it - otherwise libsoftokn3.so's deps go unchecked.
            names = scan_dlopen_names(elf.path)
            dlopen_names |= names
            for name in names:
                if name in bundled:
                    queue.append(bundled[name])

        dlopen_only = sorted(
            name for name in dlopen_names
            if name not in bundled and name not in BASE_SONAMES and name not in needed_all
        )

        referenced = set(needed_all) | dlopen_names
        # The entry binary has no SONAME, so it lands in `bundled` under its
        # basename - it is the root of the walk, not an unused library.
        referenced |= {os.path.basename(rel) for rel in roots}
        unused_bundled = sorted(name for name in bundled if name not in referenced)

        entry = roots[0] if roots else None
        entry_elf = elves.get(entry) if entry else None
        has_rpath = any(elf.rpath or elf.runpath for elf in elves.values())

        return {
            "target": target,
            "entry": entry,
            "entry_is_x86_64": bool(entry_elf and entry_elf.is_x86_64),
            "elf_count": len(elves),
            "has_rpath": has_rpath,
            "bundled": bundled,
            "roots": roots,
            "needed": sorted(needed_all),
            "satisfied": satisfied,
            "unsatisfied": sorted(unsatisfied),
            "dlopen_only": dlopen_only,
            "unused_bundled": unused_bundled,
        }
    finally:
        if tmp is not None:
            tmp.cleanup()


def _print_report(result):
    print("target: %s" % result["target"])
    print("entry:  %s%s" % (
        result["entry"],
        "" if result["entry_is_x86_64"] else "  (WARNING: not an x86-64 ELF)",
    ))
    print("elfs:   %d" % result["elf_count"])
    if not result["has_rpath"]:
        print("        no RPATH/RUNPATH in any bundled ELF - "
              "LD_LIBRARY_PATH must point at bin/lib")
    print("")

    print("bundled (%d):" % len(result["bundled"]))
    for soname, rel in sorted(result["bundled"].items()):
        print("  %-22s %s" % (soname, rel))
    print("")

    by_source = {}
    for soname, info in result["satisfied"].items():
        by_source.setdefault(info["source"], []).append(soname)

    print("required by DT_NEEDED (%d):" % len(result["needed"]))
    for source in ("bundle", "base-libs", "glibc", "unsatisfied"):
        names = sorted(by_source.get(source, []))
        if not names:
            continue
        label = {
            "bundle": "in the zip",
            "base-libs": "in --base-libs",
            "glibc": "glibc/libgcc, on any base image",
            "unsatisfied": "NOT PROVIDED",
        }[source]
        print("  %-34s %s" % (label + ":", ", ".join(names)))
    print("")

    if result["dlopen_only"]:
        print("loaded by name at runtime, not linked (dlopen) (%d):"
              % len(result["dlopen_only"]))
        print("  %s" % ", ".join(result["dlopen_only"]))
        print("  a missing one fails at runtime, not at exec time - this check cannot catch it")
        print("")

    if result["unused_bundled"]:
        print("bundled but not referenced by anything in the zip (%d):"
              % len(result["unused_bundled"]))
        print("  %s" % ", ".join(result["unused_bundled"]))
        print("")

    if result["unsatisfied"]:
        print("FAIL: %d soname(s) nothing in the zip provides: %s"
              % (len(result["unsatisfied"]), ", ".join(result["unsatisfied"])))
        print("the binary will not start: "
              "'error while loading shared libraries: %s'"
              % result["unsatisfied"][0])
    else:
        print("OK: every DT_NEEDED soname is provided")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check that the bundled Chromium's shared libraries resolve.")
    parser.add_argument("target", nargs="?", default="chromium-lambda.zip",
                        help="zip file or extracted directory (default: chromium-lambda.zip)")
    parser.add_argument("--base-libs", action="append", default=[], metavar="DIR",
                        help="directory of a base image's libraries to resolve against "
                             "(repeatable)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--report", action="store_true",
                        help="always exit 0, just print the report")
    args = parser.parse_args(argv)

    if not os.path.exists(args.target):
        sys.stderr.write("error: no such file or directory: %s\n" % args.target)
        return 2

    try:
        result = analyze(args.target, args.base_libs)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        _print_report(result)

    if args.report:
        return 0
    return 1 if result["unsatisfied"] else 0


if __name__ == "__main__":
    sys.exit(main())
