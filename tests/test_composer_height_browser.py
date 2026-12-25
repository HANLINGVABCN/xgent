"""Editor height is explicitly resizable without changing drafts or send behavior."""
import pytest
from tests.test_full_output_web import full_output_server  # noqa: F401
from tests.test_web_presentation import browser_session


@pytest.mark.parametrize('width',[390,1440])
def test_input_height_survives_typing_clearing_reload_and_small_viewport(full_output_server,width):
    server=full_output_server[0]
    playwright=pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as p:
        browser,context,base=browser_session(server,p);page=context.new_page();page.set_viewport_size({'width':width,'height':900})
        page.goto(base+'/#/chat?conversation=global_memory');page.wait_for_function('!document.getElementById("btn-send").disabled')
        input=page.get_by_role('textbox',name='消息',exact=True);handle=page.get_by_role('separator',name='调整输入框高度',exact=True)
        original=input.bounding_box()['height'];box=handle.bounding_box();x=box['x']+box['width']/2;y=box['y']+box['height']/2
        composer=page.locator('.composer-card').bounding_box()
        assert box['y']<composer['y']<box['y']+box['height']
        assert box['width']>composer['width']*.7 and box['x']>composer['x'] and box['x']+box['width']<composer['x']+composer['width']
        assert handle.locator('svg').count()==0 and page.locator('.composer-resize-grip').count()==0
        assert page.locator('.composer-row').evaluate('node=>{const css=getComputedStyle(node);return css.backgroundColor==="rgba(0, 0, 0, 0)"&&css.borderTopWidth==="0px";}')
        if width==390:
            client=context.new_cdp_session(page);client.send('Input.dispatchTouchEvent',{'type':'touchStart','touchPoints':[{'x':x,'y':y}]})
            client.send('Input.dispatchTouchEvent',{'type':'touchMove','touchPoints':[{'x':x,'y':y-100}]})
            client.send('Input.dispatchTouchEvent',{'type':'touchEnd','touchPoints':[]});client.detach()
        else:page.mouse.move(x,y);page.mouse.down();page.mouse.move(x,y-100,steps=8);page.mouse.up()
        height=input.bounding_box()['height'];assert abs(height-original-100)<2
        moved=handle.bounding_box();moved_card=page.locator('.composer-card').bounding_box()
        assert moved['y']<moved_card['y']<moved['y']+moved['height']
        assert page.evaluate('Number(localStorage.getItem("xgent-composer-height"))')==height
        # Long text grows ABOVE the manual floor up to autoMax (never shrinks below manual floor).
        input.fill('\n'.join('长输入内容 '+str(i) for i in range(80)))
        grown=input.bounding_box()['height']
        assert grown>height and grown<=322
        assert input.evaluate('el => getComputedStyle(el).overflowY')=='auto'
        # Returning to short text restores the exact manual height floor without shrinking lower.
        input.fill('保留我的草稿');assert input.bounding_box()['height']==height
        assert input.evaluate('el => getComputedStyle(el).overflowY')=='hidden'
        page.reload();page.wait_for_function('!document.getElementById("btn-send").disabled')
        assert input.bounding_box()['height']==height and input.input_value()=='保留我的草稿'
        # Clearing (as after sending a message) returns to the manual height floor.
        input.fill('');assert input.bounding_box()['height']==height
        handle.focus();page.keyboard.press('ArrowUp');assert input.bounding_box()['height']>height
        stored=page.evaluate('Number(localStorage.getItem("xgent-composer-height"))')
        page.set_viewport_size({'width':width,'height':340})
        page.wait_for_function('document.querySelector("#input").getBoundingClientRect().height<=innerHeight*.45+1')
        assert page.locator('#log').bounding_box()['height']>50
        page.set_viewport_size({'width':width,'height':900})
        page.wait_for_function('height=>Math.abs(document.querySelector("#input").getBoundingClientRect().height-height)<2',arg=stored)
        handle.focus();page.keyboard.press('Home')
        assert abs(input.bounding_box()['height']-original)<2
        assert page.evaluate('localStorage.getItem("xgent-composer-height")') is None
        assert page.get_by_role('button',name='发送',exact=True).is_visible()
        handle.focus();page.keyboard.press('ArrowDown');page.keyboard.press('ArrowDown');page.keyboard.press('ArrowDown')
        assert input.bounding_box()['height']==28
        input.fill('压扁后仍能输入');assert input.bounding_box()['height']==28
        # Even from compact 28px floor, multi-line text grows automatically and shrinks back to 28px when cleared.
        input.fill('\n'.join('多行自动展开 '+str(i) for i in range(12)))
        assert input.bounding_box()['height']>120
        input.fill('压扁后仍能输入');assert input.bounding_box()['height']==28
        page.reload();page.wait_for_function('!document.getElementById("btn-send").disabled')
        assert input.bounding_box()['height']==28 and input.input_value()=='压扁后仍能输入'
        card=page.locator('.composer-card').bounding_box();row=page.locator('.composer-row').bounding_box()
        assert row['height']<=34
        send_box=page.locator('#btn-send').bounding_box();attach_box=page.locator('#btn-attach').bounding_box()
        assert abs(send_box['width']-attach_box['width'])<1 and abs(send_box['height']-attach_box['height'])<1
        assert abs(page.locator('#btn-send svg').bounding_box()['width']-page.locator('#btn-attach svg').bounding_box()['width'])<1
        for id in ('btn-composer-menu','btn-attach','btn-server-upload','btn-send'):
            button=page.locator('#'+id);box=button.bounding_box()
            assert card['y']+card['height']-box['y']-box['height']<=5.5
            assert button.locator('svg').bounding_box()['width']<=15
        assert page.locator('.composer-footnote').count()==0
        final_handle=handle.bounding_box()
        assert final_handle['y']<card['y']<final_handle['y']+final_handle['height']
        assert page.locator('#composer-model').evaluate('node=>{const css=getComputedStyle(node);return css.backgroundColor==="rgba(0, 0, 0, 0)"&&css.borderTopWidth==="0px";}')
        tool=page.locator('#btn-attach svg').bounding_box()
        thinking=page.locator('#composer-thinking .composer-choice-label').bounding_box()
        assert abs(tool['y']+tool['height']/2-thinking['y']-thinking['height']/2)<1.5
        browser.close()


def test_input_auto_grows_with_content_caps_at_comfortable_max_and_shrinks_back(full_output_server):
    server = full_output_server[0]
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as p:
        browser, context, base = browser_session(server, p)
        page = context.new_page()
        page.set_viewport_size({'width': 1280, 'height': 900})
        page.goto(base + '/#/chat?conversation=global_memory')
        page.wait_for_function('!document.getElementById("btn-send").disabled')
        inp = page.locator('#input')
        single_h = inp.bounding_box()['height']
        assert 36 <= single_h <= 48

        # Multi-line text grows automatically above single-line height without showing a scrollbar.
        inp.fill('\n'.join(f'第 {i} 行内容' for i in range(1, 7)))
        mid_h = inp.bounding_box()['height']
        assert mid_h > single_h + 40
        assert inp.evaluate('el => getComputedStyle(el).overflowY') == 'hidden'

        # Very long text caps at the comfortable max (~320px on 900px viewport) and enables scroll.
        inp.fill('\n'.join(f'超长多行内容 {i}' for i in range(1, 35)))
        max_h = inp.bounding_box()['height']
        assert mid_h < max_h <= 322
        assert inp.evaluate('el => getComputedStyle(el).overflowY') == 'auto'

        # Reload preserves draft AND immediately restores expanded height.
        page.reload()
        page.wait_for_function('!document.getElementById("btn-send").disabled')
        assert abs(inp.bounding_box()['height'] - max_h) <= 2

        # Clearing text shrinks smoothly back to single-line height.
        inp.fill('')
        shrunk_h = inp.bounding_box()['height']
        assert abs(shrunk_h - single_h) <= 2
        assert inp.evaluate('el => getComputedStyle(el).overflowY') == 'hidden'

        # Double-clicking the resize bar after setting a manual height restores default auto height.
        handle = page.locator('#composer-resize')
        box = handle.bounding_box()
        x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
        page.mouse.move(x, y); page.mouse.down(); page.mouse.move(x, y - 90, steps=6); page.mouse.up()
        manual_h = inp.bounding_box()['height']
        assert abs(manual_h - single_h - 90) < 3
        # Sending a long message returns height to the saved manual floor (not lower).
        inp.fill('\n'.join(f'发送前自动长高 {i}' for i in range(1, 30)))
        assert inp.bounding_box()['height'] > manual_h + 40
        page.locator('#btn-send').click()
        page.wait_for_function('document.getElementById("input").value === ""')
        assert abs(inp.bounding_box()['height'] - manual_h) <= 2
        # Double-clicking restores default auto height and clears localStorage.
        box2 = handle.bounding_box()
        page.mouse.dblclick(box2['x'] + box2['width'] / 2, box2['y'] + box2['height'] / 2)
        assert abs(inp.bounding_box()['height'] - single_h) <= 2
        assert page.evaluate('localStorage.getItem("xgent-composer-height")') is None
        browser.close()
