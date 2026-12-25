"""The manifest publish step survives a temporary registry error.

Regression test for the 2026-12-24 certified batch: one "blob upload unknown
to registry" from Docker Hub failed the merge job, so none of the 22.8-cert6
tags were published although both architectures had been built.

The step's script is taken from the workflow file and run with stub `docker`
and `sleep` commands, so the test follows the workflow as it is.
"""

import os
import subprocess

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "build-single-image.yml")

# Fails the first $FAILURES calls, then succeeds; logs the tag of every call.
DOCKER_STUB = """#!/bin/bash
echo "$5" >> "$CALLS"
[ "$(wc -l < "$CALLS")" -gt "$FAILURES" ]
"""


def _publish_script():
    with open(WORKFLOW) as f:
        steps = yaml.safe_load(f)["jobs"]["merge"]["steps"]
    script = next(
        s["run"] for s in steps if s.get("name") == "Create multi-platform manifests"
    )
    return script.replace(
        "${{ needs.validate-and-prepare.outputs.final_tags }}", "repo:one,repo:two"
    ).replace("${{ steps.digest-list.outputs.digest_images }}", "repo@sha256:a repo@sha256:b")


def _publish(tmp_path, failures):
    for name, body in (("docker", DOCKER_STUB), ("sleep", "#!/bin/bash\n")):
        stub = tmp_path / name
        stub.write_text(body)
        stub.chmod(0o755)
    calls = tmp_path / "calls"
    calls.touch()
    # GitHub runs a step without an explicit shell as `bash -e`.
    result = subprocess.run(
        ["bash", "-e", "-c", _publish_script()],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "FAILURES": str(failures),
        },
        capture_output=True,
        text=True,
    )
    return result, calls.read_text().split()


@pytest.mark.parametrize(
    "failures, expected_calls",
    [
        (0, ["repo:one", "repo:two"]),
        (2, ["repo:one"] * 3 + ["repo:two"]),
    ],
)
def test_every_tag_is_published_after_temporary_errors(tmp_path, failures, expected_calls):
    result, calls = _publish(tmp_path, failures)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls == expected_calls


def test_permanent_error_still_fails_the_job(tmp_path):
    result, calls = _publish(tmp_path, failures=99)
    assert result.returncode != 0
    assert calls == ["repo:one"] * 3
    assert "Created multi-platform manifest" not in result.stdout
