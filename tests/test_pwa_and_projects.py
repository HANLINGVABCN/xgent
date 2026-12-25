"""Tests for PWA endpoints (manifest, PNG icons, SW) and Project workspaces."""
from __future__ import annotations

import base64
import io
import json
import unittest
import urllib.request

from PIL import Image

from tests.test_external_sync import SectionsProbeMixin
from tests.test_workbench_browser import workspace_url  # noqa: F401
from xgent_app.web_pwa import (
    PWA_ICON_SPECS,
    SW_SCRIPT,
    build_manifest,
    inject_index_pwa_metadata,
    render_pwa_icon,
)


class PwaUnitTests(unittest.TestCase):
    def test_manifest_and_ssr_metadata_sync_custom_brand_name(self):
        branding = {"version": 1, "name": "neko", "mode": "preset", "preset": "4-F", "source": "", "avatar_id": "", "avatars": []}
        manifest = json.loads(build_manifest(branding, revision=7).decode("utf-8"))
        self.assertEqual("neko", manifest["name"])
        self.assertEqual("neko", manifest["short_name"])
        self.assertEqual("standalone", manifest["display"])
        self.assertEqual("/", manifest["start_url"])
        self.assertEqual("/", manifest["scope"])
        purposes = {icon["purpose"] for icon in manifest["icons"]}
        self.assertEqual({"any", "maskable"}, purposes)
        self.assertTrue(all("?v=7" in icon["src"] for icon in manifest["icons"]))

        raw_html = (
            b'<meta name="apple-mobile-web-app-title" content="XGent">'
            b'<title>XGent</title>'
            b'<link rel="manifest" href="/manifest.webmanifest">'
            b'<link rel="apple-touch-icon" sizes="180x180" href="/pwa-icon-180.png">'
        )
        injected = inject_index_pwa_metadata(raw_html, branding, revision=7).decode("utf-8")
        self.assertIn("<title>neko</title>", injected)
        self.assertIn('content="neko"', injected)
        self.assertIn('/manifest.webmanifest?v=7', injected)
        self.assertIn('/pwa-icon-180.png?v=7', injected)

    def test_preset_and_uploaded_raster_icons_produce_valid_pngs(self):
        for _path, (size, maskable) in PWA_ICON_SPECS.items():
            png = render_pwa_icon({"version": 1, "name": "XGent", "mode": "preset", "preset": "4-B"}, size, maskable=maskable, revision=1)
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            with Image.open(io.BytesIO(png)) as img:
                self.assertEqual((size, size), img.size)

        # Custom uploaded raster avatar (non-square) should center-crop cleanly.
        sample = Image.new("RGB", (120, 80), (40, 180, 220))
        buf = io.BytesIO()
        sample.save(buf, format="PNG")
        data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        branding = {"version": 1, "name": "neko", "mode": "upload", "preset": "4-B", "source": data_url, "avatar_id": "", "avatars": []}
        standard = render_pwa_icon(branding, 192, maskable=False, revision=2)
        maskable = render_pwa_icon(branding, 512, maskable=True, revision=2)
        with Image.open(io.BytesIO(standard)) as img:
            self.assertEqual((192, 192), img.size)
        with Image.open(io.BytesIO(maskable)) as img:
            self.assertEqual((512, 512), img.size)
            # Center pixel should reflect the uploaded cyan avatar; corner is safe-zone backdrop.
            center_r, center_g, center_b = img.convert("RGB").getpixel((256, 256))
            self.assertGreater(center_b, 180)
            self.assertLess(center_r, 80)

    def test_sw_script_never_intercepts_api_routes(self):
        text = SW_SCRIPT.decode("utf-8")
        self.assertIn("url.pathname.startsWith('/api/')", text)
        self.assertIn("req.mode !== 'navigate'", text)


class ProjectWorkspaceTests(SectionsProbeMixin, unittest.TestCase):
    def test_project_work_dir_workspace_fallback_missing_dir_and_system_decoupling(self):
        result = self.run_probe(
            self.SECTIONS_PREAMBLE
            + r"""
import asyncio, os, shutil
from pathlib import Path
from xgent_app.conversations import get_conversations, bind_conversation
from xgent_app.workbench import Workbench
from xgent_app.agent_dispatch import _resolve_memory_dir, _resolve_skill_dirs
from xgent_app.code_intel import run_intel

async def main():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    conv_mgr = get_conversations()
    data_root = Path(ns['DATA_PATHS'].root).resolve()
    default_ws = (data_root / 'workspace').resolve()

    # 1. Unassigned conversation runs inside <DATA_PATHS.root>/workspace, while skills/memory stay at DATA_PATHS.root.
    unassigned_scope = await conv_mgr.resolve('global_memory')
    with bind_conversation(unassigned_scope):
        unassigned_cwd = Path(ns['AgentExecutor'].current_work_dir()).resolve()
        unassigned_sys = Path(ns['AgentExecutor'].system_data_dir()).resolve()
        unassigned_prompt = ns['build_absolute_path_prompt_section']()
        unassigned_cmd = await ns['AgentExecutor'].run_command('pwd')

    # 2. Create a project with auto-created work_dir + instructions.
    proj_dir = (data_root.parent / 'external_user_project').resolve()
    state0 = await w.conversations({})
    created = await w.handle('POST', 'conversation-groups/create', {
        'revision': state0['revision'],
        'name': 'Demo Project',
        'work_dir': str(proj_dir),
        'instructions': 'Run pytest before committing.',
        'create_dir': True,
    })
    gid = created['group_id']
    proj_dir_created = proj_dir.is_dir()
    (proj_dir / 'hello.py').write_text('def greet_demo():\n    return "hi"\n', encoding='utf-8')
    group_info_before = next(g for g in created['groups'] if g['id'] == gid)

    # Create a conversation and move it into the project, plus create a child subagent under it.
    chat_id = (await db.manage_conversation('create', name='Proj Chat'))['conversation_id']
    state1 = await w.conversations({})
    await w.handle('POST', 'conversations/move', {'revision': state1['revision'], 'id': chat_id, 'group_id': gid})
    child = await db.create_child_conversation(chat_id, 'Proj Subagent')
    child_id = child['conversation_id']

    proj_scope = await conv_mgr.resolve(chat_id)
    with bind_conversation(proj_scope):
        proj_cwd = Path(ns['AgentExecutor'].current_work_dir()).resolve()
        proj_sys = Path(ns['AgentExecutor'].system_data_dir()).resolve()
        proj_prompt = ns['build_absolute_path_prompt_section']()
        proj_cmd = await ns['AgentExecutor'].run_command('printf "%s|%s|%s" "$(pwd)" "$XGENT_PROJECT_NAME" "$XGENT_PROJECT_DIR"')
        mem_dir = _resolve_memory_dir(ns['AgentExecutor']).resolve()
        skill_dirs = [p.resolve() for p, _ in _resolve_skill_dirs(ns['AgentExecutor'])]
        intel_out = run_intel(['find-def', 'greet_demo'], root_dir=ns['AgentExecutor'].current_work_dir())

    # Child subagent inherits parent's project work_dir!
    child_scope = await conv_mgr.resolve(child_id)
    with bind_conversation(child_scope):
        child_cwd = Path(ns['AgentExecutor'].current_work_dir()).resolve()

    # 3. Delete the project folder on disk -> conversation stays intact and falls back to workspace/ with prompt warning.
    shutil.rmtree(proj_dir)
    groups_after_rm = await db.get_conversation_groups()
    group_info_missing = next(g for g in groups_after_rm if g['id'] == gid)
    missing_scope = await conv_mgr.resolve(chat_id)
    with bind_conversation(missing_scope):
        missing_cwd = Path(ns['AgentExecutor'].current_work_dir()).resolve()
        missing_prompt = ns['build_absolute_path_prompt_section']()
        missing_cmd = await ns['AgentExecutor'].run_command('pwd')

    # 4. Recreate folder and delete project via API -> disk folder MUST NOT be deleted, chat moves to ungrouped.
    proj_dir.mkdir(parents=True, exist_ok=True)
    marker = proj_dir / 'keep.txt'
    marker.write_text('do not delete', encoding='utf-8')
    state2 = await w.conversations({})
    deleted = await w.handle('POST', 'conversation-groups/delete', {'revision': state2['revision'], 'group_id': gid})
    chat_after_del = next(i for i in deleted['items'] if i['id'] == chat_id)

    print(json.dumps({
        'unassigned_is_ws': unassigned_cwd == default_ws and default_ws.is_dir(),
        'unassigned_sys_is_root': unassigned_sys == data_root,
        'unassigned_cmd_in_ws': Path(unassigned_cmd['output'].strip()).resolve() == default_ws,
        'unassigned_prompt_ok': '无项目对话默认工作区' in unassigned_prompt,
        'proj_dir_created': proj_dir_created and group_info_before['work_dir_exists'] is True,
        'proj_cwd_ok': proj_cwd == proj_dir,
        'proj_sys_still_root': proj_sys == data_root,
        'proj_cmd_ok': proj_cmd['output'].strip() == f'{proj_dir}|Demo Project|{proj_dir}',
        'proj_prompt_ok': 'Demo Project' in proj_prompt and 'Run pytest before committing.' in proj_prompt,
        'skills_and_mem_decoupled': mem_dir == (data_root / 'memory').resolve() and (data_root / 'skill-public').resolve() in skill_dirs,
        'intel_analyzed_proj': 'greet_demo' in intel_out,
        'child_inherited_proj_cwd': child_cwd == proj_dir,
        'missing_flagged': group_info_missing['work_dir_exists'] is False and missing_scope.project_dir_missing is True,
        'missing_fallback_to_ws': missing_cwd == default_ws and Path(missing_cmd['output'].strip()).resolve() == default_ws,
        'missing_prompt_warns': '不存在或已被删除' in missing_prompt and '自动降级' in missing_prompt,
        'delete_project_preserves_disk_and_chat': marker.is_file() and chat_after_del['group_id'] == 'ungrouped',
    }))
    await db.close()

asyncio.run(main())
"""
        )
        self.assertTrue(all(result.values()), result)

    def test_server_dir_browser_mkdir_and_default_folder_name(self):
        result = self.run_probe(
            self.SECTIONS_PREAMBLE
            + r"""
import asyncio
from pathlib import Path
from xgent_app.workbench import Workbench, WorkbenchError

async def main():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    data_root = Path(ns['DATA_PATHS'].root).resolve()
    browse_root = data_root.parent / 'fs_picker_root'
    browse_root.mkdir(parents=True, exist_ok=True)
    git_proj = browse_root / 'cool-repo'
    (git_proj / '.git').mkdir(parents=True, exist_ok=True)
    (browse_root / '.secret-dir').mkdir(exist_ok=True)

    listed = await w.handle('GET', 'fs/dirs', {'path': str(browse_root)})
    listed_hidden = await w.handle('GET', 'fs/dirs', {'path': str(browse_root), 'show_hidden': '1'})
    mk = await w.handle('POST', 'fs/mkdir', {'parent': str(browse_root), 'name': 'brand-new-app'})
    bad_name_rejected = False
    try:
        await w.handle('POST', 'fs/mkdir', {'parent': str(browse_root), 'name': '../escape'})
    except WorkbenchError as exc:
        bad_name_rejected = exc.status == 400

    # Create project omitting name -> backend derives folder basename automatically.
    st = await w.conversations({})
    created = await w.handle('POST', 'conversation-groups/create', {
        'revision': st['revision'],
        'name': '',
        'work_dir': mk['path'],
    })
    proj = next(g for g in created['groups'] if g['id'] == created['group_id'])

    names_default = [d['name'] for d in listed['dirs']]
    names_hidden = [d['name'] for d in listed_hidden['dirs']]
    git_entry = next(d for d in listed['dirs'] if d['name'] == 'cool-repo')
    print(json.dumps({
        'hides_dotfiles_by_default': 'cool-repo' in names_default and '.secret-dir' not in names_default,
        'shows_dotfiles_when_enabled': '.secret-dir' in names_hidden,
        'detects_git_repo': git_entry['is_git'] is True,
        'has_shortcuts_and_crumbs': len(listed['shortcuts']) >= 2 and len(listed['breadcrumbs']) >= 2,
        'mkdir_created': Path(mk['path']).is_dir() and mk['name'] == 'brand-new-app',
        'bad_name_rejected': bad_name_rejected,
        'derived_name_matches_folder': proj['name'] == 'brand-new-app' and proj['work_dir'] == mk['path'],
    }))
    await db.close()

asyncio.run(main())
"""
        )
        self.assertTrue(all(result.values()), result)


def test_pwa_http_endpoints_serve_public_manifest_sw_and_icons(workspace_url):
    base = workspace_url["url"]
    with urllib.request.urlopen(base + "/manifest.webmanifest", timeout=10) as resp:
        assert resp.status == 200
        assert "application/manifest+json" in resp.headers.get("Content-Type", "")
        manifest = json.loads(resp.read().decode("utf-8"))
        assert manifest["display"] == "standalone"
        assert manifest["start_url"] == "/"
        assert len(manifest["icons"]) >= 3

    with urllib.request.urlopen(base + "/sw.js", timeout=10) as resp:
        assert resp.status == 200
        assert "javascript" in resp.headers.get("Content-Type", "")
        assert resp.headers.get("Service-Worker-Allowed") == "/"
        assert "startsWith('/api/')" in resp.read().decode("utf-8")

    for path, (expected_size, _) in PWA_ICON_SPECS.items():
        with urllib.request.urlopen(base + path, timeout=10) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "image/png"
            etag = resp.headers.get("ETag")
            assert etag
            body = resp.read()
            with Image.open(io.BytesIO(body)) as img:
                assert img.size == (expected_size, expected_size)

    with urllib.request.urlopen(base + "/", timeout=10) as resp:
        assert resp.status == 200
        page_html = resp.read().decode("utf-8")
        assert 'rel="manifest"' in page_html
        assert 'rel="apple-touch-icon"' in page_html
        assert 'name="apple-mobile-web-app-capable" content="yes"' in page_html
