// Velocidade de reprodução da Montagem (Phase 9, passo 2b; critérios A14, A15 e A16).
//
// Exercita os módulos ESM reais da interface (`store.js`, `player.js`, `review.js`, `shortcuts.js` e o que eles
// importam) com `vm.SourceTextModule`, simulando só as bordas do navegador: DOM, cookies, `fetch`, MediaSource e o
// elemento `<video>`. O `<video>` falso reproduz a regra do HTML que importa aqui: o algoritmo de carregamento
// (`load()` e a troca de `src`) repõe `playbackRate` com o valor de `defaultPlaybackRate`. É por isso que a
// reabertura que o `review.js` faz sozinha dentro de `seek` só preserva a velocidade se o `player.js` mantiver o
// `defaultPlaybackRate`. Não substitui a prova no navegador real (passo 8 do plano).
//
// Seções: infraestrutura (módulos, DOM, vídeo, servidor falsos), marcação do controle, escolha da velocidade (A14),
// atalho (A14), reaplicação e preferência (A15) e ausência de efeito no servidor (A16).
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const STATIC = resolve('src/editor/ui/static');
const WORKDIR_ID = 'a'.repeat(64);
const SPEED_COOKIE = `editor-ui-pref-${WORKDIR_ID}-speed`;

// --- Infraestrutura: módulos reais no contexto simulado ---

/** Carrega o grafo ESM real (imports locais preservados, nenhum módulo do projeto substituído). */
async function modules(globals) {
  const context = vm.createContext({ console, URLSearchParams, AbortController, Blob, Response, Headers,
    ReadableStream, DOMException, Event, EventTarget, queueMicrotask, ...globals });
  const cache = new Map();
  function moduleAt(path) {
    if (!cache.has(path)) {
      cache.set(path, readFile(path, 'utf8').then(source => new vm.SourceTextModule(source, { context, identifier: path })));
    }
    return cache.get(path);
  }
  return async name => {
    const mod = await moduleAt(resolve(STATIC, name));
    if (mod.status === 'unlinked') await mod.link((specifier, parent) => moduleAt(resolve(dirname(parent.identifier), specifier)));
    await mod.evaluate();
    return mod.namespace;
  };
}

/** Elemento de DOM mínimo: o que os módulos da interface leem e escrevem nos controles. */
class FakeElement extends EventTarget {
  constructor() {
    super();
    this.tagName = 'DIV'; this.type = ''; this.name = ''; this.value = ''; this.title = ''; this.textContent = '';
    this.hidden = false; this.checked = false; this.disabled = false; this.isContentEditable = false;
    this.dataset = {}; this.children = []; this.offsetWidth = 0; this.alt = ''; this.src = '';
    this.attributes = new Map();
    const classes = new Set();
    this.classList = { add: (...names) => names.forEach(n => classes.add(n)),
      remove: (...names) => names.forEach(n => classes.delete(n)), contains: name => classes.has(name) };
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  removeAttribute(name) { this.attributes.delete(name); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  focus() {}
  select() {}
}

/**
 * `<video>` falso. `src` e `load()` seguem o algoritmo de carregamento do HTML (a taxa volta ao padrão), e cada
 * `play()` registra a taxa vigente no instante da chamada, para provar que ela já estava certa quando o som começou.
 */
class FakeVideo extends FakeElement {
  constructor() {
    super();
    this.currentTime = 0; this.paused = true; this.error = null; this.muted = false; this.volume = 1;
    this.defaultPlaybackRate = 1; this.playbackRate = 1; this.preservesPitch = false;
    this.loads = 0; this.playRates = []; this._src = '';
  }
  get src() { return this._src; }
  set src(value) { this._src = value; this.load(); }
  load() { this.loads += 1; this.playbackRate = this.defaultPlaybackRate; }
  removeAttribute(name) { if (name === 'src') this._src = ''; super.removeAttribute(name); }
  getAttribute(name) { return name === 'src' ? this._src || null : super.getAttribute(name); }
  play() { this.playRates.push(this.playbackRate); this.paused = false; this.dispatchEvent(new Event('playing')); return Promise.resolve(); }
  pause() { this.paused = true; this.dispatchEvent(new Event('pause')); }
  requestVideoFrameCallback(callback) { queueMicrotask(() => callback(0, { mediaTime: this.currentTime })); return 1; }
  cancelVideoFrameCallback() {}
}

/** Superfície mínima de MSE (a mesma ideia de `review.test.mjs`): só o que o controlador da revisão exige. */
class FakeSourceBuffer extends EventTarget {
  constructor(kind) { super(); this.kind = kind; this.updating = false; this.timestampOffset = 0; this.ranges = []; }
  get buffered() { const ranges = this.ranges; return { length: ranges.length, start: i => ranges[i][0], end: i => ranges[i][1] }; }
  appendBuffer() { this.updating = true; queueMicrotask(() => { this.updating = false; this.dispatchEvent(new Event('updateend')); }); }
  remove() { this.updating = true; queueMicrotask(() => { this.updating = false; this.dispatchEvent(new Event('updateend')); }); }
  abort() { this.updating = false; }
}
class FakeMediaSource extends EventTarget {
  static instances = [];
  static isTypeSupported() { return true; }
  constructor() {
    super(); this.readyState = 'closed'; this.buffers = []; FakeMediaSource.instances.push(this);
    queueMicrotask(() => { this.readyState = 'open'; this.dispatchEvent(new Event('sourceopen')); });
  }
  addSourceBuffer(kind) { const buffer = new FakeSourceBuffer(kind); this.buffers.push(buffer); return buffer; }
  removeSourceBuffer(buffer) { this.buffers = this.buffers.filter(item => item !== buffer); }
  endOfStream() { this.readyState = 'ended'; }
}

/** Lê o markup real do controle de velocidade em `index.html`: atributos do grupo e de cada rádio com seu rótulo. */
function attributesOf(tag) {
  return Object.fromEntries([...tag.matchAll(/([\w-]+)(?:="([^"]*)")?/g)].slice(1).map(match => [match[1], match[2] ?? '']));
}
async function speedMarkup() {
  const html = await readFile(resolve(STATIC, 'index.html'), 'utf8');
  const open = html.match(/<div\s+id="speed-group"[^>]*>/);
  assert.ok(open, 'index.html precisa do grupo #speed-group');
  const body = html.slice(open.index + open[0].length).match(/^([\s\S]*?)<\/div>/)[1];
  const items = [...body.matchAll(/<label[^>]*>\s*(<input[^>]*>)\s*<span>([^<]*)<\/span>\s*<\/label>/g)]
    .map(match => ({ input: attributesOf(match[1]), text: match[2] }));
  return { html, open, group: attributesOf(open[0]), items };
}

/** Respostas do servidor de revisão: grade de 25 quadros por segundo, 20 s, janelas de 125 quadros, sem áudio. */
function createServer() {
  const requests = [];
  const json = data => new Response(JSON.stringify({ ok: true, data }), { status: 200 });
  async function fetch(url, options = {}) {
    requests.push({ url, method: options.method ?? 'GET', body: options.body ? JSON.parse(options.body) : null });
    if (url === '/api/review/open') {
      const t = Number(JSON.parse(options.body).t);
      return json({ lease: 'L', first_frame: Math.floor(t * 25 + 1e-9), rate_num: 25, rate_den: 1, duration_s: 20,
        width: 640, height: 360, audio: false });
    }
    if (url.startsWith('/api/review/video')) {
      const frame = Number(new URL(url, 'http://local').searchParams.get('frame'));
      const first = Math.floor(frame / 125) * 125;
      return new Response(new Uint8Array([first / 125 + 1]), { headers: { 'X-Editor-First-Frame': String(first),
        'X-Editor-End-Frame': String(first + 125), 'X-Editor-Rate': '25', 'X-Editor-Cache': 'hit', 'X-Editor-Codec': 'avc1.64001f' } });
    }
    if (['/api/review/close', '/api/review/heartbeat', '/api/review/cancel'].includes(url)) return json({ closed: true });
    if (url.startsWith('/api/source/frame')) return new Response(new Blob([new Uint8Array([1])]));
    throw new Error(`pedido inesperado: ${url}`);
  }
  return { requests, fetch };
}

/** Plano público mínimo (`ui/state.py::build_view`): duas montagens de segmento e uma fonte de vídeo para o modo Fonte. */
const makePlan = hash => ({ plan_sha256: hash, sources_fingerprint: 'f1', frame_rate: 25, duration_s: 20,
  segments: [{ start_s: 0 }, { start_s: 10 }],
  sources: [{ id: 'cam', kind: 'video', frame_rate: 25, duration_s: 30, uses: [], used_count: 1, available: true, proxy: false }] });

/**
 * Página simulada para um trabalho: documento com cookies compartilháveis (`jar`, para simular reabrir a página), o
 * markup real do controle de velocidade, servidor de revisão e os módulos reais carregados. `restore: false` deixa
 * as preferências sem ler, como antes de o nome do trabalho ser conhecido.
 */
async function page({ jar = new Map(), restore = true } = {}) {
  const markup = await speedMarkup();
  const elements = new Map();
  const handlers = new Map();
  const server = createServer();
  const radios = markup.items.map(({ input }) => {
    const radio = new FakeElement();
    Object.assign(radio, { tagName: 'INPUT', type: input.type, name: input.name, value: input.value, checked: 'checked' in input });
    return radio;
  });
  const speedGroup = new FakeElement();
  speedGroup.title = markup.group.title ?? '';
  speedGroup.querySelectorAll = () => radios;
  elements.set('speed-group', speedGroup);
  const document = {
    documentElement: { dataset: {} }, title: '', activeElement: null, openDialog: null,
    get cookie() { return [...jar].map(([name, value]) => `${name}=${value}`).join('; '); },
    set cookie(line) { const pair = line.split(';')[0]; const at = pair.indexOf('='); jar.set(pair.slice(0, at), pair.slice(at + 1)); },
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, id === 'video' ? new FakeVideo() : new FakeElement());
      return elements.get(id);
    },
    createElement(tag) { const element = new FakeElement(); element.tagName = tag.toUpperCase(); return element; },
    createElementNS() { return new FakeElement(); },
    querySelector(selector) { return selector === 'dialog[open]' ? document.openDialog : null; },
    querySelectorAll() { return []; },
    addEventListener(name, handler) { handlers.set(name, [...(handlers.get(name) ?? []), handler]); },
  };
  FakeMediaSource.instances = [];
  const load = await modules({ document, fetch: server.fetch, MediaSource: FakeMediaSource, HTMLElement: FakeElement,
    Element: FakeElement, URL: { createObjectURL: () => 'blob:fake', revokeObjectURL: () => {} },
    // Os relógios nunca disparam: o heartbeat e o toast não rodam sozinhos, e nada mantém o processo vivo.
    setTimeout: () => 0, clearTimeout: () => {}, requestAnimationFrame: () => 1, cancelAnimationFrame: () => {},
    performance: { now: () => 0 } });
  const store = await load('store.js');
  const player = await load('player.js');
  const { state } = store;
  Object.assign(state, { preferencesId: WORKDIR_ID, workdirName: 'trabalho', resolutions: ['full', '1/2', '1/3', '1/4'],
    status: 'ready', plan: makePlan('p1'), res: '1/2' });
  if (restore) player.restorePreferences();
  return {
    jar, markup, radios, speedGroup, server, load, store, player, state, document,
    video: document.getElementById('video'),
    /** O operador marca um rádio: o navegador desmarca os outros e dispara `change` no marcado. */
    choose(value) {
      for (const radio of radios) radio.checked = radio.value === String(value);
      radios.find(radio => radio.value === String(value)).dispatchEvent(new Event('change'));
    },
    checkedValue: () => radios.find(radio => radio.checked)?.value ?? null,
    /** Tecla pressionada sem alvo focado; `init` ajusta modificadores e alvo. Devolve o evento simulado. */
    press(key, init = {}) {
      const event = { key, ctrlKey: false, altKey: false, metaKey: false, shiftKey: false, defaultPrevented: false,
        target: document, preventDefault() { this.defaultPrevented = true; }, ...init };
      for (const handler of handlers.get('keydown') ?? []) handler(event);
      return event;
    },
  };
}

/** Deixa as promessas e os pedidos em voo da revisão assentarem (nenhum relógio real é usado). */
async function settle(rounds = 40) { for (let i = 0; i < rounds; i += 1) await new Promise(setImmediate); }

/** Abre a revisão no cursor e começa a tocar, como o operador faria com o plano já carregado. */
async function startPlaying(env) {
  env.player.showFrame(0);
  await settle();
  env.player.play();
  await settle();
  assert.equal(env.state.playing, true, 'a reprodução deveria estar ativa');
}

// --- Marcação do controle (A14: nome acessível e velocidade ativa) ---

test('o controle de velocidade é um radiogroup nomeado no transporte com 1x, 1,5x e 2x da allowlist', async () => {
  const { html, open, group, items } = await speedMarkup();
  const store = await (await modules({ document: { documentElement: { dataset: {} } } }))('store.js');
  assert.equal(group.role, 'radiogroup');
  assert.match(group['aria-label'], /velocidade/i);
  assert.ok(html.indexOf('id="transport"') < open.index && open.index < html.indexOf('</main>'), 'o grupo fica no transporte');
  assert.deepEqual(items.map(item => Number(item.input.value)), [...store.PLAYBACK_SPEEDS]);
  assert.deepEqual(items.map(item => item.text), ['1x', '1,5x', '2x']);
  for (const { input } of items) {
    assert.equal(input.type, 'radio');
    assert.equal(input.name, 'speed');
  }
  assert.deepEqual(items.filter(item => 'checked' in item.input).map(item => item.input.value), ['1']);
});

test('a preferência speed entra na allowlist do store e nomes desconhecidos continuam recusados', async () => {
  const jar = new Map();
  const document = { documentElement: { dataset: {} }, get cookie() { return [...jar].map(([n, v]) => `${n}=${v}`).join('; '); },
    set cookie(line) { const pair = line.split(';')[0]; const at = pair.indexOf('='); jar.set(pair.slice(0, at), pair.slice(at + 1)); } };
  const store = await (await modules({ document }))('store.js');
  store.state.preferencesId = WORKDIR_ID;
  store.writePref('speed', 1.5);
  assert.equal(store.readPref('speed'), '1.5');
  assert.equal(jar.get(SPEED_COOKIE), '1.5');
  store.writePref('nome-desconhecido', 'x');
  assert.equal(jar.size, 1, 'só a preferência conhecida é gravada');
  assert.equal(store.readPref('nome-desconhecido'), null);
});

// --- A14: escolher a velocidade pelo controle ---

test('escolher 1,5x e 2x pelo controle muda a taxa, preserva o tom e grava a preferência sem recarregar a mídia', async () => {
  const env = await page();
  await startPlaying(env);
  const { video } = env;
  const requests = env.server.requests.length, loads = video.loads, src = video.src;
  for (const [value, expected] of [['1.5', 1.5], ['2', 2], ['1', 1]]) {
    env.choose(value);
    await settle();
    assert.equal(env.state.speed, expected);
    assert.equal(video.playbackRate, expected);
    assert.equal(video.defaultPlaybackRate, expected, 'o padrão acompanha, porque o carregamento do elemento repõe a taxa');
    assert.equal(video.preservesPitch, true, 'o tom do áudio é preservado');
    assert.equal(env.checkedValue(), value);
    assert.equal(env.jar.get(SPEED_COOKIE), value);
  }
  assert.equal(env.server.requests.length, requests, 'trocar a velocidade não faz pedido ao servidor (A16)');
  assert.equal(video.loads, loads, 'a mídia não é recarregada');
  assert.equal(video.src, src);
  assert.equal(env.state.playing, true, 'a reprodução segue sem pausa');
});

test('valor fora da allowlist não muda a velocidade nem a preferência', async () => {
  const env = await page();
  env.player.setSpeed(3);
  env.player.setSpeed(0);
  env.player.setSpeed('1.5');
  assert.equal(env.state.speed, 1);
  assert.equal(env.video.playbackRate, 1);
  assert.equal(env.jar.has(SPEED_COOKIE), false);
});

// --- A14: atalho de teclado sem modificador ---

test('a tecla V alterna 1x, 1,5x, 2x e 1x, anuncia a velocidade e respeita modificadores, campo de texto, diálogo e plano ausente', async () => {
  const env = await page();
  await env.load('shortcuts.js');
  const toast = () => env.document.getElementById('toast').textContent;
  const sequence = [];
  for (const key of ['v', 'V', 'v']) {
    const event = env.press(key);
    assert.equal(event.defaultPrevented, true, 'a tecla é consumida pela edição');
    sequence.push([env.state.speed, env.video.playbackRate, env.checkedValue(), toast()]);
  }
  assert.deepEqual(sequence, [[1.5, 1.5, '1.5', 'Velocidade 1,5x'], [2, 2, '2', 'Velocidade 2x'], [1, 1, '1', 'Velocidade 1x']]);
  for (const modifier of ['shiftKey', 'ctrlKey', 'altKey', 'metaKey']) {
    assert.equal(env.press('v', { [modifier]: true }).defaultPrevented, false, `${modifier} impede o atalho`);
  }
  assert.equal(env.state.speed, 1);
  const textarea = Object.assign(new FakeElement(), { tagName: 'TEXTAREA' });
  assert.equal(env.press('v', { target: textarea }).defaultPrevented, false, 'campo de texto fica com a tecla');
  const radio = Object.assign(new FakeElement(), { tagName: 'INPUT', type: 'radio' });
  assert.equal(env.press('v', { target: radio }).defaultPrevented, true, 'rádio focado por Tab não toma a tecla V');
  assert.equal(env.state.speed, 1.5);
  env.document.openDialog = new FakeElement();
  env.press('v');
  assert.equal(env.state.speed, 1.5, 'com o popup de aprovação aberto nenhum atalho da edição vale');
  env.document.openDialog = null;
  env.state.plan = null;
  env.press('v');
  assert.equal(env.state.speed, 1.5, 'sem plano não há o que acelerar');
});

// --- A15: a velocidade volta a valer depois de resolução, versão, recarga, reabertura interna e página nova ---

test('a troca de resolução, a versão nova do plano e a recarga do player reaplicam a velocidade escolhida', async t => {
  const reopenings = [
    ['troca de resolução', env => env.player.setResolution('1/3')],
    ['versão nova do plano', env => { env.state.plan = makePlan('p2'); env.player.reloadForPlan(); }],
    ['recarga do player', env => env.player.restartAfterChange()],
  ];
  for (const [name, reopen] of reopenings) {
    await t.test(name, async () => {
      const env = await page();
      env.player.setSpeed(1.5);
      await startPlaying(env);
      const opened = FakeMediaSource.instances.length;
      reopen(env);
      await settle();
      assert.ok(FakeMediaSource.instances.length > opened, 'a revisão foi reaberta');
      assert.equal(env.video.playbackRate, 1.5);
      assert.equal(env.video.defaultPlaybackRate, 1.5);
      assert.equal(env.checkedValue(), '1.5');
      assert.equal(env.state.playing, true);
      assert.deepEqual([...new Set(env.video.playRates)], [1.5], 'toda reprodução começou já na velocidade escolhida');
    });
  }
});

test('a reabertura interna de seek (mídia encerrada) mantém a velocidade sem passar pelo player', async () => {
  const env = await page();
  env.player.setSpeed(2);
  env.player.showFrame(0);
  await settle();
  const opened = FakeMediaSource.instances.length, loads = env.video.loads;
  FakeMediaSource.instances.at(-1).readyState = 'ended'; // o fim da montagem encerrou o MediaSource
  env.player.scrubTo(10); // a busca fora de um MediaSource encerrado faz o `review.js` trocar `video.src` sozinho
  await settle();
  assert.ok(FakeMediaSource.instances.length > opened, 'o review.js reabriu o MediaSource dentro de seek');
  assert.ok(env.video.loads > loads, 'o elemento recarregou, e o carregamento repõe a taxa padrão');
  assert.equal(env.video.playbackRate, 2);
});

test('a preferência é restaurada para o mesmo trabalho ao reabrir a página, e valor inválido volta a 1x', async t => {
  const first = await page();
  first.choose('1.5');
  assert.equal(first.jar.get(SPEED_COOKIE), '1.5');
  await t.test('mesma preferência na página nova', async () => {
    const reopened = await page({ jar: first.jar });
    assert.equal(reopened.state.speed, 1.5);
    assert.equal(reopened.video.playbackRate, 1.5);
    assert.equal(reopened.video.defaultPlaybackRate, 1.5);
    assert.equal(reopened.checkedValue(), '1.5');
    await startPlaying(reopened);
    assert.deepEqual([...new Set(reopened.video.playRates)], [1.5]);
  });
  for (const saved of ['3', '0', 'abc', '']) {
    await t.test(`valor salvo ${JSON.stringify(saved)}`, async () => {
      const reopened = await page({ jar: new Map([[SPEED_COOKIE, saved]]) });
      assert.equal(reopened.state.speed, 1);
      assert.equal(reopened.video.playbackRate, 1);
      assert.equal(reopened.checkedValue(), '1');
    });
  }
  await t.test('sem preferência salva', async () => {
    const reopened = await page();
    assert.equal(reopened.state.speed, 1);
    assert.equal(reopened.video.playbackRate, 1);
  });
});

test('o modo Fonte usa 1x com o controle desabilitado e a Montagem recupera a velocidade escolhida', async () => {
  const env = await page();
  await env.load('shortcuts.js');
  env.player.setSpeed(1.5);
  env.store.enterContext('source', 'cam');
  await settle();
  assert.equal(env.video.playbackRate, 1);
  assert.equal(env.video.defaultPlaybackRate, 1);
  assert.equal(env.checkedValue(), '1', 'o controle mostra a velocidade efetiva, 1x');
  assert.ok(env.radios.every(radio => radio.disabled));
  assert.equal(env.speedGroup.getAttribute('aria-disabled'), 'true');
  assert.match(env.speedGroup.title, /Fonte/);
  env.player.play(); // stream legado da fonte: `video.src` troca e o carregamento repõe a taxa padrão
  await settle();
  assert.match(env.video.src, /^\/api\/source\/stream/);
  assert.equal(env.video.playbackRate, 1);
  env.press('v'); // o atalho não muda a preferência e explica por quê
  assert.equal(env.state.speed, 1.5);
  assert.equal(env.video.playbackRate, 1);
  assert.match(env.document.getElementById('toast').textContent, /Montagem/);
  env.store.enterContext('assembly');
  await settle();
  assert.equal(env.video.playbackRate, 1.5);
  assert.equal(env.video.defaultPlaybackRate, 1.5);
  assert.equal(env.checkedValue(), '1.5');
  assert.ok(env.radios.every(radio => !radio.disabled));
  assert.equal(env.speedGroup.getAttribute('aria-disabled'), 'false');
  assert.equal(env.jar.get(SPEED_COOKIE), '1.5', 'a preferência da Montagem nunca foi alterada');
});

// --- A16: a velocidade é só da tela e nunca chega ao servidor ---

test('com um plano escolhido o corpo de /api/review/open ganha plan e a query de /api/review/video continua igual', async () => {
  const env = await page();
  const api = await env.load('api.js');
  api.setPlan('a');
  await startPlaying(env);
  const sent = env.server.requests;
  const open = sent.find(request => request.url === '/api/review/open');
  assert.deepEqual(Object.keys(open.body), ['plan_sha256', 'sources_fingerprint', 'res', 't', 'plan']);
  assert.equal(open.body.plan, 'a');
  for (const request of sent.filter(item => item.url.startsWith('/api/review/video'))) {
    const keys = [...new URL(request.url, 'http://local').searchParams.keys()];
    assert.deepEqual(keys, ['lease', 'frame', 'priority'], 'o vínculo já é do plano: a query não leva plan');
  }
});

test('nenhum pedido da revisão carrega a velocidade, então plano, hash, aprovação, preview e full não dependem dela', async () => {
  const env = await page();
  env.player.setSpeed(2);
  await startPlaying(env);
  env.player.setResolution('1/3');
  await settle();
  const sent = env.server.requests;
  assert.ok(sent.length > 0);
  assert.doesNotMatch(JSON.stringify(sent), /speed|rate|velocidade/i);
  const open = sent.find(request => request.url === '/api/review/open');
  assert.deepEqual(Object.keys(open.body), ['plan_sha256', 'sources_fingerprint', 'res', 't']);
  for (const request of sent.filter(item => item.url.startsWith('/api/review/video'))) {
    const keys = [...new URL(request.url, 'http://local').searchParams.keys()];
    assert.deepEqual(keys, ['lease', 'frame', 'priority']);
  }
});
