// Exercita os modulos ESM reais com apenas as bordas do navegador simuladas.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { resolve, dirname } from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

test('instrumentacao instala callback antes de pedir o quadro e mede somente o alvo', async () => {
  const source=await readFile(resolve('scripts/bench_review_browser.js'),'utf8');
  const calls=[];let callback;
  const video={currentTime:0,requestVideoFrameCallback(fn){calls.push('callback');callback=fn;return 1;},
    cancelVideoFrameCallback(){}};
  Object.defineProperty(video,'currentTime',{get(){return this._time??0;},set(value){calls.push('seek');this._time=value;}});
  const context=vm.createContext({performance:{now:()=>100},document:{visibilityState:'visible',hasFocus:()=>true},
    setTimeout,clearTimeout,Promise,console});
  new vm.Script(source).runInContext(context);
  const result=context.MovIAReviewProbe.seek(video,2,25);
  assert.deepEqual(calls,['callback','seek']);
  callback(101,{mediaTime:2.04,presentedFrames:8});
  callback(102,{mediaTime:2,presentedFrames:9});
  const sample=await result;
  assert.equal(sample.mediaTime,2);assert.equal(sample.presentedFrames,9);
});

test('instrumentacao captura antes de silenciar apenas a saida e drena blocos pendentes', async () => {
  const source=await readFile(resolve('scripts/bench_review_browser.js'),'utf8'),connections=[];
  class Node {constructor(name){this.name=name;} connect(target){connections.push([this.name,target.name]);return target;} disconnect(){}}
  let processor,gain;
  class Context {constructor(){this.destination=new Node('destino');this.sampleRate=48000;}
    createMediaElementSource(){return new Node('fonte');} createGain(){gain=new Node('ganho');gain.gain={value:1};return gain;}
    createScriptProcessor(){processor=new Node('captura');return processor;}
    async resume(){} }
  const context=vm.createContext({AudioContext:Context,Float32Array,performance:{now:()=>0},document:{},Promise});
  new vm.Script(source).runInContext(context);
  const video={muted:false,volume:1},probe=await context.MovIAReviewProbe.audio(video);
  assert.deepEqual(connections.slice(0,3),[['fonte','captura'],['captura','ganho'],['ganho','destino']]);
  assert.equal(video.muted,false);assert.equal(video.volume,1);assert.equal(gain.gain.value,0);
  const input={numberOfChannels:2,getChannelData:()=>new Float32Array([.25])};
  const output={numberOfChannels:2,getChannelData:()=>new Float32Array(1)};
  processor.onaudioprocess({inputBuffer:input,outputBuffer:output,playbackTime:1});
  const chunks=probe.stop();assert.equal(chunks.length,1);assert.equal(chunks[0].playbackTime,1);
});

test('instrumentacao declara captura indisponivel quando a API nativa falta', async () => {
  const source=await readFile(resolve('scripts/bench_review_browser.js'),'utf8');
  class Context {async resume(){} async close(){}}
  const context=vm.createContext({AudioContext:Context,performance:{now:()=>0},document:{},Promise});
  new vm.Script(source).runInContext(context);
  const result=await context.MovIAReviewProbe.audio({muted:false,volume:1});
  assert.equal(result.available,false);
  assert.match(result.reason,/indisponível/);
});

const STATIC = resolve('src/editor/ui/static');

/** Carrega o grafo ESM real, preservando os imports locais e sem mockar modulos do projeto. */
async function modules(globals = {}) {
  const context = vm.createContext({ console, URL, URLSearchParams, AbortController, Blob, Response, Headers, ReadableStream,
    setTimeout, clearTimeout, queueMicrotask, ...globals });
  const cache = new Map();
  const linker = (specifier,parent)=>moduleAt(resolve(dirname(parent.identifier),specifier));
  async function moduleAt(path) {
    if (cache.has(path)) return cache.get(path);
    const pending=readFile(path, 'utf8').then(source=>new vm.SourceTextModule(source, { context, identifier:path }));
    cache.set(path,pending);
    return pending;
  }
  return async (name) => {
    const mod = await moduleAt(resolve(STATIC, name));
    if(mod.status==='unlinked') await mod.link(linker);
    await mod.evaluate();
    return mod.namespace;
  };
}

test('abertura envia a versao exibida, resolucao e cursor com cookie', async () => {
  const calls = [];
  const load = await modules({ fetch: async (url, options) => {
    calls.push({ url, options });
    return new Response(JSON.stringify({ ok: true, data: { lease:'lease', first_frame:29,
      rate_num:30000, rate_den:1001, duration_s:12, width:640, height:360, audio:true } }),
      { status:200, headers:{'Content-Type':'application/json'} });
  }});
  const api = await load('api.js');
  const result = await api.openReview({ plan_sha256:'a', sources_fingerprint:'b', res:'1/2', t:'1.000000' });
  assert.equal(result.first_frame, 29);
  assert.equal(calls[0].url, '/api/review/open');
  assert.equal(calls[0].options.method, 'POST');
  assert.equal(calls[0].options.credentials, 'same-origin');
  assert.deepEqual(JSON.parse(calls[0].options.body), { plan_sha256:'a', sources_fingerprint:'b', res:'1/2', t:'1.000000' });
});

test('abertura com plano escolhido leva plan no corpo e sem plano o corpo e o da 2.3.0', async () => {
  const bodies = [];
  const load = await modules({ fetch: async (url, options) => {
    bodies.push(JSON.parse(options.body));
    return new Response(JSON.stringify({ ok: true, data: { lease:'lease', first_frame:0, rate_num:25, rate_den:1,
      duration_s:12, width:640, height:360, audio:false } }), { status:200 });
  }});
  const api = await load('api.js');
  const request = { plan_sha256:'a', sources_fingerprint:'b', res:'1/2', t:'1.000000' };
  await api.openReview(request);
  api.setPlan('plano-1');
  await api.openReview(request);
  api.setPlan(null);
  await api.openReview(request);
  assert.deepEqual(bodies, [request, { ...request, plan:'plano-1' }, request]);
  assert.deepEqual(Object.keys(bodies[1]), ['plan_sha256', 'sources_fingerprint', 'res', 't', 'plan']);
});

test('janela entrega indices e razao do servidor, sem transformar em fps arredondado', async () => {
  const load = await modules({ fetch: async () => new Response(new Uint8Array([1,2,3]),
    { status:200, headers:{'X-Editor-First-Frame':'149','X-Editor-End-Frame':'299',
      'X-Editor-Rate':'30000/1001','X-Editor-Cache':'hit'} }) });
  const api = await load('api.js');
  const item = await api.getReviewVideo('lease', 170);
  assert.equal(item.firstFrame,149);
  assert.equal(item.endFrame,299);
  assert.equal(item.rate.num,30000);
  assert.equal(item.rate.den,1001);
  assert.equal(item.cache,'hit');
  assert.deepEqual([...new Uint8Array(item.bytes)],[1,2,3]);
});

test('audio expoe metadados do priming e fluxo incremental; 204 indica silencio', async () => {
  let calls=0;
  const load = await modules({ fetch: async () => ++calls===1 ? new Response(new Uint8Array([4,5]),
    {status:200,headers:{'X-Editor-First-Frame':'29','X-Editor-Rate':'30000/1001',
      'X-Editor-Priming-Samples':'1024','X-Editor-Priming-Time-Base':'1/48000'}}) : new Response(null,{status:204}) });
  const api = await load('api.js');
  const item = await api.getReviewAudio('lease','0.967633');
  assert.equal(item.firstFrame,29);
  assert.equal(item.primingSamples,1024);
  assert.equal(item.primingTimeBase.den,48000);
  assert.equal(typeof item.body.getReader,'function');
  assert.equal(await api.getReviewAudio('lease','2'),null);
});

/** Superficie minima de MSE para observar filas, offsets e cancelamentos do modulo real. */
class FakeSourceBuffer extends EventTarget {
  constructor(kind) { super(); this.kind=kind; this.updating=false; this.timestampOffset=0; this.appends=[]; this.ranges=[]; this.removes=[]; }
  get buffered() { const ranges=this.ranges; return { length:ranges.length, start:i=>ranges[i][0], end:i=>ranges[i][1] }; }
  appendBuffer(bytes) {
    this.updating=true; this.appends.push({ bytes:[...new Uint8Array(bytes)], offset:this.timestampOffset });
    queueMicrotask(()=>{ this.updating=false; this.dispatchEvent(new Event('updateend')); });
  }
  remove(start,end) { this.updating=true; this.removes.push([start,end]); this.ranges=this.ranges.filter(([a,b])=>b<=start||a>=end);
    queueMicrotask(()=>{ this.updating=false; this.dispatchEvent(new Event('updateend')); }); }
  abort() { this.updating=false; }
}
class FakeMediaSource extends EventTarget {
  static instances=[];
  static isTypeSupported() { return true; }
  constructor() { super(); this.readyState='closed'; this.buffers=[]; FakeMediaSource.instances.push(this);
    queueMicrotask(()=>{this.readyState='open';this.dispatchEvent(new Event('sourceopen'));}); }
  addSourceBuffer(kind) { const buffer=new FakeSourceBuffer(kind); this.buffers.push(buffer);return buffer; }
  removeSourceBuffer(buffer) { this.buffers=this.buffers.filter(item=>item!==buffer); }
  endOfStream() { this.readyState='ended'; }
}
class FakeVideo extends EventTarget {
  constructor() { super();this.currentTime=0;this.paused=true;this.error=null;this.src=''; }
  play() { this.paused=false;this.dispatchEvent(new Event('playing'));return Promise.resolve(); }
  pause() {this.paused=true;this.dispatchEvent(new Event('pause'));}
  removeAttribute(name) {if(name==='src')this.src='';}
  load() {}
  requestVideoFrameCallback(callback) { queueMicrotask(()=>callback(0,{mediaTime:this.currentTime}));return 1; }
  cancelVideoFrameCallback() {}
}
const videoHeaders = (first,end) => ({'X-Editor-First-Frame':String(first),'X-Editor-End-Frame':String(end),
  'X-Editor-Rate':'30000/1001','X-Editor-Cache':'hit','X-Editor-Codec':'avc1.64001f'});
const audioHeaders = {'X-Editor-First-Frame':'29','X-Editor-Rate':'30000/1001',
  'X-Editor-Priming-Samples':'1024','X-Editor-Priming-Time-Base':'1/48000','X-Editor-Codec':'mp4a.40.2'};

test('MSE usa origem racional e aplica priming uma vez em audio continuo', async () => {
  FakeMediaSource.instances=[];
  const requests=[];
  const load=await modules({ MediaSource:FakeMediaSource, Event, EventTarget,
    URL:{createObjectURL:()=> 'blob:review', revokeObjectURL:()=>{}},
    fetch:async(url,opts)=>{
      requests.push({url,opts});
      if(url==='/api/review/open') return new Response(JSON.stringify({ok:true,data:{lease:'L',first_frame:29,
        rate_num:30000,rate_den:1001,duration_s:20,width:640,height:360,audio:true}}),{status:200});
      if(url.startsWith('/api/review/video')) return new Response(new Uint8Array([7,8]),{headers:videoHeaders(0,149)});
      if(url.startsWith('/api/review/audio')) return new Response(new ReadableStream({start(c){c.enqueue(new Uint8Array([9,10]));}}),{headers:audioHeaders});
      if(url==='/api/review/close')return new Response(JSON.stringify({ok:true,data:{closed:true}}));
      throw Error(url);
    }});
  const review=await load('review.js');const video=new FakeVideo();
  const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0.967633);
  const buffers=FakeMediaSource.instances.at(-1).buffers;
  const v=buffers.find(x=>x.kind.startsWith('video/'));const a=buffers.find(x=>x.kind.startsWith('audio/'));
  assert.equal(v.appends[0].offset,0);
  assert.equal(a.appends[0].offset,29*1001/30000-1024/48000);
  assert.equal(requests.filter(x=>x.url.startsWith('/api/review/audio')).length,1);
  await controller.dispose();
});

/** Respostas binarias e envelope para cenarios do controlador MSE. */
function reviewServer({audio=false,status=null}={}) {
  const calls=[];
  async function fetch(url,options) {
    calls.push({url,options});
    if(url.startsWith('/api/review/status')) {
      // Padrao: nada a preparar, entao a consulta de estado do controlador roda uma vez e para.
      const params=Object.fromEntries(new URL(url,'http://local').searchParams);
      return new Response(JSON.stringify({ok:true,data:status?status(params):{resolution:'1/2',total:4,ready:0,
        ranges:[],preparing:false,measuring:false}}));
    }
    if(url==='/api/review/open')return new Response(JSON.stringify({ok:true,data:{lease:'L',first_frame:0,
      rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio}}));
    if(url.startsWith('/api/review/video')) {
      const frame=Number(new URL(url,'http://local').searchParams.get('frame'));
      const first=Math.floor(frame/125)*125;
      return new Response(new Uint8Array([first/125+1]),{headers:{...videoHeaders(first,first+125),'X-Editor-Rate':'25'}});
    }
    if(url.startsWith('/api/review/audio')) return new Response(new ReadableStream({start(c){c.enqueue(new Uint8Array([9]));}}),
      {headers:{...audioHeaders,'X-Editor-First-Frame':'0','X-Editor-Rate':'25'}});
    if(url==='/api/review/close')return new Response(JSON.stringify({ok:true,data:{closed:true}}));
    throw Error(url);
  }
  return {calls,fetch};
}
function browserGlobals(fetch) {
  return {MediaSource:FakeMediaSource,Event,EventTarget,DOMException,
    URL:{createObjectURL:()=> 'blob:review',revokeObjectURL:()=>{}},fetch};
}

test('inicializa as duas trilhas antes do primeiro append em qualquer ordem de chegada', async t => {
  for(const delayed of ['video','audio']) await t.test(`${delayed} responde depois`,async()=>{
    FakeMediaSource.instances=[];const server=reviewServer({audio:true});let release;
    const fetch=async(url,opts)=>{
      if(url.startsWith(`/api/review/${delayed}?`))return new Promise(resolve=>{
        release=async()=>resolve(await server.fetch(url,opts));
      });
      return server.fetch(url,opts);
    };
    class StrictMediaSource extends FakeMediaSource {
      addSourceBuffer(kind) {
        if(this.buffers.some(buffer=>buffer.appends.length))
          throw new DOMException('trilha criada depois da inicializacao','QuotaExceededError');
        return super.addSourceBuffer(kind);
      }
    }
    const load=await modules({...browserGlobals(fetch),MediaSource:StrictMediaSource});
    const review=await load('review.js'),video=new FakeVideo(),controller=review.createReviewPlayer({video});
    const opening=controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    opening.catch(()=>{});
    try {
      for(let i=0;i<20 && (!release || !FakeMediaSource.instances.at(-1)?.buffers.length);i++)await new Promise(setImmediate);
      const first=FakeMediaSource.instances.at(-1).buffers[0];
      assert.ok(first);await new Promise(setImmediate);
      assert.equal(first.appends.length,0,'nenhuma trilha deve ser inicializada antes da outra estar criada');
      await release();await opening;
      const buffers=FakeMediaSource.instances.at(-1).buffers;
      assert.equal(buffers.length,2);
      assert.equal(buffers.every(buffer=>buffer.appends.length>0),true);
    } finally {await controller.dispose();}
  });
});

test('lease pausada renova e bfcache fecha por keepalive e abre lease nova', async () => {
  const server=reviewServer();const events=new EventTarget();const timers=new Map();let nextTimer=0,opens=0;
  const fetch=async(url,options)=>{
    if(url==='/api/review/heartbeat') {server.calls.push({url,options});return new Response(JSON.stringify({data:{active:true}}));}
    if(url==='/api/review/open') {
      const response=await server.fetch(url,options), data=await response.json();data.data.lease=`L${++opens}`;
      return new Response(JSON.stringify(data));
    }
    return server.fetch(url,options);
  };
  const globals={...browserGlobals(fetch),addEventListener:events.addEventListener.bind(events),
    removeEventListener:events.removeEventListener.bind(events),
    setTimeout:fn=>{const id=++nextTimer;timers.set(id,fn);return id;},clearTimeout:id=>timers.delete(id)};
  const load=await modules(globals), review=await load('review.js');
  const video=new FakeVideo(), controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  assert.equal(timers.size,1);
  const heartbeat=[...timers.values()][0];timers.clear();await heartbeat();
  assert.equal(JSON.parse(server.calls.find(call=>call.url==='/api/review/heartbeat').options.body).lease,'L1');
  const hide=new Event('pagehide');Object.defineProperty(hide,'persisted',{value:true});events.dispatchEvent(hide);
  const closing=server.calls.find(call=>call.url==='/api/review/close');
  assert.equal(closing.options.keepalive,true);
  const show=new Event('pageshow');Object.defineProperty(show,'persisted',{value:true});events.dispatchEvent(show);
  for(let i=0;i<30&&opens<2;i++)await new Promise(setImmediate);
  assert.equal(opens,2);
  await controller.release();
});

test('revisitar regiao em buffer nao pede janela nem extrai quadro novamente', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();
  const load=await modules(browserGlobals(server.fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];buffer.ranges=[[0,5]];
  // Phase 9, passo 5: a busca informa o cursor ao servidor pela consulta de estado (A3), que nao e pedido de janela.
  const windows=()=>server.calls.filter(c=>c.url.startsWith('/api/review/video')||c.url.startsWith('/api/review/audio')).length;
  const before=windows();
  await controller.seek(2);
  assert.equal(video.currentTime,2);
  assert.equal(windows(),before);
  assert.equal(server.calls.some(c=>c.url.startsWith('/api/frame')),false);
  await controller.dispose();
});

test('pausa e retomada mantem a mesma requisicao de audio', async () => {
  FakeMediaSource.instances=[];const server=reviewServer({audio:true});
  const load=await modules(browserGlobals(server.fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  await controller.play();controller.pause();await controller.play();
  assert.equal(server.calls.filter(c=>c.url.startsWith('/api/review/audio')).length,1);
  await controller.dispose();
});

test('nova origem de audio reinicia parser parcial antes de mudar offset', async () => {
  FakeMediaSource.instances=[];const server=reviewServer({audio:true});
  const fetch=async(url,opts)=>{
    if(url.startsWith('/api/review/audio')) {
      server.calls.push({url,options:opts});
      const frame=Math.floor(Number(new URL(url,'http://local').searchParams.get('t'))*25);
      return new Response(new ReadableStream({start(c){c.enqueue(new Uint8Array([9]));}}),
        {headers:{...audioHeaders,'X-Editor-First-Frame':String(frame),'X-Editor-Rate':'25'}});
    }
    return server.fetch(url,opts);
  };
  // O parser nativo pode conservar um fragmento incompleto após updateend e remove().
  class PartialBuffer extends FakeSourceBuffer {
    set timestampOffset(value) {
      if(this.partial)throw new DOMException('fragmento incompleto','InvalidStateError');
      this._offset=value;
    }
    get timestampOffset(){return this._offset;}
    appendBuffer(bytes){super.appendBuffer(bytes);if(this.kind.startsWith('audio/'))this.partial=true;}
    abort(){super.abort();this.partial=false;this.resets=(this.resets||0)+1;}
  }
  class PartialMediaSource extends FakeMediaSource {
    addSourceBuffer(kind){const buffer=new PartialBuffer(kind);this.buffers.push(buffer);return buffer;}
  }
  const load=await modules({...browserGlobals(fetch),MediaSource:PartialMediaSource});
  const review=await load('review.js'),video=new FakeVideo(),states=[];
  const controller=review.createReviewPlayer({video,onStatus:s=>states.push(s.kind)});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    const audio=FakeMediaSource.instances.at(-1).buffers.find(b=>b.kind.startsWith('audio/'));
    audio.ranges=[[0,2]];
    await controller.seek(6);
    for(let i=0;i<30&&audio.appends.length<2&&!states.includes('error');i++)await new Promise(setImmediate);
    assert.equal(audio.resets,1);
    assert.equal(audio.appends.length,2);
    assert.equal(audio.appends[1].offset,6-1024/48000);
    assert.equal(states.includes('error'),false);
  } finally {await controller.dispose();}
});

test('somente busca vigente apresenta quadro quando respostas chegam fora de ordem', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();let releaseOld;
  const fetch=async(url,opts)=>{
    if(url.startsWith('/api/review/video') && new URL(url,'http://local').searchParams.get('frame')==='250') {
      server.calls.push({url,options:opts});
      return new Promise(resolve=>{releaseOld=()=>resolve(new Response(new Uint8Array([3]),{headers:{...videoHeaders(250,375),'X-Editor-Rate':'25'}}));});
    }
    return server.fetch(url,opts);
  };
  const load=await modules(browserGlobals(fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  const old=controller.seek(10).catch(error=>error);
  await Promise.resolve();
  await controller.seek(15);
  releaseOld();const oldResult=await old;
  assert.equal(oldResult.name,'AbortError');
  assert.equal(video.currentTime,15);
  const appends=FakeMediaSource.instances.at(-1).buffers[0].appends;
  assert.equal(appends.some(item=>item.bytes[0]===3),false);
  await controller.dispose();
});

test('playback prepara a janela seguinte ao atravessar cada emenda', async () => {
  // Passo 8c (so o SourceBuffer do teste muda, as asserções são as de antes): a presenca de uma janela vem do buffer real, entao
  // o falso precisa registrar o que anexa (`RangedMediaSource`); com `ranges` sempre vazio nenhuma janela estaria "presente".
  FakeMediaSource.instances=[];const server=reviewServer();
  const load=await modules({...browserGlobals(server.fetch),MediaSource:RangedMediaSource});const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  await controller.play();
  for(let i=0;i<10 && !server.calls.some(c=>c.url.includes('frame=125'));i++) await new Promise(setImmediate);
  assert.equal(server.calls.some(c=>c.url.includes('frame=125')),true);
  for(let i=0;i<5;i++) await new Promise(setImmediate);
  video.currentTime=5.1;video.dispatchEvent(new Event('timeupdate'));
  for(let i=0;i<10 && !server.calls.some(c=>c.url.includes('frame=250'));i++) await new Promise(setImmediate);
  assert.equal(server.calls.some(c=>c.url.includes('frame=250')),true);
  await controller.dispose();
});

test('ao mudar de janela libera video anterior da memoria e mantem arquivo reutilizavel', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();
  const load=await modules(browserGlobals(server.fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  await controller.play();
  for(let i=0;i<10 && !server.calls.some(c=>c.url.includes('frame=125'));i++) await new Promise(setImmediate);
  for(let i=0;i<5;i++) await new Promise(setImmediate);
  controller.pause();
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];buffer.ranges=[[0,5],[5,10]];
  await controller.seek(7);
  assert.equal(buffer.removes.some(([start,end])=>start===0&&end===5),true);
  assert.equal(video.currentTime,7);
  await controller.dispose();
});

/** DOM minimo para executar o bootstrap real e verificar o seletor de preferencias. */
class FakeElement extends EventTarget {
  constructor(tag='div') { super();this.tagName=tag.toUpperCase();this.children=[];this.dataset={};this.style={};
    this.attributes={};this.hidden=false;this.value='';this.clientWidth=640;this.clientHeight=400;
    this.classList={add(){},remove(){},toggle(){}}; }
  append(...items) {this.children.push(...items);}
  replaceChildren(...items) {this.children=[...items];}
  setAttribute(key,value) {this.attributes[key]=String(value);}
  getAttribute(key) {return this.attributes[key]??null;}
  removeAttribute(key) {delete this.attributes[key];}
  querySelectorAll(selector) {return selector==='input' ? this.children.flatMap(child=>child.children.filter(item=>item.tagName==='INPUT')) : [];}
  querySelector() {return null;}
  getContext() {return new Proxy({}, {get:(_target,key)=>key==='createPattern'?()=>({setTransform(){}}):()=>{}});}
  closest() {return null;}
  focus() {}
}
function bootstrapGlobals(cookie, plan=null) {
  const nodes=new Map();
  const calls=[];
  const video=new FakeVideo();video.volume=1;video.muted=false;video.getAttribute=()=>null;
  nodes.set('video',video);
  const document=new FakeElement('document');document.documentElement=new FakeElement('html');document.cookie=cookie;
  document.getElementById=id=>{if(!nodes.has(id))nodes.set(id,new FakeElement());return nodes.get(id);};
  document.createElement=tag=>new FakeElement(tag);document.createElementNS=(_namespace,tag)=>new FakeElement(tag);
  document.querySelectorAll=()=>[];document.querySelector=()=>null;
  const window=new FakeElement('window');window.matchMedia=()=>({matches:false,addEventListener(){}});
  const fetch=async url=>{
    calls.push(url);
    if(url==='/api/state')return new Response(JSON.stringify({ok:true,data:{workdir_name:'Teste',preferences_id:'a'.repeat(64),
      resolutions:['full','1/2','1/3','1/4'],state:plan?'ready':'loading',error:null,plan,approval:null}}));
    if(url==='/api/review/open')return new Response(JSON.stringify({ok:true,data:{lease:'L',first_frame:0,
      rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:false}}));
    if(url.startsWith('/api/review/video'))return new Response(new Uint8Array([1]),
      {headers:{...videoHeaders(0,125),'X-Editor-Rate':'25'}});
    if(url==='/api/review/close')return new Response(JSON.stringify({ok:true,data:{closed:true}}));
    if(url.startsWith('/api/frame'))return new Response(new Uint8Array([1]));
    if(url.startsWith('/api/source/frame'))return new Response(new Uint8Array([1]));
    throw Error(url);
  };
  return {document,window,nodes,calls,globals:{document,window,fetch,Event,EventTarget,DOMException,
    URL:{createObjectURL:()=> 'blob:review',revokeObjectURL:()=>{}},
    MediaSource:FakeMediaSource,ResizeObserver:class{observe(){}},DOMMatrix:class{scale(){return this;}},
    getComputedStyle:()=>({getPropertyValue:()=>''}),
    requestAnimationFrame:()=>1,cancelAnimationFrame:()=>{},performance:{now:()=>0},
    setTimeout:()=>1,clearTimeout:()=>{},CSS:{escape:String}}};
}

test('bootstrap real restaura preferencia antes do seletor e usa meio por padrao', async () => {
  for(const [saved,expected] of [[null,'1/2'],['invalida','1/2'],['full','full']]) {
    const cookie=saved===null?'':`editor-ui-pref-${'a'.repeat(64)}-res=${saved}`;
    const env=bootstrapGlobals(cookie);const load=await modules(env.globals);
    await load('app.js');
    for(let i=0;i<10 && !env.nodes.get('res-group')?.children.length;i++)await new Promise(setImmediate);
    const inputs=env.nodes.get('res-group').querySelectorAll('input');
    assert.equal(inputs.find(input=>input.checked)?.value,expected);
  }
});

test('bootstrap com montagem pronta usa revisao MSE e nao extrai JPEG', async () => {
  FakeMediaSource.instances=[];
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,
    segments:[],layers:[],sources:[]};
  const env=bootstrapGlobals('',plan);const load=await modules(env.globals);
  await load('app.js');
  for(let i=0;i<20 && !env.calls.includes('/api/review/open');i++)await new Promise(setImmediate);
  assert.equal(env.calls.includes('/api/review/open'),true);
  assert.equal(env.calls.some(url=>url.startsWith('/api/frame')),false);
});

/** Mantém módulos reais e só substitui o DOM, MSE e HTTP nas transições de contexto. */
async function playerContextScenario({deferOpen=()=>false,deferAhead=false,configure=()=>{}}={}) {
  FakeMediaSource.instances=[];
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,segments:[],layers:[],sources:[]};
  const env=bootstrapGlobals('',plan),original=env.globals.fetch,opens=[],closes=[],pending=[],ahead=[];
  let serial=0;
  env.globals.fetch=async(url,options)=>{
    if(url==='/api/review/open') {
      const body=JSON.parse(options.body),lease=`L${++serial}`;
      opens.push({body,lease});
      const response=()=>new Response(JSON.stringify({ok:true,data:{lease,first_frame:Math.floor(Number(body.t)*25),
        rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:false}}));
      if(deferOpen(body,serial))return new Promise(resolve=>pending.push(()=>resolve(response())));
      return response();
    }
    if(url==='/api/review/close') {closes.push(JSON.parse(options.body).lease);
      return new Response(JSON.stringify({ok:true,data:{closed:true}}));}
    if(url.startsWith('/api/review/video')) {
      if(deferAhead && new URL(url,'http://local').searchParams.get('priority')==='ahead') {
        return new Promise(resolve=>ahead.push(()=>resolve(new Response(JSON.stringify({ok:false,error:{code:'PLAN_INVALID',
          message:'O plano mudou. Aguarde a atualização.'}}),{status:409}))));
      }
      const frame=Number(new URL(url,'http://local').searchParams.get('frame')),first=Math.floor(frame/125)*125;
      return new Response(new Uint8Array([1]),{headers:{...videoHeaders(first,first+125),'X-Editor-Rate':'25'}});
    }
    return original(url,options);
  };
  configure(env);
  const load=await modules(env.globals);await load('app.js');
  for(let i=0;i<30;i++)await new Promise(setImmediate);
  return {env,opens,closes,pending,ahead,load,player:await load('player.js'),store:await load('store.js')};
}

test('mudanca de contexto reabre revisao em play e pausa preservando cursor e intencao', async t=>{
  for(const playing of [false,true])for(const kind of ['resolucao','plano','fontes'])
    await t.test(`${kind} ${playing?'tocando':'pausado'}`,async()=>{
      const s=await playerContextScenario(),{player,store,env,opens,closes}=s;
      player.scrubTo(3);for(let i=0;i<20;i++)await new Promise(setImmediate);
      if(playing){player.play();for(let i=0;i<20;i++)await new Promise(setImmediate);}
      const oldCount=opens.length,oldLease=opens.at(-1).lease,at=store.state.cursor;
      assert.equal(store.state.playing,playing);
      if(kind==='resolucao')player.setResolution('full');
      else {store.state.plan={...store.state.plan,...(kind==='plano'?{plan_sha256:'novo'}:{sources_fingerprint:'novas'})};player.reloadForPlan();}
      for(let i=0;i<35;i++)await new Promise(setImmediate);
      assert.equal(opens.length,oldCount+1);
      const body=opens.at(-1).body;
      assert.equal(body.res,kind==='resolucao'?'full':'1/2');
      assert.equal(body.plan_sha256,kind==='plano'?'novo':'a');
      assert.equal(body.sources_fingerprint,kind==='fontes'?'novas':'b');
      assert.equal(closes.filter(lease=>lease===oldLease).length,1);
      assert.equal(store.state.playing,playing);assert.equal(store.state.cursor,at);
      assert.equal(env.nodes.get('video').paused,!playing);
    });
});

test('mudancas rapidas invalidam abertura e callback anteriores sem reativar contexto obsoleto', async()=>{
  const s=await playerContextScenario({deferOpen:(_body,n)=>n===2}),{player,store,env,opens,closes,pending}=s;
  const video=env.nodes.get('video'),callbacks=[];
  video.requestVideoFrameCallback=fn=>{callbacks.push(fn);return callbacks.length;};
  player.scrubTo(3);for(let i=0;i<20;i++)await new Promise(setImmediate);
  assert.ok(callbacks.length);const oldCallback=callbacks.at(-1);
  player.play();for(let i=0;i<20;i++)await new Promise(setImmediate);
  player.setResolution('full');for(let i=0;i<20;i++)await new Promise(setImmediate);
  assert.equal(pending.length,1);
  player.setResolution('1/3');for(let i=0;i<25;i++)await new Promise(setImmediate);
  assert.equal(opens.at(-1).body.res,'1/3');
  pending[0]();for(let i=0;i<25;i++)await new Promise(setImmediate);
  store.state.cursor=7;oldCallback(0,{mediaTime:3});
  assert.equal(store.state.cursor,7);
  assert.equal(store.state.res,'1/3');assert.equal(store.state.playing,true);
  assert.equal(closes.includes(opens[1].lease),true);
  assert.equal(closes.includes(opens.at(-1).lease),false);
});

test('prefetch de versao antiga aguarda novo plano sem perder intencao ou repetir em loop', async()=>{
  const {player,store,opens,ahead}=await playerContextScenario({deferAhead:true});
  player.play();for(let i=0;i<30&&!ahead.length;i++)await new Promise(setImmediate);
  assert.equal(ahead.length,1);ahead[0]();for(let i=0;i<30;i++)await new Promise(setImmediate);
  assert.equal(store.state.playing,true);
  assert.equal(ahead.length,1);
  store.state.plan={...store.state.plan,plan_sha256:'novo'};player.reloadForPlan();
  for(let i=0;i<35;i++)await new Promise(setImmediate);
  assert.equal(opens.at(-1).body.plan_sha256,'novo');assert.equal(store.state.playing,true);
});

test('erro de prefetch cancelado nao marca versao vigente como obsoleta', async()=>{
  FakeMediaSource.instances=[];const server=reviewServer(),pending=[];
  const fetch=async(url,options)=>{
    if(url.startsWith('/api/review/video')&&new URL(url,'http://local').searchParams.get('priority')==='ahead')
      return new Promise(resolve=>pending.push(()=>resolve(new Response(JSON.stringify({ok:false,error:{
        code:'PLAN_INVALID',message:'O plano mudou. Aguarde a atualização.'}}),{status:409}))));
    if(url==='/api/review/cancel')return new Response(JSON.stringify({ok:true,data:{cancelled:true}}));
    return server.fetch(url,options);
  };
  const load=await modules(browserGlobals(fetch)),review=await load('review.js'),video=new FakeVideo(),statuses=[];
  const controller=review.createReviewPlayer({video,onStatus:s=>statuses.push(s.kind)});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    await controller.play();for(let i=0;i<20&&!pending.length;i++)await new Promise(setImmediate);
    assert.equal(pending.length,1);
    await controller.seek(2);for(let i=0;i<20&&pending.length<2;i++)await new Promise(setImmediate);
    assert.equal(pending.length,2);pending[0]();for(let i=0;i<20;i++)await new Promise(setImmediate);
    assert.equal(statuses.includes('version-change'),false);
    assert.equal(statuses.includes('error'),false);
  } finally {await controller.dispose();}
});

test('janela adiantada mantida na fila de vaga do servidor nao gera erro e a busca a abandona e cancela', async()=>{
  // A4 (phase 9): sem vaga de FFmpeg o servidor segura o pedido adiantado em vez de responder erro; o navegador
  // espera sem mensagem e sem parar o play, e a busca fecha a conexao (o servidor libera a vaga) e avisa o cancelamento.
  FakeMediaSource.instances=[];const server=reviewServer(),signals=[],cancels=[];
  const fetch=async(url,options)=>{
    if(url.startsWith('/api/review/video')&&new URL(url,'http://local').searchParams.get('priority')==='ahead')
      return new Promise((_resolve,reject)=>{
        signals.push(options.signal);
        options.signal.addEventListener('abort',()=>reject(new DOMException('Cancelado','AbortError')),{once:true});
      });
    if(url==='/api/review/cancel'){cancels.push(JSON.parse(options.body));
      return new Response(JSON.stringify({ok:true,data:{cancelled:true}}));}
    return server.fetch(url,options);
  };
  const load=await modules(browserGlobals(fetch)),review=await load('review.js'),video=new FakeVideo(),statuses=[];
  const controller=review.createReviewPlayer({video,onStatus:s=>statuses.push(s.kind)});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    await controller.play();for(let i=0;i<20&&!signals.length;i++)await new Promise(setImmediate);
    assert.equal(signals.length,1);
    for(let i=0;i<30;i++)await new Promise(setImmediate);
    assert.equal(statuses.includes('error'),false);
    assert.equal(video.paused,false);
    assert.equal(signals[0].aborted,false);
    await controller.seek(2);for(let i=0;i<20;i++)await new Promise(setImmediate);
    assert.equal(signals[0].aborted,true);
    assert.deepEqual(cancels,[{lease:'L',frame:'125'}]);
    assert.equal(statuses.includes('error'),false);
  } finally {await controller.dispose();}
});

test('heartbeat de versao invalida aguarda estado novo sem perder play ou pausa', async t=>{
  for(const playing of [false,true])for(const field of ['plan_sha256','sources_fingerprint'])
    await t.test(`${field} ${playing?'play':'pausa'}`,async()=>{
      const timers=[],calls=[];
      const s=await playerContextScenario({configure(env){
        env.globals.setTimeout=(fn,ms)=>{const timer={fn,ms,cancelled:false};timers.push(timer);return timer;};
        env.globals.clearTimeout=timer=>{if(timer)timer.cancelled=true;};
        const original=env.globals.fetch;env.globals.fetch=async(url,options)=>{
          if(url==='/api/review/heartbeat'){calls.push(url);return new Response(JSON.stringify({ok:false,error:{
            code:'PLAN_INVALID',message:'O plano mudou.'}}),{status:409});}
          return original(url,options);
        };
      }});
      if(playing){s.player.play();for(let i=0;i<20;i++)await new Promise(setImmediate);}
      const cursor=s.store.state.cursor,timer=timers.find(x=>x.ms===30000&&!x.cancelled);assert.ok(timer);
      await timer.fn();for(let i=0;i<15;i++)await new Promise(setImmediate);
      assert.equal(s.store.state.playing,playing);assert.equal(s.env.nodes.get('video').paused,!playing);
      assert.equal(s.env.nodes.get('player-error').hidden,true);
      assert.equal(s.store.state.cursor,cursor);assert.equal(calls.length,1);
      assert.equal(timers.filter(x=>x.ms===30000&&!x.cancelled&&x!==timer).length,0);
      s.store.state.plan={...s.store.state.plan,[field]:'novo'};s.player.reloadForPlan();
      for(let i=0;i<30;i++)await new Promise(setImmediate);
      assert.equal(s.opens.at(-1).body[field],'novo');assert.equal(s.store.state.playing,playing);
    });
});

test('heartbeat recusado por sessao invalida permanece fatal', async()=>{
  const timers=[];const s=await playerContextScenario({configure(env){
    env.globals.setTimeout=(fn,ms)=>{const timer={fn,ms,cancelled:false};timers.push(timer);return timer;};
    env.globals.clearTimeout=timer=>{if(timer)timer.cancelled=true;};const original=env.globals.fetch;
    env.globals.fetch=async(url,options)=>url==='/api/review/heartbeat' ?
      new Response(JSON.stringify({ok:false,error:{code:'UI_TOKEN_INVALID',message:'Sessão inválida.'}}),{status:401}):original(url,options);
  }});
  s.player.play();for(let i=0;i<15;i++)await new Promise(setImmediate);
  await timers.find(x=>x.ms===30000&&!x.cancelled).fn();for(let i=0;i<10;i++)await new Promise(setImmediate);
  assert.equal(s.store.state.playing,false);assert.equal(s.env.nodes.get('player-error').hidden,false);
});

test('falha de rede no heartbeat continua fatal', async()=>{
  const timers=[];const s=await playerContextScenario({configure(env){
    env.globals.setTimeout=(fn,ms)=>{const timer={fn,ms,cancelled:false};timers.push(timer);return timer;};
    env.globals.clearTimeout=timer=>{if(timer)timer.cancelled=true;};const original=env.globals.fetch;
    env.globals.fetch=(url,options)=>url==='/api/review/heartbeat'?Promise.reject(new TypeError('rede')):original(url,options);
  }});
  s.player.play();for(let i=0;i<15;i++)await new Promise(setImmediate);
  await timers.find(x=>x.ms===30000&&!x.cancelled).fn();for(let i=0;i<10;i++)await new Promise(setImmediate);
  assert.equal(s.store.state.playing,false);assert.equal(s.env.nodes.get('player-error').hidden,false);
});

test('conflito de aprovacao fora da abertura de review continua fatal', async()=>{
  const timers=[];const s=await playerContextScenario({configure(env){
    env.globals.setTimeout=(fn,ms)=>{const timer={fn,ms,cancelled:false};timers.push(timer);return timer;};
    env.globals.clearTimeout=timer=>{if(timer)timer.cancelled=true;};const original=env.globals.fetch;
    env.globals.fetch=(url,options)=>url==='/api/review/heartbeat'?
      Promise.resolve(new Response(JSON.stringify({ok:false,error:{code:'APPROVAL_PLAN_CHANGED',message:'inválido'}}),{status:409})):original(url,options);
  }});
  s.player.play();for(let i=0;i<15;i++)await new Promise(setImmediate);
  await timers.find(x=>x.ms===30000&&!x.cancelled).fn();for(let i=0;i<10;i++)await new Promise(setImmediate);
  assert.equal(s.store.state.playing,false);assert.equal(s.env.nodes.get('player-error').hidden,false);
});

test('heartbeat antigo nao muda estado depois de nova abertura', async()=>{
  const timers=[];let rejectHeartbeat;
  const s=await playerContextScenario({configure(env){
    env.globals.setTimeout=(fn,ms)=>{const timer={fn,ms,cancelled:false};timers.push(timer);return timer;};
    env.globals.clearTimeout=timer=>{if(timer)timer.cancelled=true;};const original=env.globals.fetch;
    env.globals.fetch=(url,options)=>url==='/api/review/heartbeat'?
      new Promise(resolve=>{rejectHeartbeat=()=>resolve(new Response(JSON.stringify({ok:false,error:{code:'UI_TOKEN_INVALID',message:'expirou'}}),{status:401}));}):original(url,options);
  }});
  s.player.play();for(let i=0;i<15;i++)await new Promise(setImmediate);
  const request=timers.find(x=>x.ms===30000&&!x.cancelled).fn();for(let i=0;i<5;i++)await new Promise(setImmediate);
  s.player.setResolution('full');for(let i=0;i<25;i++)await new Promise(setImmediate);
  rejectHeartbeat();await request;for(let i=0;i<10;i++)await new Promise(setImmediate);
  assert.equal(s.store.state.playing,true);assert.equal(s.opens.at(-1).body.res,'full');
  assert.equal(s.env.nodes.get('player-error').hidden,true);
});

test('estado pronto da mesma versao libera espera uma vez; invalido confirmado pausa', async t=>{
  for(const valid of [true,false])await t.test(valid?'mesma versao pronta':'plano invalido',async()=>{
    const timers=[];const s=await playerContextScenario({configure(env){
      env.globals.setTimeout=(fn,ms)=>{const timer={fn,ms,cancelled:false};timers.push(timer);return timer;};
      env.globals.clearTimeout=timer=>{if(timer)timer.cancelled=true;};const original=env.globals.fetch;
      env.globals.fetch=(url,options)=>url==='/api/review/heartbeat'?
        Promise.resolve(new Response(JSON.stringify({ok:false,error:{code:'PLAN_INVALID',message:'aguarde'}}),{status:409})):original(url,options);
    }});
    s.player.play();for(let i=0;i<15;i++)await new Promise(setImmediate);
    await timers.find(x=>x.ms===30000&&!x.cancelled).fn();for(let i=0;i<10;i++)await new Promise(setImmediate);
    const prior=s.opens.length;
    if(valid){s.store.emit('status');for(let i=0;i<10;i++)await new Promise(setImmediate);
      assert.equal(s.opens.length,prior);await (await s.load('reload.js')).refreshNow();}
    else {s.store.state.status='invalid';s.store.emit('status');}
    for(let i=0;i<30;i++)await new Promise(setImmediate);
    assert.equal(s.store.state.playing,valid);
    if(valid){assert.equal(s.opens.length,prior+1);s.store.emit('status');for(let i=0;i<15;i++)await new Promise(setImmediate);
      assert.equal(s.opens.length,prior+1);
      const renewed=timers.findLast(x=>x.ms===30000&&!x.cancelled);assert.ok(renewed);
      await renewed.fn();await (await s.load('reload.js')).refreshNow();for(let i=0;i<25;i++)await new Promise(setImmediate);
      assert.equal(s.opens.length,prior+2);}
    else assert.equal(s.env.nodes.get('player-error').hidden,false);
  });
});

test('409 repetido apos revalidacao nao abre em loop para o mesmo contexto', async()=>{
  const timers=[];let failOpen=false,attempts=0;
  const s=await playerContextScenario({configure(env){
    env.globals.setTimeout=(fn,ms)=>{const timer={fn,ms,cancelled:false};timers.push(timer);return timer;};
    env.globals.clearTimeout=timer=>{if(timer)timer.cancelled=true;};const original=env.globals.fetch;
    env.globals.fetch=(url,options)=>{
      if(url==='/api/review/heartbeat')return Promise.resolve(new Response(JSON.stringify({ok:false,error:{code:'PLAN_INVALID',message:'aguarde'}}),{status:409}));
      if(url==='/api/review/open'&&failOpen){attempts++;return Promise.resolve(new Response(JSON.stringify({ok:false,error:{code:'APPROVAL_PLAN_CHANGED',message:'aguarde'}}),{status:409}));}
      return original(url,options);
    };
  }});
  s.player.play();for(let i=0;i<15;i++)await new Promise(setImmediate);
  await timers.find(x=>x.ms===30000&&!x.cancelled).fn();failOpen=true;
  const reload=await s.load('reload.js');
  for(let j=0;j<3;j++){await reload.refreshNow();for(let i=0;i<20;i++)await new Promise(setImmediate);}
  assert.equal(attempts,1);assert.equal(s.store.state.playing,true);
  failOpen=false;s.store.state.plan={...s.store.state.plan,plan_sha256:'novo'};s.player.reloadForPlan();
  for(let i=0;i<30;i++)await new Promise(setImmediate);
  assert.equal(s.opens.at(-1).body.plan_sha256,'novo');assert.equal(s.store.state.playing,true);
});

test('abertura e busca de versao anterior aguardam estado novo sem erro fatal', async t=>{
  for(const channel of ['abertura','video'])await t.test(channel,async()=>{
    let fail=false;const s=await playerContextScenario({configure(env){const original=env.globals.fetch;
      env.globals.fetch=async(url,options)=>{
        const foreground=url.startsWith('/api/review/video')&&new URL(url,'http://local').searchParams.get('priority')!=='ahead';
        if(fail&&((channel==='abertura'&&url==='/api/review/open')||(channel==='video'&&foreground))) {
          fail=false;return new Response(JSON.stringify({ok:false,error:{code:channel==='abertura'?'APPROVAL_PLAN_CHANGED':'PLAN_INVALID',
            message:'O plano mudou.'}}),{status:409});
        }
        return original(url,options);
      };}});
    if(channel==='abertura'){s.player.play();for(let i=0;i<15;i++)await new Promise(setImmediate);fail=true;s.player.setResolution('full');}
    else {fail=true;s.player.scrubTo(6);}
    for(let i=0;i<30;i++)await new Promise(setImmediate);
    assert.equal(s.env.nodes.get('player-error').hidden,true);
    assert.equal(s.store.state.playing,channel==='abertura');
    s.store.state.plan={...s.store.state.plan,plan_sha256:'novo'};s.player.reloadForPlan();
    for(let i=0;i<30;i++)await new Promise(setImmediate);
    assert.equal(s.opens.at(-1).body.plan_sha256,'novo');assert.equal(s.store.state.playing,channel==='abertura');
  });
});

test('reinicio de audio de versao antiga aguarda estado e falha real continua fatal', async t=>{
  for(const stale of [true,false])await t.test(stale?'versao':'encoder',async()=>{
    FakeMediaSource.instances=[];const server=reviewServer({audio:true});let count=0;
    const fetch=async(url,options)=>{
      if(url.startsWith('/api/review/audio')&&++count===2)return new Response(JSON.stringify({ok:false,error:{
        code:stale?'PLAN_INVALID':'PLAYBACK_FAILED',message:'Falhou.'}}),{status:stale?409:500});
      return server.fetch(url,options);
    };
    const load=await modules(browserGlobals(fetch)),review=await load('review.js'),video=new FakeVideo(),states=[];
    const controller=review.createReviewPlayer({video,onStatus:s=>states.push(s.kind)});
    try {await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
      const audio=FakeMediaSource.instances.at(-1).buffers.find(b=>b.kind.startsWith('audio/'));audio.ranges=[[0,2]];
      await controller.seek(6);for(let i=0;i<30;i++)await new Promise(setImmediate);
      assert.equal(states.includes(stale?'version-change':'error'),true);
      assert.equal(states.includes(stale?'error':'version-change'),false);
    } finally {await controller.dispose();}
  });
});

test('quadro NTSC apresentado em microssegundos atualiza timecode e anuncio pelo indice exato', async () => {
  FakeMediaSource.instances=[];
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:29.97003,duration_s:20,
    segments:[],layers:[],sources:[]};
  const env=bootstrapGlobals('',plan),originalFetch=env.globals.fetch;
  env.globals.fetch=async(url,options)=>{
    if(url==='/api/review/open')return new Response(JSON.stringify({ok:true,data:{lease:'L',first_frame:0,
      rate_num:30000,rate_den:1001,duration_s:20,width:640,height:360,audio:false}}));
    if(url.startsWith('/api/review/video'))return new Response(new Uint8Array([1]),{headers:videoHeaders(0,150)});
    return originalFetch(url,options);
  };
  const video=env.nodes.get('video');
  video.requestVideoFrameCallback=callback=>{
    queueMicrotask(()=>callback(0,{mediaTime:Math.floor(video.currentTime*1e6)/1e6}));return 1;
  };
  const load=await modules(env.globals);await load('app.js');
  for(let i=0;i<20 && !FakeMediaSource.instances.at(-1)?.buffers.length;i++)await new Promise(setImmediate);
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  const player=await load('player.js');player.stepFrame(1);
  for(let i=0;i<20 && !(video.currentTime>0);i++)await new Promise(setImmediate);
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  assert.equal(Math.floor(video.currentTime*1e6)/1e6,0.033366);
  assert.equal(env.nodes.get('tc-current').textContent,'00:00:00:01');
  assert.equal(env.nodes.get('tl-canvas').getAttribute('aria-valuetext'),'00:00:00:01');
  player.stepFrame(1);
  for(let i=0;i<20 && video.currentTime<0.06;i++)await new Promise(setImmediate);
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  assert.equal(env.nodes.get('tc-current').textContent,'00:00:00:02');
  assert.equal(env.nodes.get('tl-canvas').getAttribute('aria-valuetext'),'00:00:00:02');
  const timecode=await load('timecode.js');
  assert.equal(timecode.timecode(0.033366,30000/1001),'00:00:00:00');
});

test('trocar para Fonte preserva a rota legada da fonte', async () => {
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,
    segments:[],layers:[],sources:[{id:'fonte',kind:'video',duration_s:20,frame_rate:25,available:true,uses:[]}]};
  const env=bootstrapGlobals('',plan);const load=await modules(env.globals);
  await load('app.js');
  for(let i=0;i<20 && !env.calls.some(url=>url.startsWith('/api/review/video'));i++)await new Promise(setImmediate);
  const store=await load('store.js');
  store.enterContext('source','fonte',0);
  for(let i=0;i<20 && !env.calls.some(url=>url.startsWith('/api/source/frame'));i++)await new Promise(setImmediate);
  assert.equal(env.calls.some(url=>url.startsWith('/api/source/frame')),true);
});

test('retorno a montagem avisa quando a versao ficou indisponivel na Fonte', async () => {
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,
    segments:[],layers:[],sources:[{id:'fonte',kind:'video',duration_s:20,frame_rate:25,available:true,uses:[]}]};
  const env=bootstrapGlobals('',plan);const load=await modules(env.globals);await load('app.js');
  for(let i=0;i<20&&!env.calls.some(url=>url.startsWith('/api/review/video'));i++)await new Promise(setImmediate);
  const store=await load('store.js');store.enterContext('source','fonte',0);
  store.state.status='outdated';store.emit('status');store.enterContext('assembly',null,0);
  assert.equal(env.nodes.get('player-error').hidden,false);
  assert.match(env.nodes.get('player-error-text').textContent,/versão da montagem está indisponível/);
});

test('erro real de busca troca preparo pelo numero de regioes prontas e mantem mensagem segura', async () => {
  FakeMediaSource.instances=[];
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,segments:[],layers:[],sources:[]};
  const env=bootstrapGlobals('',plan),originalFetch=env.globals.fetch;
  env.globals.fetch=async(url,options)=>{
    if(url.startsWith('/api/review/video')&&Number(new URL(url,'http://local').searchParams.get('frame'))>=125)
      return new Response(JSON.stringify({ok:false,error:{code:'ARGUMENT_INVALID',message:'Quadro inválido.'}}),{status:400});
    return originalFetch(url,options);
  };
  const load=await modules(env.globals);await load('app.js');
  for(let i=0;i<20&&!env.calls.some(url=>url.startsWith('/api/review/video'));i++)await new Promise(setImmediate);
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  const player=await load('player.js');player.scrubTo(10);
  for(let i=0;i<20&&env.nodes.get('player-error').hidden;i++)await new Promise(setImmediate);
  assert.equal(env.nodes.get('player-error').hidden,false);
  assert.equal(env.nodes.get('player-error-text').textContent,'Quadro inválido.');
  assert.equal(env.nodes.get('review-status').hidden,false);
  assert.equal(env.nodes.get('review-status').textContent,'Trechos preparados: 1');
});

test('erro na abertura sem trecho pronto oculta indicador de preparo', async () => {
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,segments:[],layers:[],sources:[]};
  const env=bootstrapGlobals('',plan),originalFetch=env.globals.fetch;
  env.globals.fetch=async(url,options)=>url==='/api/review/open' ?
    new Response(JSON.stringify({ok:false,error:{code:'PLAYBACK_FAILED',message:'Plano indisponível.'}}),{status:500}) :
    originalFetch(url,options);
  const load=await modules(env.globals);await load('app.js');
  for(let i=0;i<20&&env.nodes.get('player-error-text').textContent!=='Plano indisponível.';i++)await new Promise(setImmediate);
  assert.equal(env.nodes.get('player-error').hidden,false);
  assert.equal(env.nodes.get('player-error-text').textContent,'Plano indisponível.');
  assert.equal(env.nodes.get('review-status').hidden,true);
});

test('plano invalido na abertura fica fatal apos confirmacao do poll', async()=>{
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,segments:[],layers:[],sources:[]};
  const env=bootstrapGlobals('',plan),original=env.globals.fetch;let invalid=false;
  env.globals.fetch=async(url,options)=>{
    if(url==='/api/review/open')return new Response(JSON.stringify({ok:false,error:{code:'PLAN_INVALID',message:'Plano indisponível.'}}),{status:409});
    if(url==='/api/state'&&invalid){const response=await original(url,options),value=await response.json();
      value.data.state='invalid';value.data.error={code:'PLAN_INVALID',message:'Plano indisponível.'};return new Response(JSON.stringify(value));}
    return original(url,options);
  };
  const load=await modules(env.globals);await load('app.js');
  for(let i=0;i<20;i++)await new Promise(setImmediate);
  assert.equal(env.nodes.get('player-error').hidden,true);
  invalid=true;await (await load('reload.js')).refreshNow();for(let i=0;i<15;i++)await new Promise(setImmediate);
  assert.equal(env.nodes.get('player-error').hidden,false);
  assert.equal(env.nodes.get('review-status').hidden,true);
});

test('erro assincrono de audio conserva regioes prontas e anuncia erro sem preparo pendente', async () => {
  FakeMediaSource.instances=[];let failAudio;
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,segments:[],layers:[],sources:[]};
  const env=bootstrapGlobals('',plan),originalFetch=env.globals.fetch;
  env.globals.fetch=async(url,options)=>{
    if(url==='/api/review/open')return new Response(JSON.stringify({ok:true,data:{lease:'L',first_frame:0,
      rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:true}}));
    if(url.startsWith('/api/review/audio'))return new Response(new ReadableStream({start(controller){
      controller.enqueue(new Uint8Array([9]));failAudio=()=>controller.error(new Error('falha de transporte'));
    }}),{headers:{...audioHeaders,'X-Editor-First-Frame':'0','X-Editor-Rate':'25'}});
    return originalFetch(url,options);
  };
  const load=await modules(env.globals);await load('app.js');
  for(let i=0;i<20&&(!failAudio||env.nodes.get('review-status').textContent!=='Trechos preparados: 1');i++)await new Promise(setImmediate);
  assert.ok(failAudio);failAudio();
  for(let i=0;i<20&&env.nodes.get('player-error').hidden;i++)await new Promise(setImmediate);
  assert.equal(env.nodes.get('player-error').hidden,false);
  assert.equal(env.nodes.get('player-error-text').textContent,'Não foi possível reproduzir o áudio. (áudio: Error)',
    'a mensagem diz a etapa e o nome do erro, nunca a mensagem dele');
  assert.equal(env.nodes.get('review-status').textContent,'Trechos preparados: 1');
});

test('busca para trecho sem audio remove trilha anterior e nao bloqueia video', async () => {
  FakeMediaSource.instances=[];const server=reviewServer({audio:true});let audioCalls=0;
  const fetch=async(url,opts)=>{
    if(url.startsWith('/api/review/audio') && ++audioCalls===2){server.calls.push({url,options:opts});return new Response(null,{status:204});}
    return server.fetch(url,opts);
  };
  const load=await modules(browserGlobals(fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  await controller.seek(6);
  for(let i=0;i<20 && audioCalls<2;i++)await new Promise(setImmediate);
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  assert.equal(audioCalls,2);
  assert.equal(FakeMediaSource.instances.at(-1).buffers.some(x=>x.kind.startsWith('audio/')),false);
  assert.equal(video.currentTime,6);
  await controller.dispose();
});

test('ao voltar do trecho silencioso, nova sessao cria audio e video antes dos dados', async () => {
  FakeMediaSource.instances=[];const server=reviewServer({audio:true});let audioCalls=0;
  const fetch=async(url,opts)=>{
    if(url==='/api/review/open') {
      const response=await server.fetch(url,opts),data=await response.json();
      data.data.first_frame=Math.floor(Number(JSON.parse(opts.body).t)*25);
      return new Response(JSON.stringify(data));
    }
    if(url.startsWith('/api/review/audio') && ++audioCalls===1) {
      server.calls.push({url,options:opts});return new Response(null,{status:204});
    }
    return server.fetch(url,opts);
  };
  class StrictMediaSource extends FakeMediaSource {
    addSourceBuffer(kind) {
      if(this.buffers.some(buffer=>buffer.appends.length))throw new DOMException('trilha tardia','QuotaExceededError');
      return super.addSourceBuffer(kind);
    }
  }
  const load=await modules({...browserGlobals(fetch),MediaSource:StrictMediaSource}),review=await load('review.js');
  const video=new FakeVideo(),controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},6);
  assert.equal(FakeMediaSource.instances.at(-1).buffers.length,1);
  await controller.seek(0);
  assert.equal(FakeMediaSource.instances.length,2);
  assert.equal(FakeMediaSource.instances.at(-1).buffers.length,2);
  assert.equal(video.currentTime,0);
  await controller.dispose();
});

test('reabrir para audio anterior conserva lease velha ate a nova e mantem cache disponivel', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();let opens=0;
  const fetch=async(url,opts)=>{
    if(url==='/api/review/open') {
      const response=await server.fetch(url,opts),data=await response.json();
      data.data.lease=`L${++opens}`;data.data.audio=opens>1;
      data.data.first_frame=Math.floor(Number(JSON.parse(opts.body).t)*25);
      return new Response(JSON.stringify(data));
    }
    if(url.startsWith('/api/review/audio')) {
      server.calls.push({url,options:opts});
      return new Response(new ReadableStream({start(c){c.enqueue(new Uint8Array([9]));}}),
        {headers:{...audioHeaders,'X-Editor-First-Frame':'0','X-Editor-Rate':'25'}});
    }
    return server.fetch(url,opts);
  };
  class StrictMediaSource extends FakeMediaSource {
    addSourceBuffer(kind) {
      if(this.buffers.some(buffer=>buffer.appends.length))throw new DOMException('trilha tardia','QuotaExceededError');
      return super.addSourceBuffer(kind);
    }
  }
  const load=await modules({...browserGlobals(fetch),MediaSource:StrictMediaSource}),review=await load('review.js');
  const video=new FakeVideo(),controller=review.createReviewPlayer({video});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},6);
    await controller.seek(0);
    assert.equal(opens,2);
    const secondOpen=server.calls.findIndex((call,index)=>call.url==='/api/review/open' && index>0);
    const firstClose=server.calls.findIndex(call=>call.url==='/api/review/close' && JSON.parse(call.options.body).lease==='L1');
    assert.ok(secondOpen>=0 && firstClose>secondOpen);
    assert.equal(FakeMediaSource.instances.at(-1).buffers.length,2);
  } finally {await controller.dispose();}
});

test('cancelar durante troca de lease fecha tambem a lease nova', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();let opens=0,releaseClose;
  const fetch=async(url,opts)=>{
    if(url==='/api/review/open') {
      const response=await server.fetch(url,opts),data=await response.json();
      data.data.lease=`L${++opens}`;data.data.audio=opens>1;
      data.data.first_frame=Math.floor(Number(JSON.parse(opts.body).t)*25);
      return new Response(JSON.stringify(data));
    }
    if(url==='/api/review/close' && JSON.parse(opts.body).lease==='L1') {
      server.calls.push({url,options:opts});
      return new Promise(resolve=>{releaseClose=()=>resolve(new Response(JSON.stringify({ok:true,data:{closed:true}})));});
    }
    return server.fetch(url,opts);
  };
  const load=await modules(browserGlobals(fetch)),review=await load('review.js');
  const controller=review.createReviewPlayer({video:new FakeVideo()});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},6);
    const pending=controller.seek(0).catch(error=>error);
    for(let i=0;i<20&&!releaseClose;i++)await new Promise(setImmediate);
    assert.ok(releaseClose);
    await controller.dispose();releaseClose();await pending;
    assert.equal(server.calls.some(call=>call.url==='/api/review/close' && JSON.parse(call.options.body).lease==='L2'),true);
  } finally {releaseClose?.();await controller.dispose();}
});

test('audio nao avanca sem janela de video preparada', async () => {
  FakeMediaSource.instances=[];let resolveVideo,reads=0,finishRead;
  const audioReader={read(){reads++;if(reads<=3)return Promise.resolve({done:false,value:new Uint8Array([9])});
      return new Promise(resolve=>{finishRead=resolve;});},
    cancel(){finishRead?.({done:true});return Promise.resolve();},releaseLock(){}};
  const fetch=async(url)=>{
    if(url==='/api/review/open')return new Response(JSON.stringify({ok:true,data:{lease:'L',first_frame:0,
      rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:true}}));
    if(url.startsWith('/api/review/video'))return new Promise(resolve=>{resolveVideo=()=>resolve(new Response(new Uint8Array([1]),
      {headers:{...videoHeaders(0,125),'X-Editor-Rate':'25'}}));});
    if(url.startsWith('/api/review/audio'))return {status:200,ok:true,headers:new Headers({...audioHeaders,
      'X-Editor-First-Frame':'0','X-Editor-Rate':'25'}),body:{getReader:()=>audioReader}};
    if(url==='/api/review/close')return new Response(JSON.stringify({ok:true,data:{closed:true}}));
    throw Error(url);
  };
  const load=await modules(browserGlobals(fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  const opening=controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  for(let i=0;i<10 && reads===0;i++)await new Promise(setImmediate);
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  assert.equal(reads,1);
  resolveVideo();await opening;await controller.dispose();
});

test('quadro vizinho nao encerra preparacao ate callback do quadro solicitado', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();
  const load=await modules(browserGlobals(server.fetch));const review=await load('review.js');
  const video=new FakeVideo();let callback;video.requestVideoFrameCallback=fn=>{callback=fn;return 1;};
  const states=[],frames=[];const controller=review.createReviewPlayer({video,onStatus:s=>states.push(s.kind),onFrame:t=>frames.push(t)});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  callback(0,{mediaTime:1/25});
  assert.equal(states.includes('ready'),false);assert.deepEqual(frames,[]);
  callback(0,{mediaTime:0});
  assert.equal(states.at(-1),'ready');assert.deepEqual(frames,[0]);
  await controller.dispose();
});

test('callback antigo nao apresenta quadro depois de outra busca', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();
  const load=await modules(browserGlobals(server.fetch));const review=await load('review.js');
  const video=new FakeVideo(),callbacks=[];video.requestVideoFrameCallback=fn=>{callbacks.push(fn);return callbacks.length;};
  const frames=[];const controller=review.createReviewPlayer({video,onFrame:t=>frames.push(t)});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  await controller.seek(6);
  callbacks[0](0,{mediaTime:0});assert.deepEqual(frames,[]);
  callbacks.at(-1)(0,{mediaTime:6});assert.deepEqual(frames,[6]);
  await controller.release();
});

test('ultima janela silenciosa encerra o MediaSource para permitir ended', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();
  const load=await modules(browserGlobals(server.fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  await controller.seek(19);
  for(let i=0;i<5;i++)await new Promise(setImmediate);
  assert.equal(FakeMediaSource.instances.at(-1).readyState,'ended');
  await controller.dispose();
});

test('busca apos encerramento reabre vinculo e apresenta o quadro pedido', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();
  const fetch=async(url,options)=>{
    if(url==='/api/review/open' && server.calls.some(c=>c.url==='/api/review/open')) {
      server.calls.push({url,options});const frame=Math.floor(Number(JSON.parse(options.body).t)*25);
      return new Response(JSON.stringify({ok:true,data:{lease:'nova',first_frame:frame,
        rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:false}}));
    }
    return server.fetch(url,options);
  };
  const load=await modules(browserGlobals(fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  await controller.seek(19);for(let i=0;i<5;i++)await new Promise(setImmediate);
  assert.equal(FakeMediaSource.instances.at(-1).readyState,'ended');
  await controller.seek(2);
  assert.equal(video.currentTime,2);
  assert.equal(server.calls.filter(c=>c.url==='/api/review/open').length,2);
  assert.equal(server.calls.filter(c=>c.url==='/api/review/close').length,1);
  await controller.dispose();
});

test('busca e play durante a reabertura interna esperam a sessao nova em vez de falhar', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();let releaseOpen=null;
  const fetch=async(url,options)=>{
    if(url==='/api/review/open' && server.calls.some(c=>c.url==='/api/review/open')) {
      server.calls.push({url,options});const frame=Math.floor(Number(JSON.parse(options.body).t)*25);
      await new Promise(resolve=>{releaseOpen=resolve;});
      return new Response(JSON.stringify({ok:true,data:{lease:'nova',first_frame:frame,
        rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:false}}));
    }
    return server.fetch(url,options);
  };
  const load=await modules(browserGlobals(fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    await controller.seek(19);for(let i=0;i<5;i++)await new Promise(setImmediate);
    assert.equal(FakeMediaSource.instances.at(-1).readyState,'ended');
    // A busca depois do fim reabre o vinculo; a segunda busca e o play chegam enquanto a sessao esta nula.
    const reopening=controller.seek(2);
    for(let i=0;i<20&&!releaseOpen;i++)await new Promise(setImmediate);
    assert.ok(releaseOpen);
    assert.equal(controller.hasSession(),true);
    const next=controller.seek(3),playing=controller.play();
    releaseOpen();
    await Promise.all([reopening,next,playing]);
    assert.equal(video.currentTime,3);
    assert.equal(server.calls.filter(c=>c.url==='/api/review/open').length,2);
  } finally {releaseOpen?.();await controller.dispose();}
});

test('busca que chega com a primeira janela da reabertura em curso nao a cancela', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();let reopened=false,releaseWindow=null;
  const fetch=async(url,options)=>{
    if(url==='/api/review/open' && server.calls.some(c=>c.url==='/api/review/open')) {
      server.calls.push({url,options});reopened=true;const frame=Math.floor(Number(JSON.parse(options.body).t)*25);
      return new Response(JSON.stringify({ok:true,data:{lease:'nova',first_frame:frame,
        rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:false}}));
    }
    // A primeira janela depois da reabertura fica presa: a sessao nova ja existe, a reabertura ainda nao terminou.
    if(url.startsWith('/api/review/video') && reopened && !releaseWindow) {
      await new Promise(resolve=>{releaseWindow=resolve;});
    }
    return server.fetch(url,options);
  };
  const load=await modules(browserGlobals(fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    await controller.seek(19);for(let i=0;i<5;i++)await new Promise(setImmediate);
    assert.equal(FakeMediaSource.instances.at(-1).readyState,'ended');
    const reopening=controller.seek(2);
    for(let i=0;i<40&&!releaseWindow;i++)await new Promise(setImmediate);
    assert.ok(releaseWindow);
    const next=controller.seek(3);
    for(let i=0;i<5;i++)await new Promise(setImmediate);
    releaseWindow();
    await Promise.all([reopening,next]);
    assert.equal(controller.hasSession(),true);
    assert.equal(video.currentTime,3);
    assert.equal(server.calls.filter(c=>c.url==='/api/review/open').length,2);
  } finally {releaseWindow?.();await controller.dispose();}
});

test('reabertura interna que falha libera o player para abrir revisao nova no tentar de novo', async () => {
  FakeMediaSource.instances=[];
  const plan={plan_sha256:'a',sources_fingerprint:'b',frame_rate:25,duration_s:20,segments:[],layers:[],sources:[]};
  const env=bootstrapGlobals('',plan),server=reviewServer();let opens=0;
  env.globals.fetch=async(url,options)=>{
    if(url==='/api/review/open' && ++opens===2)
      return new Response(JSON.stringify({ok:false,error:{code:'PLAYBACK_FAILED',message:'Plano indisponível.'}}),{status:500});
    if(url==='/api/review/open') {
      const frame=Math.floor(Number(JSON.parse(options.body).t)*25);
      return new Response(JSON.stringify({ok:true,data:{lease:`L${opens}`,first_frame:frame,
        rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:false}}));
    }
    if(url.startsWith('/api/state'))return new Response(JSON.stringify({ok:true,data:{workdir_name:'Teste',preferences_id:'a'.repeat(64),
      resolutions:['full','1/2','1/3','1/4'],state:'ready',error:null,plan,approval:null}}));
    return server.fetch(url,options);
  };
  const settle=async(done)=>{for(let i=0;i<40&&!done();i++)await new Promise(setImmediate);};
  const load=await modules(env.globals);await load('app.js');
  await settle(()=>opens===1&&FakeMediaSource.instances.length===1);
  const player=await load('player.js');
  player.scrubTo(19);await settle(()=>FakeMediaSource.instances.at(-1).readyState==='ended');
  assert.equal(FakeMediaSource.instances.at(-1).readyState,'ended');
  // A busca depois do fim reabre o vinculo, e essa reabertura falha: a revisao fica sem sessao.
  player.scrubTo(2);await settle(()=>!env.nodes.get('player-error').hidden);
  assert.equal(env.nodes.get('player-error').hidden,false);
  assert.equal(env.nodes.get('player-error-text').textContent,'Plano indisponível.');
  env.nodes.get('player-retry').dispatchEvent(new Event('click'));
  await settle(()=>opens===3&&env.nodes.get('player-error').hidden);
  for(let i=0;i<10;i++)await new Promise(setImmediate);
  assert.equal(opens,3);
  assert.equal(env.nodes.get('player-error').hidden,true);
});

test('append que termina depois de outra busca nao conserva janela obsoleta', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();
  const load=await modules(browserGlobals(server.fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];let finish;
  const original=buffer.appendBuffer.bind(buffer);
  buffer.appendBuffer=bytes=>{
    if(new Uint8Array(bytes)[0]!==3)return original(bytes);
    buffer.updating=true;buffer.ranges=[[10,15]];
    finish=()=>{buffer.updating=false;buffer.dispatchEvent(new Event('updateend'));};
  };
  const old=controller.seek(10).catch(error=>error);
  for(let i=0;i<20&&!finish;i++)await new Promise(setImmediate);
  assert.ok(finish);
  const next=controller.seek(15);finish();
  await old;await next;
  assert.equal(buffer.removes.some(([start,end])=>start===10&&end===15),true);
  assert.equal(video.currentTime,15);
  await controller.dispose();
});

test('quota descarta buffer anterior ao cursor e tenta novamente', async () => {
  FakeMediaSource.instances=[];const server=reviewServer();
  const load=await modules(browserGlobals(server.fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];buffer.ranges=[[0,5]];video.currentTime=7;
  const original=buffer.appendBuffer.bind(buffer);let attempted=false;
  buffer.appendBuffer=bytes=>{if(!attempted){attempted=true;throw new DOMException('cheio','QuotaExceededError');}original(bytes);};
  await controller.seek(10);
  assert.ok(buffer.removes.some(([start,end])=>start===0&&end>0&&end<7));
  assert.equal(video.currentTime,10);
  await controller.dispose();
});

test('erro do SourceBuffer falha com mensagem segura e libera URL da sessao', async () => {
  FakeMediaSource.instances=[];const server=reviewServer(),revoked=[];
  const globals=browserGlobals(server.fetch);globals.URL.revokeObjectURL=url=>revoked.push(url);
  const original=FakeSourceBuffer.prototype.appendBuffer;
  FakeSourceBuffer.prototype.appendBuffer=function(){this.updating=true;queueMicrotask(()=>{
    this.updating=false;this.dispatchEvent(new Event('error'));});};
  try {
    const load=await modules(globals);const review=await load('review.js');const video=new FakeVideo();
    const controller=review.createReviewPlayer({video});
    await assert.rejects(controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0),/Falha ao processar mídia/);
    assert.deepEqual(revoked,['blob:review']);
    assert.equal(server.calls.some(call=>call.url==='/api/review/close'),true);
    await controller.release();
  } finally {FakeSourceBuffer.prototype.appendBuffer=original;}
});

test('audio encerrado antes do video libera a trilha somente na sua borda', async () => {
  FakeMediaSource.instances=[];let finish, reads=0;
  const reader={read(){return ++reads===1?Promise.resolve({done:false,value:new Uint8Array([9])}):
      new Promise(resolve=>{finish=()=>resolve({done:true});});},cancel(){finish?.();return Promise.resolve();},releaseLock(){}};
  const server=reviewServer({audio:true});
  const fetch=async(url,opts)=>url.startsWith('/api/review/audio') ?
    {status:200,ok:true,headers:new Headers({...audioHeaders,'X-Editor-First-Frame':'0','X-Editor-Rate':'25'}),
      body:{getReader:()=>reader}} : server.fetch(url,opts);
  const load=await modules(browserGlobals(fetch));const review=await load('review.js');
  const video=new FakeVideo();const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
  const media=FakeMediaSource.instances.at(-1),audio=media.buffers.find(b=>b.kind.startsWith('audio/'));
  audio.ranges=[[0,3]];
  for(let i=0;i<10&&!finish;i++)await new Promise(setImmediate);
  finish();for(let i=0;i<5;i++)await new Promise(setImmediate);
  video.currentTime=2;video.dispatchEvent(new Event('timeupdate'));
  assert.equal(media.buffers.includes(audio),true);
  video.currentTime=3;video.dispatchEvent(new Event('timeupdate'));
  assert.equal(media.buffers.includes(audio),false);
  assert.equal(media.readyState,'open');
  await controller.release();
});

// --- Contrato da instrumentacao da linha de base da Phase 9 (scripts/bench_review_browser.js) ---

/** Carrega a instrumentacao real num contexto com somente as bordas do navegador que cada caso simula. */
async function probeWith(globals = {}) {
  const source = await readFile(resolve('scripts/bench_review_browser.js'), 'utf8');
  const context = vm.createContext({ performance: { now: () => 0 }, document: { visibilityState: 'visible', hasFocus: () => true },
    setTimeout, clearTimeout, Promise, console, Event, EventTarget, Float32Array, ...globals });
  new vm.Script(source).runInContext(context);
  return { probe: context.MovIAReviewProbe, context };
}

/** Copia estrutural para comparar valores criados no contexto do vm, cujos prototipos sao de outro realm. */
const plain = value => JSON.parse(JSON.stringify(value));

/** Elemento de video simulado: EventTarget com as propriedades que o navegador reinicia no carregamento. */
function fakeVideo(extra = {}) {
  const video = new EventTarget();
  Object.assign(video, { playbackRate: 1, defaultPlaybackRate: 1, currentTime: 0, paused: true, buffered: { length: 0 },
    getVideoPlaybackQuality: () => ({ totalVideoFrames: 0, droppedVideoFrames: 0 }),
    requestVideoFrameCallback: () => 1, cancelVideoFrameCallback() {} }, extra);
  return video;
}

test('velocidade da medicao sobrevive ao carregamento do elemento e conta cada reaplicacao', async () => {
  const { probe } = await probeWith();
  const video = fakeVideo();
  const handle = probe.speed(video, 2);
  assert.equal(video.playbackRate, 2);
  assert.equal(video.defaultPlaybackRate, 2);  // o carregamento do elemento repoe playbackRate a partir deste valor
  assert.equal(handle.reapplied(), 0);
  video.playbackRate = 1;  // o que o navegador faz ao trocar video.src
  video.dispatchEvent(new Event('loadstart'));
  assert.equal(video.playbackRate, 2);
  assert.equal(handle.reapplied(), 1);
  video.dispatchEvent(new Event('ratechange'));  // evento da propria reaplicacao: sem laco e sem nova contagem
  assert.equal(handle.reapplied(), 1);
  handle.stop();
  video.playbackRate = 1;
  video.dispatchEvent(new Event('loadstart'));
  assert.equal(video.playbackRate, 1);
  assert.throws(() => probe.speed(video, 0), /inválida/);
});

test('audio silencioso mantem o pipeline do elemento sem capturar PCM', async () => {
  const connections = [];
  class Node { constructor(name) { this.name = name; } connect(target) { connections.push([this.name, target.name]); return target; } disconnect() {} }
  let gain;
  class Context { constructor() { this.destination = new Node('destino'); this.sampleRate = 48000; }
    createMediaElementSource() { return new Node('fonte'); } createGain() { gain = new Node('ganho'); gain.gain = { value: 1 }; return gain; }
    createScriptProcessor() { throw new Error('nao deve capturar'); } async resume() {} }
  const { probe } = await probeWith({ AudioContext: Context });
  const video = { muted: false, volume: 1 };
  const result = await probe.audio(video, { capture: false });
  assert.equal(result.available, true);
  assert.equal(result.mechanism, 'MediaElementSource->Gain0');
  assert.deepEqual(connections.slice(0, 2), [['fonte', 'ganho'], ['ganho', 'destino']]);
  assert.equal(gain.gain.value, 0);
  assert.equal(video.muted, false);
  assert.equal(video.volume, 1);
});

test('observador da interface registra cada mudanca de erro, estado e carregamento exibida', async () => {
  const elements = { '#player-error': { hidden: true, textContent: '' }, '#review-status': { hidden: true, textContent: '' } };
  let callback;
  class Observer { constructor(fn) { callback = fn; this.targets = []; } observe(target) { this.targets.push(target); } disconnect() { this.stopped = true; } }
  let clock = 10;
  const { probe } = await probeWith({ MutationObserver: Observer, performance: { now: () => clock },
    document: { visibilityState: 'visible', hasFocus: () => true, querySelector: selector => elements[selector] ?? null } });
  const handle = probe.ui({ error: '#player-error', status: '#review-status' });
  assert.deepEqual(plain(handle.events.map(event => [event.name, event.hidden])), [['error', true], ['status', true]]);
  clock = 20; elements['#player-error'].hidden = false; elements['#player-error'].textContent = 'Não foi possível preparar o próximo trecho.';
  callback([{ target: elements['#player-error'] }]);
  clock = 30; elements['#review-status'].hidden = false; elements['#review-status'].textContent = 'Preparando reprodução';
  callback([{ target: elements['#review-status'] }]);
  const shown = handle.events.filter(event => event.hidden === false);
  assert.deepEqual(plain(shown.map(event => [event.name, event.clock, event.text])),
    [['error', 20, 'Não foi possível preparar o próximo trecho.'], ['status', 30, 'Preparando reprodução']]);
  assert.equal(handle.errors().length, 1);
  handle.stop();
  assert.equal(handle.events.length, 4);
  assert.throws(() => probe.ui({ ausente: '#nada' }), /ausente/);
});

test('rastro de midia associa pedidos de janela e audio as faixas do MSE com o tipo de cada uma', async () => {
  class FakeBuffer extends EventTarget { constructor() { super(); this.buffered = { length: 1, start: () => 0, end: () => 5 }; this.timestampOffset = 0; } }
  class MediaSource { addSourceBuffer(mime) { return new FakeBuffer(mime); } }
  let clock = 100;
  const fetchCalls = [];
  const fakeFetch = async (url) => {
    fetchCalls.push(url);
    const headers = new Map([['x-editor-cache', 'miss'], ['x-editor-first-frame', '149'], ['x-editor-end-frame', '299']]);
    return { status: 200, headers: { get: name => headers.get(name.toLowerCase()) ?? null },
      async arrayBuffer() { clock += 40; return new ArrayBuffer(7); } };
  };
  const { probe, context } = await probeWith({ MediaSource, fetch: fakeFetch, performance: { now: () => clock }, URL,
    location: { href: 'http://127.0.0.1:1/' } });
  const trace = probe.trace();
  assert.equal(probe.trace(), trace);  // idempotente: uma segunda chamada nao empilha outro patch
  const source = new context.MediaSource();
  const video = source.addSourceBuffer('video/mp4; codecs="avc1.640028"');
  source.addSourceBuffer('audio/mp4; codecs="mp4a.40.2"');
  video.dispatchEvent(new Event('updateend'));
  assert.deepEqual(plain(trace.sourceBuffers().map(item => item.kind)), ['video', 'audio']);
  assert.deepEqual(plain(trace.sourceBuffers()[0].ranges), [[0, 5]]);
  clock = 200;
  const response = await context.fetch('/api/review/video?lease=segredo&frame=149&priority=ahead');
  clock = 260;
  await response.arrayBuffer();
  await context.fetch('/api/state');  // o estado nao e midia e nao entra no rastro
  const names = trace.events.map(event => event.type);
  assert.deepEqual(plain(names.filter(name => name.startsWith('fetch'))), ['fetch-start', 'fetch-headers', 'fetch-body']);
  const headers = trace.events.find(event => event.type === 'fetch-headers');
  assert.equal(headers.route, '/api/review/video');
  assert.equal(headers.cache, 'miss');
  assert.equal(headers.frame, '149');
  assert.equal(headers.priority, 'ahead');
  assert.equal(JSON.stringify(trace.events).includes('segredo'), false);  // o vinculo nunca entra no rastro
  assert.ok(trace.events.some(event => event.type === 'updateend' && event.kind === 'video'));
  assert.equal(fetchCalls.length, 2);
});

test('resumo da passagem separa esperas, travadas e velocidade efetiva da reproducao', async () => {
  const { probe } = await probeWith();
  const events = [
    { name: 'waiting', clock: 1000, mediaTime: 10, sourceBuffers: [{ kind: 'video', ranges: [[0, 10]] }, { kind: 'audio', ranges: [[0, 20]] }] },
    { name: 'playing', clock: 1800, mediaTime: 10 },
    { name: 'waiting', clock: 5000, mediaTime: 14 },
    { name: 'waiting', clock: 5200, mediaTime: 14 },  // segundo waiting sem retomada: continua o mesmo episodio
    { name: 'pause', clock: 9000, mediaTime: 18 },
  ];
  const frames = [0, 33, 66, 1900, 1933, 4000, 9000].map((now, index) => ({ now, mediaTime: index }));
  const summary = probe.summarize({ events, frames, start: 500, end: 9000, rate: 2 });
  assert.equal(summary.waitingCount, 2);
  assert.equal(summary.waitingMs, 800 + 4000);  // o segundo episodio segue aberto ate o fim da janela
  assert.equal(summary.longestWaitMs, 4000);
  assert.equal(summary.episodes[1].unresolved, true);
  assert.equal(summary.episodes[0].sourceBuffers[0].kind, 'video');
  assert.equal(summary.frameCount, 4);  // so os quadros dentro de [start, end]
  assert.equal(summary.maxFrameGapMs, 5000);  // as bordas da janela contam como quadros virtuais: 1400, 33, 2067 e 5000
  assert.equal(summary.frameGapsOver250Ms, 3);
  assert.equal(summary.mediaAdvancedS, 3);
  assert.equal(summary.requestedRate, 2);
  assert.equal(summary.wallMs, 8500);
  const empty = probe.summarize({ events: [], frames: [], start: 0, end: 1000, rate: 1 });
  assert.equal(empty.waitingCount, 0);
  assert.equal(empty.frameCount, 0);
  assert.equal(empty.maxFrameGapMs, null);
});

// --- Phase 9, passo 4: entrega progressiva da janela do cursor (A19)
// Cada teste de entrega espera uma promessa que o codigo com defeito nunca resolveria; sem limite o `node --test` fica
// pendurado em vez de falhar. Os cenarios resolvem em milissegundos, entao 10 s so corta o teste travado.
const PROGRESSIVE_TIMEOUT_MS = 10000;

test('abrir a janela do cursor devolve os metadados e o corpo ainda em streaming', { timeout: PROGRESSIVE_TIMEOUT_MS }, async () => {
  const load = await modules({ fetch: async () => new Response(new Uint8Array([1,2,3]),
    { status:200, headers:{'X-Editor-First-Frame':'149','X-Editor-End-Frame':'299',
      'X-Editor-Rate':'30000/1001','X-Editor-Cache':'miss','X-Editor-Codec':'avc1.64001f'} }) });
  const api = await load('api.js');
  const item = await api.openReviewVideo('lease', 170);
  assert.equal(item.firstFrame,149);assert.equal(item.endFrame,299);
  assert.equal(item.rate.num,30000);assert.equal(item.codec,'avc1.64001f');assert.equal(item.cache,'miss');
  assert.equal(typeof item.body.getReader,'function');
  assert.equal(item.bytes,undefined);
  const reader=item.body.getReader();
  assert.deepEqual([...(await reader.read()).value],[1,2,3]);
});

test('janela do cursor recusada pelo servidor vira erro da API, sem corpo parcial', { timeout: PROGRESSIVE_TIMEOUT_MS }, async () => {
  const load = await modules({ fetch: async () => new Response(JSON.stringify({ok:false,error:{code:'PLAYBACK_FAILED',message:'x'}}),
    { status:500 }) });
  const api = await load('api.js');
  await assert.rejects(api.openReviewVideo('lease',0),error=>error.code==='PLAYBACK_FAILED'&&error.status===500);
});

/** SourceBuffer que anuncia o intervalo anexado (5 s por janela), para o descarte do parcial ter o que remover. */
class RangedSourceBuffer extends FakeSourceBuffer {
  constructor(kind) { super(kind);this.aborts=0;this.offsets=[]; }
  get timestampOffset() { return this._offset ?? 0; }
  set timestampOffset(value) { this._offset=value;this.offsets=this.offsets ?? [];this.offsets.push(value); }
  appendBuffer(bytes) {
    super.appendBuffer(bytes);
    if(this.kind.startsWith('video/')) {
      const start=this.timestampOffset;
      this.ranges=this.ranges.filter(([a,b])=>b<=start||a>=start+5).concat([[start,start+5]]);
    }
  }
  abort() { this.aborts+=1;super.abort(); }
}
class RangedMediaSource extends FakeMediaSource {
  addSourceBuffer(kind) { const buffer=new RangedSourceBuffer(kind);this.buffers.push(buffer);return buffer; }
}

/** Servidor da revisao em que cada pedido de janela do cursor recebe um corpo controlado pelo teste. */
function streamedServer(respond) {
  const calls=[],bodies=[];
  async function fetch(url,options) {
    calls.push({url,options});
    if(url==='/api/review/open')return new Response(JSON.stringify({ok:true,data:{lease:'L',first_frame:125,
      rate_num:25,rate_den:1,duration_s:20,width:640,height:360,audio:false}}));
    if(url.startsWith('/api/review/video')) {
      const params=new URL(url,'http://local').searchParams,frame=Number(params.get('frame'));
      const first=Math.floor(frame/125)*125,request={frame,first,priority:params.get('priority'),index:bodies.length};
      let control;
      const body=new ReadableStream({start(c){control=c;}});
      bodies.push({...request,control});
      // Como o `fetch` real: cancelar o pedido encerra o corpo com erro de cancelamento.
      options?.signal?.addEventListener('abort',()=>{try {control.error(new DOMException('Cancelado','AbortError'));} catch {}});
      respond?.(bodies.at(-1),request);
      return new Response(body,{headers:{...videoHeaders(first,first+125),'X-Editor-Rate':'25','X-Editor-Cache':'miss'}});
    }
    if(url==='/api/review/close')return new Response(JSON.stringify({ok:true,data:{closed:true}}));
    throw Error(url);
  }
  return {calls,bodies,fetch};
}
const tick=async(times=5)=>{for(let i=0;i<times;i++)await new Promise(setImmediate);};
const videoCalls=server=>server.calls.filter(call=>call.url.startsWith('/api/review/video'));

test('janela do cursor vai ao SourceBuffer bloco a bloco e so conta como pronta ao fim normal da resposta', { timeout: PROGRESSIVE_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];
  const server=streamedServer(body=>{body.control.enqueue(new Uint8Array([1,1]));});
  const load=await modules({...browserGlobals(server.fetch),MediaSource:RangedMediaSource});
  const review=await load('review.js'),video=new FakeVideo(),ranges=[],states=[];
  const controller=review.createReviewPlayer({video,onRanges:items=>ranges.push(items),onStatus:s=>states.push(s.kind)});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},5);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];
  // Ja ha dados no MSE e o cursor foi liberado, mas a janela ainda nao e pronta.
  assert.deepEqual(buffer.appends.map(item=>item.bytes),[[1,1]]);
  assert.equal(buffer.appends[0].offset,5);
  assert.equal(ranges.filter(items=>items.length).length,0,'a janela parcial nao pode aparecer na timeline');
  assert.equal(states.includes('error'),false);
  server.bodies[0].control.enqueue(new Uint8Array([2,2,2]));
  await tick();
  assert.deepEqual(buffer.appends.map(item=>item.bytes),[[1,1],[2,2,2]]);
  // O offset de timestamp so e posto antes do primeiro bloco: mexer nele no meio de um segmento quebra o parser.
  assert.deepEqual(buffer.offsets.filter(value=>value!==0),[5]);
  assert.equal(ranges.filter(items=>items.length).length,0);
  server.bodies[0].control.close();
  await tick();
  assert.deepEqual(plain(ranges.at(-1)),[{start:5,end:10}]);
  assert.equal(buffer.removes.length,0);
  await controller.dispose();
});

test('resposta interrompida depois do primeiro fragmento descarta o parcial e pede a janela de novo', { timeout: PROGRESSIVE_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];
  const server=streamedServer(body=>{
    body.control.enqueue(new Uint8Array([body.index===0 ? 1 : 3,body.index===0 ? 1 : 3]));
    if(body.index===0) setImmediate(()=>body.control.error(new TypeError('network error')));
    else setImmediate(()=>{body.control.enqueue(new Uint8Array([4]));body.control.close();});
  });
  const load=await modules({...browserGlobals(server.fetch),MediaSource:RangedMediaSource});
  const review=await load('review.js'),video=new FakeVideo(),ranges=[],states=[];
  const controller=review.createReviewPlayer({video,onRanges:items=>ranges.push(items),onStatus:s=>states.push(s.kind)});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},5);
  await tick(12);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];
  assert.equal(videoCalls(server).length,2,'a janela interrompida deve ser pedida de novo uma vez');
  assert.ok(buffer.aborts>=1,'o parser do SourceBuffer deve ser reiniciado antes de anexar a janela refeita');
  assert.deepEqual(buffer.removes,[[5,10]],'o parcial da janela interrompida deve ser removido do buffer');
  // Nada do parcial fica: a sequencia anexada termina com a janela refeita inteira, no mesmo intervalo.
  assert.deepEqual(buffer.appends.map(item=>item.bytes),[[1,1],[3,3],[4]]);
  assert.deepEqual(buffer.appends.filter(item=>item.bytes[0]===3).map(item=>item.offset),[5]);
  assert.equal(ranges.filter(items=>items.length).length,1,'a janela entra uma vez, depois de chegar inteira');
  assert.deepEqual(plain(ranges.at(-1)),[{start:5,end:10}]);
  assert.equal(states.includes('error'),false);
  await controller.dispose();
});

test('janela que continua interrompida esgota as tentativas, nao fica pronta e mostra erro seguro', { timeout: PROGRESSIVE_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];
  const server=streamedServer(body=>{
    body.control.enqueue(new Uint8Array([9,9]));
    setImmediate(()=>body.control.error(new TypeError('network error')));
  });
  const load=await modules({...browserGlobals(server.fetch),MediaSource:RangedMediaSource});
  const review=await load('review.js'),video=new FakeVideo(),ranges=[],states=[];
  const controller=review.createReviewPlayer({video,onRanges:items=>ranges.push(items),onStatus:s=>states.push(s)});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},5);
  await tick(20);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];
  assert.equal(videoCalls(server).length,3,'uma tentativa e duas repeticoes, no maximo');
  assert.deepEqual(buffer.removes,[[5,10],[5,10],[5,10]]);
  assert.equal(ranges.filter(items=>items.length).length,0);
  const error=states.find(state=>state.kind==='error');
  assert.ok(error);assert.equal(error.message,'Não foi possível preparar este trecho. (janela: TypeError)');
  await controller.dispose();
});

test('busca durante a entrega interrompe a janela, remove o parcial e carrega a janela do novo cursor', { timeout: PROGRESSIVE_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];
  const server=streamedServer(body=>{
    body.control.enqueue(new Uint8Array([body.index+1]));
    if(body.index>0) setImmediate(()=>body.control.close());
  });
  const load=await modules({...browserGlobals(server.fetch),MediaSource:RangedMediaSource});
  const review=await load('review.js'),video=new FakeVideo(),ranges=[];
  const controller=review.createReviewPlayer({video,onRanges:items=>ranges.push(items)});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},5);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];
  assert.deepEqual(buffer.ranges,[[5,10]]);
  await controller.seek(12);
  await tick(8);
  assert.deepEqual(buffer.removes,[[5,10]],'o parcial da janela interrompida pela busca deve sair do buffer');
  assert.deepEqual(buffer.appends.map(item=>item.bytes),[[1],[2]]);
  assert.equal(buffer.appends[1].offset,10);
  assert.deepEqual(plain(ranges.at(-1)),[{start:10,end:15}],'so a janela que chegou inteira fica pronta');
  assert.equal(video.currentTime,12);
  await controller.dispose();
});

test('buscar dentro da janela parcial nao a trata como carregada e a pede de novo', { timeout: PROGRESSIVE_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];
  const server=streamedServer(body=>{
    body.control.enqueue(new Uint8Array([body.index+1]));
    if(body.index>0) setImmediate(()=>body.control.close());
  });
  const load=await modules({...browserGlobals(server.fetch),MediaSource:RangedMediaSource});
  const review=await load('review.js'),video=new FakeVideo();
  const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},5);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];
  assert.deepEqual(buffer.ranges,[[5,10]]);
  await controller.seek(5.2);
  await tick(8);
  assert.equal(videoCalls(server).length,2,'o quadro do trecho parcial nao e um quadro carregado');
  assert.deepEqual(buffer.removes,[[5,10]]);
  assert.deepEqual(buffer.appends.map(item=>item.bytes),[[1],[2]]);
  await controller.dispose();
});

test('a janela adiantada espera a do cursor terminar para ser anexada', { timeout: PROGRESSIVE_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];
  const server=streamedServer(body=>{
    if(body.priority==='ahead') {body.control.enqueue(new Uint8Array([7]));body.control.close();}
    else body.control.enqueue(new Uint8Array([1]));
  });
  const load=await modules({...browserGlobals(server.fetch),MediaSource:RangedMediaSource});
  const review=await load('review.js'),video=new FakeVideo();
  const controller=review.createReviewPlayer({video});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},5);
  await controller.play();
  await tick(10);
  const buffer=FakeMediaSource.instances.at(-1).buffers[0];
  assert.equal(videoCalls(server).some(call=>call.url.includes('priority=ahead')),true,'a antecipacao deveria ter sido pedida');
  assert.deepEqual(buffer.appends.map(item=>item.bytes),[[1]],'dois fluxos fMP4 nao podem se intercalar no mesmo SourceBuffer');
  server.bodies.find(body=>body.priority!=='ahead').control.close();
  await tick(10);
  assert.deepEqual(buffer.appends.map(item=>item.bytes),[[1],[7]]);
  assert.equal(buffer.appends[1].offset,10);
  await controller.dispose();
});


// --- Phase 9, passo 5: pre-carga do episodio no servidor, regioes prontas e o controlador que nao trava a 2x (A2, A3)
// Os testes abaixo esperam promessas que o codigo com defeito nunca resolveria; o limite faz o teste falhar em vez de pendurar.
const PRELOAD_TIMEOUT_MS = 10000;

/** Corpo da consulta de estado: o servidor fixa a grade; o controlador so converte quadros em segundos. */
const statusData=(over={})=>({resolution:'1/2',total:4,ready:1,ranges:[[0,125]],preparing:true,measuring:false,...over});

/** Relogio de teste: guarda os temporizadores curtos (consulta de estado) e deixa o teste dispara-los na hora que quiser. */
function manualTimers() {
  const timers=new Map();let next=0;
  return {timers,
    setTimeout:(fn,ms)=>{const id=++next;timers.set(id,{fn,ms});return id;},
    clearTimeout:id=>{timers.delete(id);},
    /** Dispara e remove os temporizadores de ate `limit` ms (o batimento de 30 s fica de fora). */
    async fire(limit=5000) {
      for(const [id,timer] of [...timers]) if(timer.ms<=limit){timers.delete(id);await timer.fn();}
      await tick(5);
    }};
}

test('api.getReviewStatus envia o vinculo e o quadro do cursor e valida as regioes', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  const calls=[];
  const body=data=>new Response(JSON.stringify({ok:true,data}));
  const load=await modules({fetch:async(url,options)=>{calls.push({url,options});return body(calls.length===1?statusData():
    statusData({ranges:[[10,5]]}));}});
  const api=await load('api.js');
  const info=await api.getReviewStatus('L',42);
  assert.equal(calls[0].url,'/api/review/status?lease=L&frame=42');
  assert.equal(calls[0].options.credentials,'same-origin');
  assert.equal(calls[0].options.method,undefined,'a consulta e GET: nao usa corpo');
  assert.deepEqual(plain(info.ranges),[[0,125]]);assert.equal(info.preparing,true);
  await assert.rejects(api.getReviewStatus('L',1),error=>error.code==='PLAYBACK_FAILED','intervalo invertido e recusado');
});

test('medicao do ganho: o aviso acompanha o estado e, ao terminar, o audio mudo e reaberto com som sem recarregar', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];const clock=manualTimers();let measuring=true;const flags=[];
  const server=reviewServer({audio:true,status:()=>statusData({preparing:measuring,measuring})});
  const fetch=async(url,opts)=>{
    if(url.startsWith('/api/review/audio') && measuring){server.calls.push({url,options:opts});return new Response(null,{status:204});}
    return server.fetch(url,opts);
  };
  const load=await modules({...browserGlobals(fetch),setTimeout:clock.setTimeout,clearTimeout:clock.clearTimeout});
  const review=await load('review.js'),video=new FakeVideo();
  const controller=review.createReviewPlayer({video,onMeasuring:value=>flags.push(value)});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);await tick(8);
    assert.deepEqual(flags,[true],'o aviso liga quando o estado diz que o servidor mede');
    assert.equal(FakeMediaSource.instances.at(-1).buffers.some(buffer=>buffer.kind.startsWith('audio/')),false,
      'durante a medicao nao ha trilha de audio: o servidor responde 204');
    assert.ok(FakeMediaSource.instances.at(-1).buffers.some(buffer=>buffer.kind.startsWith('video/')),'o video nao espera a medicao');
    const opens=server.calls.filter(call=>call.url==='/api/review/open').length;
    measuring=false;await clock.fire();await tick(12);
    assert.deepEqual(flags,[true,false],'o aviso some quando o estado diz que a medicao terminou');
    assert.equal(server.calls.filter(call=>call.url==='/api/review/open').length,opens+1,'o audio entra reabrindo a reproducao, nao a pagina');
    assert.ok(FakeMediaSource.instances.at(-1).buffers.some(buffer=>buffer.kind.startsWith('audio/')),'o audio entrou com o ganho da full');
  } finally {await controller.dispose();}
});

/**
 * UI-04 (2.23.0): cenário da medição em três estados ditos pelo servidor: `muted` (antes da estimativa, áudio 204),
 * `estimate` (o áudio sai com a estimativa `estimate` dB) e `final` (medição acabou, ganho `final` dB).
 */
async function provisionalScenario({estimate, final}) {
  FakeMediaSource.instances=[];const clock=manualTimers();const box={phase:'muted'};const calls=[];
  const server=reviewServer({audio:true,status:()=>({...statusData({preparing:box.phase!=='final',measuring:box.phase!=='final'}),
    gain_provisional:box.phase==='estimate',audio_gain_db:box.phase==='muted'?null:(box.phase==='estimate'?estimate:final)})});
  const fetch=async(url,opts)=>{
    if(url.startsWith('/api/review/audio') && box.phase==='muted'){server.calls.push({url,options:opts});return new Response(null,{status:204});}
    return server.fetch(url,opts);
  };
  const load=await modules({...browserGlobals(fetch),setTimeout:clock.setTimeout,clearTimeout:clock.clearTimeout});
  const review=await load('review.js'),video=new FakeVideo();
  const controller=review.createReviewPlayer({video,onMeasuring:(...args)=>calls.push(args)});
  const opens=()=>server.calls.filter(call=>call.url==='/api/review/open').length;
  const hasAudio=()=>FakeMediaSource.instances.at(-1).buffers.some(buffer=>buffer.kind.startsWith('audio/'));
  return {clock,box,calls,controller,opens,hasAudio};
}

test('UI-04: a estimativa libera o audio mudo e o final igual a ela nao reabre a reproducao', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  const s=await provisionalScenario({estimate:7.84,final:7.84});
  try {
    await s.controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);await tick(8);
    assert.equal(s.hasAudio(),false,'antes da estimativa o audio sai mudo');
    assert.equal(s.calls.at(-1)[2],false,'o aviso diz que o audio esta mudo');
    s.box.phase='estimate';await s.clock.fire();await tick(12);
    assert.equal(s.opens(),2,'a estimativa reabre a reproducao uma vez, para o audio entrar');
    assert.ok(s.hasAudio(),'o audio toca com a estimativa');
    assert.equal(s.calls.at(-1)[2],true,'o aviso diz que o audio toca com o ganho estimado');
    await s.clock.fire();await tick(8);
    assert.equal(s.opens(),2,'consultas seguintes com a mesma estimativa nao reabrem');
    s.box.phase='final';await s.clock.fire();await tick(12);
    assert.equal(s.opens(),2,'o ganho final igual ao estimado nao reabre o audio que ja toca');
    assert.deepEqual(s.calls.at(-1).slice(0,1),[false],'o aviso some no fim da medicao');
  } finally {await s.controller.dispose();}
});

test('UI-04: o ganho final diferente da estimativa reabre o audio que tocava', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  const s=await provisionalScenario({estimate:7.84,final:8.01});
  try {
    await s.controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);await tick(8);
    s.box.phase='estimate';await s.clock.fire();await tick(12);
    assert.equal(s.opens(),2);
    s.box.phase='final';await s.clock.fire();await tick(12);
    assert.equal(s.opens(),3,'o final de outro ganho reabre a reproducao, sem recarregar a pagina');
    assert.ok(s.hasAudio(),'o audio volta com o ganho final');
  } finally {await s.controller.dispose();}
});

test('UI-04: api.getReviewStatus recusa gain_provisional e audio_gain_db fora do formato', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  for (const extra of [{gain_provisional:'sim'},{audio_gain_db:31},{audio_gain_db:'7'}]) {
    const load=await modules(browserGlobals(async()=>new Response(JSON.stringify({ok:true,data:{...statusData({}),...extra}}))));
    await assert.rejects((await load('api.js')).getReviewStatus('L',0),/inválidos/,`recusa ${JSON.stringify(extra)}`);
  }
});

test('plano que nao normaliza nunca liga o aviso de medicao nem reabre o audio', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];const clock=manualTimers();const flags=[];
  const server=reviewServer({audio:true,status:()=>statusData({preparing:false,measuring:false})});
  const load=await modules({...browserGlobals(server.fetch),setTimeout:clock.setTimeout,clearTimeout:clock.clearTimeout});
  const review=await load('review.js'),video=new FakeVideo();
  const controller=review.createReviewPlayer({video,onMeasuring:value=>flags.push(value)});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);await tick(8);
    await clock.fire();await tick(4);
    assert.deepEqual(flags,[],'sem medicao o aviso nunca muda');
    assert.equal(server.calls.filter(call=>call.url==='/api/review/open').length,1);
  } finally {await controller.dispose();}
});

test('api.getReviewStatus recusa a resposta sem o campo booleano measuring', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  const load=await modules({fetch:async()=>new Response(JSON.stringify({ok:true,data:{resolution:'1/2',total:4,ready:1,
    ranges:[[0,125]],preparing:true}}))});
  const api=await load('api.js');
  await assert.rejects(api.getReviewStatus('L',0),error=>error.code==='PLAYBACK_FAILED');
});

test('abertura consulta o estado do episodio, publica as regioes prontas e para quando nao ha mais preparo', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];const queries=[],clock=manualTimers();
  const server=reviewServer({status:params=>{queries.push(params);const n=queries.length;
    return statusData({ready:n,ranges:[[0,125*Math.min(n,4)]],preparing:n<3});}});
  const load=await modules({...browserGlobals(server.fetch),setTimeout:clock.setTimeout,clearTimeout:clock.clearTimeout});
  const review=await load('review.js'),video=new FakeVideo(),preload=[];
  const controller=review.createReviewPlayer({video,onPreload:(ranges,info)=>preload.push({ranges:plain(ranges),info})});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    await tick(8);
    assert.deepEqual(queries[0],{lease:'L',frame:'0'});
    // A primeira chamada de `onPreload` e a limpeza que a abertura faz; a primeira resposta do servidor vem depois.
    const answered=preload.filter(call=>call.ranges.length);
    assert.deepEqual(answered[0].ranges,[{start:0,end:5}],'a regiao pronta vem do servidor em quadros e vira segundos pela grade');
    assert.deepEqual(plain(answered[0].info),{ready:1,total:4});
    await clock.fire();await clock.fire();
    assert.equal(queries.length,3);
    assert.deepEqual(preload.at(-1).ranges,[{start:0,end:15}]);
    await clock.fire();
    assert.equal(queries.length,3,'sem preparo pendente a consulta para de repetir');
  } finally {await controller.dispose();}
});

test('a busca informa o cursor ao servidor na hora, mesmo numa regiao ja em memoria, sem pedir janela', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];const queries=[],clock=manualTimers();
  const server=reviewServer({status:params=>{queries.push(params);return statusData({preparing:false});}});
  const load=await modules({...browserGlobals(server.fetch),setTimeout:clock.setTimeout,clearTimeout:clock.clearTimeout});
  const review=await load('review.js'),video=new FakeVideo();
  const controller=review.createReviewPlayer({video});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);await tick(8);
    FakeMediaSource.instances.at(-1).buffers[0].ranges=[[0,5]];
    const windows=server.calls.filter(c=>c.url.startsWith('/api/review/video')).length;
    await controller.seek(2);await tick(5);
    assert.deepEqual(queries.at(-1),{lease:'L',frame:'50'},'o cursor novo chega ao servidor sem esperar o temporizador');
    assert.equal(server.calls.filter(c=>c.url.startsWith('/api/review/video')).length,windows);
  } finally {await controller.dispose();}
});

test('encerrar o controlador para a consulta e limpa as regioes prontas da tela', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];const clock=manualTimers();
  const server=reviewServer({status:()=>statusData()});
  const load=await modules({...browserGlobals(server.fetch),setTimeout:clock.setTimeout,clearTimeout:clock.clearTimeout});
  const review=await load('review.js'),video=new FakeVideo(),preload=[];
  const controller=review.createReviewPlayer({video,onPreload:ranges=>preload.push(plain(ranges))});
  await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);await tick(8);
  assert.equal(preload.at(-1).length,1);
  await controller.dispose();
  assert.deepEqual(preload.at(-1),[]);
  const before=server.calls.length;
  await clock.fire();
  assert.equal(server.calls.length,before,'nenhuma consulta depois de encerrar');
});

test('falha da consulta de estado nunca vira erro de reproducao e para depois de poucas tentativas', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];const clock=manualTimers(),states=[];let queries=0;
  const server=reviewServer();
  const fetch=async(url,options)=>{
    if(url.startsWith('/api/review/status')){queries+=1;return new Response('{}',{status:500});}
    return server.fetch(url,options);
  };
  const load=await modules({...browserGlobals(fetch),setTimeout:clock.setTimeout,clearTimeout:clock.clearTimeout});
  const review=await load('review.js'),video=new FakeVideo();
  const controller=review.createReviewPlayer({video,onStatus:s=>states.push(s.kind)});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);await tick(8);
    for(let i=0;i<8;i++)await clock.fire();
    assert.equal(states.includes('error'),false);
    assert.ok(queries>=1&&queries<=4,`as consultas deveriam parar (${queries})`);
  } finally {await controller.dispose();}
});

test('cursor alem da ultima janela pronta pede a janela que o cobre em vez de esperar a antecipacao em voo', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  // A linha de base a 2x travou 300 s: a janela seguinte chegava depois de o relogio do elemento ja ter passado do fim
  // dela, o quadro do cursor nao estava em nenhuma janela pronta e nada mais pedia janela.
  FakeMediaSource.instances=[];const server=reviewServer(),held=[];
  const fetch=async(url,options)=>{
    const params=new URL(url,'http://local').searchParams;
    if(url.startsWith('/api/review/video')&&params.get('priority')==='ahead'&&params.get('frame')==='125')
      return new Promise(resolve=>held.push(()=>resolve(server.fetch(url,options))));
    return server.fetch(url,options);
  };
  const load=await modules(browserGlobals(fetch)),review=await load('review.js'),video=new FakeVideo(),states=[];
  const controller=review.createReviewPlayer({video,onStatus:s=>states.push(s.kind)});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    await controller.play();await tick(5);
    assert.equal(held.length,1,'a janela seguinte e pedida ao tocar');
    video.currentTime=11;video.dispatchEvent(new Event('timeupdate'));
    held[0]();await tick(12);
    const covering=videoCalls(server).filter(call=>{
      const frame=Number(new URL(call.url,'http://local').searchParams.get('frame'));return frame>=250&&frame<375;});
    assert.ok(covering.length>=1,'o cursor em 11 s precisa da janela de 10 s a 15 s, e ninguem a pediu');
    assert.match(covering[0].url,/priority=foreground/,'quem espera o cursor e pedido na prioridade do cursor');
    assert.equal(states.includes('error'),false);
  } finally {await controller.dispose();}
});

test('parado esperando a janela seguinte, o controlador a promove a prioridade do cursor', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];const server=reviewServer(),held=[];
  const fetch=async(url,options)=>{
    const params=new URL(url,'http://local').searchParams;
    if(url.startsWith('/api/review/video')&&params.get('priority')==='ahead'&&params.get('frame')==='125')
      return new Promise((resolve,reject)=>{
        held.push({release:()=>resolve(server.fetch(url,options)),signal:options.signal});
        options.signal.addEventListener('abort',()=>reject(new DOMException('Cancelado','AbortError')),{once:true});
      });
    return server.fetch(url,options);
  };
  const load=await modules(browserGlobals(fetch)),review=await load('review.js'),video=new FakeVideo(),states=[];
  const controller=review.createReviewPlayer({video,onStatus:s=>states.push(s.kind)});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);
    await controller.play();await tick(5);
    assert.equal(held.length,1);
    // Longe do fim da janela 0 a espera nao promove nada: so quem esta parado na borda espera a seguinte.
    video.currentTime=1;video.dispatchEvent(new Event('waiting'));await tick(5);
    assert.equal(videoCalls(server).some(call=>call.url.includes('frame=125')&&call.url.includes('foreground')),false);
    // Parado no ultimo quadro da janela 0: a seguinte e o que ele espera.
    video.currentTime=4.96;video.dispatchEvent(new Event('waiting'));await tick(8);
    const promoted=videoCalls(server).filter(call=>call.url.includes('frame=125')&&call.url.includes('priority=foreground'));
    assert.equal(promoted.length,1,'a janela seguinte deve ser pedida de novo com a prioridade do cursor');
    assert.equal(held[0].signal.aborted,true,'a antecipacao antiga e abandonada depois que a nova esta no ar');
    video.dispatchEvent(new Event('waiting'));await tick(5);
    assert.equal(videoCalls(server).filter(call=>call.url.includes('priority=foreground')&&call.url.includes('frame=125')).length,1,
      'promover duas vezes a mesma janela e repetir pedido');
    assert.equal(states.includes('error'),false);
  } finally {await controller.dispose();}
});

/** Contexto 2D que so registra os retangulos preenchidos com a opacidade vigente, para conferir o que a regua desenha. */
function recordingContext(log) {
  const painted = { globalAlpha: 1, fillStyle: null };
  return new Proxy({}, {
    get: (_target, key) => {
      if (key === 'createPattern') return () => ({ setTransform() {} });
      if (key === 'measureText') return () => ({ width: 10 });
      if (key === 'fillRect') return (x, y, w, h) => log.push({ x, y, w, h, alpha: painted.globalAlpha, fill: painted.fillStyle });
      if (key in painted) return painted[key];
      return () => {};
    },
    set: (_target, key, value) => { painted[key] = value; return true; },
  });
}

test('a regua da timeline desenha as regioes que a pre-carga ja deixou prontas, esmaecidas', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const plan = { plan_sha256: 'a', sources_fingerprint: 'b', frame_rate: 25, duration_s: 20, segments: [], layers: [], sources: [] };
  const env = bootstrapGlobals('', plan), original = env.globals.fetch, draws = [], log = [];
  const canvas = new FakeElement('canvas');
  canvas.getContext = () => recordingContext(log);
  const scroller = new FakeElement();
  scroller.scrollLeft = 0; scroller.scrollTop = 0;
  env.nodes.set('tl-canvas', canvas); env.nodes.set('tl-scroller', scroller);
  env.globals.requestAnimationFrame = fn => { draws.push(fn); return draws.length; };
  env.globals.fetch = async (url, options) => {
    if (url === '/api/review/open') return new Response(JSON.stringify({ ok: true, data: { lease: 'L', first_frame: 0,
      rate_num: 25, rate_den: 1, duration_s: 20, width: 640, height: 360, audio: false } }));
    if (url.startsWith('/api/review/status')) return new Response(JSON.stringify({ ok: true, data: statusData({
      ready: 2, ranges: [[0, 125], [250, 375]], preparing: false }) }));
    if (url.startsWith('/api/review/video')) return new Response(new Uint8Array([1]), { headers: { ...videoHeaders(0, 125), 'X-Editor-Rate': '25' } });
    return original(url, options);
  };
  const load = await modules(env.globals);
  await load('app.js');
  const store = await load('store.js');
  for (let i = 0; i < 40 && store.state.preloadRanges.length === 0; i++) await new Promise(setImmediate);
  assert.deepEqual(plain(store.state.preloadRanges), [{ start: 0, end: 5 }, { start: 10, end: 15 }],
    'as regioes prontas do servidor chegam ao estado da tela');
  log.length = 0;
  while (draws.length) draws.shift()();
  const faded = log.filter(item => item.alpha === 0.4 && item.h === 3);
  assert.equal(faded.length, 2, 'cada regiao pronta vira uma faixa esmaecida na regua');
  assert.equal(faded[0].w, faded[1].w, 'as duas regioes tem 5 s e a mesma largura');
  assert.equal(faded[1].x - faded[0].x, 2 * faded[0].w, 'a segunda comeca 10 s depois da primeira');
  assert.ok(faded[0].w > 1);
});

// --- Phase 9, passo 8b (P21): busca com áudio e vídeo em paralelo e áudio contínuo persistido no navegador -------------------

const PERSISTED_TIMEOUT_MS = 20000;

/** Resposta de áudio como o servidor a entrega: do disco (`continuous`, origem 0) ou do FFmpeg a partir do cursor. */
function audioAt(url, { continuous = false, chunks = 1 } = {}) {
  const t = Number(new URL(url, 'http://local').searchParams.get('t')), frame = Math.floor(t * 25);
  const headers = { ...audioHeaders, 'X-Editor-First-Frame': String(frame), 'X-Editor-Rate': '25' };
  if (continuous) { headers['X-Editor-Audio-Origin-Frame'] = '0'; headers['X-Editor-Cache'] = 'hit'; }
  return new Response(new ReadableStream({ start(c) { for (let i = 0; i < chunks; i++) c.enqueue(new Uint8Array([9, i])); } }), { headers });
}

/** Servidor de revisão com áudio, em que o áudio vem do disco (`continuous`) e a duração pode ser longa. */
function continuousServer({ continuous = true, duration = 20, chunks = 1 } = {}) {
  const base = reviewServer({ audio: true }), calls = base.calls;
  async function fetch(url, options) {
    if (url === '/api/review/open') {
      const response = await base.fetch(url, options), data = await response.json();
      data.data.duration_s = duration;
      return new Response(JSON.stringify(data));
    }
    if (url.startsWith('/api/review/audio')) {
      calls.push({ url, options });
      return audioAt(url, { continuous, chunks });
    }
    return base.fetch(url, options);
  }
  return { calls, fetch };
}
const audioCalls = server => server.calls.filter(call => call.url.startsWith('/api/review/audio'));
const audioTimes = server => audioCalls(server).map(call => Number(new URL(call.url, 'http://local').searchParams.get('t')));

test('api.getReviewAudio expoe a origem do arquivo quando o audio vem do disco e null quando vem do cursor', async () => {
  const load = await modules({ fetch: async url => audioAt(url, { continuous: url.includes('lease=disk') }) });
  const api = await load('api.js');
  const disk = await api.getReviewAudio('disk', '5.000000');
  assert.equal(disk.originFrame, 0);
  assert.equal(disk.firstFrame, 125);
  assert.equal((await api.getReviewAudio('cursor', '5.000000')).originFrame, null);
});

test('a busca pede o audio e o video ao mesmo tempo, sem esperar a janela de video para pedir o audio', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = continuousServer({ continuous: false });
  let releaseVideo; const held = [];
  const fetch = async (url, options) => {
    if (url.startsWith('/api/review/video') && Number(new URL(url, 'http://local').searchParams.get('frame')) >= 250) {
      held.push(url);
      return new Promise(resolve => { releaseVideo = () => resolve(new Response(new Uint8Array([3]), { headers: { ...videoHeaders(250, 375), 'X-Editor-Rate': '25' } })); });
    }
    return server.fetch(url, options);
  };
  const load = await modules(browserGlobals(fetch)), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
  const seeking = controller.seek(10);
  for (let i = 0; i < 30 && !held.length; i++) await new Promise(setImmediate);
  await tick(10);
  assert.equal(held.length, 1, 'a janela de video ficou retida no servidor');
  assert.deepEqual(audioTimes(server).map(t => Math.floor(t)), [0, 10],
    'o audio da busca devia ter sido pedido enquanto a janela de video ainda estava em voo');
  releaseVideo(); await seeking; await controller.dispose();
});

test('o audio do cursor limpa a trilha so depois de a resposta chegar, sem atrasar o pedido', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const order = [], server = continuousServer({ continuous: false });
  const fetch = async (url, options) => { if (url.startsWith('/api/review/audio')) order.push('pedido-audio'); return server.fetch(url, options); };
  const load = await modules(browserGlobals(fetch)), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
  const audio = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('audio/'));
  audio.ranges = [[0, 2]];
  const remove = audio.remove.bind(audio);
  audio.remove = (start, end) => { order.push('limpeza-audio'); remove(start, end); };
  order.length = 0;
  await controller.seek(10); await tick(10);
  assert.deepEqual(order.slice(0, 2), ['pedido-audio', 'limpeza-audio'], `ordem: ${order}`);
  await controller.dispose();
});

test('audio do disco: buscar fora do buffer nao limpa a trilha, repoe o parser e deslocamento parte da origem do arquivo', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = continuousServer();
  class PartialBuffer extends FakeSourceBuffer {
    set timestampOffset(value) { if (this.partial) throw new DOMException('fragmento incompleto', 'InvalidStateError'); this._offset = value; }
    get timestampOffset() { return this._offset; }
    appendBuffer(bytes) { super.appendBuffer(bytes); if (this.kind.startsWith('audio/')) this.partial = true; }
    abort() { super.abort(); this.partial = false; this.resets = (this.resets || 0) + 1; }
  }
  class PartialMediaSource extends FakeMediaSource {
    addSourceBuffer(kind) { const buffer = new PartialBuffer(kind); this.buffers.push(buffer); return buffer; }
  }
  const load = await modules({ ...browserGlobals(server.fetch), MediaSource: PartialMediaSource }), review = await load('review.js');
  const video = new FakeVideo(), states = [], controller = review.createReviewPlayer({ video, onStatus: s => states.push(s.kind) });
  try {
    await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
    const audio = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('audio/'));
    assert.equal(audio.appends[0].offset, -1024 / 48000, 'a origem do arquivo e o quadro 0: o offset e origem - priming');
    audio.ranges = [[0, 2]];
    await controller.seek(6); await tick(20);
    assert.equal(audio.resets, 1, 'um novo fluxo exige reiniciar o parser');
    assert.equal(audio.appends.length, 2);
    assert.equal(audio.appends[1].offset, -1024 / 48000, 'o offset nao acompanha o cursor: o arquivo e continuo desde a origem');
    assert.deepEqual(audio.removes, [], 'a trilha coerente com a linha do tempo nao se limpa na busca');
    assert.equal(states.includes('error'), false);
  } finally { await controller.dispose(); }
});

test('audio do disco: buscar dentro do trecho que o fluxo ja alimenta nao pede audio; fora dele, pede do cursor', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = continuousServer();
  const load = await modules(browserGlobals(server.fetch)), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  try {
    await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
    const audio = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('audio/'));
    audio.ranges = [[0, 5], [10, 15]];
    assert.equal(audioCalls(server).length, 1);
    await controller.seek(2); await tick(10);
    assert.equal(audioCalls(server).length, 1, 'o fluxo alimenta o trecho 0-5 s: nada a pedir');
    await controller.seek(12); await tick(10);
    assert.deepEqual(audioTimes(server).map(t => Math.floor(t)), [0, 12],
      'o trecho 10-15 s existe no buffer mas nenhum fluxo o alimenta: o audio e pedido do cursor');
    await controller.seek(3); await tick(10);
    assert.deepEqual(audioTimes(server).map(t => Math.floor(t)), [0, 12, 3], 'voltar ao trecho que o fluxo deixou tambem recomeca o fluxo');
  } finally { await controller.dispose(); }
});

test('audio do cursor continua igual: contido no buffer nao pede, fora do buffer limpa e pede', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = continuousServer({ continuous: false });
  const load = await modules(browserGlobals(server.fetch)), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  try {
    await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
    const audio = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('audio/'));
    audio.ranges = [[0, 5]];
    await controller.seek(2); await tick(10);
    assert.equal(audioCalls(server).length, 1, 'o audio do cursor so e refeito fora do que foi preparado');
    await controller.seek(10); await tick(10);
    assert.equal(audioCalls(server).length, 2);
    assert.deepEqual(audio.removes.at(-1), [0, 5], 'o audio do cursor de outra origem nao e coerente com o novo: limpa');
  } finally { await controller.dispose(); }
});

test('audio do disco: o limite de leitura vale o fim do trecho que o fluxo alimenta, nao o de um trecho antigo mais adiante', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = continuousServer({ chunks: 3 });
  class OldAheadBuffer extends FakeSourceBuffer {
    constructor(kind) { super(kind); if (kind.startsWith('audio/')) this.ranges = [[275, 292]]; }
    appendBuffer(bytes) {
      super.appendBuffer(bytes);
      if (this.kind.startsWith('audio/')) this.ranges = [[0, 0.4 * this.appends.length], [275, 292]];
    }
  }
  class OldAheadMediaSource extends FakeMediaSource {
    addSourceBuffer(kind) { const buffer = new OldAheadBuffer(kind); this.buffers.push(buffer); return buffer; }
  }
  const load = await modules({ ...browserGlobals(server.fetch), MediaSource: OldAheadMediaSource }), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  try {
    await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
    await tick(20);
    const audio = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('audio/'));
    assert.equal(audio.appends.length, 3, 'o trecho antigo em 275 s fez o fluxo achar que o audio ja estava pronto');
  } finally { await controller.dispose(); }
});

test('audio do disco: a retencao guarda so o que esta em volta da agulha', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = continuousServer({ duration: 1000 });
  const load = await modules(browserGlobals(server.fetch)), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  try {
    await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
    await controller.play();
    const audio = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('audio/'));
    const videoBuffer = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('video/'));
    videoBuffer.ranges = [[0, 5]];
    audio.ranges = [[0, 10], [290, 305], [700, 720]];
    video.currentTime = 2; video.dispatchEvent(new Event('timeupdate')); await tick(10);
    assert.deepEqual(audio.removes, [[182, 720]], 'com a agulha em 2 s so se guarda ate 182 s: o resto, mesmo o trecho em 290 s, sai');
    audio.removes.length = 0; audio.ranges = [[0, 10], [290, 305], [700, 720]];
    video.currentTime = 300; video.dispatchEvent(new Event('timeupdate')); await tick(10);
    assert.deepEqual(audio.removes, [[0, 120], [480, 720]], 'a agulha em 300 s guarda de 120 s a 480 s');
  } finally { await controller.dispose(); }
});

test('o audio do cursor segue sendo recolhido antes da janela atual, como antes', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = continuousServer({ continuous: false });
  // Janela do cursor no buffer real (o falso que registra o que anexa): a retencao do audio so roda sob uma janela presente.
  const load = await modules({ ...browserGlobals(server.fetch), MediaSource: RangedMediaSource }), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  try {
    await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
    await controller.seek(6); await tick(10);
    await controller.play();
    const audio = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('audio/'));
    audio.ranges = [[0, 10]];
    video.currentTime = 6; video.dispatchEvent(new Event('timeupdate')); await tick(10);
    assert.ok(audio.removes.some(([start, end]) => start === 0 && end === 5), `removes: ${JSON.stringify(audio.removes)}`);
  } finally { await controller.dispose(); }
});

test('remocao de intervalo vazio: o retain nao chama remove quando o que sobra antes ou depois e menor que o limiar', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = reviewServer();
  const load = await modules(browserGlobals(server.fetch)), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  try {
    await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
    await controller.seek(6); await tick(10);
    const buffer = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('video/'));
    buffer.removes.length = 0;
    buffer.ranges = [[4.9999, 10.00004]];
    await controller.seek(7); await tick(10);
    assert.deepEqual(buffer.removes, [], `remove chamado sem nada a apagar: ${JSON.stringify(buffer.removes)}`);
    buffer.ranges = [[0, 10]];
    await controller.seek(8); await tick(10);
    assert.ok(buffer.removes.some(([start, end]) => start === 0 && end === 5), 'o que de fato sobra antes da janela continua saindo');
  } finally { await controller.dispose(); }
});

test('a busca nao deixa o audio avancar pela janela de video de antes dela enquanto a nova janela nao chegou', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances = [];
  const server = continuousServer({ chunks: 3 });
  let releaseVideo; const held = [];
  const fetch = async (url, options) => {
    if (url.startsWith('/api/review/video') && Number(new URL(url, 'http://local').searchParams.get('frame')) >= 250) {
      held.push(url);
      return new Promise(resolve => { releaseVideo = () => resolve(new Response(new Uint8Array([3]), { headers: { ...videoHeaders(250, 375), 'X-Editor-Rate': '25' } })); });
    }
    return server.fetch(url, options);
  };
  const load = await modules(browserGlobals(fetch)), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
  await tick(10);
  const audio = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('audio/'));
  const before = audio.appends.length;
  audio.ranges = [[0, 1]];
  const seeking = controller.seek(10);
  for (let i = 0; i < 30 && !held.length; i++) await new Promise(setImmediate);
  await tick(10);
  assert.equal(audioTimes(server).length, 2, 'o audio da busca foi pedido junto com a janela');
  assert.equal(audio.appends.length - before, 1,
    'antes de a janela nova chegar so o primeiro bloco do audio novo pode ser anexado: o limite ainda era o da janela de antes da busca');
  releaseVideo(); await seeking; await tick(20);
  assert.equal(audio.appends.length - before, 3, 'com a janela nova o resto do audio segue');
  await controller.dispose();
});

// --- Phase 9, passo 8c: a presenca de uma janela de video e decidida pelo SourceBuffer real, nao so pelo estado "pronta" --------

/** Revisao aberta em 0 com as janelas de 0 a 5 s e de 5 a 10 s (e, se pedido, 10 a 15 s) carregadas no SourceBuffer de video. */
async function loadedWindows(windows = 2) {
  FakeMediaSource.instances = [];
  const server = reviewServer();
  const load = await modules({ ...browserGlobals(server.fetch), MediaSource: RangedMediaSource }), review = await load('review.js');
  const video = new FakeVideo(), controller = review.createReviewPlayer({ video });
  await controller.open({ plan_sha256: 'a', sources_fingerprint: 'b', res: '1/2' }, 0);
  for (let index = 1; index < windows; index++) { await controller.seek(index * 5 + 2); await tick(10); }
  const buffer = FakeMediaSource.instances.at(-1).buffers.find(b => b.kind.startsWith('video/'));
  return { server, video, controller, buffer };
}
const requested = (server, before) => videoCalls(server).slice(before).map(call => {
  const params = new URL(call.url, 'http://local').searchParams;
  return { frame: params.get('frame'), priority: params.get('priority') };
});

test('parado por falta de dados numa janela pronta que saiu do buffer, o controlador pede a janela do cursor de novo', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  const { server, video, controller, buffer } = await loadedWindows(2);
  try {
    assert.deepEqual(buffer.ranges, [[5, 10]], 'a busca a 7 s reteve so a janela do cursor, a de 5 a 10 s');
    // Uma retencao ou uma busca rapida tirou a janela de 5 a 10 s do SourceBuffer; o estado "pronta" dela continua valendo.
    buffer.ranges = [];
    const before = videoCalls(server).length;
    video.paused = false; video.currentTime = 6; video.dispatchEvent(new Event('waiting'));
    await tick(10);
    assert.ok(requested(server, before).some(call => call.frame === '150' && call.priority === 'foreground'),
      `a janela do cursor (quadro 150) nunca foi pedida: ${JSON.stringify(requested(server, before))}`);
  } finally { await controller.dispose(); }
});

test('ao entrar numa janela, a seguinte e pedida mesmo que ja tenha sido carregada, se saiu do buffer', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  const { server, video, controller, buffer } = await loadedWindows(3);
  try {
    assert.deepEqual(buffer.ranges, [[10, 15]], 'a busca a 12 s reteve so a janela do cursor');
    // A janela de 10 a 15 s (quadro 250) foi carregada antes e saiu do buffer; a de 5 a 10 s esta nele.
    buffer.ranges = [[0, 5], [5, 10]];
    const before = videoCalls(server).length;
    video.paused = false; video.currentTime = 6; video.dispatchEvent(new Event('timeupdate'));
    await tick(10);
    assert.ok(requested(server, before).some(call => call.frame === '250' && call.priority === 'ahead'),
      `a janela seguinte (quadro 250) foi tomada por presente: ${JSON.stringify(requested(server, before))}`);
  } finally { await controller.dispose(); }
});

test('janela pronta e inteira no buffer nao e pedida de novo a cada progresso da reproducao', { timeout: PERSISTED_TIMEOUT_MS }, async () => {
  const { server, video, controller, buffer } = await loadedWindows(2);
  try {
    assert.deepEqual(buffer.ranges, [[5, 10]]);
    await controller.play();
    await tick(10);
    const before = videoCalls(server).length;
    video.currentTime = 6;
    for (let i = 0; i < 5; i++) { video.dispatchEvent(new Event('timeupdate')); await tick(3); }
    video.dispatchEvent(new Event('waiting')); await tick(5);
    const fresh = requested(server, before);
    assert.equal(fresh.some(call => call.priority === 'foreground'), false, `pedido do cursor sem necessidade: ${JSON.stringify(fresh)}`);
    assert.ok(fresh.length <= 1, `a antecipacao da seguinte e um pedido so: ${JSON.stringify(fresh)}`);
  } finally { await controller.dispose(); }
});

// --- Plano por pagina (phase 12): seletor, plano em toda chamada, aprovacao e troca com o player tocando ---

const PLAN_ID = 'a'.repeat(64);
const settle = async (rounds = 30) => { for (let i = 0; i < rounds; i++) await new Promise(setImmediate); };

/**
 * Trabalho simulado com tres planos (raiz de 20 s, `a` de 8 s e `b` invalido): o servidor responde `GET /api/state` pelo
 * plano pedido em `plan=` e registra cada pedido. `held` guarda a resposta do estado da raiz para o teste soltar depois.
 */
async function planPage({ cookie = '', entries = null, holdRoot = false, approvals = {} } = {}) {
  FakeMediaSource.instances = [];
  const env = bootstrapGlobals(cookie);
  const requests = [];
  let list = entries ?? [{ name: null, state: 'ready', error: null }, { name: 'a', state: 'ready', error: null },
    { name: 'b', state: 'invalid', error: { code: 'PLAN_INVALID', message: 'O plan.json não contém JSON válido.' } }];
  const durations = { null: 20, a: 8 };
  const view = name => ({ plan_sha256: `hash-${name ?? 'raiz'}`, sources_fingerprint: `fp-${name ?? 'raiz'}`, frame_rate: 25,
    duration_s: durations[name], segments: [], layers: [], sources: [] });
  const held = [];
  const json = data => new Response(JSON.stringify({ ok: true, data }));
  env.globals.fetch = async (url, options = {}) => {
    const body = options.body ? JSON.parse(options.body) : null;
    requests.push({ url, method: options.method ?? 'GET', body });
    const parsed = new URL(url, 'http://local');
    if (parsed.pathname === '/api/state') {
      const name = parsed.searchParams.get('plan');
      const entry = list.find(item => item.name === name);
      if (entry === undefined) {
        return new Response(JSON.stringify({ ok: false, error: { code: 'PLAN_NOT_FOUND', message: 'O plano informado não existe neste trabalho.' } }),
          { status: 404 });
      }
      const response = () => json({ workdir_name: 'Teste', preferences_id: PLAN_ID, resolutions: ['full', '1/2', '1/3', '1/4'],
        state: entry.state, error: entry.error, plan: entry.state === 'ready' ? view(name) : null,
        approval: approvals[name] ?? { state: 'none', approved_at: null }, plan_name: name, plans: list, plans_error: null });
      if (holdRoot && name === null && requests.filter(item => item.url === '/api/state').length === 2) {
        return new Promise(resolve => held.push(() => resolve(response())));
      }
      return response();
    }
    if (url === '/api/review/open') {
      return json({ lease: `L-${body.plan ?? 'raiz'}`, first_frame: Math.floor(Number(body.t) * 25), rate_num: 25, rate_den: 1,
        duration_s: durations[body.plan ?? null], width: 640, height: 360, audio: false });
    }
    if (url.startsWith('/api/review/video')) {
      const frame = Number(parsed.searchParams.get('frame')), first = Math.floor(frame / 125) * 125;
      return new Response(new Uint8Array([1]), { headers: { ...videoHeaders(first, first + 125), 'X-Editor-Rate': '25' } });
    }
    if (['/api/review/close', '/api/review/heartbeat', '/api/review/cancel'].includes(url)) return json({ closed: true });
    if (url === '/api/approve') return json({ approved_at: '2026-11-12T10:00:00Z', plan_sha256: body.plan_sha256 });
    if (url.startsWith('/api/frame') || url.startsWith('/api/source/frame')) return new Response(new Uint8Array([1]));
    if (url.startsWith('/api/selection') || url.startsWith('/api/source/selection')) return json({ text: 'trecho' });
    throw Error(url);
  };
  const load = await modules(env.globals);
  await load('app.js');
  await settle();
  const select = env.nodes.get('plan-select');
  return {
    env, load, requests, held, select, picker: env.nodes.get('plan-picker'),
    api: await load('api.js'), store: await load('store.js'), player: await load('player.js'), reload: await load('reload.js'),
    texts: () => select.children.map(option => option.textContent),
    choose: async value => { select.value = value; select.dispatchEvent(new Event('change')); await settle(); },
    setList: next => { list = next; },
    opens: () => requests.filter(item => item.url === '/api/review/open'),
    states: () => requests.filter(item => item.url.startsWith('/api/state')).map(item => item.url),
  };
}

test('sem plano escolhido a pagina pede e abre exatamente o que a 2.3.0 pedia, e o seletor lista a raiz e os planos', async () => {
  const page = await planPage();
  assert.deepEqual(page.states(), ['/api/state']);
  assert.equal(page.picker.hidden, false);
  assert.deepEqual(page.texts(), ['Raiz (plan.json)', 'a', 'b, inválido']);
  assert.equal(page.select.value, '');
  assert.equal(page.select.getAttribute('aria-invalid'), null);
  page.player.scrubTo(3);
  await settle();
  const [open] = page.opens();
  assert.deepEqual(Object.keys(open.body), ['plan_sha256', 'sources_fingerprint', 'res', 't']);
  assert.equal(open.body.plan_sha256, 'hash-raiz');
  assert.equal(page.requests.some(item => item.url.includes('plan=')), false, 'nenhum pedido leva plan sem plano escolhido');
  assert.match(page.api.streamUrl(1, '1/2', 25), /^\/api\/stream\?t=[^&]+&res=1%2F2$/);
  assert.equal(page.api.sourceStreamUrl('main', 1, 'full', 25).includes('plan='), false);
});

test('o seletor some quando o trabalho so tem a raiz', async () => {
  const page = await planPage({ entries: [{ name: null, state: 'ready', error: null }] });
  assert.equal(page.picker.hidden, true);
  assert.equal(page.requests.some(item => item.url.includes('plan=')), false);
});

test('com o plano a escolhido toda chamada que depende dele leva plan=a, e a preferencia fica salva', async () => {
  const page = await planPage();
  await page.choose('a');
  assert.deepEqual(page.states(), ['/api/state', '/api/state?plan=a']);
  assert.equal(page.store.state.planName, 'a');
  assert.equal(page.store.state.plan.plan_sha256, 'hash-a');
  assert.equal(page.select.value, 'a');
  assert.match(page.env.document.cookie, new RegExp(`editor-ui-pref-${PLAN_ID}-plan=a`));
  const [open] = page.opens().slice(-1);
  assert.deepEqual(open.body, { plan_sha256: 'hash-a', sources_fingerprint: 'fp-a', res: '1/2', t: open.body.t, plan: 'a' });
  assert.match(page.api.streamUrl(1, 'full', 25), /&plan=a$/);
  assert.match(page.api.sourceStreamUrl('main', 1, 'full', 25), /&plan=a$/);
  await page.api.getFrame(1, 'full', 25);
  await page.api.getSourceFrame('main', 1, 'full', 25);
  await page.api.getSelection(0, 1);
  await page.api.getSourceSelection('main', 0, 1);
  const urls = page.requests.map(item => item.url);
  for (const prefix of ['/api/frame', '/api/source/frame', '/api/selection', '/api/source/selection']) {
    assert.ok(urls.some(url => url.startsWith(prefix) && url.endsWith('&plan=a')), `${prefix} sem plan=a`);
  }
  // O vinculo da revisao segue a lease, que ja e do plano: nada de plan nos pedidos dela.
  for (const item of page.requests.filter(request => request.url.startsWith('/api/review/') && request.url !== '/api/review/open')) {
    assert.equal(item.url.includes('plan='), false);
    assert.equal(item.body === null || !('plan' in item.body), true);
  }
});

test('voltar a raiz tira o plan de todos os pedidos', async () => {
  const page = await planPage();
  await page.choose('a');
  await page.choose('');
  assert.equal(page.store.state.planName, null);
  assert.equal(page.states().at(-1), '/api/state');
  assert.equal(page.api.streamUrl(1, 'full', 25).includes('plan='), false);
  assert.deepEqual(Object.keys(page.opens().at(-1).body), ['plan_sha256', 'sources_fingerprint', 'res', 't']);
});

test('a aprovacao envia o plano da versao que o popup mostrou e o selo e o botao sao do plano exibido', async () => {
  const page = await planPage({ approvals: { a: { state: 'current', approved_at: '2026-11-12T10:00:00Z' },
    b: { state: 'stale', approved_at: null } } });
  const seal = page.env.nodes.get('approval-seal');
  // Raiz sem aprovacao: nenhum selo. Plano `a` aprovado: o selo mostra a hora da aprovacao dele.
  assert.equal(seal.hidden, true);
  assert.equal(seal.textContent, '');
  await page.choose('a');
  assert.equal(seal.hidden, false);
  assert.match(seal.textContent, /^Aprovado às \d{2}:\d{2}$/);
  await page.choose('');
  assert.equal(seal.hidden, true, 'o selo do plano anterior não fica na raiz');
  assert.equal(seal.textContent, '');
  await page.choose('a');
  const button = page.env.nodes.get('btn-approve');
  assert.equal(button.disabled, false);
  const dialog = page.env.nodes.get('approve-dialog');
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event('close')); };
  button.dispatchEvent(new Event('click'));
  assert.equal(page.env.nodes.get('approve-file').textContent, 'plans/a/plan.json');
  // Mesmo que a pagina troque de plano com o popup aberto, a confirmacao leva o plano que ele mostrou.
  page.api.setPlan(null);
  page.env.nodes.get('approve-confirm').dispatchEvent(new Event('click'));
  await settle();
  const posted = page.requests.find(item => item.url === '/api/approve');
  assert.deepEqual(posted.body, { plan_sha256: 'hash-a', sources_fingerprint: 'fp-a', plan: 'a' });
});

test('a aprovacao na raiz envia o corpo da 2.3.0, sem plan', async () => {
  const page = await planPage();
  const dialog = page.env.nodes.get('approve-dialog');
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event('close')); };
  page.env.nodes.get('btn-approve').dispatchEvent(new Event('click'));
  assert.equal(page.env.nodes.get('approve-file').textContent, 'plan.json (raiz)');
  page.env.nodes.get('approve-confirm').dispatchEvent(new Event('click'));
  await settle();
  assert.deepEqual(page.requests.find(item => item.url === '/api/approve').body,
    { plan_sha256: 'hash-raiz', sources_fingerprint: 'fp-raiz' });
});

test('plano invalido aparece marcado, nao abre revisao nem aprovacao e o seletor o anuncia', async () => {
  const page = await planPage();
  const before = page.opens().length;
  await page.choose('b');
  assert.equal(page.store.state.planName, 'b');
  assert.equal(page.store.state.plan, null);
  assert.equal(page.store.state.status, 'invalid');
  assert.equal(page.select.getAttribute('aria-invalid'), 'true');
  assert.match(page.texts()[2], /inválido/);
  assert.equal(page.opens().length, before, 'plano inválido não abre vínculo de revisão');
  assert.equal(page.env.nodes.get('btn-approve').disabled, true);
  page.env.nodes.get('btn-approve').dispatchEvent(new Event('click'));
  assert.equal(page.requests.some(item => item.url === '/api/approve'), false);
  await page.choose('a');
  assert.equal(page.select.getAttribute('aria-invalid'), null);
  assert.ok(page.opens().length > before);
});

test('trocar de plano com o player tocando pausa, limita o cursor a nova duracao e nao retoma sozinho', async () => {
  const page = await planPage();
  page.player.scrubTo(15);
  await settle();
  page.player.play();
  await settle();
  assert.equal(page.store.state.playing, true);
  const video = page.env.nodes.get('video');
  const opens = page.opens().length;
  await page.choose('a');
  assert.equal(page.store.state.playing, false, 'a troca pausa');
  assert.ok(page.store.state.cursor <= 8, `o cursor foi limitado a duracao do plano novo: ${page.store.state.cursor}`);
  await settle(60);
  assert.equal(page.store.state.playing, false, 'a reproducao nao volta sozinha');
  assert.equal(video.paused, true);
  assert.ok(page.opens().length > opens);
  assert.equal(page.opens().at(-1).body.plan, 'a');
  assert.ok(page.requests.filter(item => item.url === '/api/review/close').length >= 1, 'o vinculo do plano anterior foi liberado');
});

test('resposta de estado de outro plano que ainda estava em voo e descartada na troca', async () => {
  const page = await planPage({ holdRoot: true });
  const pending = page.reload.refreshNow();
  await settle();
  await page.choose('a');
  assert.equal(page.store.state.plan.plan_sha256, 'hash-a');
  page.held.forEach(release => release());
  await pending;
  await settle();
  assert.equal(page.store.state.plan.plan_sha256, 'hash-a', 'a raiz atrasada não substitui o plano exibido');
  assert.equal(page.store.state.planName, 'a');
});

test('o ultimo plano escolhido e restaurado na primeira leitura, sem passar pela raiz', async () => {
  const page = await planPage({ cookie: `editor-ui-pref-${PLAN_ID}-plan=a` });
  assert.deepEqual(page.states(), ['/api/state', '/api/state?plan=a']);
  assert.equal(page.store.state.planName, 'a');
  assert.equal(page.store.state.plan.plan_sha256, 'hash-a');
  assert.equal(page.select.value, 'a');
  assert.ok(page.opens().every(item => item.body.plan === 'a'), 'nenhuma revisão foi aberta na raiz');
});

test('preferencia de plano que nao existe mais e ignorada e a pagina fica na raiz', async () => {
  const page = await planPage({ cookie: `editor-ui-pref-${PLAN_ID}-plan=sumiu` });
  assert.deepEqual(page.states(), ['/api/state']);
  assert.equal(page.store.state.planName, null);
});

test('plano exibido que saiu de plans/ devolve a pagina a raiz, pela resposta 404 do servidor', async () => {
  const page = await planPage();
  await page.choose('a');
  page.setList([{ name: null, state: 'ready', error: null }, { name: 'b', state: 'invalid', error: null }]);
  await page.reload.refreshNow();
  await settle();
  assert.equal(page.store.state.planName, null);
  assert.equal(page.store.state.plan.plan_sha256, 'hash-raiz');
  assert.equal(page.states().at(-1), '/api/state');
});

// --- Trilhas de audio_tracks no modo Fonte (phase 17, passo 7: A15) ---

/** Texto de todos os nos criados pela pagina, de `nodes` e dos filhos de cada um, para conferir o que o painel desenhou. */
function renderedTexts(env) {
  const texts = [];
  const seen = new Set();
  const visit = node => {
    if (!node || seen.has(node)) return;
    seen.add(node);
    if (typeof node.textContent === 'string' && node.textContent) texts.push(node.textContent);
    (node.children ?? []).forEach(visit);
  };
  env.nodes.forEach(visit);
  return texts;
}

test('A15: o painel e o Alt+clique do modo Fonte rotulam o uso da trilha sem quebrar no tipo novo', async () => {
  FakeMediaSource.instances = [];
  const uses = [
    { kind: 'track', index: 1, role: 'music', source_in_s: 2, source_out_s: 4, start_s: 1, end_s: 3, loop: false },
    { kind: 'track', index: 2, role: 'effect', source_in_s: 8, source_out_s: 10, start_s: 2, end_s: 6, loop: true },
  ];
  const plan = { plan_sha256: 'a', sources_fingerprint: 'b', frame_rate: 25, duration_s: 6, segments: [], layers: [],
    sources: [{ id: 'voice', kind: 'audio', duration_s: 10, frame_rate: 25, available: true, used_count: 2, uses }] };
  const env = bootstrapGlobals('', plan);
  const base = env.globals.fetch;
  env.globals.fetch = async (url, options) => {
    if (url.startsWith('/api/source/selection')) {
      return new Response(JSON.stringify({ ok: true, data: { text: 'trecho', status: 'used', source_kind: 'audio',
        start_s: 2, end_s: 4, duration_s: 2, start_timecode: '00:00:02:00', end_timecode: '00:00:04:00', duration_timecode: '00:00:02:00',
        parts: [{ kind: 'track', index: 1, role: 'music', loop: false, source_in_s: 2, source_out_s: 4, start_s: 1, end_s: 3,
          start_timecode: '00:00:01:00', end_timecode: '00:00:03:00' }] } }));
    }
    return base(url, options);
  };
  const load = await modules(env.globals);
  await load('app.js');
  await settle();
  const sources = await load('sources.js'), store = await load('store.js');

  sources.openSource('voice', { range: { start: 2, end: 4 } });
  await settle();
  assert.ok(renderedTexts(env).some(text => text.includes('Trilha 1 (music)')), 'o painel não rotulou a trilha');

  sources.goToUsedPart(2.5);
  assert.equal(store.state.mode, 'assembly');
  assert.ok(Math.abs(store.state.cursor - 1.5) < 0.04, 'o Alt+clique leva ao ponto da montagem que a trilha toca (colado na grade)');
});

// --- Phase 18: trilhas e crossfade na timeline -------------------------------------------------------------------------------

/** Contexto 2D que registra, na ordem, toda chamada e atribuição de propriedade, para comparar o que a timeline desenha. */
function opsContext(ops) {
  const props = {};
  return new Proxy({}, {
    get: (_target, key) => {
      if (key === 'createPattern') return () => ({ setTransform() {} });
      if (key === 'measureText') return text => ({ width: 6 * String(text).length });
      if (key in props) return props[key];
      return (...args) => { ops.push([key, ...args]); };
    },
    set: (_target, key, value) => { props[key] = value; ops.push(['set', key, typeof value === 'object' ? 'pattern' : value]); return true; },
  });
}

/** Plano de 12 s com J e L nos áudios, camadas e legendas, e (opcional) `audio_tracks` e crossfade no corte 1. */
function timelinePlan({ audioTracks = null, crossfade = false } = {}) {
  const segment = (index, start, end, audioStart, audioEnd, extra = {}) => ({ index, start_s: start, end_s: end, duration_s: end - start,
    audio_start_s: audioStart, audio_end_s: audioEnd, source_id: 'main', source_in_s: start, source_out_s: end, fit: 'preserve',
    audio_mode: 'keep', tracks: [{ source_id: 'main', in_s: audioStart, out_s: audioEnd, gain_db: 0, loop: false }], ...extra });
  const plan = { plan_sha256: 'a', sources_fingerprint: 'b', frame_rate: 25, duration_s: 12,
    segments: [
      segment(1, 0, 4, 0, crossfade ? 4 : 4.5, crossfade ? { crossfade_out_s: 0.5 } : {}),
      segment(2, 4, 8, 3.5, 8, crossfade ? { crossfade_in_s: 0.5 } : {}),
      segment(3, 8, 12, 8, 12),
    ],
    layers: [{ index: 1, type: 'text', start_s: 1, end_s: 3, text: 'Olá' }, { index: 2, type: 'image', start_s: 5, end_s: 7, source_id: 'logo' }],
    captions: { items: 1, unplaced: [], occurrences: [{ item: 1, start_s: 0.5, end_s: 1.5, text: 'Primeira fala' }] },
    sources: [] };
  if (audioTracks) plan.audio_tracks = audioTracks;
  return plan;
}

/** Sobe o app real com o plano, redireciona o canvas da timeline para um contexto que registra e devolve o necessário para desenhar e interagir. */
async function timelineScenario(plan, options = {}) {
  return timelineScenarioWith(plan, options, new Map());
}

/** `timelineScenario` com nós extras do DOM falso (por id) registrados antes de o app subir. */
async function timelineScenarioWith(plan, { width = 800, height = 400, realColors = false, wrapFetch = null, extraGlobals = {} } = {}, extraNodes) {
  FakeMediaSource.instances = [];
  const env = bootstrapGlobals('', plan), draws = [], ops = [];
  for (const [id, node] of extraNodes) env.nodes.set(id, node);
  const canvas = new FakeElement('canvas'), scroller = new FakeElement();
  canvas.getContext = () => opsContext(ops);
  canvas.getBoundingClientRect = () => ({ left: 0, top: 0, width, height });
  canvas.setPointerCapture = () => {}; canvas.hasPointerCapture = () => false; canvas.releasePointerCapture = () => {};
  scroller.scrollLeft = 0; scroller.scrollTop = 0; scroller.clientWidth = width; scroller.clientHeight = height;
  env.nodes.set('tl-canvas', canvas); env.nodes.set('tl-scroller', scroller);
  env.globals.requestAnimationFrame = fn => { draws.push(fn); return draws.length; };
  if (realColors) {
    const tokens = await cssTokens();
    env.globals.getComputedStyle = () => ({ getPropertyValue: name => tokens[name.trim()] ?? '' });
  }
  if (wrapFetch) env.globals.fetch = wrapFetch(env.globals.fetch);
  Object.assign(env.globals, extraGlobals);
  const load = await modules(env.globals);
  await load('app.js');
  await settle();
  const flush = () => { ops.length = 0; while (draws.length) draws.shift()(); return ops.slice(); };
  return { env, canvas, flush, load, ops };
}

/** Resumo estável do desenho: SHA-256 da lista de operações (ordem, nomes e argumentos). */
const opsDigest = ops => createHash('sha256').update(JSON.stringify(ops)).digest('hex');

// Registro do desenho da timeline, de um plano com J, L, camadas e legendas, sem trilhas e sem crossfade, no tamanho padrão
// do cenário (800x400). O A18 (phase 18) exige que o desenho desse plano só mude por decisão explícita, operação por
// operação. Regravado em 2026-11-29 na reskin da marca MovIA (Etapa 2, R5, decisão D1 do plano aprovado): cabeça de faixa
// de 132 px com nome e código, linhas de 24 px, faixa vazia fina, bloco tingido com filete, seleção com etiquetas I e O.
// Até a 2.18.0 o valor era '887051ca7546b70c64361953e869820726f639e1f6c9dfcb215d5a586d91035a'.
const TIMELINE_DRAW_DIGEST = '279a732f9743308aa5f398597c1a0c3ac852c17426ed1323f44c37eae3943935';

test('A18: sem audio_tracks e sem crossfade a timeline desenha operação por operação o registro aprovado', async () => {
  const scenario = await timelineScenario(timelinePlan());
  const ops = scenario.flush();
  assert.ok(ops.length > 100, 'a timeline desenhou o plano');
  assert.equal(opsDigest(ops), TIMELINE_DRAW_DIGEST);
});

test('timeline medida com a área zerada desenha no primeiro pedido de desenho depois que a área cresce, sem aviso de tamanho', async () => {
  // Monitor grande (S04E53, 2026-11-29): a timeline ficava vazia até redimensionar a janela. O harness não tem
  // `ResizeObserver` real, como o navegador que perde o aviso: só o próximo desenho pode encontrar a medida nova.
  const scenario = await timelineScenario(timelinePlan(), { width: 0, height: 0 });
  assert.equal(scenario.flush().length, 0, 'com a área zerada nada é desenhado');
  const scroller = scenario.env.nodes.get('tl-scroller');
  scroller.clientWidth = 800; scroller.clientHeight = 400;
  (await scenario.load('timeline.js')).requestDraw();
  const ops = scenario.flush();
  assert.ok(ops.length > 100, 'a timeline desenhou o plano assim que a área cresceu');
  assert.equal(scenario.canvas.width, 800);
  assert.equal(scenario.canvas.height, 400);
});

/** Tokens `--nome: valor` do `:root` de `app.css`: o harness devolve token vazio em `getComputedStyle`, então o teste lê os reais. */
async function cssTokens() {
  const css = await readFile(resolve(STATIC, 'app.css'), 'utf8');
  const root = css.slice(css.indexOf(':root {'), css.indexOf('}', css.indexOf(':root {')));
  return Object.fromEntries([...root.matchAll(/(--[\w-]+):\s*([^;]+);/g)].map(([, name, value]) => [name, value.trim()]));
}

/** Contraste WCAG entre duas cores `#rrggbb`. */
function contrastRatio(a, b) {
  const luminance = hex => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  const [high, low] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (high + 0.05) / (low + 0.05);
}

/** Trilha de `audio_tracks` como a visão do servidor a entrega (padrões aplicados; `source_out_s` sem loop é `in_s` + duração). */
const audioTrack = (source_id, role, start_s, end_s, extra = {}) => ({ source_id, role, start_s, end_s, in_s: 0, gain_db: 0, loop: false,
  fade_in_s: 0, fade_out_s: 0, gain_points: [], source_out_s: (extra.in_s ?? 0) + end_s - start_s, ...extra });

/** Textos desenhados pelo canvas com a posição vertical: `[texto, y]`, na ordem. */
const drawnTexts = ops => ops.filter(op => op[0] === 'fillText').map(op => [op[1], op[3]]);

test('A12: trilhas de voz e de música ganham faixas Voz e Música abaixo das de áudio, sem Efeitos, com cor própria e contraste', async () => {
  const plan = timelinePlan({ audioTracks: [audioTrack('vozfonte', 'voice', 1, 6), audioTrack('musfonte', 'music', 2, 10)] });
  const ops = (await timelineScenario(plan, { realColors: true })).flush();
  const texts = drawnTexts(ops), labelY = name => texts.find(([text]) => text === name)?.[1];
  assert.ok(labelY('Voz') !== undefined && labelY('Música') !== undefined, 'faltou o rótulo de uma faixa de papel');
  assert.equal(labelY('Efeitos'), undefined, 'o papel ausente não pode ganhar faixa');
  assert.ok(labelY('A1') < labelY('Voz') && labelY('Voz') < labelY('Música'), 'as faixas de papel vêm abaixo do áudio dos segmentos');
  const tokens = await cssTokens();
  const fills = new Set(ops.filter(op => op[0] === 'set' && op[1] === 'fillStyle').map(op => op[2]));
  assert.ok(fills.has(tokens['--lane-voice']) && fills.has(tokens['--lane-music']), 'cada papel desenha na própria cor');
  assert.equal(fills.has(tokens['--lane-effect']), false);
  assert.equal(new Set([tokens['--lane-voice'], tokens['--lane-music'], tokens['--lane-effect'], tokens['--lane-audio']]).size, 4);
  // Contraste: o rótulo da faixa (muted sobre o painel) e o texto do bloco (o de maior contraste, branco ou o tom escuro).
  assert.ok(contrastRatio(tokens['--text-muted'], tokens['--bg-panel']) >= 4.5, 'rótulo da faixa');
  for (const role of ['voice', 'music', 'effect']) {
    const fill = tokens[`--lane-${role}`];
    assert.ok(Math.max(contrastRatio('#ffffff', fill), contrastRatio(tokens['--accent-text'], fill)) >= 4.5, `texto do bloco ${role}`);
  }
  const blockText = texts.filter(([text]) => text === 'vozfonte' || text === 'musfonte');
  assert.equal(blockText.length, 2, 'o bloco de cada trilha mostra a fonte');
});

/**
 * Semântica da timeline, sem depender de pixels (Etapa 2, passo 0): o que o humano encontra ao passar o ponteiro e ao
 * usar Alt+clique. A escala tempo->x é calibrada por dois cliques de scrub, e cada coluna de tempo é varrida de cima a
 * baixo; o resultado é, por tempo, o conjunto de dicas encontradas e o intervalo que o Alt+clique de cada uma seleciona.
 * Vale antes e depois da reskin, que muda cores, rótulos e alturas das faixas, mas não o que cada bloco é nem o que seleciona.
 */
async function timelineSemantics(plan, times) {
  const scenario = await hoverScenario(plan, { realColors: true });
  scenario.flush();
  const store = await scenario.load('store.js');
  const fire = (type, x, y, extra = {}) => scenario.canvas.dispatchEvent(Object.assign(new Event(type),
    { clientX: x, clientY: y, button: 0, pointerId: 1, ...extra }));
  const rulerY = 2;
  const cursorAt = x => { fire('pointerdown', x, rulerY + 300); fire('pointerup', x, rulerY + 300); return store.state.cursor; };
  const [xa, xb] = [300, 700], [ta, tb] = [cursorAt(xa), cursorAt(xb)];
  const xAt = seconds => xa + (seconds - ta) * (xb - xa) / (tb - ta);
  const result = [];
  for (const seconds of times) {
    const blocks = [];
    for (let y = 0; y < 400; y++) {
      fire('pointermove', xAt(seconds), y);
      const tip = scenario.tip.hidden ? '' : scenario.tip.textContent;
      if (!tip || blocks.at(-1)?.tip === tip) continue;
      fire('pointerdown', xAt(seconds), y, { altKey: true });
      blocks.push({ tip, marks: plain(store.state.marks) });
      store.state.marks = { start: null, end: null };
    }
    // A ordem vertical das faixas é escolha de layout; o registro guarda o conjunto, em ordem estável.
    result.push({ seconds, blocks: blocks.sort((a, b) => a.tip.localeCompare(b.tip)) });
  }
  return result;
}

// Registro de 2026-11-29 (CLI 2.18.0), antes da reskin: plano do A18 com uma trilha de música. Mudar só junto de uma
// mudança aprovada de conteúdo de dica ou de seleção, nunca por mudança só visual.
const TIMELINE_SEMANTICS_DIGEST = 'dc378b641f19fd46ebfcbf1368018076ac09779548831d4ca56f6cfa1b401ffb';

test('Etapa 2: a timeline mantém, por tempo, as dicas dos blocos e o intervalo do Alt+clique de cada um', async () => {
  const plan = timelinePlan({ audioTracks: [audioTrack('musfonte', 'music', 2, 10)] });
  const semantics = await timelineSemantics(plan, [0.7, 2.4, 4.2, 6, 9.5]);
  assert.ok(semantics.every(column => column.blocks.length >= 2), 'cada coluna cruza ao menos vídeo e áudio');
  if (process.env.EDITOR_RECORD_SEMANTICS) console.log(JSON.stringify(semantics, null, 1));
  assert.equal(createHash('sha256').update(JSON.stringify(semantics)).digest('hex'), TIMELINE_SEMANTICS_DIGEST);
});

test('A13: duas trilhas de música sobrepostas ocupam duas linhas da faixa Música', async () => {
  const plan = timelinePlan({ audioTracks: [audioTrack('mus1', 'music', 1, 6), audioTrack('mus2', 'music', 3, 9)] });
  const texts = drawnTexts((await timelineScenario(plan, { realColors: true })).flush());
  assert.equal(texts.filter(([text]) => text === 'Música').length, 1, 'uma faixa só para o papel');
  const first = texts.find(([text]) => text === 'mus1')[1], second = texts.find(([text]) => text === 'mus2')[1];
  // `ROW_H` + `ROW_GAP` de `timeline.js`: 18 + 2 até a 2.18.0, 24 + 2 na marca MovIA (Etapa 2, R5).
  assert.equal(second - first, 26, 'a segunda trilha fica na linha de baixo (altura da linha mais o espaço)');
  const single = drawnTexts((await timelineScenario(timelinePlan({ audioTracks: [audioTrack('mus1', 'music', 1, 6), audioTrack('mus2', 'music', 6.5, 9)] }),
    { realColors: true })).flush());
  assert.equal(single.find(([text]) => text === 'mus2')[1], single.find(([text]) => text === 'mus1')[1], 'sem sobreposição as duas ficam na mesma linha');
});

/** Mesmo cenário da timeline com a zona e a dica do DOM falso, para o ponteiro mostrar a dica de um bloco. */
async function hoverScenario(plan, options = {}) {
  const zone = new FakeElement(), tip = new FakeElement();
  zone.getBoundingClientRect = () => ({ left: 0, top: 0, width: 800, height: 400 });
  const scenario = await timelineScenarioWith(plan, options, new Map([['timeline', zone], ['tl-tip', tip]]));
  return { ...scenario, tip };
}

/** Largura da cabeça das faixas em `timeline.js` (`LABEL_W`): 72 px até a 2.18.0, 132 px na marca MovIA (Etapa 2, R5). */
const LABEL_W = 132;
const FIT_PPS = (800 - LABEL_W - 24) / 12;
/** Posição horizontal (px do canvas) de um instante da montagem de 12 s no zoom inicial de 800 px. */
const xAtSeconds = seconds => LABEL_W + seconds * FIT_PPS;

test('A14: o bloco da trilha mostra as rampas de fade e a linha de ganho na escala da trilha', async () => {
  const track = audioTrack('musfonte', 'music', 2, 8, { gain_db: -3, fade_in_s: 1, fade_out_s: 1.5,
    gain_points: [{ t_s: 1, gain_db: 0 }, { t_s: 3, gain_db: -12 }] });
  const ops = (await timelineScenario(timelinePlan({ audioTracks: [track] }), { realColors: true })).flush();
  // Segmentos de reta (moveTo seguido de lineTo) dentro do bloco da trilha, de x1 a x2.
  const x1 = xAtSeconds(2), x2 = xAtSeconds(8), near = (a, b) => Math.abs(a - b) < 0.01;
  const strokes = [];
  let path = [];
  for (const op of ops) {
    if (op[0] === 'beginPath') path = [];
    else if (op[0] === 'moveTo') path = [[op[1], op[2]]];
    else if (op[0] === 'lineTo') path.push([op[1], op[2]]);
    else if (op[0] === 'stroke' && path.length >= 2) strokes.push(path);
  }
  const rampIn = strokes.find(p => p.length === 2 && near(p[0][0], x1) && near(p[1][0], x1 + FIT_PPS) && p[1][1] < p[0][1]);
  const rampOut = strokes.find(p => p.length === 2 && near(p[0][0], x2 - 1.5 * FIT_PPS) && near(p[1][0], x2) && p[1][1] > p[0][1]);
  assert.ok(rampIn, 'rampa de subida do fade-in de 1 s');
  assert.ok(rampOut, 'rampa de descida do fade-out de 1,5 s');
  // Altura da linha do bloco (`ROW_H`): 18 px até a 2.18.0, 24 px na marca MovIA (Etapa 2, R5).
  assert.equal(rampIn[0][1] - rampIn[1][1], 24, 'a rampa vai da base ao topo do bloco');
  const gainLine = strokes.find(p => p.length >= 4 && near(p[0][0], x1) && near(p[p.length - 1][0], x2));
  assert.ok(gainLine, 'linha de ganho do começo ao fim do bloco');
  const ys = gainLine.map(([, y]) => y), top = Math.min(...ys), bottom = Math.max(...ys);
  assert.equal(bottom - top, 18, 'a escala vai do menor ao maior ganho da trilha, com folga de 3 px');
  assert.ok(near(gainLine[0][1], top) || near(gainLine[1][1], top), 'o ganho maior (-3 dB) fica no alto');
  assert.ok(near(gainLine[gainLine.length - 1][1], bottom), 'o ganho menor (-15 dB) fica embaixo');
});

test('A14: a dica do bloco da trilha mostra o papel, os intervalos e o ganho em dB sob o ponteiro', async () => {
  const track = audioTrack('musfonte', 'music', 2, 8, { in_s: 10, gain_db: -3, gain_points: [{ t_s: 1, gain_db: 0 }, { t_s: 3, gain_db: -12 }] });
  const scenario = await hoverScenario(timelinePlan({ audioTracks: [track] }), { realColors: true });
  const ops = scenario.flush();
  const rowY = drawnTexts(ops).find(([text]) => text === 'Música')[1];
  const move = (seconds) => {
    const event = Object.assign(new Event('pointermove'), { clientX: xAtSeconds(seconds), clientY: rowY, button: 0 });
    scenario.canvas.dispatchEvent(event);
    return scenario.tip.textContent;
  };
  const text = move(4);
  assert.match(text, /Trilha 1 \(Música\)/);
  assert.match(text, /musfonte/);
  assert.match(text, /Montagem 2\.000 s a 8\.000 s/);
  assert.match(text, /Fonte 10\.000 s a 16\.000 s/);
  assert.match(text, /-9\.0 dB/, 'em 4 s a trilha está a meio caminho entre 0 e -12 dB dos pontos, mais o ganho de -3 dB');
  assert.match(move(2.2), /-3\.0 dB/, 'antes do primeiro ponto vale o primeiro ponto (0 dB) mais o ganho da trilha');
  assert.match(move(7), /-15\.0 dB/, 'depois do último ponto vale o último ponto');
});

test('A14: a dica da trilha em loop mostra o fim do intervalo na fonte vindo do servidor, nao in_s mais a duracao', async () => {
  // Trilha de 0 a 20 s em loop sobre uma fonte de 6 s: o servidor lê a fonte de `in_s` a `source_out_s` (6 s) e repete.
  const track = audioTrack('efeito', 'effect', 0, 20, { loop: true, in_s: 1, source_out_s: 6 });
  const scenario = await hoverScenario(timelinePlan({ audioTracks: [track] }), { realColors: true });
  const rowY = drawnTexts(scenario.flush()).find(([text]) => text === 'Efeitos')[1];
  scenario.canvas.dispatchEvent(Object.assign(new Event('pointermove'), { clientX: xAtSeconds(3), clientY: rowY, button: 0 }));
  const text = scenario.tip.textContent;
  assert.match(text, /Fonte 1\.000 s a 6\.000 s, em loop/);
  assert.doesNotMatch(text, /21\.000/);
});

/** Segmentos de reta isolados (moveTo, lineTo, stroke) que sobem ou descem, em px do canvas: `[[x1, y1], [x2, y2]]`. */
function slantedStrokes(ops) {
  const found = [];
  let path = [];
  for (const op of ops) {
    if (op[0] === 'beginPath') path = [];
    else if (op[0] === 'moveTo') path = [[op[1], op[2]]];
    else if (op[0] === 'lineTo') path.push([op[1], op[2]]);
    else if (op[0] === 'stroke' && path.length === 2 && path[0][0] !== path[1][0] && path[0][1] !== path[1][1]) found.push(path);
  }
  return found;
}

test('A15: corte com crossfade mostra duas rampas cruzadas sobre a hachura e o mesmo corte sem crossfade so a hachura', async () => {
  const withCrossfade = slantedStrokes((await timelineScenario(timelinePlan({ crossfade: true }))).flush());
  const xa = xAtSeconds(3.5), xb = xAtSeconds(4), near = (a, b) => Math.abs(a - b) < 0.01;
  const inOverlap = withCrossfade.filter(([[x1], [x2]]) => near(x1, xa) && near(x2, xb));
  assert.equal(inOverlap.filter(([[, y1], [, y2]]) => y2 < y1).length, 2, 'uma rampa que sobe em cada bloco do corte');
  assert.equal(inOverlap.filter(([[, y1], [, y2]]) => y2 > y1).length, 2, 'uma rampa que desce em cada bloco do corte');
  assert.equal(withCrossfade.length, 4, 'nada alem das duas rampas cruzadas nos dois blocos');
  const plain = timelinePlan();
  plain.segments[0].audio_end_s = 4; // mesmo corte J de 0,5 s, sem o campo
  const without = (await timelineScenario(plain)).flush();
  assert.equal(slantedStrokes(without).length, 0, 'sem crossfade so a hachura, sem rampas');
  assert.ok(without.some(op => op[0] === 'fillRect'), 'a hachura segue desenhada');
});

test('A16: Alt+clique num bloco de trilha seleciona o intervalo exato dela e o Copiar para IA leva a secao Trilhas', async () => {
  const track = audioTrack('musfonte', 'music', 2.013, 7.987);
  const requests = [];
  let copied = null;
  const text = ['Trecho', 'Trilhas:', '- Trilha 1 (music): fonte "musfonte"', 'Pedido:'].join('\n');
  const wrapFetch = base => async (url, options) => {
    if (url.startsWith('/api/selection')) {
      requests.push(url);
      return new Response(JSON.stringify({ ok: true, data: { text, start_s: 2.013, end_s: 7.987, duration_s: 5.974, start_timecode: '00:00:02:00',
        end_timecode: '00:00:07:24', duration_timecode: '00:00:05:24', segments: [], layers: [], captions: [],
        tracks: [{ index: 1, source_id: 'musfonte', role: 'music', loop: false, source_in_s: 0, source_out_s: 5.974, start_s: 2.013, end_s: 7.987 }] } }));
    }
    return base(url, options);
  };
  const navigator = { clipboard: { writeText: async value => { copied = value; } } };
  const scenario = await hoverScenario(timelinePlan({ audioTracks: [track] }), { realColors: true, wrapFetch, extraGlobals: { navigator } });
  const ops = scenario.flush();
  const rowY = drawnTexts(ops).find(([name]) => name === 'Música')[1];
  scenario.canvas.dispatchEvent(Object.assign(new Event('pointerdown'), { clientX: xAtSeconds(5), clientY: rowY, button: 0, altKey: true, pointerId: 1 }));
  await settle();
  const store = await scenario.load('store.js'), panel = await scenario.load('panel.js');
  assert.deepEqual(plain(store.state.marks), { start: 2.013, end: 7.987 }, 'a seleção cobre o intervalo exato da trilha, sem colar na grade');
  assert.equal(requests.length, 1);
  assert.match(requests[0], /start=2\.013/);
  assert.match(requests[0], /end=7\.987/);
  await panel.copySelection();
  assert.match(copied, /Trilhas:\n- Trilha 1 \(music\)/);
});

/** Resposta de `/api/selection` do servidor, com ou sem `tracks` (a chave só existe quando o plano tem `audio_tracks`). */
function selectionPayload(withTracks) {
  const data = { text: 'trecho', start_s: 2, end_s: 6, duration_s: 4, start_timecode: '00:00:02:00', end_timecode: '00:00:06:00',
    duration_timecode: '00:00:04:00',
    segments: [{ index: 1, source_id: 'main', video: { source_in_s: 2, source_out_s: 4 }, audio_cut: null }],
    layers: [{ index: 1, type: 'text', text: 'Olá', start_s: 1, end_s: 3 }], captions: [] };
  if (withTracks) {
    data.tracks = [
      { index: 1, source_id: 'musfonte', role: 'music', loop: false, source_in_s: 0, source_out_s: 5.974, start_s: 2.013, end_s: 7.987 },
      { index: 2, source_id: 'efeito', role: 'effect', loop: true, source_in_s: 1, source_out_s: 3, start_s: 3, end_s: 6 },
    ];
  }
  return data;
}

/** Sobe o app, seleciona [2, 6] s no modo Montagem e devolve os títulos das seções do painel e o texto dos itens. */
async function panelSections(withTracks) {
  const wrapFetch = base => async (url, options) => url.startsWith('/api/selection')
    ? new Response(JSON.stringify({ ok: true, data: selectionPayload(withTracks) }))
    : base(url, options);
  const scenario = await timelineScenarioWith(timelinePlan(), { wrapFetch }, new Map());
  const selection = await scenario.load('selection.js');
  selection.selectRange(2, 6, { exact: true });
  await settle();
  const sections = scenario.env.nodes.get('panel-body').children.filter(node => node.tagName === 'SECTION');
  return sections.map(node => ({ title: node.children[0].textContent, text: JSON.stringify(plainNode(node)) }));
}

/** Árvore de textos de um nó do DOM falso (para conferir o conteúdo sem depender de seletores). */
const plainNode = node => ({ text: node.textContent ?? '', children: (node.children ?? []).map(plainNode) });

test('A17: com trecho que uma trilha cruza o painel mostra Trilhas depois de Segmentos com papel, fonte e intervalos', async () => {
  const sections = await panelSections(true);
  assert.deepEqual(sections.map(section => section.title), ['Segmentos', 'Trilhas', 'Camadas', 'Legendas']);
  const tracks = sections[1].text;
  for (const expected of ['Trilha 1', 'Música', 'musfonte', '0.000 s a 5.974 s', '2.013 s a 7.987 s', 'Trilha 2', 'Efeitos', 'em loop']) {
    assert.ok(tracks.includes(expected), `a seção Trilhas deve citar ${expected}`);
  }
});

test('A18: sem audio_tracks o painel Trecho não ganha a seção Trilhas e segue com as seções da 2.9.0', async () => {
  const sections = await panelSections(false);
  assert.deepEqual(sections.map(section => section.title), ['Segmentos', 'Camadas', 'Legendas']);
});

test('A19: três papéis e um corte com crossfade percorrem abrir, selecionar, Alt+clique e dica sem erro no console', async () => {
  const errors = [];
  const consoleStub = { ...console, error: (...args) => errors.push(args), warn: (...args) => errors.push(args) };
  const plan = timelinePlan({ crossfade: true, audioTracks: [audioTrack('vozfonte', 'voice', 1, 6, { fade_in_s: 0.5 }),
    audioTrack('musfonte', 'music', 2, 10, { fade_out_s: 1, gain_points: [{ t_s: 1, gain_db: -6 }] }), audioTrack('efeito', 'effect', 5, 7, { loop: true })] });
  const wrapFetch = base => async (url, options) => url.startsWith('/api/selection')
    ? new Response(JSON.stringify({ ok: true, data: selectionPayload(true) })) : base(url, options);
  const scenario = await hoverScenario(plan, { realColors: true, wrapFetch, extraGlobals: { console: consoleStub } });
  const ops = scenario.flush();
  const texts = drawnTexts(ops);
  for (const label of ['Voz', 'Música', 'Efeitos']) assert.ok(texts.some(([text]) => text === label), `faixa ${label}`);
  const rowY = name => texts.find(([text]) => text === name)[1];
  const fire = (type, seconds, name, extra = {}) => scenario.canvas.dispatchEvent(Object.assign(new Event(type),
    { clientX: xAtSeconds(seconds), clientY: rowY(name), button: 0, pointerId: 1, ...extra }));
  for (const [seconds, name] of [[3, 'Voz'], [5, 'Música'], [6, 'Efeitos'], [3.75, 'A1']]) {
    fire('pointermove', seconds, name);
    fire('pointerdown', seconds, name, { altKey: true });
    await settle();
    scenario.flush();
  }
  assert.deepEqual(errors, [], 'o console não pode registrar erro nem aviso');
});

test('A14: trilha sem variação de ganho não desenha a linha de ganho e mantém as rampas de fade', async () => {
  const track = audioTrack('musfonte', 'music', 2, 8, { gain_db: -3, fade_in_s: 1 });
  const strokes = slantedStrokes((await timelineScenario(timelinePlan({ audioTracks: [track] }), { realColors: true })).flush());
  assert.equal(strokes.length, 1, 'só a rampa do fade-in, sem reta de ganho cortando o nome da fonte');
});

test('A12: o rotulo do bloco de trilha fica fora das rampas de fade e mantem 4,5:1 sobre a cor de fundo', async () => {
  const tracks = [audioTrack('vozfonte', 'voice', 1, 6, { fade_in_s: 0.5, fade_out_s: 0.5 }),
    audioTrack('musfonte', 'music', 0, 9, { fade_in_s: 1, fade_out_s: 1.5 })];
  const scenario = await timelineScenario(timelinePlan({ audioTracks: tracks }), { realColors: true });
  const ops = scenario.flush();
  const tokens = await cssTokens();
  // Na marca MovIA (Etapa 2, R5) o fundo do bloco é a cor do papel tingida sobre o painel (`mixHex` de `timeline.js`, a mesma
  // regra do desenho), não mais a cor cheia: o contraste de 4,5:1 vale sobre esse fundo real.
  const { mixHex, TINT } = await scenario.load('timeline.js');
  const labels = ops.map((op, index) => ({ op, index })).filter(({ op }) => op[0] === 'fillText' && ['vozfonte', 'musfonte'].includes(op[1]));
  assert.equal(labels.length, 2, 'cada bloco de trilha mostra a fonte');
  for (const { op: [, text, x], index } of labels) {
    const track = tracks.find(item => item.source_id === text), role = track.role;
    const left = xAtSeconds(track.start_s) + track.fade_in_s * FIT_PPS, right = xAtSeconds(track.end_s) - track.fade_out_s * FIT_PPS;
    assert.ok(x >= left - 1e-6, `${text}: o texto começa dentro da rampa do fade-in`);
    assert.ok(x + 6 * text.length <= right + 1e-6, `${text}: o texto termina dentro da rampa do fade-out`);
    const fill = ops.slice(0, index).findLast(op => op[0] === 'set' && op[1] === 'fillStyle')[2];
    const background = mixHex(tokens[`--lane-${role}`], tokens['--bg-panel'], TINT);
    assert.ok(contrastRatio(fill, background) >= 4.5, `${text}: contraste do rótulo sobre o fundo do bloco`);
  }
});

// Phase 21, A14: o aviso de cor aproximada do player. O DOM é uma borda simulada (elementos que aceitam qualquer chamada);
// o player e o store são os módulos reais.
function fakeDom() {
  const elements = new Map();
  const element = () => new Proxy({ hidden: true, dataset: {}, style: {}, textContent: '', children: [], value: '' }, {
    get: (target, key) => (key in target ? target[key] : (key === 'classList' ? { add() {}, remove() {}, toggle() {}, contains: () => false }
      : (...args) => (key === 'querySelector' || key === 'closest' ? element() : (key === 'querySelectorAll' ? [] : undefined)))),
    set: (target, key, value) => { target[key] = value; return true; },
  });
  const document = {
    getElementById: (id) => { if (!elements.has(id)) elements.set(id, element()); return elements.get(id); },
    documentElement: { dataset: {} }, addEventListener() {}, removeEventListener() {}, visibilityState: 'visible',
    querySelector: () => element(), querySelectorAll: () => [], createElement: () => element(), body: element(),
  };
  return { document, elements };
}

test('phase-21:A14: o aviso de cor aparece so na montagem, numa fracao e com LUT no plano', async () => {
  const { document, elements } = fakeDom();
  const storage = { getItem: () => null, setItem() {}, removeItem() {} };
  const load = await modules({ document, localStorage: storage, requestAnimationFrame: () => 1, cancelAnimationFrame() {},
    window: { addEventListener() {}, localStorage: storage }, addEventListener() {}, navigator: {}, fetch: async () => new Response('{}') });
  const player = await load('player.js'), store = await load('store.js');
  const notice = elements.get('color-notice');
  assert.equal(notice.hidden, true);
  assert.equal(player.colorNoticeVisible({ uses_lut: true }, 'assembly', '1/2'), true);
  assert.equal(player.colorNoticeVisible({ uses_lut: true }, 'assembly', 'full'), false);
  assert.equal(player.colorNoticeVisible({}, 'assembly', '1/2'), false);
  assert.equal(player.colorNoticeVisible(null, 'assembly', '1/2'), false);
  assert.equal(player.colorNoticeVisible({ uses_lut: true }, 'source', '1/2'), false);
  const { state, emit } = store;
  Object.assign(state, { plan: { uses_lut: true }, mode: 'assembly', res: '1/2' });
  emit('res');
  assert.equal(notice.hidden, false);
  state.res = 'full';
  emit('res');
  assert.equal(notice.hidden, true);
  Object.assign(state, { plan: { }, res: '1/3' });
  emit('res');
  assert.equal(notice.hidden, true);
});

// --- Etapa 2, A1 (P4): magnetismo na seleção -------------------------------------------------------------------------------

test('P4: snapTime gruda no candidato mais próximo dentro do raio em pixels e respeita o Ctrl', async () => {
  const { snapTime, SNAP_RADIUS_PX } = await import('../../src/editor/ui/static/snap.js');
  assert.equal(SNAP_RADIUS_PX, 8);
  const candidates = [{ t: 4, label: 'fim do segmento 1' }, { t: 4.1, label: 'início do segmento 2' }];
  // 100 px/s: o raio de 8 px vale 0,08 s.
  assert.deepEqual(snapTime(3.95, candidates, 100), { seconds: 4, snapped: true, label: 'fim do segmento 1' });
  assert.deepEqual(snapTime(4.07, candidates, 100), { seconds: 4.1, snapped: true, label: 'início do segmento 2' });
  assert.deepEqual(snapTime(3.9, candidates, 100), { seconds: 3.9, snapped: false, label: null }, 'fora do raio não gruda');
  assert.deepEqual(snapTime(3.95, candidates, 100, { enabled: false }), { seconds: 3.95, snapped: false, label: null }, 'Ctrl solta');
  assert.equal(snapTime(3.9, candidates, 1000).snapped, false, 'com mais zoom o mesmo raio em pixels cobre menos tempo');
  assert.equal(snapTime(4.05, [{ t: 4, label: 'a' }, { t: 4.1, label: 'b' }], 100).label, 'a', 'empate fica com o primeiro');
});

test('P4: Shift+arraste perto do fim de um segmento gruda nele, desenha a guia com a etiqueta e Ctrl solta o ímã', async () => {
  const scenario = await hoverScenario(timelinePlan(), { realColors: true });
  scenario.flush();
  const store = await scenario.load('store.js');
  const fire = (type, x, extra = {}) => scenario.canvas.dispatchEvent(Object.assign(new Event(type),
    { clientX: x, clientY: 200, button: 0, pointerId: 1, shiftKey: true, ...extra }));
  // O segmento 1 termina em 4 s; 5 px antes dele cai dentro do raio de 8 px.
  fire('pointerdown', xAtSeconds(1));
  fire('pointermove', xAtSeconds(4) - 5);
  const ops = scenario.flush();
  assert.ok(drawnTexts(ops).some(([text]) => text === 'fim do segmento 1 · 00:00:04:00'), 'a guia diz onde grudou');
  assert.equal(scenario.env.nodes.get('tl-hint').textContent.startsWith('Ímã ligado · Ctrl solta'), true);
  fire('pointerup', xAtSeconds(4) - 5);
  assert.deepEqual(plain(store.state.marks), { start: 1, end: 4 }, 'a saída grudou no fim exato do segmento');
  assert.equal(drawnTexts(scenario.flush()).some(([text]) => text.startsWith('fim do segmento')), false, 'a guia some ao soltar');
  // Mesmo gesto com Ctrl: a saída fica no quadro sob o ponteiro, antes do fim do segmento.
  fire('pointerdown', xAtSeconds(1), { ctrlKey: true });
  fire('pointermove', xAtSeconds(4) - 5, { ctrlKey: true });
  fire('pointerup', xAtSeconds(4) - 5, { ctrlKey: true });
  assert.ok(store.state.marks.end < 4, 'sem ímã a saída não pula para o fim do segmento');
  assert.equal(Math.abs(store.state.marks.end * 25 - Math.round(store.state.marks.end * 25)) < 1e-6, true, 'e continua num quadro exato');
});

// --- Etapa 2, A2 (P1): duplo clique abre a fonte inteira -----------------------------------------------------------------

test('P1: duplo clique no segmento abre a fonte no ponto de entrada com o trecho destacado, e Voltar retorna ao cursor', async () => {
  const plan = timelinePlan();
  plan.sources = [{ id: 'main', kind: 'video', duration_s: 12, frame_rate: 25, available: true, used_count: 3, uses: [] }];
  const scenario = await hoverScenario(plan, { realColors: true });
  const texts = drawnTexts(scenario.flush());
  const videoY = texts.find(([text]) => text === 'Vídeo')[1], textY = texts.find(([text]) => text === 'Texto')[1];
  const store = await scenario.load('store.js');
  const fire = (type, seconds, y) => scenario.canvas.dispatchEvent(Object.assign(new Event(type),
    { clientX: xAtSeconds(seconds), clientY: y, button: 0, pointerId: 1 }));
  // O clique simples antes do duplo move o cursor, como no navegador: é esse ponto que o Voltar devolve.
  fire('pointerdown', 6, videoY); fire('pointerup', 6, videoY);
  const montageCursor = store.state.cursor;
  fire('dblclick', 6, videoY);
  await settle();
  assert.equal(store.state.mode, 'source');
  assert.equal(store.state.sourceId, 'main');
  assert.equal(store.state.cursor, 4, 'o cursor da fonte fica na entrada do segmento 2');
  assert.deepEqual(plain(store.state.marks), { start: 4, end: 8 }, 'o trecho do segmento fica destacado');
  const origin = scenario.env.nodes.get('source-origin');
  assert.equal(origin.hidden, false);
  assert.equal(scenario.env.nodes.get('source-origin-text').textContent, 'Aberta pelo segmento 2 da montagem (00:00:04:00)');
  scenario.env.nodes.get('source-origin-back').dispatchEvent(new Event('click'));
  // Conferido na hora, como no A15: depois disso o vídeo simulado do harness informa o quadro 0 e move o cursor.
  assert.equal(store.state.mode, 'assembly');
  assert.equal(store.state.cursor, montageCursor, 'volta ao mesmo ponto da montagem');
  await settle();
  assert.equal(origin.hidden, true, 'a faixa some fora da fonte aberta pelo duplo clique');
  // Letreiro não tem vídeo de origem: o duplo clique só seleciona o bloco.
  fire('dblclick', 2, textY);
  await settle();
  assert.equal(store.state.mode, 'assembly');
  assert.deepEqual(plain(store.state.marks), { start: 1, end: 3 });
});

// --- Etapa 2, A3 (P3, P5 e P6): menu do botão direito e lista de pedidos -------------------------------------------------

/** Cenário da timeline com `document.body` (onde o menu abre), `sessionStorage` e clipboard simulados. */
async function requestsScenario({ wrapFetch = null } = {}) {
  const storage = new Map();
  const sessionStorage = { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)),
    removeItem: key => storage.delete(key) };
  const clipboard = { text: null };
  const navigator = { clipboard: { writeText: async value => { clipboard.text = value; } } };
  const scenario = await hoverScenario(timelinePlan(), { realColors: true, wrapFetch, extraGlobals: { sessionStorage, navigator } });
  const body = new FakeElement('body');
  // `remove()` do DOM real, que o elemento falso não tem: o menu sai do corpo ao fechar.
  body.append = (...items) => { for (const item of items) { item.remove = () => { body.children = body.children.filter(child => child !== item); }; body.children.push(item); } };
  scenario.env.document.body = body;
  const texts = drawnTexts(scenario.flush());
  const laneY = name => texts.find(([text]) => text === name)[1];
  const menu = () => scenario.env.document.body.children[0] ?? null;
  const button = label => {
    const found = [];
    const visit = node => { if (node.tagName === 'BUTTON' && node.textContent === label) found.push(node); (node.children ?? []).forEach(visit); };
    visit(menu());
    return found;
  };
  const rightClick = (seconds, y) => scenario.canvas.dispatchEvent(Object.assign(new Event('contextmenu'),
    { clientX: xAtSeconds(seconds), clientY: y, button: 2, preventDefault() {} }));
  return { ...scenario, storage, clipboard, laneY, menu, button, rightClick, requests: await scenario.load('requests.js') };
}

test('P3: botão direito numa legenda oferece item, quadro e trecho e Excluir item entra na lista com a marca na timeline', async () => {
  const scenario = await requestsScenario();
  scenario.rightClick(1, scenario.laneY('Legendas'));
  const heads = scenario.menu().children.filter(node => node.className.startsWith('ctx-head'));
  assert.equal(heads[0].children[1].textContent, 'legenda 1 · "Primeira fala"');
  assert.match(heads[1].children[1].textContent, /^00:00:00:00 · segmento 1$/);
  assert.equal(heads[2].children[1].textContent, 'sem seleção · marque com I e O', 'sem I e O o trecho fica sem ação');
  scenario.button('Excluir')[0].dispatchEvent(new Event('click'));
  assert.equal(scenario.menu(), null, 'o menu fecha ao escolher');
  const list = scenario.requests.requestList();
  assert.deepEqual(plain(list.map(item => item.payload)), [{ action: 'delete', target: 'item', kind: 'caption', index: 1 }]);
  assert.equal(scenario.env.nodes.get('requests-count').textContent, '1');
  assert.equal(scenario.env.nodes.get('requests-count').hidden, false);
  const ops = scenario.flush();
  assert.ok(ops.some(op => op[0] === 'arc'), 'o bloco com pedido ganha a marca');
  // A lista vive por página na versão exibida (D2): sessionStorage sob o plano (raiz) e o hash.
  assert.ok(scenario.storage.has('movia.requests::a'));
});

test('P5: Alterar… abre o campo, Enter adiciona com a nota e Esc volta ao menu sem adicionar', async () => {
  const scenario = await requestsScenario();
  const store = await scenario.load('store.js'), selection = await scenario.load('selection.js');
  selection.selectRange(2, 6, { exact: true });
  scenario.rightClick(3, scenario.laneY('Vídeo'));
  const changeButtons = scenario.button('Alterar…');
  assert.equal(changeButtons.length, 3, 'item, quadro e trecho têm Alterar');
  changeButtons[2].dispatchEvent(new Event('click'));
  const input = scenario.menu().children.find(node => node.tagName === 'INPUT');
  assert.equal(input.maxLength, 300);
  input.value = 'x';
  input.dispatchEvent(Object.assign(new Event('keydown'), { key: 'Escape', preventDefault() {}, stopPropagation() {} }));
  assert.equal(scenario.requests.requestList().length, 0, 'Esc não adiciona');
  assert.ok(scenario.button('Alterar…').length === 3, 'Esc volta ao menu');
  scenario.button('Alterar…')[2].dispatchEvent(new Event('click'));
  const field = scenario.menu().children.find(node => node.tagName === 'INPUT');
  field.value = '  cortar a respiração  ';
  field.dispatchEvent(Object.assign(new Event('keydown'), { key: 'Enter', preventDefault() {}, stopPropagation() {} }));
  assert.deepEqual(plain(scenario.requests.requestList()[0].payload),
    { action: 'change', target: 'range', start: 2, end: 6, note: 'cortar a respiração' });
  assert.equal(store.state.mode, 'assembly');
});

test('P6: Copiar pedidos envia a versão exibida e os pedidos, copia o texto e mantém a lista; PLAN_CHANGED a descarta', async () => {
  const posted = [];
  let status = 200;
  const wrapFetch = base => async (url, options) => {
    if (url === '/api/requests/text') {
      posted.push(JSON.parse(options.body));
      return status === 200
        ? new Response(JSON.stringify({ ok: true, data: { text: 'Pedidos da revisão\n1. Excluir quadro', count: 1 } }))
        : new Response(JSON.stringify({ ok: false, error: { code: 'PLAN_CHANGED', message: 'mudou' } }), { status: 409 });
    }
    return base(url, options);
  };
  const scenario = await requestsScenario({ wrapFetch });
  scenario.rightClick(5, scenario.laneY('Vídeo'));
  scenario.button('Excluir')[1].dispatchEvent(new Event('click'));
  await scenario.requests.copyRequests();
  assert.deepEqual(plain(posted[0]), { plan_sha256: 'a', requests: [{ action: 'delete', target: 'frame', t: 0 }] });
  assert.equal(scenario.clipboard.text, 'Pedidos da revisão\n1. Excluir quadro');
  assert.equal(scenario.requests.requestList().length, 1, 'copiar mantém a lista');
  status = 409;
  await scenario.requests.copyRequests();
  assert.equal(scenario.requests.requestList().length, 0, 'versão nova do plano descarta a lista');
  assert.equal(scenario.storage.has('movia.requests::a'), false);
});

test('P3: tecla Menu no canvas abre o menu sem item, e o pedido de quadro usa o cursor', async () => {
  const scenario = await requestsScenario();
  scenario.canvas.getBoundingClientRect = () => ({ left: 0, top: 0, width: 800, height: 400 });
  scenario.canvas.dispatchEvent(Object.assign(new Event('keydown'), { key: 'ContextMenu', preventDefault() {} }));
  const heads = scenario.menu().children.filter(node => node.className.startsWith('ctx-head'));
  assert.equal(heads[0].children[0].textContent, 'Quadro', 'pelo teclado não há item: o primeiro alvo é o quadro');
});

// --- Etapa 2, A4 (P7): editar o texto da legenda ---------------------------------------------------------------------------

/** Editor aberto pelo duplo clique na legenda 1 do cenário, com a resposta da gravação controlada por `reply`. */
async function captionScenario(reply) {
  const posted = [];
  const wrapFetch = base => async (url, options) => {
    if (url === '/api/captions/text') {
      posted.push(JSON.parse(options.body));
      return reply(posted.length);
    }
    return base(url, options);
  };
  const scenario = await requestsScenario({ wrapFetch });
  scenario.canvas.dispatchEvent(Object.assign(new Event('dblclick'),
    { clientX: xAtSeconds(1), clientY: scenario.laneY('Legendas'), button: 0 }));
  const editor = () => scenario.env.document.body.children.find(node => node.className === 'caption-editor') ?? null;
  const part = className => {
    let found = null;
    const visit = node => { if (node.className === className) found = node; (node.children ?? []).forEach(visit); };
    visit(editor());
    return found;
  };
  const key = (name, extra = {}) => part('caption-editor-field').dispatchEvent(Object.assign(new Event('keydown'),
    { key: name, preventDefault() {}, stopPropagation() {}, ...extra }));
  return { ...scenario, posted, editor, part, key };
}

test('P7: duplo clique na legenda abre o texto atual com o contador e Enter grava a versão exibida', async () => {
  const scenario = await captionScenario(() => new Response(JSON.stringify({ ok: true,
    data: { plan_sha256: 'b', index: 1, occurrences: 1 } })));
  assert.ok(scenario.editor(), 'o editor abriu');
  const field = scenario.part('caption-editor-field');
  assert.equal(field.value, 'Primeira fala');
  assert.equal(field.maxLength, 200);
  assert.equal(scenario.part('caption-editor-count').textContent, '13/200');
  field.value = 'Primeira fala corrigida';
  field.dispatchEvent(new Event('input'));
  assert.equal(scenario.part('caption-editor-count').textContent, '23/200');
  scenario.key('Enter', { shiftKey: true });
  assert.equal(scenario.posted.length, 0, 'Shift+Enter quebra a linha, não salva');
  scenario.key('Enter');
  await settle();
  assert.deepEqual(plain(scenario.posted), [{ plan_sha256: 'a', index: 1, text: 'Primeira fala corrigida' }]);
  assert.equal(scenario.editor(), null, 'o editor fecha depois de gravar');
  assert.match(scenario.env.nodes.get('toast').textContent, /^Legenda salva no plano/);
});

test('P7: conflito mantém o texto digitado, avisa que nada foi gravado e o próximo salvar usa a versão nova', async () => {
  const scenario = await captionScenario(attempt => attempt === 1
    ? new Response(JSON.stringify({ ok: false, error: { code: 'PLAN_CHANGED', message: 'mudou' } }), { status: 409 })
    : new Response(JSON.stringify({ ok: true, data: { plan_sha256: 'c', index: 1, occurrences: 1 } })));
  const field = scenario.part('caption-editor-field');
  field.value = 'Texto que não pode sumir';
  scenario.key('Enter');
  await settle();
  assert.ok(scenario.editor(), 'o editor continua aberto');
  assert.equal(scenario.part('caption-editor-field').value, 'Texto que não pode sumir');
  assert.match(scenario.part('caption-editor-info').textContent, /Nada foi gravado/);
  const store = await scenario.load('store.js');
  store.state.plan = { ...store.state.plan, plan_sha256: 'nova' };
  scenario.key('Enter');
  await settle();
  assert.equal(scenario.posted[1].plan_sha256, 'nova', 'o segundo salvar manda a versão que a tela exibe agora');
  assert.equal(scenario.editor(), null);
});

test('P7: Esc cancela sem gravar e o menu do botão direito oferece Editar texto na legenda', async () => {
  const scenario = await captionScenario(() => { throw new Error('não deveria gravar'); });
  scenario.key('Escape');
  assert.equal(scenario.editor(), null);
  assert.equal(scenario.posted.length, 0);
  scenario.rightClick(1, scenario.laneY('Legendas'));
  assert.equal(scenario.button('Editar texto').length, 1);
  scenario.button('Editar texto')[0].dispatchEvent(new Event('click'));
  assert.ok(scenario.editor(), 'Editar texto abre o mesmo editor');
});

// --- Etapa 2, A5 (P2, S1 a S3): fonte inteira com tira, onda e caixas dos trechos usados -----------------------------------

/** Modo Fonte da fonte `main` (12 s, usada em 2 a 6 pelo segmento 1), com tira e picos simulados pelo servidor. */
async function sourceOverviewScenario() {
  const fetched = [];
  const wrapFetch = base => async (url, options) => {
    if (url.startsWith('/api/source/strip')) {
      fetched.push(url);
      return new Response(new Uint8Array([0xff, 0xd8]), { headers: { 'X-Editor-Tiles': '4', 'X-Editor-Tile-Width': '96', 'X-Editor-Tile-Height': '54' } });
    }
    if (url.startsWith('/api/source/peaks')) {
      fetched.push(url);
      return new Response(JSON.stringify({ ok: true, data: { buckets: 6, peaks: [10, 200, 30, 40, 250, 0], has_audio: true } }));
    }
    if (url.startsWith('/api/source/selection')) return new Response(JSON.stringify({ ok: true, data: { text: 't', status: 'used',
      source_kind: 'video', start_s: 2, end_s: 6, duration_s: 4, start_timecode: '', end_timecode: '', duration_timecode: '', parts: [] } }));
    return base(url, options);
  };
  const plan = timelinePlan();
  plan.sources = [{ id: 'main', kind: 'video', duration_s: 12, frame_rate: 25, available: true, used_count: 1, used_parts: 1,
    used_fraction: 0.3333, width: 320, height: 180,
    uses: [{ kind: 'segment', index: 1, source_in_s: 2, source_out_s: 6, start_s: 0, end_s: 4, loop: false }] }];
  const storage = new Map();
  const sessionStorage = { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: key => storage.delete(key) };
  const scenario = await hoverScenario(plan, { realColors: true, wrapFetch,
    extraGlobals: { createImageBitmap: async () => ({ bitmap: true }), sessionStorage } });
  const body = new FakeElement('body');
  body.append = (...items) => { for (const item of items) { item.remove = () => { body.children = body.children.filter(child => child !== item); }; body.children.push(item); } };
  scenario.env.document.body = body;
  const sources = await scenario.load('sources.js');
  sources.chooseSource('main');
  await settle(60);
  const ops = scenario.flush();
  const laneY = name => drawnTexts(ops).find(([text]) => text === name)?.[1];
  const fire = (type, x, y, extra = {}) => scenario.canvas.dispatchEvent(Object.assign(new Event(type),
    { clientX: x, clientY: y, button: 0, pointerId: 1, ...extra }));
  return { ...scenario, fetched, ops, laneY, fire, body, requests: await scenario.load('requests.js') };
}

test('modo Fonte: sair dele para a fila das tiras e voltar retoma só o que falta (2026-11-29)', async () => {
  // A fila das tiras seguia depois de voltar à Montagem e disputava a CPU com a revisão (S04E52, 28 fontes HEVC).
  const fetched = []; let release = null;
  const gate = new Promise(resolve => { release = resolve; });
  const wrapFetch = base => async (url, options) => {
    if (url.startsWith('/api/source/strip')) {
      fetched.push(url.split('&')[0]);
      if (fetched.length === 1) await gate;
      return new Response(new Uint8Array([0xff, 0xd8]), { headers: { 'X-Editor-Tiles': '4', 'X-Editor-Tile-Width': '96', 'X-Editor-Tile-Height': '54' } });
    }
    if (url.startsWith('/api/source/peaks')) return new Response(JSON.stringify({ ok: true, data: { buckets: 6, peaks: [1, 2, 3, 4, 5, 6], has_audio: true } }));
    return base(url, options);
  };
  const plan = timelinePlan();
  const video = id => ({ id, kind: 'video', duration_s: 12, frame_rate: 25, available: true, used_count: 0, used_parts: 0,
    used_fraction: 0, width: 320, height: 180, uses: [] });
  plan.sources = [video('a'), video('b'), video('c')];
  const scenario = await hoverScenario(plan, { realColors: true, wrapFetch, extraGlobals: { createImageBitmap: async () => ({ bitmap: true }) } });
  const sources = await scenario.load('sources.js');
  sources.chooseSource('a');
  await settle(20);
  assert.deepEqual(fetched, ['/api/source/strip?source_id=a'], 'a fonte aberta é pedida primeiro');
  sources.setMode('assembly');
  release();
  await settle(40);
  assert.deepEqual(fetched, ['/api/source/strip?source_id=a'], 'fora do modo Fonte nenhuma tira nova é pedida');
  sources.setMode('source');
  await settle(60);
  assert.deepEqual([...fetched].sort(), ['/api/source/strip?source_id=a', '/api/source/strip?source_id=b',
    '/api/source/strip?source_id=c'], 'a volta pede só as que faltavam, sem repetir a já carregada');
});

test('P2: no modo Fonte a faixa mostra a tira de quadros, a onda embaixo e o aproveitamento na dica (S3)', async () => {
  const scenario = await sourceOverviewScenario();
  assert.ok(scenario.fetched.some(url => url.startsWith('/api/source/strip?source_id=main')));
  assert.ok(scenario.fetched.some(url => url.startsWith('/api/source/peaks?source_id=main')));
  const tiles = scenario.ops.filter(op => op[0] === 'drawImage');
  assert.equal(tiles.length, 4, 'um drawImage por quadro da tira');
  assert.deepEqual(tiles.map(op => op[2]), [0, 96, 192, 288], 'cada quadro sai do seu lugar no mosaico');
  assert.ok(scenario.laneY('Vídeo') !== undefined && scenario.laneY('Áudio') !== undefined, 'tira e onda em faixas próprias');
  assert.equal(scenario.env.nodes.get('tl-title').textContent, 'Fonte inteira');
  assert.match(scenario.env.nodes.get('tl-hint').textContent, /^main · 00:00:12:00 · 1 trecho na montagem · 33% aproveitado/);
});

test('P2: arrastar a borda de saída da caixa vira "Expandir" e entra nos pedidos com a janela de origem e a nova', async () => {
  const scenario = await sourceOverviewScenario();
  const y = scenario.laneY('Vídeo');
  scenario.fire('pointerdown', xAtSeconds(6), y);
  scenario.fire('pointermove', xAtSeconds(7.5), y, { ctrlKey: true });
  assert.ok(drawnTexts(scenario.flush()).some(([text]) => text === '+1.520 s' || text === '+1.480 s' || text === '+1.500 s'),
    'a diferença aparece junto da borda');
  scenario.fire('pointerup', xAtSeconds(7.5), y, { ctrlKey: true });
  const menu = scenario.body.children[0];
  assert.match(menu.className, /ctx-adjust/);
  assert.equal(menu.children[0].children[0].textContent, 'Expandir');
  const add = menu.children.find(node => node.className === 'ctx-row').children[0];
  add.dispatchEvent(new Event('click'));
  const [request] = scenario.requests.requestList();
  assert.equal(request.title, 'Expandir');
  const { to_out: toOut, ...rest } = plain(request.payload);
  assert.deepEqual(rest, { action: 'adjust', target: 'source_use', source_id: 'main', kind: 'segment', index: 1, from_in: 2, from_out: 6, to_in: 2 });
  assert.ok(Math.abs(toOut - 7.5) <= 1 / 25 + 1e-9, `a saída nova fica no quadro sob o ponteiro (${toOut})`);
  assert.equal(Math.abs(request.payload.to_out * 25 - Math.round(request.payload.to_out * 25)) < 1e-6, true, 'preso a quadro');
});

test('P2: pelo teclado a caixa escolhida anda um quadro por seta, Tab troca a borda e Esc desfaz sem pedido', async () => {
  const scenario = await sourceOverviewScenario();
  const y = scenario.laneY('Vídeo');
  scenario.fire('pointerdown', xAtSeconds(4), y);
  scenario.fire('pointerup', xAtSeconds(4), y);
  const key = (name, extra = {}) => scenario.canvas.dispatchEvent(Object.assign(new Event('keydown'),
    { key: name, preventDefault() {}, ...extra }));
  key('Tab');
  key('ArrowLeft', { shiftKey: true });
  key('Enter');
  const menu = scenario.body.children[0];
  assert.equal(menu.children[0].children[0].textContent, 'Expandir');
  assert.match(menu.children[0].children[1].textContent, /entrada 2\.000 s → 1\.600 s \(\+0\.400 s\)/);
  menu.children.find(node => node.className === 'ctx-row').children[1].dispatchEvent(new Event('click'));
  assert.equal(scenario.requests.requestList().length, 0, 'Desfazer não adiciona');
});

// --- Etapa 2, A6 (S4 e S5): andamento da sonoridade e situação de cada plano --------------------------------------------

test('S4: o andamento da medição chega a cada consulta e o validador aceita só nulo ou 0 a 1', { timeout: PRELOAD_TIMEOUT_MS }, async () => {
  FakeMediaSource.instances=[];const clock=manualTimers();let progress=0.12;const calls=[];
  const server=reviewServer({audio:true,status:()=>({...statusData({preparing:true,measuring:true}),measuring_progress:progress})});
  const fetch=async(url,opts)=>url.startsWith('/api/review/audio')?new Response(null,{status:204}):server.fetch(url,opts);
  const load=await modules({...browserGlobals(fetch),setTimeout:clock.setTimeout,clearTimeout:clock.clearTimeout});
  const review=await load('review.js'),video=new FakeVideo();
  const controller=review.createReviewPlayer({video,onMeasuring:(value,share)=>calls.push([value,share])});
  try {
    await controller.open({plan_sha256:'a',sources_fingerprint:'b',res:'1/2'},0);await tick(8);
    progress=0.57;await clock.fire();await tick(8);
    assert.deepEqual(calls.slice(0,2),[[true,0.12],[true,0.57]],'cada consulta leva o andamento novo ao player');
  } finally {await controller.dispose();}
  for (const bad of [-0.1, 1.5, 'meio']) {
    const loadBad=await modules(browserGlobals(async()=>new Response(JSON.stringify({ok:true,data:{...statusData({}),measuring_progress:bad}}))));
    await assert.rejects((await loadBad('api.js')).getReviewStatus('L',0),/inválidos/,`recusa ${bad}`);
  }
});

test('S5: o seletor mostra a proporção e a situação da aprovação de cada plano pronto', async () => {
  const page = await planPage({ entries: [
    { name: null, state: 'ready', error: null, aspect_ratio: '16:9', approval: 'current' },
    { name: 'a', state: 'ready', error: null, aspect_ratio: '9:16', approval: 'stale' },
    { name: 'b', state: 'invalid', error: { code: 'PLAN_INVALID', message: 'x' }, aspect_ratio: null, approval: 'none' },
  ] });
  assert.deepEqual(page.texts(), ['Raiz (plan.json) · 16:9 · aprovado', 'a · 9:16 · aprovação desatualizada', 'b, inválido']);
});

test('P4: a etiqueta do ímã concorda com o item: "fim da legenda", "início do segmento"', async () => {
  const scenario = await hoverScenario(timelinePlan(), { realColors: true });
  scenario.flush();
  const fire = (type, x, extra = {}) => scenario.canvas.dispatchEvent(Object.assign(new Event(type),
    { clientX: x, clientY: 200, button: 0, pointerId: 1, shiftKey: true, ...extra }));
  // A legenda 1 vai de 0,5 a 1,5 s; 3 px depois do fim dela cai no raio do ímã.
  fire('pointerdown', xAtSeconds(0.1));
  fire('pointermove', xAtSeconds(1.5) + 3);
  assert.ok(drawnTexts(scenario.flush()).some(([text]) => text === 'fim da legenda 1 · 00:00:01:12'));
  fire('pointerup', xAtSeconds(1.5) + 3);
});
