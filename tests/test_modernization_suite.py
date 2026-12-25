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
    # Flat .txt files are completely ignored now — pure SQLite + FTS5 store only
    (mem_dir / "ignored_legacy.txt").write_text("不应被自动桥接的旧文本", encoding="utf-8")

    store = MemoryStore(mem_dir)
    assert store.list_memories() == []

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

    # FTS5 / hybrid ranked search finds structured memories cleanly
    hits = store.search_memories("cloudnium-lax")
    assert hits and hits[0].key == "build_node"
    assert store.search_memories("不应被自动桥接") == []

    # Hot budget disabled (DEFAULT): injects ALL structured memories with ZERO truncation
    for i in range(15):
        store.upsert_memory(f"长期项目约束记录编号_{i}：" + ("详细规范内容" * 30), key=f"rule_{i}", scope="project", importance=2)
    full_prompt = store.render_hot_memory_prompt(budget_chars=600, budget_enabled=False)
    assert "【用户记忆】" in full_prompt
    assert "memory_search" not in full_prompt
    assert "长期项目约束记录编号_14" in full_prompt

    # Hot budget enabled (opt-in): strictly caps injected system prompt size
    hot = store.render_hot_memory_prompt(budget_chars=600, budget_enabled=True)
    assert "【用户记忆】" in hot
    assert "memory_search" in hot
    assert len(hot) < 900

    # Meta update (pin/scope/importance) works cleanly
    upd = store.update_memory_meta("rule_0", pinned=True, importance=5, scope="global")
    assert upd is not None and upd.pinned is True and upd.importance == 5 and upd.scope == "global"

    # Delete & clear_all work cleanly
    removed = store.delete_memory("build_node")
    assert removed is not None and removed.id == item1.id
    assert store.delete_memory("build_node") is None
    assert store.clear_all_memories() >= 15
    assert store.list_memories() == []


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

def test_standard_skill_md_only_discovery_and_load(tmp_path):
    pub = tmp_path / "skill-public"
    priv = tmp_path / "skill-private"
    pub.mkdir()
    priv.mkdir()

    # Flat legacy .md files are completely ignored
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
    assert len(found) == 1
    s = found[0]
    assert s.name == "cpa-updater"
    assert s.format == "standard"
    assert s.logical_path == "private/cpa-updater/SKILL.md"
    assert s.allowed_tools == ["exec_command", "read_file"]
    assert len(s.scripts) == 1
    assert len(s.references) == 1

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


# =========================================================================
# 9. Stateful Browser Session Persistence & Cleanup
# =========================================================================

def test_stateful_browser_session_persists_state_and_closes():
    from xgent_app.agent_browser import get_browser_session_manager

    async def _run():
        class _StatefulHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                html = (
                    "<!doctype html><html><head><title>Stateful</title></head><body>"
                    "<input id='name' value=''/>"
                    "<button id='apply' onclick=\"document.getElementById('out').innerText='HELLO:' + document.getElementById('name').value\">Apply</button>"
                    "<div id='out'>EMPTY</div></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

            def log_message(self, *args):
                pass

        httpd = socketserver.TCPServer(("127.0.0.1", 0), _StatefulHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        sid = None
        try:
            r1 = await run_browser_action(
                action="fill", url=f"http://127.0.0.1:{port}/",
                selector="#name", value="HanLing", allow_private=True, keep_session=True,
            )
            assert r1["success"] is True and r1.get("session_id")
            sid = r1["session_id"]
            # Second step reuses the SAME open page without reloading URL
            r2 = await run_browser_action(
                action="click", selector="#apply", session_id=sid, allow_private=True,
            )
            assert r2["success"] is True and "HELLO:HanLing" in r2["output"]
            r3 = await run_browser_action(action="close", session_id=sid)
            assert r3["success"] is True
            assert sid not in get_browser_session_manager().active_session_ids()
        finally:
            if sid:
                await get_browser_session_manager().close_session(sid)
            httpd.shutdown()
            httpd.server_close()

    asyncio.run(_run())


# =========================================================================
# 10. Opt-in Auto-Memory Extraction & Secret Guard
# =========================================================================

def test_auto_memory_extraction_and_secret_filtering(tmp_path):
    from xgent_app.auto_memory import contains_sensitive_secret, extract_and_store_turn_memories, parse_extracted_facts

    assert contains_sensitive_secret("my key is sk-1234567890abcdefghij") is True
    assert contains_sensitive_secret("请默认使用简体中文回复") is False

    raw_json = json.dumps({
        "facts": [
            {"key": "reply_lang", "content": "始终使用简体中文回复", "scope": "global", "tags": ["pref"], "importance": 4},
            {"key": "leaked", "content": "api_key=supersecretvalue12345", "scope": "global"},
        ]
    }, ensure_ascii=False)
    facts = parse_extracted_facts(f"```json\n{raw_json}\n```")
    assert len(facts) == 1 and facts[0]["key"] == "reply_lang"

    async def _run():
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()

        async def _fake_llm(sys_p, hist):
            return raw_json

        saved = await extract_and_store_turn_memories(
            mem_dir, "以后所有回答请始终使用简体中文，保持简洁", "好的，已记住。", llm_call=_fake_llm
        )
        assert len(saved) == 1 and saved[0]["action"] == "added"
        store = MemoryStore(mem_dir)
        hits = store.search_memories("简体中文")
        assert hits and hits[0].key == "reply_lang"

        # Secret user messages are skipped before even calling the LLM
        called = []
        async def _should_not_call(sys_p, hist):
            called.append(True)
            return raw_json
        res_sec = await extract_and_store_turn_memories(
            mem_dir, "我的密钥是 sk-abcdefghijklmnopqrstuv", "收到", llm_call=_should_not_call
        )
        assert res_sec == [] and not called

    asyncio.run(_run())


# =========================================================================
# 11. KnowledgeDocuments Standard SKILL.md Support
# =========================================================================

def test_knowledge_documents_standard_skill_md_crud(tmp_path):
    from xgent_app.knowledge import DocumentError, KnowledgeDocuments

    pub = tmp_path / "skill-public"
    priv = tmp_path / "skill-private"
    pub.mkdir()
    priv.mkdir()

    ns = {
        "SKILL_PUBLIC_DIR": str(pub),
        "SKILL_PRIVATE_DIR": str(priv),
        "list_skill_files": lambda: ["private/new-std/SKILL.md"],
    }
    docs = KnowledgeDocuments(ns)
    created = docs.create("skills", slug="new-std")
    assert created["path"] == "private/new-std/SKILL.md"
    assert created["format"] == "standard"
    assert created["name"] == "new-std"
    assert (priv / "new-std" / "scripts").is_dir()

    listed = {item["path"]: item for item in docs.list("skills")}
    assert list(listed.keys()) == ["private/new-std/SKILL.md"]
    with pytest.raises(DocumentError):
        docs.read("skills", "private/old-skill.md")


# =========================================================================
# 12. Settings Default-OFF Policy, Workbench Structured Memory & Web UI ESM Check
# =========================================================================

def test_all_autonomous_settings_default_off_and_webui_assets_parse():
    from tests.test_thinking_params import run_in_app

    # 1. Verify default-OFF values & round-trip persistence in real app runtime
    res = run_in_app(r'''
import asyncio, json
from xgent_app.workbench import Workbench

async def main():
    await bot.UserDataManager.init()
    db = await bot.BotMemoryDB.get_instance()
    try:
        initial = await bot._web_read_settings()
        vals = initial['values']
        defaults_off = {
            k: vals[k] for k in (
                'auto_micro_compact', 'auto_full_compress', 'openai_prompt_cache',
                'memory_budget_enabled', 'auto_memory_extract',
                'model_auto_fallback_enabled', 'model_role_routing_enabled',
                'sandbox_mode', 'sandbox_strict', 'agent_permission_mode',
            )
        }
        # Round-trip toggles via _web_write_setting
        await bot._web_write_setting('auto_micro_compact', True)
        await bot._web_write_setting('auto_full_compress', True)
        await bot._web_write_setting('model_auto_fallback_enabled', True)
        await bot._web_write_setting('model_role_routing_enabled', True)
        await bot._web_write_setting('memory_budget_enabled', True)
        await bot._web_write_setting('memory_hot_budget_chars', 3600)
        await bot._web_write_setting('agent_permission_mode', 'approve_writes')
        await bot._web_write_setting('sandbox_mode', 'bwrap')
        await bot._web_write_setting('mcp_deferred_threshold', 16)
        after = (await bot._web_read_settings())['values']

        # Workbench structured memory & standard skill endpoints
        w = Workbench(vars(bot))
        up = await w.handle('POST', 'memories/structured_upsert', {'key': 'k1', 'content': '测试结构化记忆', 'scope': 'global', 'pinned': True})
        listed = await w.handle('GET', 'memories/structured', {'q': '结构化'})
        upd = await w.handle('POST', 'memories/structured_update', {'id': up['item']['id'], 'pinned': False})
        deleted = await w.handle('POST', 'memories/structured_delete', {'id': up['item']['id'], 'confirm': True})
        print(json.dumps({
            'defaults_off': defaults_off,
            'after_micro': after['auto_micro_compact'],
            'after_full': after['auto_full_compress'],
            'after_fb': after['model_auto_fallback_enabled'],
            'after_role': after['model_role_routing_enabled'],
            'after_budget_on': after['memory_budget_enabled'],
            'after_budget_chars': after['memory_hot_budget_chars'],
            'after_perm': after['agent_permission_mode'],
            'after_sandbox': after['sandbox_mode'],
            'after_mcp_thr': after['mcp_deferred_threshold'],
            'sm_hits': len(listed['items']),
            'sm_unpinned': upd['item']['pinned'] is False,
            'sm_deleted': deleted['ok'],
        }))
    finally:
        await db.close()

asyncio.run(main())
''')
    d = res["defaults_off"]
    assert d["auto_micro_compact"] is False
    assert d["auto_full_compress"] is False
    assert d["openai_prompt_cache"] is False
    assert d["memory_budget_enabled"] is False
    assert d["auto_memory_extract"] is False
    assert d["model_auto_fallback_enabled"] is False
    assert d["model_role_routing_enabled"] is False
    assert d["sandbox_mode"] == "off"
    assert d["sandbox_strict"] is False
    assert d["agent_permission_mode"] == "full_auto"
    assert res["after_micro"] is True and res["after_full"] is True
    assert res["after_fb"] is True and res["after_role"] is True
    assert res["after_budget_on"] is True and res["after_budget_chars"] == 3600
    assert res["after_perm"] == "approve_writes" and res["after_sandbox"] == "bwrap"
    assert res["after_mcp_thr"] == 16
    assert res["sm_hits"] >= 1 and res["sm_unpinned"] is True and res["sm_deleted"] is True

    # 2. Verify all modified Web UI ES modules parse and load cleanly in real headless Chromium
    from playwright.sync_api import sync_playwright
    from xgent_app.agent_browser import find_chromium_executable

    assets_dir = Path(__file__).resolve().parents[1] / "xgent_app" / "webui" / "assets"

    class _AssetHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(assets_dir), **kwargs)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AssetHandler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        exec_path = find_chromium_executable()
        launch_kw = {"headless": True, "args": ["--no-sandbox", "--no-proxy-server"]}
        if exec_path:
            launch_kw["executable_path"] = exec_path
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kw)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            result = page.evaluate(
                """async () => {
                    const mods = ['settings.js', 'workbench-models.js', 'knowledge.js', 'chat-search.js', 'navigation.js'];
                    const loaded = {};
                    for (const name of mods) {
                        const m = await import('./' + name);
                        loaded[name] = Object.keys(m).sort();
                    }
                    return loaded;
                }"""
            )
            browser.close()
        assert errors == [], f"JS page errors: {errors}"
        assert "settingsView" in result["settings.js"]
        assert "createViews" in result["workbench-models.js"]
        assert "knowledgePage" in result["knowledge.js"]
        assert "DEFAULT_COMMAND_GROUPS" in result["chat-search.js"]
        assert "settingsCategories" in result["navigation.js"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_spawn_subagent_and_tools_catalog_and_ui_regressions():
    """Verify:
    1) spawn_subagent & subagent_status resolve BotMemoryDB via get_conversations().factory() (no NameError);
    2) tools_catalog maps MCP inputSchema properly;
    3) memories tab routes to 'models' (no bootstrap waterfall) & memory writes only invalidate ['models'];
    4) chat.js / chat-history.js / workbench-tools.js parse cleanly in Chromium & queued message ordering stays chronological.
    """
    from tests.test_thinking_params import run_in_app

    res = run_in_app(r'''
import asyncio, json, logging
from xgent_app.agent_dispatch import dispatch_standard_protocol
from xgent_app.conversations import conversation_operation
from xgent_app.workbench import Workbench

async def main():
    await bot.UserDataManager.init()
    db = await bot.BotMemoryDB.get_instance()
    try:
        # 1. spawn_subagent & subagent_status must work inside real shared runtime (no contextlib NameError)
        async with conversation_operation(None, fresh=True, selector='shared'):
            spawn = await dispatch_standard_protocol(
                {
                    "type": "spawn_subagent",
                    "body": "",
                    "structured_args": {
                        "name": "subagent_regression",
                        "prompt": "只读检查环境并返回测试通过",
                        "role": "subagent",
                    },
                },
                executor=bot.AgentExecutor,
                provider_api_format="openai",
                stop_event_factory=lambda: None,
                logger=logging.getLogger("test"),
            )
            assert spawn and spawn.get("success") is True, spawn
            req_id = spawn["job"]["id"]
            status = await dispatch_standard_protocol(
                {
                    "type": "subagent_status",
                    "body": req_id,
                    "structured_args": {"request_id": req_id},
                },
                executor=bot.AgentExecutor,
                provider_api_format="openai",
                stop_event_factory=lambda: None,
                logger=logging.getLogger("test"),
            )
            assert status and status.get("success") is True, status

        # 2. tools_catalog preserves MCP tool inputSchema (not lost via snake_case typo)
        w = Workbench(vars(bot))
        mgr = w._mcp_manager()
        await db.set_config("mcp_servers", {
            "demo_srv": {"enabled": True, "transport": "streamable_http", "url": "http://127.0.0.1:1/mcp"}
        })
        await mgr.load_servers(db)
        rt = mgr._runtime_for("demo_srv")
        rt.tools = [{
            "name": "ping",
            "description": "demo ping",
            "inputSchema": {"type": "object", "properties": {"host": {"type": "string"}}, "required": ["host"]},
        }]
        catalog = await w.tools_catalog({})
        mcp_items = catalog["mcp_tools"]
        print(json.dumps({
            "spawn_ok": spawn["success"],
            "job_id": req_id,
            "child_cid": spawn["job"]["conversation_id"],
            "status_ok": status["success"],
            "status_val": status["result"]["status"],
            "mcp_tool_count": len(mcp_items),
            "mcp_param_props": list((mcp_items[0]["parameters"].get("properties") or {}).keys()) if mcp_items else [],
            "builtin_count": len(catalog["builtin"]),
        }))
    finally:
        await db.close()

asyncio.run(main())
''')
    assert res["spawn_ok"] is True
    assert res["job_id"] and res["child_cid"]
    assert res["status_ok"] is True
    assert res["mcp_tool_count"] == 1
    assert res["mcp_param_props"] == ["host"]
    assert res["builtin_count"] == 28

    # 3. Verify memories route, page-cache invalidation, tools categories, and chat.js syntax + ordering in Chromium
    from playwright.sync_api import sync_playwright
    from xgent_app.agent_browser import find_chromium_executable

    assets_dir = Path(__file__).resolve().parents[1] / "xgent_app" / "webui" / "assets"

    class _AssetHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(assets_dir), **kwargs)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AssetHandler)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        exec_path = find_chromium_executable()
        launch_kw = {"headless": True, "args": ["--no-sandbox", "--no-proxy-server"]}
        if exec_path:
            launch_kw["executable_path"] = exec_path
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kw)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            check = page.evaluate(
                """async () => {
                    const nav = await import('./navigation.js');
                    const pc = await import('./page-cache.js');
                    const tools = await import('./workbench-tools.js');
                    const ch = await import('./chat-history.js');
                    const wm = await import('./workbench-models.js');
                    // Syntax-check chat.js via script blob parse without executing side-effects
                    const chatSrc = await (await fetch('./chat.js')).text();
                    const stripped = chatSrc.replace(/^\\s*import\\s+[\\s\\S]*?;\\s*$/gm, '');
                    new Function(stripped);
                    const memMeta = nav.getTabMeta('ai', 'memories');
                    return {
                        memRoute: memMeta.tab.route,
                        memAffected: pc.affectedPages('/api/workbench/memories/structured_update'),
                        skillAffected: pc.affectedPages('/api/workbench/skills/update'),
                        hasToolsSection: typeof tools.toolsSection === 'function',
                        hasChatHistory: typeof ch.createChatHistory === 'function',
                        hasModelsViews: typeof wm.createViews === 'function',
                        hasPlaceHelper: chatSrc.includes('function placeHistoryRow(') && chatSrc.includes('function appendLiveRow('),
                    };
                }"""
            )
            browser.close()
        assert errors == [], f"JS page errors: {errors}"
        assert check["memRoute"] == "models", check
        assert check["memAffected"] == ["models"], check
        assert check["skillAffected"] == ["models", "settings"], check
        assert check["hasToolsSection"] and check["hasChatHistory"] and check["hasModelsViews"] and check["hasPlaceHelper"], check
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_idle_queue_poll_suppresses_spurious_notify_and_web_file_request_id():
    """Verify idle immediate dispatch does not emit spurious queue_state flash,
    while busy/queued dispatch DOES notify and clearing notifies once; also verify
    public_item exposes request_id for web-file: keys."""
    from tests.test_thinking_params import run_in_app
    from xgent_app.message_queue import public_item

    assert public_item({"id": "q1", "origin": "web", "request_key": "web:abc"})["request_id"] == "abc"
    assert public_item({"id": "q2", "origin": "web", "request_key": "web-file:xyz"})["request_id"] == "xyz"

    res = run_in_app(r'''
import asyncio, json, uuid
from xgent_app.message_queue import MessageQueue
from xgent_app.interaction import interaction
from xgent_app.conversations import bind_conversation

async def main():
    await bot.UserDataManager.init()
    db = await bot.BotMemoryDB.get_instance()
    mgr = bot.get_conversations()
    notifications = []
    dispatched = []
    async def notify(rev):
        notifications.append(rev)
    async def dispatch(batch):
        dispatched.append([it["text"] for it in batch])
    q = mgr.text_queue = MessageQueue(mgr, dispatch, notify=notify)
    await q.start()
    try:
        with interaction("web", "chat"):
            scope = await mgr.resolve()
            with bind_conversation(scope):
                # 1. Idle send: poll() dispatches immediately and must NOT emit spurious queue_state
                item1 = await q.submit("空闲直发", chat_id=1, request_key="web:idle_" + uuid.uuid4().hex)
                assert item1["deferred"] is False
                await q.poll()
                idle_notifies = len(notifications)
                # Wait for background drain task to complete
                for t in list(q._tasks.values()):
                    await t
                await q.poll()
                after_drain_notifies = len(notifications)

                # 2. Busy send: while conversation is running, poll() MUST emit queue_state
                async with mgr.operation(scope, execution=True):
                    item2 = await q.submit("繁忙排队", chat_id=1, request_key="web:busy_" + uuid.uuid4().hex)
                    assert item2["deferred"] is True
                    await q.poll()
                    busy_notifies = len(notifications)
                # Once released and drained, queue clears and notifies once
                await q.poll()
                for t in list(q._tasks.values()):
                    await t
                await q.poll()
                cleared_notifies = len(notifications)
        print(json.dumps({
            "idle_notifies": idle_notifies,
            "after_drain_notifies": after_drain_notifies,
            "busy_notifies": busy_notifies,
            "cleared_notifies": cleared_notifies,
            "dispatched": dispatched,
        }))
    finally:
        await q.close()
        await db.close()

asyncio.run(main())
''')
    assert res["idle_notifies"] == 0, res
    assert res["after_drain_notifies"] == 0, res
    assert res["busy_notifies"] == 1, res
    assert res["cleared_notifies"] >= 2, res
    assert res["dispatched"] == [["空闲直发"], ["繁忙排队"]], res


def test_browser_queued_message_ordering_and_no_idle_flash(tmp_path):
    """Real headless Chromium E2E against WebChatServer verifying:
    1) Sending a message while busy (queued) keeps ongoing Turn 1 bubbles ABOVE it,
       and when it dequeues + becomes durable via record_snapshot, DOM order stays strictly chronological.
    2) Sending an idle message (deferred=False) does not flash '排队中' or '#message-queue'
       even when SSE delivery takes ~800ms (> old 600ms timer).
    """
    import asyncio
    import copy
    import hashlib
    import secrets
    import threading
    from playwright.sync_api import sync_playwright
    from xgent_app.agent_browser import find_chromium_executable
    from xgent_app import web_auth
    from xgent_app.web_server import WebChatConfig, WebChatServer

    exec_path = find_chromium_executable()
    if not exec_path:
        pytest.skip("Chromium unavailable")

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    state = {"items": {"A": []}, "revision": 0, "busy": True, "requests": {}}
    pwd = "test-queue-order-pass"
    pwd_hash = web_auth.hash_password(pwd)

    async def queue_api(action, cid, data):
        if action == "list":
            return {
                "conversation_id": cid, "generation": 7, "revision": state["revision"],
                "items": copy.deepcopy(state["items"].get(cid, [])), "paused": False, "reason": "",
            }
        return {"ok": True}

    async def accept_text(text, request_id=None, generation=None, **kwargs):
        cid = kwargs.get("conversation_id", "A")
        state["revision"] += 1
        deferred = bool(state["busy"])
        item = {
            "id": f"{state['revision']:032x}", "seq": state["revision"], "conversation_id": cid,
            "generation": 7, "revision": 1, "origin": "web", "text": text, "status": "pending",
            "reason": "waiting", "deferred": deferred, "request_id": request_id,
        }
        state["items"].setdefault(cid, []).append(item)
        if not deferred:
            # Simulate server claiming item quickly (25ms) even while browser waits ~800ms for record_snapshot
            state["items"][cid].pop()
        return {"ok": True, "queued": True, **item}

    async def read_conversations():
        return {"current_chat_id": "A", "items": [{"id": "A", "name": "会话A", "generation": 7}]}

    async def read_settings():
        return {"revision": 1, "values": {}, "options": {}}

    async def read_history(limit=50):
        return []

    cfg = WebChatConfig(
        host="127.0.0.1", port=0, password_hash=pwd_hash, bot_token="", authorized_user_id=1,
        loop=loop, submit_message=lambda *a: None, read_history=read_history,
        read_settings=read_settings, write_setting=lambda *a: None,
        request_stop=lambda: None, is_busy=lambda: state["busy"],
        read_conversations=read_conversations, accept_text=accept_text, queue_api=queue_api,
    )
    server = WebChatServer(cfg)
    server.start()
    base = f"http://127.0.0.1:{server._httpd.server_address[1]}"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, executable_path=exec_path, args=["--no-sandbox", "--no-proxy-server"])
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            resp = ctx.request.post(base + "/api/login", data={"password": pwd})
            assert resp.ok, resp.text()
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))

            page.route("**/api/workbench/conversations*", lambda route: route.fulfill(json={
                "current_chat_id": "A", "items": [{"id": "A", "name": "会话A", "generation": 7}],
                "groups": [], "runs": {"A": {"run_id": "r1", "conversation_id": "A"}} if state["busy"] else {},
            }))
            page.route("**/api/workbench/history?*", lambda route: route.fulfill(json={
                "conversation_id": "A", "ui_generation": 7, "busy": state["busy"], "queue_enabled": True,
                "messages": [
                    {"id": 100, "role": "user", "msg_type": "user_text", "content": "MSG_U1", "timestamp": 1000},
                    {"id": 101, "role": "assistant", "msg_type": "ai_reply", "content": "MSG_AI1_R1", "timestamp": 1001},
                ],
                "live": server.outbox.snapshot(), "next_cursor": None,
            }))
            page.route("**/api/workbench/bootstrap*", lambda route: route.fulfill(json={
                "settings": {"revision": 1, "values": {}, "options": {}}, "commands": [],
                "conversations": {"current_chat_id": "A", "items": [{"id": "A", "name": "会话A", "generation": 7}], "groups": []},
                "capabilities": {}, "timezone": "Asia/Shanghai", "asset_version": "test",
            }))

            page.goto(base + "/#/chat?conversation=A", wait_until="domcontentloaded")
            page.locator('.msg-row[data-record-id="101"]').wait_for()
            page.wait_for_function('!document.querySelector("#btn-send").disabled')

            # 1. While Turn 1 is busy, send queued message MSG_U2
            page.locator("#input").fill("MSG_U2_QUEUED")
            page.locator("#btn-send").click()
            page.get_by_text("待发消息 · 1 条", exact=True).wait_for(timeout=3000)

            # 2. Turn 1 continues emitting Tool 1 & AI 1 final via live SSE frames
            server.outbox.put({
                "type": "record_snapshot", "conversation_id": "A", "record_id": 102, "role": "assistant",
                "msg_type": "agent_result", "text": "MSG_TOOL1", "ui_generation": 7, "timestamp": 1002,
            })
            server.outbox.put({
                "type": "record_snapshot", "conversation_id": "A", "record_id": 103, "role": "assistant",
                "msg_type": "ai_reply", "text": "MSG_AI1_FINAL", "ui_generation": 7, "timestamp": 1003,
            })
            page.locator('.msg-row[data-record-id="103"]').wait_for(timeout=3000)

            # 3. Turn 1 ends; MSG_U2 dequeues (queue clears BEFORE record_snapshot, then record_snapshot arrives) + AI 2 replies
            q_item = state["items"]["A"].pop(0)
            state["revision"] += 1
            server.outbox.put({"type": "queue_state", "revision": state["revision"]})
            page.wait_for_timeout(120)
            server.outbox.put({
                "type": "record_snapshot", "conversation_id": "A", "record_id": 104, "role": "user",
                "msg_type": "user_text", "text": "MSG_U2_QUEUED", "queue_id": q_item["id"],
                "web_request_id": q_item["request_id"], "ui_generation": 7, "timestamp": 1004,
            })
            server.outbox.put({
                "type": "record_snapshot", "conversation_id": "A", "record_id": 105, "role": "assistant",
                "msg_type": "ai_reply", "text": "MSG_AI2_REPLY", "ui_generation": 7, "timestamp": 1005,
            })
            page.locator('.msg-row[data-record-id="105"]').wait_for(timeout=3000)

            # Verify strictly chronological DOM order of all visible messages!
            order = page.evaluate("""() => Array.from(document.querySelectorAll('#log > .msg-row'))
                .filter(r => !r.hidden)
                .map(r => r.dataset.recordId + ':' + r.querySelector('.body').textContent.trim())""")
            assert order == [
                "100:MSG_U1",
                "101:MSG_AI1_R1",
                "102:MSG_TOOL1",
                "103:MSG_AI1_FINAL",
                "104:MSG_U2_QUEUED",
                "105:MSG_AI2_REPLY",
            ], f"Out-of-order DOM rows: {order}"

            # 4. Multi-round Agent turn: live message frames (agent_result & agent_status WITHOUT _historyOrder)
            # interleaved with ai_reply record_snapshots must stay BEFORE the final reply!
            server.outbox.put({
                "type": "record_snapshot", "conversation_id": "A", "record_id": 106, "role": "assistant",
                "msg_type": "ai_reply", "text": "AGENT_ROUND_1", "run_id": "r2", "reply_group_id": "g2",
                "ui_generation": 7, "timestamp": 1006,
            })
            server.outbox.put({
                "type": "message", "conversation_id": "A", "message_id": 9001, "msg_type": "agent_result",
                "text": "LIVE_OUTPUT_R1", "run_id": "r2", "reply_group_id": "g2", "ts": 1007,
            })
            server.outbox.put({
                "type": "message", "conversation_id": "A", "message_id": 9002, "msg_type": "agent_status",
                "text": "Agent 第 1 轮 · 1 个操作", "run_id": "r2", "reply_group_id": "g2", "ts": 1008,
            })
            server.outbox.put({
                "type": "record_snapshot", "conversation_id": "A", "record_id": 109, "role": "assistant",
                "msg_type": "ai_reply", "text": "AGENT_FINAL_REPLY", "run_id": "r2", "reply_group_id": "g2",
                "ui_generation": 7, "timestamp": 1009,
            })
            page.locator('.msg-row[data-record-id="109"]').wait_for(timeout=3000)
            agent_tail = page.evaluate("""() => Array.from(document.querySelectorAll('#log > .msg-row'))
                .filter(r => !r.hidden)
                .slice(-4)
                .map(r => r.querySelector('.body').textContent.trim())""")
            assert agent_tail == [
                "AGENT_ROUND_1",
                "LIVE_OUTPUT_R1",
                "Agent 第 1 轮 · 1 个操作",
                "AGENT_FINAL_REPLY",
            ], f"Live tool outputs jumped behind final reply: {agent_tail}"

            # 5. Now Turn 2 finishes -> idle send MSG_U3 must NOT flash '排队中' or '#message-queue' even after 900ms!
            state["busy"] = False
            server.outbox.put({"type": "turn_end", "conversation_id": "A"})
            page.wait_for_timeout(120)
            page.locator("#input").fill("MSG_U3_IDLE")
            page.locator("#btn-send").click()
            # Wait 900ms (exceeds old 600ms flash timer!) before delivering record_snapshot
            page.wait_for_timeout(900)
            assert page.locator("#message-queue").is_hidden(), "Idle send flashed #message-queue!"
            assert page.locator(".message-send-state").filter(has_text="排队中").count() == 0, "Idle send flashed 排队中!"

            browser.close()
            assert errors == [], f"Browser errors: {errors}"
    finally:
        server.stop()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=3)


# =========================================================================
# 13. All Shipped skill-public Packages Follow Standard SKILL.md Layout
# =========================================================================

def test_all_shipped_public_skills_are_pure_standard_skill_md():
    root = Path(__file__).resolve().parents[1]
    sp = root / "skill-public"
    assert not (sp / "script").exists()
    assert list(sp.glob("*.md")) == []
    discovered = discover_skills([(sp, "")])
    assert len(discovered) == 10
    assert all(d.format == "standard" and d.description and d.description != "无简介" for d in discovered)


# =========================================================================
# 14. Subagent v2: Auto-Notify, Continue, List/Latest, Cancel, Prompt & Watchdog
# =========================================================================

def test_subagent_v2_protocol_auto_notify_continue_cancel_and_watchdog():
    from tests.test_thinking_params import run_in_app

    res = run_in_app(r'''
import asyncio, json, logging
from unittest.mock import patch
from xgent_app.agent_dispatch import dispatch_standard_protocol
from xgent_app.conversations import bind_conversation, conversation_operation, current_scope
from xgent_app.tool_calls import definitions

async def main():
    await bot.UserDataManager.init()
    db = await bot.BotMemoryDB.get_instance()
    mgr = bot.get_conversations()
    try:
        activated = []
        cancelled_triggers = []
        async def fake_activate(task, recovery=False):
            activated.append((task["id"], recovery))
        async def fake_cancel(tid):
            cancelled_triggers.append(tid)
            await db.cancel_trigger_tasks(tid)
            return "ok"
        rt = {
            "chat_id": 123,
            "timezone": "Asia/Shanghai",
            "activate_trigger": fake_activate,
            "cancel_trigger": fake_cancel,
            "deliver_progress": bot.SelfTriggerManager.deliver_subagent_progress,
            "require_report": True,
        }

        parent_created = await db.manage_conversation("create", name="subagent_v2_parent", select=False)
        async with conversation_operation(parent_created["conversation_id"], fresh=True):
            parent_scope = current_scope()
            parent_prompt = bot.build_conversation_system_prompt(True)
            assert "【子智能体主动报告协议（强制）】" not in parent_prompt
            # Parent must NOT see report_to_parent in definitions and must be denied if called
            parent_tool_names = {t["function"]["name"] for t in definitions("openai")}
            assert "report_to_parent" not in parent_tool_names
            parent_rep_denied = await dispatch_standard_protocol(
                {"type": "subagent_report", "body": "", "structured_args": {"summary": "bad"}},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
            )
            assert parent_rep_denied["success"] is False

            # 1. spawn_subagent defaults to auto_notify=True, require_report=True & records role='fast'
            s1 = await dispatch_standard_protocol(
                {"type": "spawn_subagent", "body": "", "structured_args": {
                    "name": "worker_alpha", "prompt": "第一轮任务", "role": "fast",
                }},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            assert s1["success"] and s1["job"]["trigger_task_id"] and s1["job"]["role"] == "fast", s1
            assert s1["job"]["require_report"] == 1
            assert len(activated) == 1 and activated[0][0] == s1["job"]["trigger_task_id"]
            child_cid = s1["job"]["conversation_id"]
            req1 = s1["job"]["id"]
            assert await db.active_conversation_job_role(child_cid) == "fast"

            # Child system prompt injects mandatory active report protocol & sees report_to_parent tool
            child_scope = await mgr.resolve(child_cid)
            with bind_conversation(child_scope):
                from xgent_app.tool_calls import ToolSession, session_scope
                with session_scope(ToolSession("openai", "p", "m", "r", mode="toolcall")):
                    child_prompt = bot.build_conversation_system_prompt(True)
                    assert "【子智能体主动报告协议（强制）】" in child_prompt and "report_to_parent" in child_prompt
                    child_tool_names = {t["function"]["name"] for t in definitions("openai")}
                    assert "report_to_parent" in child_tool_names

            # 2. spawn_subagent with conversation_id reuses same child & supports auto_notify=False
            s2 = await dispatch_standard_protocol(
                {"type": "spawn_subagent", "body": "", "structured_args": {
                    "conversation_id": child_cid, "prompt": "第二轮追问", "auto_notify": False,
                }},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            assert s2["success"] and s2["job"]["conversation_id"] == child_cid and s2["job"]["trigger_task_id"] is None, s2
            assert s2["reused_conversation"] is True

            # 3. Strict protocol enforcement: child writes stray prose ("好的我看看") WITHOUT calling report_to_parent -> MUST fail as report_missing!
            async with mgr.operation(await mgr.resolve(child_cid), execution=True):
                cscope = current_scope()
                item = await db.queue_enqueue(scope=cscope, instance="0" * 32,
                    request_key="conversation-job:" + req1, text="第一轮任务", chat_id=123)
                await db.bind_conversation_job_queue(req1, item["id"])
                await db.queue_claim(cscope, first_id=item["id"], owner="0" * 32)
                await db.record_global_message(123, 123, "ai_reply", "assistant",
                    "好的我看了一下，好像没问题（但忘了调 report_to_parent）",
                    metadata={"reply_group_id": "g-stray", "run_id": cscope.run_id})
                mgr._run_outcome = "completed"
            unreported_res = await db.conversation_job_result(req1, parent_scope.conversation_id)
            assert unreported_res["status"] == "completed" and unreported_res["complete"] is True
            assert unreported_res["report_missing"] is True and unreported_res["ok"] is False
            assert unreported_res["report_protocol"] == "missing" and unreported_res["report_status"] == "missing"

            # Check trigger_delivery sends explicit failure alert when child stopped without report_to_parent
            captured_deliveries = []
            async def fake_process(update, context, internal_text, **kwargs):
                captured_deliveries.append(internal_text)
                mgr._run_outcome = "completed"
            run_missing, _ = await db.create_trigger_run(s1["job"]["trigger_task_id"], 100, "process_exit")
            await db.finish_trigger_run(run_missing["run_id"], finished_at=101, status="completed", exit_code=0,
                                        output=json.dumps(unreported_res, ensure_ascii=False))
            with patch.dict(bot.SelfTriggerManager._ns, {"process_conversation": fake_process}):
                await bot.SelfTriggerManager._deliver_run(run_missing["run_id"])
            assert captured_deliveries and "[子智能体失败/未汇报回执]" in captured_deliveries[0], captured_deliveries
            assert "report_to_parent" in captured_deliveries[0]

            # 4. Full active report flow: stage='progress' pushes live card to parent + stage='final' sends ONLY clean report (no duplicate prose)
            s3 = await dispatch_standard_protocol(
                {"type": "spawn_subagent", "body": "", "structured_args": {
                    "name": "worker_beta", "prompt": "检查主机内存并汇报", "auto_notify": True,
                }},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            beta_cid = s3["job"]["conversation_id"]
            req3 = s3["job"]["id"]
            async with mgr.operation(await mgr.resolve(beta_cid), execution=True):
                cscope = current_scope()
                item = await db.queue_enqueue(scope=cscope, instance="0" * 32,
                    request_key="conversation-job:" + req3, text="检查主机内存并汇报", chat_id=123)
                await db.bind_conversation_job_queue(req3, item["id"])
                await db.queue_claim(cscope, first_id=item["id"], owner="0" * 32)
                # 4a. Mid-task progress report
                prog = await dispatch_standard_protocol(
                    {"type": "subagent_report", "body": "", "structured_args": {
                        "stage": "progress", "status": "running",
                        "summary": "已完成第 1/2 步：采集内存数据",
                        "details": "正在汇总 Swap 状态",
                    }},
                    executor=bot.AgentExecutor, provider_api_format="openai",
                    stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                    subagent_runtime=rt,
                )
                assert prog["success"] is True and prog["final_report"] is False
                # 4b. Formal final report via report_to_parent
                fin = await dispatch_standard_protocol(
                    {"type": "subagent_report", "body": "", "structured_args": {
                        "stage": "final", "status": "completed",
                        "summary": "服务器检查完成，可用内存 2.1 GiB",
                        "details": "hostdzire 运行平稳，Swap 空闲 7.7 GiB",
                        "artifacts": ["/tmp/report.txt"],
                    }},
                    executor=bot.AgentExecutor, provider_api_format="openai",
                    stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                    subagent_runtime=rt,
                )
                assert fin["success"] is True and fin["final_report"] is True
                # Even if child also emitted chat noise, parent delivery must ONLY carry the formal report
                await db.record_global_message(123, 123, "ai_reply", "assistant",
                    "DUPLICATE_CHATTER_TABLE_SHOULD_NOT_LEAK",
                    metadata={"reply_group_id": "g-beta", "run_id": cscope.run_id})
                mgr._run_outcome = "completed"

            # Verify progress card was persisted directly into parent conversation history
            parent_hist = await db.get_display_history(50)
            assert any("已完成第 1/2 步：采集内存数据" in str(r.get("content") or "") for r in parent_hist), parent_hist

            # Verify final callback delivers clean formal report and excludes DUPLICATE_CHATTER
            run_ok, _ = await db.create_trigger_run(s3["job"]["trigger_task_id"], 102, "process_exit")
            beta_res = await db.conversation_job_result(req3, parent_scope.conversation_id)
            assert beta_res["ok"] is True and beta_res["report_protocol"] == "tool" and len(beta_res["progress_reports"]) == 1
            await db.finish_trigger_run(run_ok["run_id"], finished_at=103, status="completed", exit_code=0,
                                        output=json.dumps(beta_res, ensure_ascii=False))
            with patch.dict(bot.SelfTriggerManager._ns, {"process_conversation": fake_process}):
                await bot.SelfTriggerManager._deliver_run(run_ok["run_id"])
            assert len(captured_deliveries) == 2
            assert "[子智能体任务回执]" in captured_deliveries[1]
            assert "服务器检查完成，可用内存 2.1 GiB" in captured_deliveries[1]
            assert "/tmp/report.txt" in captured_deliveries[1]
            assert "DUPLICATE_CHATTER_TABLE_SHOULD_NOT_LEAK" not in captured_deliveries[1]

            # Add a later manual intervention turn
            async with mgr.operation(await mgr.resolve(beta_cid), execution=True):
                await db.record_global_message(123, 123, "user_text", "user", "主人手动追问")
                await db.record_global_message(123, 123, "ai_reply", "assistant", "主人手动追问后的最新回复")

            # check_subagent with include_latest sees BOTH formal report AND manual follow-up
            chk_latest = await dispatch_standard_protocol(
                {"type": "subagent_status", "body": "", "structured_args": {
                    "request_id": req3, "include_latest": True,
                }},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
            )
            assert chk_latest["success"] and chk_latest["result"]["ok"] is True
            assert chk_latest["result"]["report_protocol"] == "tool"
            assert "服务器检查完成，可用内存 2.1 GiB" in chk_latest["output"]
            assert "主人手动追问后的最新回复" in chk_latest["output"]

            # check_subagent with conversation_id only sees recent messages
            chk_conv = await dispatch_standard_protocol(
                {"type": "subagent_status", "body": "", "structured_args": {"conversation_id": beta_cid}},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
            )
            assert chk_conv["success"] and "主人手动追问后的最新回复" in chk_conv["output"]

            # check_subagent list mode (empty args) lists both children
            chk_list = await dispatch_standard_protocol(
                {"type": "subagent_status", "body": "", "structured_args": {}},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
            )
            assert chk_list["success"] and len(chk_list["children"]) == 2, chk_list

            # Active report_to_parent(stage='final', status='blocked') marks ok=False cleanly
            s4 = await dispatch_standard_protocol(
                {"type": "spawn_subagent", "body": "", "structured_args": {
                    "name": "worker_blocked", "prompt": "测试受阻汇报", "auto_notify": False,
                }},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            async with mgr.operation(await mgr.resolve(s4["job"]["conversation_id"]), execution=True):
                cscope = current_scope()
                item = await db.queue_enqueue(scope=cscope, instance="0" * 32,
                    request_key="conversation-job:" + s4["job"]["id"], text="测试受阻汇报", chat_id=123)
                await db.bind_conversation_job_queue(s4["job"]["id"], item["id"])
                await db.queue_claim(cscope, first_id=item["id"], owner="0" * 32)
                blk_call = await dispatch_standard_protocol(
                    {"type": "subagent_report", "body": "", "structured_args": {
                        "stage": "final", "status": "blocked",
                        "summary": "缺少目标凭证", "blockers": "需要用户授权",
                    }},
                    executor=bot.AgentExecutor, provider_api_format="openai",
                    stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                    subagent_runtime=rt,
                )
                assert blk_call["success"] is True and blk_call["final_report"] is True
                mgr._run_outcome = "completed"
            blk_res = await db.conversation_job_result(s4["job"]["id"], parent_scope.conversation_id)
            assert blk_res["report_protocol"] == "tool" and blk_res["report_status"] == "blocked" and blk_res["ok"] is False

            # 5. cancel_subagent cancels job & its callback trigger
            s5 = await dispatch_standard_protocol(
                {"type": "spawn_subagent", "body": "", "structured_args": {
                    "name": "worker_cancel", "prompt": "待取消任务", "auto_notify": True,
                }},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            cancel_res = await dispatch_standard_protocol(
                {"type": "subagent_cancel", "body": "", "structured_args": {
                    "request_id": s5["job"]["id"], "reason": "不再需要",
                }},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            assert cancel_res["success"] and cancel_res["job"]["status"] == "cancelled"
            assert s5["job"]["trigger_task_id"] in cancelled_triggers
            t_after = await db.get_trigger_task(s5["job"]["trigger_task_id"])
            assert t_after and t_after["status"] == "cancelled"

            # 6. delete_subagent: strict ownership enforcement + single delete + completed_only bulk cleanup
            rt["delete_conversation"] = bot.delete_conversation
            del_parent = await dispatch_standard_protocol(
                {"type": "subagent_delete", "body": "", "structured_args": {"conversation_id": parent_scope.conversation_id}},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            assert del_parent["success"] is False
            del_global = await dispatch_standard_protocol(
                {"type": "subagent_delete", "body": "", "structured_args": {"conversation_id": "global_memory"}},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            assert del_global["success"] is False

            del_one = await dispatch_standard_protocol(
                {"type": "subagent_delete", "body": "", "structured_args": {"conversation_id": s4["job"]["conversation_id"]}},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            assert del_one["success"] is True, del_one
            assert await db.get_session(s4["job"]["conversation_id"]) is None
            assert await db.get_session(beta_cid) is not None

            del_bulk = await dispatch_standard_protocol(
                {"type": "subagent_delete", "body": "", "structured_args": {"completed_only": True}},
                executor=bot.AgentExecutor, provider_api_format="openai",
                stop_event_factory=lambda: None, logger=logging.getLogger("t"),
                subagent_runtime=rt,
            )
            assert del_bulk["success"] is True, del_bulk
            deleted_cids = {d["conversation_id"] for d in del_bulk["deleted"]}
            assert beta_cid in deleted_cids and s5["job"]["conversation_id"] in deleted_cids, del_bulk
            assert child_cid not in deleted_cids and del_bulk["skipped_active"] == 1, del_bulk
            assert await db.get_session(child_cid) is not None

        print(json.dumps({
            "ok": True,
            "activated_count": len(activated),
            "cancelled_count": len(cancelled_triggers),
            "delivery_failed_alert": "[子智能体失败/未汇报回执]" in captured_deliveries[0],
            "delivery_clean_formal": "DUPLICATE_CHATTER_TABLE_SHOULD_NOT_LEAK" not in captured_deliveries[1],
            "bulk_deleted_count": len(deleted_cids),
            "bulk_skipped_active": del_bulk["skipped_active"],
        }))
    finally:
        await db.close()

asyncio.run(main())
''')
    assert res["ok"] is True
    assert res["activated_count"] == 3
    assert res["cancelled_count"] == 1
    assert res["delivery_failed_alert"] is True
    assert res["delivery_clean_formal"] is True
    assert res["bulk_deleted_count"] == 2
    assert res["bulk_skipped_active"] == 1
