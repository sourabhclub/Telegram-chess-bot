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
export default {
  async fetch(request,env) {
    if(request.method!=='POST'||new URL(request.url).pathname!=='/telegram/webhook')return new Response(null,{status:404})
    if(!await authorized(request,env))return new Response(null,{status:403})
    if(!env.INVITE_KEY||env.INVITE_KEY.length<32)return new Response(null,{status:503})
    const raw=await request.text()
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
      await env.SYNC.send(payload)
      return Response.json({ok:true})
    }
    // Preserve Telegram retries and the origin's independent webhook secret.
    const response=await fetch(endpoint(env,'/telegram/webhook'),{method:'POST',redirect:'error',body:raw,
      headers:{'Content-Type':'application/json','X-Telegram-Bot-Api-Secret-Token':env.ORIGIN_SECRET}})
    return new Response(null,{status:response.status})
  },
  async queue(batch,env) {
    for(const msg of batch.messages){
      try{
        const raw=JSON.stringify(msg.body)
        const signature=await sign(env.INVITE_KEY,'sync/'+raw)
        const res=await fetch(endpoint(env,'/telegram/gateway-sync'),{method:'POST',redirect:'error',body:raw,
          headers:{'Content-Type':'application/json','X-Arena-Signature':signature}})
        if(res.status===410 || (res.ok && (await res.json()).ok===true)){msg.ack();continue}
      }catch{}
      msg.retry({delaySeconds:Math.min(600,10*2**Math.min(msg.attempts,6))})
    }
  }
}
