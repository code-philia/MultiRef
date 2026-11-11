"""The published N/G agent profile; no custom build-agent system prompt."""


def config(model, base_url, requests):
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": "experiment/" + model, "small_model": "experiment/" + model,
        "enabled_providers": ["experiment"], "share": "disabled",
        "provider": {"experiment": {
            "npm": "@ai-sdk/openai-compatible", "name": "DeepSeek experiment",
            "options": {"baseURL": base_url, "apiKey": "{env:DEEPSEEK_API_KEY}"},
            "models": {model: {"name": "DeepSeek V4.1 Flash", "limit": {"context": 1_000_000, "output": 16384},
                              "cost": {"input": .3, "output": 1.2, "cache_read": .006, "cache_write": .3},
                              "options": {"thinking": {"type": "disabled"}}}}}},
        "permission": {"*": "allow", "bash": "allow", "task": "deny",
                       "external_directory": "deny", "webfetch": "deny",
                       "websearch": "deny", "skill": "deny"},
        "agent": {"build": {"steps": requests, "temperature": 0}},
    }
