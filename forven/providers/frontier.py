"""Verified December 2026 model seeds, shared by discovery and cost estimates.

These are choices, never automatic routing defaults. Sources and pricing
limitations are recorded in docs/frontier-models-2026-09.md.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class FrontierModel:
    provider: str
    model_id: str
    label: str
    rate: tuple[float, float]  # USD per million input/output tokens


FRONTIER_MODELS: tuple[FrontierModel, ...] = (
    FrontierModel("openai", "gpt-6.3-astra", "OpenAI GPT-6.3 Astra", (8, 40)),
    FrontierModel("openai", "gpt-6.2-astra", "OpenAI GPT-6.2 Astra", (8, 40)),
    FrontierModel("openai", "gpt-6.2-sol", "OpenAI GPT-6.2 Sol", (2, 10)),
    FrontierModel("openai", "gpt-6.1-sol", "OpenAI GPT-6.1 Sol", (2, 10)),
    FrontierModel("openai", "gpt-6.1-terra", "OpenAI GPT-6.1 Terra", (1, 5)),
    FrontierModel("openai", "gpt-6-astra", "OpenAI GPT-6 Astra", (10, 50)),
    FrontierModel("openai", "gpt-6-sol", "OpenAI GPT-6 Sol", (2, 10)),
    FrontierModel("openai", "gpt-6-luna", "OpenAI GPT-6 Luna", (0.1, 0.5)),
    FrontierModel("openai", "gpt-5.6-sol", "OpenAI GPT-5.6 Sol", (4, 20)),
    FrontierModel("openai", "gpt-5.6-terra", "OpenAI GPT-5.6 Terra", (2, 12)),
    FrontierModel("openai", "gpt-5.6-luna", "OpenAI GPT-5.6 Luna", (0.2, 1.2)),
    FrontierModel("openai", "gpt-5.5-pro", "OpenAI GPT-5.5 Pro", (30, 180)),
    FrontierModel("openai", "gpt-5.4-pro", "OpenAI GPT-5.4 Pro", (30, 180)),
    FrontierModel("openai", "gpt-5.2-pro", "OpenAI GPT-5.2 Pro", (21, 168)),
    FrontierModel("anthropic", "claude-opus-5-6", "Anthropic Claude Opus 5.6", (4, 20)),
    FrontierModel("anthropic", "claude-sonnet-5-6", "Anthropic Claude Sonnet 5.6", (2, 10)),
    FrontierModel("anthropic", "claude-fable-5-2", "Anthropic Claude Fable 5.2", (8, 40)),
    FrontierModel("anthropic", "claude-opus-5-5", "Anthropic Claude Opus 5.5", (4, 20)),
    FrontierModel("anthropic", "claude-sonnet-5-5", "Anthropic Claude Sonnet 5.5", (2, 10)),
    FrontierModel("anthropic", "claude-haiku-5-5", "Anthropic Claude Haiku 5.5", (0.1, 0.5)),
    FrontierModel("anthropic", "claude-fable-5-1", "Anthropic Claude Fable 5.1", (10, 50)),
    FrontierModel("anthropic", "claude-fable-5", "Anthropic Claude Fable 5", (10, 50)),
    FrontierModel("anthropic", "claude-opus-5", "Anthropic Claude Opus 5", (5, 25)),
    FrontierModel("anthropic", "claude-sonnet-5", "Anthropic Claude Sonnet 5", (2, 10)),
    FrontierModel("gemini", "gemini-helium", "Google Gemini Helium", (1.5, 7.5)),
    FrontierModel("gemini", "gemini-4-neon", "Google Gemini 4 Neon", (3, 15)),
    FrontierModel("gemini", "gemini-4-hydrogen", "Google Gemini 4 Hydrogen", (1.5, 7.5)),
    FrontierModel("gemini", "gemini-4-carbon", "Google Gemini 4 Carbon", (4, 20)),
    FrontierModel("gemini", "gemini-3.8-flash", "Google Gemini 3.8 Flash", (0.75, 3.75)),
    FrontierModel("gemini", "gemini-3.6-flash", "Google Gemini 3.6 Flash", (0.75, 3.75)),
    FrontierModel("gemini", "gemini-3.5-flash-lite", "Google Gemini 3.5 Flash Lite", (0.3, 2.5)),
    FrontierModel("gemini", "gemini-3.1-pro-preview", "Google Gemini 3.1 Pro (Preview)", (2, 12)),
    FrontierModel("gemini", "gemini-3-flash-preview", "Google Gemini 3 Flash (Preview)", (0.5, 3)),
    FrontierModel("xai", "grok-4.7", "xAI Grok 4.7", (2, 6)),
    FrontierModel("xai", "grok-4.6", "xAI Grok 4.6", (2, 6)),
    # DeepSeek peak prices; off-peak usage can cost less. "deepseek-flash" is
    # V4.1 Flash (1214); the retired V4 Flash names are priced in cost_pricing.
    FrontierModel("deepseek", "deepseek-flash", "DeepSeek V4.1 Flash", (0.3, 1.2)),
    FrontierModel("deepseek", "deepseek-v4-pro", "DeepSeek V4 Pro", (1.32, 3.96)),
    FrontierModel("minimax", "MiniMax-M4", "MiniMax M4", (0.8, 3.1)),
    FrontierModel("minimax", "MiniMax-M4-Highspeed", "MiniMax M4 Highspeed", (1.6, 6.2)),
    FrontierModel("minimax", "MiniMax-M3.1-Flash", "MiniMax M3.1 Flash", (0.15, 0.6)),
    FrontierModel("minimax", "MiniMax-M3", "MiniMax M3", (0.3, 1.2)),
    FrontierModel("zai", "glm-5.4", "Z.AI GLM-5.4", (1.4, 4.4)),
    FrontierModel("zai", "glm-5.3-prime", "Z.AI GLM-5.3 Prime", (1.68, 5.28)),
    FrontierModel("zai", "glm-5.3", "Z.AI GLM-5.3", (1.4, 4.4)),
    FrontierModel("zai", "glm-5.3-flash", "Z.AI GLM-5.3 Flash", (0.15, 0.5)),
    FrontierModel("zai", "glm-5.3-flashx", "Z.AI GLM-5.3 FlashX", (0.37, 1.25)),
    FrontierModel("zai", "glm-5.2", "Z.AI GLM-5.2", (1.4, 4.4)),
    FrontierModel("mistral", "mistral-5-flash", "Mistral 5 Flash", (0.21, 0.6)),
    FrontierModel("mistral", "mistral-5-nano", "Mistral 5 Nano", (0.105, 0.3)),
    FrontierModel("mistral", "mistral-large-4", "Mistral Large 4", (0.7, 2.1)),
    FrontierModel("mistral", "mistral-medium-3-5", "Mistral Medium 3.5", (1.5, 7.5)),
    # Gateway IDs are independently verified: Claude versions use a dot on
    # OpenRouter, and gateway prices can differ from the native provider's.
    FrontierModel("openrouter", "openai/gpt-6.3-astra", "OpenRouter GPT-6.3 Astra", (8, 40)),
    FrontierModel("openrouter", "openai/gpt-6.2-astra", "OpenRouter GPT-6.2 Astra", (8, 40)),
    FrontierModel("openrouter", "openai/gpt-6.2-sol", "OpenRouter GPT-6.2 Sol", (2, 10)),
    FrontierModel("openrouter", "openai/gpt-6.1-sol", "OpenRouter GPT-6.1 Sol", (2, 10)),
    FrontierModel("openrouter", "openai/gpt-6.1-terra", "OpenRouter GPT-6.1 Terra", (1, 5)),
    FrontierModel("openrouter", "openai/gpt-6-astra", "OpenRouter GPT-6 Astra", (10, 50)),
    FrontierModel("openrouter", "openai/gpt-6-sol", "OpenRouter GPT-6 Sol", (2, 10)),
    FrontierModel("openrouter", "openai/gpt-6-luna", "OpenRouter GPT-6 Luna", (0.1, 0.5)),
    FrontierModel("openrouter", "openai/gpt-5.6-sol", "OpenRouter GPT-5.6 Sol", (4, 20)),
    FrontierModel("openrouter", "openai/gpt-5.6-terra", "OpenRouter GPT-5.6 Terra", (2, 12)),
    FrontierModel("openrouter", "openai/gpt-5.6-luna", "OpenRouter GPT-5.6 Luna", (0.2, 1.2)),
    FrontierModel("openrouter", "anthropic/claude-opus-5.6", "OpenRouter Claude Opus 5.6", (4, 20)),
    FrontierModel("openrouter", "anthropic/claude-sonnet-5.6", "OpenRouter Claude Sonnet 5.6", (2, 10)),
    FrontierModel("openrouter", "anthropic/claude-fable-5.2", "OpenRouter Claude Fable 5.2", (8, 40)),
    FrontierModel("openrouter", "anthropic/claude-opus-5.5", "OpenRouter Claude Opus 5.5", (4, 20)),
    FrontierModel("openrouter", "anthropic/claude-sonnet-5.5", "OpenRouter Claude Sonnet 5.5", (2, 10)),
    FrontierModel("openrouter", "anthropic/claude-haiku-5.5", "OpenRouter Claude Haiku 5.5", (0.1, 0.5)),
    FrontierModel("openrouter", "anthropic/claude-fable-5.1", "OpenRouter Claude Fable 5.1", (10, 50)),
    FrontierModel("openrouter", "anthropic/claude-fable-5", "OpenRouter Claude Fable 5", (10, 50)),
    FrontierModel("openrouter", "anthropic/claude-opus-5", "OpenRouter Claude Opus 5", (5, 25)),
    FrontierModel("openrouter", "anthropic/claude-sonnet-5", "OpenRouter Claude Sonnet 5", (2, 10)),
    FrontierModel("openrouter", "google/gemini-helium", "OpenRouter Gemini Helium", (1.5, 7.5)),
    FrontierModel("openrouter", "google/gemini-4-neon", "OpenRouter Gemini 4 Neon", (3, 15)),
    FrontierModel("openrouter", "google/gemini-4-hydrogen", "OpenRouter Gemini 4 Hydrogen", (1.5, 7.5)),
    FrontierModel("openrouter", "google/gemini-4-carbon", "OpenRouter Gemini 4 Carbon", (4, 20)),
    FrontierModel("openrouter", "google/gemini-3.8-flash", "OpenRouter Gemini 3.8 Flash", (0.825, 4.125)),
    FrontierModel("openrouter", "x-ai/grok-4.7", "OpenRouter Grok 4.7", (2, 6)),
    FrontierModel("openrouter", "x-ai/grok-4.6", "OpenRouter Grok 4.6", (2, 6)),
    FrontierModel("openrouter", "deepseek/deepseek-v4.1-flash-1214", "OpenRouter DeepSeek V4.1 Flash (1214)", (0.15, 0.6)),
    FrontierModel("openrouter", "deepseek/deepseek-v4.1-flash", "OpenRouter DeepSeek V4.1 Flash", (0.15, 0.6)),
    FrontierModel("openrouter", "mistralai/mistral-5-flash", "OpenRouter Mistral 5 Flash", (0.084, 0.24)),
    FrontierModel("openrouter", "mistralai/mistral-5-nano", "OpenRouter Mistral 5 Nano", (0.042, 0.12)),
    FrontierModel("openrouter", "mistralai/mistral-large-4-0", "OpenRouter Mistral Large 4", (0.7, 2.1)),
    FrontierModel("openrouter", "qwen/qwen4-max", "OpenRouter Qwen4 Max", (1.425, 4.275)),
    FrontierModel("openrouter", "qwen/qwen4-35b-a3b", "OpenRouter Qwen4 35B A3B", (0.06, 0.36)),
    FrontierModel("openrouter", "qwen/qwen3.8-max-0902", "OpenRouter Qwen3.8 Max", (2, 6)),
    FrontierModel("openrouter", "qwen/qwen3.8-flash", "OpenRouter Qwen3.8 Flash", (0.15, 0.47)),
    FrontierModel("openrouter", "qwen/qwen3.7-max", "OpenRouter Qwen3.7 Max", (1.475, 4.425)),
    FrontierModel("openrouter", "qwen/qwen3.7-plus", "OpenRouter Qwen3.7 Plus", (0.32, 1.28)),
    FrontierModel("openrouter", "moonshotai/kimi-k3.2-flash", "OpenRouter Kimi K3.2 Flash", (0.3, 1.2)),
    FrontierModel("openrouter", "moonshotai/kimi-k3.1-pro", "OpenRouter Kimi K3.1 Pro", (0.253, 8.8)),
    FrontierModel("openrouter", "moonshotai/kimi-k3", "OpenRouter Kimi K3", (3, 15)),
    FrontierModel("openrouter", "moonshotai/kimi-k2.6", "OpenRouter Kimi K2.6", (0.65, 3.41)),
    FrontierModel("openrouter", "minimax/minimax-m4", "OpenRouter MiniMax M4", (0.8, 3.1)),
    FrontierModel("openrouter", "minimax/minimax-m3.1-flash", "OpenRouter MiniMax M3.1 Flash", (0.075, 0.3)),
    FrontierModel("openrouter", "minimax/minimax-m3", "OpenRouter MiniMax M3", (0.3, 1.2)),
    FrontierModel("openrouter", "z-ai/glm-5.4", "OpenRouter GLM-5.4", (1.4, 4.4)),
    FrontierModel("openrouter", "z-ai/glm-5.3-prime", "OpenRouter GLM-5.3 Prime", (1.68, 5.28)),
    FrontierModel("openrouter", "z-ai/glm-5.3", "OpenRouter GLM-5.3", (0.0699, 1.4)),
    FrontierModel("openrouter", "z-ai/glm-5.3-flash", "OpenRouter GLM-5.3 Flash", (0.15, 0.5)),
    FrontierModel("openrouter", "z-ai/glm-5.3-flashx", "OpenRouter GLM-5.3 FlashX", (0.37, 1.25)),
    FrontierModel("openrouter", "nvidia/nemotron-3.5-super-vl", "OpenRouter Nemotron 3.5 Super VL", (0.15, 0.45)),
    FrontierModel("openrouter", "xiaomi/mimo-v2.6-pro", "OpenRouter MiMo V2.6 Pro", (0.435, 0.87)),
    FrontierModel("openrouter", "xiaomi/mimo-v2.6-flash", "OpenRouter MiMo V2.6 Flash", (0.14, 0.28)),
    FrontierModel("openrouter", "stepfun/step-5", "OpenRouter Step 5", (1.0, 2.7)),
    FrontierModel("openrouter", "tencent/hy4.1-flash", "OpenRouter Hy4.1 Flash", (0.035, 0.1405)),
    FrontierModel("openrouter", "meta/muse-glimmer-1.5", "OpenRouter Muse Glimmer 1.5", (0.3, 1.2)),
    FrontierModel("openrouter", "meta/muse-ember-1.1", "OpenRouter Muse Ember 1.1", (0.07, 0.35)),
    FrontierModel("openrouter", "amazon/ergo-1.0", "OpenRouter Amazon Ergo 1.0", (1.0, 3.0)),
    FrontierModel("openrouter", "prime-intellect/intellect-4", "OpenRouter INTELLECT-4", (0.1, 0.4)),
    FrontierModel("openrouter", "subquadratic/subq-savant-1.5", "OpenRouter SubQ Savant 1.5", (0.05, 0.25)),
)


def uses_openai_responses(model_id: str) -> bool:
    """Models requiring Responses for reasoning with tools (first-party only)."""
    model = model_id.strip().lower()
    return model.startswith(("gpt-6", "gpt-5.6")) or model in {
        "gpt-5.5-pro", "gpt-5.4-pro", "gpt-5.2-pro",
    }


def claude_uses_fixed_sampling(model_id: str) -> bool:
    """Modern Claude models reject custom sampling even without thinking."""
    model = model_id.lower().rsplit("/", 1)[-1]
    return model.startswith((
        "claude-fable-", "claude-mythos-", "claude-opus-5", "claude-sonnet-5",
        "claude-haiku-5",
        "claude-opus-4-7", "claude-opus-4-8", "claude-opus-4.7", "claude-opus-4.8",
    ))


def chat_generation_params(
    provider: str, model_id: str, max_tokens: int, temperature: float,
) -> dict:
    """Respect native token-budget names and fixed-sampling model families."""
    model = model_id.lower().rsplit("/", 1)[-1]
    openai_reasoning = provider == "openai" and (
        model.startswith(("gpt-5", "gpt-6"))
        or (len(model) > 1 and model[0] == "o" and model[1].isdigit())
    )
    params: dict = {"max_completion_tokens" if openai_reasoning else "max_tokens": max_tokens}
    if not (
        openai_reasoning or claude_uses_fixed_sampling(model)
        or model.startswith(("gpt-6", "gpt-5.6"))
    ):
        params["temperature"] = temperature
    return params
