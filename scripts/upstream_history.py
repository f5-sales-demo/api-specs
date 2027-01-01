"""Record per-file changes in upstream Swagger before conversion."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .check_pii import Finding, scan_text, selected_findings
from .download import DEFAULT_METADATA_FILE, read_json, sha256, snapshot_digest, write_json
from .example_identifier_safety import sanitize_identifier_examples
from .pii_sanitizer import sanitize_pii_strings
from .utils.strict_data import canonical_json_bytes, strict_json_loads

if TYPE_CHECKING:
    from collections.abc import Iterator

INDEX_PATH = Path("release/upstream")
UPSTREAM_REPORT_HEADING = "## Upstream Swagger changes"
UPSTREAM_REPORT_SEPARATOR = f"\n\n{UPSTREAM_REPORT_HEADING}\n"
INDEX_VERSION = 1
Field = list[Any]
Index = dict[str, Field]


def _join_pointer(parent: str, field: str) -> str:
    return f"{parent}/{field.replace('~', '~0').replace('/', '~1')}"


def _fields(value: Any, pointer: str = "", key: str = "") -> Iterator[tuple[str, str, Any]]:
    if isinstance(value, dict):
        yield pointer, key, {}
        for field, item in sorted(value.items()):
            yield from _fields(item, _join_pointer(pointer, field), field)
    elif isinstance(value, list):
        yield pointer, key, []
        for position, item in enumerate(value):
            yield from _fields(item, _join_pointer(pointer, str(position)), key)
    else:
        yield pointer, key, value


def index_document(document: dict) -> Index:
    """Index raw pointer identities and retain only values that pass publication checks."""
    sanitized = sanitize_identifier_examples(sanitize_pii_strings(document))
    safe_values = {pointer: value for pointer, _, value in _fields(sanitized)}
    index: Index = {}
    candidates = []
    lines = []
    for pointer, key, value in _fields(document):
        fingerprint = sha256(canonical_json_bytes(value))
        index[pointer] = [fingerprint]
        if value == safe_values[pointer]:
            candidates.append((pointer, value))
            # Keep the Swagger field name on its own line with the literal for the PII scanner.
            lines.append(json.dumps({key: value}, ensure_ascii=False, separators=(",", ":")))
    findings: set[Finding] = set()
    scan_text("upstream-values.json", "\n".join(lines), findings)
    withheld = {finding.line for finding in selected_findings(findings, "enforce")}
    for line, (pointer, value) in enumerate(candidates, 1):
        if line not in withheld:
            index[pointer].append(value)

    # The persisted JSON Lines records also have to pass the publication
    # check. Flattened vendor examples can have different field context there.
    pointers = sorted(index)
    findings.clear()
    persisted = "\n".join(_index_row(pointer, index[pointer]).decode() for pointer in pointers)
    scan_text("upstream.jsonl", persisted, findings)
    for finding in selected_findings(findings, "enforce"):
        del index[pointers[finding.line - 1]][1:]
    return index


def _index_row(pointer: str, field: Field) -> bytes:
    return canonical_json_bytes([field[0], pointer, *field[1:]])


def _write_index(path: Path, index: Index) -> None:
    with path.open("wb") as output:
        for pointer, field in sorted(index.items()):
            output.write(_index_row(pointer, field) + b"\n")


def _read_index(path: Path) -> Index:
    with path.open("rb") as input_file:
        index = {}
        for line in input_file:
            fingerprint, pointer, *values = strict_json_loads(line, str(path))
            field = [fingerprint, *values]
            if pointer in index or len(field) not in {1, 2}:
                raise ValueError(f"{path}: invalid pointer index")
            index[pointer] = field
        return index


def changes(old: Index, new: Index) -> Iterator[tuple[str, str, Field, Field]]:
    """Yield raw changes sorted by JSON Pointer."""
    for pointer in sorted(old.keys() | new.keys()):
        before = old.get(pointer, [])
        after = new.get(pointer, [])
        if before[:1] == after[:1]:
            continue
        status = "added" if not before else "removed" if not after else "modified"
        yield status, pointer, before, after


def _code(value: str) -> str:
    # Use a delimiter longer than any run of backticks in the encoded value.
    run = max((len(match) for match in re.findall(r"`+", value)), default=0)
    delimiter = "`" * (run + 1)
    if value.startswith("`") or value.endswith("`"):
        value = f" {value} "
    return f"{delimiter}{value}{delimiter}"


def _display(field: Field) -> str:
    if not field:
        return "absent"
    if len(field) == 1:
        return "withheld"
    return _code(canonical_json_bytes(field[1]).decode())


def render_details(old: Index, new: Index) -> str:
    """Render JSON Pointer changes including publishable before and after values."""
    lines = []
    for status, pointer, before, after in changes(old, new):
        heading = f"- {status.capitalize()} {_code(pointer or '""')}"
        left, right = _display(before), _display(after)
        line = f"{heading} · {left} → {right}"
        if len(line) <= 150:
            lines.append(line)
            continue
        lines.append(heading)
        for label, field in (("Before", before), ("After", after)):
            if len(field) < 2:
                lines.append(f"  - {label} · {_display(field)}")
                continue
            value = field[1]
            rendered = canonical_json_bytes(value).decode()
            if isinstance(value, str) and len(rendered) > 140:
                label += " (join the strings)"
                parts = [value[offset : offset + 60] for offset in range(0, len(value), 60)]
                rendered = json.dumps(parts, ensure_ascii=False, indent=2)
            fence = "`" * max(
                3, 1 + max((len(run) for run in re.findall(r"`+", rendered)), default=0)
            )
            lines.extend([f"  - {label}", "", f"    {fence}json"])
            lines.extend(f"    {line}" for line in rendered.split("\n"))
            lines.extend([f"    {fence}", ""])
    return "\n".join(lines)


def _source(label: str, entry: dict | None) -> list[str]:
    if entry is None:
        return [f"- {label} · absent"]
    return [
        f"- {label}",
        f"  - [Reference page]({entry['page_url']})",
        f"  - [Published JSON]({entry['spec_url']})",
        f"  - Filename `{entry['filename']}`",
        f"  - SHA-256 `{entry['sha256']}`",
    ]


def _report(
    old: dict,
    current: dict,
    old_index: Path,
    current_index: Path,
) -> tuple[str, dict[str, list[str]]]:
    lines = [UPSTREAM_REPORT_HEADING, "", f"Snapshot SHA-256 `{current['snapshot_sha256']}`.", ""]
    after = current["sources"]
    summary: dict[str, list[str]] = {"added": [], "removed": [], "modified": []}
    lines.extend([f"Previous snapshot SHA-256 `{old['snapshot_sha256']}`.", ""])
    before = old["sources"]
    for slug in sorted(before.keys() | after.keys()):
        left, right = before.get(slug), after.get(slug)
        if left == right:
            continue
        status = "added" if left is None else "removed" if right is None else "modified"
        summary[status].append(slug)
        lines.extend([f"### {slug}", "", *_source("Before", left), *_source("After", right)])
        if left and right and left["filename"] != right["filename"]:
            lines.append("- Upstream filename changed.")
        previous = _read_index(old_index / f"{slug}.jsonl") if left else {}
        updated = _read_index(current_index / f"{slug}.jsonl") if right else {}
        if details := render_details(previous, updated):
            lines.extend(["", details])
        elif left and right and left["sha256"] != right["sha256"]:
            lines.append("- Raw bytes changed. The parsed JSON is identical.")
        elif left and right and left["filename"] != right["filename"]:
            lines.append("- Filename-only change. The raw bytes are identical.")
        lines.append("")
    if not any(summary.values()):
        lines.append("Upstream membership, filenames and raw bytes are unchanged.")
    return "\n".join(lines).rstrip() + "\n", summary


def load_index(index: Path) -> dict:
    """Require a complete comparison index for a verified source snapshot."""
    metadata = read_json(index / "snapshot.json")
    if (
        metadata.get("index_version") != INDEX_VERSION
        or snapshot_digest(metadata["sources"]) != metadata["snapshot_sha256"]
    ):
        raise ValueError("comparison index has an invalid snapshot digest or version")
    slugs = metadata["sources"]
    if not slugs or any(re.fullmatch(r"[a-z0-9-]+", slug) is None for slug in slugs):
        raise ValueError("comparison index has an invalid source slug")
    if {path.name for path in index.iterdir()} != {
        "snapshot.json",
        *(f"{slug}.jsonl" for slug in slugs),
    }:
        raise ValueError("comparison index does not cover the exact source inventory")
    return metadata


def prepare(raw: Path, output: Path, previous_index: Path, tag: str) -> None:
    """Create a per-file comparison index and raw change report."""
    old = load_index(previous_index)
    current = read_json(raw / DEFAULT_METADATA_FILE)
    current.update(index_version=INDEX_VERSION)
    if snapshot_digest(current["sources"]) != current["snapshot_sha256"]:
        raise ValueError("current manifest does not match its snapshot digest")
    index = output / "upstream"
    index.mkdir(parents=True)
    write_json(index / "snapshot.json", current)
    for slug, entry in current["sources"].items():
        if re.fullmatch(r"[a-z0-9-]+", slug) is None:
            raise ValueError("invalid reference page slug")
        target = index / f"{slug}.jsonl"
        old_entry = old["sources"].get(slug, {})
        if old_entry.get("sha256") == entry["sha256"]:
            shutil.copyfile(previous_index / target.name, target)
            continue
        source = raw / entry["filename"]
        body = source.read_bytes()
        if sha256(body) != entry["sha256"]:
            raise ValueError(f"{entry['spec_url']}: raw file no longer matches the snapshot")
        _write_index(target, index_document(strict_json_loads(body, entry["spec_url"])))

    report, summary = _report(old, current, previous_index, index)
    (output / "upstream.md").write_text(report)
    write_json(
        output / "summary.json",
        {
            "base_tag": tag,
            "previous_snapshot_sha256": old["snapshot_sha256"],
            "snapshot_sha256": current["snapshot_sha256"],
            "specs": summary,
        },
    )


def append_report(output: Path, specs: Path) -> None:
    """Use the same complete report as the release archive's changelog."""
    report = (output / "upstream.md").read_text()
    changelog = specs / "CHANGELOG.md"
    original = changelog.read_text().split(UPSTREAM_REPORT_SEPARATOR, 1)[0].rstrip()
    changelog.write_text(f"{original}\n\n{report}")


def prune_cache(raw: Path, index: Path) -> None:
    """Drop cached bodies with values withheld by publication checks."""
    sources = read_json(raw / DEFAULT_METADATA_FILE)["sources"]
    for slug, source in sources.items():
        with (index / f"{slug}.jsonl").open("rb") as fields:
            if any(len(json.loads(line)) == 2 for line in fields):
                (raw / source["filename"]).unlink()


def main() -> int:
    """Build the raw change report or append it to the reconciled changelog."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("prepare")
    capture.add_argument("--raw", type=Path, default=Path("specs/original"))
    capture.add_argument("--output", type=Path, required=True)
    capture.add_argument("--previous-index", type=Path, default=INDEX_PATH)
    capture.add_argument("--base-tag", default="")
    append = commands.add_parser("append")
    append.add_argument("--output", type=Path, required=True)
    append.add_argument("--specs", type=Path, default=Path("release/specs"))
    prune = commands.add_parser("prune-cache")
    prune.add_argument("--raw", type=Path, default=Path("specs/original"))
    prune.add_argument("--index", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.raw, args.output, args.previous_index, args.base_tag)
        elif args.command == "append":
            append_report(args.output, args.specs)
        else:
            prune_cache(args.raw, args.index)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Upstream history failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
