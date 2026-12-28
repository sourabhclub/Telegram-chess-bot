// Isolated experiment: original worker and engine remain unchanged.
import {MithiEngine} from './engine.mjs';
import './worker.mjs';
const NativeWorker=self.Worker;
self.Worker=class extends NativeWorker {
 constructor(url,opts){const decoder=String(url).endsWith('/decoder_worker.mjs');super(decoder?new URL('./decoder-coach-v4.mjs',import.meta.url):url,opts);this.isCoachDecoder=decoder;}
 set onmessage(fn){super.onmessage=e=>{if(this.isCoachDecoder&&e.data.type==='backend'){self.postMessage(e.data);return}fn?.(e)}}
 get onmessage(){return super.onmessage}
};
const originalHandler=self.onmessage;
const send=self.postMessage.bind(self);
let job=null;
const proto=MithiEngine.prototype;
const read=proto.readText, render=proto.render, steps=proto.writeSteps;
proto.readText=async function(...args){const j=job,t=performance.now();try{return await read.apply(this,args)}finally{if(j)j.readMs+=performance.now()-t}};
proto.render=async function(...args){const j=job,t=performance.now();try{return await render.apply(this,args)}finally{if(j){j.renderMs+=performance.now()-t;j.renderCalls++;j.renderTokens+=args[0].length}}};
proto.writeSteps=async function*(...args){const j=job,it=steps.apply(this,args);try{while(true){const t=performance.now();const r=await it.next();if(j)j.writerMs+=performance.now()-t;if(r.done)return r.value;yield r.value}}finally{await it.return?.()}};
self.postMessage=function(m,transfer){
 if(m.type==='profile'&&job){send({...m,id:job.id},transfer||[]);return;}
 if(m.type==='done'&&job&&m.id===job.id){send({type:'profile',id:job.id,timing:{mode:job.mode,readMs:job.readMs,writerMs:job.writerMs,renderMs:job.renderMs,renderCalls:job.renderCalls,renderTokens:job.renderTokens}},[]);job=null;}
 send(m,transfer||[]);
};
self.onmessage=e=>{const m=e.data;if(m.type==='synth'){const mode=m.opts?.coachSpeedMode||'wide';job={id:m.id,mode,readMs:0,writerMs:0,renderMs:0,renderCalls:0,renderTokens:0};if(mode==='wide')m.opts={...m.opts,stream_first:28,stream_small:24,stream_part:80,stream_max:160};}originalHandler.call(self,e)};
