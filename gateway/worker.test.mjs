import test from 'node:test'
import assert from 'node:assert/strict'
import {createHmac} from 'node:crypto'
import worker,{ticket} from './worker.mjs'

const env={EDGE_SECRET:'e'.repeat(32),INVITE_KEY:'x'.repeat(32),BOT_USERNAME:'SourabhChessBot',
 ORIGIN:'https://origin.invalid',ORIGIN_SECRET:'o'.repeat(32)}
function handle(data,secret=env.EDGE_SECRET,config=env){
 return worker.fetch(new Request('https://edge.invalid/telegram/webhook',{method:'POST',
 headers:{'X-Telegram-Bot-Api-Secret-Token':secret},body:JSON.stringify({update_id:1,...data})}),config)
}
test('reject unauthenticated webhook and altered choice',async()=>{
 assert.equal((await handle({},'x'.repeat(32))).status,403)
 assert.equal((await handle({chosen_inline_result:{result_id:'gw_invalid'}})).status,400)
})
test('inline response and selection need no origin',async t=>{
 t.mock.method(globalThis,'fetch',()=>{throw Error('offline')})
 assert.equal((await ticket(env.INVITE_KEY,'123',1700000000,882)).link,
   'g2_SUQJhXZqQGWJ_-EP_1700000000_DmkM2hqr4h0Z-jYbS41zrw_8MvBhqClNKEV9rrfSiXPOw')
 assert.equal((await handle({inline_query:{id:'123'}})).status,400)
 const answer=await (await handle({inline_query:{id:'123',from:{id:882}}})).json()
 assert.equal(answer.method,'answerInlineQuery')
 const [result]=answer.results
 assert.ok(result.id.length<=64)
 const url=new URL(result.reply_markup.inline_keyboard[0][0].url)
 const link=url.searchParams.get('startapp')
 assert.ok(link.startsWith(result.id+'_'))
 const sent=[]
 const choose=id=>handle({chosen_inline_result:{result_id:result.id,from:{id},inline_message_id:'a'}},
   env.EDGE_SECRET,{...env,SYNC:{send:m=>sent.push(m)}})
 assert.equal((await choose(883)).status,400)
 assert.equal((await choose(882)).status,200)
 assert.deepEqual(sent,[{ticket:link,inline_id:'a'}])
})
test('signed sync retries errors until durable acknowledgement',async t=>{
 const statuses=[503,200,410],events=[]
 t.mock.method(globalThis,'fetch',async(url,init)=>{
  assert.equal(url,env.ORIGIN+'/telegram/gateway-sync')
  assert.equal(init.headers['X-Arena-Signature'],createHmac('sha256',env.INVITE_KEY).update('sync/'+init.body).digest('base64url'))
  return Response.json({ok:true},{status:statuses.shift()})
 })
 const msg={body:{ticket:'example'},attempts:1,ack:()=>events.push('ack'),retry:()=>events.push('retry')}
 await worker.queue({messages:[msg,msg,msg]},env)
 assert.deepEqual(events,['retry','ack','ack'])
})
test('ordinary updates retain origin authentication and failure status',async t=>{
 t.mock.method(globalThis,'fetch',async(url,init)=>{
  assert.equal(url,env.ORIGIN+'/telegram/webhook')
  assert.equal(init.headers['X-Telegram-Bot-Api-Secret-Token'],env.ORIGIN_SECRET)
  assert.equal(JSON.parse(init.body).update_id,1)
  return new Response(null,{status:503})
 })
 assert.equal((await handle({message:{}})).status,503)
})
test('legacy chosen results carry a per-invite proof in the private queue',async()=>{
 const id='gw_9mMJ6BiAXl7GWOtU_1700000000_A4yNtp3oqoz5odmBZKroIQ'
 const sent=[]
 await handle({chosen_inline_result:{result_id:id,from:{id:882}}},env.EDGE_SECRET,{...env,SYNC:{send:m=>sent.push(m)}})
 assert.equal(sent[0].legacy_proof,createHmac('sha256',env.INVITE_KEY)
   .update('creator/9mMJ6BiAXl7GWOtU/tg:882').digest().subarray(0,16).toString('base64url'))
})

test('origin outage and unavailable queue return retryable 503',async t=>{
 t.mock.method(globalThis,'fetch',async()=>{throw Error('origin unreachable')})
 assert.equal((await handle({message:{text:'hello'}})).status,503)
 const result=(await (await handle({inline_query:{id:'queue-test',from:{id:882}}})).json()).results[0]
 const chosen={chosen_inline_result:{result_id:result.id,from:{id:882},inline_message_id:'x'}}
 assert.equal((await handle(chosen)).status,503)
 assert.equal((await handle(chosen,env.EDGE_SECRET,{...env,SYNC:{send(){throw Error('queue unavailable')}}})).status,503)
})

const client={...env,CLIENT_PROXY_ENABLED:'true',GATEWAY_PEER_KEY:'p'.repeat(32)}
const site='https://sourabhclub.github.io'
const edge='https://edge.invalid'
const req=(path,init={},cfg=client)=>worker.fetch(new Request(edge+path,{...init,headers:{'CF-Connecting-IP':'192.0.2.1',...init.headers}}),cfg)
const directMock=(t,handler)=>t.mock.method(globalThis,'fetch',handler)
test('edge status is independent of Render and proxy disabled by default',async t=>{
 directMock(t,()=>{throw Error('unexpected origin call')})
 for(const path of ['/','/health']){
  const res=await req(path,{},env)
  assert.equal(res.status,200);assert.equal((await res.json()).client_proxy_enabled,false)
  assert.match(res.headers.get('Cache-Control'),/no-store/)
 }
 assert.equal((await req('/telegram/auth',{method:'POST',body:'{}'},env)).status,503)
 assert.equal((await req('/socket.io/?EIO=4&transport=polling',{},env)).status,503)
})
test('origin health preserves timing and reveals no underlying diagnostic payload',async t=>{
 directMock(t,async(url,init)=>{
  assert.equal(url,env.ORIGIN+'/health');assert.equal(init.redirect,'manual');assert.equal(init.cache,'no-store')
  return Response.json({status:'ok',database:'secret-ish details',storage:{private:true}})
 })
 const res=await req('/health/origin',{},env)
 assert.equal(res.status,200);const data=await res.json()
 assert.equal(data.origin,'ok');assert.equal(data.origin_http,200)
 assert.equal(data.database,undefined);assert.equal(data.storage,undefined)
 assert.match(res.headers.get('Server-Timing'),/^origin;dur=\d+$/)
})
test('origin health degraded and offline remain failures',async t=>{
 let result=Response.json({status:'retrying'},{status:200})
 directMock(t,()=>{if(!result)throw Error('offline');return result})
 assert.equal((await req('/health/origin',{},env)).status,503)
 result=Response.json({status:'degraded'},{status:503})
 assert.equal((await req('/health/origin',{},env)).status,503)
 result=null
 const r=await req('/health/origin',{},env);assert.equal(r.status,503);assert.equal((await r.json()).origin,'unavailable')
})
test('allowlist rejects admin, gateway-sync and arbitrary paths before fetch',async t=>{
 directMock(t,()=>{throw Error('unexpected origin call')})
 for(const path of ['/telegram/gateway-sync','/admin','/telegram/invites/short','/telegram/shared/bad','/https://evil.invalid','/telegram/%61uth','/public/pgn/a%2Fb']){
  assert.equal((await req(path,{method:'POST',body:'{}'})).status,404,path)
 }
 assert.equal((await req('/telegram/auth')).status,405)
 assert.equal((await req('/telegram/webhook')).status,404)
})
test('strict CORS rejects hostile and null origins, validates preflights',async t=>{
 directMock(t,()=>{throw Error('unexpected origin call')})
 for(const origin of ['https://evil.invalid','null','https://sourabhclub.github.io.evil.invalid']){
  const r=await req('/telegram/auth',{method:'POST',headers:{Origin:origin},body:'{}'})
  assert.equal(r.status,403);assert.equal(r.headers.get('Access-Control-Allow-Origin'),null)
 }
 const options=(method,headers='authorization, content-type')=>req('/telegram/auth',{method:'OPTIONS',headers:{Origin:site,'Access-Control-Request-Method':method,'Access-Control-Request-Headers':headers}})
 const r=await options('POST');assert.equal(r.status,204);assert.equal(r.headers.get('Access-Control-Allow-Origin'),site)
 assert.equal(r.headers.get('Access-Control-Allow-Credentials'),null)
 assert.equal((await options('DELETE')).status,403)
 assert.equal((await options('POST','x-arena-signature')).status,403)
})
test('auth forwarding preserves bearer and original body without spoofed headers or cache',async t=>{
 let calls=0
 directMock(t,async(url,init)=>{
  calls++;assert.equal(url,env.ORIGIN+'/telegram/auth')
  assert.equal(init.headers.get('Authorization'),'Bearer opaque')
  assert.equal(init.headers.get('Origin'),site)
  assert.equal(init.headers.get('Content-Type'),'application/json')
  for(const h of ['x-forwarded-for','x-real-ip','cf-connecting-ip','cookie','host','x-arena-signature','x-telegram-bot-api-secret-token'])assert.equal(init.headers.has(h),false,h)
  assert.equal(new TextDecoder().decode(init.body),'{"initData":"opaque"}')
  assert.equal(init.cache,'no-store');assert.equal(init.redirect,'manual')
  return Response.json({error:'telegram_auth_required'},{status:401,headers:{'Cache-Control':'public, max-age=99','Access-Control-Allow-Origin':'*','Access-Control-Allow-Credentials':'true','Set-Cookie':'session=private'}})
 })
 const r=await req('/telegram/auth',{method:'POST',body:'{"initData":"opaque"}',headers:{
  Origin:site,Authorization:'Bearer opaque','Content-Type':'application/json','X-Forwarded-For':'1.2.3.4','X-Real-IP':'1.2.3.4','CF-Connecting-IP':'1.2.3.4',Cookie:'x=1',Host:'wrong.invalid','X-Arena-Signature':'bad','X-Telegram-Bot-Api-Secret-Token':'bad'}})
 assert.equal(calls,1);assert.equal(r.status,401);assert.equal(r.headers.get('Access-Control-Allow-Origin'),site)
 assert.equal(r.headers.get('Set-Cookie'),null);assert.equal(r.headers.get('Access-Control-Allow-Credentials'),null);assert.match(r.headers.get('Cache-Control'),/no-store/)
 assert.equal((await r.json()).error,'telegram_auth_required')
})
test('body limits checked even without content-length and uploads retain bytes',async t=>{
 let calls=0
 directMock(t,async(url,init)=>{calls++;assert.equal(init.body.byteLength,5);return Response.json({ok:true})})
 assert.equal((await req('/telegram/auth',{method:'POST',body:'x'.repeat(16385)})).status,413)
 assert.equal((await req('/telegram/auth',{method:'POST',headers:{'Content-Length':'99999'},body:'x'})).status,413)
 assert.equal((await req('/telegram/result-card/'+'a'.repeat(32),{method:'POST',headers:{'Content-Type':'image/png'},body:new Uint8Array([137,80,78,71,0])})).status,200)
 assert.equal(calls,1)
})
test('socket polling path and session query survive both GET and POST',async t=>{
 const calls=[]
 directMock(t,async(url,init)=>{calls.push([url,init.method,init.body&&new TextDecoder().decode(init.body)]);return new Response('ok')})
 const q='/socket.io/?EIO=4&transport=polling&t=1'
 assert.equal((await req(q,{headers:{Origin:site}})).status,200)
 assert.equal((await req(q+'&sid=abc-123',{method:'POST',headers:{Origin:site,'Content-Type':'text/plain'},body:'40'})).status,200)
 assert.deepEqual(calls,[[env.ORIGIN+q,'GET',undefined],[env.ORIGIN+q+'&sid=abc-123','POST','40']])
})
test('WebSocket upgrade passes live upstream object untouched',async t=>{
 const upstream={status:101,webSocket:{test:true}}
 directMock(t,async(url,init)=>{
  assert.equal(url,env.ORIGIN+'/socket.io/?EIO=4&transport=websocket&sid=abc')
  assert.equal(init.headers.get('Upgrade'),'websocket')
  assert.equal(init.headers.get('Origin'),site)
  assert.equal(init.headers.get('Sec-WebSocket-Protocol'),'arena-test')
  return upstream
 })
 const r=await req('/socket.io/?EIO=4&transport=websocket&sid=abc',{headers:{Upgrade:'websocket',Connection:'Upgrade',Origin:site,'Sec-WebSocket-Protocol':'arena-test'}})
 assert.equal(r,upstream)
})
test('reject malformed Engine.IO transport and upgrade elsewhere',async t=>{
 directMock(t,()=>{throw Error('unexpected origin call')})
 for(const path of ['/socket.io/','/socket.io/?EIO=3&transport=polling','/socket.io/?EIO=4&transport=websocket','/socket.io/?EIO=4&transport=polling&sid=x&sid=y','/socket.io/?EIO=4&EIO=4&transport=polling']){
  assert.equal((await req(path)).status,400,path)
 }
 assert.equal((await req('/socket.io/?EIO=4&transport=polling',{method:'POST',body:'40'})).status,400)
 assert.equal((await req('/public/pgn/test',{headers:{Upgrade:'websocket'}})).status,400)
})
test('no retry on transport/POST failure and no redirects',async t=>{
 let calls=0
 directMock(t,async(_url,init)=>{calls++;assert.equal(init.redirect,'manual');throw Error('origin failure')})
 const r=await req('/telegram/invites/create',{method:'POST',body:'{}'});assert.equal(r.status,503);assert.equal(calls,1)
})
test('all approved API paths and methods forwarded to fixed origin',async t=>{
 const paths=[['GET','/telegram/invites/'+'a'.repeat(16)],['POST','/telegram/invites/'+'a'.repeat(16)+'/settings'],['POST','/telegram/invites/'+'a'.repeat(16)+'/ready'],['GET','/telegram/analysis/'+'a'.repeat(32)],['GET','/telegram/shared/'+'a'.repeat(24)],['GET','/telegram/result-card/'+'a'.repeat(32)],['GET','/public/pgn/game_123']]
 const seen=[]
 directMock(t,async(url,init)=>{seen.push([init.method,url]);return new Response('data',{status:200,headers:{'Content-Disposition':'attachment; filename="game.pgn"'}})})
 for(const [method,path] of paths){
  const r=await req(path,{method,...(method==='POST'?{body:'{}'}:{})})
  assert.equal(r.status,200);assert.equal(r.headers.get('Content-Disposition'),'attachment; filename="game.pgn"')
 }
 assert.deepEqual(seen,paths.map(([m,p])=>[m,env.ORIGIN+p]))
})
test('untrusted origin configuration or self-loop rejected',async t=>{
 let calls=0;directMock(t,()=>{calls++;throw Error('unexpected')})
 for(const origin of ['http://origin.invalid','https://user:pass@origin.invalid','https://origin.invalid/path','https://edge.invalid']){
  const r=await req('/public/pgn/game',{}, {...client,ORIGIN:origin});assert.equal(r.status,503)
 }
 assert.equal(calls,0)
})
test('Render HTML cold-start page is never mistaken for successful API or socket response',async t=>{
 let calls=0
 directMock(t,()=>{calls++;return new Response('<html>Service waking up</html>',{status:200,headers:{'Content-Type':'text/html; charset=utf-8'}})})
 const r=await req('/telegram/auth',{method:'POST',body:'{}'})
 assert.equal(r.status,503);assert.equal((await r.json()).error,'origin_not_ready');assert.equal(calls,1)
 const s=await req('/socket.io/?EIO=4&transport=polling')
 assert.equal(s.status,503);assert.equal(calls,2)
})
test('origin fetch uses a single cache policy; core fetch options stay intact',async t=>{
 directMock(t,async(_url,init)=>{
  assert.equal(init.cache,'no-store');assert.equal(init.cf,undefined)
  assert.equal(init.redirect,'manual');return Response.json({status:'ok'})
 })
 const r=await req('/health/origin',{},env);assert.equal(r.status,200);assert.equal((await r.json()).version,'2.0.4')
})
test('missing and malformed origin diagnosed without issuing upstream request',async t=>{
 let calls=0;directMock(t,()=>{calls++;throw Error('unexpected')})
 for(const [origin,reason] of [[undefined,'origin_not_configured'],['bad URL','invalid_origin'],['https://edge.invalid','origin_loop']]){
  const r=await req('/health/origin',{}, {...env,ORIGIN:origin})
  assert.equal(r.status,503);assert.equal((await r.json()).reason,reason)
 }
 assert.equal(calls,0)
})
test('runtime failure diagnostic is categorized, not raw error message',async t=>{
 directMock(t,()=>{throw new TypeError("The cache field is not implemented. confidential test detail")})
 const r=await req('/health/origin',{},env),data=await r.json()
 assert.equal(data.reason,'fetch_cache_option')
 assert.ok(!JSON.stringify(data).includes('confidential'))
})

test('health follows same-origin health slash redirect only',async t=>{
 let calls=0
 directMock(t,(url,init)=>{assert.equal(init.redirect,'manual');calls++;if(calls===1)return new Response(null,{status:308,headers:{Location:'/health/'}});assert.equal(url,env.ORIGIN+'/health/');return Response.json({status:'ok'})})
 const r=await req('/health/origin',{},env), d=await r.json();assert.equal(r.status,200);assert.equal(d.redirects,1);assert.equal(calls,2)
})
for(const [location,reason] of [['https://other.invalid/health','redirect_cross_origin'],['http://origin.invalid/health','redirect_cross_origin'],['/admin','redirect_path_denied'],['/health?secret=1','redirect_path_denied'],['/health','redirect_loop'],[null,'redirect_missing_location']]){
 test('health blocks '+reason+' '+location,async t=>{
  let calls=0;directMock(t,()=>{calls++;return new Response(null,{status:302,headers:location?{Location:location}:{}})})
  const r=await req('/health/origin',{},env),d=await r.json();assert.equal(r.status,503);assert.equal(d.reason,reason);assert.equal(d.origin_http,302);assert.equal(calls,1)
 })
}
test('fetch redirect exception is not an observed HTTP redirect',async t=>{
 directMock(t,()=>{throw new TypeError('redirect option rejected')});const d=await (await req('/health/origin',{},env)).json();assert.equal(d.reason,'fetch_redirect_error');assert.equal(d.origin_http,null)
})

test('actual upstream redirect never follows or exposes destination',async t=>{
 let calls=0;directMock(t,()=>{calls++;return new Response('redirect',{status:307,headers:{Location:'https://evil.invalid/'}})})
 const r=await req('/telegram/auth',{method:'POST',body:'{}'});assert.equal(r.status,502);assert.equal(calls,1);assert.equal(r.headers.get('Location'),null);assert.equal((await r.json()).error,'upstream_redirect')
})
test('proxy requires separate signing key',async()=>{
 assert.equal((await req('/telegram/auth',{method:'POST',body:'{}'},{...client,GATEWAY_PEER_KEY:''})).status,503)
})
test('gateway signs peer independently of caller supplied signature',async t=>{
 directMock(t,async(url,init)=>{
  const h=init.headers, peer=createHmac('sha256',client.GATEWAY_PEER_KEY).update('ip/192.0.2.1').digest().subarray(0,16).toString('base64url')
  assert.equal(h.get('X-Arena-Peer'),peer)
  assert.equal(h.get('X-Arena-Peer-Mac'),createHmac('sha256',client.GATEWAY_PEER_KEY).update(['peer-v1','POST','/telegram/auth',h.get('X-Arena-Peer-Time'),peer].join('\n')).digest('base64url'))
  return Response.json({ok:true})
 })
 assert.equal((await req('/telegram/auth',{method:'POST',body:'{}',headers:{'X-Arena-Peer':'forged','X-Arena-Peer-Mac':'forged'}})).status,200)
})
