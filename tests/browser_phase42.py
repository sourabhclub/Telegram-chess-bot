"""Isolated Chromium tests: network to production is blocked."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]
BASE='http://127.0.0.1:8899/'
def local_asset(route):
    url=route.request.url
    if url.startswith(BASE):
        p=(ROOT/url[len(BASE):].split('?')[0]).resolve()
        if p.is_relative_to(ROOT) and p.is_file():return route.fulfill(path=str(p))
    route.abort()
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH','/usr/bin/chromium'),args=['--no-sandbox'])
    page=browser.new_page(viewport={'width':390,'height':760})
    page.route('**/*',local_asset)
    page.route_web_socket('**/*',lambda socket:None)
    errors=[]
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.goto(BASE+'index.html')
    page.evaluate('openBotSetup()')
    page.evaluate("""() => {
        $('arenaKeepBot').click();
        botChess=new Chess();
        botHistory=['f3','e5','g4','Qh4#'].map(san=>botChess.move(san));
        botFinished={type:'checkmate'};
        arenaSaveBot();renderBotLibrary();
        $('arenaBotLibrary').querySelector('button').click();
    }""")
    page.wait_for_function("analysisRunning&&analysisPositions.length===5",timeout=30000)
    assert page.evaluate("analysisIndex===0 && $('rbAuto').hidden && $('v6AutoReview').hidden")
    page.evaluate('analysisStep(1)')
    assert page.evaluate('analysisIndex===1')
    page.wait_for_function('v78ReviewReady() && analysisRecords.length===4',timeout=90000)
    assert page.evaluate('analysisIndex===1'),page.evaluate('analysisIndex')
    page.evaluate('v6ToggleAuto()')
    page.wait_for_timeout(850)
    assert page.evaluate('analysisIndex===1 && v6ReviewTimer===null')
    page.evaluate('analysisStep(1)')
    assert page.evaluate('analysisIndex===2')
    print('PASS Stockfish scan completes while selected position stays fixed; manual navigation works',flush=True)
    page.evaluate('v78OpenCoach()')
    for width in (320,390,768,1280):
        page.set_viewport_size({'width':width,'height':760})
        assert page.evaluate("v78CoachVisible() && $('v78CoachPage').scrollWidth <= $('v78CoachPage').clientWidth && $('v78CoachBoard').offsetWidth>0"),width
    page.evaluate('v78CoachJump(2)')
    page.keyboard.press('ArrowLeft')
    assert page.evaluate('v78Coach.index===1')
    page.keyboard.press('Escape')
    assert page.evaluate('!v78CoachVisible()')
    print('PASS Coach responsive navigation at 4 widths',flush=True)
    page.goto(BASE+'index.html')
    page.evaluate("""() => {
        v9Prefs('emerald','maestro');privateInviteId='abcdefghijklmnop';challengeClosed=false;privateInviteState=null;
        const invite={invite_id:privateInviteId,status:'waiting',role:'player',can_join:true,settings_locked:false};
        privateInviteRender({...invite,can_configure:false});
        if($('privateInviteSettings').style.display!=='none')throw Error('Guest can see settings');
        privateInviteRender({...invite,is_owner:true,can_configure:true});
    }""")
    for width in (320,390,768,1280):
        page.set_viewport_size({'width':width,'height':800})
        assert page.evaluate("""() => {
          const r=s=>document.querySelector(s).getBoundingClientRect();
          const b=r('#board'),o=r('#privateInvitePanel'),c=r('#privateInvitePanel .v6-private-card');
          return $('privateInvitePanel').parentElement===$('board').parentElement
          && b.width>200 && o.x>=b.x-2&&o.y>=b.y-2&&o.right<=b.right+2&&o.bottom<=b.bottom+2
          && c.width>180&&c.height>0&&getComputedStyle(document.querySelector('#privateInvitePanel .v6-private-card')).backgroundColor==='rgba(38, 63, 58, 0.9)'
          &&$('board').querySelectorAll('img').length===32
          &&document.querySelectorAll('#privateInviteSettings input[type=range]').length===2;
        }"""),(width,page.evaluate("['board','privateInvitePanel'].map(x=>$(x).getBoundingClientRect().toJSON())"))
    print('PASS original challenge board overlay, translucent muted green, 32 pieces, sliders, at 4 widths',flush=True)
    page.evaluate("""() => {
      window.originalBoard=$('board').firstChild;
      sendChallengeAction=async(action,body)=>{
        window.sent={action,body};
        return {...privateInviteState,is_owner:true,settings_locked:true,owner_ready:true,settings:body}
      }
    }""")
    page.locator('#privateMinutes').fill('8')
    page.locator('#v6PrivateIncrement').fill('4')
    page.locator('#rateNo').click(timeout=3000)
    page.locator('#v77PrivateSeries').select_option('5')
    page.locator('[data-private-side=black]').click(timeout=3000)
    assert page.evaluate('window.sent')==dict(action='settings',body=dict(side='black',control='8+4',series=5,rated=False))
    assert page.evaluate("$('board').firstChild===originalBoard && $('privateInviteSettings').style.display==='none'")
    print('PASS selected time/increment/rated/series/color without board replacement',flush=True)
    page.evaluate("""() => {
      const n={id:'ABCDEFGHIJKLMNOP',reason:'Test case',expires:253402300799,kind:'account_ban',created:Date.now()/1000};
      arenaAccountRestriction(n);
      if(!$('arenaAccountRestriction'))throw Error('Missing account notice');
      arenaAccountRestriction(null);
      if($('arenaAccountRestriction'))throw Error('Unban did not remove banner');
      staffRights=['reverse']; const row=arenaStaffActionRow({...n,can_reverse:true,reversed:0,delivery_status:'permission_required'},()=>{});
      if(!row.textContent.includes('Permanent')||!row.textContent.includes('Bot chat permission required')||!row.textContent.includes('Unban'))throw Error(row.textContent);
    }""")
    print('PASS moderation banner, permanent label, delivery status and unban action',flush=True)
    assert not errors,errors
    browser.close()
