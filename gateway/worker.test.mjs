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
