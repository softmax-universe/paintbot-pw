"""Staging for Coglet policies: a ZIP of the directory `coglet build` writes."""

import io
import json
import resource
import subprocess
import sys
import zipfile

LIMITS = {
    "step.wasm": 4 * 1024 * 1024,  # the limit of `coglet build` and of the engine's library
    "manifest.json": 64 * 1024,
    "provenance.cbor": 64 * 1024,  # accepted because `coglet build` writes it; not used
}
MAX_PACKAGE = 5 * 1024 * 1024
REQUIRED = {"step.wasm", "manifest.json"}
CHECK_CPU_SECONDS = 3  # an ordinary Coglet takes about 0.2
CHECK_DATA_BYTES = 1024 * 1024 * 1024  # and 35 MB
CHECK_WALL_SECONDS = 20


class CogletRejected(ValueError):
    """The package cannot be seated; the message is player-facing."""


def is_coglet_package(data):
    """Whether a ZIP is meant as a Coglet. Neural BASIC packages never hold a step.wasm. A ZIP that
    is too large for one is not opened: listing a hostile one takes long."""
    if len(data) > MAX_PACKAGE:
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return "step.wasm" in archive.namelist()
    except zipfile.BadZipFile:
        return False


def stage_coglet(data, source):
    """Write the module and manifest beside the seat's `source`, where the engine looks for them
    (coglet_seat.nim). The engine reports a module it cannot load in the seat's own log."""
    files = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if len(set(names)) != len(names) or not REQUIRED <= set(names) <= set(LIMITS):
            raise CogletRejected("a Coglet package holds step.wasm and manifest.json at its top level")
        for entry in entries:
            limit = LIMITS[entry.filename]
            if entry.flag_bits & 1:
                raise CogletRejected(f"{entry.filename} is encrypted")
            with archive.open(entry) as stream:
                files[entry.filename] = stream.read(limit + 1)
            if len(files[entry.filename]) > limit:
                raise CogletRejected(f"{entry.filename} exceeds {limit // 1024} KiB")
    if not files["step.wasm"].startswith(b"\0asm"):
        raise CogletRejected("step.wasm is not a WebAssembly module")
    try:
        json.loads(files["manifest.json"])
    except ValueError:
        raise CogletRejected("manifest.json is not JSON") from None
    source.with_name(source.name + ".step.wasm").write_bytes(files["step.wasm"])
    source.with_name(source.name + ".coglet.json").write_bytes(files["manifest.json"])


def _limit_check():
    resource.setrlimit(resource.RLIMIT_CPU, (CHECK_CPU_SECONDS, CHECK_CPU_SECONDS))
    if sys.platform == "linux":  # macOS, where only tests run this, refuses the limit
        resource.setrlimit(resource.RLIMIT_DATA, (CHECK_DATA_BYTES, CHECK_DATA_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def coglet_problem(engine, source):
    """Load the Coglet staged beside `source` once in a process of its own, and return why it cannot
    be seated or None. Compiling a hostile module can take minutes or exhaust memory, which would
    end the match for every seat."""
    slow = "step.wasm takes too much time or memory to compile"
    try:
        check = subprocess.run(
            [engine, f"--check-coglet:{source}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=CHECK_WALL_SECONDS,
            preexec_fn=_limit_check,
        )
    except subprocess.TimeoutExpired:
        return slow
    if check.returncode < 0:
        return slow
    if check.returncode != 0:
        return check.stdout.decode(errors="replace").strip()[:1000] or "the Coglet cannot be loaded"
    return None
