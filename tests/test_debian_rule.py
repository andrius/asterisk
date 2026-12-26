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

from dockerfile_generator import DockerfileGenerator  # noqa: E402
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


def test_older_debian_has_a_reason():
    """forky is an early check of the next Debian; everything else is older."""
    members = list(_active_debian_members())
    assert any(m["distribution"] == STABLE for _, m in members)
    assert [(v, m["distribution"]) for v, m in members
            if m["distribution"] not in (STABLE, "forky") and not m.get("reason")] == []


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


class TestBuildSettingsFromTheMatrix:
    """Old code needs compiler flags on a new Debian; they sit next to its name."""

    def _render(self, tmp_path, version, **settings):
        matrix = tmp_path / "builds.yml"
        matrix.write_text(yaml.safe_dump({"latest_builds": [{
            "version": version,
            "os_matrix": [{"os": "debian", "distribution": STABLE,
                           "architectures": ["amd64"], **settings}],
        }]}))
        generator = DRYTemplateGenerator(os.path.join(ROOT, "templates"))
        generator.supported_builds_file = str(matrix)
        config = tmp_path / "config.yml"
        config.write_text(yaml.safe_dump(generator.generate_config(version, STABLE), sort_keys=False))
        templates = os.path.join(ROOT, "templates")
        return (DockerfileGenerator(os.path.join(templates, "dockerfile"), None)
                .generate_dockerfile(str(config), format_dockerfile=False),
                DockerfileGenerator(templates, None).generate_build_script(str(config)))

    def test_without_settings_nothing_changes(self, tmp_path):
        for version in ("16.30.1", "10.12.4"):
            dockerfile, build = self._render(tmp_path, version)
            assert "ENV CC=" not in dockerfile
            assert "libltdl-dev" not in dockerfile
            assert "--enable BETTER_BACKTRACES" in build

    def test_settings_reach_the_build(self, tmp_path):
        for version in ("16.30.1", "11.25.3", "10.12.4", "1.4.44"):
            dockerfile, build = self._render(
                tmp_path, version, cc="gcc -fpermissive -DA=B",
                build_packages=["libltdl-dev"], better_backtraces=False)
            builder, runtime = dockerfile.split("STAGE 2", 1)
            assert 'ENV CC="gcc -fpermissive -DA=B"' in builder
            assert builder.index("ENV CC=") < builder.index("./build.sh")
            assert "libltdl-dev" in builder and "libltdl-dev" not in runtime
            assert "menuselect --disable-category MENUSELECT_MOH" in build
            assert "--enable BETTER_BACKTRACES" not in build
