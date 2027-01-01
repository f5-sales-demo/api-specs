"""Measured nullable response corrections for the live API contract."""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from scripts.transform import TransformConfig, mark_nullable_response_fields


def _config() -> TransformConfig:
    return TransformConfig(
        metadata={
            "nullable_response_corrections": [
                {
                    "file_pattern": ".schema.api_group.ves-swagger.json",
                    "schema": "api_groupListResponseItem",
                    "properties": ["get_spec", "metadata", "owner_view", "system_metadata"],
                }
            ]
        }
    )


def _spec() -> dict:
    return {
        "components": {
            "schemas": {
                "api_groupListResponseItem": {
                    "type": "object",
                    "properties": {
                        name: {"$ref": f"#/components/schemas/{name}"}
                        for name in ("get_spec", "metadata", "owner_view", "system_metadata")
                    },
                }
            }
        }
    }


def test_nullable_correction_accepts_null_and_preserves_the_referenced_contract() -> None:
    transformed = mark_nullable_response_fields(
        _spec(),
        _config(),
        "docs-cloud-f5-com.0004.public.ves.io.schema.api_group.ves-swagger.json",
    )

    properties = transformed["components"]["schemas"]["api_groupListResponseItem"]["properties"]
    for name in ("get_spec", "metadata", "owner_view", "system_metadata"):
        transformed["components"]["schemas"][name] = {
            "type": "object",
            "required": ["value"],
            "properties": {"value": {"type": "string"}},
        }
        assert properties[name] == {
            "anyOf": [{"type": "null"}, {"$ref": f"#/components/schemas/{name}"}],
        }

    transformed["$ref"] = "#/components/schemas/api_groupListResponseItem"
    validator = Draft202012Validator(transformed)
    assert validator.is_valid({"metadata": None})
    assert validator.is_valid({"metadata": {"value": "example"}})
    assert not validator.is_valid({"metadata": {"value": 5}})
    assert not validator.is_valid({"metadata": "example"})


def test_nullable_correction_is_idempotent() -> None:
    filename = "docs-cloud-f5-com.0004.public.ves.io.schema.api_group.ves-swagger.json"
    first = mark_nullable_response_fields(_spec(), _config(), filename)
    second = mark_nullable_response_fields(first, _config(), filename)

    assert second == first


def test_live_measured_healthcheck_and_origin_pool_rules_are_exact() -> None:
    root = Path(__file__).parents[1]
    corrections = yaml.safe_load(
        (root / "config" / "nullable_response_corrections.yaml").read_text()
    )["corrections"]
    by_pattern = {correction["file_pattern"]: correction for correction in corrections}

    expected = {
        ".schema.healthcheck.ves-swagger.json": "healthcheckListResponseItem",
        ".schema.views.origin_pool.ves-swagger.json": "origin_poolListResponseItem",
    }
    for file_pattern, schema in expected.items():
        correction = by_pattern[file_pattern]
        assert correction["schema"] == schema
        assert correction["properties"] == [
            "get_spec",
            "metadata",
            "owner_view",
            "system_metadata",
        ]


def test_committed_artifact_contains_measured_nullable_response_contract() -> None:
    root = Path(__file__).parents[1]
    corrections = yaml.safe_load(
        (root / "config" / "nullable_response_corrections.yaml").read_text()
    )["corrections"]

    for correction in corrections:
        matches = list((root / "release" / "specs").glob(f"*{correction['file_pattern']}"))
        assert len(matches) == 1
        spec = json.loads(matches[0].read_text())
        schemas = spec["components"]["schemas"]
        properties = schemas[correction["schema"]]["properties"]
        for name in correction["properties"]:
            measured = properties[name]
            assert measured["nullable"] is True
            assert len(measured["allOf"]) == 1
            reference = measured["allOf"][0]
            if "allOf" in reference:
                # Swagger annotations belong on a Schema Object around the reference.
                assert set(reference) == {"description", "title", "x-displayname", "allOf"}
                assert len(reference["allOf"]) == 1
                reference = reference["allOf"][0]
            assert set(reference) == {"$ref"}
            assert reference["$ref"].startswith("#/components/schemas/")
            assert reference["$ref"].removeprefix("#/components/schemas/") in schemas
