"""Prepare, publish, and verify immutable OpenAPI 3.2.1 prereleases."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

from scripts.download import DEFAULT_METADATA_FILE, read_json, sha256, write_json
from scripts.release import get_git_sha, parse_build_timestamp
from scripts.release_archive import MAX_ARCHIVE_FILES, PRERELEASE_VERSION
from scripts.upstream_history import INDEX_PATH, load_index, prepare
from scripts.verify_release import validate_tag_ref, verify_asset_bytes

REPORT = "CHANGELOG.md"
INDEX = "upstream-index.zip"
MAX_INDEX_BYTES = 200 * 1024 * 1024


def _gh(*args: str) -> str:
    return subprocess.check_output(["gh", *args], text=True)


def _api(repository: str, endpoint: str) -> dict:
    return json.loads(_gh("api", f"repos/{repository}/{endpoint}"))


def _listed_releases(repository: str) -> list[dict]:
    pages = json.loads(
        _gh("api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100")
    )
    return [release for page in pages for release in page]


def _asset_names(tag: str) -> list[str]:
    return [f"api-specs-{tag}.zip", REPORT, INDEX]


def _asset_metadata(release: dict, tag: str) -> dict[str, dict]:
    assets = release["assets"]
    entries = {asset["name"]: asset for asset in assets}
    if len(entries) != len(assets) or set(entries) - set(_asset_names(tag)):
        raise ValueError(f"{tag} has unexpected release assets")
    return entries


def _check_asset(asset: dict, content: bytes, repository: str, tag: str, name: str) -> None:
    if (
        asset["state"] != "uploaded"
        or asset["size"] != len(content)
        or asset.get("digest") != f"sha256:{sha256(content)}"
        or asset["browser_download_url"]
        != f"https://github.com/{repository}/releases/download/{tag}/{name}"
    ):
        raise ValueError(
            f"{tag} asset does not match GitHub's uploaded digest and identity: {name}"
        )


def _unpack_index(archive: Path, output: Path) -> dict:
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        names = {member.filename for member in members}
        if (
            len(names) != len(members)
            or not 1 < len(members) <= MAX_ARCHIVE_FILES
            or sum(member.file_size for member in members) > MAX_INDEX_BYTES
            or any(
                re.fullmatch(r"snapshot\.json|[a-z0-9-]+\.jsonl", name) is None for name in names
            )
        ):
            raise ValueError("comparison archive has an invalid inventory")
        output.mkdir()
        for member in members:
            (output / member.filename).write_bytes(bundle.read(member))
    return load_index(output)


def _write_index_archive(index: Path, destination: Path) -> None:
    load_index(index)
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for file in sorted(index.iterdir()):
            member = zipfile.ZipInfo(file.name)
            archive.writestr(member, file.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)


def _verify_attestation(repository: str, tag: str) -> None:
    for attempt in range(6):
        try:
            _gh("release", "verify", tag, "--repo", repository)
            return
        except subprocess.CalledProcessError:
            if attempt == 5:
                raise
            time.sleep(5)


def verify(
    repository: str,
    tag: str,
    download: Path,
    *,
    expected_commit: str | None = None,
    expected_assets: Path | None = None,
) -> dict:
    """Verify the exact immutable prerelease, every asset, and the bound source snapshot."""
    version = tag.removeprefix("v")
    if tag == version or PRERELEASE_VERSION.fullmatch(version) is None:
        raise ValueError("invalid OpenAPI 3.2.1 prerelease tag")
    _verify_attestation(repository, tag)
    release = _api(repository, f"releases/tags/{tag}")
    if (
        release["tag_name"] != tag
        or release["draft"] is not False
        or release["prerelease"] is not True
        or release["immutable"] is not True
        or not release["published_at"]
    ):
        raise ValueError(f"{tag} is not a published immutable prerelease")
    ref = _api(repository, f"git/ref/tags/{tag}")
    commit = expected_commit or ref["object"]["sha"]
    validate_tag_ref(ref, tag, commit)
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None or commit[:12] != version.rsplit("-", 1)[1]:
        raise ValueError(f"{tag} does not identify its source commit")

    names = _asset_names(tag)
    assets = _asset_metadata(release, tag)
    if set(assets) != set(names):
        raise ValueError(f"{tag} asset inventory is incomplete")
    download.mkdir()
    _gh("release", "download", tag, "--repo", repository, "--dir", str(download))
    for name in names:
        path = download / name
        content = path.read_bytes()
        _check_asset(assets[name], content, repository, tag, name)
        _gh("release", "verify-asset", tag, str(path), "--repo", repository)
        if expected_assets is not None and content != (expected_assets / name).read_bytes():
            raise ValueError(f"{tag} bytes differ from the verified candidate: {name}")

    zip_name = names[0]
    archive = verify_asset_bytes(
        (download / zip_name).read_bytes(),
        assets[zip_name]["digest"],
        expected_version=version,
        expected_commit=commit,
    )
    if archive.entries[REPORT] != (download / REPORT).read_bytes():
        raise ValueError(f"{tag} per-file report differs from the packaged report")
    index = _unpack_index(download / INDEX, download / "upstream")
    snapshot = index["snapshot_sha256"]
    if (
        archive.manifest["source_snapshot_sha256"] != snapshot
        or snapshot[:12] != version.rsplit("-", 2)[1]
        or parse_build_timestamp(index["spec_timestamp"]).isoformat()
        != archive.manifest["generated_at"]
    ):
        raise ValueError(f"{tag} comparison index differs from the release snapshot")
    print(f"Verified {tag} and {len(names)} attested assets. ZIP {assets[zip_name]['digest']}")
    return index


def prepare_candidate(repository: str, raw: Path, output: Path, scratch: Path) -> dict:
    """Seed raw history or compare against the latest verified prerelease."""
    commit = get_git_sha()
    metadata_path = raw / DEFAULT_METADATA_FILE
    current = read_json(metadata_path)
    base_index = INDEX_PATH
    base_tag = ""
    suffix = f"-{current['snapshot_sha256'][:12]}-{commit[:12]}"
    candidates = [
        entry
        for entry in _listed_releases(repository)
        if entry["tag_name"].startswith("v")
        and PRERELEASE_VERSION.fullmatch(entry["tag_name"][1:])
        and entry["draft"] is False
    ]
    exact = [entry["tag_name"] for entry in candidates if entry["tag_name"].endswith(suffix)]
    if len(exact) > 1:
        raise ValueError("multiple prereleases identify the same source and input snapshot")
    if exact:
        published = verify(repository, exact[0], scratch / "same-input", expected_commit=commit)
        if current["snapshot_sha256"] != published["snapshot_sha256"]:
            raise ValueError("existing prerelease identifies a different source snapshot")
        base_tag = published["comparison_base_tag"]
        current.update(spec_date=published["spec_date"], spec_timestamp=published["spec_timestamp"])
    elif candidates:
        latest = max(candidates, key=lambda entry: (entry["published_at"] or "", entry["id"]))
        base_tag = latest["tag_name"]

    if base_tag:
        verified_dir = scratch / "comparison-base"
        previous = verify(repository, base_tag, verified_dir)
        base_index = verified_dir / "upstream"
        if previous["snapshot_sha256"] == current["snapshot_sha256"]:
            current.update(
                spec_date=previous["spec_date"], spec_timestamp=previous["spec_timestamp"]
            )
    timestamp = parse_build_timestamp(current["spec_timestamp"])
    if timestamp.strftime("%Y.%m.%d") != current["spec_date"]:
        raise ValueError("source date does not match the build timestamp")
    version = f"{current['spec_date']}-oas3.2.1{suffix}"
    if exact and exact[0] != f"v{version}":
        raise ValueError("existing prerelease tag does not match its recorded metadata")

    write_json(metadata_path, current)
    prepare(raw, output, base_index, base_tag)
    index_path = output / "upstream" / "snapshot.json"
    index = read_json(index_path)
    write_json(index_path, {**index, "comparison_base_tag": base_tag})
    return {"version": version, "build_timestamp": timestamp.isoformat()}


def prepare_assets(tag: str, commit: str, candidate: Path, index: Path, output: Path) -> None:
    """Derive the report and comparison assets from the checked candidate."""
    name = _asset_names(tag)[0]
    content = (candidate / name).read_bytes()
    archive = verify_asset_bytes(
        content,
        f"sha256:{sha256(content)}",
        expected_version=tag[1:],
        expected_commit=commit,
    )
    metadata = load_index(index)
    if archive.manifest["source_snapshot_sha256"] != metadata["snapshot_sha256"]:
        raise ValueError("candidate ZIP and comparison index identify different snapshots")
    output.mkdir()
    (candidate / name).replace(output / name)
    (output / REPORT).write_bytes(archive.entries[REPORT])
    _write_index_archive(index, output / INDEX)


def publish(repository: str, tag: str, commit: str, assets: Path, scratch: Path) -> None:
    """Publish a verified candidate once and prove stable release selection is preserved."""
    latest_stable = _api(repository, "releases/latest")["tag_name"]
    matches = [entry for entry in _listed_releases(repository) if entry["tag_name"] == tag]
    if len(matches) > 1:
        raise ValueError(f"GitHub returned multiple releases for {tag}")
    if not matches:
        _gh(
            "release",
            "create",
            tag,
            "--repo",
            repository,
            "--target",
            commit,
            "--draft",
            "--prerelease",
            "--latest=false",
            "--title",
            f"F5 XC OpenAPI 3.2.1 prerelease {tag}",
            "--notes",
            "OpenAPI 3.2.1 domains and aggregate, with per-file validation and upstream comparison evidence.",
        )
        matches = [entry for entry in _listed_releases(repository) if entry["tag_name"] == tag]
        if len(matches) != 1:
            raise ValueError(f"could not resolve the newly created draft for {tag}")
    release = matches[0]
    if release["draft"]:
        if release["target_commitish"] != commit or release["prerelease"] is not True:
            raise ValueError(f"existing draft does not match the requested prerelease: {tag}")
        previous_assets = _asset_metadata(release, tag)
        for name in _asset_names(tag):
            path = assets / name
            if name in previous_assets:
                _check_asset(previous_assets[name], path.read_bytes(), repository, tag, name)
            else:
                _gh("release", "upload", tag, str(path), "--repo", repository)
        _gh(
            "release",
            "edit",
            tag,
            "--draft=false",
            "--prerelease",
            "--latest=false",
            "--repo",
            repository,
        )
        disposition = "Published"
    else:
        disposition = "Reused"
    verify(repository, tag, scratch / "verified", expected_commit=commit, expected_assets=assets)
    if _api(repository, "releases/latest")["tag_name"] != latest_stable:
        raise ValueError("the stable release endpoint changed during prerelease publication")
    print(f"{disposition} {tag}. Stable release endpoint still selects {latest_stable}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("prepare")
    capture.add_argument("--repository", required=True)
    capture.add_argument("--raw", type=Path, default=Path("specs/original"))
    capture.add_argument("--output", type=Path, required=True)
    capture.add_argument("--github-output", type=Path, required=True)
    stage = commands.add_parser("prepare-assets")
    stage.add_argument("--candidate", type=Path, required=True)
    stage.add_argument("--index", type=Path, required=True)
    stage.add_argument("--output", type=Path, required=True)
    for command in ("publish", "verify"):
        action = commands.add_parser(command)
        action.add_argument("--repository", required=True)
        if command == "publish":
            action.add_argument("--assets", type=Path, required=True)
        action.add_argument("--tag", required=True)
        action.add_argument("--commit")
    stage.add_argument("--tag", required=True)
    stage.add_argument("--commit", required=True)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="xc-prerelease-") as directory:
        scratch = Path(directory)
        if args.command == "prepare":
            outputs = prepare_candidate(args.repository, args.raw, args.output, scratch)
            with args.github_output.open("a") as stream:
                for key, value in outputs.items():
                    print(f"{key}={value}", file=stream)
        elif args.command == "prepare-assets":
            prepare_assets(args.tag, args.commit, args.candidate, args.index, args.output)
        elif args.command == "publish":
            if not args.commit:
                parser.error("publish requires --commit")
            publish(args.repository, args.tag, args.commit, args.assets, scratch)
        else:
            verify(args.repository, args.tag, scratch / "verified", expected_commit=args.commit)


if __name__ == "__main__":
    main()
