import os
from typing import Any

import pytest

from app.agent.controller import function_tool
from app.agent.model import ReadFileArgs
from app.core.config import Settings
from app.llm.controller import (
    build_llm_runtime,
    close_llm_runtime,
    complete,
    complete_structured,
    new_run_budget,
    system_prompt,
)
from app.llm.model import ChatMessage, DemoAnswer, LLMRequest, ModelTier, ProviderName, Role, ToolMode

pytestmark = pytest.mark.network

KEY_ENV = {
    ProviderName.GROQ: "BUGPROOF_TEST_GROQ_API_KEY",
    ProviderName.OPENROUTER: "BUGPROOF_TEST_OPENROUTER_API_KEY",
}


@pytest.mark.parametrize("provider", list(ProviderName))
async def test_provider_answers_structured_output(provider: ProviderName) -> None:
    key = os.environ.get(KEY_ENV[provider])
    if not key:
        pytest.skip(f"{KEY_ENV[provider]} is not set")
    settings = Settings(
        _env_file=None, llm_provider_order=(provider.value,), llm_max_retries=0, **{f"{provider.value}_api_key": key}
    )
    runtime = build_llm_runtime(settings)
    budget = new_run_budget(settings)
    request = LLMRequest(
        step="smoke",
        messages=[
            ChatMessage(role=Role.SYSTEM, content=system_prompt("Answer briefly.")),
            ChatMessage(role=Role.USER, content="What is 2 + 2? Give the answer as digits."),
        ],
        max_tokens=512,
        tier=ModelTier.SMALL,
    )
    try:
        parsed, result = await complete_structured(runtime, request, DemoAnswer, budget)
    finally:
        await close_llm_runtime(runtime)

    assert "4" in parsed.answer
    assert result.provider == provider
    assert result.usage.total_tokens > 0
    assert budget.used > 0


@pytest.mark.parametrize("choice", ["required", {"type": "function", "function": {"name": "read_file"}}])
async def test_groq_calls_a_native_tool(choice: str | dict[str, Any]) -> None:
    key = os.environ.get(KEY_ENV[ProviderName.GROQ])
    if not key:
        pytest.skip(f"{KEY_ENV[ProviderName.GROQ]} is not set")
    settings = Settings(_env_file=None, llm_provider_order=("groq",), llm_max_retries=0, groq_api_key=key)
    runtime = build_llm_runtime(settings)
    request = LLMRequest(
        step="smoke",
        messages=[
            ChatMessage(role=Role.SYSTEM, content=system_prompt("Use the tools to look at the repository.")),
            ChatMessage(role=Role.USER, content="Show me lines 1 to 20 of pkg/mod.py."),
        ],
        tools=[function_tool("read_file", "Show numbered lines of a repository file.", ReadFileArgs)],
        tool_choice=choice,
        tool_mode=ToolMode.NATIVE,
        max_tokens=512,
    )
    try:
        result = await complete(runtime, request, new_run_budget(settings))
    finally:
        await close_llm_runtime(runtime)

    assert result.tool_calls
    function = result.tool_calls[0]["function"]
    assert function["name"] == "read_file"
    assert ReadFileArgs.model_validate_json(function["arguments"]).path.endswith("mod.py")
