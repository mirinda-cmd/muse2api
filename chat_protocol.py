"""Structured JSON replies and tool calls on top of a model that only returns prose.

muse.ai has neither feature, so both are asked for in the prompt and then checked here. A reply
that does not fit is sent back once more with the reasons before the request fails.

The "operation" wording and envelope come from HadesDev99/muse2api (MIT): asked for "tool calls",
Muse answers that it will not fake them. Differences: tool names must match (their fuzzy match can
turn getUser into setUser), and an envelope quoted inside prose needs the request's nonce.
"""
from __future__ import annotations

import json
import re
import secrets
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator

from engine import MuseGenerationError
from json_schema import validate

STRUCTURED_REPAIRS = 2
TOOL_REPAIRS = 1
_FENCE_RE = re.compile(r"```(?:json|javascript|js|python)?\s*([\s\S]*?)```", re.I)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def clean_id(raw: Any, prefix: str = "call") -> str:
    """Tool ids as the OpenAI and Anthropic SDKs accept them."""
    return _ID_RE.sub("", str(raw or "")) or f"{prefix}_{uuid.uuid4().hex[:20]}"


# ---------------- request side ----------------

def normalize_response_format(raw: Any) -> dict | None:
    """OpenAI `response_format` / Responses `text.format` -> {"schema": dict | None}, or None for text."""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or "").strip().lower()
    if kind == "json_object":
        return {"schema": None}
    if kind == "json_schema":
        holder = raw["json_schema"] if isinstance(raw.get("json_schema"), dict) else raw
        return {"schema": holder.get("schema") if isinstance(holder.get("schema"), dict) else None}
    return None


def normalize_tools(tools: Any) -> list[dict]:
    """Function tools of any dialect as {name, description, parameters}. Hosted tools are dropped."""
    out = []
    for tool in tools if isinstance(tools, list) else ():
        if not isinstance(tool, dict) or tool.get("type") not in (None, "function", "custom", "tool"):
            continue
        fn = tool["function"] if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        schema = fn.get("parameters") or fn.get("input_schema") or {}
        if not isinstance(name, str) or not name.strip():
            continue
        if tool.get("type") == "custom" and "input_schema" not in fn:
            continue                    # OpenAI's free-text tools take no JSON arguments
        out.append({"name": name.strip(), "description": str(fn.get("description") or ""),
                    "parameters": schema if isinstance(schema, dict) else {}})
    return out


def normalize_tool_choice(raw: Any) -> tuple[str, str | None]:
    """-> ("auto" | "none" | "required" | "named", name)."""
    if isinstance(raw, str):
        kind = raw.strip().lower()
        return ("required" if kind == "any" else kind if kind in ("none", "required") else "auto"), None
    if isinstance(raw, dict):
        kind = str(raw.get("type") or "").strip().lower()
        if kind in ("function", "tool"):
            holder = raw["function"] if isinstance(raw.get("function"), dict) else raw
            if isinstance(holder.get("name"), str) and holder["name"].strip():
                return "named", holder["name"].strip()
        return ("required" if kind in ("required", "any") else "none" if kind == "none" else "auto"), None
    return "auto", None


@dataclass
class ChatPlan:
    """One chat request after translation from its API dialect."""
    prompt: str
    spec: dict | None = None
    tools: list[dict] = field(default_factory=list)
    choice: tuple[str, str | None] = ("auto", None)
    parallel: bool = True
    nonce: str = field(default_factory=lambda: secrets.token_hex(4))

    def __post_init__(self):
        mode, name = self.choice
        if mode == "none" or self.spec:
            self.tools = []
        elif mode == "named":
            self.tools = [t for t in self.tools if t["name"] == name]

    @property
    def full_prompt(self) -> str:
        note = structured_prompt(self.spec) if self.spec else tools_prompt(self) if self.tools else ""
        return f"{self.prompt}\n\n{note}" if note else self.prompt


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def structured_prompt(spec: dict) -> str:
    head = ("IMPORTANT OUTPUT FORMAT:\nRespond ONLY with a single valid JSON {kind} "
            "(no markdown, no explanation, no surrounding text)")
    if spec.get("schema") is None:
        return head.format(kind="object") + "."
    return head.format(kind="value") + " that strictly conforms to this JSON Schema:\n" + _dumps(spec["schema"])


def tools_prompt(plan: ChatPlan) -> str:
    must = plan.choice[0] in ("required", "named")
    lines = [f"- name: {_dumps(t['name'])}"
             + (f", description: {_dumps(t['description'])}" if t["description"] else "")
             + f", args_schema: {_dumps(t['parameters'])}" for t in plan.tools]
    shape = f'{{"mode":"op","_nonce":"{plan.nonce}","ops":[{{"name":"<operation_name>","args":{{...}}}}]}}'
    if must:
        shapes = shape + "\nYou MUST emit at least one operation."
    else:
        shapes = (f'1) {shape}\n2) {{"mode":"reply","text":"<direct answer if no operation is needed>"}}\n'
                  'Prefer "op" whenever an available operation applies.')
    return (
        "Task: Convert the conversation above into a single JSON object representing the next step for our "
        "downstream application. You do NOT need to execute shell, file or web actions yourself; emit them as "
        'operations and the downstream app runs them. If the user asks for an image or video and no operation '
        "below makes one, create it with your own built-in generator first, then use \"mode\":\"reply\".\n\n"
        "Available operations:\n" + "\n".join(lines)
        + "\n\nIMPORTANT OUTPUT FORMAT: Respond ONLY with a single valid JSON object (no markdown fences, no "
        "commentary) matching:\n" + shapes
        + ("\nYou may put several independent operations in \"ops\"." if plan.parallel
           else "\nInclude AT MOST ONE operation in \"ops\".")
        + ' Copy "_nonce" verbatim.')


# ---------------- reply side ----------------

def _loads(text: str) -> Any:
    """Parse JSON, tolerating a markdown fence and trailing commas. Raises ValueError."""
    text = text.strip()
    fenced = _FENCE_RE.fullmatch(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(_TRAILING_COMMA_RE.sub(r"\1", text))


def _embedded(text: str) -> Iterator[Any]:
    """JSON objects and arrays found inside prose, in order."""
    decoder, pos = json.JSONDecoder(), 0
    while True:
        match = re.compile(r"[{\[]").search(text, pos)
        if not match:
            return
        try:
            obj, end = decoder.raw_decode(text, match.start())
            yield obj
            pos = end
        except ValueError:
            pos = match.start() + 1


def parse_structured(reply: str, spec: dict) -> tuple[str | None, list[str]]:
    """-> (JSON text, []) or (None, reasons)."""
    try:
        candidates = [_loads(reply)]
    except (ValueError, RecursionError):
        candidates = [obj for obj in _embedded(reply) if isinstance(obj, (dict, list))]
    if not candidates:
        return None, ["the reply is not valid JSON"]
    errors: list[str] = []
    for obj in candidates:
        found = validate(obj, spec["schema"] if spec.get("schema") is not None else {"type": "object"})
        if not found:
            return json.dumps(obj, ensure_ascii=False), []
        errors = errors or found
    return None, errors


def _is_envelope(obj: Any) -> bool:
    return isinstance(obj, dict) and (obj.get("mode") in ("op", "reply") or isinstance(obj.get("ops"), list))


def _match_name(raw: Any, tools: list[dict]) -> str | None:
    """Exact name, or the only one that differs just in case and punctuation."""
    names = [t["name"] for t in tools]
    if raw in names:
        return raw
    plain = re.sub(r"[^a-z0-9]", "", str(raw or "").lower())
    same = [n for n in names if plain and re.sub(r"[^a-z0-9]", "", n.lower()) == plain]
    return same[0] if len(same) == 1 else None


def parse_tool_reply(reply: str, plan: ChatPlan) -> tuple[list[dict], str, list[str]]:
    """-> (OpenAI tool_calls, answer text, reasons the reply is unusable)."""
    must = plan.choice[0] in ("required", "named")
    try:
        whole = _loads(reply)
    except (ValueError, RecursionError):
        whole = None
    envelope = whole if _is_envelope(whole) else None
    if envelope is None:
        envelope = next((o for o in _embedded(reply) if _is_envelope(o)
                         and (o.get("mode") == "reply" or o.get("_nonce") == plan.nonce)), None)
    if envelope is None:
        if must:
            return [], "", ["the reply contains no operation"]
        if re.match(r'\s*(?:```(?:json)?\s*)?\{\s*"(?:mode|ops|_nonce)"', reply):
            return [], "", ["the reply is not valid JSON"]
        return [], reply.strip(), []
    if envelope.get("_nonce", plan.nonce) != plan.nonce:
        return [], "", ['"_nonce" does not match']
    ops = envelope.get("ops")
    if envelope.get("mode") == "reply" and not ops:
        if must:
            return [], "", ["an operation is required, not a reply"]
        return [], str(envelope.get("text") or ""), []

    calls, errors = [], []
    for op in ops if isinstance(ops, list) else ():
        name = _match_name(op.get("name"), plan.tools) if isinstance(op, dict) else None
        if not name:
            errors.append(f"unknown operation {op.get('name') if isinstance(op, dict) else op!r}")
            continue
        args = next((op[k] for k in ("args", "arguments", "parameters") if op.get(k) is not None), {})
        if isinstance(args, str):
            try:
                args = _loads(args)
            except ValueError:
                pass
        schema = next(t["parameters"] for t in plan.tools if t["name"] == name)
        bad = validate(args, {"type": "object"}) or validate(args, schema)
        if bad:
            errors += [f"{name}: {e}" for e in bad]
            continue
        calls.append({"id": "call_" + uuid.uuid4().hex[:20], "type": "function",
                      "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}})
    if errors or not calls:
        return [], "", errors or ['"ops" is empty']
    return calls if plan.parallel else calls[:1], "", []


def run_turn(plan: ChatPlan, ask: Callable[[str], Iterable[tuple[str, Any]]]) -> Iterator[tuple[str, Any]]:
    """Events of one finished turn: text, reasoning, media, ping, and calls (at most once, last).

    `ask(prompt)` sends one message to Muse and yields its events. Plain chats pass straight
    through; replies that must parse are held back until they do.
    """
    if not plan.spec and not plan.tools:
        yield from ask(plan.prompt)
        return
    prompt = plan.full_prompt
    reply, errors = "", []
    for attempt in range(1 + (STRUCTURED_REPAIRS if plan.spec else TOOL_REPAIRS)):
        message = prompt
        if attempt:
            message += ("\n\nYour previous output was rejected:\n" + reply[:6000] + "\n\nReasons:\n"
                        + "\n".join(f"- {e}" for e in errors[:6])
                        + "\nReturn ONLY the corrected JSON, with no other text.")
        parts, media = [], []
        for kind, value in ask(message):
            if kind == "text":
                parts.append(value)
            elif kind == "media":
                media.append(value)
            else:
                yield kind, value
        reply = "".join(parts)
        if plan.spec:
            text, errors = parse_structured(reply, plan.spec)
            if text is not None:
                yield "text", text
                return
            continue
        calls, text, errors = parse_tool_reply(reply, plan)
        if not errors:
            if text:
                yield "text", text
            for item in media:
                yield "media", item
            if calls:
                yield "calls", calls
            return
    what = "JSON 格式" if plan.spec else "工具调用格式"
    raise MuseGenerationError(f"Muse 的回复不符合要求的{what}: {'; '.join(errors[:3])[:300]}")
