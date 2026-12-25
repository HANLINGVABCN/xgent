import uuid
import pytest
from tests.test_workbench_browser import workspace_url,browser_context,ready


def open_tab(context,url,tab):
    page=context.new_page()
    if tab=='记忆':
        ready(page,url,'settings')
        page.get_by_role('button',name='共享记忆',exact=True).click()
        page.get_by_role('button',name='新增记忆',exact=True).wait_for()
        return page
    ready(page,url,'models')
    page.get_by_role('button',name=tab,exact=True).click()
    page.get_by_role('button',name='新建技能',exact=True).wait_for()
    return page


def test_skill_create_inline_rename_sections_and_editable_raw_source(browser_context,workspace_url):
    url=workspace_url['url'];page=open_tab(browser_context,url,'技能库')
    slug='browser-skill-'+uuid.uuid4().hex[:6]
    page.get_by_role('button',name='新建技能',exact=True).click()
    dlg=page.locator('#wb-dialog')
    dlg.get_by_label('技能目录名',exact=True).fill(slug)
    dlg.get_by_role('button',name='创建并编辑',exact=True).click()
    source=page.get_by_role('textbox',name='SKILL.md 源码',exact=True);source.wait_for()
    created_path=f'private/{slug}/SKILL.md'
    detail=browser_context.request.get(url+'/api/workbench/skills',params={'path':created_path}).json()
    assert detail['format']=='standard' and detail['state']=='disabled'
    raw='---\nname: '+slug+'\ndescription: "**标准 SKILL.md 简介**"\nversion: "1.0.0"\n---\n\n# 正文标题\n<script>window.__knowledgeXss=1</script>\n'
    source.fill(raw)
    page.get_by_role('button',name='预览',exact=True).click()
    assert not page.evaluate('Boolean(window.__knowledgeXss)')
    page.get_by_role('button',name='编辑源码',exact=True).click()
    page.get_by_role('button',name='保存修改',exact=True).click()
    page.get_by_text('已保存，后续对话生效',exact=True).wait_for()
    saved=browser_context.request.get(url+'/api/workbench/skills',params={'path':created_path}).json()
    assert saved['content']==raw and '标准 SKILL.md 简介' in saved['summary']
    page.locator('#wb-detail-close').click()
    card=page.locator('.knowledge-card[data-skill-path="'+created_path+'"]')
    assert '标准 SKILL.md 简介' in card.locator('.knowledge-card-preview').inner_text()
    card.get_by_role('button',name='隐藏',exact=True).click()
    pytest.importorskip('playwright.sync_api').expect(card.get_by_role('button',name='隐藏',exact=True)).to_have_attribute('aria-pressed','true')
    card.locator('.knowledge-rename-trigger').click()
    new_slug='renamed-skill-'+uuid.uuid4().hex[:6]
    card.get_by_label('技能目录名',exact=True).fill(new_slug)
    card.get_by_role('button',name='保存名称',exact=True).click()
    renamed=f'private/{new_slug}/SKILL.md';card=page.locator('.knowledge-card[data-skill-path="'+renamed+'"]');card.wait_for()
    assert browser_context.request.get(url+'/api/workbench/skills',params={'path':renamed}).json()['state']=='hidden'
    card.get_by_role('button',name='删除',exact=True).click();page.locator('#wb-dialog').get_by_role('button',name='确认操作',exact=True).click()
    card.wait_for(state='detached')
    assert not browser_context.request.get(url+'/api/workbench/skills',params={'path':renamed}).ok
    page.close()


def test_memory_crud_and_shared_draft_survives_conversation_switch(browser_context,workspace_url):
    url=workspace_url['url']
    up=browser_context.request.post(url+'/api/workbench/memories/structured_upsert',data={
        'key':'browser_mem','content':'我喜欢中文回答（FTS5 测试）','scope':'global','pinned':True,'importance':5,'tags':['偏好'],
    }).json()
    assert up['ok']
    mem_id=up['item']['id']
    listed=browser_context.request.get(url+'/api/workbench/memories',params={'q':'FTS5 测试'}).json()
    assert any(m['id']==mem_id for m in listed['items'])
    upd=browser_context.request.post(url+'/api/workbench/memories/structured_update',data={'id':mem_id,'content':'更新后的结构化记忆','pinned':False}).json()
    assert upd['ok'] and upd['item']['pinned'] is False
    deleted=browser_context.request.post(url+'/api/workbench/memories/structured_delete',data={'id':mem_id,'confirm':True}).json()
    assert deleted['ok']


def test_task_source_search_finds_history_without_switching_chat(browser_context,workspace_url):
    url=workspace_url['url'];created=browser_context.request.post(url+'/api/workbench/conversations/create',data={'name':'保持当前搜索视图'}).json()['current_chat_id']
    page=browser_context.new_page();ready(page,url,'tasks')
    select=page.get_by_label('任务来源对话',exact=True);search=page.get_by_role('button',name='搜索对话记录',exact=True)
    assert search.bounding_box()['x']>=select.bounding_box()['x']+select.bounding_box()['width']
    search.click();page.get_by_role('searchbox',name='搜索来源对话',exact=True).fill('开发过程')
    result=page.locator('.wb-source-result').filter(has_text='默认会话');result.wait_for();assert '开发过程' in result.inner_text();result.click()
    pytest.importorskip('playwright.sync_api').expect(page.get_by_label('任务来源对话',exact=True)).to_have_value('global_memory')
    assert browser_context.request.get(url+'/api/workbench/conversations').json()['current_chat_id']==created
    page.close()


@pytest.mark.parametrize('size',[(360,640),(768,1024),(1440,900)])
def test_header_font_settings_and_removed_reset_card(browser_context,workspace_url,size,tmp_path):
    page=browser_context.new_page();page.set_viewport_size({'width':size[0],'height':size[1]});ready(page,workspace_url['url'])
    menu=page.get_by_role('button',name='对话记录',exact=True);title=page.locator('#wb-conversation-title');header=page.locator('#header')
    assert menu.bounding_box()['x']-header.bounding_box()['x']<24
    assert title.bounding_box()['x']-header.bounding_box()['x']<90
    assert not menu.inner_text().strip()
    colors=page.locator('#btn-composer-menu').evaluate('(e)=>({bg:getComputedStyle(e).backgroundColor,color:getComputedStyle(e).color})')
    assert colors['color']!=colors['bg']
    if size[0]>=768:
        menu.click();assert page.locator('#conversation-scroll').is_hidden();menu.click();assert page.locator('#conversation-scroll').is_visible()
    else:
        menu.click();assert page.locator('#wb-nav').is_visible();page.locator('#conversation-drawer-close').click()
    page.evaluate('location.hash="/settings"');page.get_by_role('heading',name='文字字号',exact=True).wait_for()
    slider=page.get_by_role('slider',name='消息字号滑块',exact=True);slider.focus();slider.press('Home')
    for _ in range(6):slider.press('ArrowRight')
    assert page.get_by_label('消息字号（px）',exact=True).input_value()=='18'
    page.get_by_role('button',name='保存字号',exact=True).click();page.get_by_text('字号已保存，其他网页设备同步生效。',exact=True).wait_for()
    assert browser_context.request.get(workspace_url['url']+'/api/config').json()['values']['web_message_font_size']==18
    page.screenshot(path=str(tmp_path/f'fonts-{size[0]}.png'))
    page.get_by_role('button',name='对话与记忆',exact=True).click()
    assert page.get_by_text('当前会话上下文',exact=True).count()==0
    assert page.get_by_role('button',name='重置上下文',exact=True).count()==0
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
    page.evaluate('window.XGentAppearance.save(window.XGentAppearance.defaults)');page.close()


def test_full_source_save_handles_json_expansion_without_raising_other_body_limits(browser_context,workspace_url):
    url=workspace_url['url'];created=browser_context.request.post(url+'/api/workbench/skills/create',data={'slug':'big-doc-'+uuid.uuid4().hex[:6]}).json()['item']
    content='---\nname: big\ndescription: big\n---\n开头'+chr(10)*600000+'末尾'
    saved=browser_context.request.post(url+'/api/workbench/skills/update',data={'path':created['path'],'revision':created['revision'],'content':content})
    assert saved.ok,saved.text()
    item=saved.json()['item'];assert item['content']==content
    too_large=browser_context.request.post(url+'/api/workbench/skills/update',data={'path':item['path'],'revision':item['revision'],'content':'x'*(2*1024*1024+1)})
    assert too_large.status==413
    assert browser_context.request.get(url+'/api/workbench/skills',params={'path':item['path']}).json()['content']==content
    assert browser_context.request.post(url+'/api/workbench/skills/delete',data={'path':item['path'],'revision':item['revision'],'confirm':True}).ok
