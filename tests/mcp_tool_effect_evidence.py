"""Metadata-only evidence from real STDIO frames and retained entrypoints."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from jsonschema import Draft202012Validator

from scripts.protocol_receipts import (
    CAPS,
    CATALOG,
    projection_digest,
    verify_mixed_sample_payload,
    verify_tools_output_schema,
    wheel_version,
)
from tests.smoke.test_mcp_pmcp_consumer import Wire


def _schema_strings(schema: object) -> set[str]:
    """Collect only public literal values that a schema constrains."""
    if isinstance(schema, dict):
        values = {schema["const"]} if isinstance(schema.get("const"), str) else set()
        values.update(value for value in schema.get("enum", []) if isinstance(value, str))
        for child in schema.values():
            values.update(_schema_strings(child))
        return values
    if isinstance(schema, list):
        return set().union(*(_schema_strings(child) for child in schema))
    return set()


def project_payload(schema: dict, payload: dict) -> dict:
    """Preserve schema structure and public literals while removing free-form text."""
    verify_tools_output_schema(schema, payload)
    literals = _schema_strings(schema)

    public_values = {
        "code": {"reindex_failed", "stale_commit"},
        "semantic_fallback_status": {"not_attempted", "refused_not_ready", "failed_runtime"},
        "state": {"degraded", "ready", "missing_index", "missing_provenance", "stale_commit"},
        "semantic_error": {"Semantic indexing failed."},
    }

    def sanitize(value, field=None):
        if isinstance(value, str):
            return (
                value if value in literals or value in public_values.get(field, ()) else "fixture"
            )
        if isinstance(value, list):
            return [sanitize(item) for item in value]
        if isinstance(value, dict):
            assert all("/" not in key and "\\" not in key for key in value)
            return {key: sanitize(item, key) for key, item in value.items()}
        return value

    projected = sanitize(payload)
    verify_tools_output_schema(schema, projected)
    return projected


def frame_link(session: str, request_id: int, reply: dict) -> dict:
    assert type(request_id) is int and type(reply["id"]) is int
    assert request_id == reply["id"] and reply["jsonrpc"] == "2.0"
    result = reply.get("result", {})
    projection = {
        "session": session,
        "request_id": request_id,
        "response_id": reply["id"],
        "result_present": "result" in reply,
        "rpc_error_code": reply.get("error", {}).get("code"),
        "structured_present": "structuredContent" in result,
        "is_error": result.get("isError"),
    }
    data = reply.get("error", {}).get("data")
    if isinstance(data, dict) and "available_tools" in data:
        names = data["available_tools"]
        assert names == list(CATALOG)
        projection["available_tools"] = names
    return {**projection, "frame_sha256": projection_digest(projection)}


def tool_frame(
    session: str,
    request_id: int,
    reply: dict,
    schema: dict,
    *,
    mixed_sample_arguments: dict | None = None,
) -> dict:
    record = frame_link(session, request_id, reply)
    assert "error" not in reply
    result = reply["result"]
    data = result["structuredContent"]
    if mixed_sample_arguments is not None:
        verify_mixed_sample_payload(data, mixed_sample_arguments)
    decoded = json.loads(result["content"][0]["text"])
    assert decoded == data or (isinstance(decoded, list) and data == {"results": decoded})
    observation = {
        **record,
        "payload": project_payload(schema, data),
        "is_error": result["isError"],
        "code": data.get("code"),
        "text_matches": True,
    }
    observation["frame_sha256"] = projection_digest(
        {key: value for key, value in observation.items() if key != "frame_sha256"}
    )
    return observation


class EffectWire(Wire):
    """Use the same correlated transport as the wire probes, with a private boot witness."""

    def __init__(self, child, session: dict):
        super().__init__(child)
        self.session = session

    async def list_schemas(self, metadata: dict) -> list[dict]:
        reply = await self.call("tools/list", metadata)
        listed = reply["result"]["tools"]
        schemas = {tool["name"]: tool["outputSchema"] for tool in listed}
        assert len(schemas) == len(listed)
        for schema in schemas.values():
            Draft202012Validator.check_schema(schema)
        catalog = {
            "catalog": schemas,
            "catalog_order": [tool["name"] for tool in listed],
            "annotations": {tool["name"]: tool["annotations"] for tool in listed},
            "catalog_request_id": self.sequence,
            "catalog_response_id": reply["id"],
        }
        self.session.update(catalog, catalog_frame_sha256=projection_digest(catalog))
        return listed


@asynccontextmanager
async def open_effect_wire(install: dict, cwd: Path, env: dict):
    child = await asyncio.create_subprocess_exec(
        install["entrypoint"],
        "stdio",
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=1024 * 1024,
    )
    drain = None
    try:
        async with asyncio.timeout(20):
            async for line in child.stderr:
                if line.startswith(b"MCP_PROTOCOL_STARTUP "):
                    witness = json.loads(line.partition(b" ")[2])
                    break
            else:
                raise AssertionError("installed child omitted its startup evidence")

        async def discard_stderr():
            async for _ in child.stderr:
                pass

        drain = asyncio.create_task(discard_stderr())
        executable = Path(install["python"])
        prefix = executable.parent.parent
        assert witness["pid"] == child.pid
        assert witness["prefix"] == str(prefix) and witness["executable"] == str(
            executable.resolve()
        )
        assert witness["python"][:2] >= [3, 14]
        for module, package in (("project", "mcp_server"), ("sdk", "mcp"), ("types", "mcp_types")):
            path = Path(witness["modules"][module])
            assert path.is_relative_to(prefix)
            assert path.parent.name == package and path.parent.parent.name == "site-packages"
        assert witness["versions"] == {
            "index-it-mcp": wheel_version(Path(install["wheel"])),
            "mcp": "2.3.0",
            "mcp-types": "2.3.0",
        }
        assert all(witness[key] == value for key, value in CAPS.items())
        identity = {"origin": "retained_venv"}
        identity.update(
            {
                key: witness[key]
                for key in (
                    "pid",
                    "python",
                    "versions",
                    "workers",
                    "memory_bytes",
                    "rss_bytes",
                )
            }
        )
        session = {
            "identity": identity,
            "entrypoint_sha256": install["entrypoint_sha256"],
            "injections": [],
        }
        yield EffectWire(child, session)
    finally:
        child.stdin.close()
        try:
            assert await asyncio.wait_for(child.wait(), 10) == 0
        except TimeoutError:
            child.kill()
            await child.wait()
            raise
        finally:
            if drain is not None:
                await drain
