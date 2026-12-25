import re
import zipfile

from tests.test_conversation_browser import conversation_page, create, current, row  # noqa: F401
from tests.test_workbench_browser import browser_context, workspace_url, ready  # noqa: F401


def organize(context, base, action, **data):
    state = context.request.get(base + '/api/workbench/conversations').json()
    response = context.request.post(base + '/api/workbench/' + action, data={**data, 'revision': state['revision']})
    assert response.ok, response.text()
    return response.json()


def test_default_group_all_pins_hover_move_and_no_reset(conversation_page, browser_context, workspace_url, tmp_path):
    page = conversation_page
    base = workspace_url['url']
    projects_tab = page.locator('#conversation-view-projects')
    time_tab = page.locator('#conversation-view-time')
    assert projects_tab.get_attribute('aria-selected') == 'true'
    assert time_tab.get_attribute('aria-selected') == 'false'
    missing_dir = str(tmp_path / 'deleted_proj_dir')
    existing_dir = tmp_path / 'existing_proj_dir'
    existing_dir.mkdir()
    favorite = organize(browser_context, base, 'conversation-groups/create', name='收藏', work_dir=str(existing_dir))['group_id']
    project = organize(browser_context, base, 'conversation-groups/create', name='项目', work_dir=missing_dir)['group_id']
    a = create(browser_context, base, '默认置顶')
    b = create(browser_context, base, '收藏置顶')
    c = create(browser_context, base, '收藏普通对话')
    recent = create(browser_context, base, '普通最近对话')
    organize(browser_context, base, 'conversations/move', id=b, group_id=favorite)
    organize(browser_context, base, 'conversations/move', id=c, group_id=favorite)
    organize(browser_context, base, 'conversations/pin', id=a, group_id='ungrouped')
    organize(browser_context, base, 'conversations/pin', id=b, group_id=favorite)
    page.evaluate('window.XGentConversations.refresh()')
    row(page, a).wait_for()
    row(page, b).wait_for()
    row(page, c).wait_for()
    row(page, recent).wait_for()
    assert page.locator('.conv-section-head').is_hidden()
    # Project view: 置顶 → 项目 (with folders + missing-dir warning) → 无项目对话
    pinned_head = page.locator('.conv-date-group[data-group-key="pinned"]')
    assert pinned_head.inner_text() == '置顶'
    assert row(page, a).locator('.conv-pin-badge').is_visible()
    assert row(page, b).locator('.conv-pin-badge').is_visible()
    assert row(page, b).locator('.conv-project-pill').inner_text() == '收藏'
    assert row(page, recent).locator('.conv-pin-badge').is_hidden()
    fav_folder = page.locator(f'.conv-project-folder[data-project-id="{favorite}"]')
    proj_folder = page.locator(f'.conv-project-folder[data-project-id="{project}"]')
    assert fav_folder.is_visible() and fav_folder.locator('.conv-project-warn').count() == 0
    assert proj_folder.is_visible() and proj_folder.locator('.conv-project-warn').is_visible()
    assert fav_folder.locator(f'.conv-row[data-conversation-id="{c}"]').is_visible()
    # Collapse & expand project folder and pinned section.
    fav_folder.locator('.conv-project-toggle').click()
    assert fav_folder.locator('.conv-project-toggle').get_attribute('aria-expanded') == 'false'
    assert row(page, c).is_hidden()
    fav_folder.locator('.conv-project-toggle').click()
    assert row(page, c).is_visible()
    # Switch to "按时间" view: flat pinned + date buckets with project pills; persists across reload.
    time_tab.click()
    assert time_tab.get_attribute('aria-selected') == 'true'
    order = page.locator('.conv-row').evaluate_all('(nodes)=>nodes.map(node=>node.dataset.conversationId)')
    assert set(order[:2]) == {a, b} and order.index(recent) > 1
    assert row(page, c).locator('.conv-project-pill').inner_text() == '收藏'
    pinned_head = page.locator('.conv-date-group[data-group-key="pinned"]')
    pinned_head.click()
    assert pinned_head.get_attribute('aria-expanded') == 'false'
    assert pinned_head.locator('.conv-group-count').inner_text() == '2'
    assert row(page, a).is_hidden() and row(page, b).is_hidden()
    assert row(page, recent).is_visible()
    today_head = page.locator('.conv-date-group[data-group-key="今天"]')
    assert today_head.is_visible() and today_head.get_attribute('aria-expanded') == 'true'
    today_head.click()
    assert today_head.get_attribute('aria-expanded') == 'false'
    assert row(page, recent).is_hidden()
    page.reload()
    page.wait_for_function('window.XGentConversations.current!=null')
    assert page.locator('#conversation-view-time').get_attribute('aria-selected') == 'true'
    pinned_head = page.locator('.conv-date-group[data-group-key="pinned"]')
    today_head = page.locator('.conv-date-group[data-group-key="今天"]')
    pinned_head.wait_for()
    assert pinned_head.get_attribute('aria-expanded') == 'false'
    assert today_head.get_attribute('aria-expanded') == 'false'
    assert row(page, b).is_hidden() and row(page, recent).is_hidden()
    pinned_head.click()
    today_head.click()
    assert row(page, b).is_visible() and row(page, recent).is_visible()
    # Select project chat and check header project badge.
    row(page, c).locator('.conv-open').click()
    page.wait_for_function('(id)=>window.XGentConversations.current===id', arg=c)
    assert page.locator('#conversation-project-badge').is_visible()
    assert '收藏' in page.locator('#conversation-project-badge').inner_text()
    # Context menu: 置顶对话 & 移动到项目 submenu (hover + keyboard).
    row(page, b).locator('.conv-more').click()
    assert page.get_by_role('menuitem', name='导出', exact=True).is_visible()
    assert not page.get_by_role('menuitem', name=re.compile('重置')).count()
    assert '收藏' in page.get_by_role('menuitem', name=re.compile('置顶')).get_attribute('title')
    move = page.get_by_role('menuitem', name='移动到项目', exact=True)
    move.hover()
    submenu = page.get_by_role('menu', name='移动到项目', exact=True)
    submenu.wait_for()
    assert submenu.get_by_role('menuitem', name='项目', exact=True).is_visible()
    assert submenu.get_by_role('menuitem', name='✓ 收藏', exact=True).is_disabled()
    assert not submenu.get_by_role('menuitem', name='全部对话', exact=True).count()
    assert submenu.bounding_box()['x'] >= move.bounding_box()['x'] + move.bounding_box()['width']
    page.screenshot(path=str(tmp_path / 'sidebar-desktop.png'))
    move.focus()
    page.keyboard.press('ArrowRight')
    assert submenu.get_by_role('menuitem', name='无项目对话', exact=True).evaluate('(element)=>document.activeElement===element')
    page.keyboard.press('ArrowDown')
    assert submenu.get_by_role('menuitem', name='项目', exact=True).evaluate('(element)=>document.activeElement===element')
    page.keyboard.press('ArrowLeft')
    assert submenu.is_hidden() and move.evaluate('(element)=>document.activeElement===element')
    page.keyboard.press('ArrowRight')
    page.keyboard.press('Escape')
    assert submenu.is_hidden() and page.locator('#conversation-item-menu').is_visible()
    page.keyboard.press('ArrowRight')
    submenu.get_by_role('menuitem', name='项目', exact=True).click()
    page.locator('#conversation-item-menu').wait_for(state='hidden')
    updated = browser_context.request.get(base + '/api/workbench/conversations').json()
    target = next(item for item in updated['items'] if item['id'] == b)
    assert target['group_id'] == project and not target['pinned']
    # Switch back to projects view and verify b is now inside "项目" folder.
    page.locator('#conversation-view-projects').click()
    assert page.locator(f'.conv-project-folder[data-project-id="{project}"] .conv-row[data-conversation-id="{b}"]').is_visible()
    # Edit/delete project via custom modal (no native confirm()).
    page.locator(f'[data-project-edit="{project}"]').click()
    dialog = page.locator('dialog.conv-project-dialog')
    dialog.wait_for()
    assert '不存在' in dialog.inner_text()
    dialog.get_by_role('button', name='删除项目', exact=True).click()
    dialog.get_by_role('button', name='确认删除项目', exact=True).click()
    dialog.wait_for(state='hidden')
    assert page.locator(f'.conv-project-folder[data-project-id="{project}"]').count() == 0
    assert row(page, b).is_visible()


def test_sidebar_export_downloads_inactive_conversation_without_chat_messages(conversation_page, browser_context, workspace_url, tmp_path):
    page = conversation_page
    base = workspace_url['url']
    target = 'global_memory'
    active = create(browser_context, base, '当前打开的其他对话')
    page.evaluate('window.XGentConversations.refresh()')
    page.wait_for_function('(id)=>window.XGentConversations.current===id', arg=active)
    page.wait_for_function('document.getElementById("btn-send").disabled===false')
    before = page.locator('#log').inner_text()
    row(page, target).locator('.conv-more').click()
    page.get_by_role('menuitem', name='导出', exact=True).hover()
    with page.expect_download() as capture:
        page.get_by_role('menuitem', name=re.compile(r'导出为完整记忆包')).click()
    downloaded = capture.value
    assert downloaded.suggested_filename == '系统记忆.zip'
    path = tmp_path / 'export.zip'
    downloaded.save_as(path)
    with zipfile.ZipFile(path) as archive:
        text = '\n'.join(archive.read(name).decode('utf-8') for name in archive.namelist())
        assert '历史记录 100' in text
    assert current(page) == active
    assert page.locator('#log').inner_text() == before
    assert '正在导出' not in page.locator('#log').inner_text()


def test_mobile_move_opens_by_tap_and_stays_inside_viewport(browser_context, workspace_url, tmp_path):
    base = workspace_url['url']
    group = organize(browser_context, base, 'conversation-groups/create', name='手机目标项目')['group_id']
    target = create(browser_context, base, '手机移动测试')
    context = browser_context.browser.new_context(viewport={'width': 390, 'height': 844}, has_touch=True, is_mobile=True)
    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base) else route.abort())
    assert context.request.post(base + '/api/login', data={'password': workspace_url['password']}).ok
    try:
        page = context.new_page(); ready(page, base)
        page.locator('#conversation-mobile-toggle').tap()
        row(page, target).locator('.conv-more').tap()
        page.get_by_role('menuitem', name='移动到项目', exact=True).tap()
        submenu = page.get_by_role('menu', name='移动到项目', exact=True)
        submenu.wait_for()
        assert submenu.bounding_box()['x'] >= 0
        assert submenu.bounding_box()['x'] + submenu.bounding_box()['width'] <= 391
        page.screenshot(path=str(tmp_path / 'sidebar-mobile.png'))
        submenu.get_by_role('menuitem', name='手机目标项目', exact=True).tap()
        page.locator('#conversation-item-menu').wait_for(state='hidden')
        page.locator(f'.conv-project-folder[data-project-id="{group}"] .conv-row[data-conversation-id="{target}"]').wait_for()
        assert current(page) == target
    finally:
        context.close()


def test_folder_picker_project_dialog_and_minimal_empty_state(conversation_page, browser_context, workspace_url, tmp_path):
    page = conversation_page
    base = workspace_url['url']
    # Open new conversation and verify minimal empty state without legacy chips or clipping on short viewport.
    page.set_viewport_size({'width': 390, 'height': 420})
    page.locator('#conversation-mobile-toggle').click()
    page.locator('#conversation-new').click()
    empty = page.locator('#empty-state')
    empty.wait_for()
    assert empty.locator('.empty-logo').is_visible()
    assert empty.locator('.empty-name').is_visible()
    assert empty.locator('.chip').count() == 0
    anchor_box = empty.locator('.empty-anchor').bounding_box()
    header_box = page.locator('#header').bounding_box()
    assert anchor_box['y'] >= header_box['y'] + header_box['height'] - 1

    # Open New Project dialog: folder browse button gets initial focus (not display name), pick folder & auto-derive name.
    page.set_viewport_size({'width': 1280, 'height': 800})
    page.locator('#conversation-group-new').click()
    dialog = page.locator('dialog.conv-project-dialog')
    dialog.wait_for()
    browse_btn = dialog.get_by_role('button', name='浏览服务器文件夹', exact=True)
    assert browse_btn.evaluate('(el)=>document.activeElement===el')
    browse_btn.click()
    dialog.locator('.proj-picker-list').wait_for()
    # Create a new folder inside the currently browsed directory via inline bar (no browser prompt).
    dialog.get_by_role('button', name='新建文件夹', exact=True).click()
    folder_name = 'picker-demo-proj'
    dialog.get_by_label('新文件夹名称', exact=True).fill(folder_name)
    dialog.locator('.proj-mkdir-bar').get_by_role('button', name='创建', exact=True).click()
    select_btn = dialog.locator('.proj-picker-foot .conv-save')
    select_btn.filter(has_text=f'选择「{folder_name}」').wait_for()
    select_btn.click()
    # Returned to form with path filled and display name auto-derived from folder basename!
    assert dialog.get_by_label('显示名称', exact=True).input_value() == folder_name
    assert dialog.get_by_label('项目文件夹路径', exact=True).input_value().endswith(folder_name)
    dialog.get_by_role('button', name='创建项目', exact=True).click()
    dialog.wait_for(state='hidden')
    page.locator('.conv-project-folder .conv-project-name', has_text=folder_name).wait_for()
    # Also take a quick screenshot of the refined mobile project dialog for inspection.
    page.set_viewport_size({'width': 390, 'height': 844})
    page.locator('#conversation-mobile-toggle').click()
    page.locator('#conversation-group-new').click()
    page.locator('dialog.conv-project-dialog').wait_for()
    page.screenshot(path=str(tmp_path / 'project-dialog-mobile.png'))
    page.keyboard.press('Escape')
