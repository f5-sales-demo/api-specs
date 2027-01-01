"""Check spelling in OpenAPI spec text fields and property names using codespell."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console

from scripts.utils.openapi_aggregate import load_openapi_document
from scripts.utils.text_replacements import DEFAULT_SPELLING_TEXT_FIELDS

console = Console()

SPEC_DIR = Path("release/specs")
SPELLING_CONFIG = Path("config/spelling_corrections.yaml")
_MIN_TEXT_LENGTH = 5


def load_text_fields() -> tuple[str, ...]:
    """Return the prose fields declared in ``spelling_corrections.yaml``.

    Single source of truth shared with the ``fix_spelling`` transform: the
    checker must inspect exactly the fields the transform corrects.
    """
    if not SPELLING_CONFIG.exists():
        return DEFAULT_SPELLING_TEXT_FIELDS
    with SPELLING_CONFIG.open() as fh:
        cfg = yaml.safe_load(fh) or {}
    return tuple(cfg.get("text_fields") or DEFAULT_SPELLING_TEXT_FIELDS)


TEXT_FIELDS = load_text_fields()


def _extract_text(obj: Any) -> list[str]:
    """Recursively extract all text field values from an OpenAPI spec."""
    texts: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in TEXT_FIELDS and isinstance(value, str) and len(value) > _MIN_TEXT_LENGTH:
                texts.append(value)
            texts.extend(_extract_text(value))
    elif isinstance(obj, list):
        for item in obj:
            texts.extend(_extract_text(item))
    return texts


def _extract_property_names(obj: Any) -> set[str]:
    """Recursively extract all schema property names from an OpenAPI spec."""
    names: set[str] = set()
    if isinstance(obj, dict):
        if "properties" in obj and isinstance(obj["properties"], dict):
            names.update(obj["properties"].keys())
        for value in obj.values():
            names.update(_extract_property_names(value))
    elif isinstance(obj, list):
        for item in obj:
            names.update(_extract_property_names(item))
    return names


def _load_known_property_corrections() -> set[str]:
    """Load property names already tracked in property_name_corrections.yaml."""
    config_path = Path("config/property_name_corrections.yaml")
    if not config_path.exists():
        return set()
    with config_path.open() as fh:
        cfg = yaml.safe_load(fh) or {}
    return {c["old_key"] for c in cfg.get("corrections", [])}


def _load_false_positives() -> list[str]:
    """Load false-positive words from spelling_corrections.yaml."""
    config_path = Path("config/spelling_corrections.yaml")
    if not config_path.exists():
        return []
    with config_path.open() as fh:
        cfg = yaml.safe_load(fh) or {}
    return cfg.get("false_positives", [])


def collect_spell_findings(documents: dict[str, dict]) -> dict[str, dict[str, list[str]]]:
    """Report prose and untracked wire names separately for each file."""
    report: dict[str, dict[str, list[str]]] = {
        name: {"prose": [], "wire_names": []} for name in documents
    }
    false_positives = _load_false_positives()
    known = _load_known_property_corrections()

    with tempfile.TemporaryDirectory(prefix="xc-spelling-") as directory:
        inputs = {}
        for index, (name, document) in enumerate(documents.items()):
            wire_names = _extract_property_names(document) - known
            for field, values in (
                ("prose", _extract_text(document)),
                ("wire_names", sorted(wire_names)),
            ):
                path = Path(directory) / f"{index}-{field}.txt"
                path.write_text("\n".join(values), encoding="utf-8")
                inputs[str(path)] = (name, field)

        command = ["codespell", *inputs]
        if false_positives:
            command.extend(["--ignore-words-list", ",".join(false_positives)])
        result = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
        if result.returncode not in {0, 65} or (result.returncode == 65 and not result.stdout):
            raise ValueError(
                f"codespell failed with status {result.returncode}: {result.stderr.strip()}"
            )
        for line in result.stdout.splitlines():
            source, separator, finding = line.partition(":")
            if not separator or source not in inputs:
                raise ValueError("Unexpected codespell findings output")
            name, field = inputs[source]
            report[name][field].append(finding.strip())
    return report


def main() -> int:
    """Print spelling findings for the committed domain files."""
    documents = {
        path.name: load_openapi_document(path) for path in sorted(SPEC_DIR.glob("[!.]*.json"))
    }
    if not documents:
        console.print("[yellow]No spec files found in release/specs/[/yellow]")
        return 0
    report = collect_spell_findings(documents)
    findings = 0
    for name, categories in report.items():
        for field, entries in categories.items():
            for entry in entries:
                console.print(f"{name} {field} {entry}", markup=False)
            findings += len(entries)
    console.print(f"Found {findings} spelling findings in {len(documents)} specs")
    return int(findings > 0)


if __name__ == "__main__":
    sys.exit(main())
