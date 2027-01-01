"""Guards for the OpenAPI 3.2.1 prerelease workflow."""

import json
import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
WORKFLOW = ROOT / ".github/workflows/validate-and-release.yml"


def _step(job, name):
    return next(step for step in job["steps"] if step["name"] == name)


def test_default_preview_builds_and_compares_two_independent_candidates():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow[True] == {
        "workflow_dispatch": {
            "inputs": {
                "preview": {
                    "description": "Validate and build without opening PRs or publishing a release",
                    "type": "boolean",
                    "default": True,
                }
            }
        }
    }
    jobs = workflow["jobs"]
    assert set(jobs) == {
        "validate",
        "build-release-candidate",
        "compare-candidates",
        "release",
        "failure-tracker",
    }
    build = jobs["build-release-candidate"]
    assert build["needs"] == "validate"
    assert build["strategy"]["matrix"]["candidate"] == ["one", "two"]
    command = _step(build, "Build release candidate")["run"]
    assert "uv run --isolated --frozen python -m scripts.release" in command
    assert '--build-timestamp "${BUILD_TIMESTAMP}"' in command
    assert "--source-inventory reports/source_inventory.json" in command
    compare = jobs["compare-candidates"]
    assert compare["needs"] == ["validate", "build-release-candidate"]
    command = _step(compare, "Compare independent release candidates")["run"]
    assert "cmp" in command and "candidate-one" in command and "candidate-two" in command
    assert (
        "scripts.prerelease prepare-assets"
        in _step(compare, "Assemble exact publication assets")["run"]
    )


def test_publication_requires_main_immutable_releases_and_verified_artifacts():
    release = yaml.safe_load(WORKFLOW.read_text())["jobs"]["release"]
    assert release["needs"] == ["validate", "compare-candidates"]
    assert "github.ref == 'refs/heads/main' && !inputs.preview" in release["if"]
    assert release["environment"] == "repository-settings"
    assert release["permissions"] == {"contents": "write"}
    check = _step(release, "Require immutable releases setting")
    publish = _step(release, "Publish or reuse the immutable prerelease and verify all assets")
    assert release["steps"].index(check) < release["steps"].index(publish)
    assert "immutable-releases" in check["run"]
    assert ".enabled == true" in check["run"]
    assert "scripts.prerelease publish" in publish["run"]
    assert '--commit "$GITHUB_SHA"' in publish["run"]


def test_release_uses_offline_validation_and_scans_examples_before_packaging():
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["validate"]
    assert (
        "scripts.prerelease prepare" in _step(job, "Compare raw Swagger before conversion")["run"]
    )
    names = [step["name"] for step in job["steps"]]
    assert names.index("Write offline validation report") < names.index(
        "Reconcile specs and apply fixes"
    )
    assert names.index("Reconcile specs and apply fixes") < names.index(
        "Identifier example release gate"
    )
    workflow_text = WORKFLOW.read_text()
    assert "scripts.example_identifier_safety" in workflow_text
    assert "F5XC_API_TOKEN" not in workflow_text
    for profile in (
        "download",
        "transform",
        "spectral-discovery",
        "reconciliation",
        "release-packaging",
    ):
        assert f"--name {profile}" in workflow_text
    assert "scripts.upstream_history prune-cache" in workflow_text


def test_tools_are_locked_and_actions_use_pinned_commits():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    tests = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
    python = (ROOT / ".python-version").read_text().strip()
    assert workflow["env"]["PYTHON_VERSION"] == tests["env"]["PYTHON_VERSION"] == python
    assert workflow["env"]["UV_VERSION"] == tests["env"]["UV_VERSION"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    assert (
        next(package for package in lock["package"] if package["name"] == "openapi-spec-validator")[
            "version"
        ]
        == "0.9.0"
    )
    npm_lock = json.loads((ROOT / "package-lock.json").read_text())["packages"]
    assert npm_lock["node_modules/@stoplight/spectral-rulesets"]["version"] == "1.23.1"
    assert npm_lock["node_modules/@stoplight/spectral-formats"]["version"] == "1.9.0"
    assert npm_lock["node_modules/fast-uri"]["version"] == "3.1.7"
    for job in workflow["jobs"].values():
        assert job["runs-on"] == "managed-socketless"
        for step in job["steps"]:
            if "uses" in step:
                assert re.search(r"@[a-f0-9]{40}$", step["uses"])
            if step.get("name") == "Checkout":
                assert step["with"]["persist-credentials"] is False
