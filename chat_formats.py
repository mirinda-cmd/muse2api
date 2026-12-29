"""Translate Anthropic, OpenAI Responses and Gemini requests into chat-completions messages.

Everything here is a pure function on dicts, so app.py can treat every dialect the same way.
The Gemini part follows HadesDev99/muse2api (MIT).
"""
from __future__ import annotations

import json
from typing import Any

from chat_protocol import clean_id


def _json(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value if value is not None else {}, ensure_ascii=False)


def _dicts(value: Any) -> list[dict]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, (list, tuple)) else []


def _call(cid: Any, name: Any, args: Any) -> dict:
    return {"id": clean_id(cid), "type": "function", "function": {"name": str(name or ""), "arguments": _json(args)}}


def _image(url: str) -> dict:
    return {"type": "image_url", "image_url": {"url": url}}


# ---------------- Anthropic ----------------

def _anthropic_image(block: dict) -> dict | None:
    source = block.get("source") if isinstance(block.get("source"), dict) else {}
    if source.get("type") == "base64" and source.get("data"):
        return _image(f"data:{source.get('media_type') or 'image/png'};base64,{source['data']}")
    if source.get("type") == "url" and source.get("url"):
        return _image(str(source["url"]))
    return None


def _anthropic_text(value: Any) -> str:
    if isinstance(value, list):
        return "\n".join(str(b.get("text") or "") if isinstance(b, dict) else str(b) for b in value).strip()
    return str(value or "")


def anthropic_images(messages: list[dict]) -> list[dict]:
    """User messages holding just the images, including screenshots returned by tools."""
    out = []
    for message in messages:
        if str(message.get("role") or "").lower() != "user":
            continue
        blocks = _dicts(message.get("content"))
        blocks += [inner for b in blocks if b.get("type") == "tool_result" for inner in _dicts(b.get("content"))]
        images = [img for b in blocks if b.get("type") == "image" and (img := _anthropic_image(b))]
        if images:
            out.append({"role": "user", "content": images})
    return out


def anthropic_messages(system: Any, messages: list[dict]) -> list[dict]:
    """With tool calls and results kept structured, for requests that use tools."""
    out = []
    if _anthropic_text(system).strip():
        out.append({"role": "system", "content": _anthropic_text(system)})
    for message in messages:
        role = str(message.get("role") or "user").lower()
        content = message.get("content")
        if not isinstance(content, list):
            out.append({"role": role, "content": str(content or "")})
            continue
        texts, calls = [], []
        for block in content:
            if isinstance(block, str):
                texts.append(block)
            elif not isinstance(block, dict):
                continue
            elif block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
            elif block.get("type") == "image":
                texts.append("[图片]")
            elif block.get("type") == "tool_use":
                calls.append(_call(block.get("id"), block.get("name"), block.get("input")))
            elif block.get("type") == "tool_result":
                result = _anthropic_text(block.get("content")) or "(no output)"
                out.append({"role": "tool", "tool_call_id": clean_id(block.get("tool_use_id")),
                            "content": ("[error] " if block.get("is_error") else "") + result})
        if texts or calls:
            out.append({"role": role, "content": "\n".join(texts), "tool_calls": calls or None})
    return out


def anthropic_tool_blocks(calls: list[dict]) -> list[dict]:
    return [{"type": "tool_use", "id": clean_id(c["id"], "toolu"), "name": c["function"]["name"],
             "input": json.loads(c["function"]["arguments"])} for c in calls]


# ---------------- OpenAI Responses ----------------

def responses_messages(instructions: Any, items: Any) -> list[dict]:
    """Same as the plain-text conversion in app.py, with function calls kept structured."""
    out = [{"role": "system", "content": instructions}] if instructions else []
    if isinstance(items, str):
        return out + [{"role": "user", "content": items}]
    for item in items if isinstance(items, list) else ():
        if isinstance(item, str):
            out.append({"role": "user", "content": item})
        elif not isinstance(item, dict):
            continue
        elif item.get("role"):
            out.append({"role": item["role"], "content": item.get("content")})
        elif item.get("type") == "input_text":
            out.append({"role": "user", "content": item.get("text")})
        elif item.get("type") == "input_image":
            out.append({"role": "user", "content": [item]})
        elif item.get("type") == "function_call":
            call = _call(item.get("call_id") or item.get("id"), item.get("name"), item.get("arguments"))
            if out and out[-1]["role"] == "assistant" and out[-1].get("tool_calls"):
                out[-1]["tool_calls"].append(call)
            else:
                out.append({"role": "assistant", "content": None, "tool_calls": [call]})
        elif item.get("type") == "function_call_output":
            output = item.get("output")
            out.append({"role": "tool", "tool_call_id": clean_id(item.get("call_id")),
                        "content": _anthropic_text(output) if isinstance(output, list) else _json(output or "")})
    return out


# ---------------- Gemini ----------------

def gemini_messages(body: dict) -> list[dict]:
    out = []
    system = body.get("systemInstruction") or body.get("system_instruction")
    text = system if isinstance(system, str) else "\n".join(
        str(p.get("text") or "") for p in _dicts((system or {}).get("parts") if isinstance(system, dict) else None))
    if text.strip():
        out.append({"role": "system", "content": text})
    contents = body.get("contents")
    if isinstance(contents, str):
        contents = [{"parts": [{"text": contents}]}]
    for turn in _dicts(contents):
        role = "assistant" if str(turn.get("role") or "").lower() == "model" else "user"
        content, calls = [], []
        for part in _dicts(turn.get("parts")):
            blob = part.get("inlineData") or part.get("inline_data")
            link = part.get("fileData") or part.get("file_data")
            call = part.get("functionCall") or part.get("function_call")
            result = part.get("functionResponse") or part.get("function_response")
            if part.get("text") and not part.get("thought"):
                content.append({"type": "text", "text": str(part["text"])})
            elif isinstance(blob, dict) and blob.get("data"):
                mime = blob.get("mimeType") or blob.get("mime_type") or "image/png"
                content.append(_image(f"data:{mime};base64,{blob['data']}"))
            elif isinstance(link, dict) and (link.get("fileUri") or link.get("file_uri")):
                content.append(_image(str(link.get("fileUri") or link.get("file_uri"))))
            elif isinstance(call, dict) and call.get("name"):
                calls.append(_call(call.get("id") or f"call_{call['name']}", call["name"], call.get("args")))
            elif isinstance(result, dict):
                name = str(result.get("name") or "")
                out.append({"role": "tool", "name": name, "content": _json(result.get("response")),
                            "tool_call_id": clean_id(result.get("id") or f"call_{name}")})
        if content or calls:
            out.append({"role": role, "content": content, "tool_calls": calls or None})
    return out


def gemini_tools(body: dict) -> list[dict]:
    out = []
    for group in _dicts(body.get("tools")):
        for fn in _dicts(group.get("functionDeclarations") or group.get("function_declarations")):
            out.append({"name": fn.get("name"), "description": fn.get("description"),
                        "parameters": fn.get("parametersJsonSchema") or fn.get("parameters")})
    return out


def _gemini_config(body: dict) -> dict:
    config = body.get("generationConfig") or body.get("generation_config")
    return config if isinstance(config, dict) else {}


def gemini_response_format(body: dict) -> dict | None:
    config = _gemini_config(body)
    if str(config.get("responseMimeType") or config.get("response_mime_type") or "") != "application/json":
        return None
    schema = (config.get("responseJsonSchema") or config.get("response_json_schema")
              or config.get("responseSchema") or config.get("response_schema"))
    return {"type": "json_schema", "schema": schema} if isinstance(schema, dict) else {"type": "json_object"}


def gemini_tool_choice(body: dict) -> Any:
    config = body.get("toolConfig") or body.get("tool_config") or {}
    fn = config.get("functionCallingConfig") or config.get("function_calling_config") or {}
    mode = str(fn.get("mode") or "").upper()
    names = fn.get("allowedFunctionNames") or fn.get("allowed_function_names") or []
    if mode == "ANY" and len(names) == 1:
        return {"type": "function", "name": names[0]}
    return {"ANY": "required", "NONE": "none"}.get(mode, "auto")


def gemini_payload(model: str, parts: list[dict], usage: dict | None = None, finish: str | None = None) -> dict:
    candidate: dict[str, Any] = {"index": 0, "content": {"role": "model", "parts": parts}}
    if finish:
        candidate["finishReason"] = finish
    out: dict[str, Any] = {"candidates": [candidate], "modelVersion": model}
    if usage is not None:
        out["usageMetadata"] = {"promptTokenCount": usage["prompt_tokens"],
                                "candidatesTokenCount": usage["completion_tokens"],
                                "totalTokenCount": usage["total_tokens"]}
    return out


def gemini_call_parts(calls: list[dict]) -> list[dict]:
    return [{"functionCall": {"id": c["id"], "name": c["function"]["name"],
                              "args": json.loads(c["function"]["arguments"])}} for c in calls]
