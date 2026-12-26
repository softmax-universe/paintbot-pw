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

    # Docker takes the value bare or inside a matching pair of quotes.
    args = [match[2] for match in re.finditer(
        r"""^ARG\s+COGLET_REV=(["']?)(\S*?)\1\s*$""", files[DOCKERFILE], re.MULTILINE)]
    if len(args) != 1:
        raise ValueError(f"{DOCKERFILE}: expected one ARG COGLET_REV=..., found {len(args)}")
    revs[f"{DOCKERFILE} COGLET_REV"] = args[0]

    dependencies = tomllib.loads(files[CARGO_TOML]).get("dependencies", {})
    for name, spec in dependencies.items():
        if isinstance(spec, dict) and spec.get("git") == REPOSITORY:
            revs[f"{CARGO_TOML} {name}"] = spec.get("rev", "")
    if not any(place.startswith(CARGO_TOML) for place in revs):
        raise ValueError(f"{CARGO_TOML}: no dependency on {REPOSITORY}")

    for package in tomllib.loads(files[CARGO_LOCK]).get("package", []):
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
    """Runs on the repository's own files. The classes below run it again on other layouts.

    The mutations change the commit itself and leave the syntax around it alone, so they hold
    however the files are written.
    """

    def load_files(self):
        return read_files()

    def setUp(self):
        self.files = self.load_files()
        self.rev = coglet_revs(self.files)[f"{DOCKERFILE} COGLET_REV"]
        self.other = "0" * 40

    def assert_rejected(self, name, old, new, count=-1):
        """Change `old` in one file (every one, or the first `count`) and expect a failure."""
        self.assertIn(old, self.files[name])
        changed = {**self.files, name: self.files[name].replace(old, new, count)}
        with self.assertRaises(ValueError):
            check(changed)

    def assert_rejected_everywhere(self, new):
        """Put `new` where the commit is, in all three files, and expect a failure."""
        changed = {name: text.replace(self.rev, new) for name, text in self.files.items()}
        with self.assertRaises(ValueError):
            check(changed)

    def test_the_repository_names_one_commit(self):
        check(self.files)

    def test_dockerfile_differs(self):
        self.assert_rejected(DOCKERFILE, self.rev, self.other)

    def test_cargo_toml_differs(self):
        self.assert_rejected(CARGO_TOML, self.rev, self.other)

    def test_cargo_lock_differs(self):
        # One package of several is enough, in either half of its source.
        self.assert_rejected(CARGO_LOCK, f"?rev={self.rev}", f"?rev={self.other}", 1)
        self.assert_rejected(CARGO_LOCK, f"#{self.rev}", f"#{self.other}", 1)

    def test_a_commit_is_empty(self):
        self.assert_rejected(DOCKERFILE, self.rev, "")
        self.assert_rejected(CARGO_TOML, self.rev, "")
        self.assert_rejected(CARGO_LOCK, f"?rev={self.rev}", "?rev=", 1)
        self.assert_rejected(CARGO_LOCK, f"#{self.rev}", "#", 1)
        self.assert_rejected_everywhere("")

    def test_a_place_is_gone(self):
        self.assert_rejected(DOCKERFILE, "COGLET_REV=", "OTHER_REV=")
        self.assert_rejected(CARGO_TOML, REPOSITORY, "https://example.invalid/coglet")
        self.assert_rejected(CARGO_LOCK, REPOSITORY, "https://example.invalid/coglet")

    def test_a_file_is_empty(self):
        for name in self.files:
            with self.subTest(name), self.assertRaises(ValueError):
                check({**self.files, name: ""})

    def test_one_short_hash_everywhere(self):
        self.assert_rejected_everywhere(self.rev[:12])

    def test_a_branch_everywhere(self):
        self.assert_rejected_everywhere("main")


SHA = "0123456789abcdef" * 2 + "01234567"
INLINE = f'coglet-guest-rust = {{ git = "{REPOSITORY}", rev = "{SHA}" }}'


def written_as(arg=SHA, dependency=INLINE):
    """Small stand-ins for the three files, with the ARG value or the dependency as given."""
    return {
        DOCKERFILE: f"FROM scratch\nARG COGLET_REV={arg}\n",
        CARGO_TOML: f"[dependencies]\n{dependency}\n",
        CARGO_LOCK: "".join(
            f'[[package]]\nname = "{name}"\nsource = "git+{REPOSITORY}?rev={SHA}#{SHA}"\n'
            for name in ("coglet-guest-rust", "coglet-types")),
    }


class SwappedKeysTest(CogletRevTest):
    def load_files(self):
        return written_as(
            dependency=f'coglet-guest-rust = {{ rev = "{SHA}", git = "{REPOSITORY}" }}')


class DependencyTableTest(CogletRevTest):
    def load_files(self):
        return written_as(dependency=
                          f'[dependencies.coglet-guest-rust]\ngit = "{REPOSITORY}"\nrev = "{SHA}"')


class NoSpacesTest(CogletRevTest):
    def load_files(self):
        return written_as(dependency=f'coglet-guest-rust={{git="{REPOSITORY}",rev="{SHA}"}}')


class DoubleQuotedArgTest(CogletRevTest):
    def load_files(self):
        return written_as(arg=f'"{SHA}"')


class SingleQuotedArgTest(CogletRevTest):
    def load_files(self):
        return written_as(arg=f"'{SHA}'")


class RejectedSpellingTest(unittest.TestCase):
    def test_quotes_that_do_not_match(self):
        for arg in (f'"{SHA}', f'{SHA}"', f"\"{SHA}'", '""', "''"):
            with self.subTest(arg), self.assertRaises(ValueError):
                check(written_as(arg=arg))

    def test_a_dependency_without_a_rev(self):
        with self.assertRaises(ValueError):
            check(written_as(dependency=f'coglet-guest-rust = {{ git = "{REPOSITORY}" }}'))


if __name__ == "__main__":
    unittest.main()
