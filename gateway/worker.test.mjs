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
 assert.equal(await ticket(env.INVITE_KEY,'123',1700000000),'gw_9mMJ6BiAXl7GWOtU_1700000000_A4yNtp3oqoz5odmBZKroIQ')
 const answer=await (await handle({inline_query:{id:'123'}})).json()
 assert.equal(answer.method,'answerInlineQuery')
 const [result]=answer.results
 assert.ok(result.id.length<=64)
 assert.equal(result.reply_markup.inline_keyboard[0][0].url,'https://t.me/SourabhChessBot?startapp='+result.id)
 const sent=[]
 await handle({chosen_inline_result:{result_id:result.id,inline_message_id:'a'}},env.EDGE_SECRET,{...env,SYNC:{send:m=>sent.push(m)}})
 assert.deepEqual(sent,[{ticket:result.id,inline_id:'a'}])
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
