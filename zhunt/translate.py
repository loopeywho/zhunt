"""Translation between the inbound dialects and OpenAI Chat Completions.

Chat Completions is the one format zhunt sends to providers. Requests arriving as
OpenAI Responses or Anthropic Messages are turned into it, and the answers (JSON
or a stream) are turned back. Anthropic is the one provider that needs the
reverse: Chat Completions out, Anthropic Messages on the wire.
"""

from __future__ import annotations

import itertools
import json
import re
import time
from collections.abc import AsyncIterator, Mapping
from typing import Any
from uuid import uuid4

from zhunt.adapters.base import text_content

_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"
_THINK_BLOCK = re.compile(r"<think>(.*?)</think>", re.DOTALL)

# Anthropic requires max_tokens; LiteLLM's default when a caller sent none.
DEFAULT_ANTHROPIC_MAX_TOKENS = 4096

_TO_ANTHROPIC_STOP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}
_TO_CHAT_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:24]}"


def _items(value: Any) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _json_object(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, Mapping):
        return dict(arguments)
    try:
        parsed = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _first_choice(response: Mapping[str, Any]) -> tuple[Mapping[str, Any], str | None]:
    """The first choice's message and finish reason."""

    choices = _items(response.get("choices"))
    if not choices:
        return {}, None
    message = choices[0].get("message")
    return (message if isinstance(message, Mapping) else {}), choices[0].get("finish_reason")


def _usage(response: Mapping[str, Any]) -> tuple[int, int] | None:
    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        return None
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    if not isinstance(prompt, int) or not isinstance(completion, int):
        return None
    return prompt, completion


def _image_url(url: str) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": url}}


def _user_content(parts: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """Plain text when there are no images: every provider takes a string."""

    if all(part["type"] == "text" for part in parts):
        return "\n".join(part["text"] for part in parts)
    return parts


def _function_tool(name: Any, description: Any, parameters: Any, strict: Any = None) -> dict:
    function: dict[str, Any] = {
        "name": name,
        "parameters": parameters if isinstance(parameters, Mapping)
        else {"type": "object", "properties": {}},
    }
    if isinstance(description, str) and description:
        function["description"] = description
    if isinstance(strict, bool):
        function["strict"] = strict
    return {"type": "function", "function": function}


def _tool_call(call_id: Any, name: Any, arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments if arguments is not None else {})
    return {
        "id": call_id if isinstance(call_id, str) and call_id else _new_id("call"),
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _sort_json_keys(value: Any) -> Any:
    """Recursively sort mapping keys while preserving list order and values."""

    if isinstance(value, Mapping):
        return {
            key: _sort_json_keys(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, list):
        return [_sort_json_keys(item) for item in value]
    return value


def _normalize_system_content(content: Any) -> Any:
    """Normalize an array of text-only system blocks to a single canonical string."""

    if not isinstance(content, list):
        return content
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            if item:
                parts.append(item)
            continue
        if isinstance(item, Mapping) and item.get("type") in (
            None, "text", "input_text", "output_text"
        ):
            text = item.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
            continue
        # Non-text block (e.g. image): keep structure, canonicalize keys only.
        return [_sort_json_keys(block) for block in content]
    return "\n".join(parts)


def canonicalize_for_prefix_cache(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministically canonicalize a local inference payload for prefix-cache reuse.

    Recursively sorts JSON tool/schema keys and normalizes array ``system`` prompts
    so coding agents (Claude Code, Codex, Hermes) produce byte-stable prompt prefixes
    without altering semantic content or mutating ``payload``.
    """

    out: dict[str, Any] = dict(payload)
    if isinstance(out.get("system"), list):
        out["system"] = _normalize_system_content(out["system"])
    if isinstance(out.get("tools"), list):
        out["tools"] = [_sort_json_keys(tool) for tool in out["tools"]]
    for key in ("tool_choice", "response_format", "text"):
        if isinstance(out.get(key), Mapping):
            out[key] = _sort_json_keys(out[key])
    for seq_key in ("messages", "input"):
        items = out.get(seq_key)
        if not isinstance(items, list):
            continue
        normalized_items: list[Any] = []
        for item in items:
            if (
                isinstance(item, Mapping)
                and item.get("role") in ("system", "developer")
                and isinstance(item.get("content"), list)
            ):
                normalized_items.append(
                    {**item, "content": _normalize_system_content(item.get("content"))}
                )
            else:
                normalized_items.append(item)
        out[seq_key] = normalized_items
    return out


def _extract_cache_control(blocks: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Return a copy of the last valid ``cache_control`` mapping on ``blocks``."""

    found: dict[str, Any] | None = None
    for block in blocks:
        cc = block.get("cache_control")
        if isinstance(cc, Mapping):
            found = dict(cc)
    return found


def _split_think_content(text: str) -> list[dict[str, Any]]:
    """Split inline ``<think>...</think>`` tags into Anthropic thinking/text blocks."""

    if not text:
        return []
    if _THINK_OPEN not in text or _THINK_CLOSE not in text:
        return [{"type": "text", "text": text}]
    blocks: list[dict[str, Any]] = []
    pos = 0
    after_think = False
    for match in _THINK_BLOCK.finditer(text):
        before = text[pos:match.start()]
        if after_think:
            before = before.lstrip("\n")
        if before:
            blocks.append({"type": "text", "text": before})
        thought = match.group(1)
        if thought:
            blocks.append({"type": "thinking", "thinking": thought})
        pos = match.end()
        after_think = True
    tail = text[pos:]
    if after_think:
        tail = tail.lstrip("\n")
    if tail:
        blocks.append({"type": "text", "text": tail})
    return blocks


def _partial_tag_suffix(text: str, tag: str) -> int:
    """Length of the longest suffix of ``text`` that is a non-empty prefix of ``tag``."""

    max_len = min(len(text), len(tag) - 1)
    for size in range(max_len, 0, -1):
        if text.endswith(tag[:size]):
            return size
    return 0


class _ThinkStreamParser:
    """Incremental parser splitting streamed ``<think>...</think>`` tags cleanly."""

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""
        self._trim_leading_newline = False

    def feed(self, text: str) -> list[tuple[str, str]]:
        self._buf += text
        out: list[tuple[str, str]] = []
        while self._buf:
            if not self._in_think:
                idx = self._buf.find(_THINK_OPEN)
                if idx != -1:
                    before = self._buf[:idx]
                    self._buf = self._buf[idx + len(_THINK_OPEN):]
                    self._emit_text(out, before)
                    self._in_think = True
                    continue
                hold = _partial_tag_suffix(self._buf, _THINK_OPEN)
                safe = self._buf[:-hold] if hold else self._buf
                self._buf = self._buf[len(safe):]
                self._emit_text(out, safe)
                break
            idx = self._buf.find(_THINK_CLOSE)
            if idx != -1:
                thought = self._buf[:idx]
                self._buf = self._buf[idx + len(_THINK_CLOSE):]
                if thought:
                    out.append(("thinking", thought))
                self._in_think = False
                self._trim_leading_newline = True
                continue
            hold = _partial_tag_suffix(self._buf, _THINK_CLOSE)
            safe = self._buf[:-hold] if hold else self._buf
            self._buf = self._buf[len(safe):]
            if safe:
                out.append(("thinking", safe))
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        if not self._buf:
            return []
        rest, self._buf = self._buf, ""
        out: list[tuple[str, str]] = []
        if self._in_think:
            out.append(("thinking", rest))
        else:
            self._emit_text(out, rest)
        return out

    def _emit_text(self, out: list[tuple[str, str]], piece: str) -> None:
        if not piece:
            return
        if self._trim_leading_newline:
            piece = piece.lstrip("\n")
            if not piece:
                return
            self._trim_leading_newline = False
        out.append(("text", piece))


# -- Anthropic Messages -> Chat Completions ------------------------------------------


def anthropic_to_chat_request(
    messages: list[Any], params: Mapping[str, Any]
) -> dict[str, Any]:
    chat: list[dict[str, Any]] = []
    raw_system = params.get("system")
    system = text_content(raw_system)
    if system:
        system_message: dict[str, Any] = {"role": "system", "content": system}
        if isinstance(raw_system, list):
            cc = _extract_cache_control(_items(raw_system))
            if cc is not None:
                system_message["cache_control"] = cc
        chat.append(system_message)
    for message in _items(messages):
        role, content = message.get("role"), message.get("content")
        if isinstance(content, str):
            entry: dict[str, Any] = {"role": role, "content": content}
            if isinstance(message.get("cache_control"), Mapping):
                entry["cache_control"] = dict(message["cache_control"])
            chat.append(entry)
        elif role == "assistant":
            chat.append(_anthropic_assistant(_items(content)))
        else:
            chat.extend(_anthropic_user(_items(content)))
    request: dict[str, Any] = {"messages": chat}
    tools: list[dict[str, Any]] = []
    for t in _items(params.get("tools")):
        if "input_schema" not in t:  # server tools (web search...) have none and are dropped
            continue
        tool = _function_tool(t.get("name"), t.get("description"), t.get("input_schema"))
        if isinstance(t.get("cache_control"), Mapping):
            tool["cache_control"] = dict(t["cache_control"])
        tools.append(tool)
    if tools:
        request["tools"] = tools
        choice = _anthropic_tool_choice(params.get("tool_choice"))
        if choice is not None:
            request["tool_choice"] = choice
    for source, target in (
        ("max_tokens", "max_tokens"),
        ("temperature", "temperature"),
        ("top_p", "top_p"),
        ("stop_sequences", "stop"),
    ):
        if params.get(source) is not None:
            request[target] = params[source]
    return request


def _anthropic_assistant(blocks: list[Mapping[str, Any]]) -> dict[str, Any]:
    text = "".join(b.get("text") or "" for b in blocks if b.get("type") == "text")
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    calls = [
        _tool_call(b.get("id"), b.get("name"), b.get("input"))
        for b in blocks
        if b.get("type") == "tool_use"
    ]
    if calls:
        message["tool_calls"] = calls
    cc = _extract_cache_control(blocks)
    if cc is not None:
        message["cache_control"] = cc
    return message


def _anthropic_user(blocks: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Tool results become tool messages (first, so they follow the assistant's
    calls); everything else one user message."""

    tool_messages: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    user_cc: dict[str, Any] | None = None
    for block in blocks:
        kind = block.get("type")
        cc = dict(block["cache_control"]) if isinstance(block.get("cache_control"), Mapping) else None
        if kind == "tool_result":
            tool_msg: dict[str, Any] = {
                "role": "tool",
                "tool_call_id": block.get("tool_use_id"),
                "content": text_content(block.get("content")),
            }
            if cc is not None:
                tool_msg["cache_control"] = cc
            tool_messages.append(tool_msg)
        elif kind == "text":
            parts.append({"type": "text", "text": block.get("text") or ""})
            if cc is not None:
                user_cc = cc
        elif kind == "image":
            source = block.get("source")
            if isinstance(source, Mapping) and source.get("type") == "base64":
                parts.append(
                    _image_url(f"data:{source.get('media_type')};base64,{source.get('data')}")
                )
                if cc is not None:
                    user_cc = cc
            elif isinstance(source, Mapping) and isinstance(source.get("url"), str):
                parts.append(_image_url(source["url"]))
                if cc is not None:
                    user_cc = cc
    if parts:
        user_msg: dict[str, Any] = {"role": "user", "content": _user_content(parts)}
        if user_cc is not None:
            user_msg["cache_control"] = user_cc
        tool_messages.append(user_msg)
    return tool_messages


def _anthropic_tool_choice(choice: Any) -> Any:
    if not isinstance(choice, Mapping):
        return None
    kind = choice.get("type")
    if kind == "tool":
        return {"type": "function", "function": {"name": choice.get("name")}}
    return {"auto": "auto", "any": "required", "none": "none"}.get(kind)


def chat_to_anthropic(response: Mapping[str, Any], model: str) -> dict[str, Any]:
    message, finish = _first_choice(response)
    content: list[dict[str, Any]] = []
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        content.append({"type": "thinking", "thinking": reasoning})
    text = text_content(message.get("content")) or message.get("refusal") or ""
    if text:
        content.extend(_split_think_content(text))
    for call in _items(message.get("tool_calls")):
        function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
        content.append(
            {
                "type": "tool_use",
                "id": call.get("id") or _new_id("toolu"),
                "name": function.get("name") or "",
                "input": _json_object(function.get("arguments")),
            }
        )
    usage = _usage(response) or (0, 0)
    return {
        "id": _new_id("msg"),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": _TO_ANTHROPIC_STOP.get(finish, "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
    }


async def chat_stream_to_anthropic(
    chunks: AsyncIterator[Mapping[str, Any]], model: str
) -> AsyncIterator[dict[str, Any]]:
    """Chat Completions chunks as Anthropic stream events."""

    yield {
        "type": "message_start",
        "message": {
            "id": _new_id("msg"),
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }
    index = -1
    open_block: Any = None  # "thinking", "text", or ("tool", chat tool index)
    open_index = -1
    tool_blocks: dict[int, int] = {}
    think_parser = _ThinkStreamParser()
    finish: str | None = None
    usage: tuple[int, int] | None = None

    def _emit_segment(kind: str, piece: str) -> list[dict[str, Any]]:
        nonlocal index, open_block, open_index
        events: list[dict[str, Any]] = []
        if not piece:
            return events
        if open_block != kind:
            if open_block is not None:
                events.append({"type": "content_block_stop", "index": open_index})
            index += 1
            open_block = kind
            open_index = index
            if kind == "thinking":
                block = {"type": "thinking", "thinking": ""}
            else:
                block = {"type": "text", "text": ""}
            events.append({"type": "content_block_start", "index": index, "content_block": block})
        if kind == "thinking":
            delta_body = {"type": "thinking_delta", "thinking": piece}
        else:
            delta_body = {"type": "text_delta", "text": piece}
        events.append({"type": "content_block_delta", "index": open_index, "delta": delta_body})
        return events

    async for chunk in chunks:
        if not isinstance(chunk, Mapping):
            continue
        usage = _usage(chunk) or usage
        for choice in _items(chunk.get("choices"))[:1]:
            delta = choice.get("delta") if isinstance(choice.get("delta"), Mapping) else {}
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                for event in _emit_segment("thinking", reasoning):
                    yield event
            text = delta.get("content")
            if isinstance(text, str) and text:
                for seg_kind, seg_text in think_parser.feed(text):
                    for event in _emit_segment(seg_kind, seg_text):
                        yield event
            raw_calls = _items(delta.get("tool_calls"))
            if raw_calls:
                for seg_kind, seg_text in think_parser.flush():
                    for event in _emit_segment(seg_kind, seg_text):
                        yield event
            for call in raw_calls:
                raw_pos = call.get("index")
                position = raw_pos if isinstance(raw_pos, int) else 0
                function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
                if position not in tool_blocks:
                    if open_block is not None:
                        yield {"type": "content_block_stop", "index": open_index}
                    index += 1
                    tool_blocks[position] = index
                    open_block = ("tool", position)
                    open_index = index
                    raw_id = call.get("id")
                    call_id = raw_id if isinstance(raw_id, str) and raw_id else _new_id("toolu")
                    raw_name = function.get("name")
                    tool_name = raw_name if isinstance(raw_name, str) else ""
                    yield {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {
                            "type": "tool_use",
                            "id": call_id,
                            "name": tool_name,
                            "input": {},
                        },
                    }
                arguments = function.get("arguments")
                if isinstance(arguments, Mapping):
                    arguments = json.dumps(arguments)
                if isinstance(arguments, str) and arguments:
                    yield {
                        "type": "content_block_delta",
                        "index": tool_blocks[position],
                        "delta": {"type": "input_json_delta", "partial_json": arguments},
                    }
            raw_finish = choice.get("finish_reason")
            if isinstance(raw_finish, str) and raw_finish:
                finish = raw_finish
    for seg_kind, seg_text in think_parser.flush():
        for event in _emit_segment(seg_kind, seg_text):
            yield event
    if open_block is not None:
        yield {"type": "content_block_stop", "index": open_index}
    input_tokens, output_tokens = usage or (0, 0)
    yield {
        "type": "message_delta",
        "delta": {"stop_reason": _TO_ANTHROPIC_STOP.get(finish, "end_turn"), "stop_sequence": None},
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }
    yield {"type": "message_stop"}


# -- Chat Completions -> Anthropic Messages (the premium provider) --------------------


def chat_to_anthropic_request(body: Mapping[str, Any]) -> dict[str, Any]:
    system_blocks: list[dict[str, Any]] = []
    has_system_cc = False
    messages: list[dict[str, Any]] = []
    for message in _items(body.get("messages")):
        role, content = message.get("role"), message.get("content")
        msg_cc = dict(message["cache_control"]) if isinstance(message.get("cache_control"), Mapping) else None
        if role in ("system", "developer"):
            text = text_content(content)
            if text:
                block: dict[str, Any] = {"type": "text", "text": text}
                if msg_cc is not None:
                    block["cache_control"] = msg_cc
                    has_system_cc = True
                system_blocks.append(block)
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = text_content(content)
            if text:
                blocks.append({"type": "text", "text": text})
            for call in _items(message.get("tool_calls")):
                function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.get("id") or _new_id("toolu"),
                        "name": function.get("name"),
                        "input": _json_object(function.get("arguments")),
                    }
                )
            if blocks and msg_cc is not None:
                blocks[-1]["cache_control"] = msg_cc
            _append(messages, "assistant", blocks)
        elif role in ("tool", "function"):
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": message.get("tool_call_id"),
                "content": text_content(content),
            }
            if msg_cc is not None:
                result["cache_control"] = msg_cc
            _append(messages, "user", [result])
        else:
            user_blocks = _anthropic_blocks(content)
            if user_blocks and msg_cc is not None:
                user_blocks[-1]["cache_control"] = msg_cc
            _append(messages, "user", user_blocks)
    request: dict[str, Any] = {
        "model": body.get("model"),
        "messages": messages,
        "max_tokens": body.get("max_tokens")
        or body.get("max_completion_tokens")
        or DEFAULT_ANTHROPIC_MAX_TOKENS,
    }
    if system_blocks:
        if has_system_cc:
            request["system"] = system_blocks
        else:
            request["system"] = "\n".join(b["text"] for b in system_blocks)
    for key in ("temperature", "top_p"):
        if body.get(key) is not None:
            request[key] = body[key]
    stop = body.get("stop")
    if stop:
        request["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    tools = []
    for tool in _items(body.get("tools")):
        function = tool.get("function") if isinstance(tool.get("function"), Mapping) else {}
        anthropic_tool: dict[str, Any] = {
            "name": function.get("name"),
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        }
        if function.get("description"):
            anthropic_tool["description"] = function["description"]
        if isinstance(tool.get("cache_control"), Mapping):
            anthropic_tool["cache_control"] = dict(tool["cache_control"])
        tools.append(anthropic_tool)
    if tools:
        request["tools"] = tools
        choice = body.get("tool_choice")
        if isinstance(choice, Mapping):
            name = choice.get("function", {}).get("name") if isinstance(choice.get("function"), Mapping) else None
            request["tool_choice"] = {"type": "tool", "name": name}
        elif choice in ("auto", "required", "none"):
            request["tool_choice"] = {"type": {"auto": "auto", "required": "any", "none": "none"}[choice]}
    return request


def _anthropic_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    for part in _items(content):
        if part.get("type") == "text" and part.get("text"):
            blocks.append({"type": "text", "text": part["text"]})
        elif part.get("type") == "image_url":
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, Mapping) else image
            if not isinstance(url, str):
                continue
            if url.startswith("data:") and ";base64," in url:
                media_type, data = url[5:].split(";base64,", 1)
                source = {"type": "base64", "media_type": media_type, "data": data}
            else:
                source = {"type": "url", "url": url}
            blocks.append({"type": "image", "source": source})
    return blocks


def _append(messages: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]) -> None:
    """Anthropic wants strictly alternating roles, so same-role turns merge."""

    if not blocks:
        return
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"].extend(blocks)
    else:
        messages.append({"role": role, "content": blocks})


def anthropic_to_chat(reply: Mapping[str, Any], model: str) -> dict[str, Any]:
    blocks = _items(reply.get("content"))
    text = "".join(b.get("text") or "" for b in blocks if b.get("type") == "text")
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    calls = [
        _tool_call(b.get("id"), b.get("name"), b.get("input"))
        for b in blocks
        if b.get("type") == "tool_use"
    ]
    if calls:
        message["tool_calls"] = calls
    usage = reply.get("usage") if isinstance(reply.get("usage"), Mapping) else {}
    prompt, completion = usage.get("input_tokens") or 0, usage.get("output_tokens") or 0
    return {
        "id": reply.get("id") or _new_id("chatcmpl"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": _TO_CHAT_FINISH.get(reply.get("stop_reason"), "stop"),
            }
        ],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }


async def anthropic_stream_to_chat(
    events: AsyncIterator[Mapping[str, Any]], model: str
) -> AsyncIterator[dict[str, Any]]:
    """Anthropic stream events as Chat Completions chunks."""

    chunk_id, created = _new_id("chatcmpl"), int(time.time())
    tool_index: dict[int, int] = {}
    prompt = 0

    def chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> dict[str, Any]:
        return {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            **extra,
        }

    async for event in events:
        if not isinstance(event, Mapping):
            continue
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message") if isinstance(event.get("message"), Mapping) else {}
            usage = message.get("usage") if isinstance(message.get("usage"), Mapping) else {}
            prompt = usage.get("input_tokens") or 0
            yield chunk({"role": "assistant", "content": ""})
        elif kind == "content_block_start":
            block = event.get("content_block") if isinstance(event.get("content_block"), Mapping) else {}
            if block.get("type") == "tool_use":
                raw_idx = event.get("index")
                block_idx = raw_idx if isinstance(raw_idx, int) else 0
                position = tool_index.setdefault(block_idx, len(tool_index))
                yield chunk({"tool_calls": [{
                    "index": position, "id": block.get("id"), "type": "function",
                    "function": {"name": block.get("name") or "", "arguments": ""},
                }]})
        elif kind == "content_block_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), Mapping) else {}
            if delta.get("type") == "text_delta":
                yield chunk({"content": delta.get("text") or ""})
            elif delta.get("type") == "input_json_delta":
                raw_idx = event.get("index")
                block_idx = raw_idx if isinstance(raw_idx, int) else 0
                position = tool_index.get(block_idx, 0)
                yield chunk({"tool_calls": [{
                    "index": position, "function": {"arguments": delta.get("partial_json") or ""},
                }]})
        elif kind == "message_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), Mapping) else {}
            usage = event.get("usage") if isinstance(event.get("usage"), Mapping) else {}
            completion = usage.get("output_tokens") or 0
            prompt = usage.get("input_tokens") or prompt
            yield chunk(
                {},
                _TO_CHAT_FINISH.get(delta.get("stop_reason"), "stop"),
                usage={
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "total_tokens": prompt + completion,
                },
            )


# -- OpenAI Responses -> Chat Completions ---------------------------------------------


def responses_to_chat_request(input_value: Any, params: Mapping[str, Any]) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    seen_non_system = False
    instructions = text_content(params.get("instructions"))
    if instructions:
        messages.append({"role": "system", "content": instructions})
    if isinstance(input_value, str):
        messages.append({"role": "user", "content": input_value})
        seen_non_system = True
    for item in _items(input_value):
        kind = item.get("type") or ("message" if "role" in item else None)
        if kind == "message":
            msg = _responses_message(item, mid_conversation=seen_non_system)
            if msg["role"] != "system":
                seen_non_system = True
            messages.append(msg)
        elif kind in ("function_call", "custom_tool_call"):
            seen_non_system = True
            arguments = (json.dumps({"input": item.get("input", "")})
                         if kind == "custom_tool_call" else item.get("arguments"))
            call = _tool_call(item.get("call_id"), item.get("name"), arguments)
            last = messages[-1] if messages else None
            if last is not None and last["role"] == "assistant":
                last.setdefault("tool_calls", []).append(call)
            else:
                messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
        elif kind in ("function_call_output", "custom_tool_call_output"):
            seen_non_system = True
            output = item.get("output")
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.get("call_id"),
                    "content": output if isinstance(output, str) else text_content(output)
                    or json.dumps(output),
                }
            )
    request: dict[str, Any] = {"messages": messages}
    tools = [
        _function_tool(t.get("name"), t.get("description"), t.get("parameters"), t.get("strict"))
        for t in _items(params.get("tools"))
        if t.get("type") == "function"  # built-in tools (web search...) are dropped
    ]
    for tool in _items(params.get("tools")):
        if tool.get("type") == "custom":
            description = (tool.get("description") or "") + "\nPass the raw tool input as the input string."
            tools.append(_function_tool(tool.get("name"), description, {
                "type": "object", "properties": {"input": {"type": "string"}},
                "required": ["input"], "additionalProperties": False,
            }))
    if tools:
        request["tools"] = tools
        choice = params.get("tool_choice")
        if choice in ("auto", "required", "none"):
            request["tool_choice"] = choice
        elif isinstance(choice, Mapping) and choice.get("type") in ("function", "custom"):
            request["tool_choice"] = {"type": "function", "function": {"name": choice.get("name")}}
        if isinstance(params.get("parallel_tool_calls"), bool):
            request["parallel_tool_calls"] = params["parallel_tool_calls"]
    for source, target in (
        ("max_output_tokens", "max_tokens"),
        ("temperature", "temperature"),
        ("top_p", "top_p"),
    ):
        if params.get(source) is not None:
            request[target] = params[source]
    text = params.get("text")
    fmt = text.get("format") if isinstance(text, Mapping) else None
    if isinstance(fmt, Mapping) and fmt.get("type") == "json_schema":
        schema = {k: fmt[k] for k in ("name", "schema", "strict", "description") if k in fmt}
        request["response_format"] = {"type": "json_schema", "json_schema": schema}
    elif isinstance(fmt, Mapping) and fmt.get("type") == "json_object":
        request["response_format"] = {"type": "json_object"}
    return request


def _responses_message(
    item: Mapping[str, Any], *, mid_conversation: bool = False
) -> dict[str, Any]:
    role = item.get("role")
    if role == "developer":
        # Leading developer messages become system; mid-conversation developer messages
        # become user so local Qwen Jinja templates never reject mid-chat system roles.
        role = "user" if mid_conversation else "system"
    elif role == "system" and mid_conversation:
        role = "user"
    content = item.get("content")
    if isinstance(content, str):
        return {"role": role, "content": content}
    parts: list[dict[str, Any]] = []
    for part in _items(content):
        kind = part.get("type")
        if kind in ("input_text", "output_text", "text"):
            parts.append({"type": "text", "text": part.get("text") or ""})
        elif kind == "refusal":
            parts.append({"type": "text", "text": part.get("refusal") or ""})
        elif kind == "input_image" and isinstance(part.get("image_url"), str):
            parts.append(_image_url(part["image_url"]))
    if role != "user":
        return {"role": role, "content": "\n".join(p.get("text", "") for p in parts)}
    return {"role": role, "content": _user_content(parts)}


def _response_object(
    response_id: str,
    created: int,
    model: str,
    output: list[dict[str, Any]],
    status: str,
    usage: tuple[int, int] | None,
) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": created,
        "status": status,
        "model": model,
        "output": output,
        "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
        "error": None,
        "usage": None if usage is None else {
            "input_tokens": usage[0],
            "output_tokens": usage[1],
            "total_tokens": usage[0] + usage[1],
        },
    }


def _message_item(item_id: str, text: str, status: str, kind: str = "output_text") -> dict:
    part = (
        {"type": "refusal", "refusal": text}
        if kind == "refusal"
        else {"type": "output_text", "text": text, "annotations": []}
    )
    return {
        "type": "message",
        "id": item_id,
        "status": status,
        "role": "assistant",
        "content": [part] if status == "completed" else [],
    }


def _call_item(item_id: str, call_id: Any, name: Any, arguments: str, status: str,
               custom_tools: frozenset[str] = frozenset()) -> dict:
    if name in custom_tools:
        raw = json.loads(arguments)["input"] if arguments else ""
        if not isinstance(raw, str):
            raise ValueError("Custom tool input must be a string")
        return {"type": "custom_tool_call", "id": item_id, "call_id": call_id,
                "name": name, "input": raw, "status": status}
    return {
        "type": "function_call",
        "id": item_id,
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        "status": status,
    }


def _response_tool_name(name: Any, tool_names: frozenset[str]) -> Any:
    # Some Chat providers leak Harmony channel markers into tool names.
    # Only recover an exact advertised tool with a known marker; never guess.
    if isinstance(name, str):
        base, marker, channel = name.partition("<|channel|>")
        if marker and base in tool_names and channel in {"analysis", "commentary", "json", "final"}:
            return base
    return name


def chat_to_responses(response: Mapping[str, Any], model: str, custom_tools: frozenset[str] = frozenset(),
                      tool_names: frozenset[str] = frozenset()) -> dict[str, Any]:
    message, finish = _first_choice(response)
    output: list[dict[str, Any]] = []
    text = text_content(message.get("content"))
    if text:
        output.append(_message_item(_new_id("msg"), text, "completed"))
    elif isinstance(message.get("refusal"), str) and message["refusal"]:
        output.append(_message_item(_new_id("msg"), message["refusal"], "completed", "refusal"))
    for call in _items(message.get("tool_calls")):
        function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
        output.append(
            _call_item(
                _new_id("fc"), call.get("id"), _response_tool_name(function.get("name"), tool_names),
                function.get("arguments") or "", "completed", custom_tools,
            )
        )
    status = "incomplete" if finish == "length" else "completed"
    return _response_object(
        _new_id("resp"), int(time.time()), model, output, status, _usage(response)
    )


async def chat_stream_to_responses(
    chunks: AsyncIterator[Mapping[str, Any]], model: str,
    custom_tools: frozenset[str] = frozenset(),
    tool_names: frozenset[str] = frozenset(),
) -> AsyncIterator[dict[str, Any]]:
    """Chat Completions chunks as Responses stream events."""

    response_id, created = _new_id("resp"), int(time.time())
    sequence = itertools.count()

    def event(kind: str, **fields: Any) -> dict[str, Any]:
        return {"type": kind, "sequence_number": next(sequence), **fields}

    started = _response_object(response_id, created, model, [], "in_progress", None)
    yield event("response.created", response=started)
    yield event("response.in_progress", response=started)

    # Output items in the order they started: one text message, then tool calls.
    text_item: dict[str, Any] | None = None
    calls: dict[int, dict[str, Any]] = {}
    order: list[dict[str, Any]] = []
    finish: str | None = None
    usage: tuple[int, int] | None = None
    async for chunk in chunks:
        if not isinstance(chunk, Mapping):
            continue
        usage = _usage(chunk) or usage
        for choice in _items(chunk.get("choices"))[:1]:
            delta = choice.get("delta") if isinstance(choice.get("delta"), Mapping) else {}
            text = delta.get("content")
            if isinstance(text, str) and text:
                if text_item is None:
                    text_item = {"kind": "text", "id": _new_id("msg"), "index": len(order), "text": ""}
                    order.append(text_item)
                    yield event(
                        "response.output_item.added",
                        output_index=text_item["index"],
                        item=_message_item(text_item["id"], "", "in_progress"),
                    )
                    yield event(
                        "response.content_part.added",
                        item_id=text_item["id"], output_index=text_item["index"],
                        content_index=0,
                        part={"type": "output_text", "text": "", "annotations": []},
                    )
                text_item["text"] += text
                yield event(
                    "response.output_text.delta",
                    item_id=text_item["id"], output_index=text_item["index"],
                    content_index=0, delta=text,
                )
            for call in _items(delta.get("tool_calls")):
                raw_pos = call.get("index")
                position = raw_pos if isinstance(raw_pos, int) else 0
                function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
                item = calls.get(position)
                if item is None:
                    raw_id = call.get("id")
                    call_id = raw_id if isinstance(raw_id, str) and raw_id else _new_id("call")
                    raw_name = _response_tool_name(function.get("name"), tool_names)
                    item = {
                        "kind": "call", "id": _new_id("fc"), "index": len(order),
                        "call_id": call_id,
                        "name": raw_name if isinstance(raw_name, str) else "", "arguments": "",
                    }
                    calls[position] = item
                    order.append(item)
                    yield event(
                        "response.output_item.added",
                        output_index=item["index"],
                        item=_call_item(item["id"], item["call_id"], item["name"], "", "in_progress", custom_tools),
                    )
                elif not item["name"] and isinstance(function.get("name"), str) and function["name"]:
                    item["name"] = _response_tool_name(function["name"], tool_names)
                arguments = function.get("arguments")
                if isinstance(arguments, Mapping):
                    arguments = json.dumps(arguments)
                if isinstance(arguments, str) and arguments:
                    item["arguments"] += arguments
                    if item["name"] in custom_tools:
                        continue  # JSON wrapper must be complete before decoding raw input.
                    yield event(
                        "response.function_call_arguments.delta",
                        item_id=item["id"], output_index=item["index"], delta=arguments,
                    )
            raw_finish = choice.get("finish_reason")
            if isinstance(raw_finish, str) and raw_finish:
                finish = raw_finish

    output: list[dict[str, Any]] = []
    for item in order:
        if item["kind"] == "text":
            done = _message_item(item["id"], item["text"], "completed")
            part = done["content"][0]
            yield event(
                "response.output_text.done",
                item_id=item["id"], output_index=item["index"], content_index=0,
                text=item["text"],
            )
            yield event(
                "response.content_part.done",
                item_id=item["id"], output_index=item["index"], content_index=0, part=part,
            )
        else:
            done = _call_item(item["id"], item["call_id"], item["name"], item["arguments"], "completed", custom_tools)
            if item["name"] in custom_tools:
                yield event("response.custom_tool_call_input.delta", item_id=item["id"],
                            output_index=item["index"], delta=done["input"])
                yield event("response.custom_tool_call_input.done", item_id=item["id"],
                            output_index=item["index"], input=done["input"])
                output.append(done)
                yield event("response.output_item.done", output_index=item["index"], item=done)
                continue
            yield event(
                "response.function_call_arguments.done",
                item_id=item["id"], output_index=item["index"], arguments=item["arguments"],
            )
        output.append(done)
        yield event("response.output_item.done", output_index=item["index"], item=done)
    status = "incomplete" if finish == "length" else "completed"
    final = _response_object(response_id, created, model, output, status, usage)
    yield event(f"response.{status}", response=final)
