"""Refresh F5 XC Swagger files from the API reference sitemap."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin
from xml.etree import ElementTree

import requests
import yaml

from .utils.strict_data import canonical_json_bytes, strict_json_loads

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

SITEMAP_URL = "https://docs.f5.com/sitemap.xml"
PAGE_PATTERN = re.compile(r"https://docs\.f5\.com/api/distributed-cloud/([a-z0-9-]+)/")
FILE_PATTERN = re.compile(r"https://docs\.f5\.com/specs/xc/([A-Za-z0-9][A-Za-z0-9._-]*\.json)")
SPEC_URL = re.compile(r"""\bspecUrl\s*(?:=|["']?\s*:)\s*["']([^"']+)["']""")
DEFAULT_METADATA_FILE = ".spec_metadata.json"
CACHE_FILE = ".source_cache.json"
MAX_BYTES = 16 * 1024 * 1024
MAX_WORKERS = 3
HTTP_OK = 200
HTTP_NOT_MODIFIED = 304
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


@dataclass(frozen=True)
class FetchResult:
    """Response bytes and HTTP validators. A missing body denotes HTTP 304."""

    body: bytes | None
    headers: Mapping[str, str]


type Fetcher = Callable[[str, Mapping[str, str]], FetchResult]


def read_json(path: Path) -> Any:
    """Read a pipeline JSON document."""
    return strict_json_loads(path.read_bytes(), str(path))


def write_json(path: Path, value: Any) -> None:
    """Write deterministic, newline-terminated JSON."""
    path.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def sha256(content: bytes) -> str:
    """Hash the exact upstream bytes."""
    return hashlib.sha256(content).hexdigest()


def _retry_delay(value: str, attempt: int) -> float:
    try:
        delay = float(value)
    except ValueError:
        try:
            delay = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except ValueError, TypeError, OverflowError:
            delay = 2**attempt
    return max(0, min(delay, 15))


def fetch_url(url: str, headers: Mapping[str, str]) -> FetchResult:
    """Fetch a bounded HTTPS response with retry on transient failures."""
    for attempt in range(4):
        retry_after = ""
        try:
            with requests.get(
                url, headers=headers, timeout=(10, 30), allow_redirects=False, stream=True
            ) as response:
                status = response.status_code
                if status == HTTP_NOT_MODIFIED:
                    return FetchResult(None, response.headers)
                if status == HTTP_OK:
                    body = bytearray()
                    for chunk in response.iter_content(65536):
                        body.extend(chunk)
                        if len(body) > MAX_BYTES:
                            raise ValueError(f"{url}: response exceeds {MAX_BYTES} bytes")
                    return FetchResult(bytes(body), response.headers)
                if status not in RETRYABLE_STATUS or attempt == 3:
                    raise ValueError(f"{url}: HTTP {status}")
                retry_after = response.headers.get("Retry-After", "")
        except requests.RequestException as error:
            if attempt == 3:
                raise ValueError(f"{url}: HTTP request failed ({type(error).__name__})") from error
        time.sleep(_retry_delay(retry_after, attempt))
    raise AssertionError("HTTP retry loop exhausted")


def discover_pages(body: bytes) -> dict[str, str]:
    """Extract canonical XC API reference pages from the sitemap."""
    try:
        xml = body.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{SITEMAP_URL}: sitemap is not UTF-8") from error
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.IGNORECASE):
        raise ValueError(f"{SITEMAP_URL}: sitemap contains a DTD")
    try:
        root = ElementTree.fromstring(xml)  # nosec B314: DTD and entity declarations are rejected above
    except ElementTree.ParseError as error:
        raise ValueError(f"{SITEMAP_URL}: invalid sitemap XML") from error
    pages = {
        match[1]: match[0]
        for element in root.findall("./{*}url/{*}loc")
        if (match := PAGE_PATTERN.fullmatch((element.text or "").strip()))
    }
    if not pages:
        raise ValueError(f"{SITEMAP_URL}: no XC API reference pages")
    return dict(sorted(pages.items()))


def _unconditional(url: str, fetch: Fetcher) -> bytes:
    result = fetch(url, {})
    if result.body is None:
        raise ValueError(f"{url}: unexpected HTTP 304 without a verified body")
    return result.body


def _resolve(page: str, fetch: Fetcher) -> tuple[str, str]:
    try:
        html = _unconditional(page, fetch).decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{page}: reference page is not UTF-8") from error
    matches = {urljoin(page, match) for match in SPEC_URL.findall(html)}
    if len(matches) != 1:
        raise ValueError(f"{page}: expected one distinct specUrl, found {len(matches)}")
    url = matches.pop()
    filename = FILE_PATTERN.fullmatch(url)
    if filename is None:
        raise ValueError(f"{page}: specUrl outside the F5 XC spec directory")
    return url, filename[1]


def _download_file(
    page: str,
    url: str,
    filename: str,
    original: Path,
    staging: Path,
    cached: dict,
    fetch: Fetcher,
) -> tuple[dict, dict]:
    headers = {}
    old_body = None
    if cached.get("filename") == filename and (original / filename).is_file():
        body = (original / filename).read_bytes()
        if sha256(body) == cached.get("sha256"):
            old_body = body
            for source, conditional in (
                ("ETag", "If-None-Match"),
                ("Last-Modified", "If-Modified-Since"),
            ):
                if cached.get(source):
                    headers[conditional] = cached[source]

    result = fetch(url, headers)
    content = result.body
    if content is None:
        if not headers or old_body is None:
            raise ValueError(f"{url}: HTTP 304 without a verified body")
        content = old_body

    document = strict_json_loads(content, url)
    if (
        not isinstance(document, dict)
        or document.get("swagger") != "2.0"
        or not isinstance(document.get("info"), dict)
        or not isinstance(document.get("paths"), dict)
    ):
        raise ValueError(f"{url}: expected a Swagger 2.0 document with info and paths")

    (staging / filename).write_bytes(content)
    entry = {
        "page_url": page,
        "spec_url": url,
        "filename": filename,
        "sha256": sha256(content),
    }
    validators = {
        header: result.headers.get(header) or (cached.get(header) if result.body is None else None)
        for header in ("ETag", "Last-Modified")
    }
    return entry, {"filename": filename, "sha256": entry["sha256"], **validators}


def snapshot_digest(entries: dict[str, dict]) -> str:
    """Fingerprint sorted slug, filename and byte-hash triples."""
    rows = [[slug, entry["filename"], entry["sha256"]] for slug, entry in sorted(entries.items())]
    return sha256(canonical_json_bytes(rows))


def _read_cache(path: Path) -> dict:
    if path.is_file():
        try:
            value = read_json(path)
            if isinstance(value, dict):
                return value
        except ValueError:
            pass  # A disposable cache can always be rebuilt.
    return {}


def _collect(original: Path, staging: Path, fetch: Fetcher, force: bool) -> dict[str, dict]:
    pages = discover_pages(_unconditional(SITEMAP_URL, fetch))
    cache = {} if force else _read_cache(original / CACHE_FILE)
    entries = {}
    validators = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as workers:
        resolved = list(workers.map(lambda page: _resolve(page, fetch), pages.values()))
        filenames: set[str] = set()
        candidates = {}
        for page, (url, filename) in zip(pages.values(), resolved, strict=True):
            if filename in filenames:
                raise ValueError(f"{page}: duplicate spec filename {url}")
            filenames.add(filename)
        for (slug, page), (url, filename) in zip(pages.items(), resolved, strict=True):
            prior = cache.get(url)
            future = workers.submit(
                _download_file,
                page,
                url,
                filename,
                original,
                staging,
                prior if isinstance(prior, dict) else {},
                fetch,
            )
            candidates[future] = slug
        try:
            for future in as_completed(candidates):
                entry, validator = future.result()
                entries[candidates[future]] = entry
                validators[entry["spec_url"]] = validator
        finally:
            for future in candidates:
                future.cancel()
    write_json(staging / CACHE_FILE, validators)
    return entries


def _require_download_directory(directory: Path) -> None:
    if not directory.exists():
        return
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"{directory}: expected a download directory")
    metadata = _read_cache(directory / DEFAULT_METADATA_FILE)
    allowed = {CACHE_FILE, DEFAULT_METADATA_FILE}
    if isinstance(metadata.get("sources"), dict):
        allowed.update(entry["filename"] for entry in metadata["sources"].values())
    elif metadata.get("archive_sha256"):
        allowed.update(path.name for path in directory.glob("docs-cloud-f5-com.*.ves-swagger.json"))
    if any(
        path.name not in allowed or path.is_symlink() or not path.is_file()
        for path in directory.iterdir()
    ):
        raise ValueError(f"{directory}: contains files outside the download snapshot")


def refresh(
    output: Path,
    *,
    fetch: Fetcher = fetch_url,
    force: bool = False,
    previous: Path | None = None,
) -> dict:
    """Replace a complete snapshot only after every page and JSON file validates."""
    output = output.absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    # Serialize local consumers sharing an output parent without leaving a lock file.
    descriptor = os.open(output.parent, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        _require_download_directory(output)
        with tempfile.TemporaryDirectory(prefix=".xc-refresh-", dir=output.parent) as workspace:
            staging = Path(workspace) / "next"
            staging.mkdir()
            entries = _collect(output, staging, fetch, force)
            digest = snapshot_digest(entries)
            stamp = datetime.now(UTC).replace(microsecond=0)
            for path in (previous, output / DEFAULT_METADATA_FILE):
                if path and path.is_file():
                    metadata = _read_cache(path)
                    if metadata.get("snapshot_sha256") == digest:
                        stamp = datetime.fromisoformat(metadata["spec_timestamp"]).astimezone(UTC)
                        break
            metadata = {
                "spec_date": stamp.strftime("%Y.%m.%d"),
                "spec_timestamp": stamp.isoformat(),
                "snapshot_sha256": digest,
                "file_count": len(entries),
                "source_url": SITEMAP_URL,
                "sources": entries,
            }
            write_json(staging / DEFAULT_METADATA_FILE, metadata)
            backup = Path(workspace) / "previous"
            if output.exists():
                output.rename(backup)
            try:
                staging.rename(output)
            except OSError:
                if backup.exists():
                    backup.rename(output)
                raise
            if backup.exists():
                shutil.rmtree(backup)
        return metadata
    finally:
        os.close(descriptor)


def main() -> int:
    """Refresh the local raw spec directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/validation.yaml"))
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--previous-metadata", type=Path)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--list", action="store_true", dest="list_domains")
    args = parser.parse_args()

    try:
        config = yaml.safe_load(args.config.read_text()) if args.config.is_file() else {}
        output = args.output_dir or Path(
            (config or {}).get("download", {}).get("output_dir", "specs/original")
        )
        metadata = refresh(output, force=args.force, previous=args.previous_metadata)
        print(f"Verified {metadata['file_count']} F5 specs, snapshot {metadata['snapshot_sha256']}")
        if args.list_domains:
            for slug, entry in metadata["sources"].items():
                print(f"  {slug} {entry['filename']} {entry['sha256']}")
    except (OSError, ValueError) as error:
        print(f"Upstream refresh failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
