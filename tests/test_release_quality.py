"""Test the final format, reference and Spectral gates."""

import json
from pathlib import Path

import pytest

from scripts.release_quality import _account_operations, validate_openapi
from scripts.spectral_lint import SpectralAdapter


def _document() -> dict:
    return {
        "openapi": "3.2.1",
        "info": {"title": "Example", "version": "1"},
        "paths": {
            "/widgets/{metadata.namespace}": {
                "get": {
                    "operationId": "readWidget",
                    "parameters": [
                        {
                            "name": "metadata.namespace",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Widget"},
                                    "example": {"count": 2},
                                }
                            },
                        }
                    },
                },
            },
        },
        "components": {
            "schemas": {
                "Widget": {
                    "type": "object",
                    "properties": {
                        "count": {"type": "integer", "exclusiveMinimum": 0, "example": 2},
                    },
                },
            }
        },
    }


def test_structural_validation_and_local_reference_gate():
    document = _document()
    validate_openapi(document, "domain")
    document["openapi"] = "3.2.0"
    with pytest.raises(ValueError, match="requires OpenAPI 3.2.1"):
        validate_openapi(document, "domain")
    document["openapi"] = "3.2.1"
    document["paths"]["/widgets/{metadata.namespace}"]["get"]["responses"] = {}
    with pytest.raises(ValueError, match="failed OpenAPI 3.2.1 validation"):
        validate_openapi(document, "domain")
    document = _document()
    del document["components"]["schemas"]["Widget"]
    with pytest.raises(ValueError, match="unresolved local reference"):
        validate_openapi(document, "domain")


@pytest.mark.skipif(
    not Path("node_modules/@stoplight/spectral-formats").is_dir(), reason="run npm ci"
)
def test_spectral_checks_dotted_parameters_and_examples_in_openapi_321(tmp_path):
    path = tmp_path / "document.json"
    spectral = SpectralAdapter(ruleset="spectral-pipeline.mjs")
    document = _document()
    document["components"]["schemas"]["Widget"]["properties"].update(
        {
            "schema": {"type": "string"},
            "examples": {"type": "array", "items": {"type": "string"}},
        }
    )
    path.write_text(json.dumps(document))
    assert spectral.check_gate(spectral.run_files([path]), max_errors=0, max_warnings=None)

    operation = document["paths"]["/widgets/{metadata.namespace}"]["get"]
    operation["parameters"].clear()
    operation["responses"]["200"]["content"]["application/json"]["example"]["count"] = -1
    document["components"]["schemas"]["Widget"]["properties"]["count"]["example"] = "invalid"
    path.write_text(json.dumps(document))
    errors = {entry["code"] for entry in spectral.run_files([path]) if entry["severity"] == 0}
    assert {"f5-path-params", "oas3-valid-media-example", "oas3-valid-schema-example"} <= errors


def test_operation_inventory_requires_original_id_for_renamed_operations():
    document = _document()
    path = "/widgets/{metadata.namespace}"
    inventory = {
        "widgets.json": {
            "operations": [[path, "get", "readWidget"]],
            "reviewed_removals": [],
        }
    }
    operation = document["paths"][path]["get"]
    operation["operationId"] = "readWidget_get"
    with pytest.raises(ValueError, match="lost the upstream operationId"):
        _account_operations({"widgets.json": document}, inventory, document)
    operation["x-f5-source-operation-id"] = "readWidget"
    files = _account_operations({"widgets.json": document}, inventory, document)
    assert files["widgets.json"]["renamed_duplicate_operation_ids"] == [
        [path, "get", "readWidget", "readWidget_get"]
    ]
