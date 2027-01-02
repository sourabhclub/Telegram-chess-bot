const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../index.html'),'utf8');
const between=(a,b)=>{const x=source.indexOf(a),y=source.indexOf(b,x);assert(x>=0&&y>x);return source.slice(x,y)};
function env({connected=false,active=true,ready='closed',reconnecting=true,online=true,cooldown=false}={}){
 let calls=[],now=10000;
 const socket={connected,active,io:{_readyState:ready,_reconnecting:reconnecting},disconnect(){calls.push('disconnect');this.active=false},connect(){calls.push('connect');this.active=true;this.io._readyState='opening'}};
 const c={socket,calls,v81CanRecover:()=>online,Date:{now:()=>now},v41SocketRetryAt:cooldown?20000:0,v41SocketConnect:()=>socket.connect(),advance:ms=>now+=ms};
 vm.createContext(c);vm.runInContext(between('let v42LastForegroundDial=','function v71Reconnect(){'),c);return c;
}
function resume(c){vm.runInContext('v42ForegroundReconnect()',c)}
test('foreground accelerates an existing disconnected backoff only once',()=>{const c=env();resume(c);resume(c);assert.deepEqual(c.calls,['disconnect','connect'])});
test('healthy connection not disturbed',()=>{const c=env({connected:true});resume(c);assert.deepEqual(c.calls,[])});
test('opening transport not restarted',()=>{const c=env({ready:'opening'});resume(c);assert.deepEqual(c.calls,[])});
test('cooldown and offline respected',()=>{for(const options of [{cooldown:true},{online:false}]){const c=env(options);resume(c);assert.deepEqual(c.calls,[])}});
test('not active or no scheduled backoff: normal reconnect path owns recovery',()=>{for(const options of [{active:false},{reconnecting:false}]){const c=env(options);resume(c);assert.deepEqual(c.calls,[])}});
test('scanner updates progress; no follow mode or automatic position increment',()=>{assert(!source.includes('rbFollow'));assert(source.includes("stage.classList.toggle('arena-review-running',active)"));assert(source.includes('analysisIndex===i&&'));assert(source.includes('function v6ToggleAuto(){v6StopReview()}'));assert(source.includes('analysisIndex=Math.max(0,Math.min(analysisIndex,analysisPositions.length-1))'));assert(!between('function v75BestLine(){','function v75ExplorePosition(){').includes('setTimeout'))});
test('spectator and completed preview hooks remain',()=>{assert(source.includes('last_completed'));assert(source.includes('arena_review'));assert(source.includes('spectator_rematch_ready')||/watch rematch/i.test(source));assert(source.includes('get_pgn'));});
