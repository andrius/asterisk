"""The support rule for Debian: Asterisk versions decide, the OS is secondary.

config/default-build-matrix.yml names the newest stable Debian. The build matrix
names the Debian of each version. Nothing else may carry its own list.
"""

import os
import subprocess
import sys

import yaml

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "lib"))

from template_generator import DRYTemplateGenerator  # noqa: E402


def _yaml(path):
    with open(os.path.join(ROOT, path)) as f:
        return yaml.safe_load(f)


STABLE = _yaml("config/default-build-matrix.yml")["default_matrix"]["distribution"]


def _active_debian_members():
    for build in _yaml("asterisk/supported-asterisk-builds.yml")["latest_builds"]:
        if build.get("deprecated_at"):
            continue
        for member in build.get("os_matrix") or []:
            if member["os"] == "debian":
                yield build["version"], member


class TestDistributionComesFromTheMatrix:
    def setup_method(self):
        self.generator = DRYTemplateGenerator(os.path.join(ROOT, "templates"))

    def test_known_version(self):
        members = {}
        for version, member in _active_debian_members():
            members.setdefault(version, member["distribution"])
        assert members
        got = {v: self.generator._determine_distribution(v) for v in members}
        assert got == members

    def test_unknown_version_gets_the_newest_stable_debian(self):
        assert self.generator._determine_distribution("16.99.0") == STABLE


class TestNewDebianStable:
    """scripts/check-debian-stable.sh opens one issue when Debian has a new stable."""

    def _run(self, tmp_path, codename, open_issue=""):
        release = tmp_path / "Release"
        release.write_text(f"Origin: Debian\nSuite: stable\n{codename}Date: x\n")
        gh = tmp_path / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/calls\n'
                      f'[ "$2" != list ] || printf "%s" "{open_issue}"\n')
        gh.chmod(0o755)
        result = subprocess.run(
            ["sh", os.path.join(ROOT, "scripts", "check-debian-stable.sh")],
            env={**os.environ, "PATH": f"{gh.parent}:{os.environ['PATH']}",
                 "DEBIAN_RELEASE_URL": release.as_uri()},
            capture_output=True, text=True)
        calls = tmp_path / "calls"
        return result, calls.read_text() if calls.exists() else ""

    def test_same_stable_opens_nothing(self, tmp_path):
        result, calls = self._run(tmp_path, f"Codename: {STABLE}\n")
        assert result.returncode == 0, result.stderr
        assert "issue create" not in calls

    def test_new_stable_opens_an_issue(self, tmp_path):
        result, calls = self._run(tmp_path, "Codename: duke\n")
        assert result.returncode == 0, result.stderr
        assert "issue create" in calls and "duke" in calls

    def test_open_issue_is_not_repeated(self, tmp_path):
        result, calls = self._run(tmp_path, "Codename: duke\n", open_issue="7")
        assert result.returncode == 0, result.stderr
        assert "issue list" in calls and "issue create" not in calls

    def test_unreadable_release_file_is_an_error(self, tmp_path):
        result, calls = self._run(tmp_path, "")
        assert result.returncode != 0
        assert "issue create" not in calls
