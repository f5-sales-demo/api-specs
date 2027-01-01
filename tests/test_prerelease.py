"""Verify prerelease publishing and same-input reuse without GitHub writes."""

from pathlib import Path

import pytest

from scripts import prerelease
from scripts.download import DEFAULT_METADATA_FILE, read_json, write_json

COMMIT = "a" * 40
SNAPSHOT = "b" * 64
TAG = "v2027.01.01-oas3.2.1-bbbbbbbbbbbb-aaaaaaaaaaaa"
REPOSITORY = "example/api-specs"


def test_retry_reuses_original_clock_and_raw_comparison_base(monkeypatch, tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    current = {
        "snapshot_sha256": SNAPSHOT,
        "spec_date": "2027.01.02",
        "spec_timestamp": "2027-01-02T14:15:16+00:00",
    }
    write_json(raw / DEFAULT_METADATA_FILE, current)
    prior = "v2026.12.30-oas3.2.1-cccccccccccc-dddddddddddd"
    candidates = [{"tag_name": TAG, "draft": False}, {"tag_name": prior, "draft": False}]
    monkeypatch.setattr(prerelease, "get_git_sha", lambda: COMMIT)
    monkeypatch.setattr(prerelease, "_listed_releases", lambda repo: candidates)
    verified = []

    def verify(repo: str, tag: str, download: Path, **kwargs):
        verified.append((tag, kwargs))
        if tag == TAG:
            return {
                "comparison_base_tag": prior,
                "snapshot_sha256": SNAPSHOT,
                "spec_date": "2027.01.01",
                "spec_timestamp": "2027-01-01T14:15:16+00:00",
            }
        return {"snapshot_sha256": "c" * 64}

    def prepare(raw_directory, output, previous_index, base_tag):
        assert base_tag == prior
        assert previous_index == tmp_path / "comparison-base/upstream"
        (output / "upstream").mkdir(parents=True)
        write_json(
            output / "upstream/snapshot.json", read_json(raw_directory / DEFAULT_METADATA_FILE)
        )

    monkeypatch.setattr(prerelease, "verify", verify)
    monkeypatch.setattr(prerelease, "prepare", prepare)
    result = prerelease.prepare_candidate(REPOSITORY, raw, tmp_path / "output", tmp_path)
    assert result == {"version": TAG[1:], "build_timestamp": "2027-01-01T14:15:16+00:00"}
    assert verified == [(TAG, {"expected_commit": COMMIT}), (prior, {})]


def test_publish_same_tag_verifies_without_writes(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        prerelease, "_listed_releases", lambda repo: [{"tag_name": TAG, "draft": False}]
    )
    calls = []

    def api(repo, endpoint):
        calls.append(endpoint)
        return {"tag_name": "v2027.01.01-1"}

    def verify(repo, tag, download, *, expected_commit, expected_assets):
        calls.append((repo, tag, expected_commit, expected_assets))

    def reject_write(*args):
        pytest.fail(f"unexpected GitHub mutation: {args}")

    monkeypatch.setattr(prerelease, "_api", api)
    monkeypatch.setattr(prerelease, "_gh", reject_write)
    monkeypatch.setattr(prerelease, "verify", verify)
    prerelease.publish(REPOSITORY, TAG, COMMIT, tmp_path, tmp_path)
    assert calls == ["releases/latest", (REPOSITORY, TAG, COMMIT, tmp_path), "releases/latest"]
    assert f"Reused {TAG}" in capsys.readouterr().out


def test_fresh_publish_passes_all_assets_to_github_cli_without_relisting(monkeypatch, tmp_path):
    monkeypatch.setattr(prerelease, "_api", lambda *_args: {"tag_name": "v2027.01.01-1"})
    lookups = []

    def release_list(repository):
        lookups.append(repository)
        return []

    commands = []
    monkeypatch.setattr(prerelease, "_listed_releases", release_list)
    monkeypatch.setattr(prerelease, "_gh", lambda *args: commands.append(args))
    monkeypatch.setattr(prerelease, "verify", lambda *_args, **_kwargs: None)

    prerelease.publish(REPOSITORY, TAG, COMMIT, tmp_path, tmp_path)

    assert lookups == [REPOSITORY]
    assert len(commands) == 1
    command = commands[0]
    assert command[:3] == ("release", "create", TAG)
    assert "--prerelease" in command and "--latest=false" in command and "--draft" not in command
    required = (f"api-specs-{TAG}.zip", "CHANGELOG.md", "upstream-index.zip")
    assert all(str(tmp_path / name) in command for name in required)
