"""Tests for Sprint 1 + Sprint 2 MVP:
- Patch 0028d: deterministic agent prompt canonicalizer for prefix-cache reuse
- Patch 0031b/c: dynamic ZHUNT_LOCAL_TOOLS by context, `zhunt launch claude`,
  Anthropic /v1/messages & OpenAI /v1/responses dialect hardening
- Patch 0032 MVP: opt-in Zhunt Cascade (hybrid local-first + single-turn cloud burst)
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from tests.connect_support import KEY, clean_environ, make_home, read_stub_output, write_stub
from tests.test_engine import CHAT, TOOLS, daemon, ok, post, provider_error
from tests.test_local_provider import LOCAL_ENV, PRIVATE, is_local_call, post_private
from zhunt import llm, local_cli, local_provider, local_setup, translate
from zhunt.cli import app
from zhunt.launch import build_plan, preflight_warnings, run_plan
from zhunt.registry import ModelRegistry
from zhunt.router import (
    CASCADE_COLD_PREFILL_ENV,
    CASCADE_ENV,
    CascadePolicy,
    RoutingCoordinator,
    RoutingRequest,
)


def _run(coro):
    return asyncio.run(coro)


async def _collect(async_iter):
    return [item async for item in async_iter]


async def _aiter(items):
    for item in items:
        yield item


@pytest.fixture
def local_up():
    with patch("zhunt.local_provider.is_answering", AsyncMock(return_value=True)) as probe:
        yield probe


# ---------------------------------------------------------------------------
# 1. Patch 0028d — Deterministic Agent Prompt Canonicalizer
# ---------------------------------------------------------------------------


def test_canonicalizer_sorts_tool_schema_keys_recursively_without_mutation() -> None:
    payload_a = {
        "model": "local-model",
        "system": [
            {"type": "text", "text": "You are Claude Code."},
            {"type": "text", "text": "Use tools carefully."},
        ],
        "messages": [{"role": "user", "content": "Fix bug"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "parameters": {
                        "required": ["path", "line"],
                        "properties": {
                            "line": {"description": "1-based line", "type": "integer"},
                            "path": {"type": "string", "description": "File path"},
                        },
                        "type": "object",
                    },
                    "description": "Read a file",
                    "name": "read_file",
                },
            }
        ],
    }
    payload_b = {
        "model": "local-model",
        "system": "You are Claude Code.\nUse tools carefully.",
        "messages": [{"role": "user", "content": "Fix bug"}],
        "tools": [
            {
                "function": {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"description": "File path", "type": "string"},
                            "line": {"type": "integer", "description": "1-based line"},
                        },
                        "required": ["path", "line"],
                    },
                },
                "type": "function",
            }
        ],
    }

    canon_a = translate.canonicalize_for_prefix_cache(payload_a)
    canon_b = local_provider.canonicalize_for_prefix_cache(payload_b)

    assert json.dumps(canon_a) == json.dumps(canon_b)
    assert canon_a["system"] == "You are Claude Code.\nUse tools carefully."
    # List order (such as `required`) is semantically preserved.
    assert canon_a["tools"][0]["function"]["parameters"]["required"] == ["path", "line"]
    # Input was never mutated.
    assert isinstance(payload_a["system"], list)
    assert list(payload_a["tools"][0]["function"].keys()) == ["parameters", "description", "name"]


def test_canonicalizer_normalizes_array_system_messages_and_preserves_images() -> None:
    payload = {
        "messages": [
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": "Rule 1"},
                    {"type": "text", "text": "Rule 2"},
                ],
            },
            {
                "role": "developer",
                "content": [{"type": "input_text", "text": "Dev rule"}],
            },
            {"role": "user", "content": "hi"},
        ]
    }
    canon = translate.canonicalize_for_prefix_cache(payload)
    assert canon["messages"][0]["content"] == "Rule 1\nRule 2"
    assert canon["messages"][1]["content"] == "Dev rule"
    assert isinstance(payload["messages"][0]["content"], list)

    # Non-text blocks in system array are preserved structurally with sorted keys.
    image_sys = {
        "system": [
            {"text": "hi", "type": "text"},
            {"source": {"url": "https://example.com/a.png", "type": "url"}, "type": "image"},
        ]
    }
    canon_img = translate.canonicalize_for_prefix_cache(image_sys)
    assert isinstance(canon_img["system"], list)
    assert list(canon_img["system"][1].keys()) == ["source", "type"]
    assert list(canon_img["system"][1]["source"].keys()) == ["type", "url"]


def test_local_daemon_requests_are_canonicalized_for_prefix_cache(local_up) -> None:
    call = AsyncMock(return_value=ok())
    unsorted_tools = [
        {
            "type": "function",
            "function": {
                "parameters": {"type": "object", "properties": {"z": {"type": "string"}, "a": {"type": "integer"}}},
                "name": "edit",
            },
        }
    ]
    body = {
        "model": "zhunt-local",
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "Part A"}, {"type": "text", "text": "Part B"}]},
            {"role": "user", "content": "Hello"},
        ],
        "tools": unsorted_tools,
    }
    env = {**LOCAL_ENV, "ZHUNT_LOCAL_CONTEXT": "8192"}
    with daemon(call, env=env) as (client, _):
        response = post(client, body)

    assert response.status_code == 200
    kwargs = call.await_args.kwargs
    assert kwargs["messages"][0] == {"role": "system", "content": "Part A\nPart B"}
    sent_props = kwargs["tools"][0]["function"]["parameters"]["properties"]
    assert list(sent_props.keys()) == ["a", "z"]


# ---------------------------------------------------------------------------
# 2. Patch 0031b/c — Dynamic ZHUNT_LOCAL_TOOLS + `zhunt launch claude`
# ---------------------------------------------------------------------------


def test_dynamic_local_tools_threshold_at_4096_preserves_safety_and_overrides() -> None:
    assert local_provider.local_tools_env_value(1024) == "0"
    assert local_provider.local_tools_env_value(4095) == "0"
    assert local_provider.local_tools_env_value(4096) == "1"
    assert local_provider.local_tools_env_value(32768) == "1"

    low = local_provider.config_from_env({"ZHUNT_LOCAL_PORT": "8080", "ZHUNT_LOCAL_CONTEXT": "2048"})
    assert low is not None and low.supports_tools is False

    at_boundary = local_provider.config_from_env({"ZHUNT_LOCAL_PORT": "8080", "ZHUNT_LOCAL_CONTEXT": "4096"})
    assert at_boundary is not None and at_boundary.supports_tools is True

    high = local_provider.config_from_env({"ZHUNT_LOCAL_PORT": "8080", "ZHUNT_LOCAL_CONTEXT": "32768"})
    assert high is not None and high.supports_tools is True

    # Explicit ZHUNT_LOCAL_TOOLS=0 still disables tools even at large context.
    explicit_off = local_provider.config_from_env(
        {"ZHUNT_LOCAL_PORT": "8080", "ZHUNT_LOCAL_CONTEXT": "32768", "ZHUNT_LOCAL_TOOLS": "0"}
    )
    assert explicit_off is not None and explicit_off.supports_tools is False

    # Loopback privacy guard remains enforced.
    with pytest.raises(local_provider.LocalConfigError):
        local_provider.config_from_env(
            {"ZHUNT_LOCAL_URL": "https://remote.example/v1", "ZHUNT_LOCAL_CONTEXT": "8192"}
        )


def test_local_cli_register_writes_dynamic_tools_flag(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / "env"
    monkeypatch.setattr(local_cli, "_env_path", lambda: env_file)

    small = local_setup.ServerSettings(
        launcher="/zp/l.py", python="python3", engine_dir="/e", model="/m.gguf", port=8080, context=2048
    )
    local_cli._register(small)
    assert 'ZHUNT_LOCAL_TOOLS="0"' in env_file.read_text()

    large = local_setup.ServerSettings(
        launcher="/zp/l.py", python="python3", engine_dir="/e", model="/m.gguf", port=8080, context=8192
    )
    local_cli._register(large)
    text = env_file.read_text()
    assert 'ZHUNT_LOCAL_CONTEXT="8192"' in text
    assert 'ZHUNT_LOCAL_TOOLS="1"' in text


def test_private_chat_with_tools_succeeds_automatically_at_4096_context(local_up) -> None:
    call = AsyncMock(return_value=ok())
    with daemon(call, env={**LOCAL_ENV, "ZHUNT_LOCAL_CONTEXT": "4096"}) as (client, _):
        response = post_private(client, {**CHAT, "tools": TOOLS})

    assert response.status_code == 200
    assert is_local_call(call.await_args)


def test_launch_claude_plan_dry_run_and_process_env(tmp_path) -> None:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    write_stub(stubs, "claude")
    out_file = tmp_path / "stub.json"
    home = make_home(tmp_path, port=4123, key=KEY)

    plan = build_plan("claude", port=4123, key=KEY, extra_args=("-p", "hello"))
    assert plan.argv == ("claude", "--model", "zhunt-auto", "-p", "hello")
    assert plan.env == {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:4123",
        "ANTHROPIC_API_KEY": KEY,
    }
    assert KEY not in plan.render(KEY)

    # Dry-run CLI path (works without a live daemon or TCP bind).
    env = clean_environ(home, stubs, STUB_OUT=str(out_file))
    with patch.dict(os.environ, env, clear=True), patch("zhunt.connect_cli.daemon_reachable", return_value=True):
        dry = CliRunner().invoke(app, ["launch", "claude", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "ANTHROPIC_BASE_URL=http://127.0.0.1:4123" in dry.output
    assert "ANTHROPIC_API_KEY=***" in dry.output
    assert KEY not in dry.output
    assert not out_file.exists()

    # Executing run_plan injects ANTHROPIC_BASE_URL and ANTHROPIC_API_KEY only in child env.
    code = run_plan(plan, environ=env)
    assert code == 0
    seen = read_stub_output(out_file)
    assert seen["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4123"
    assert seen["env"]["ANTHROPIC_API_KEY"] == KEY
    assert seen["argv"] == ["--model", "zhunt-auto", "-p", "hello"]

    # Preflight warning flags ~/.claude/settings.json overrides without leaking values.
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-ant-do-not-print"}}), encoding="utf-8"
    )
    warnings = preflight_warnings("claude", home=home)
    assert warnings and "ANTHROPIC_API_KEY" in warnings[0]
    assert "sk-ant-do-not-print" not in warnings[0]


# ---------------------------------------------------------------------------
# 3. Patch 0031c — Anthropic /v1/messages & OpenAI /v1/responses Hardening
# ---------------------------------------------------------------------------


def test_anthropic_cache_control_preserved_and_round_tripped() -> None:
    chat_req = translate.anthropic_to_chat_request(
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Inspect main.py", "cache_control": {"type": "ephemeral"}},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "tu_1", "name": "read", "input": {"path": "main.py"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_1",
                        "content": "print(1)",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
        ],
        params={
            "system": [
                {"type": "text", "text": "System prompt.", "cache_control": {"type": "ephemeral"}},
            ],
            "tools": [
                {
                    "name": "read",
                    "description": "Read file",
                    "input_schema": {"type": "object"},
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "max_tokens": 256,
        },
    )

    assert chat_req["messages"][0]["cache_control"] == {"type": "ephemeral"}
    assert chat_req["messages"][1]["cache_control"] == {"type": "ephemeral"}
    assert chat_req["messages"][3]["cache_control"] == {"type": "ephemeral"}
    assert chat_req["tools"][0]["cache_control"] == {"type": "ephemeral"}

    # Round-trip back to Anthropic Messages request preserves cache_control blocks.
    anth_req = translate.chat_to_anthropic_request({**chat_req, "model": "claude-sonnet"})
    assert anth_req["system"] == [
        {"type": "text", "text": "System prompt.", "cache_control": {"type": "ephemeral"}}
    ]
    assert anth_req["tools"][0]["cache_control"] == {"type": "ephemeral"}
    assert anth_req["messages"][0]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert anth_req["messages"][2]["content"][-1]["cache_control"] == {"type": "ephemeral"}


def test_chat_to_anthropic_translates_think_tags_and_reasoning_content() -> None:
    response = {
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "<think>Step 1:\ncheck file</think>\nCalling tool now.",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read", "arguments": '{"path":"a.py"}'},
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    msg = translate.chat_to_anthropic(response, "qwen3.8")
    assert msg["content"] == [
        {"type": "thinking", "thinking": "Step 1:\ncheck file"},
        {"type": "text", "text": "Calling tool now."},
        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "a.py"}},
    ]

    # Separate reasoning_content field also becomes a thinking block.
    reasoning_resp = {
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "reasoning_content": "Internal trace.",
                    "content": "Final answer.",
                },
            }
        ]
    }
    msg2 = translate.chat_to_anthropic(reasoning_resp, "qwen3.8")
    assert msg2["content"] == [
        {"type": "thinking", "thinking": "Internal trace."},
        {"type": "text", "text": "Final answer."},
    ]


def test_chat_stream_to_anthropic_handles_split_think_tags_and_malformed_tool_deltas() -> None:
    # Split <think> and </think> across chunk boundaries, plus None/missing fields in tool deltas.
    chunks = [
        None,
        {"choices": [{"delta": {"content": "<thi"}}]},
        {"choices": [{"delta": {"content": "nk>plan step"}}]},
        {"choices": [{"delta": {"content": " 1</th"}}]},
        {"choices": [{"delta": {"content": "ink>\nDone."}}]},
        {"choices": [{"delta": None}]},
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": None, "id": None, "function": None},
                            {"index": 0, "id": "call_a", "function": {"name": None, "arguments": None}},
                            {"index": 0, "function": {"arguments": {"path": "x.py"}}},
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    ]
    events = _run(_collect(translate.chat_stream_to_anthropic(_aiter(chunks), "qwen3.8")))

    thinking_text = "".join(
        e["delta"]["thinking"]
        for e in events
        if e["type"] == "content_block_delta" and e["delta"]["type"] == "thinking_delta"
    )
    visible_text = "".join(
        e["delta"]["text"]
        for e in events
        if e["type"] == "content_block_delta" and e["delta"]["type"] == "text_delta"
    )
    tool_json = "".join(
        e["delta"]["partial_json"]
        for e in events
        if e["type"] == "content_block_delta" and e["delta"]["type"] == "input_json_delta"
    )
    assert thinking_text == "plan step 1"
    assert visible_text == "Done."
    assert json.loads(tool_json) == {"path": "x.py"}
    assert events[-2]["delta"]["stop_reason"] == "tool_use"
    assert events[-1]["type"] == "message_stop"


def test_responses_normalizes_mid_conversation_developer_messages_for_qwen() -> None:
    chat = translate.responses_to_chat_request(
        input_value=[
            {"type": "message", "role": "developer", "content": "Leading policy."},
            {"type": "message", "role": "user", "content": "Run tests."},
            {"type": "function_call", "call_id": "c1", "name": "shell", "arguments": '{"cmd":"pytest"}'},
            {"type": "function_call_output", "call_id": "c1", "output": "1 failed"},
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "Reminder: check edge cases."}],
            },
            {"type": "message", "role": "system", "content": "Mid-chat system note."},
        ],
        params={"instructions": "Top instructions."},
    )
    roles = [m["role"] for m in chat["messages"]]
    assert roles == ["system", "system", "user", "assistant", "tool", "user", "user"]
    assert chat["messages"][5] == {"role": "user", "content": "Reminder: check edge cases."}
    assert chat["messages"][6] == {"role": "user", "content": "Mid-chat system note."}


def test_responses_stream_guards_against_none_fields_in_tool_deltas() -> None:
    chunks = [
        None,
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {"index": None, "id": None, "function": {"name": None, "arguments": None}},
                            {"index": 0, "function": {"name": "shell", "arguments": '{"cmd":'}},
                            {"index": 0, "function": {"arguments": '"ls"}'}},
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    ]
    events = _run(_collect(translate.chat_stream_to_responses(_aiter(chunks), "qwen3.8")))
    final = events[-1]["response"]
    assert final["output"][0]["type"] == "function_call"
    assert final["output"][0]["name"] == "shell"
    assert final["output"][0]["arguments"] == '{"cmd":"ls"}'


# ---------------------------------------------------------------------------
# 4. Patch 0032 MVP — Opt-In "Zhunt Cascade"
# ---------------------------------------------------------------------------


def test_cascade_policy_disabled_by_default_and_parses_env() -> None:
    default = CascadePolicy.from_env({})
    assert default.enabled is False
    assert default.cold_prefill_tokens == 24_000
    assert default.failure_strikes_threshold == 2

    enabled = CascadePolicy.from_env(
        {CASCADE_ENV: "1", CASCADE_COLD_PREFILL_ENV: "16000"}
    )
    assert enabled.enabled is True
    assert enabled.cold_prefill_tokens == 16_000


def test_cascade_router_privacy_invariant_and_burst_triggers() -> None:
    registry = ModelRegistry.from_data(
        {
            "aliases": {"zhunt-auto": {"tier": "auto"}},
            "tiers": {
                "chat": [{"model": "c", "in": 0, "out": 0}],
                "coding": [{"model": "code", "in": 0, "out": 0}],
                "long-context": [{"model": "long", "in": 0, "out": 0}],
                "reasoning": [{"model": "r", "in": 0, "out": 0}],
            },
        }
    )
    coordinator = RoutingCoordinator(
        registry=registry,
        cascade_policy=CascadePolicy(enabled=True, cold_prefill_tokens=24_000, failure_strikes_threshold=2),
    )

    # Hard privacy invariant: local_only NEVER escalates, even at 100K tokens and 5 strikes.
    for _ in range(5):
        coordinator.record_local_failure("priv-sess")
    private_req = RoutingRequest(
        model_alias="zhunt-local",
        user_text="refactor",
        first_user_message="refactor",
        session_id="priv-sess",
        estimated_input_tokens=100_000,
        local_only=True,
    )
    priv_decision = coordinator.evaluate_cascade(private_req, "priv-sess")
    assert priv_decision.target == "local"
    assert priv_decision.burst is False
    assert priv_decision.reason == "local_only_privacy"

    # Normal coding turn under 24K stays local.
    normal_req = RoutingRequest(
        model_alias="zhunt-auto",
        user_text="fix test",
        first_user_message="fix test",
        session_id="dev-sess",
        estimated_input_tokens=4_000,
    )
    assert coordinator.evaluate_cascade(normal_req, "dev-sess").target == "local"

    # Cold prefill > 24K bursts to cloud for a single turn.
    cold_req = RoutingRequest(
        model_alias="zhunt-auto",
        user_text="ingest repo",
        first_user_message="fix test",
        session_id="dev-sess",
        estimated_input_tokens=25_000,
    )
    burst = coordinator.evaluate_cascade(cold_req, "dev-sess")
    assert burst.target == "cloud" and burst.burst is True and burst.reason == "cold_prefill_burst"

    # Next turn under 24K returns straight to local.
    assert coordinator.evaluate_cascade(normal_req, "dev-sess").target == "local"

    # 2 consecutive local failures trigger cloud burst; success resets back to local.
    coordinator.record_local_failure("dev-sess")
    assert coordinator.evaluate_cascade(normal_req, "dev-sess").target == "local"
    coordinator.record_local_failure("dev-sess")
    strike_burst = coordinator.evaluate_cascade(normal_req, "dev-sess")
    assert strike_burst.target == "cloud" and strike_burst.burst is True
    assert strike_burst.reason == "local_failure_strikes"
    coordinator.record_local_success("dev-sess")
    assert coordinator.evaluate_cascade(normal_req, "dev-sess").target == "local"


def test_cascade_daemon_cold_prefill_burst_and_return_to_local(local_up) -> None:
    call = AsyncMock(return_value=ok("reply"))
    env = {
        **LOCAL_ENV,
        "ZHUNT_LOCAL_CONTEXT": "8192",
        "ZHUNT_CASCADE": "1",
        "ZHUNT_CASCADE_COLD_PREFILL_TOKENS": "200",
    }
    headers = {"x-session-id": "cascade-cold"}
    with daemon(call, env=env) as (client, _):
        # Turn 1: small turn -> local-first.
        r1 = post_private(client, CHAT, headers=headers)
        # Turn 2: large cold repo ingestion (> 200 tokens) -> bursts to cloud.
        big_chat = {**CHAT, "messages": [{"role": "user", "content": "code " * 300}]}
        r2 = post_private(client, big_chat, headers=headers)
        # Turn 3: small follow-up turn -> transparently returns to local.
        r3 = post_private(client, CHAT, headers=headers)

    assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200
    assert [is_local_call(c) for c in call.await_args_list] == [True, False, True]


def test_cascade_daemon_failure_strikes_burst_then_return_to_local(local_up) -> None:
    err = llm.APIConnectionError("APIConnectionError: local stall")
    call = AsyncMock(side_effect=[err, err, ok("cloud rescue"), ok("back on local")])
    env = {
        **LOCAL_ENV,
        "ZHUNT_LOCAL_CONTEXT": "8192",
        "ZHUNT_CASCADE": "1",
    }
    headers = {"x-session-id": "cascade-strikes"}
    with daemon(call, env=env) as (client, _):
        r1 = post_private(client, CHAT, headers=headers)
        r2 = post_private(client, CHAT, headers=headers)
        r3 = post_private(client, CHAT, headers=headers)
        r4 = post_private(client, CHAT, headers=headers)

    assert r1.status_code >= 500
    assert r2.status_code >= 500
    assert r3.status_code == 200 and r3.json()["choices"][0]["message"]["content"] == "cloud rescue"
    assert r4.status_code == 200 and r4.json()["choices"][0]["message"]["content"] == "back on local"
    assert [is_local_call(c) for c in call.await_args_list] == [True, True, False, True]


def test_cascade_daemon_never_leaks_private_requests_to_cloud(local_up) -> None:
    err = llm.APIConnectionError("APIConnectionError: local error")
    call = AsyncMock(side_effect=[err, err, err])
    env = {
        **LOCAL_ENV,
        "ZHUNT_LOCAL_CONTEXT": "8192",
        "ZHUNT_CASCADE": "1",
        "ZHUNT_CASCADE_COLD_PREFILL_TOKENS": "5",
    }
    with daemon(call, env=env) as (client, _):
        # 1) x-zhunt-private: 1 stays local even past cold_prefill_tokens AND 2+ failures.
        for _ in range(3):
            r = post_private(client, CHAT, headers={**PRIVATE, "x-session-id": "priv-1"})
            assert r.status_code >= 500

        # 2) zhunt-local alias exceeding local context fails with 503; zero cloud calls.
        huge = {**CHAT, "model": "zhunt-local", "messages": [{"role": "user", "content": "tok " * 12000}]}
        r_huge = post(client, huge)
        assert r_huge.status_code == 503
        assert "nothing was sent to any cloud provider" in r_huge.text

    # Every call made went strictly to the local provider; zero cloud calls ever occurred.
    assert call.await_count == 3
    assert all(is_local_call(c) for c in call.await_args_list)
