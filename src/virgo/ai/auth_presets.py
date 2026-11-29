"""Login presets from provider API documentation.

Account credentials use separate provider IDs when their API differs from the
public API. In particular, Kimi Code subscriptions and Moonshot API keys must
never share an endpoint or credential entry.
"""

def _chat_preset(name, model, *, endpoint, key_env, models):
    """Defaults shared by the reasoning-capable Chat Completions integrations."""
    config = {
        "api": "openai", "baseUrl": endpoint, "apiKeyEnv": key_env, "models": models,
        "sendReasoning": True,
        "reasoningEffortMap": {"low": "low", "medium": None, "high": "high", "xhigh": None, "max": "max"},
    }
    return {"name": name, "model": model, "config": config}


AUTH_PRESETS = {
    "openai-codex": {
        "name": "OpenAI",
        "model": "gpt-6.1-terra",
        "config": {
            "api": "openai-codex",
            "baseUrl": "https://chatgpt.com/backend-api/codex",
            "models": {"gpt-6.1-terra": {"contextWindow": 500_000, "maxTokens": 128_000, "reasoning": True}},
        },
    },
    "anthropic": {
        "name": "Anthropic",
        "model": "claude-opus-5-5",
        "config": {
            "api": "anthropic",
            "baseUrl": "https://api.anthropic.com",
            "apiKeyEnv": "ANTHROPIC_API_KEY",
        },
    },
    "xai": {
        "name": "xAI",
        "model": "grok-4.3",
        "config": {
            "api": "openai-responses",
            "baseUrl": "https://api.x.ai/v1",
            "apiKeyEnv": "XAI_API_KEY",
            "models": {"grok-4.3": {"contextWindow": 1_000_000, "maxTokens": 30_000, "reasoning": True}},
        },
    },
    "kimi-coding": _chat_preset(
        "Kimi", "kimi-for-coding", endpoint="https://api.kimi.com/coding/v1", key_env="KIMI_API_KEY",
        models={"kimi-for-coding": {"contextWindow": 1_048_576, "maxTokens": 32_768, "reasoning": True}},
    ),
}

# Official API aliases are accepted on requests but may be absent from /models.
# https://api-docs.deepseek.com/quick_start/pricing/
DEEPSEEK_FLASH_ALIASES = ("deepseek-v4-flash", "deepseek-v4-flash-vision-exp")

API_PRESETS = {
    "deepseek": _chat_preset(
        "DeepSeek", "deepseek-flash", endpoint="https://api.deepseek.com", key_env="DEEPSEEK_API_KEY",
        models={
            model_id: {
                "contextWindow": 1_048_576, "maxTokens": 393_216, "reasoning": True,
                "vision": model_id != "deepseek-v4-pro", "supportedReasoningLevels": ("low", "high", "max"),
                "defaultReasoningLevel": "high",
            }
            for model_id in ("deepseek-flash", "deepseek-v4-pro", *DEEPSEEK_FLASH_ALIASES)
        },
    ),
    "glm": _chat_preset(
        "GLM", "glm-5.3", endpoint="https://open.bigmodel.cn/api/paas/v4", key_env="ZAI_API_KEY",
        models={"glm-5.3": {"contextWindow": 1_000_000, "maxTokens": 131_072, "reasoning": True, "vision": False}},
    ),
    "kimi": _chat_preset(
        "Kimi", "kimi-k3.1-pro", endpoint="https://api.moonshot.cn/v1", key_env="MOONSHOT_API_KEY",
        models={"kimi-k3.1-pro": {"contextWindow": 1_048_576, "maxTokens": 1_048_576, "reasoning": True}},
    ),
}
