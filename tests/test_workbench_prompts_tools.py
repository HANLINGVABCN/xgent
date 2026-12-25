"""Workbench prompts management, tools/search-key config, and per-conversation usage tests."""
# ruff: noqa: F811 - imported pytest fixtures are dependency injection parameters
import time
import unittest

from tests.test_external_sync import SectionsProbeMixin
from tests.test_workbench_browser import browser_context, ready, workspace_url  # noqa: F401


class WorkbenchPromptsToolsTests(SectionsProbeMixin, unittest.TestCase):
    def test_prompts_read_save_conflict_reset_and_reload(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
from pathlib import Path
from xgent_app.workbench import Workbench, WorkbenchError

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    initial = await w.handle('GET', 'prompts', {})
    keys = [it['key'] for it in initial['items']]
    by_key = {it['key']: it for it in initial['items']}

    # Save assistant_prompt & verify preview reflects new text
    marker = 'CUSTOM_ASSISTANT_MARKER_98765'
    saved = await w.handle('POST', 'prompts/save', {
        'key': 'assistant_prompt',
        'content': marker,
        'revision': by_key['assistant_prompt']['revision'],
    })
    preview_has_marker = marker in saved['preview']['agent_on'] and marker in saved['preview']['agent_off']

    # Stale revision must raise 409
    stale_status = None
    try:
        await w.handle('POST', 'prompts/save', {
            'key': 'assistant_prompt',
            'content': 'overwrite',
            'revision': by_key['assistant_prompt']['revision'],
        })
    except WorkbenchError as exc:
        stale_status = exc.status

    # Required prompt cannot be saved blank
    blank_rejected = False
    try:
        await w.handle('POST', 'prompts/save', {
            'key': 'agent_toolcall_addon',
            'content': '   \n  ',
            'revision': by_key['agent_toolcall_addon']['revision'],
        })
    except WorkbenchError:
        blank_rejected = True

    # Edit then reset a prompt with a shipped default
    await w.handle('POST', 'prompts/save', {
        'key': 'global_prompt_addon',
        'content': 'TEMP_GLOBAL_OVERRIDE',
        'revision': by_key['global_prompt_addon']['revision'],
    })
    after_edit = {it['key']: it for it in (await w.handle('GET', 'prompts', {}))['items']}['global_prompt_addon']
    reset_denied = False
    try:
        await w.handle('POST', 'prompts/reset', {'key': 'global_prompt_addon'})
    except WorkbenchError:
        reset_denied = True
    reset_res = await w.handle('POST', 'prompts/reset', {'key': 'global_prompt_addon', 'confirm': True})

    # External disk edit picked up via reload
    idle_path = Path(ns['PromptFileManager'].get_abs_path('idle_message_prompt'))
    idle_path.write_text('DISK_RELOADED_IDLE_TEXT', encoding='utf-8')
    reloaded = await w.handle('POST', 'prompts/reload', {})
    reloaded_idle = {it['key']: it for it in reloaded['items']}['idle_message_prompt']['content']

    print(json.dumps({
        'count': len(keys),
        'has_all_real_keys': set(ns['PromptFileManager'].FILES.keys()) == set(keys),
        'preview_has_marker': preview_has_marker,
        'stale_status': stale_status,
        'blank_rejected': blank_rejected,
        'is_default_after_edit': after_edit['is_default'],
        'reset_denied': reset_denied,
        'is_default_after_reset': reset_res['item']['is_default'],
        'reloaded_idle': reloaded_idle,
    }))
    await db.close()

asyncio.run(run())
''')
        self.assertEqual(8, result['count'])
        self.assertTrue(result['has_all_real_keys'])
        self.assertTrue(result['preview_has_marker'])
        self.assertEqual(409, result['stale_status'])
        self.assertTrue(result['blank_rejected'])
        self.assertFalse(result['is_default_after_edit'])
        self.assertTrue(result['reset_denied'])
        self.assertTrue(result['is_default_after_reset'])
        self.assertEqual('DISK_RELOADED_IDLE_TEXT', result['reloaded_idle'])

    def test_tools_catalog_and_search_key_lifecycle(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
from xgent_app.tool_calls import TOOLS
from xgent_app.workbench import Workbench, WorkbenchError

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()

    # Start clean with no search key
    ns['BotConfig'].TAVILY_API_KEY = ''
    initial = await w.handle('GET', 'tools', {})

    # Test without key must fail cleanly
    unconfigured_failed = False
    try:
        await w.handle('POST', 'tools/search-test', {})
    except WorkbenchError:
        unconfigured_failed = True

    # Save key: must never return plaintext
    secret = 'tvly-fixture-secret-key-998877'
    saved = await w.handle('POST', 'tools/search-key', {'api_key': secret})
    after_save = await w.handle('GET', 'tools', {})
    leak = secret in (json.dumps(saved) + json.dumps(after_save))

    # Mock run_search to test live test endpoint
    async def fake_search(query, api_key):
        return {'success': api_key == secret, 'results': [{'title': 'a'}, {'title': 'b'}]}
    ns['run_search'] = fake_search
    tested = await w.handle('POST', 'tools/search-test', {})

    # Clear requires confirmation
    clear_denied = False
    try:
        await w.handle('POST', 'tools/search-key', {'action': 'clear'})
    except WorkbenchError:
        clear_denied = True
    cleared = await w.handle('POST', 'tools/search-key', {'action': 'clear', 'confirm': True})

    print(json.dumps({
        'builtin_count': len(initial['builtin']),
        'matches_tools_registry': {t['name'] for t in initial['builtin']} == set(TOOLS.keys()),
        'initially_configured': initial['search']['configured'],
        'unconfigured_failed': unconfigured_failed,
        'configured_after_save': saved['search']['configured'],
        'masked': saved['search']['masked_key'],
        'leak': leak,
        'test_ok': tested['ok'],
        'test_hits': tested['hits'],
        'clear_denied': clear_denied,
        'configured_after_clear': cleared['search']['configured'],
    }))
    await db.close()

asyncio.run(run())
''')
        from xgent_app.tool_calls import TOOLS
        self.assertEqual(len(TOOLS), result['builtin_count'])
        self.assertTrue(result['matches_tools_registry'])
        self.assertFalse(result['initially_configured'])
        self.assertTrue(result['unconfigured_failed'])
        self.assertTrue(result['configured_after_save'])
        self.assertIn('...', result['masked'])
        self.assertFalse(result['leak'])
        self.assertTrue(result['test_ok'])
        self.assertEqual(2, result['test_hits'])
        self.assertTrue(result['clear_denied'])
        self.assertFalse(result['configured_after_clear'])

    def test_conversation_usage_isolation_and_withdrawn_exclusion(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio, time
from xgent_app.workbench import Workbench

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    conn = await db._get_conn()
    now = time.time()

    # Create two conversations and insert token_usage rows
    c1 = (await w.handle('POST', 'conversations/create', {'name': 'Conv 1'}))['current_chat_id']
    c2 = (await w.handle('POST', 'conversations/create', {'name': 'Conv 2'}))['current_chat_id']

    async def add_usage(session_id, model, inp, cached, out, reasoning, withdrawn=0):
        cur = await conn.execute(
            "INSERT INTO global_messages(chat_id,user_id,msg_type,role,content,timestamp,session_id,withdrawn) "
            "VALUES(1,1,'token_usage','system','usage',?,?,?)",
            (now, session_id, withdrawn),
        )
        rowid = cur.lastrowid
        await conn.execute(
            "INSERT INTO token_usage_stats(ts,model,input_tokens,output_tokens,cached_tokens,reasoning_tokens,visible_output_tokens,total_tokens,source_rowid) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (now, model, inp, out, cached, reasoning, max(0, out - reasoning), inp + out, rowid),
        )
        await conn.commit()

    await add_usage(c1, 'gpt-test', 1000, 600, 200, 50, withdrawn=0)
    await add_usage(c1, 'gpt-test', 2000, 1400, 300, 0, withdrawn=0)
    await add_usage(c1, 'gpt-test', 9999, 0, 9999, 0, withdrawn=1)  # withdrawn must be excluded
    await add_usage(c2, 'other-model', 500, 0, 100, 0, withdrawn=0)

    u1 = await w.handle('GET', 'conversation-usage', {'conversation_id': c1})
    u2 = await w.handle('GET', 'conversation-usage', {'conversation_id': c2})

    print(json.dumps({'u1': u1, 'u2': u2}))
    await db.close()

asyncio.run(run())
''')
        u1, u2 = result['u1'], result['u2']
        self.assertEqual(2, u1['calls'])
        self.assertEqual(3000, u1['input_tokens'])
        self.assertEqual(2000, u1['cached_tokens'])
        self.assertEqual(500, u1['output_tokens'])
        self.assertEqual(50, u1['reasoning_tokens'])
        self.assertEqual(3500, u1['total_tokens'])
        self.assertAlmostEqual(66.7, u1['cache_hit_rate'], places=1)
        self.assertEqual(1, u2['calls'])
        self.assertEqual(600, u2['total_tokens'])


def test_browser_prompts_and_tools_tabs_render_and_interact(browser_context, workspace_url):
    import sqlite3

    base = workspace_url["url"]
    page = browser_context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    # 1. Open Models & AI category -> Prompts Management sub-tab
    page.goto(base + "/#/models")
    page.locator("#wb-page .v3-cat-header").wait_for()
    page.get_by_role("tab", name="提示词管理", exact=True).click()
    page.locator(".v3-prompt-layout").wait_for()
    assert page.locator(".v3-prompt-item").count() == 8
    assert "最终系统提示词组装预览" in page.locator("#settings-content").inner_text()

    # Edit assistant_prompt and save
    textarea = page.locator(".v3-prompt-textarea")
    original_val = textarea.input_value()
    textarea.fill(original_val + "\n# UI_TEST_MARKER")
    page.get_by_role("button", name="保存修改 (Ctrl+S)", exact=True).click()
    page.locator(".v3-prompt-status .wb-success").wait_for()
    # Open preview drawer and verify updated content is reflected
    page.locator(".v3-prompt-preview-summary").click()
    assert "# UI_TEST_MARKER" in page.locator(".v3-prompt-preview-pre").inner_text()
    # Restore original content cleanly
    textarea.fill(original_val)
    page.get_by_role("button", name="保存修改 (Ctrl+S)", exact=True).click()
    page.locator(".v3-prompt-status .wb-success").wait_for()

    # 2. Open Tools & Web Search sub-tab under 模型与智能
    page.get_by_role("tab", name="工具与搜索", exact=True).click()
    page.locator(".v3-tools-list").wait_for()
    assert page.locator(".v3-tool-row").count() == 16
    assert "Tavily" in page.locator("#settings-content").inner_text()

    # Filter tools by keyword & expand JSON schema
    page.get_by_label("搜索工具清单", exact=True).fill("search_web")
    assert page.locator(".v3-tool-row").count() == 1
    page.locator(".v3-tool-schema summary").first.click()
    assert '"query"' in page.locator(".v3-tool-schema pre").first.inner_text()

    # 3. Verify Chat header cumulative usage pill + breakdown modal
    convs = browser_context.request.get(base + "/api/workbench/conversations").json()
    cid = convs.get("current_chat_id") or "global_memory"
    conn = sqlite3.connect(workspace_url["database_path"])
    try:
        cur = conn.execute(
            "INSERT INTO global_messages(chat_id,user_id,msg_type,role,content,timestamp,session_id,withdrawn) "
            "VALUES(1,1,'token_usage','system','usage',?,?,0)",
            (time.time(), cid),
        )
        rowid = cur.lastrowid
        conn.execute(
            "INSERT INTO token_usage_stats(ts,model,input_tokens,output_tokens,cached_tokens,reasoning_tokens,visible_output_tokens,total_tokens,source_rowid) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (time.time(), "claude-sonnet-test", 4000, 1200, 3000, 200, 1000, 5200, rowid),
        )
        conn.commit()
    finally:
        conn.close()

    page.goto(base + "/#/chat?conversation=" + str(cid))
    pill = page.locator("#conversation-usage-pill")
    pill.wait_for(state="visible")
    assert "5.2k tok" in pill.inner_text()
    assert "缓存 75%" in pill.inner_text()
    pill.click()
    page.locator(".wb-conv-usage-dialog").wait_for()
    dialog_text = page.locator("#wb-dialog").inner_text()
    assert "5,200" in dialog_text and "claude-sonnet-test" in dialog_text
    page.locator("#wb-dialog-close").click()

    assert not errors, errors
    page.close()


def test_browser_narrow_settings_horizontal_scroll_and_ux(browser_context, workspace_url):
    """Verify horizontal scrolling of settings sub-tabs, narrow nav bar, and auto-retry UX."""
    base = workspace_url["url"]
    page = browser_context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    # 1. Narrow desktop viewport (780x720): left rail stays vertical, 8 sub-tabs overflow & scroll smoothly
    page.set_viewport_size({"width": 780, "height": 720})
    page.goto(base + "/#/models")
    page.locator("#wb-page .v3-subtabs").wait_for()
    page.wait_for_timeout(120)

    metrics = page.evaluate("""() => {
      const wrap = document.querySelector('.v3-subtabs-wrap');
      const scroller = document.querySelector('.v3-subtabs');
      const navScroll = document.querySelector('.wb-settings-nav-scroll');
      const nextBtn = wrap.querySelector('.v3-hscroll-btn.is-next');
      const prevBtn = wrap.querySelector('.v3-hscroll-btn.is-prev');
      return {
        overflowing: scroller.scrollWidth > scroller.clientWidth,
        scrollLeft: scroller.scrollLeft,
        nextVisible: !nextBtn.hidden,
        prevVisible: !prevBtn.hidden,
        navDirection: getComputedStyle(navScroll).flexDirection,
      };
    }""")
    assert metrics["overflowing"], metrics
    assert metrics["nextVisible"] is True and metrics["prevVisible"] is False, metrics
    assert metrics["navDirection"] == "column", metrics

    # Click right arrow button -> scrolls right & reveals left arrow button
    page.locator(".v3-subtabs-wrap .v3-hscroll-btn.is-next").click()
    page.wait_for_timeout(320)
    after_btn = page.evaluate("""() => {
      const wrap = document.querySelector('.v3-subtabs-wrap');
      const scroller = document.querySelector('.v3-subtabs');
      return {
        scrollLeft: scroller.scrollLeft,
        prevVisible: !wrap.querySelector('.v3-hscroll-btn.is-prev').hidden,
      };
    }""")
    assert after_btn["scrollLeft"] > 0, after_btn
    assert after_btn["prevVisible"] is True, after_btn

    # Scroll left then right using vertical mouse wheel over .v3-subtabs
    box = page.locator(".v3-subtabs").bounding_box()
    assert box is not None
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(cx, cy)
    page.mouse.wheel(0, -180)
    page.wait_for_timeout(120)
    after_wheel_left = page.evaluate("document.querySelector('.v3-subtabs').scrollLeft")
    assert after_wheel_left < after_btn["scrollLeft"], (after_btn, after_wheel_left)

    page.mouse.wheel(0, 400)
    page.wait_for_timeout(120)
    after_wheel_right = page.evaluate("document.querySelector('.v3-subtabs').scrollLeft")
    assert after_wheel_right > after_wheel_left, (after_wheel_left, after_wheel_right)

    # Verify mouse drag-to-scroll also slides the strip without triggering unintended tab click
    page.mouse.move(cx, cy)
    page.mouse.down()
    page.mouse.move(cx + 120, cy, steps=6)
    page.mouse.up()
    page.wait_for_timeout(120)
    after_drag = page.evaluate("document.querySelector('.v3-subtabs').scrollLeft")
    assert after_drag < after_wheel_right, (after_wheel_right, after_drag)

    # Scroll back right via wheel and click rightmost tab (共享记忆)
    page.mouse.move(cx, cy)
    page.mouse.wheel(0, 600)
    page.wait_for_timeout(120)
    page.get_by_role("tab", name="共享记忆", exact=True).click()
    page.locator(".wb-memories-page").wait_for()

    # 2. Switch to 对话与重试 & verify auto-retry toggle dynamically mutes dependent rows & save clears dirty
    page.get_by_role("tab", name="对话与重试", exact=True).click()
    toggle = page.locator('#settings-content input[name="auto_retry_enabled"]')
    toggle.wait_for()
    was_checked = toggle.is_checked()
    if was_checked:
        toggle.click()
    assert page.locator('#settings-content input[name="auto_retry_keywords"]').evaluate(
        "n => n.closest('.v3-row').classList.contains('is-muted')"
    )
    toggle.click()
    assert not page.locator('#settings-content input[name="auto_retry_keywords"]').evaluate(
        "n => n.closest('.v3-row').classList.contains('is-muted')"
    )
    if not was_checked:
        toggle.click()
    page.get_by_role("button", name="保存设置", exact=True).click()
    page.locator("#settings-content .wb-success").wait_for()

    # 3. Mobile viewport (390x760): category bar turns horizontal with arrows & quick search stays usable
    page.set_viewport_size({"width": 390, "height": 760})
    page.wait_for_timeout(150)
    mobile_metrics = page.evaluate("""() => {
      const navScroll = document.querySelector('.wb-settings-nav-scroll');
      const nav = document.querySelector('.wb-settings-nav');
      const search = document.querySelector('.wb-nav-filter-input');
      return {
        navDirection: getComputedStyle(nav).flexDirection,
        navOverflowing: nav.scrollWidth > nav.clientWidth,
        searchVisible: search.getBoundingClientRect().height > 0,
        nextVisible: !navScroll.querySelector('.v3-hscroll-btn.is-next').hidden,
      };
    }""")
    assert mobile_metrics["navDirection"] == "row", mobile_metrics
    assert mobile_metrics["navOverflowing"] is True, mobile_metrics
    assert mobile_metrics["searchVisible"] is True, mobile_metrics
    assert mobile_metrics["nextVisible"] is True, mobile_metrics

    # Use quick search on mobile to jump to 提示词管理 & verify sub-tab scrolls into view
    page.locator(".wb-nav-filter-input").fill("提示词")
    page.locator(".wb-nav-hit").first.click()
    page.locator(".v3-prompt-layout").wait_for()
    page.wait_for_timeout(120)
    active_visible = page.evaluate("""() => {
      const scroller = document.querySelector('.v3-subtabs');
      const active = scroller.querySelector('.v3-subtab.active');
      const s = scroller.getBoundingClientRect(), a = active.getBoundingClientRect();
      return a.left >= s.left - 2 && a.right <= s.right + 2;
    }""")
    assert active_visible is True

    assert not errors, errors
    page.close()


def test_browser_backup_tabs_render_instantly_without_blocking_on_estimate(browser_context, workspace_url):
    """Backup config must render immediately even while data/estimate is slow; restore must not call estimate."""
    base = workspace_url["url"]
    page = browser_context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    seen_requests = []
    held_estimates = []

    def track_estimate(route):
        seen_requests.append(route.request.url)
        held_estimates.append(route)

    def track_backups(route):
        seen_requests.append(route.request.url)
        route.continue_()

    page.route("**/api/workbench/data/estimate**", track_estimate)
    page.route("**/api/workbench/data/backups**", track_backups)

    # 1. Open 备份配置 while data/estimate is deliberately held -> UI must render immediately!
    page.goto(base + "/#/settings?category=system&tab=backup")
    page.locator(".wb-backup-config-card").wait_for(timeout=3000)
    assert page.locator('[data-export-category]').count() == 7
    assert "正在统计" in page.locator(".wb-backup-total").inner_text()
    # Config tab must NOT call data/backups at all, and only fires 1 background estimate
    assert len(held_estimates) == 1, seen_requests
    assert not any("/data/backups" in u for u in seen_requests), seen_requests

    # Release the held estimate -> sizes & format estimates hydrate seamlessly in place
    held_estimates.pop().continue_()
    page.wait_for_function("() => !document.querySelector('.wb-backup-total')?.textContent?.includes('正在统计')")
    assert "个文件" in page.locator(".wb-backup-total").inner_text()
    assert not any("正在估算" in t for t in page.locator(".wb-backup-format-estimate").all_inner_texts())

    # 2. Switch to 压缩包与恢复 -> must load data/backups immediately and NEVER call data/estimate
    seen_requests.clear()
    page.get_by_role("tab", name="压缩包与恢复", exact=True).click()
    page.locator(".wb-backup-split").wait_for(timeout=3000)
    assert any("/data/backups" in u for u in seen_requests), seen_requests
    assert not any("/data/estimate" in u for u in seen_requests), seen_requests

    assert not errors, errors
    page.close()
