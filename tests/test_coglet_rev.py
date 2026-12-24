"""The Coglet commit is written in three places, and all three must name the same one.

The game image builds libcoglet_seat.so from COGLET_REV (coworld/paintbot/Dockerfile), while the
starter Coglet is built from the rev in coglet-starter/Cargo.toml as locked in its Cargo.lock.
Pull request checks don't build the image, so without this test a mismatch shows up only when a
merge deploys. It reads the three files and needs no network, Rust or Docker.
"""

import re
import tomllib
import unittest
from pathlib import Path

PAINTBOT = Path(__file__).resolve().parents[1] / "coworld" / "paintbot"
DOCKERFILE = "Dockerfile"
CARGO_TOML = "coglet-starter/Cargo.toml"
CARGO_LOCK = "coglet-starter/Cargo.lock"
REPOSITORY = "https://github.com/softmax-universe/coglet"


def coglet_revs(files):
    """Every place that names a Coglet commit, as {place: commit}. `files` maps path to text."""
    revs = {}

    args = re.findall(r"^ARG\s+COGLET_REV=(\S*)\s*$", files[DOCKERFILE], re.MULTILINE)
    if len(args) != 1:
        raise ValueError(f"{DOCKERFILE}: expected one ARG COGLET_REV=..., found {len(args)}")
    revs[f"{DOCKERFILE} COGLET_REV"] = args[0]

    dependencies = tomllib.loads(files[CARGO_TOML])["dependencies"]
    for name, spec in dependencies.items():
        if isinstance(spec, dict) and spec.get("git") == REPOSITORY:
            revs[f"{CARGO_TOML} {name}"] = spec.get("rev", "")
    if not any(place.startswith(CARGO_TOML) for place in revs):
        raise ValueError(f"{CARGO_TOML}: no dependency on {REPOSITORY}")

    for package in tomllib.loads(files[CARGO_LOCK])["package"]:
        source = package.get("source", "")
        if source.startswith(f"git+{REPOSITORY}"):
            # git+<repository>?rev=<asked for>#<resolved commit>
            asked, _, resolved = source.partition("#")
            place = f"{CARGO_LOCK} {package['name']}"
            revs[f"{place} ?rev"] = asked.partition("?rev=")[2]
            revs[f"{place} #commit"] = resolved
    if not any(place.startswith(CARGO_LOCK) for place in revs):
        raise ValueError(f"{CARGO_LOCK}: no package from {REPOSITORY}")

    return revs


def check(files):
    """Raise ValueError unless every place names the same full commit."""
    revs = coglet_revs(files)
    listing = "".join(f"\n  {place}: {rev or '(none)'}" for place, rev in revs.items())
    if len(set(revs.values())) != 1:
        raise ValueError(f"the Coglet commits differ:{listing}")
    if not re.fullmatch(r"[0-9a-f]{40}", next(iter(revs.values()))):
        raise ValueError(f"the Coglet commit is not a full commit hash:{listing}")


def read_files():
    return {name: (PAINTBOT / name).read_text(encoding="utf-8")
            for name in (DOCKERFILE, CARGO_TOML, CARGO_LOCK)}


class CogletRevTest(unittest.TestCase):
    def setUp(self):
        self.files = read_files()
        self.rev = coglet_revs(self.files)[f"{DOCKERFILE} COGLET_REV"]
        self.other = "0" * 40

    def assert_rejected(self, name, old, new):
        """Change the first `old` in one file and expect the check to fail."""
        self.assertIn(old, self.files[name])
        changed = {**self.files, name: self.files[name].replace(old, new, 1)}
        with self.assertRaises(ValueError):
            check(changed)

    def test_the_repository_names_one_commit(self):
        check(self.files)

    def test_dockerfile_differs(self):
        self.assert_rejected(DOCKERFILE, f"COGLET_REV={self.rev}", f"COGLET_REV={self.other}")

    def test_cargo_toml_differs(self):
        self.assert_rejected(CARGO_TOML, f'rev = "{self.rev}"', f'rev = "{self.other}"')

    def test_cargo_lock_differs(self):
        # One package of several is enough, in either half of its source.
        self.assert_rejected(CARGO_LOCK, f"?rev={self.rev}", f"?rev={self.other}")
        self.assert_rejected(CARGO_LOCK, f"#{self.rev}", f"#{self.other}")

    def test_a_place_is_gone(self):
        self.assert_rejected(DOCKERFILE, "ARG COGLET_REV=", "ARG OTHER_REV=")
        self.assert_rejected(CARGO_TOML, f', rev = "{self.rev}"', "")
        self.assert_rejected(CARGO_TOML, REPOSITORY, "https://example.invalid/coglet")

    def test_one_short_hash_everywhere(self):
        short = {name: text.replace(self.rev, self.rev[:12]) for name, text in self.files.items()}
        with self.assertRaises(ValueError):
            check(short)


if __name__ == "__main__":
    unittest.main()
