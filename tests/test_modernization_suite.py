"""Comprehensive tests for XGent modernization upgrades:
- Structured FTS5 memory store + hot budget + conflict resolution + episodic recall
- Open Agent Skills (SKILL.md) standard discovery + load_skill
- Accurate CJK/ASCII token estimation + two-stage auto-compaction
- Multi-provider prompt caching (Claude static/dynamic split, OpenAI key, Gemini parts)
- Structured tool schemas + deferred MCP tool search + parallel read waves
- Permission modes + deterministic PreToolUse/PostToolUse hooks + bwrap sandbox
- Role-based multi-model router + transient fallback + cooldown
- Native headless browser tool (SSRF guard + real Chromium local navigation)
"""

from __future__ import annotations

import asyncio
import http.server
import json
import logging
import socketserver
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from xgent_app.agent_browser import run_browser_action, validate_browser_url
from xgent_app.agent_dispatch import dispatch_standard_protocol
from xgent_app.agent_hooks import (
    HookSpec,
    authorize_tool_execution,
    classify_tool_risk,
    load_hook_specs,
    run_lifecycle_hooks,
)
from xgent_app.auto_compact import evaluate_compaction_need, micro_compact_history
from xgent_app.context_limits import estimate_input_tokens, estimate_text_tokens
from xgent_app.mcp_deferred import (
    search_mcp_catalog,
    should_defer_mcp_tools,
    summarize_deferred_servers,
)
from xgent_app.memory_store import MemoryStore, recall_conversation_history
from xgent_app.model_router import ModelRouter, ModelTarget, is_transient_provider_error
from xgent_app.parallel_tools import is_parallel_read_only, plan_parallel_read_waves
from xgent_app.prompt_cache import (
    apply_claude_prompt_cache,
    apply_openai_prompt_cache,
    build_gemini_stable_system_parts,
    is_openai_prompt_cache_rejection,
    split_system_prompt_for_caching,
    strip_claude_prompt_cache,
    strip_openai_prompt_cache,
)
from xgent_app.sandbox import build_bwrap_argv, normalize_sandbox_mode, prepare_sandboxed_command
from xgent_app.skill_standard import discover_skills, load_skill_document, parse_skill_frontmatter
from xgent_app.tool_calls import ToolSession, definitions, operation


# =========================================================================
# 1. Structured Memory Engine & Episodic Recall
# =========================================================================

def test_memory_store_upsert_conflict_resolution_search_ttl_and_hot_budget(tmp_path):
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir()
    (mem_dir / "legacy_pref.txt").write_text("默认使用台湾家宽代理节点", encoding="utf-8")

    store = MemoryStore(mem_dir)
    stats = store.sync_legacy_txt_files()
    assert stats["imported"] == 1

    # Key-based conflict resolution: same key updates instead of duplicating
    act1, item1 = store.upsert_memory(
        "首选构建节点为 cloudnium西雅图", key="build_node", scope="global", tags=["vps"], pinned=True, importance=5
    )
    assert act1 == "added"
    act2, item2 = store.upsert_memory(
        "首选构建节点已切换为 牛马云cloudnium-lax", key="build_node", scope="global", tags=["build"], pinned=True, importance=5
    )
    assert act2 == "updated"
    assert item2.id == item1.id
    assert set(item2.tags) == {"vps", "build"}

    # No-op on identical re-insert
    act3, _ = store.upsert_memory(
        "首选构建节点已切换为 牛马云cloudnium-lax", key="build_node", scope="global", tags=["vps", "build"], pinned=True, importance=5
    )
    assert act3 == "noop"

    # High-similarity merge without explicit key
    store.upsert_memory("部署野邮局时必须使用三容器架构并开启内置Unbound递归DNS", scope="project")
    act_sim, _ = store.upsert_memory("部署野邮局时必须使用三容器架构并开启内置Unbound递归DNS校验", scope="project")
    assert act_sim == "updated"

    # Ephemeral TTL memory expires cleanly
    store.upsert_memory("临时测试令牌即将失效", key="tmp_fact", scope="ephemeral", ttl_seconds=1.0)
    assert len(store.search_memories("临时测试令牌", scope="ephemeral")) == 1
    purged = store.purge_expired(now=time.time() + 10.0)
    assert purged == 1

    # FTS5 / hybrid ranked search finds both structured & bridged legacy txt memories
    hits = store.search_memories("cloudnium-lax")
    assert hits and hits[0].key == "build_node"
    legacy_hits = store.search_memories("台湾家宽")
    assert legacy_hits and legacy_hits[0].source_file == "legacy_pref.txt"

    # Hot budget strictly caps injected system prompt size
    for i in range(15):
        store.upsert_memory(f"长期项目约束记录编号_{i}：" + ("详细规范内容" * 30), key=f"rule_{i}", scope="project", importance=2)
    hot = store.render_hot_memory_prompt(budget_chars=600)
    assert "【用户记忆】" in hot
    assert "memory_search" in hot
    assert len(hot) < 900

    # Delete removes both structured entry and bridged legacy file
    removed = store.delete_memory("build_node")
    assert removed is not None and removed.id == item1.id
    assert store.delete_memory("build_node") is None


def test_episodic_recall_conversation_history(tmp_path):
    db_file = tmp_path / "xgent_memory.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, name TEXT)")
    conn.execute(
        "CREATE TABLE global_messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, msg_type TEXT, content TEXT, timestamp TEXT, withdrawn INTEGER DEFAULT 0)"
    )
    conn.execute("INSERT INTO chat_sessions VALUES ('s1', '架构讨论'), ('s2', '当前会话')")
    conn.execute(
        "INSERT INTO global_messages VALUES (1, 's1', 'user', 'user_text', '请给 OmniPulse 加上 nftables 联防回滚', '2026-12-20', 0)"
    )
    conn.execute(
        "INSERT INTO global_messages VALUES (2, 's2', 'user', 'user_text', 'nftables 当前会话噪声', '2026-12-25', 0)"
    )
    conn.execute(
        "INSERT INTO global_messages VALUES (3, 's1', 'user', 'user_text', '已撤回的 nftables 消息', '2026-12-21', 1)"
    )
    conn.commit()
    conn.close()

    hits = recall_conversation_history(db_file, "nftables", exclude_conversation_id="s2")
    assert len(hits) == 1
    assert hits[0]["conversation_id"] == "s1"
    assert hits[0]["conversation_name"] == "架构讨论"


# =========================================================================
# 2. Open Agent Skills Standard (SKILL.md)
# =========================================================================

def test_standard_skill_md_and_legacy_coexistence(tmp_path):
    pub = tmp_path / "skill-public"
    priv = tmp_path / "skill-private"
    pub.mkdir()
    priv.mkdir()

    # Legacy flat skill
    (pub / "legacy.md").write_text("```!\n传统技能简介\n```\n\n正文内容", encoding="utf-8")

    # Standard directory skill bundle
    bundle = priv / "cpa-updater"
    (bundle / "scripts").mkdir(parents=True)
    (bundle / "references").mkdir(parents=True)
    (bundle / "scripts" / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (bundle / "references" / "api.md").write_text("# API", encoding="utf-8")
    (bundle / "SKILL.md").write_text(
        "---\nname: cpa-updater\ndescription: 一键平滑升级本地 CPA 服务\nallowed-tools: [exec_command, read_file]\nversion: 1.2.0\n---\n\n# 详细步骤\n1. 检查版本\n",
        encoding="utf-8",
    )

    dirs = [(pub, ""), (priv, "private/")]
    found = discover_skills(dirs)
    assert len(found) == 2
    by_name = {s.name: s for s in found}
    assert by_name["legacy"].format == "legacy"
    assert by_name["cpa-updater"].format == "standard"
    assert by_name["cpa-updater"].logical_path == "private/cpa-updater/SKILL.md"
    assert by_name["cpa-updater"].allowed_tools == ["exec_command", "read_file"]
    assert len(by_name["cpa-updater"].scripts) == 1
    assert len(by_name["cpa-updater"].references) == 1

    loaded = load_skill_document("cpa-updater", dirs)
    assert loaded["success"] is True
    assert "详细步骤" in loaded["body"]

    # Hidden skill cannot be loaded; disabled skill CAN be loaded on demand
    hidden_res = load_skill_document("cpa-updater", dirs, hidden={"private/cpa-updater/SKILL.md"})
    assert hidden_res["success"] is False
    disabled_res = load_skill_document("cpa-updater", dirs, disabled={"private/cpa-updater/SKILL.md"})
    assert disabled_res["success"] is True and disabled_res["disabled"] is True

    meta, body = parse_skill_frontmatter("无 frontmatter 正文")
    assert meta == {} and body == "无 frontmatter 正文"


# =========================================================================
# 3. CJK Token Estimation, Two-Stage Auto-Compaction & Multi-Provider Cache
# =========================================================================

def test_cjk_token_estimation_and_auto_compaction():
    zh_text = "这是一段中文架构设计说明" * 100
    raw_utf8_bytes = len(zh_text.encode("utf-8"))
    est = estimate_text_tokens(zh_text)
    # Must NOT blindly treat 3 UTF-8 bytes per CJK char as 3 tokens
    assert est < raw_utf8_bytes * 0.55
    assert est >= len(zh_text)

    en_text = "hello world architecture design " * 100
    assert estimate_text_tokens(en_text) < len(en_text) * 0.45

    big_output = "[run结果] 命令输出:\n完整原始输出: /tmp/out.log\n" + ("日志行内容 " * 1000)
    history = [
        {"role": "user", "content": "开始排查"},
        {"role": "assistant", "content": "好的"},
        {"role": "user", "content": big_output},
        {"role": "assistant", "content": "已分析"},
        {"role": "user", "content": "最新问题"},
        {"role": "assistant", "content": "最新回答"},
    ]
    compacted, stats = micro_compact_history(history, keep_recent=2, max_tool_chars=500)
    assert stats["messages_compacted"] == 1
    assert stats["chars_saved"] > 3000
    assert "/tmp/out.log" in compacted[2]["content"]
    assert "Micro-compact" in compacted[2]["content"]
    # Original input is never mutated
    assert len(history[2]["content"]) == len(big_output)

    plan = evaluate_compaction_need(
        history,
        "system",
        {"context_window": estimate_input_tokens(history, "system", {}) + 4200, "output_reserve_tokens": 4096},
    )
    assert plan.action == "auto_compress"


def test_multi_provider_prompt_caching():
    sys_prompt = "固定系统规范内容...\n\n【用户记忆】\n动态偏好：使用中文回复\n"
    stable, volatile = split_system_prompt_for_caching(sys_prompt)
    assert "固定系统规范" in stable and "【用户记忆】" not in stable
    assert volatile.startswith("\n\n【用户记忆】")

    # Claude splits static cached block from volatile memory block
    body = {"model": "claude-sonnet", "system": sys_prompt, "messages": [{"role": "user", "content": "hi"}]}
    state = apply_claude_prompt_cache(body)
    assert state["applied"] is True
    assert isinstance(body["system"], list) and len(body["system"]) == 2
    assert "cache_control" in body["system"][0]
    assert "cache_control" not in body["system"][1]
    assert strip_claude_prompt_cache(body, state) is True
    assert body["system"] == sys_prompt

    # OpenAI prompt_cache_key apply / reject / strip
    oai = {"model": "gpt-5", "messages": []}
    oai_state = apply_openai_prompt_cache(oai, conversation_id="conv-1", system_prompt=sys_prompt)
    assert oai_state["applied"] and oai["prompt_cache_key"].startswith("xgent-")
    assert is_openai_prompt_cache_rejection("Unknown parameter: prompt_cache_key", oai_state)
    assert strip_openai_prompt_cache(oai, oai_state) and "prompt_cache_key" not in oai

    # Gemini system parts split
    parts = build_gemini_stable_system_parts(sys_prompt)
    assert len(parts) == 2 and parts[0]["text"] == stable


# =========================================================================
# 4. Structured Tool Schemas, Deferred MCP & Parallel Waves
# =========================================================================

def test_structured_tool_schemas_and_deferred_mcp():
    # Structured read_file with start_line/end_line
    blk_read = operation({"id": "c1", "name": "read_file", "arguments": {"path": "/a/b.py", "start_line": 10, "end_line": 25}})
    assert blk_read["type"] == "read" and blk_read["body"] == "/a/b.py:10-25"

    # Structured search_files
    blk_grep = operation({
        "id": "c2", "name": "search_files",
        "arguments": {"pattern": "def foo", "path": "xgent_app", "glob": "*.py", "ignore_case": True, "max_results": 20},
    })
    assert blk_grep["type"] == "grep"
    assert "def foo" in blk_grep["body"] and "glob: *.py" in blk_grep["body"] and "-i" in blk_grep["body"]

    # Legacy search_files still works
    blk_grep_legacy = operation({"id": "c3", "name": "search_files", "arguments": {"query": "needle\nglob: *.md"}})
    assert blk_grep_legacy["body"] == "needle\nglob: *.md"

    # Structured search_web
    blk_search = operation({
        "id": "c4", "name": "search_web",
        "arguments": {"query": "FastAPI", "max_results": 5, "depth": "advanced", "sites": ["fastapi.tiangolo.com"]},
    })
    assert "max: 5" in blk_search["body"] and "site: fastapi.tiangolo.com" in blk_search["body"]

    # Deferred MCP catalog (>24 tools) hides raw schemas and exposes mcp_search_tools
    big_mcp = {
        f"mcp__srv{i // 10}__tool_{i}": {
            "server": f"srv{i // 10}", "tool": f"tool_{i}",
            "description": f"Tool number {i} for database query" if i == 17 else f"Misc tool {i}",
            "parameters": {"type": "object", "properties": {}},
        }
        for i in range(30)
    }
    assert should_defer_mcp_tools(big_mcp) is True
    assert "30 个 MCP 工具" in summarize_deferred_servers(big_mcp)
    sess = ToolSession("openai", "p", "m", "r")
    sess.mcp_tools = big_mcp
    defs_deferred = definitions("openai", session=sess)
    names_deferred = {d["function"]["name"] for d in defs_deferred}
    assert "mcp_search_tools" in names_deferred and "mcp_call_tool" in names_deferred
    assert "mcp__srv1__tool_17" not in names_deferred

    # Search finds tool_17
    hits = search_mcp_catalog(big_mcp, "database query")
    assert hits and hits[0]["tool"] == "tool_17"

    # New read-only tools participate in parallel waves
    blocks = [
        {"type": "memory_search"}, {"type": "recall_history"}, {"type": "load_skill"},
        {"type": "memory_upsert"}, {"type": "read"}, {"type": "browse_web"},
    ]
    assert is_parallel_read_only({"type": "memory_search"}) is True
    assert is_parallel_read_only({"type": "memory_upsert"}) is False
    waves = plan_parallel_read_waves(blocks)
    assert set(waves.keys()) == {0, 4}


# =========================================================================
# 5. Permission Modes, Lifecycle Hooks & bwrap Sandbox
# =========================================================================

def test_permission_modes_hooks_and_sandbox(tmp_path):
    async def _run():
        assert classify_tool_risk({"type": "read"}) == "read"
        assert classify_tool_risk({"type": "file"}) == "write"
        assert classify_tool_risk({"type": "run", "body": "rm -rf /tmp/x && rm -rf /"}) == "destructive"

        # read_only mode blocks writes/exec, allows reads
        d_read = await authorize_tool_execution({"type": "memory_search"}, permission_mode="read_only")
        assert d_read.allowed is True
        d_write = await authorize_tool_execution({"type": "edit"}, permission_mode="read_only")
        assert d_write.allowed is False

        # approve_writes invokes approval callback
        seen = []
        async def _deny_cb(blk, risk):
            seen.append((blk["type"], risk))
            return False
        d_app = await authorize_tool_execution({"type": "run", "body": "echo hi"}, permission_mode="approve_writes", approval_callback=_deny_cb)
        assert d_app.allowed is False and seen == [("run", "exec")]

        # Real PreToolUse hook denying a matched tool via JSON stdout
        hook_script = tmp_path / "guard.py"
        hook_script.write_text(
            "import sys, json\n"
            "ev = json.load(sys.stdin)\n"
            "if 'secret' in ev.get('body', ''):\n"
            "    print(json.dumps({'decision': 'deny', 'reason': '禁止读取敏感词'}))\n"
            "else:\n"
            "    print(json.dumps({'decision': 'allow'}))\n",
            encoding="utf-8",
        )
        hooks_json = tmp_path / "hooks.json"
        hooks_json.write_text(
            json.dumps({"PreToolUse": [{"matcher": "^run$", "command": [sys.executable, str(hook_script)], "timeout": 5}]}),
            encoding="utf-8",
        )
        loaded_hooks = load_hook_specs(hooks_json)
        assert "PreToolUse" in loaded_hooks
        res_block = await run_lifecycle_hooks("PreToolUse", {"body": "cat secret.env"}, hooks=loaded_hooks, tool_name="run")
        assert res_block.allowed is False and "敏感词" in res_block.reason
        res_ok = await run_lifecycle_hooks("PreToolUse", {"body": "echo ok"}, hooks=loaded_hooks, tool_name="run")
        assert res_ok.allowed is True

        # Sandbox argv & strict mode
        assert normalize_sandbox_mode("BWRAP_NO_NET") == "bwrap_no_net"
        argv = build_bwrap_argv("echo hi", tmp_path, allow_network=False, bwrap_binary="/usr/bin/bwrap")
        assert "--ro-bind" in argv and "--unshare-net" in argv and "--unshare-pid" in argv
        assert argv[-3:] == ["/bin/bash", "-c", "echo hi"]
        argv_off, err_off = prepare_sandboxed_command("echo hi", tmp_path, mode="off")
        assert argv_off is None and err_off is None

    asyncio.run(_run())


# =========================================================================
# 6. Multi-Model Router & Automatic Fallback
# =========================================================================

def test_model_router_roles_fallback_and_cooldown():
    async def _run():
        assert is_transient_provider_error("HTTP 429 Too Many Requests") is True
        assert is_transient_provider_error("503 Service Unavailable") is True
        assert is_transient_provider_error("401 Unauthorized invalid api key") is False

        router = ModelRouter(base_cooldown=60.0)
        chain = router.build_candidate_chain(
            "fast",
            primary_provider="main_p",
            primary_model="flagship",
            role_routes={"fast": {"provider": "fast_p", "model": "mini"}},
            fallbacks=[{"provider": "backup_p", "model": "backup_model"}],
        )
        assert [(c.provider, c.model) for c in chain] == [
            ("fast_p", "mini"), ("main_p", "flagship"), ("backup_p", "backup_model")
        ]

        attempts = []
        async def _runner(target: ModelTarget):
            attempts.append(target.key)
            if target.provider == "fast_p":
                raise RuntimeError("HTTP 429 rate limit exceeded")
            return f"ok-from-{target.provider}"

        val, used = await router.execute_with_fallback(chain, _runner)
        assert val == "ok-from-main_p" and used.provider == "main_p"
        assert attempts == ["fast_p::mini", "main_p::flagship"]
        # Failed target is now in cooldown and demoted behind healthy targets
        chain2 = router.build_candidate_chain(
            "fast",
            primary_provider="main_p",
            primary_model="flagship",
            role_routes={"fast": {"provider": "fast_p", "model": "mini"}},
            fallbacks=[{"provider": "backup_p", "model": "backup_model"}],
        )
        assert chain2[-1].provider == "fast_p"

    asyncio.run(_run())


# =========================================================================
# 7. Headless Browser Tool (SSRF Guard + Real Local Chromium Render)
# =========================================================================

def test_browser_ssrf_guard_and_real_js_render(tmp_path):
    async def _run():
        for bad in ("http://127.0.0.1:8080", "http://localhost/admin", "http://169.254.169.254/latest", "http://10.0.0.1", "file:///etc/passwd"):
            with pytest.raises(ValueError):
                validate_browser_url(bad, allow_private=False)

        # Spin up local ephemeral HTTP page with dynamic JS rendering
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                html = (
                    "<!doctype html><html><head><title>XGent Browser Test</title></head>"
                    "<body><div id='app'>loading</div><button id='btn' onclick=\"document.getElementById('app').innerText='CLICKED_OK'\">Go</button>"
                    "<script>document.getElementById('app').innerText='JS_RENDERED_42';</script></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

            def log_message(self, *args):
                pass

        httpd = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            res = await run_browser_action(action="goto", url=f"http://127.0.0.1:{port}/", allow_private=True)
            assert res["success"] is True
            assert "JS_RENDERED_42" in res["output"]
            res_click = await run_browser_action(action="click", url=f"http://127.0.0.1:{port}/", selector="#btn", allow_private=True)
            assert res_click["success"] is True and "CLICKED_OK" in res_click["output"]
            res_shot = await run_browser_action(action="screenshot", url=f"http://127.0.0.1:{port}/", screenshot_dir=tmp_path, allow_private=True)
            assert res_shot["success"] is True and Path(res_shot["screenshot_path"]).is_file()
        finally:
            httpd.shutdown()
            httpd.server_close()

    asyncio.run(_run())


# =========================================================================
# 8. End-to-End dispatch_standard_protocol Integration
# =========================================================================

def test_dispatch_memory_and_skill_tools_end_to_end(tmp_path):
    async def _run():
        (tmp_path / "memory").mkdir()
        sk_dir = tmp_path / "skill-private" / "demo-skill"
        sk_dir.mkdir(parents=True)
        (sk_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: 演示技能\n---\n\n执行步骤 ABC", encoding="utf-8")

        fake_exec = SimpleNamespace(current_work_dir=lambda: str(tmp_path))
        log = logging.getLogger("test_modernization")

        # Upsert -> Search -> Delete memory via dispatch_standard_protocol
        up = await dispatch_standard_protocol(
            {"type": "memory_upsert", "structured_args": {"content": "喜欢深色极简主题", "key": "ui_theme", "pinned": True}},
            executor=fake_exec, provider_api_format="openai", stop_event_factory=asyncio.Event, logger=log,
        )
        assert up is not None and up["success"] is True and "已新增" in up["output"]

        srch = await dispatch_standard_protocol(
            {"type": "memory_search", "structured_args": {"query": "深色极简"}},
            executor=fake_exec, provider_api_format="openai", stop_event_factory=asyncio.Event, logger=log,
        )
        assert srch is not None and srch["success"] is True and "ui_theme" in srch["output"]

        # Load SKILL.md via dispatch_standard_protocol
        sk = await dispatch_standard_protocol(
            {"type": "load_skill", "structured_args": {"name": "demo-skill"}},
            executor=fake_exec, provider_api_format="openai", stop_event_factory=asyncio.Event, logger=log,
        )
        assert sk is not None and sk["success"] is True and "执行步骤 ABC" in sk["output"]

        # Permission read_only blocks memory_delete cleanly
        blocked = await dispatch_standard_protocol(
            {"type": "memory_delete", "structured_args": {"identifier": "ui_theme"}},
            executor=fake_exec, provider_api_format="openai", stop_event_factory=asyncio.Event, logger=log,
            permission_mode="read_only",
        )
        assert blocked is not None and blocked["success"] is False and "拦截" in blocked["output"]

        # Deleting under full_auto succeeds
        deleted = await dispatch_standard_protocol(
            {"type": "memory_delete", "structured_args": {"identifier": "ui_theme"}},
            executor=fake_exec, provider_api_format="openai", stop_event_factory=asyncio.Event, logger=log,
        )
        assert deleted is not None and deleted["success"] is True and "已删除" in deleted["output"]

    asyncio.run(_run())
