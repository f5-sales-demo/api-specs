"""Check wire semantics on F5's Swagger shapes."""

from jsonschema import Draft202012Validator

from scripts.utils.swagger import convert_swagger


def test_conversion_preserves_refs_security_parameters_and_media():
    operation = {
        "operationId": "package.Service.Read",
        "consumes": ["application/example+json"],
        "parameters": [
            {"name": "namespace", "in": "path", "type": "string", "required": True},
            {
                "name": "names",
                "in": "query",
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 3,
            },
            {
                "name": "body",
                "in": "body",
                "required": True,
                "schema": {"$ref": "#/definitions/Request"},
                "x-body": True,
            },
        ],
        "responses": {
            "200": {
                "description": "OK",
                "schema": {"$ref": "#/definitions/Request"},
                "headers": {"limit": {"type": "integer"}},
                "examples": {"application/json": {"count": 1}},
            },
            "204": {"description": "Empty"},
        },
        "security": [],
        "x-operation": {"status": "active"},
    }
    source = {
        "swagger": "2.0",
        "info": {"title": "XC", "version": ""},
        "schemes": ["https"],
        "host": "example.com",
        "basePath": "/api",
        "consumes": ["application/json"],
        "produces": ["application/json"],
        "definitions": {
            "Request": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "minimum": 0, "exclusiveMinimum": False},
                },
            }
        },
        "paths": {"/{namespace}": {"x-displayname": "Example", "post": operation}},
        "x-ves-proto-package": "package",
    }
    result = convert_swagger(source)
    assert result["openapi"] == "3.2.1"
    assert result["servers"] == [{"url": "https://example.com/api"}]
    assert result["x-ves-proto-package"] == source["x-ves-proto-package"]
    path = result["paths"]["/{namespace}"]
    assert path["x-displayname"] == "Example"
    post = path["post"]
    assert post["operationId"] == operation["operationId"]
    assert post["x-operation"] == operation["x-operation"]
    assert post["security"] == []
    assert post["parameters"][0]["schema"] == {"type": "string"}
    assert post["parameters"][1]["explode"] is False
    assert list(post["parameters"][1]["schema"]) == ["type", "items", "minItems", "maxItems"]
    assert post["requestBody"] == {
        "content": {
            "application/example+json": {"schema": {"$ref": "#/components/schemas/Request"}}
        },
        "required": True,
        "x-body": True,
    }
    assert post["responses"]["200"]["content"]["application/json"]["example"] == {"count": 1}
    assert post["responses"]["200"]["headers"]["limit"]["schema"] == {"type": "integer"}
    assert post["responses"]["204"] == {"description": "Empty"}
    assert source["swagger"] == "2.0"


def test_reference_siblings_and_default_response_are_converted():
    reference = {"$ref": "#/definitions/Message"}
    result = convert_swagger(
        {
            "swagger": "2.0",
            "info": {"title": "Example", "version": "1"},
            "paths": {
                "/example": {
                    "get": {
                        "responses": {
                            "default": {"description": "Error", "schema": reference},
                        }
                    }
                }
            },
            "definitions": {
                "Message": {
                    "type": "object",
                    "properties": {
                        "default": {**reference, "description": "Example", "x-license": "sample"},
                    },
                }
            },
        }
    )
    schema = result["components"]["schemas"]["Message"]["properties"]["default"]
    assert schema == {
        "$ref": "#/components/schemas/Message",
        "description": "Example",
        "x-license": "sample",
    }
    response = result["paths"]["/example"]["get"]["responses"]["default"]
    assert response["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Message"
    }


def test_json_schema_bounds_and_binary_annotations():
    source = {
        "swagger": "2.0",
        "info": {"title": "Example", "version": "1"},
        "paths": {},
        "definitions": {
            "Payload": {
                "type": "object",
                "required": ["count", "data"],
                "properties": {
                    "count": {
                        "type": "number",
                        "minimum": 0,
                        "exclusiveMinimum": True,
                        "maximum": 10,
                        "exclusiveMaximum": False,
                    },
                    "data": {"type": "string", "format": "byte"},
                },
            },
        },
    }
    schema = convert_swagger(source)["components"]["schemas"]["Payload"]
    assert schema["properties"] == {
        "count": {"type": "number", "exclusiveMinimum": 0, "maximum": 10},
        "data": {"type": "string", "contentEncoding": "base64"},
    }
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"count": 10, "data": "Zg=="})
    assert not validator.is_valid({"count": 0, "data": "Zg=="})
    assert not validator.is_valid({"count": 11, "data": "Zg=="})
