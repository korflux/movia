// Modo Fonte (F6): alternância Montagem/Fonte, lista de fontes e a ida e volta entre fonte e montagem.
//
// O modo Fonte mostra cada fonte de vídeo ou áudio do plano inteira, fora da montagem, com a barra de uso (o que a
// montagem aproveita e o que descarta, desenhada por `timeline.js` a partir de `source.uses`). Este módulo cuida
// do que é só do modo:
//   - a alternância no topo e a lista de fontes (vira `<select>` abaixo de 1280px, por CSS);
//   - `openSource` ("Ver fonte" no painel de um segmento): abre a fonte no `in_s` do segmento, com o intervalo dele
//     destacado como seleção;
//   - `goToMontage` ("Ir para a montagem" e Alt+clique num trecho usado): volta à Montagem no tempo correspondente.
// O mapeamento fonte para montagem (`montageTime`) repete a regra de `ui/usage.py`: linear, e a trilha em `loop` aponta
// o começo da janela de áudio dela. Quem decide o que é uso é o servidor; aqui só se lê `source.uses`.

import { overviewOf } from "./overview.js";
import { enterContext, on, sourceById, sourceList, state } from "./store.js";
import * as selection from "./selection.js";
import { toast } from "./status.js";
import { snap, snapBoundary, timecode } from "./timecode.js";

const KIND_LABELS = { video: "vídeo", audio: "áudio" };
const USE_PRIORITY = { segment: 0, layer: 1, audio: 2, track: 3 }; // qual uso leva o Alt+clique quando vários cobrem o ponto

const dom = {
  modeInputs: document.querySelectorAll('#mode-group input[name="mode"]'),
  list: document.getElementById("source-list"),
  empty: document.getElementById("source-list-empty"),
  count: document.getElementById("source-count"),
  select: document.getElementById("source-select"),
  origin: document.getElementById("source-origin"),
  originText: document.getElementById("source-origin-text"),
  originBack: document.getElementById("source-origin-back"),
};

// Fonte aberta pelo duplo clique num bloco (P1): de qual bloco veio, onde ele começa e em que ponto da montagem o cursor
// estava, para a faixa "Aberta pelo …" e o "Voltar para a montagem". Some quando a página sai dessa fonte.
let origin = null; // { sourceId, name, start, montage }

// --- Mapeamento entre a fonte e a montagem ---

/** Usos da fonte que cobrem o instante `seconds` da fonte, na ordem que o servidor entregou. */
export function usesAt(source, seconds) {
  const slack = 1e-6;
  return source.uses.filter((use) => seconds >= use.source_in_s - slack && seconds <= use.source_out_s + slack);
}

/** Instante da montagem em que o instante `seconds` da fonte aparece neste uso (o começo da janela, se for `loop`). */
export function montageTime(use, seconds) {
  if (use.loop) return use.start_s;
  return Math.min(use.end_s, Math.max(use.start_s, use.start_s + (seconds - use.source_in_s)));
}

// --- Troca de contexto ---

/** Alterna entre Montagem e Fonte; o modo Fonte só existe com um plano carregado. */
export function setMode(mode) {
  if (mode === state.mode || (mode === "source" && state.plan === null)) {
    renderModeGroup();
    return;
  }
  enterContext(mode);
}

/** Abre uma fonte no modo Fonte, no começo dela e sem seleção. */
export function chooseSource(sourceId) {
  enterContext("source", sourceById(sourceId) === null ? null : sourceId);
}

/**
 * "Ver fonte": abre a fonte `sourceId` em `at` (o `in_s` do segmento) e, com `range`, destaca esse intervalo da
 * fonte como seleção (o painel passa a mostrar a situação e onde ele aparece na montagem).
 */
export function openSource(sourceId, { at = 0, range = null } = {}) {
  const source = sourceById(sourceId);
  if (source === null) return;
  enterContext("source", sourceId, snapBoundary(at, source.frame_rate, source.duration_s));
  if (range !== null) selection.selectRange(range.start, range.end, { exact: true });
}

/**
 * Duplo clique num bloco (P1): abre a fonte como o "Ver fonte" e guarda de onde veio. `origin` traz o nome do bloco
 * ("segmento 3"), o início dele na montagem e o cursor da montagem, ao qual o "Voltar para a montagem" retorna.
 */
export function openSourceFrom(sourceId, { at, range, origin: from }) {
  if (sourceById(sourceId) === null) return;
  origin = { sourceId, ...from };
  openSource(sourceId, { at, range });
  renderOrigin();
}

/** Faixa do topo do modo Fonte: aparece só enquanto a fonte aberta é a que o duplo clique abriu. */
function renderOrigin() {
  if (origin !== null && (state.mode !== "source" || state.sourceId !== origin.sourceId)) origin = null;
  dom.origin.hidden = origin === null;
  if (origin === null) return;
  const rate = state.plan?.frame_rate;
  dom.originText.textContent = `Aberta pelo ${origin.name} da montagem (${rate ? timecode(origin.start, rate) : ""})`;
}

/** "Ir para a montagem": volta ao modo Montagem com o cursor em `time` (segundos da montagem). */
export function goToMontage(time) {
  const plan = state.plan;
  if (plan === null) return;
  enterContext("assembly", state.sourceId, snap(time, plan.frame_rate, plan.duration_s));
}

/** Alt+clique na barra de uso: leva à montagem no ponto que corresponde ao instante clicado da fonte, se ele é usado. */
export function goToUsedPart(sourceSeconds) {
  const source = sourceById(state.sourceId);
  if (source === null) return;
  const hits = usesAt(source, sourceSeconds).sort((a, b) => USE_PRIORITY[a.kind] - USE_PRIORITY[b.kind]);
  if (hits.length === 0) {
    toast("Este trecho da fonte não é usado na montagem.");
    return;
  }
  goToMontage(montageTime(hits[0], sourceSeconds));
}

// --- Alternância no topo e lista de fontes ---

function renderModeGroup() {
  for (const input of dom.modeInputs) {
    input.checked = input.value === state.mode;
    if (input.value === "source") input.disabled = state.plan === null;
  }
}

let listSignature = "";

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/**
 * Miniatura da fonte (S2): um quadro da tira (`overview.js`), o do meio do primeiro trecho usado, ou o do meio da fonte.
 * Fonte de áudio fica com o ícone; sem tira (ainda carregando, ou sem `createImageBitmap`) a miniatura fica vazia.
 */
function drawThumb(canvas, source) {
  const strip = overviewOf(source.id)?.strip;
  const context = canvas.getContext?.("2d");
  if (!strip || !context) return;
  const first = source.uses?.[0];
  const at = first ? (first.source_in_s + first.source_out_s) / 2 : source.duration_s / 2;
  const tile = Math.min(strip.tiles - 1, Math.max(0, Math.floor((at / Math.max(source.duration_s, 1e-3)) * strip.tiles)));
  context.drawImage(strip.bitmap, tile * strip.tileWidth, 0, strip.tileWidth, strip.tileHeight, 0, 0, canvas.width, canvas.height);
}

/** Régua de aproveitamento (S1): a duração inteira com os trechos usados marcados na cor do tipo da fonte. */
function usageRuler(source) {
  const ruler = element("span", `source-ruler kind-${source.kind}`);
  ruler.setAttribute("aria-hidden", "true");
  const duration = Math.max(source.duration_s, 1e-3);
  for (const use of source.uses ?? []) {
    const mark = element("i", "");
    mark.style.left = `${(use.source_in_s / duration) * 100}%`;
    mark.style.width = `${Math.max(0.5, ((use.source_out_s - use.source_in_s) / duration) * 100)}%`;
    ruler.append(mark);
  }
  return ruler;
}

/** Linha da lista: miniatura, ícone, `source_id`, tipo, duração e quantas vezes a fonte é usada (ou "Indisponível") e a régua. */
function sourceRow(source) {
  const available = source.available !== false;
  const button = element("button", "source-row");
  button.type = "button";
  button.dataset.source = source.id;
  if (!available) {
    button.classList.add("is-unavailable");
    button.title = `${source.error.code}: ${source.error.message}`;
  }
  const head = element("span", "source-head");
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("class", "icon icon-small");
  icon.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", source.kind === "video" ? "#i-video" : "#i-audio");
  icon.append(use);
  head.append(icon, element("span", "source-name", source.id));
  const usage = source.used_count === 0 ? "não usada" : `usada ${source.used_count}×`;
  const detail = [KIND_LABELS[source.kind], timecode(source.duration_s, source.frame_rate), available ? usage : "Indisponível"];
  const thumb = element("canvas", "source-thumb");
  thumb.width = 104;
  thumb.height = 60;
  thumb.dataset.source = source.id;
  thumb.setAttribute("aria-hidden", "true");
  drawThumb(thumb, source);
  const text = element("span", "source-text");
  text.append(head, element("span", "source-detail", detail.join(" · ")), usageRuler(source));
  button.append(thumb, text);
  button.addEventListener("click", () => chooseSource(source.id));
  return button;
}

/** `<select>` das telas estreitas: as mesmas fontes (a escolhida é marcada por `markCurrent`). */
function sourceOption(source) {
  const option = element("option", "", `${source.id} (${KIND_LABELS[source.kind]})${source.available === false ? ", indisponível" : ""}`);
  option.value = source.id;
  return option;
}

/**
 * Refaz a lista e o seletor só quando algo que eles mostram mudou. Escolher outra fonte não os refaz (só move a
 * marca, `markCurrent`): refazer trocaria o botão clicado por outro e o foco, e com ele a tecla Espaço de
 * play/pausa, ficariam com o botão novo; a consulta de estado a cada segundo também não pode roubar o foco.
 */
function renderSources() {
  const sources = sourceList();
  const signature = JSON.stringify(sources.map((s) => [s.id, s.kind, s.duration_s, s.used_count, s.available, s.frame_rate]));
  if (signature === listSignature) return;
  listSignature = signature;
  const focused = document.activeElement?.closest?.(".source-row")?.dataset.source ?? null;
  dom.list.replaceChildren(...sources.map((source) => {
    const item = element("li", "source-item");
    item.append(sourceRow(source));
    return item;
  }));
  dom.empty.hidden = sources.length > 0;
  dom.count.textContent = String(sources.length);
  const placeholder = element("option", "", "Escolha uma fonte…");
  placeholder.value = "";
  dom.select.replaceChildren(placeholder, ...sources.map(sourceOption));
  if (focused !== null) dom.list.querySelector(`[data-source="${CSS.escape(focused)}"]`)?.focus();
}

/** Marca a fonte aberta na lista (`aria-current`) e no seletor, sem refazer nenhum dos dois. */
function markCurrent() {
  const current = sourceById(state.sourceId)?.id ?? null;
  for (const row of dom.list.querySelectorAll(".source-row")) {
    if (row.dataset.source === current) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
  }
  dom.select.value = current ?? "";
}

for (const input of dom.modeInputs) {
  input.addEventListener("change", () => {
    if (input.checked) setMode(input.value);
  });
}
dom.select.addEventListener("change", () => chooseSource(dom.select.value));
dom.originBack.addEventListener("click", () => {
  const back = origin?.montage ?? 0;
  origin = null;
  goToMontage(back);
});

function render() {
  renderModeGroup();
  renderSources();
  markCurrent();
  renderOrigin();
}

on("plan", render);
on("status", render);
on("context", render);
// A tira de uma fonte chegou: só a miniatura dela é redesenhada (a lista não é refeita, para não tirar o foco).
on("overview", (sourceId) => {
  const source = sourceById(sourceId);
  for (const canvas of dom.list.querySelectorAll(".source-thumb")) {
    if (source && canvas.dataset.source === sourceId) drawThumb(canvas, source);
  }
});
render();
