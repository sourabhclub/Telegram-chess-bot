// Telegram supports answering an inline query in the webhook response itself.
// No bot API token or database credentials are needed at the edge.
const enc = new TextEncoder()
const encode = bytes => btoa(String.fromCharCode(...bytes)).replaceAll('+','-').replaceAll('/','_').replace(/=+$/,'')
async function sign(key, message, size=32) {
  const k=await crypto.subtle.importKey('raw',enc.encode(key),{name:'HMAC',hash:'SHA-256'},false,['sign'])
  return encode(new Uint8Array(await crypto.subtle.sign('HMAC',k,enc.encode(message))).slice(0,size))
}
async function authorized(request, env) {
  const supplied=request.headers.get('X-Telegram-Bot-Api-Secret-Token')||''
  if(!env.EDGE_SECRET || env.EDGE_SECRET.length<32 || supplied.length!==env.EDGE_SECRET.length)return false
  let diff=0
  for(let i=0;i<supplied.length;i++) diff|=supplied.charCodeAt(i)^env.EDGE_SECRET.charCodeAt(i)
  return diff===0
}
const validSender=id=>Number.isSafeInteger(id)&&id>0
async function senderProof(key,gid,sender) {
  if(!validSender(sender))throw Error('Missing Telegram sender')
  return sign(key,'creator/'+gid+'/tg:'+sender,16)
}
export async function ticket(key,id,now,sender) {
  const gid=await sign(key,'query2/'+id,12)
  const proof=await senderProof(key,gid,sender)
  const mac=await sign(key,'invite2/'+gid+'/'+now+'/'+proof,16)
  // Telegram caps result IDs at 64 bytes. Reconstruct the final field from
  // the authenticated chosen-result sender when synchronizing the card.
  const resultId='g2_'+gid+'_'+now+'_'+mac
  return {resultId,link:resultId+'_'+proof}
}
async function chosenTicket(key,value,sender) {
  const m=/^(gw|g2)_([A-Za-z0-9_-]{16})_([0-9]{10})_([A-Za-z0-9_-]{22})$/.exec(value)
  if(!m||!validSender(sender))return null
  const [,version,gid,issued,mac]=m
  if(version==='gw')return mac===await sign(key,'invite/'+gid+'/'+issued,16)?value:null
  const proof=await senderProof(key,gid,sender)
  if(mac!==await sign(key,'invite2/'+gid+'/'+issued+'/'+proof,16))return null
  return value+'_'+proof
}
function endpoint(env,path) {
  const base=new URL(env.ORIGIN)
  if(base.protocol!=='https:')throw Error('HTTPS required')
  return base.origin+path
}
// Browser/API gateway is independent of the Telegram webhook. Its default is
// diagnostics-only; enable explicitly for controlled client transport tests.
const GATEWAY_VERSION='2.0.4'
const DEFAULT_ORIGINS=['https://sourabhclub.github.io','https://telegram-chess-bot-7qtq.onrender.com']
const ALLOWED_HEADERS=['accept','authorization','content-type']
const proxyEnabled=env=>env.CLIENT_PROXY_ENABLED==='true' && typeof env.GATEWAY_PEER_KEY==='string' && env.GATEWAY_PEER_KEY.length>=32
function allowedOrigin(request,env){
  const origin=request.headers.get('Origin')
  if(!origin)return null
  const origins=new Set(DEFAULT_ORIGINS)
  for(const item of String(env.CLIENT_ALLOWED_ORIGINS||'').split(',')){
    try{const u=new URL(item.trim());if(u.protocol==='https:'&&u.origin===item.trim())origins.add(u.origin)}catch{}
  }
  return origins.has(origin)?origin:null
}
function originTarget(env,path,search=''){
  if(typeof env.ORIGIN!=='string'||!env.ORIGIN.trim())throw Error('origin_not_configured')
  let base
  try{base=new URL(env.ORIGIN.trim())}catch{throw Error('invalid_origin')}
  // Only the configured, fixed origin is callable. No client host/URL input.
  if(base.protocol!=='https:'||base.username||base.password||base.pathname!=='/'||base.search||base.hash)
    throw Error('invalid_origin')
  return base.origin+path+search
}
function originError(error){
  const m=String(error?.message||'')
  if(['origin_not_configured','invalid_origin','origin_loop'].includes(m))return m
  if(error?.name==='AbortError'||error?.name==='TimeoutError')return 'origin_timeout'
  if(/cache|RequestInitializerDict/i.test(m))return 'fetch_cache_option'
  if(/redirect/i.test(m))return 'fetch_redirect_error'
  if(/dns|resolve|name resolution/i.test(m))return 'origin_dns'
  if(/tls|ssl|certificate/i.test(m))return 'origin_tls'
  if(error instanceof TypeError)return 'fetch_type_error'
  return 'origin_fetch_failed'
}
function responseHeaders(request,env,elapsed=null){
  const headers=new Headers({'Cache-Control':'no-store, max-age=0','X-Content-Type-Options':'nosniff',
    'Referrer-Policy':'no-referrer','X-Arena-Gateway':GATEWAY_VERSION,'Vary':'Origin'})
  const origin=allowedOrigin(request,env)
  if(origin){
    headers.set('Access-Control-Allow-Origin',origin)
    headers.set('Access-Control-Expose-Headers','Server-Timing, X-Arena-Gateway, X-Arena-Origin-Ms, Retry-After, Content-Disposition')
    headers.set('Timing-Allow-Origin',origin)
  }
  if(elapsed!==null){
    headers.set('Server-Timing','origin;dur='+elapsed)
    headers.set('X-Arena-Origin-Ms',String(elapsed))
  }
  return headers
}
function jsonReply(request,env,data,status=200,elapsed=null){
  return Response.json(data,{status,headers:responseHeaders(request,env,elapsed)})
}
function gatewayEvent(route,status,ms){
  // Log route category only: never paths, query strings, headers, bodies or IPs.
  console.info(JSON.stringify({event:'arena_gateway',route,status,ms}))
}
function routeInfo(path){
  if(path==='/socket.io/'||path==='/socket.io')return {label:'socket',methods:['GET','POST'],limit:16384}
  if(path==='/telegram/auth')return {label:'auth',methods:['POST'],limit:16384}
  if(path==='/telegram/invites/create')return {label:'invite_create',methods:['POST'],limit:16384}
  if(/^\/telegram\/invites\/[A-Za-z0-9_-]{16}$/.test(path))return {label:'invite_read',methods:['GET']}
  if(/^\/telegram\/invites\/[A-Za-z0-9_-]{16}\/(settings|ready)$/.test(path))return {label:'invite_write',methods:['POST'],limit:16384}
  if(/^\/telegram\/analysis\/[A-Za-z0-9_-]{32}$/.test(path))return {label:'analysis',methods:['GET']}
  if(/^\/telegram\/shared\/[A-Za-z0-9_-]{24}$/.test(path))return {label:'replay',methods:['GET']}
  if(/^\/telegram\/result-card\/[A-Za-z0-9_-]{32}$/.test(path))return {label:'result_card',methods:['GET','POST'],limit:250*1024}
  if(/^\/public\/pgn\/[A-Za-z0-9_-]{1,80}$/.test(path))return {label:'pgn',methods:['GET']}
  return null
}
async function boundedBody(request,limit){
  const declared=request.headers.get('Content-Length')
  if(declared!==null&&(!/^\d+$/.test(declared)||Number(declared)>limit))return null
  if(!request.body)return new Uint8Array(0)
  const reader=request.body.getReader(),chunks=[]
  let size=0
  try{
    while(true){
      const {done,value}=await reader.read()
      if(done)break
      size+=value.byteLength
      if(size>limit){await reader.cancel().catch(()=>{});return null}
      chunks.push(value)
    }
  }finally{reader.releaseLock()}
  const result=new Uint8Array(size)
  let offset=0
  for(const chunk of chunks){result.set(chunk,offset);offset+=chunk.byteLength}
  return result
}
async function originFetch(target,init,timeout){
  const controller=new AbortController()
  const timer=setTimeout(()=>controller.abort(),timeout)
  // Use only the documented no-store mode, not a second (overriding)
  // Cloudflare cache-TTL option. Never retry a failed write.
  try{return await fetch(target,{...init,signal:controller.signal,redirect:'manual',cache:'no-store'})}
  finally{clearTimeout(timer)}
}
function preflight(request,env,methods){
  const requested=request.headers.get('Access-Control-Request-Method')||''
  const headers=(request.headers.get('Access-Control-Request-Headers')||'').split(',').map(s=>s.trim().toLowerCase()).filter(Boolean)
  if(!allowedOrigin(request,env)||!methods.includes(requested)||headers.some(h=>!ALLOWED_HEADERS.includes(h)))
    return jsonReply(request,env,{error:'preflight_denied'},403)
  const out=responseHeaders(request,env)
  out.set('Access-Control-Allow-Methods',methods.join(', '))
  out.set('Access-Control-Allow-Headers',ALLOWED_HEADERS.join(', '))
  out.set('Access-Control-Max-Age','600')
  out.set('Vary','Origin, Access-Control-Request-Method, Access-Control-Request-Headers')
  return new Response(null,{status:204,headers:out})
}
// Health-only GET redirects: fixed HTTPS origin, no credentials or query.
async function healthFetch(target){
  const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),55000)
  const base=new URL(target), seen=new Set([base.href])
  let current=base, redirects=0
  try{
    while(true){
      const response=await fetch(current.href,{method:'GET',headers:{Accept:'application/json','Cache-Control':'no-cache'},signal:controller.signal,redirect:'manual',cache:'no-store'})
      if(![301,302,303,307,308].includes(response.status))return {response,redirects}
      const location=response.headers.get('Location')
      if(response.body)await response.body.cancel().catch(()=>{})
      let next
      try{if(location)next=new URL(location,current)}catch{}
      let reason
      if(!next)reason='redirect_missing_location'
      else if(next.origin!==base.origin||next.username||next.password)reason='redirect_cross_origin'
      else if(!['/health','/health/'].includes(next.pathname)||next.search||next.hash)reason='redirect_path_denied'
      else if(seen.has(next.href)||redirects>=2)reason='redirect_loop'
      if(reason)return {response,redirects,reason}
      seen.add(next.href);current=next;redirects++
    }
  }finally{clearTimeout(timer)}
}
async function originHealth(request,env){
  const started=Date.now()
  try{
    const target=originTarget(env,'/health')
    if(new URL(target).origin===new URL(request.url).origin)throw Error('origin_loop')
    const {response,redirects,reason}=await healthFetch(target)
    if(reason){
      const ms=Date.now()-started
      gatewayEvent('origin_health',response.status,ms)
      return jsonReply(request,env,{ok:false,gateway:'online',version:GATEWAY_VERSION,origin:'unavailable',origin_http:response.status,origin_ms:ms,redirects,reason},503,ms)
    }
    let status='unknown'
    // Only a known public health state is returned; no DB details, queue data
    // or diagnostic internals from the origin body are exposed.
    try{
      const raw=await boundedBody(response,8192)
      const body=raw&&JSON.parse(new TextDecoder().decode(raw))
      if(['ok','retrying','degraded','checking','error'].includes(body?.status))status=body.status
    }catch{}
    const ms=Date.now()-started,healthy=response.ok&&status==='ok'
    gatewayEvent('origin_health',response.status,ms)
    return jsonReply(request,env,{ok:healthy,gateway:'online',version:GATEWAY_VERSION,origin:status,origin_http:response.status,origin_ms:ms,redirects},healthy?200:503,ms)
  }catch(error){
    const ms=Date.now()-started,reason=originError(error)
    gatewayEvent('origin_health',503,ms)
    console.info(JSON.stringify({event:'arena_origin_failure',reason}))
    return jsonReply(request,env,{ok:false,gateway:'online',version:GATEWAY_VERSION,origin:'unavailable',origin_http:null,origin_ms:ms,reason},503,ms)
  }
}
async function browserGateway(request,env){
  const url=new URL(request.url),path=url.pathname,method=request.method
  if(request.headers.has('Origin')&&!allowedOrigin(request,env))
    return jsonReply(request,env,{error:'origin_not_allowed'},403)
  if(url.search.length>4096)return jsonReply(request,env,{error:'query_too_large'},414)
  if(path==='/'||path==='/health'||path==='/health/origin'){
    if(method==='OPTIONS')return preflight(request,env,['GET'])
    if(method!=='GET')return jsonReply(request,env,{error:'method_not_allowed'},405)
    if(path==='/health/origin')return originHealth(request,env)
    return jsonReply(request,env,{ok:true,gateway:'online',version:GATEWAY_VERSION,client_proxy_enabled:proxyEnabled(env)})
  }
  const route=routeInfo(path)
  if(!route)return jsonReply(request,env,{error:'not_found'},404)
  if(!proxyEnabled(env))return jsonReply(request,env,{error:'client_proxy_disabled'},503)
  if(method==='OPTIONS')return preflight(request,env,route.methods)
  if(!route.methods.includes(method))return jsonReply(request,env,{error:'method_not_allowed'},405)
  const upgrade=request.headers.get('Upgrade')?.toLowerCase()==='websocket'
  if(upgrade&&route.label!=='socket')return jsonReply(request,env,{error:'upgrade_not_allowed'},400)
  if(route.label==='socket'){
    const q=url.searchParams,transport=q.get('transport')
    if(q.getAll('EIO').length!==1||q.get('EIO')!=='4'||q.getAll('transport').length!==1||
       !['polling','websocket'].includes(transport)||q.getAll('sid').length>1||
       (q.has('sid')&&!/^[A-Za-z0-9_-]{1,128}$/.test(q.get('sid')))||
       (transport==='websocket'&&(!upgrade||method!=='GET'))||
       (transport==='polling'&&upgrade)||(method==='POST'&&!q.has('sid')))
      return jsonReply(request,env,{error:'invalid_transport'},400)
  }
  const headers=new Headers()
  for(const name of ['Accept','Authorization','Content-Type','Origin']){
    const value=request.headers.get(name)
    if(value!==null)headers.set(name,value)
  }
  // Never copy caller-supplied IP, forwarded host, cookie, signature or
  // webhook secrets. The origin retains its own authentication and peer limits.
  headers.set('Cache-Control','no-cache')
  if(upgrade){
    headers.set('Upgrade','websocket')
    for(const name of ['Connection','Sec-WebSocket-Key','Sec-WebSocket-Version','Sec-WebSocket-Protocol','Sec-WebSocket-Extensions']){
      const value=request.headers.get(name)
      if(value!==null)headers.set(name,value)
    }
  }
  let body
  if(method==='POST'){
    try{body=await boundedBody(request,route.limit)}catch{return jsonReply(request,env,{error:'invalid_body'},400)}
    if(body===null)return jsonReply(request,env,{error:'request_too_large'},413)
  }
  const started=Date.now()
  try{
    // Preserve the Engine.IO path/query exactly; all subsequent polling and
    // upgrades must remain on the same gateway/origin for the life of a socket.
    const target=originTarget(env,path,url.search)
    if(new URL(target).origin===url.origin)throw Error('origin_loop')
    const ip=request.headers.get('CF-Connecting-IP');
    if(!ip || !/^[0-9a-f:.]{3,45}$/i.test(ip))return jsonReply(request,env,{error:'peer_unavailable'},503);
    const peer=await sign(env.GATEWAY_PEER_KEY,'ip/'+ip,16);
    const stamp=String(Math.floor(Date.now()/1000));
    headers.set('X-Arena-Peer',peer);
    headers.set('X-Arena-Peer-Time',stamp);
    headers.set('X-Arena-Peer-Mac',await sign(env.GATEWAY_PEER_KEY,['peer-v1',method,path,stamp,peer].join('\n')));
    const upstream=await originFetch(target,{method,headers,...(method==='POST'?{body}:{})},route.label==='socket'||route.label==='auth'?55000:30000)
    const ms=Date.now()-started
    gatewayEvent(route.label,upstream.status,ms)
    // Cloudflare attaches the live WebSocket to a 101 response. Never clone
    // or reconstruct this response; doing so can lose the upgraded connection.
    if(upstream.status===101){
      if(upgrade&&upstream.webSocket)return upstream
      return jsonReply(request,env,{error:'invalid_upgrade'},502,ms)
    }
    if(upstream.status>=300&&upstream.status<400){
      if(upstream.body)await upstream.body.cancel().catch(()=>{})
      return jsonReply(request,env,{error:'upstream_redirect'},502,ms)
    }
    // Render can answer a cold request with an HTML loading page and HTTP 200.
    // None of the allowed Arena APIs expects HTML. Do not advertise this as
    // authentication success or try to replay a possibly committed write.
    if(/^(?:text\/html|application\/xhtml\+xml)\b/i.test(upstream.headers.get('Content-Type')||'')){
      if(upstream.body)await upstream.body.cancel().catch(()=>{})
      const response=jsonReply(request,env,{error:'origin_not_ready'},503,ms)
      response.headers.set('Retry-After','2')
      return response
    }
    const out=new Headers(upstream.headers)
    for(const name of [...out.keys()]){
      if(name.startsWith('access-control-')||['set-cookie','set-cookie2','connection','transfer-encoding','keep-alive','upgrade','content-length','timing-allow-origin','server-timing'].includes(name))out.delete(name)
    }
    for(const [name,value] of responseHeaders(request,env,ms)){
      if(name==='vary'&&out.has(name)){if(!out.get(name).toLowerCase().split(',').map(s=>s.trim()).includes('origin'))out.append(name,value)}
      else out.set(name,value)
    }
    return new Response(upstream.body,{status:upstream.status,statusText:upstream.statusText,headers:out})
  }catch{
    const ms=Date.now()-started
    gatewayEvent(route.label,503,ms)
    // No retries here, especially for writes. A timeout does not prove that
    // the origin failed to commit a request.
    return jsonReply(request,env,{error:'origin_unavailable'},503,ms)
  }
}

async function telegramWebhook(request,env) {
    if(!await authorized(request,env))return new Response(null,{status:403})
    if(!env.INVITE_KEY||env.INVITE_KEY.length<32)return new Response(null,{status:503})
    const limit=1024*1024
    if(Number(request.headers.get('content-length')||0)>limit)return new Response(null,{status:413})
    const raw=await request.text()
    if(enc.encode(raw).byteLength>limit)return new Response(null,{status:413})
    let update
    try{update=JSON.parse(raw)}catch{return new Response(null,{status:400})}
    if(!Number.isSafeInteger(update?.update_id))return new Response(null,{status:400})
    const q=update.inline_query
    if(q?.id) {
      if(!validSender(q.from?.id))return new Response(null,{status:400})
      const t=await ticket(env.INVITE_KEY,q.id,Math.floor(Date.now()/1000),q.from.id)
      const result={type:'article',id:t.resultId,title:'♟ Chess Challenge',description:'Play a match on Chess Arena',thumbnail_url:'https://sourabhclub.github.io/Telegram-chess-bot/smart-cards/inline.jpg',
        input_message_content:{message_text:'♛ Open Challenge\n\n◷ Awaiting match settings'},
        reply_markup:{inline_keyboard:[[{text:'▶ Join Match',url:'https://t.me/'+env.BOT_USERNAME+'?startapp='+t.link}]]}}
      return Response.json({method:'answerInlineQuery',inline_query_id:q.id,results:[result],is_personal:true,cache_time:0})
    }
    const chosen=update.chosen_inline_result
    if(/^(gw|g2)_/.test(chosen?.result_id)) {
      const link=await chosenTicket(env.INVITE_KEY,chosen.result_id,chosen.from?.id)
      if(!link)return new Response(null,{status:400})
      const payload={ticket:link,inline_id:chosen.inline_message_id||''}
      // Older results lack an embedded creator proof. Only Telegram's
      // authenticated chosen-result event can supply it for those links.
      if(link.startsWith('gw_'))payload.legacy_proof=await senderProof(env.INVITE_KEY,link.slice(3,19),chosen.from.id)
      if(!env.SYNC||typeof env.SYNC.send!=='function')return new Response(null,{status:503})
      try{await env.SYNC.send(payload)}catch{return new Response(null,{status:503})}
      return Response.json({ok:true})
    }
    // Preserve Telegram retries and the origin's independent webhook secret.
    try{
      const response=await fetch(endpoint(env,'/telegram/webhook'),{method:'POST',redirect:'error',body:raw,signal:AbortSignal.timeout(15000),
        headers:{'Content-Type':'application/json','X-Telegram-Bot-Api-Secret-Token':env.ORIGIN_SECRET}})
      return new Response(null,{status:response.status})
    }catch{return new Response(null,{status:503})}
}
export default {
  async fetch(request,env) {
    if(new URL(request.url).pathname!=='/telegram/webhook')return browserGateway(request,env)
    if(request.method!=='POST')return new Response(null,{status:404})
    const started=Date.now()
    try{
      const response=await telegramWebhook(request,env)
      gatewayEvent('telegram_webhook',response.status,Date.now()-started)
      return response
    }catch{
      gatewayEvent('telegram_webhook',503,Date.now()-started)
      return new Response(null,{status:503})
    }
  },
  async queue(batch,env) {
    for(const msg of batch.messages){
      try{
        const raw=JSON.stringify(msg.body)
        const signature=await sign(env.INVITE_KEY,'sync/'+raw)
        const res=await fetch(endpoint(env,'/telegram/gateway-sync'),{method:'POST',redirect:'error',body:raw,signal:AbortSignal.timeout(15000),
          headers:{'Content-Type':'application/json','X-Arena-Signature':signature}})
        if(res.status===410 || (res.ok && (await res.json()).ok===true)){msg.ack();continue}
      }catch{}
      msg.retry({delaySeconds:Math.min(600,10*2**Math.min(msg.attempts,6))})
    }
  }
}
