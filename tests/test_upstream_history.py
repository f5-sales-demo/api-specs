"""Exercise raw pointer history and safe before and after values."""

from scripts.upstream_history import changes, index_document, render_details


def test_pointer_history_detects_type_membership_and_redacts_identifier_values():
    old = index_document({"a/b~": {"one": 1, "gone": []}, "example": "10.34.56.78"})
    new = index_document({"a/b~": {"one": True, "added": "string"}, "example": "example.invalid"})
    assert [(change, pointer) for change, pointer, *_ in changes(old, new)] == [
        ("added", "/a~1b~0/added"),
        ("removed", "/a~1b~0/gone"),
        ("modified", "/a~1b~0/one"),
        ("modified", "/example"),
    ]
    report = render_details(old, new)
    assert "`1` → `true`" in report
    assert "withheld" in report
    assert "10.34.56.78" not in report


def test_pointer_history_distinguishes_arrays_and_objects():
    old = index_document({"field": ["sample"]})
    new = index_document({"field": {"0": "sample"}})
    assert [(change, pointer) for change, pointer, *_ in changes(old, new)] == [
        ("modified", "/field")
    ]


def test_signed_onboarding_token_is_withheld_from_raw_history_and_normalized_examples():
    from scripts.example_identifier_safety import (
        IdentifierPolicy,
        find_unsafe_identifiers,
        sanitize_identifier_examples,
    )

    token = "a" * 128 + ":" + "b" * 64
    raw = {"x-ves-example": token, "description": f"Copy the token {token} into the field."}
    assert len(find_unsafe_identifiers(raw, IdentifierPolicy())) == 2
    sanitized = sanitize_identifier_examples(raw)
    assert sanitized["x-ves-example"] == "example-token"
    assert token not in sanitized["description"]
    assert token not in render_details({}, index_document(raw))
