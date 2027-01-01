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
    assert page.evaluate("""() => {
      const item={pgn:analysisContext.pgn,shared:true,white_name:'A',black_name:'B',
          report:{exists:true,progress:100,revision:1,total:4,records:analysisRecords.map(arenaReviewRow)}};
      showHistoryGame(item);
      if(!startSavedGameAnalysis(item)||analysisRecords.length!==4||!proCache?.shared)return false;
      analysisGoStart();v6ToggleAuto();const started=v6ReviewTimer!==null;
      v6ToggleAuto();return started&&v6ReviewTimer===null;
    }"""), page.evaluate("$('analysisStatus').textContent")
    assert not errors, errors
    page.goto(BASE+'index.html')
    page.evaluate("""() => {
      v9Prefs('emerald','maestro');privateInviteId='abcdefghijklmnop';challengeClosed=false;privateInviteState=null;
      const invite={invite_id:privateInviteId,status:'waiting',role:'player',can_join:true,settings_locked:false};
      privateInviteRender({...invite,can_configure:false});
      if($('privateInviteSettings').style.display!=='none')throw Error('Guest can see settings');
      privateInviteRender({...invite,is_owner:true,can_configure:true});
    }""")
    for width in (320,390,768):
        page.set_viewport_size({'width':width,'height':720})
        assert page.evaluate("""() => {
          const rect=s=>document.querySelector(s).getBoundingClientRect();
          const b=rect('#v804WaitingBoard'),o=rect('.v804-preview-board .v6-private-card');
          return getComputedStyle(document.querySelector('#v804WaitingBoard .dark')).backgroundColor==='rgb(37, 75, 60)'
            && b.width>250&&o.width>200&&o.x>=b.x&&o.y>=b.y&&o.right<=b.right&&o.bottom<=b.bottom
            &&rect('#v804PreviewOpponent').bottom<=b.top&&rect('#v804PreviewMe').top>=b.bottom
            &&rect('.v804-preview-controls').top>=b.bottom
            &&document.querySelectorAll('#v804WaitingBoard img').length===32
            &&document.querySelectorAll('#privateInviteSettings input[type=range]').length===2;
        }"""), width
    page.evaluate("""() => {
      window.preview=$('v804WaitingBoard').firstChild;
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
    assert page.evaluate("""$('v804WaitingBoard').firstChild===preview && $('privateInviteSettings').style.display==='none'
            &&$('privateInviteStatus').textContent.includes('Waiting for opponent')""")
    assert page.evaluate("""() => {
      const d={game_id:'board1',private_invite_id:privateInviteId,fen:new Chess().fen(),revision:0,
        color:'white',moves:[],white_time:300,black_time:300,white_name:'Alice',black_name:'Bob',control:'5+0'};
      socket.listeners('match_found')[0](d);
      selected='e2';const node=$('board').firstChild;
      socket.listeners('resume_game')[0](d);
      socket.listeners('game_state')[0](d);
      return selected==='e2'&&node===$('board').firstChild&&$('privateInvitePanel').style.display==='none'
        &&gameId===d.game_id;
    }""")
    assert not errors, errors
    assert page.evaluate("""async () => {
      const first=gameId,next={game_id:'board2',color:'black',turn:'white',revision:0,
           white_name:'Carol',black_name:'Alice',control:'3+2',fen:new Chess().fen(),moves:[],
           white_time:180,black_time:180,draw_state:'received'};
      const items=[{...next,game_id:first},next];
      v102Route('current');renderCurrentGames(items);
      if(panelMode!=='current'||!$('currentGamesList').querySelector('.game-card'))return false;
      v6SocketRequest=async(event,data)=>{
        if(event!=='select_board'||data.game_id!==next.game_id)throw Error('unexpected board');
        return {game:next,chat:[]};
      };
      await switchBoard(next.game_id);
      socket.listeners('draw_offer_cancelled')[0]({game_id:first});
      socket.listeners('game_finished')[0]({game_id:first,result:'0-1'});
      return gameId===next.game_id&&myColor==='b'&&incomingDrawOffer&&!gameEnded&&arenaBoards.length===1;
    }""")
    assert not errors, errors
    print('PASS board switch isolation, board bounds, sliders, color submission, waiting, start and unchanged resume')
    browser.close()
    print('PASS worker retry, legal move, flag results, saved PGN review, Coach layout and navigation')
