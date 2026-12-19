"""Tests for live Claude /models fetching, pagination, fallback, and container entrypoint."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from tests.test_thinking_params import run_in_app
from tools.docker_entrypoint import _parse_web_state, sync_runtime_dir


class ClaudeModelsFetchTests(unittest.TestCase):
    def test_live_pagination_fallback_and_auth_error(self):
        result = run_in_app(r'''
import asyncio
import json
from contextlib import asynccontextmanager
import xgent_server as bot


class FakeResp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


async def main():
    orig_ctx = bot.ModelClient._http_client_context

    # 1) Paginated live fetch with deduplication and embedding filter.
    c1 = FakeClient([
        FakeResp(200, {
            "data": [
                {"id": "claude-opus-4-5", "max_input_tokens": 200000},
                {"id": "claude-sonnet-4-5"},
                {"id": "claude-embedding-1"},
            ],
            "has_more": True,
            "last_id": "cursor-1",
        }),
        FakeResp(200, {
            "data": [
                {"id": "claude-sonnet-4-5"},
                {"id": "claude-haiku-4-5"},
            ],
            "has_more": False,
            "last_id": "cursor-2",
        }),
    ])

    @asynccontextmanager
    async def ctx1():
        yield c1

    bot.ModelClient._http_client_context = staticmethod(ctx1)
    live_models, live_err = await bot.ModelClient.fetch_knowledge_detailed(
        "anthropic", "sk-ant-test", "https://api.anthropic.com", api_format="claude"
    )

    # 2) Gateway without /models (404) falls back cleanly to built-in model list.
    c2 = FakeClient([FakeResp(404, text="Not Found")])

    @asynccontextmanager
    async def ctx2():
        yield c2

    bot.ModelClient._http_client_context = staticmethod(ctx2)
    fallback_models, fallback_err = await bot.ModelClient.fetch_knowledge_detailed(
        "relay", "sk-ant-test", "https://relay.example/v1", api_format="claude"
    )

    # 3) Explicit 401 authentication_error surfaces actionable error instead of fake success.
    c3 = FakeClient([
        FakeResp(401, text='{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}')
    ])

    @asynccontextmanager
    async def ctx3():
        yield c3

    bot.ModelClient._http_client_context = staticmethod(ctx3)
    auth_models, auth_err = await bot.ModelClient.fetch_knowledge_detailed(
        "anthropic", "sk-ant-bad", "https://api.anthropic.com/v1", api_format="claude"
    )

    # 4) Backward-compatible zero-arg call still returns fallback list.
    no_arg_models = await bot.ModelClient._fetch_claude_models()

    bot.ModelClient._http_client_context = orig_ctx
    print(json.dumps({
        "live_models": live_models,
        "live_err": live_err,
        "live_urls": [c["url"] for c in c1.calls],
        "live_second_after_id": c1.calls[1]["params"].get("after_id"),
        "fallback_models": fallback_models,
        "fallback_err": fallback_err,
        "auth_models": auth_models,
        "auth_err": auth_err,
        "no_arg_has_sonnet": any("claude-sonnet" in m for m in no_arg_models),
    }, ensure_ascii=False))


asyncio.run(main())
''')
        self.assertEqual(["claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5"], result["live_models"])
        self.assertIsNone(result["live_err"])
        self.assertEqual(["https://api.anthropic.com/v1/models", "https://api.anthropic.com/v1/models"], result["live_urls"])
        self.assertEqual("cursor-1", result["live_second_after_id"])

        self.assertIsNone(result["fallback_err"])
        self.assertIn("claude-sonnet-4-5", result["fallback_models"])

        self.assertEqual([], result["auth_models"])
        self.assertIn("401", result["auth_err"] or "")
        self.assertTrue(result["no_arg_has_sonnet"])


class DockerEntrypointTests(unittest.TestCase):
    def test_sync_runtime_dir_preserves_custom_prompts_and_updates_entrypoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "data"
            (src / "xgent_app").mkdir(parents=True)
            (src / "tools").mkdir(parents=True)
            (src / "prompts").mkdir(parents=True)
            (src / "skill-public").mkdir(parents=True)
            (src / "xgent_server.py").write_text("# v1\n", encoding="utf-8")
            (src / "xgent_app" / "mod.py").write_text("X = 1\n", encoding="utf-8")
            (src / "prompts" / "main.txt").write_text("default prompt", encoding="utf-8")
            (src / "skill-public" / "demo.md").write_text("default skill", encoding="utf-8")

            try:
                sync_runtime_dir(src, dst)
            except OSError as exc:
                # Windows without Developer Mode / symlink privileges cannot create dir symlinks;
                # fall back to verifying the exact symlink call arguments via mock.
                if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                    from unittest.mock import patch

                    linked = []

                    def _fake_symlink(target, link_path, target_is_directory=False):
                        linked.append((Path(target), Path(link_path), target_is_directory))

                    with patch("tools.docker_entrypoint.os.symlink", side_effect=_fake_symlink):
                        sync_runtime_dir(src, dst)
                    self.assertEqual("# v1\n", (dst / "xgent_server.py").read_text(encoding="utf-8"))
                    self.assertEqual("default prompt", (dst / "prompts" / "main.txt").read_text(encoding="utf-8"))
                    self.assertTrue(any(lp.name == "xgent_app" and is_dir for _, lp, is_dir in linked))

                    (dst / "prompts" / "main.txt").write_text("custom prompt", encoding="utf-8")
                    (src / "xgent_server.py").write_text("# v2\n", encoding="utf-8")
                    with patch("tools.docker_entrypoint.os.symlink", side_effect=_fake_symlink):
                        sync_runtime_dir(src, dst)
                    self.assertEqual("# v2\n", (dst / "xgent_server.py").read_text(encoding="utf-8"))
                    self.assertEqual("custom prompt", (dst / "prompts" / "main.txt").read_text(encoding="utf-8"))
                    return
                raise

            self.assertFalse((dst / "xgent_server.py").is_symlink())
            self.assertEqual("# v1\n", (dst / "xgent_server.py").read_text(encoding="utf-8"))
            self.assertTrue((dst / "xgent_app").is_symlink())
            self.assertEqual("default prompt", (dst / "prompts" / "main.txt").read_text(encoding="utf-8"))

            # User customizes prompt and image upgrades xgent_server.py -> v2.
            (dst / "prompts" / "main.txt").write_text("custom prompt", encoding="utf-8")
            (src / "xgent_server.py").write_text("# v2\n", encoding="utf-8")
            sync_runtime_dir(src, dst)

            self.assertEqual("# v2\n", (dst / "xgent_server.py").read_text(encoding="utf-8"))
            self.assertEqual("custom prompt", (dst / "prompts" / "main.txt").read_text(encoding="utf-8"))

    def test_parse_web_state(self):
        state = _parse_web_state("password=yes\nport=8790\nenabled=yes\nterminal=no\n")
        self.assertEqual({"password": "yes", "port": "8790", "enabled": "yes", "terminal": "no"}, state)

    def test_web_host_env_override_defaults_to_loopback(self):
        result = run_in_app(r'''
import json
import xgent_server as bot
print(json.dumps({"default_host": bot.DEFAULT_WEB_HOST}))
''')
        self.assertEqual("127.0.0.1", result["default_host"])


if __name__ == "__main__":
    unittest.main()
