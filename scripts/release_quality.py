"""Check the final OpenAPI release files and write deterministic quality evidence."""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
from typing import Any

from openapi_spec_validator import OpenAPIV32SpecValidator

from scripts.download import DEFAULT_METADATA_FILE, read_json, sha256, snapshot_digest, write_json
from scripts.spectral_lint import SpectralAdapter
from scripts.spell_check_specs import collect_spell_findings
from scripts.transform import load_config
from scripts.utils.openapi_aggregate import assert_component_refs_resolve, load_openapi_document
from scripts.utils.strict_data import canonical_json_bytes, strict_json_loads
from scripts.utils.swagger import HTTP_METHODS, OPENAPI_VERSION, SOURCE_OPERATION_ID

QUALITY_REPORT = "QUALITY_REPORT.json"


def operation_keys(document: dict) -> set[tuple[str, str]]:
    return {
        (path, method)
        for path, item in document["paths"].items()
        if path.startswith("/")
        for method in item.keys() & HTTP_METHODS
    }


def write_source_inventory(raw: Path, output: Path, config: Path) -> None:
    """Bind the expected release domain and operation inventory to the downloaded snapshot."""
    metadata = read_json(raw / DEFAULT_METADATA_FILE)
    entries = metadata["sources"]
    snapshot = metadata["snapshot_sha256"]
    if snapshot_digest(entries) != snapshot:
        raise ValueError("source inventory does not match its snapshot digest")
    settings = load_config(config)
    removals = {
        rule["path"]
        for rule in settings.reconciliation_config.get("deprecated_path_removals", [])
        if settings.transforms.get("remove_deprecated_paths", True)
    }
    inventory = {}
    for source in entries.values():
        filename = source["filename"]
        body = (raw / filename).read_bytes()
        if sha256(body) != source["sha256"]:
            raise ValueError(f"raw file does not match its verified digest: {filename}")
        document = strict_json_loads(body, filename)
        if document.get("swagger") != "2.0":
            raise ValueError(f"expected Swagger 2.0: {filename}")
        operations = sorted(operation_keys(document))
        inventory[filename] = {
            "operations": [
                [path, method, document["paths"][path][method].get("operationId")]
                for path, method in operations
            ],
            "reviewed_removals": [key for key in operations if key[0] in removals],
        }
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json(output, {"snapshot_sha256": snapshot, "domains": inventory})


def validate_openapi(document: Any, name: str) -> None:
    """Require the exact OAS version, local references, and explicit OAS 3.2 validation."""
    if not isinstance(document, dict) or document.get("openapi") != OPENAPI_VERSION:
        raise ValueError(f"{name} requires OpenAPI {OPENAPI_VERSION}")
    assert_component_refs_resolve(document, document, name)
    error = next(OpenAPIV32SpecValidator(document).iter_errors(), None)
    if error is not None:
        location = "/".join(str(part) for part in error.absolute_path)
        raise ValueError(
            f"{name} failed OpenAPI {OPENAPI_VERSION} validation at /{location}: {error.message}"
        )


def _account_operations(
    documents: dict[str, dict], inventory: dict, aggregate: dict
) -> dict[str, dict]:
    if set(documents) != set(inventory):
        raise ValueError("final domains do not match the source inventory")
    combined = set()
    domains = {}
    for name, document in documents.items():
        original = {(path, method): ident for path, method, ident in inventory[name]["operations"]}
        removed = {tuple(key) for key in inventory[name]["reviewed_removals"]}
        final = operation_keys(document)
        if not removed <= original.keys() or final != original.keys() - removed:
            raise ValueError(f"{name} has unexpected operation additions or removals")
        operation_ids = []
        for path, method in sorted(final):
            upstream_id = original[path, method]
            operation = document["paths"][path][method]
            published_id = operation.get("operationId")
            if published_id != upstream_id:
                if (
                    SOURCE_OPERATION_ID not in operation
                    or operation[SOURCE_OPERATION_ID] != upstream_id
                ):
                    raise ValueError(f"{name} lost the upstream operationId for {method} {path}")
                operation_ids.append([path, method, upstream_id, published_id])
        domains[name] = {
            "renamed_duplicate_operation_ids": operation_ids,
            "source_operations": len(original),
            "published_operations": len(final),
            "reviewed_removals": sorted(removed),
        }
        combined.update(final)
    if operation_keys(aggregate) != combined:
        raise ValueError("aggregate operations do not match the union of domain operations")
    return domains


def _spectral_findings_by_file(
    violations: list[dict[str, Any]], paths: list[Path], staging_dir: Path
) -> dict[str, list[dict[str, Any]]]:
    """Bind each reported finding to a release member without staging paths."""
    names = {path.resolve(): path.relative_to(staging_dir).as_posix() for path in paths}
    by_file = defaultdict(list)
    for finding in violations:
        name = names.get(Path(finding["source"]).resolve())
        if name is None:
            raise ValueError("Spectral reported a finding outside the release inventory")
        by_file[name].append({key: value for key, value in finding.items() if key != "source"})
    return by_file


def write_quality_report(staging_dir: Path, source_inventory: Path) -> None:
    """Gate the exact payload and record findings for each published document."""
    paths = sorted((staging_dir / "domains").iterdir())
    aggregate_json = staging_dir / "openapi.json"
    aggregate_yaml = staging_dir / "openapi.yaml"
    paths.extend([aggregate_json, aggregate_yaml])
    documents = {}
    for path in paths:
        document = load_openapi_document(path)
        name = path.relative_to(staging_dir).as_posix()
        validate_openapi(document, name)
        documents[name] = document

    aggregate = documents["openapi.json"]
    if canonical_json_bytes(aggregate) != canonical_json_bytes(documents["openapi.yaml"]):
        raise ValueError("aggregate JSON and YAML are not equivalent")
    source = read_json(source_inventory)
    domain_documents = {
        Path(name).name: document
        for name, document in documents.items()
        if name.startswith("domains/")
    }
    counts = _account_operations(domain_documents, source["domains"], aggregate)

    spectral = SpectralAdapter(ruleset="spectral-pipeline.mjs")
    violations = spectral.run_files(paths)
    by_file = _spectral_findings_by_file(violations, paths, staging_dir)

    # The equivalent aggregate formats have identical prose and wire names.
    spell = collect_spell_findings(
        {name: document for name, document in documents.items() if name != "openapi.yaml"}
    )
    spell["openapi.yaml"] = spell["openapi.json"]
    files = {
        name: {
            "openapi_validation": "passed",
            "spectral_findings": by_file[name],
            "spelling_findings": spell[name],
            "operations": (
                counts[Path(name).name]
                if name.startswith("domains/")
                else {"published_operations": len(operation_keys(aggregate))}
            ),
        }
        for name in documents
    }
    decisions = {
        path: [
            {key: value for key, value in variant.items() if key != "value"} for variant in variants
        ]
        for path, item in aggregate["paths"].items()
        if (variants := item.get("x-f5-path-variants"))
    }
    write_json(
        staging_dir / QUALITY_REPORT,
        {
            "openapi": OPENAPI_VERSION,
            "source_snapshot_sha256": source["snapshot_sha256"],
            "files": files,
            "duplicate_routes": decisions,
        },
    )
    if not spectral.check_gate(violations, max_errors=0, max_warnings=None):
        raise ValueError("Spectral release gate requires zero errors")


def append_quality_summary(staging_dir: Path) -> None:
    """Include the per-file gate summary in the external changelog asset."""
    quality = read_json(staging_dir / QUALITY_REPORT)
    lines = [
        "## OpenAPI 3.2.1 quality checks",
        "",
        "Every file passed OpenAPI validation and had zero Spectral errors. Details are in "
        "`QUALITY_REPORT.json` inside the ZIP.",
        "",
        "| File | Operations | Spectral findings | Advisory spelling findings |",
        "| --- | ---: | ---: | ---: |",
    ]
    for name, item in quality["files"].items():
        spellings = sum(len(findings) for findings in item["spelling_findings"].values())
        operations = item["operations"]["published_operations"]
        lines.append(
            f"| `{name}` | {operations} | {len(item['spectral_findings'])} | {spellings} |"
        )
    if quality["duplicate_routes"]:
        lines.extend(["", "### Reviewed duplicate routes", ""])
        for path, variants in quality["duplicate_routes"].items():
            selected = next(variant["slug"] for variant in variants if variant["selected"])
            lines.append(f"- `{path}` uses `{selected}` after comparing both source contracts.")
    with (staging_dir / "CHANGELOG.md").open("a", encoding="utf-8") as report:
        report.write("\n" + "\n".join(lines) + "\n")


def main() -> None:
    """Capture the raw operation inventory before source conversion."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, default=Path("specs/original"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config/validation.yaml"))
    args = parser.parse_args()
    write_source_inventory(args.raw, args.output, args.config)


if __name__ == "__main__":
    main()
