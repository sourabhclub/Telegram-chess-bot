"""Optional Chromium smoke test. Intercept API and socket traffic before opening the app."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
BASE = 'http://127.0.0.1:8899/'


def local_asset(route):
    url = route.request.url
    if url.startswith(BASE):
        path = (ROOT / url[len(BASE):].split('?')[0]).resolve()
        if path.is_relative_to(ROOT) and path.is_file():
            return route.fulfill(path=str(path))
    route.abort()


with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH'))
    page = browser.new_page(viewport={'width':320, 'height':640})
    page.route('**/*', local_asset)
    page.route_web_socket('**/*', lambda socket: None)
    errors = []
    page.on('pageerror', lambda error: errors.append(error))
    page.goto(BASE+'index.html')
    page.evaluate('openBotSetup()')
    assert page.evaluate("$('botPage').scrollWidth <= 320")
    assert page.evaluate("""async () => {
        const native=window.Worker;
        window.Worker=class {constructor(){throw Error('simulated startup failure')}};
        try{await ensureBotEngine();return false}catch(_){}finally{window.Worker=native}
        const result=await botEngineSearch(new Chess().fen(),4,null,250);
        return !!new Chess().move({from:result.bestmove.slice(0,2),to:result.bestmove.slice(2,4)});
    }""")
    assert page.evaluate("""() => {
        const bare=new Chess('7k/8/8/8/8/8/4R3/K7 w - - 0 1');
        return botFlagResult(bare,'w').type==='draw' && botFlagResult(bare,'b').type==='timeout';
    }""")
    page.evaluate("""() => {
        $('arenaKeepBot').click();
        botChess=new Chess();
        botHistory=['f3','e5','g4','Qh4#'].map(san=>botChess.move(san));
        botFinished={type:'checkmate'};
        arenaSaveBot();renderBotLibrary();
        $('arenaBotLibrary').querySelector('button').click();
    }""")
    for _ in range(150):
        if page.evaluate('v78ReviewReady()'):
            break
        page.wait_for_timeout(400)
    assert page.evaluate('v78ReviewReady() && analysisRecords.length===4'), page.evaluate("$('analysisStatus').textContent")
    page.evaluate('v78OpenCoach()')
    for width in (320,390,768):
        page.set_viewport_size({'width':width,'height':720})
        assert page.evaluate("""v78CoachVisible() && $('v78CoachPage').scrollWidth <= $('v78CoachPage').clientWidth
                                && $('v78CoachBoard').offsetWidth>0""")
    page.evaluate('v78CoachJump(2)')
    page.keyboard.press('ArrowLeft')
    assert page.evaluate('v78Coach.index===1')
    page.keyboard.press('Escape')
    assert page.evaluate('!v78CoachVisible()')
    assert not errors, errors
    browser.close()
    print('PASS worker retry, legal move, flag results, saved PGN review, Coach layout and navigation')
