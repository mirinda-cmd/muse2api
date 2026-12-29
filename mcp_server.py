"""MCP (Model Context Protocol) tools over JSON-RPC, plus a stdio bridge.

app.py serves POST /mcp with `handle`. Clients that only speak stdio run this file, which forwards
every line to the running service:

    MUSE2API_KEY=... python mcp_server.py            # MUSE2API_URL, default http://127.0.0.1:18610

Based on HadesDev99/muse2api's mcp_server.py (MIT). Images and videos are tasks here, so a client
that times out can still fetch the result instead of paying for it twice.
"""
from __future__ import annotations

import inspect
import json
import os
import sys
from typing import Any, Callable

from json_schema import validate

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_RATIO = {"type": "string", "enum": ["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"]}
_REFS = {"type": "array", "maxItems": 10, "items": {"type": "string"}}


def _tool(name: str, description: str, properties: dict | None = None, required: tuple = ()) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties or {}, "required": list(required),
                            "additionalProperties": False}}


TOOLS = [
    _tool("ask_muse", "Ask Muse Spark a question and get its text answer.", {
        "prompt": {"type": "string", "minLength": 1},
        "system": {"type": "string", "description": "Optional system instruction"},
    }, ("prompt",)),
    _tool("muse_generate_image", "Generate an image, or edit the given reference images. Returns a URL, or a task "
          "id to pass to muse_task_status when it takes longer than 45 seconds.", {
              "prompt": {"type": "string", "minLength": 1},
              "aspect_ratio": _RATIO,
              "reference_images": {**_REFS, "description": "Public URLs or data URLs"},
          }, ("prompt",)),
    _tool("muse_generate_video", "Start a 4-30 second video with sound. Returns a task id at once; poll it with "
          "muse_task_status (usually a few minutes). Never submit the same video again while it runs.", {
              "prompt": {"type": "string", "minLength": 1},
              "duration": {"type": "integer", "minimum": 4, "maximum": 30},
              "aspect_ratio": _RATIO,
              "reference_media": {**_REFS, "description": "Image/video/audio URLs or data URLs; refer to them as "
                                                          "@Image1, @Video1, @Audio1 in the prompt"},
              "video_mode": {"type": "string", "enum": ["edit", "extend"]},
          }, ("prompt",)),
    _tool("muse_task_status", "State of an image or video task; waits up to 45 seconds for it to finish. "
          "Completed tasks carry the media URL.", {"task_id": {"type": "string"}}, ("task_id",)),
    _tool("muse_pool_status", "How many accounts and slots are free, and how much quota is used."),
]
_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOLS}


def error(req_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


async def handle(payload: Any, handlers: dict[str, Callable[[dict], Any]], version: str) -> tuple[int, dict | None]:
    """One JSON-RPC message -> (HTTP status, body). Notifications have no body."""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
        return 400, error(None, -32600, "Expected one JSON-RPC 2.0 request")
    method, req_id = payload["method"], payload.get("id")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    if req_id is None:
        return 202, None

    def result(value: dict) -> tuple[int, dict]:
        return 200, {"jsonrpc": "2.0", "id": req_id, "result": value}

    if method == "initialize":
        asked = params.get("protocolVersion")
        return result({"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                       "capabilities": {"tools": {}},
                       "serverInfo": {"name": "muse2api", "version": version}})
    if method == "ping":
        return result({})
    if method == "tools/list":
        return result({"tools": TOOLS})
    if method != "tools/call":
        return 200, error(req_id, -32601, f"Method not found: {method}")

    name, args = params.get("name"), params.get("arguments")
    if name not in handlers:
        return 200, error(req_id, -32602, f"Unknown tool: {name}")
    args = {} if args is None else args
    problems = validate(args, _SCHEMAS[name])
    if problems:
        return 200, error(req_id, -32602, "; ".join(problems[:5]))
    failed = False
    try:
        out = handlers[name](args)
        if inspect.isawaitable(out):
            out = await out
    except Exception as exc:  # noqa: BLE001 - a failing tool is an answer, not a protocol error
        out, failed = f"Error: {getattr(exc, 'detail', None) or exc}", True
    text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
    return result({"content": [{"type": "text", "text": text}], "isError": failed})


def forward(line: str, url: str, key: str, timeout: float = 600.0) -> str | None:
    """Send one stdio line to the service; None when no reply is due."""
    import requests
    try:
        req_id = json.loads(line).get("id")
    except (ValueError, AttributeError):
        return json.dumps(error(None, -32700, "Parse error"))
    try:
        resp = requests.post(url, data=line.encode(), timeout=timeout,
                             headers={"Content-Type": "application/json", "x-api-key": key})
    except requests.RequestException as exc:
        return None if req_id is None else json.dumps(
            error(req_id, -32000, f"muse2api is not reachable at {url} ({type(exc).__name__})"))
    if req_id is None:
        return None
    try:
        body = resp.json()
        if body.get("jsonrpc") == "2.0":
            return json.dumps(body, ensure_ascii=False)
    except (ValueError, AttributeError):
        pass
    return json.dumps(error(req_id, -32000, f"HTTP {resp.status_code}" + (
        ": check MUSE2API_KEY" if resp.status_code == 401 else "")))


def main():
    url = os.environ.get("MUSE2API_URL", "http://127.0.0.1:18610").rstrip("/")
    url = url if url.endswith("/mcp") else url.removesuffix("/v1") + "/mcp"
    for stream in (sys.stdin, sys.stdout):
        stream.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        if line.strip():
            reply = forward(line, url, os.environ.get("MUSE2API_KEY", "").strip())
            if reply is not None:
                print(reply, flush=True)


if __name__ == "__main__":
    main()
