"""Staging for Coglet policies: a ZIP of the directory `coglet build` writes."""

import io
import json
import zipfile

LIMITS = {
    "step.wasm": 4 * 1024 * 1024,  # the limit of `coglet build` and of the engine's library
    "manifest.json": 64 * 1024,
    "provenance.cbor": 64 * 1024,  # accepted because `coglet build` writes it; not used
}
REQUIRED = {"step.wasm", "manifest.json"}


class CogletRejected(ValueError):
    """The package cannot be seated; the message is player-facing."""


def is_coglet_package(data):
    """Whether a ZIP is meant as a Coglet. Neural BASIC packages never hold a step.wasm."""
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
