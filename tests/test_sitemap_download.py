"""Test discovery, snapshot identity, and verified HTTP caching."""

from pathlib import Path

import pytest

from scripts.download import SITEMAP_URL, FetchResult, refresh
from scripts.utils.strict_data import strict_json_loads

PAGE = "https://docs.f5.com/api/distributed-cloud/"
FILES = "https://docs.f5.com/specs/xc/"
A = b'{"swagger":"2.0","info":{"title":"A","version":""},"paths":{}}'
B = A.replace(b'"A"', b'"B"')


def sources(pages, bodies):
    sitemap = "<urlset>" + "".join(f"<url><loc>{PAGE}{slug}/</loc></url>" for slug in pages)
    return {
        SITEMAP_URL: (sitemap + "</urlset>").encode(),
        **{
            f"{PAGE}{slug}/": f'<script>const page = {{"specUrl":"/specs/xc/{name}"}}</script>'.encode()
            for slug, name in pages.items()
        },
        **{FILES + name: value for name, value in bodies.items()},
    }


class Fetch:
    def __init__(self, documents):
        self.documents = documents
        self.conditional = []
        self.fail = set()

    def __call__(self, url, headers):
        if url in self.fail:
            raise ValueError(f"failed {url}")
        if headers:
            self.conditional.append(url)
            return FetchResult(None, {})
        return FetchResult(self.documents[url], {"ETag": '"version"'})


def test_refresh_caches_verified_bodies_and_ignores_header_churn(tmp_path: Path):
    upstream = Fetch(sources({"a": "a.json", "b": "b.json"}, {"a.json": A, "b.json": B}))
    original = tmp_path / "original"
    first = refresh(original, fetch=upstream)
    second = refresh(original, fetch=upstream)
    assert set(upstream.conditional) == {FILES + "a.json", FILES + "b.json"}
    assert first == second
    upstream.conditional.clear()
    (original / "a.json").write_bytes(B)
    assert refresh(original, fetch=upstream) == first
    assert upstream.conditional == [FILES + "b.json"]
    assert (original / "a.json").read_bytes() == A


def test_refresh_tracks_bytes_rename_and_membership_and_rolls_back_failed_run(tmp_path: Path):
    original = tmp_path / "original"
    first = refresh(original, fetch=Fetch(sources({"a": "a.json"}, {"a.json": A})))
    second = refresh(
        original, fetch=Fetch(sources({"a": "a.json"}, {"a.json": A + b"\n"})), force=True
    )
    assert first["snapshot_sha256"] != second["snapshot_sha256"]
    upstream = Fetch(
        sources({"a": "renamed.json", "b": "b.json"}, {"renamed.json": A + b"\n", "b.json": B})
    )
    third = refresh(original, fetch=upstream)
    assert second["snapshot_sha256"] != third["snapshot_sha256"]
    assert not (original / "a.json").exists()
    assert {path.name for path in original.glob("[!.]*.json")} == {"renamed.json", "b.json"}
    upstream.documents = sources({"b": "b.json"}, {"b.json": B})
    upstream.fail.add(FILES + "b.json")
    with pytest.raises(ValueError, match="b.json"):
        refresh(original, fetch=upstream)
    assert (original / "renamed.json").is_file()
    assert (
        strict_json_loads((original / ".spec_metadata.json").read_bytes(), "metadata")[
            "snapshot_sha256"
        ]
        == third["snapshot_sha256"]
    )
    upstream.fail.clear()
    fourth = refresh(original, fetch=upstream)
    assert fourth["snapshot_sha256"] != third["snapshot_sha256"]
    assert not (original / "renamed.json").exists()


def test_refresh_rejects_malformed_or_duplicate_discovery(tmp_path: Path):
    upstream = Fetch(sources({"a": "a.json", "b": "a.json"}, {"a.json": A}))
    with pytest.raises(ValueError, match=r"b/.*a.json"):
        refresh(tmp_path / "original", fetch=upstream)
    upstream.documents = sources({"a": "a.json"}, {"a.json": b'{"swagger":"2.0","paths":[]}'})
    with pytest.raises(ValueError, match="a.json"):
        refresh(tmp_path / "original", fetch=upstream)


def test_refresh_preserves_files_outside_a_managed_download(tmp_path: Path):
    unrelated = tmp_path / "notes.txt"
    unrelated.write_text("Keep this file.\n")
    with pytest.raises(ValueError, match="outside the download snapshot"):
        refresh(tmp_path, fetch=Fetch({}))
    assert unrelated.read_text() == "Keep this file.\n"
