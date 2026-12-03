// Painel do trecho (F4 passo 4, F6 passo 4 e F7): o que há na seleção e o botão "Copiar para IA".
//
// O conteúdo vem pronto do servidor, então a tela só desenha e copia: não recalcula nenhum intervalo. Na Montagem
// é `GET /api/selection` (segmentos, camadas e legendas com tempos da fonte, timecodes e o bloco de texto; com
// `audio_tracks` no plano o servidor acrescenta `tracks` e a seção "Trilhas:" ao texto: o painel copia o texto e lista as
// trilhas que cruzam o trecho na seção "Trilhas", depois de "Segmentos", com o papel pelos rótulos de `roles.js`, os mesmos da timeline); no modo
// Fonte, `GET /api/source/selection` (situação do trecho da fonte: usado, descartado ou parcial, e cada parte usada
// com o ponto da montagem em que aparece). "Ver fonte" (num segmento) e "Ir para a montagem" (numa parte usada) são
// a ida e a volta entre os dois modos (`sources.js`). O painel também é recolhível (botão da barra superior ou
// tecla `\`) e, abaixo de 1280px, abre como sobreposição. Sem permissão da área de transferência, o texto aparece
// num campo selecionável dentro do painel. A proporção do plano vai para `<html data-aspect>` (`syncAspect`), que o CSS usa
// para pôr o palco de um plano 9:16 numa coluna à direita com o painel e a timeline à esquerda.

import * as api from "./api.js";
import { ROLE_LABELS } from "./roles.js";
import { openCaptionEditor } from "./caption-edit.js";
import { clearSelection } from "./selection.js";
import { goToMontage, openSource } from "./sources.js";
import { on, state } from "./store.js";
import { seconds3 } from "./timecode.js";
import { toast } from "./status.js";

const LAYER_LABELS = { text: "texto", image: "imagem", video: "vídeo" };
const STATUS_LABELS = { used: "Usado", partial: "Parcialmente usado", discarded: "Descartado" };

const dom = {
  app: document.getElementById("app"),
  toggle: document.getElementById("panel-toggle"),
  title: document.getElementById("panel-title"),
  clear: document.getElementById("panel-clear"),
  body: document.getElementById("panel-body"),
  copy: document.getElementById("btn-copy"),
  manual: document.getElementById("manual-copy"),
  manualText: document.getElementById("manual-text"),
};

let data = null; // trecho carregado do servidor (null: sem seleção, carregando ou com erro)
let loadError = null;
let sequence = 0;
let controller = null;

// --- Abrir e fechar o painel ---

/** Abre ou fecha o painel (grade de `#app` e `aria-expanded` do botão). */
export function setPanelOpen(open) {
  state.panelOpen = open;
  dom.app.dataset.panel = open ? "open" : "closed";
  dom.toggle.setAttribute("aria-expanded", String(open));
}

export function togglePanel() {
  setPanelOpen(!state.panelOpen);
}

/**
 * Proporção do plano exibido em `<html data-aspect>` ("16:9", "9:16", ...), lida só pelo CSS: num plano 9:16, na
 * Montagem e a partir de 1280px, o palco vira uma coluna à direita da altura toda e o painel e a timeline vão para a
 * esquerda. Sem plano (troca de plano em curso) o valor anterior fica, para a grade não pular antes do plano novo chegar.
 */
function syncAspect() {
  const ratio = state.plan?.profile?.aspect_ratio;
  if (ratio) document.documentElement.dataset.aspect = ratio;
}

/** O painel abre aberto em tela larga (1280px ou mais) e recolhido nas menores, onde ele sobrepõe o palco. */
export function initPanelLayout() {
  setPanelOpen(window.matchMedia("(min-width: 1280px)").matches);
}

// --- Desenho do conteúdo ---

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/**
 * Item de lista com título, detalhe e, opcionalmente, um botão de ação (textos sempre por `textContent`, nunca como HTML).
 * `kind` dá a cor do filete à esquerda (a do papel na timeline: `video`, `audio`, `text`, `layer`, `caption`, `voice`, `music`,
 * `effect`); é só apresentação, o texto do item diz o que ele é.
 */
function item(head, detail, action = null, kind = null) {
  const node = element("li", kind ? `panel-item kind-${kind}` : "panel-item");
  node.append(element("div", "item-head", head));
  if (detail) node.append(element("div", "item-detail", detail));
  if (action !== null) {
    const button = element("button", "link-btn", action.label);
    button.type = "button";
    button.addEventListener("click", action.run);
    node.append(button);
  }
  return node;
}

function section(title, items) {
  const node = element("section", "panel-section");
  // O título é o primeiro filho (os testes e a leitura em ordem dependem disso); o contador vem logo depois, à direita.
  node.append(element("h3", "", title));
  const count = element("span", "section-count", String(items.length));
  count.setAttribute("aria-hidden", "true");
  node.append(count);
  if (items.length === 0) {
    node.append(element("p", "panel-none", "nenhum"));
  } else {
    const list = element("ul", "panel-list");
    list.append(...items);
    node.append(list);
  }
  return node;
}

/** "Ver fonte": abre a fonte do segmento no `in_s` dele, com o intervalo inteiro do segmento destacado. */
function viewSource(segment) {
  const planned = state.plan?.segments[segment.index - 1];
  if (!planned) return;
  openSource(planned.source_id, { at: planned.source_in_s, range: { start: planned.source_in_s, end: planned.source_out_s } });
}

function segmentItem(segment) {
  const head = `Segmento ${segment.index} · ${segment.source_id}`;
  const action = { label: "Ver fonte", run: () => viewSource(segment) };
  if (segment.video !== null) {
    const { source_in_s: from, source_out_s: to } = segment.video;
    return item(head, `Fonte: ${seconds3(from)} a ${seconds3(to)}`, action, "video");
  }
  return item(head, `Só o áudio do corte ${segment.audio_cut.toUpperCase()} entra no trecho`, action, "audio");
}

/** Trilha de `audio_tracks` que cruza o trecho: papel (rótulo da timeline), fonte e os intervalos na fonte e na montagem. */
function trackItem(track) {
  const loop = track.loop ? " (em loop)" : "";
  return item(
    `Trilha ${track.index} · ${ROLE_LABELS[track.role] ?? track.role}`,
    `Fonte ${track.source_id}: ${seconds3(track.source_in_s)} a ${seconds3(track.source_out_s)} · Montagem ${seconds3(track.start_s)} a ${seconds3(track.end_s)}${loop}`,
    null,
    track.role,
  );
}

function layerItem(layer) {
  const head = `Camada ${layer.index} · ${LAYER_LABELS[layer.type] ?? layer.type}`;
  if (layer.type === "text") return item(head, JSON.stringify(layer.text), null, "text");
  if (layer.type === "video") {
    return item(head, `Fonte ${layer.source_id}: ${seconds3(layer.source_in_s)} a ${seconds3(layer.source_out_s)}`, null, "layer");
  }
  return item(head, `Fonte ${layer.source_id}`, null, "layer");
}

/** Legendas do trecho sem repetir o item quando ele aparece em mais de um lugar da montagem. */
function captionItems(captions) {
  const seen = new Set();
  const items = [];
  for (const caption of captions) {
    if (seen.has(caption.item)) continue;
    seen.add(caption.item);
    // P7: o lápis abre a edição do texto ali mesmo (só na Montagem, onde a legenda existe).
    const edit = {
      label: "Editar texto",
      run: (event) => openCaptionEditor(caption.item, { clientX: event?.clientX ?? 0, clientY: event?.clientY ?? 0,
        returnFocus: event?.currentTarget ?? null }),
    };
    items.push(item(`Legenda ${caption.item}`, JSON.stringify(caption.text), edit, "caption"));
  }
  return items;
}

const PART_LABELS = {
  segment: (part) => `Segmento ${part.index}`,
  audio: (part) => `Áudio do segmento ${part.index}`,
  layer: (part) => `Camada ${part.index} (vídeo)`,
  track: (part) => `Trilha ${part.index} (${part.role})`, // trilha de `audio_tracks`, com o role (voice, music, effect)
};

/** Parte usada da fonte: de onde (tempos da fonte) para onde (timecode da montagem), com o atalho para lá. */
function sourcePartItem(part) {
  const where = part.loop
    ? `${part.start_timecode} a ${part.end_timecode} (em loop)`
    : `${part.start_timecode} (${seconds3(part.start_s)})`;
  return item(
    PART_LABELS[part.kind](part),
    `Fonte ${seconds3(part.source_in_s)} a ${seconds3(part.source_out_s)} · Montagem ${where}`,
    { label: "Ir para a montagem", run: () => goToMontage(part.start_s) },
    part.kind === "track" ? part.role : part.kind === "segment" ? "video" : part.kind === "audio" ? "audio" : "layer",
  );
}

/** Situação do trecho da fonte como texto com marcador de cor (a cor nunca é a única pista). */
function statusLine(data) {
  const line = element("p", "source-status");
  const dot = element("span", `status-dot dot-${data.status === "used" ? `used-${data.source_kind}` : data.status}`);
  dot.setAttribute("aria-hidden", "true");
  line.append(dot, element("span", "", STATUS_LABELS[data.status]));
  return line;
}

/** Atalhos reais da seleção (os de `shortcuts.js` e do ponteiro da timeline), mostrados no painel vazio (T01). */
const SELECTION_SHORTCUTS = [
  ["Marcar entrada", "I"],
  ["Marcar saída", "O"],
  ["Selecionar arrastando", "Shift + arraste"],
  ["Selecionar o bloco", "Alt + clique"],
  ["Limpar a seleção", "Esc"],
];

/** Gestos da caixa de um trecho usado no modo Fonte (P2, A02), mostrados sob os atalhos da seleção. */
const BOX_SHORTCUTS = [
  ["Expandir ou encurtar", "arrastar a borda"],
  ["Mover no bruto", "arrastar o meio"],
  ["Um quadro · dez", "← → · Shift"],
  ["Entrada, saída, caixa", "Tab"],
];

function shortcutList(rows = SELECTION_SHORTCUTS) {
  const list = element("dl", "panel-keys");
  for (const [label, keys] of rows) {
    const value = element("dd");
    value.append(element("kbd", "kbd", keys));
    list.append(element("dt", "", label), value);
  }
  return list;
}

function rangeBox(selection) {
  const box = element("dl", "range-box");
  const rows = [
    ["Início", selection.start_timecode, selection.start_s],
    ["Fim", selection.end_timecode, selection.end_s],
    ["Duração", selection.duration_timecode, selection.duration_s],
  ];
  for (const [label, code, seconds] of rows) {
    box.append(element("dt", "", label));
    const value = element("dd", "mono", `${code} (${seconds3(seconds)})`);
    box.append(value);
  }
  return box;
}

function renderPanel() {
  const source = state.mode === "source";
  dom.title.textContent = source ? "Trecho da fonte" : "Trecho";
  dom.body.replaceChildren();
  // "Limpar" (T02) aparece com qualquer marca, como o Esc de `shortcuts.js`, e faz o mesmo.
  dom.clear.hidden = state.marks.start === null && state.marks.end === null;
  if (state.selection === null) {
    dom.body.append(
      element(
        "p",
        "panel-empty",
        source
          ? "Selecione um trecho na barra de uso: arraste com Shift ou use I e O."
          : "Selecione um trecho na timeline: arraste com Shift ou use I e O.",
      ),
      shortcutList(),
      ...(source ? [element("h3", "panel-keys-title", "Para mudar um trecho usado"), shortcutList(BOX_SHORTCUTS)] : []),
    );
  } else if (loadError !== null) {
    dom.body.append(element("p", "panel-empty", loadError));
  } else if (data === null) {
    dom.body.append(element("p", "panel-empty", "Carregando o trecho…"));
  } else if (source) {
    dom.body.append(rangeBox(data), statusLine(data), section("Partes usadas", data.parts.map(sourcePartItem)));
  } else {
    // `tracks` só vem com `audio_tracks` no plano; sem ele o painel é o da 2.9.0.
    const tracks = data.tracks === undefined ? [] : [section("Trilhas", data.tracks.map(trackItem))];
    dom.body.append(
      rangeBox(data),
      section("Segmentos", data.segments.map(segmentItem)),
      ...tracks,
      section("Camadas", data.layers.map(layerItem)),
      section("Legendas", captionItems(data.captions)),
    );
  }
  dom.copy.disabled = data === null;
  if (data === null) hideManual();
}

// --- Carga da seleção no servidor ---

/** Busca o trecho da seleção atual; um gesto mais novo cancela e invalida a busca anterior. */
function refresh() {
  controller?.abort();
  data = null;
  loadError = null;
  hideManual();
  const selection = state.selection;
  if (selection === null) {
    renderPanel();
    return;
  }
  const mine = ++sequence;
  controller = new AbortController();
  renderPanel();
  const request =
    state.mode === "source"
      ? api.getSourceSelection(state.sourceId, selection.start, selection.end, controller.signal)
      : api.getSelection(selection.start, selection.end, controller.signal);
  request.then(
    (result) => {
      if (mine !== sequence) return;
      data = result;
      renderPanel();
    },
    (error) => {
      if (mine !== sequence || error.name === "AbortError") return;
      loadError = error.message || "Não foi possível carregar o trecho.";
      renderPanel();
    },
  );
}

// --- Copiar para IA ---

function hideManual() {
  dom.manual.hidden = true;
  dom.manualText.value = "";
}

/** Sem a área de transferência: mostra o texto num campo, já selecionado, para o operador copiar. */
function showManual(text) {
  setPanelOpen(true);
  dom.manual.hidden = false;
  dom.manualText.value = text;
  dom.manualText.focus();
  dom.manualText.select();
}

/** Copia o bloco de texto do trecho para a área de transferência (toast) ou, sem permissão, para o campo manual. */
export async function copySelection() {
  if (state.selection === null) {
    toast("Selecione um trecho para copiar.");
    return;
  }
  if (data === null) {
    toast("O trecho ainda está carregando.");
    return;
  }
  const text = data.text;
  try {
    await navigator.clipboard.writeText(text);
    hideManual();
    toast("Trecho copiado");
  } catch {
    showManual(text);
  }
}

dom.toggle.addEventListener("click", togglePanel);
dom.copy.addEventListener("click", copySelection);
dom.clear.addEventListener("click", () => clearSelection());
on("selection", ({ commit }) => {
  if (commit) refresh();
});
// Outro modo ou outra fonte: o trecho carregado é do contexto anterior; relê o da visão que passou a estar na tela.
on("context", refresh);
// Lista de pedidos sem área de transferência (`requests.js`): o mesmo campo de cópia manual.
on("manual-copy", ({ text }) => showManual(text));
on("plan", renderPanel);
on("plan", syncAspect);
renderPanel();
