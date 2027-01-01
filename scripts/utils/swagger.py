"""Convert the Swagger 2.0 structures used by F5 XC into OpenAPI 3.2.1."""

from __future__ import annotations

from copy import deepcopy

OPENAPI_VERSION = "3.2.1"
SOURCE_OPERATION_ID = "x-f5-source-operation-id"

HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch", "options", "head", "trace"})

SCHEMA_FIELDS = frozenset(
    {
        "type",
        "format",
        "items",
        "default",
        "maximum",
        "exclusiveMaximum",
        "minimum",
        "exclusiveMinimum",
        "maxLength",
        "minLength",
        "pattern",
        "maxItems",
        "minItems",
        "uniqueItems",
        "enum",
        "multipleOf",
    }
)
UNSUPPORTED_ROOT = frozenset({"parameters", "responses"})


def _schema_type(schema: dict) -> dict:
    if schema.get("type") == "file":
        schema.update(type="string", format="binary")
    elif schema.get("format") == "string" and "type" not in schema:
        # F5 emits format-only string schemas for standard error responses.
        schema["type"] = "string"
        del schema["format"]
    if schema.get("format") == "byte":
        schema.pop("format")
        schema["contentEncoding"] = "base64"
    for bound, exclusive in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum")):
        if isinstance(value := schema.get(exclusive), bool):
            schema.pop(exclusive)
            if value:
                if bound not in schema:
                    raise ValueError(f"Swagger {exclusive} requires {bound}")
                schema[exclusive] = schema.pop(bound)
    return schema


def _parameter(parameter: dict, *, header: bool = False) -> dict:
    if "$ref" in parameter:
        raise ValueError("reusable Swagger parameters require a supported component mapping")
    schema = _schema({key: parameter.pop(key) for key in tuple(parameter) if key in SCHEMA_FIELDS})
    encoding = parameter.pop("collectionFormat", "csv")
    if schema.get("type") == "array":
        location = "header" if header else parameter.get("in")
        if encoding == "csv":
            parameter["style"] = "form" if location == "query" else "simple"
            parameter["explode"] = False
        elif encoding == "multi" and location == "query":
            parameter.update(style="form", explode=True)
        elif encoding in {"ssv", "pipes"} and location == "query":
            parameter.update(
                style={"ssv": "spaceDelimited", "pipes": "pipeDelimited"}[encoding], explode=False
            )
        else:
            raise ValueError(f"unsupported Swagger array encoding {encoding!r} in {location!r}")
    if "allowEmptyValue" in parameter and parameter.get("in") != "query":
        raise ValueError("allowEmptyValue is only supported on query parameters")
    parameter["schema"] = allow_null(schema) if parameter.get("x-nullable") is True else schema
    return parameter


def _media_types(node: dict, field: str, global_media: list[str]) -> list[str]:
    values = node.pop(field, global_media) or ["application/json"]
    if not isinstance(values, list) or not all(
        isinstance(value, str) and value for value in values
    ):
        raise ValueError(f"invalid Swagger {field} media types")
    return values


def _response(response: dict, produces: list[str]) -> dict:
    if "$ref" in response:
        raise ValueError("reusable Swagger responses require a supported component mapping")
    schema = response.pop("schema", None)
    if schema is not None:
        _schema(schema)
    examples = response.pop("examples", {})
    if schema is not None or examples:
        media = (produces if schema is not None else []) + list(examples)
        response["content"] = {
            kind: {
                **({"schema": schema} if schema is not None else {}),
                **({"example": examples[kind]} if kind in examples else {}),
            }
            for kind in dict.fromkeys(media)
        }
    if "headers" in response:
        response["headers"] = {
            name: _parameter(value, header=True) for name, value in response["headers"].items()
        }
    return response


def _operation(operation: dict, consumes: list[str], produces: list[str]) -> None:
    consumes = _media_types(operation, "consumes", consumes)
    produces = _media_types(operation, "produces", produces)
    if "parameters" in operation:
        body = []
        parameters = []
        for parameter in operation.pop("parameters"):
            location = parameter.get("in")
            if location == "body":
                body.append(parameter)
            elif location == "formData":
                raise ValueError("Swagger formData parameters require an explicit encoding mapping")
            else:
                parameters.append(_parameter(parameter))
        if parameters:
            operation["parameters"] = parameters
        if len(body) > 1:
            raise ValueError("multiple Swagger request bodies")
        if body:
            request = body[0]
            request.pop("in")
            request.pop("name")
            schema = _schema(request.pop("schema"))
            operation["requestBody"] = {
                "content": {kind: {"schema": schema} for kind in consumes},
                **request,
            }
    for response in operation["responses"].values():
        _response(response, produces)


def _security_scheme(scheme: dict) -> dict:
    kind = scheme["type"]
    if kind == "basic":
        scheme.update(type="http", scheme="basic")
    elif kind == "oauth2":
        flows = {
            "implicit": "implicit",
            "password": "password",
            "application": "clientCredentials",
            "accessCode": "authorizationCode",
        }
        flow = flows[scheme.pop("flow")]
        scheme["flows"] = {
            flow: {
                key: scheme.pop(key)
                for key in ("authorizationUrl", "tokenUrl", "scopes")
                if key in scheme
            }
        }
    elif kind != "apiKey":
        raise ValueError(f"unsupported Swagger security scheme {kind!r}")
    return scheme


def allow_null(schema: dict) -> dict:
    """Allow JSON null alongside the original schema without relaxing its other constraints."""
    null_schema = {"type": "null"}
    if null_schema in schema.get("anyOf", []):
        return schema
    return {"anyOf": [null_schema, schema]}


def _schema(schema: dict) -> dict:
    _schema_type(schema)
    if isinstance(ref := schema.get("$ref"), str):
        schema["$ref"] = ref.replace("#/definitions/", "#/components/schemas/", 1)
    for child in schema.get("properties", {}).values():
        _schema(child)
    for key in ("items", "additionalProperties", "not"):
        if isinstance(child := schema.get(key), dict):
            _schema(child)
    for key in ("allOf", "anyOf", "oneOf"):
        for child in schema.get(key, []):
            _schema(child)
    if schema.get("x-nullable") is True:
        original = {key: value for key, value in schema.items() if key != "x-nullable"}
        schema.clear()
        schema.update(allow_null(original), **{"x-nullable": True})
    return schema


def convert_swagger(document: dict) -> dict:
    """Move Swagger wire constructs into their OpenAPI 3.2 equivalents."""
    if document.get("swagger") != "2.0":
        raise ValueError("expected Swagger 2.0")
    spec = deepcopy(document)
    if unsupported := UNSUPPORTED_ROOT.intersection(spec):
        raise ValueError(f"unsupported Swagger root components: {', '.join(sorted(unsupported))}")
    spec.pop("swagger")
    spec["openapi"] = OPENAPI_VERSION
    if spec.get("tags") is None:
        spec.pop("tags", None)
    consumes = _media_types(spec, "consumes", [])
    produces = _media_types(spec, "produces", [])
    schemes = spec.pop("schemes", ["https"])
    host = spec.pop("host", "")
    base_path = spec.pop("basePath", "")
    if host:
        spec["servers"] = [{"url": f"{scheme}://{host}{base_path}"} for scheme in schemes]
    elif base_path:
        spec["servers"] = [{"url": base_path}]

    components = {}
    if "definitions" in spec:
        components["schemas"] = {
            name: _schema(schema) for name, schema in spec.pop("definitions").items()
        }
    if "securityDefinitions" in spec:
        components["securitySchemes"] = {
            name: _security_scheme(scheme)
            for name, scheme in spec.pop("securityDefinitions").items()
        }
    spec["components"] = components
    for url, path in spec["paths"].items():
        if url.startswith("x-"):
            continue
        for param in path.get("parameters", []):
            if param.get("in") in {"body", "formData"}:
                raise ValueError("path-level Swagger body parameters require operation inheritance")
            _parameter(param)
        for method, operation in path.items():
            if method in HTTP_METHODS:
                operation_schemes = operation.pop("schemes", None)
                if operation_schemes is not None:
                    if not host:
                        raise ValueError("operation-level Swagger schemes require a host")
                    operation["servers"] = [
                        {"url": f"{scheme}://{host}{base_path}"} for scheme in operation_schemes
                    ]
                _operation(operation, consumes, produces)
    return spec
