"""Export only the live public OpenAPI responses for frontend contract tests.

Run from the repository root with the project's Python environment. Importing
the API creates no store, scheduler or model client. No business data is read.
"""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pydantic.json_schema import models_json_schema

from web_api.app import create_app
from web_api.schemas import (
    SessionStreamError,
    SessionStreamEvent,
    SessionStreamHeartbeat,
)

INVESTIGATION_WRITES = {
    "/api/incidents/{incident_id}/investigations": "201",
    "/api/sessions/{session_id}/human-requests/{request_id}/answer": "202",
}


def references(value):
    if isinstance(value, dict):
        if "$ref" in value:
            yield value["$ref"].rsplit("/", 1)[1]
        for item in value.values():
            yield from references(item)
    elif isinstance(value, list):
        for item in value:
            yield from references(item)


def public_contract():
    app = create_app()
    openapi = app.openapi()
    responses = {
        path: methods["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        for path, methods in openapi["paths"].items()
        if path.startswith("/api/")
        and "get" in methods
        and "application/json"
        in methods["get"].get("responses", {}).get("200", {}).get("content", {})
        and "text/event-stream"
        not in methods["get"].get("responses", {}).get("200", {}).get("content", {})
    }
    writes = {}
    for path, status in INVESTIGATION_WRITES.items():
        operation = openapi["paths"][path]["post"]
        writes[path] = {
            "method": "POST",
            "status": int(status),
            "request": operation["requestBody"]["content"]["application/json"]["schema"],
            "response": operation["responses"][status]["content"]["application/json"]["schema"],
        }
    schemas = {}
    pending = set(references([responses, writes]))
    while pending:
        name = pending.pop()
        schemas[name] = openapi["components"]["schemas"][name]
        pending.update(set(references(schemas[name])) - schemas.keys())
    serialization = {
        route.path: {
            "exclude_unset": route.response_model_exclude_unset,
            "exclude_defaults": route.response_model_exclude_defaults,
            "exclude_none": route.response_model_exclude_none,
        }
        for route in app.routes
        if route.path in responses
    }
    return {
        "responses": responses, "writes": writes, "schemas": schemas,
        "serialization": serialization,
    }


def sse_contract():
    app = create_app()
    openapi = app.openapi()
    path = "/api/sessions/{session_id}/events"
    get_op = openapi["paths"][path]["get"]
    stream_content = get_op["responses"]["200"]["content"]
    if "text/event-stream" not in stream_content:
        raise AssertionError("sse_endpoint_missing_event_stream_content_type")
    resume_header = next(
        param["name"] for param in get_op["parameters"]
        if param["in"] == "header" and param["name"].lower() == "last-event-id"
    )

    _, top_level = models_json_schema(
        [
            (SessionStreamEvent, "serialization"),
            (SessionStreamHeartbeat, "serialization"),
            (SessionStreamError, "serialization"),
        ],
        ref_template="#/components/schemas/{model}",
    )
    defs = top_level.get("$defs", {})
    endpoints = {
        path: {
            "media_type": "text/event-stream",
            "resume_header": resume_header,
            "events": {
                "session_event": {"$ref": "#/components/schemas/SessionStreamEvent"},
                "heartbeat": {"$ref": "#/components/schemas/SessionStreamHeartbeat"},
                "stream_error": {"$ref": "#/components/schemas/SessionStreamError"},
            },
        }
    }
    schemas = {}
    pending = set(references(endpoints))
    while pending:
        name = pending.pop()
        schemas[name] = defs[name]
        pending.update(set(references(schemas[name])) - schemas.keys())
    return {"endpoints": endpoints, "schemas": schemas}


if __name__ == "__main__":
    destination = Path(__file__).with_name("api-contract.json")
    destination.write_text(
        json.dumps(public_contract(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    sse_destination = Path(__file__).with_name("sse-contract.json")
    sse_destination.write_text(
        json.dumps(sse_contract(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print("Exported public OpenAPI and SSE contracts (no runtime data)")
