// Estado compartilhado da interface e barramento de eventos entre os módulos.
//
// Cada módulo (player, timeline, seleção, painel, recarga) lê e altera `state` e se avisa por eventos, de
// modo que nenhum importe o outro em círculo. Eventos usados: `plan` (plano novo carregado), `status`
// (estado do servidor mudou), `workdir` (nome do trabalho conhecido pela primeira vez), `cursor`, `play`, `res`,
// `selection` (marcas mudaram; `commit` indica o fim do gesto), `context` (mudou o modo ou a fonte aberta) e `plans`
// (a lista de planos do trabalho ou o plano exibido mudou, phase 12).
// Também guarda preferências não sensíveis em cookies por trabalho (cookies atravessam portas).
//
// Dois contextos de revisão (F3 e F6): o modo Montagem (tempo da montagem, taxa de saída) e o modo Fonte (tempo da
// fonte aberta, taxa dela). Cada um tem a sua visão (cursor, marcas e trecho), guardada em `views`, e
// `state.cursor`, `state.marks` e `state.selection` leem e gravam sempre a do modo que está na tela, então os
// módulos que só conhecem "o cursor" e "a seleção" funcionam nos dois modos sem saber qual deles é. `duration()` e
// `fps()` seguem o mesmo princípio.

import { snap } from "./timecode.js";

const EMPTY_MARKS = () => ({ start: null, end: null });
const freshView = () => ({ cursor: 0, marks: EMPTY_MARKS(), selection: null });

const views = { assembly: freshView(), source: freshView() };

/**
 * Velocidades de reprodução da Montagem (Phase 9), fonte única da allowlist da preferência `speed` e do atalho. O
 * radiogroup `#speed-group` de `index.html` repete estes valores (um teste confere os dois). A velocidade é só da
 * tela: nunca entra em pedido ao servidor, plano, hash, aprovação, preview nem full.
 */
export const PLAYBACK_SPEEDS = Object.freeze([1, 1.5, 2]);

export const state = {
  workdirName: "",
  preferencesId: "",
  status: "loading", // loading | ready | outdated | missing | invalid (os rótulos de `GET /api/state`)
  error: null, // { code, message } do plano atual, quando inválido
  connectionLost: false,
  resolutions: [],
  plan: null, // última versão válida do plano (visão pública de `ui/state.py::build_view`)
  approval: null, // { state: none|checking|current|stale, approved_at } do plano exibido, de `GET /api/state` (selo; null antes da primeira leitura)
  // Plano que ESTA página exibe (phase 12): `null` é a raiz (`plan.json`), como na 2.3.0, e um nome é `plans/<nome>/`. É por
  // página (cada aba tem o seu, no módulo, nunca no servidor) e vai em toda chamada à API por `api.setPlan`.
  planName: null,
  plans: [], // linhas do seletor de `GET /api/state`: { name (null é a raiz), state, error } de cada plano do trabalho
  plansError: null, // { code, message } quando `plans/` é inseguro (só a raiz é servida)
  approvalNotice: null, // { code, message } da última tentativa de aprovar recusada (faixa de estado), até a próxima ação
  mode: "assembly", // "assembly" (Montagem) ou "source" (Fonte)
  sourceId: null, // fonte aberta no modo Fonte (null: nenhuma escolhida)
  playing: false, // intenção de reprodução (inclui o carregamento do primeiro quadro)
  res: "1/2", // revisão inicia em 1/2, salvo preferência explícita válida
  speed: 1, // velocidade escolhida da Montagem (uma de `PLAYBACK_SPEEDS`); no modo Fonte vale 1x sem alterar esta escolha
  reviewRanges: [], // intervalos de vídeo composto já publicados no trabalho
  preloadRanges: [], // regiões da montagem que a pré-carga do servidor já deixou prontas no cache ({ start, end } em segundos)
  panelOpen: true,
  // Visão do modo atual: início do quadro sob o cursor (segundos do modo), marcas de seleção (podem estar
  // pela metade, só I ou só O) e o trecho que elas formam ({ start, end } com ao menos um quadro, ou null).
  get cursor() {
    return views[this.mode].cursor;
  },
  set cursor(value) {
    views[this.mode].cursor = value;
  },
  get marks() {
    return views[this.mode].marks;
  },
  set marks(value) {
    views[this.mode].marks = value;
  },
  get selection() {
    return views[this.mode].selection;
  },
  set selection(value) {
    views[this.mode].selection = value;
  },
};

const listeners = new Map();

/** Registra `handler` para o evento `name`. */
export function on(name, handler) {
  if (!listeners.has(name)) listeners.set(name, new Set());
  listeners.get(name).add(handler);
}

/** Dispara o evento `name`; um handler com erro não impede os demais. */
export function emit(name, detail) {
  for (const handler of listeners.get(name) ?? []) {
    try {
      handler(detail);
    } catch (error) {
      console.error(error);
    }
  }
}

// --- Contexto: montagem ou fonte aberta ---

/** Fontes de vídeo e áudio do plano (a imagem estática não tem tempo nem som e fica fora do modo Fonte). */
export function sourceList() {
  return (state.plan?.sources ?? []).filter((source) => source.kind !== "image");
}

/** A fonte com este id no plano atual, ou `null`. */
export function sourceById(id) {
  return id === null ? null : (sourceList().find((source) => source.id === id) ?? null);
}

/** Fonte aberta no modo Fonte, ou `null` na Montagem ou sem fonte escolhida. */
export function activeSource() {
  return state.mode === "source" ? sourceById(state.sourceId) : null;
}

/** Há o que mostrar no modo atual: o plano na Montagem, uma fonte escolhida no modo Fonte. */
export function hasContext() {
  return state.mode === "source" ? activeSource() !== null : state.plan !== null;
}

/** Taxa de quadros do contexto atual (25 sem plano ou fonte, para o timecode não quebrar). */
export function fps() {
  return (state.mode === "source" ? activeSource()?.frame_rate : state.plan?.frame_rate) ?? 25;
}

/** Duração do contexto atual, em segundos (0 sem plano ou fonte). */
export function duration() {
  return (state.mode === "source" ? activeSource()?.duration_s : state.plan?.duration_s) ?? 0;
}

/**
 * Instantes de salto de corte do contexto: o início de cada segmento na Montagem e, no modo Fonte, o início e o
 * fim de cada trecho usado (as bordas entre o que a montagem aproveita e o que descarta).
 */
export function cutPoints() {
  if (state.mode === "assembly") return state.plan ? state.plan.segments.map((segment) => segment.start_s) : [];
  const source = activeSource();
  if (source === null) return [];
  const limit = source.duration_s - 1 / fps();
  const points = new Set();
  for (const use of source.uses) {
    points.add(use.source_in_s);
    points.add(use.source_out_s);
  }
  return [...points].filter((point) => point < limit).sort((a, b) => a - b);
}

/**
 * Troca o contexto exibido e avisa (`context`). Abrir outra fonte começa a visão dela do zero (cursor 0, sem
 * seleção); voltar à mesma fonte ou alternar o modo mantém a visão de cada um. `cursor` posiciona o modo que
 * passa a estar na tela.
 */
export function enterContext(mode, sourceId = state.sourceId, cursor = null) {
  if (sourceId !== state.sourceId) views.source = freshView();
  state.mode = mode;
  state.sourceId = sourceId;
  if (cursor !== null) state.cursor = cursor;
  document.documentElement.dataset.mode = mode;
  emit("context");
}

/**
 * Concilia as duas visões com um plano recém-carregado: cada cursor é limitado ao tempo novo do seu contexto, a
 * fonte que saiu do plano é fechada e todas as seleções são descartadas (não há reassociação automática).
 */
export function reconcileViews() {
  const plan = state.plan;
  views.assembly.cursor = snap(views.assembly.cursor, plan.frame_rate, plan.duration_s);
  const source = sourceById(state.sourceId);
  if (source === null) {
    state.sourceId = null;
    views.source.cursor = 0;
  } else {
    views.source.cursor = snap(views.source.cursor, source.frame_rate, source.duration_s);
  }
  for (const view of Object.values(views)) {
    view.marks = EMPTY_MARKS();
    view.selection = null;
  }
}

// --- Preferências por trabalho (nada sensível: resolução, volume, mudo, velocidade e último plano) ---

/** Nome permitido do cookie de preferência do trabalho, separado dos cookies de autenticação. */
function storageKey(name) {
  // O servidor fornece um hash do caminho; só preferências conhecidas entram neste namespace,
  // separado dos cookies HttpOnly de sessão, que continuam isolados por porta.
  if (!/^[a-f0-9]{64}$/.test(state.preferencesId) || !["res", "volume", "muted", "speed", "plan"].includes(name)) return null;
  return `editor-ui-pref-${state.preferencesId}-${name}`;
}

/** Lê uma preferência; devolve `null` sem armazenamento (janela privada, bloqueio) ou sem valor. */
export function readPref(name) {
  try {
    const key = storageKey(name);
    if (key === null) return null;
    const entry = document.cookie.split("; ").find((part) => part.startsWith(`${key}=`));
    return entry ? decodeURIComponent(entry.slice(key.length + 1)) : null;
  } catch {
    return null;
  }
}

/** Grava uma preferência; a falha de armazenamento é ignorada (a tela funciona sem ele). */
export function writePref(name, value) {
  try {
    const key = storageKey(name);
    if (key === null || String(value).length > 64) return; // o nome de plano vai até 64 caracteres
    document.cookie = `${key}=${encodeURIComponent(String(value))}; Path=/; SameSite=Strict; Max-Age=31536000`;
  } catch {
    // Sem armazenamento a preferência só vale para esta sessão da página.
  }
}
