// Sourabh Coach V4.1: explicit CPU decoder; optional isolated GPU child.
// Existing Mithi engine, voice, model and WASM decoder are not modified.
const here=p=>new URL(p,import.meta.url).href;
const send=(m,t=[])=>self.postMessage(m,t);
const errorText=e=>String(e?.message||e);
const valid=a=>a instanceof Float32Array&&a.length>0&&a.every(Number.isFinite)&&a.some(x=>Math.abs(x)>1e-5);
function compare(a,b){
 if(!valid(a)||!valid(b)||a.length!==b.length)return false;
 let aa=0,bb=0,ab=0,err=0;
 for(let i=0;i<a.length;i++){aa+=a[i]*a[i];bb+=b[i]*b[i];ab+=a[i]*b[i];err+=(a[i]-b[i])**2;}
 const gain=Math.sqrt(bb/aa);return ab/Math.sqrt(aa*bb)>=.995&&gain>=.95&&gain<=1.05&&Math.sqrt(err/aa)<=.10;
}
const wide={stream_first:28,stream_small:24,stream_part:80,stream_max:160};
class Remote {
 constructor(url,init,ms){
  this.w=new Worker(url,{type:"module"});this.wait=new Map();this.seq=0;this.closed=false;
  this.w.onmessage=({data:m})=>{if(m.type==="ready")this.finish(0,null,m);else if(m.type==="audio")this.finish(m.id,null,m.audio);else if(m.type==="error"){const e=Error(m.message||"Decoder error");if(m.id==null)this.close(e);else this.finish(m.id,e)}};
  this.w.onerror=e=>{e.preventDefault?.();this.close(Error(e.message||"Decoder worker crashed"))};
  this.w.onmessageerror=()=>this.close(Error("Decoder message error"));
  this.ready=this.request(0,init,ms);
 }
 request(id,msg,ms){return new Promise((resolve,reject)=>{if(this.closed)return reject(Error("Decoder closed"));const timer=setTimeout(()=>this.close(Error("Decoder timeout")),ms);this.wait.set(id,{resolve,reject,timer});try{this.w.postMessage(msg)}catch(e){this.close(e)}})}
 finish(id,err,value){const p=this.wait.get(id);if(!p)return;this.wait.delete(id);clearTimeout(p.timer);err?p.reject(err):p.resolve(value)}
 close(reason=Error("Decoder released")){if(this.closed)return;this.closed=true;this.w.terminate();for(const id of [...this.wait.keys()])this.finish(id,reason)}
 async run(f,ms){await this.ready;return this.request(++this.seq,{type:"run",id:this.seq,f},ms)}
}
class Decoder {
 constructor(model,threads,paths,enable){
  this.model=enable?model:null;this.cpu=new Remote(here("./coach-v41-worker.mjs?role=cpu"),{type:"init",model,threads,paths},60000);
  this.gpu=null;this.state=enable?"eligible":"wasm";this.sample=null;this.trial=null;this.cpuMs=0;this.gpuMs=0;
 }
 status(reason,extra={}){send({type:"backend",backend:this.state,reason,...extra})}
 disable(reason){this.state="wasm";this.sample=null;this.model=null;this.gpu?.close(Error(reason));this.gpu=null;this.status(reason)}
 async run(f){
  if(this.state==="webgpu"){
   try{const a=await this.gpu.run(f,15000);if(!valid(a))throw Error("Invalid GPU output");return a}
   catch(e){this.disable("GPU run failed; retrying same audio on WASM: "+errorText(e))}
  }
  const t=performance.now();const a=await this.cpu.run(f,90000),ms=performance.now()-t;
  // Save only one actual decoder input, never change its contents.
  if(this.state==="eligible"&&!this.sample&&f.Nd>=35&&f.Nd<=180&&f.T<=700&&valid(a))this.sample={f,a:a.slice(),ms};
  return a;
 }
 beforeRequest(){
  // Foreground always wins. Abandon calibration if user moves quickly.
  if(this.state==="calibrating")this.disable("GPU calibration cancelled for next narration");
 }
 afterRequest(){
  if(this.state!=="eligible"||!this.sample||!this.model)return;
  const {f,a,ms}=this.sample;this.sample=null;this.state="calibrating";this.status("WASM speech ready; checking GPU in background");
  const model=this.model;this.model=null;
  let trial;try{trial=new Remote(here("./coach-v41-worker.mjs?role=gpu"),{type:"init",model},15000)}catch(e){this.disable("GPU worker unavailable: "+errorText(e));return}this.gpu=trial;
  this.trial=(async()=>{try{
   await trial.ready;
   await trial.run(f,Math.max(5000,Math.min(20000,ms*1.25)));
   const t=performance.now(),b=await trial.run(f,Math.max(3000,Math.min(15000,ms*.85))),gpuMs=performance.now()-t;
   if(this.gpu!==trial||this.state!=="calibrating")return;
   if(!compare(a,b)||gpuMs>ms*.85)throw Error("GPU failed waveform/speed gate");
   this.state="webgpu";this.cpuMs=ms;this.gpuMs=gpuMs;this.status("GPU qualified on one real decoder input",{cpuMs:ms,gpuMs});
  }catch(e){if(this.gpu===trial)this.disable("GPU skipped: "+errorText(e))}})();
 }
}
async function decoderMain(gpu){
 let session,ort;let chain=Promise.resolve();
 self.onmessage=({data:m})=>{chain=chain.then(async()=>{try{
  if(m.type==="init"){
   if(gpu){
    if(!navigator.gpu||!await navigator.gpu.requestAdapter())throw Error("GPU adapter unavailable");
    ort=await import("https://cdn.jsdelivr.net/npm/onnxruntime-web@1.20.1/dist/ort.webgpu.min.mjs");
    ort.env.wasm.numThreads=1;ort.env.wasm.wasmPaths="https://cdn.jsdelivr.net/npm/onnxruntime-web@1.20.1/dist/";
   }else{ort=await import("./vendor/ort/ort.wasm.min.mjs");ort.env.wasm.numThreads=m.threads;ort.env.wasm.wasmPaths=m.paths;}
   session=await ort.InferenceSession.create(m.model,{executionProviders:[gpu?"webgpu":"wasm"],graphOptimizationLevel:"disabled"});send({type:"ready"});
  }else if(m.type==="run"){
   const f=m.f,T=(d,t,s)=>new ort.Tensor(t,d,s);
   const res=await session.run({ids:T(f.ids,"int64",[1,f.Nd]),aln:T(f.aln,"float32",[1,f.Nd,f.T]),f0:T(f.f0,"float32",[1,2*f.T]),en:T(f.en,"float32",[1,2*f.T]),style:T(f.style,"float32",[1,128])});
   const audio=Float32Array.from(res.audio.data);if(!audio.length||!audio.every(Number.isFinite))throw Error("Invalid decoder audio");send({type:"audio",id:m.id,audio},[audio.buffer]);
  }
 }catch(e){send({type:"error",id:m.id,message:errorText(e)})}})};
}
function rootMain(allowGPU){
 let engine,py,proc,decoder,enLoaded=false,chain=Promise.resolve(),current=0;
 const PYODIDE="https://cdn.jsdelivr.net/pyodide/v0.26.4/full/";
 async function getFile(url,onBytes){
  let cache=null;try{cache=await caches.open("mithi-v1-edge-2")}catch{}
  const hit=cache&&await cache.match(url);if(hit){const buf=new Uint8Array(await hit.arrayBuffer());onBytes?.(-1);return buf}
  const r=await fetch(url);if(!r.ok)throw Error(url+": HTTP "+r.status);
  let body=r.body;if(onBytes)body=body.pipeThrough(new TransformStream({transform(c,ctl){onBytes(c.length);ctl.enqueue(c)}}));
  if(url.endsWith(".gz"))body=body.pipeThrough(new DecompressionStream("gzip"));
  const buf=new Uint8Array(await new Response(body).arrayBuffer());if(cache)try{await cache.put(url,new Response(buf))}catch{}return buf
 }
 async function loadEnglish(){if(enLoaded)return;const zip=await getFile(here("./mithi_en.zip"));py.unpackArchive(zip,"zip",{extractDir:"/py"});enLoaded=true}
 async function processText(text,lang,limit){for(let i=0;;i++)try{return JSON.parse(proc(text,lang,limit))}catch(e){if(!enLoaded&&i===0&&String(e).includes("_gold.json")){await loadEnglish();continue}throw e}}
 async function init(base,wanted){
  const t0=performance.now();
  const [ort,{MithiEngine},{EspeakG2P}]=await Promise.all([import("./vendor/ort/ort.wasm.min.mjs"),import("./engine.mjs"),import("./espeak_g2p.mjs")]);
  const threads=self.crossOriginIsolated?Math.max(2,Math.min(wanted||4,8))-1:1;
  const paths={mjs:here("./vendor/ort/ort-wasm-simd-threaded.mjs"),wasm:"https://cdn.jsdelivr.net/npm/onnxruntime-web@1.20.1/dist/ort-wasm-simd-threaded.wasm"};
  ort.env.wasm.numThreads=1;ort.env.wasm.wasmPaths=paths;
  const front=(async()=>{const [{default:createEspeak},{loadPyodide}]=await Promise.all([import("./vendor/espeak/espeak-ng.js"),import(PYODIDE+"pyodide.mjs")]);
   const [M,p,zip]=await Promise.all([createEspeak({locateFile:f=>here("./vendor/espeak/"+f)}),loadPyodide({indexURL:PYODIDE,packages:["regex"]}),getFile(here("./mithi_py.zip"))]);
   const es=new EspeakG2P(M);p.registerJsModule("mithi_js",{phonemize:(t,v)=>es.phonemize(t,v)});p.unpackArchive(zip,"zip",{extractDir:"/py"});return p})();
  // Attach failure observer immediately, while graph files are loading.
  front.catch(()=>{});
  const sessions={},files={sessions},so={executionProviders:["wasm"],graphOptimizationLevel:"disabled"};
  const GRAPHS=["bert","decoder","writer_kv","writer_mem","reader"],OTHER=["depth.bin.gz","spiece.model.gz","old2new.npy.gz"];
  const enable=allowGPU&&!!navigator.gpu&&(navigator.hardwareConcurrency||0)>=4&&(navigator.deviceMemory==null||navigator.deviceMemory>=4);
  send({type:"progress",stage:"Loading verified WASM model"});
  await Promise.all([...GRAPHS.map(async g=>{const b=await getFile(base+"onnx/"+g+".onnx.gz");if(g==="decoder"){decoder=new Decoder(b,threads,paths,enable);await decoder.cpu.ready}else sessions[g]=await ort.InferenceSession.create(b,so)}),...OTHER.map(async f=>{files[f.replace(".gz","")]=await getFile(base+"onnx/"+f)}),...["depth.json","voices.json","mithi.json"].map(async f=>{files[f]=JSON.parse(new TextDecoder().decode(await getFile(base+"onnx/"+f)))})]);
  py=await front;py.FS.mkdirTree("/model/indic_encoder");for(const f of ["spiece.model","old2new.npy"])py.FS.writeFile("/model/indic_encoder/"+f,files[f]);
  py.runPython('import sys; sys.path.insert(0, "/py")\nimport logging; logging.disable(logging.CRITICAL)\nimport mithi_tts.web as W; W.init("/model/indic_encoder")');proc=py.globals.get("W").process;
  engine=new MithiEngine(ort,files,{decoder:f=>decoder.run(f)});await engine.init();
  // Original worker's warmup, but ready is reported only when it finishes.
  const warm=(await processText("नमस्ते","hi",400))[0];await engine.synthPiece(warm,"hi","charvi",{});
  decoder.sample=null;decoder.status(enable?"WASM ready; optional GPU probe pending":"Optimized WASM (GPU unavailable or low resource device)");
  send({type:"ready",threads:1+threads,seconds:(performance.now()-t0)/1000,meta:engine.meta});
 }
 async function synth(m){
  if(current!==m.id)return;
  decoder.beforeRequest();
  const t=performance.now(),opts={...m.opts,...wide},stop=()=>current!==m.id;
  if(m.lang==="en"||/[A-Za-z]/.test(m.text))await loadEnglish();
  const pieces=await processText(m.text,m.lang,engine.meta.inference.max_phonemes_per_piece);
  if(stop())return;
  if(!pieces.length)throw Error("No text pieces");
  const est=.055*pieces.reduce((a,p)=>a+p.ids.length,0)/(opts.speed||1)+.15*(pieces.length-1);
  send({type:"plan",id:m.id,pieces:pieces.length,seconds:est});
  let samples=0,first=null,chunks=0,carry=null;
  const clock={start:null,audio:0};
  // Preserve engine's approved parallel chunk generation and carry behavior.
  let next=engine.startWriting(pieces[0],m.lang,m.voice,opts,stop);next.done.catch(()=>{});
  for(let i=0;i<pieces.length;i++){
   if(stop()){await next?.done;return}
   if(i>0)clock.audio+=.15;
   const W=next;
   const advance=W.done.then(()=>{next=i+1<pieces.length&&!stop()?engine.startWriting(pieces[i+1],m.lang,m.voice,opts,stop):null;next?.done.catch(()=>{})});
   advance.catch(()=>{});
   const r=await engine.synthPieceStreamParallel(pieces[i],m.lang,m.voice,opts,(audio,final,words)=>{if(stop())return;first??=(performance.now()-t)/1000;samples+=audio.length;chunks++;send({type:"chunk",id:m.id,piece:i,final,audio,words},[audio.buffer])},stop,clock,W,carry,i+1<pieces.length);
   await advance;if(!r||stop()){await next?.done;return}
   carry=r.carry||null;send({type:"profile",id:m.id,timing:r.timing,tokens:r.tokens,chunks:r.chunks});
  }
  send({type:"done",id:m.id,stats:{first,seconds:(performance.now()-t)/1000,audio:samples/24000,pieces:pieces.length,chunks}});
  decoder.afterRequest();
 }
 self.onmessage=({data:m})=>{
  if(m.type==="stop"){current=0;decoder?.beforeRequest();return}
  if(m.type==="synth"){current=m.id;decoder?.beforeRequest()}
  chain=chain.then(async()=>{try{if(m.type==="init")await init(m.base,m.threads);else if(m.type==="synth"&&current===m.id)await synth(m)}catch(e){if(m.type!=="synth"||current===m.id)send({type:"error",id:m.id,message:errorText(e)})}});
 };
}
const role=new URL(import.meta.url).searchParams.get("role");if(role==="gpu"||role==="cpu")decoderMain(role==="gpu");else rootMain(role!=="wasm");
