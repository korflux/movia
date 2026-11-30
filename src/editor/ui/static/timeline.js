// Timeline em canvas (F4): régua, faixas, blocos com J/L hachurado, zoom, playhead, scrub e seleção.
//
// No modo Fonte (F6) o mesmo canvas vira a barra de uso da fonte aberta: uma faixa com a duração inteira dela em
// "descartado" e, por cima, os trechos que a montagem usa (`source.uses`, já mesclados quando se cruzam). A régua,
// o zoom, o scrub e a seleção são os mesmos; o Alt+clique num trecho usado leva à montagem no ponto correspondente,
// e o balão de um trecho usado diz onde ele aparece ("Montagem 00:00:04:00, segmento 2").
//
// Trilhas de `audio_tracks` (phase 18): abaixo das faixas A1+ há uma faixa por papel ("Voz", "Música", "Efeitos"), só dos papéis
// presentes no plano, cada uma com o token de cor próprio; trilhas sobrepostas do mesmo papel vão para linhas separadas.
//
// Estrutura: o `#tl-scroller` dá a rolagem nativa (barra horizontal e vertical) e o canvas fica colado
// (`position: sticky`) no canto visível, desenhando só o que cabe na janela; o rótulo das faixas (à esquerda)
// e a régua (no topo) não rolam. Faixas, de cima para baixo: Legendas, Texto, Camadas (imagem e vídeo), V1
// (segmentos), A1 (áudio dos segmentos, com a parte J/L hachurada além do vídeo), A2+ (demais trilhas de segmento) e,
// por último, as faixas de papel das `audio_tracks`.
// Blocos que se sobrepõem na mesma faixa vão para linhas separadas dentro dela.
//
// Gestos: clique/arraste = scrub (quadro composto); Shift+arraste = seleção; Alt+clique num bloco = intervalo
// exato do bloco; arrastar uma alça na régua ajusta a seleção; Ctrl+roda = zoom; roda = rolagem horizontal.
// Magnetismo (P4, A07): no Shift+arraste e no arrasto de uma alça a borda gruda, num raio de 8 px, no início ou fim de um
// bloco, no cursor ou na outra marca (`snap.js`), com uma guia e a etiqueta de onde grudou; Ctrl solta o ímã.
// Duplo clique (P1, A01): num bloco com vídeo ou áudio de origem (segmento, áudio de segmento, trilha, camada de vídeo) abre
// a fonte inteira no modo Fonte, no ponto de entrada do fragmento e com ele destacado (`sources.openSourceFrom`); nos
// outros blocos (letreiro, imagem) só seleciona o bloco, como o Alt+clique; na legenda abre a edição do texto (P7).
// Botão direito (P3 e P5, A04): abre o menu de pedidos (`contextmenu.js`) com o bloco sob o ponteiro; pelo teclado, a tecla
// Menu ou Shift+F10 no canvas abre o mesmo menu sob o cursor, sem item. Os pedidos da lista (`requests.js`) ganham marca
// na timeline (A06): contorno laranja no item, losango na régua para o quadro e faixa tracejada para o trecho.
// Fonte inteira (P2, A02 e A03): no modo Fonte a faixa de uso mostra a tira de quadros da fonte (`overview.js`) e, embaixo,
// a onda do áudio; cada trecho usado é uma caixa. Arrastar uma borda expande ou encurta, arrastar o meio de uma caixa já
// escolhida a move (mesma duração), sempre preso a quadro e com o ímã; pelo teclado, com a caixa escolhida, ← e → movem
// a borda ativa um quadro (Shift: dez), Tab troca entre entrada, saída e caixa, Enter confirma e Esc desfaz. A mudança
// vira um pedido "Expandir", "Encurtar" ou "Mover" (`contextmenu.openAdjust` e `requests.js`); nada muda no plano.
//
// Desenho na marca MovIA (Etapa 2, T01): cabeça de faixa com faixa de cor, ícone (o mesmo path do sprite do index.html,
// lido do DOM), nome legível e código (V1, A1, "trilha"); faixa sem blocos encolhe e diz "vazia"; bloco com fundo tingido
// da cor do papel, filete superior na cor cheia e texto claro; seleção em laranja (Corte) com etiquetas I e O na régua; o
// cursor usa a ponta do símbolo.
//
// ponytail: desenho completo a cada quadro de reprodução, sem índice espacial nem camada separada para o
// playhead; separar uma camada de cursor/seleção se planos de milhares de blocos pesarem na reprodução.

import * as player from "./player.js";
import { ROLE_LABELS } from "./roles.js";
import * as selection from "./selection.js";
import { snapTime } from "./snap.js";
import { openCaptionEditor } from "./caption-edit.js";
import { openAdjust, openMenu } from "./contextmenu.js";
import { overviewOf } from "./overview.js";
import { requestList } from "./requests.js";
import { goToUsedPart, montageTime, openSourceFrom, usesAt } from "./sources.js";
import { activeSource, duration, emit, fps, hasContext, on, state } from "./store.js";
import { snapBoundary, timecode } from "./timecode.js";

const RULER_H = 28;
const ROW_H = 24;
const ROW_GAP = 2;
const LANE_PAD = 5;
const LANE_GAP = 1; // o vão entre faixas é a linha que as separa
const EMPTY_LANE_H = 22; // faixa sem blocos encolhe (T01: "Camadas vazia")
const LABEL_W = 132;
const LABEL_W_NARROW = 40;
export const TINT = 0.3; // fundo do bloco: 30% da cor do papel sobre o painel, como o `color-mix` do catálogo
const RIGHT_PAD = 24;
const HANDLE_HIT_PX = 6;
const MIN_PPS = 0.5;
const MAX_FRAME_PX = 48; // zoom máximo: 48 px por quadro
const HATCH_PX = 8;
const USAGE_ROW_H = 36; // a barra de uso é uma faixa só e mais alta que as da montagem
const STRIP_ROW_H = 54; // com a tira de quadros (P2), a altura de um quadro da tira (`STRIP_TILE_HEIGHT` do servidor)
const WAVE_ROW_H = 30; // faixa da onda do áudio sob a tira
const BOX_EDGE_PX = 6; // alcance da borda de uma caixa de trecho usado para o arrasto
const USE_PRIORITY = { segment: 0, layer: 1, track: 2, audio: 3 }; // uso que a caixa mexe quando junta vários
const ASSEMBLY_HINT = "Clique: mover cursor · Shift+arraste, I e O: selecionar · Alt+clique: bloco";
const SNAP_HINT = "Ímã ligado · Ctrl solta · Clique: mover cursor · Shift+arraste, I e O: selecionar";
const SOURCE_HINT =
  "Clique: mover cursor · Shift+arraste, I e O: selecionar · Alt+clique num trecho usado: ir para a montagem · claro: usado, escuro: descartado";

/** Abreviação de cada papel de trilha e ordem das faixas (os rótulos completos vêm de `roles.js`, também usado pelo painel). */
const ROLE_SHORT = { voice: "Vz", music: "Mu", effect: "Ef" };
const ROLE_ORDER = ["voice", "music", "effect"];

const dom = {
  zone: document.getElementById("timeline"),
  scroller: document.getElementById("tl-scroller"),
  canvas: document.getElementById("tl-canvas"),
  spacer: document.getElementById("tl-spacer"),
  zoom: document.getElementById("zoom"),
  zoomFit: document.getElementById("zoom-fit"),
  tip: document.getElementById("tl-tip"),
  title: document.getElementById("tl-title"),
  hint: document.getElementById("tl-hint"),
};
const ctx = dom.canvas.getContext("2d");
const narrowQuery = window.matchMedia("(max-width: 1023px)");

let lanes = []; // faixas calculadas do plano (blocos, linhas e posição vertical)
let contentHeight = 0;
let pps = 50; // pixels por segundo
let zoomFit = true; // enquanto verdadeiro a montagem inteira cabe na largura (também ao redimensionar)
let viewW = 0;
let viewH = 0;
let dpr = 1;
let colors = {};
let fonts = { ui: "system-ui, 'Segoe UI', sans-serif", mono: "ui-monospace, Consolas, monospace" };
let hatch = null;
let hover = null; // bloco sob o ponteiro
let drag = null; // gesto em andamento: { type: "scrub" | "select" | "handle", ... }
let guide = null; // onde o ímã grudou durante um arrasto: { seconds, label }
let activeBox = null; // caixa de trecho usado escolhida no modo Fonte (P2)
let boxEdit = null; // mudança em curso da caixa: { block, use, which, from: { in, out }, to: { in, out } }
let drawQueued = false;

// --- Cores (lidas dos tokens do CSS; texto do bloco escolhido pelo maior contraste) ---

function luminance(hex) {
  const channel = (offset) => {
    const value = parseInt(hex.slice(offset, offset + 2), 16) / 255;
    return value <= 0.03928 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(1) + 0.7152 * channel(3) + 0.0722 * channel(5);
}

/** Branco ou o tom escuro do kit, o que der mais contraste sobre `background` (mínimo de 4,5:1 nas faixas do design). */
function readableOn(background, dark) {
  const contrast = (a, b) => (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
  const bg = luminance(background);
  return contrast(bg, luminance("#ffffff")) >= contrast(bg, luminance(dark)) ? "#ffffff" : dark;
}

/** `#rrggbb` com `ratio` de `color` sobre `base` (mistura linear por canal, como o `color-mix` em sRGB). */
export function mixHex(color, base, ratio) {
  if (!/^#[0-9a-f]{6}$/i.test(color) || !/^#[0-9a-f]{6}$/i.test(base)) return color;
  const channel = (hex, offset) => parseInt(hex.slice(offset, offset + 2), 16);
  return `#${[1, 3, 5].map((offset) => Math.round(channel(color, offset) * ratio + channel(base, offset) * (1 - ratio))
    .toString(16).padStart(2, "0")).join("")}`;
}

function readColors() {
  const style = getComputedStyle(document.documentElement);
  const token = (name) => style.getPropertyValue(name).trim();
  const dark = token("--accent-text");
  const panel = token("--bg-panel");
  // `fill` é a cor cheia do papel (filete e faixa da cabeça); `tint` é o fundo do bloco e `text`, o texto sobre ele.
  const lane = (name) => {
    const tint = mixHex(token(name), panel, TINT);
    return { fill: token(name), tint, text: readableOn(tint, dark) };
  };
  fonts = {
    ui: token("--font-ui") || "system-ui, 'Segoe UI', sans-serif",
    mono: token("--font-mono") || "ui-monospace, Consolas, monospace",
  };
  colors = {
    base: token("--bg-base"),
    panel: token("--bg-panel"),
    raised: token("--bg-raised"),
    border: token("--border"),
    borderStrong: token("--border-strong"),
    accentText: dark,
    text: token("--text"),
    muted: token("--text-muted"),
    accent: token("--accent"),
    agent: token("--agent"),
    agentText: token("--agent-text"),
    playhead: token("--playhead"),
    selection: token("--selection"),
    video: lane("--lane-video"),
    audio: lane("--lane-audio"),
    voice: lane("--lane-voice"),
    music: lane("--lane-music"),
    effect: lane("--lane-effect"),
    textLane: lane("--lane-text"),
    layer: lane("--lane-layer"),
    caption: lane("--lane-caption"),
    discarded: lane("--lane-discarded"),
  };
}

// --- Faixas e blocos a partir do plano ---

function labelWidth() {
  return narrowQuery.matches ? LABEL_W_NARROW : LABEL_W;
}

/** Distribui os blocos da faixa em linhas sem sobreposição e devolve quantas linhas foram necessárias. */
function packRows(blocks) {
  const rowEnds = [];
  for (const block of [...blocks].sort((a, b) => a.start - b.start || a.end - b.end)) {
    let row = rowEnds.findIndex((end) => end <= block.start + 1e-6);
    if (row === -1) {
      row = rowEnds.length;
      rowEnds.push(0);
    }
    rowEnds[row] = block.end;
    block.row = row;
  }
  return Math.max(1, rowEnds.length);
}

function oneLine(text) {
  return String(text).replace(/\s+/g, " ").trim();
}

function fixed(value) {
  return Number(value).toFixed(3);
}

/**
 * Bloco de áudio de um segmento: a janela inteira, com a parte além do vídeo (J e L) marcada como hachurada.
 *
 * Com `crossfade` no corte (phase 18, `crossfade_in_s`/`crossfade_out_s` do segmento) o bloco leva os intervalos em que o
 * fade age: os primeiros `d` da janela de áudio para o fade-in e os últimos `d` para o fade-out. `drawBlock` cruza duas rampas
 * sobre cada um; sem o campo o bloco é o de antes.
 */
function audioBlock(segment, label, tip) {
  const crossfades = [];
  if (segment.crossfade_in_s) crossfades.push([segment.audio_start_s, segment.audio_start_s + segment.crossfade_in_s]);
  if (segment.crossfade_out_s) crossfades.push([segment.audio_end_s - segment.crossfade_out_s, segment.audio_end_s]);
  return {
    ...(crossfades.length ? { crossfades } : {}),
    start: segment.audio_start_s,
    end: segment.audio_end_s,
    solidStart: Math.max(segment.audio_start_s, segment.start_s),
    solidEnd: Math.min(segment.audio_end_s, segment.end_s),
    label,
    tip,
    select: [segment.audio_start_s, segment.audio_end_s],
  };
}

// --- Ganho e fades de uma trilha de `audio_tracks` (a visão do servidor já traz os padrões aplicados) ---

/** Nível dos pontos de ganho em `t` segundos do início da trilha: linear em dB entre os pontos, constante fora deles (0 sem pontos). */
function pointsDbAt(track, t) {
  const points = track.gain_points ?? [];
  if (points.length === 0) return 0;
  if (t <= points[0].t_s) return points[0].gain_db;
  for (let index = 1; index < points.length; index += 1) {
    const before = points[index - 1];
    const after = points[index];
    if (t <= after.t_s) {
      const span = Math.max(after.t_s - before.t_s, 1e-9);
      return before.gain_db + ((after.gain_db - before.gain_db) * (t - before.t_s)) / span;
    }
  }
  return points[points.length - 1].gain_db;
}

/** Ganho total em dB da trilha no instante `seconds` da montagem: `gain_db` mais os pontos (como o grafo; o fade é à parte). */
function trackGainDb(track, seconds) {
  return track.gain_db + pointsDbAt(track, seconds - track.start_s);
}

/** Fator de amplitude do fade (0 a 1) no instante `seconds`: rampa linear de entrada e de saída, como o `afade` do grafo. */
function fadeFactor(track, seconds) {
  const elapsed = seconds - track.start_s;
  const remaining = track.end_s - seconds;
  const fadeIn = track.fade_in_s > 0 ? Math.min(1, Math.max(0, elapsed) / track.fade_in_s) : 1;
  const fadeOut = track.fade_out_s > 0 ? Math.min(1, Math.max(0, remaining) / track.fade_out_s) : 1;
  return Math.min(fadeIn, fadeOut);
}

/** Dica do bloco da trilha sob o ponteiro: papel, fonte, intervalos na montagem e na fonte (o fim vem do servidor em `source_out_s`, que com loop é o fim da fonte) e o ganho em dB naquele instante. */
function trackTip(track, index, seconds) {
  const loop = track.loop ? ", em loop" : "";
  const factor = fadeFactor(track, seconds);
  const fade = factor < 1 ? ` (em fade, ${Math.round(factor * 100)}% da amplitude)` : "";
  return (
    `Trilha ${index + 1} (${ROLE_LABELS[track.role]}): ${track.source_id}\n` +
    `Montagem ${fixed(track.start_s)} s a ${fixed(track.end_s)} s\n` +
    `Fonte ${fixed(track.in_s)} s a ${fixed(track.source_out_s)} s${loop}\n` +
    `Ganho: ${trackGainDb(track, seconds).toFixed(1)} dB${fade}`
  );
}

function buildLanes(plan) {
  const captions = (plan.captions?.occurrences ?? []).map((occurrence) => ({
    start: occurrence.start_s,
    end: occurrence.end_s,
    label: oneLine(occurrence.text),
    tip: `Legenda ${occurrence.item}: ${occurrence.text}`,
    name: `legenda ${occurrence.item}`,
    ref: { kind: "caption", index: occurrence.item, text: oneLine(occurrence.text).slice(0, 60) },
    select: [occurrence.start_s, occurrence.end_s],
  }));
  const texts = [];
  const layers = [];
  for (const layer of plan.layers) {
    const range = [layer.start_s, layer.end_s];
    if (layer.type === "text") {
      texts.push({
        start: layer.start_s,
        end: layer.end_s,
        label: oneLine(layer.text),
        tip: `Camada ${layer.index} (texto): ${layer.text}`,
        name: `camada ${layer.index}`,
        ref: { kind: "layer", index: layer.index, text: oneLine(layer.text).slice(0, 60) },
        select: range,
      });
    } else {
      const kind = layer.type === "video" ? "vídeo" : "imagem";
      const origin = layer.type === "video" ? ` (fonte ${fixed(layer.source_in_s)} s a ${fixed(layer.source_out_s)} s)` : "";
      layers.push({
        start: layer.start_s,
        end: layer.end_s,
        label: layer.source_id,
        tip: `Camada ${layer.index} (${kind}): ${layer.source_id}${origin}`,
        name: `camada ${layer.index}`,
        ref: { kind: "layer", index: layer.index },
        ...(layer.type === "video" ? { source: { id: layer.source_id, in: layer.source_in_s, out: layer.source_out_s } } : {}),
        select: range,
      });
    }
  }
  const video = plan.segments.map((segment) => ({
    start: segment.start_s,
    end: segment.end_s,
    label: `${segment.index} · ${segment.source_id}`,
    name: `segmento ${segment.index}`,
    ref: { kind: "segment", index: segment.index },
    source: { id: segment.source_id, in: segment.source_in_s, out: segment.source_out_s },
    tip: `Segmento ${segment.index}: ${segment.source_id}, fonte ${fixed(segment.source_in_s)} s a ${fixed(segment.source_out_s)} s`,
    select: [segment.start_s, segment.end_s],
  }));
  const audio = [];
  const trackLanes = Math.max(1, ...plan.segments.map((segment) => segment.tracks.length));
  for (let index = 0; index < trackLanes; index += 1) audio.push([]);
  for (const segment of plan.segments) {
    if (segment.audio_mode === "mute") {
      audio[0].push({
        start: segment.start_s,
        end: segment.end_s,
        solidStart: segment.start_s,
        solidEnd: segment.end_s,
        muted: true,
        label: "mudo",
        tip: `Segmento ${segment.index}: sem áudio`,
        select: [segment.start_s, segment.end_s],
      });
      continue;
    }
    segment.tracks.forEach((track, index) => {
      const jl = segment.audio_start_s < segment.start_s - 1e-6 || segment.audio_end_s > segment.end_s + 1e-6;
      const tip =
        `Áudio do segmento ${segment.index}: ${track.source_id}, fonte ${fixed(track.in_s)} s a ${fixed(track.out_s)} s` +
        (track.gain_db ? `, ganho ${track.gain_db} dB` : "") +
        (jl ? "\nA parte hachurada passa do limite do vídeo (corte J ou L)." : "") +
        (segment.crossfade_in_s || segment.crossfade_out_s
          ? "\nCrossfade: as rampas cruzadas marcam o fade equal-power do corte."
          : "");
      audio[index].push({
        ...audioBlock(segment, track.source_id, tip),
        name: `áudio do segmento ${segment.index}`,
        ref: { kind: "audio", index: segment.index },
        source: { id: track.source_id, in: track.in_s, out: track.out_s },
      });
    });
  }
  // Trilhas de `audio_tracks`: um bloco por trilha, na faixa do papel dela (índice base 1, como no "Copiar para IA").
  const roleBlocks = { voice: [], music: [], effect: [] };
  (plan.audio_tracks ?? []).forEach((track, index) => {
    roleBlocks[track.role]?.push({
      start: track.start_s,
      end: track.end_s,
      label: track.source_id,
      tip: "",
      // O ganho depende do ponto sob o ponteiro, então a dica é calculada por instante (como a barra de uso do modo Fonte).
      tipAt: (seconds) => trackTip(track, index, seconds),
      select: [track.start_s, track.end_s],
      name: `trilha ${index + 1}`,
      ref: { kind: "track", index: index + 1 },
      source: { id: track.source_id, in: track.in_s, out: track.source_out_s },
      track,
    });
  });
  const specs = [
    { key: "caption", label: "Legendas", short: "L", icon: "i-captions", color: colors.caption, blocks: captions },
    { key: "text", label: "Texto", short: "T", icon: "i-text", color: colors.textLane, blocks: texts },
    { key: "layer", label: "Camadas", short: "C", icon: "i-layers", color: colors.layer, blocks: layers },
    { key: "video", label: "Vídeo", code: "V1", short: "V1", icon: "i-video", color: colors.video, blocks: video },
    ...audio.map((blocks, index) => ({
      key: `audio${index + 1}`,
      label: "Áudio",
      code: `A${index + 1}`,
      short: `A${index + 1}`,
      icon: "i-audio",
      color: colors.audio,
      blocks,
    })),
    ...ROLE_ORDER.filter((role) => roleBlocks[role].length > 0).map((role) => ({
      key: `role-${role}`,
      label: ROLE_LABELS[role],
      code: "trilha",
      short: ROLE_SHORT[role],
      icon: "i-audio",
      color: colors[role],
      blocks: roleBlocks[role],
    })),
  ];
  let y = 0;
  return specs.map((spec) => {
    if (spec.blocks.length === 0) {
      // Faixa vazia: fina, sem linhas de bloco, com "vazia" no lugar do código.
      const lane = { ...spec, code: "vazia", rows: 0, empty: true, y, h: EMPTY_LANE_H };
      y += EMPTY_LANE_H + LANE_GAP;
      contentHeight = y;
      return lane;
    }
    const rows = packRows(spec.blocks);
    const height = LANE_PAD * 2 + rows * ROW_H + (rows - 1) * ROW_GAP;
    const lane = { ...spec, rows, y, h: height };
    y += height + LANE_GAP;
    contentHeight = y;
    return lane;
  });
}

// --- Barra de uso da fonte aberta (modo Fonte) ---

/** Nome curto do lugar da montagem que usa a fonte: o segmento (vídeo ou áudio dele), a camada ou a trilha de `audio_tracks`. */
function placeShort(use) {
  if (use.kind === "track") return `Tril. ${use.index}`;
  return use.kind === "layer" ? `Cam. ${use.index}` : `Seg. ${use.index}`;
}

function placeLong(use) {
  const base =
    use.kind === "segment"
      ? `segmento ${use.index}`
      : use.kind === "audio"
        ? `áudio do segmento ${use.index}`
        : use.kind === "track"
          ? `trilha ${use.index} (${use.role})`
          : `camada ${use.index} (vídeo)`;
  return use.loop ? `${base}, em loop` : base;
}

/** Une os usos que se cruzam (o vídeo e o áudio do mesmo segmento): a barra mostra onde há uso, não quantos. */
function mergeUses(uses) {
  const merged = [];
  for (const use of [...uses].sort((a, b) => a.source_in_s - b.source_in_s)) {
    const last = merged[merged.length - 1];
    if (last && use.source_in_s <= last.end + 1e-6) {
      last.end = Math.max(last.end, use.source_out_s);
      last.uses.push(use);
    } else {
      merged.push({ start: use.source_in_s, end: use.source_out_s, uses: [use] });
    }
  }
  return merged;
}

/** Uma faixa: o fundo "descartado" na duração inteira e os trechos usados por cima, na cor do tipo da fonte. */
function buildSourceLanes(source) {
  const rate = state.plan.frame_rate;
  const base = {
    start: 0,
    end: source.duration_s,
    row: 0,
    discarded: true, // desenhado hachurado (T06): o que a montagem não usa
    color: colors.discarded,
    label: "",
    tip: "Descartado: este trecho da fonte não aparece na montagem.",
  };
  const used = mergeUses(source.uses).map((range) => ({
    start: range.start,
    end: range.end,
    row: 0,
    box: true,
    uses: range.uses,
    label: [...new Set(range.uses.map(placeShort))].join(" · "),
    name: "trecho usado",
    tip: "",
    // O balão depende do ponto sob o ponteiro: cada uso que cobre o instante diz onde ele cai na montagem.
    tipAt: (seconds) =>
      usesAt({ uses: range.uses }, seconds)
        .map((use) => `Montagem ${timecode(montageTime(use, seconds), rate)}, ${placeLong(use)}`)
        .join("\n"),
  }));
  const color = source.kind === "video" ? colors.video : colors.audio;
  const view = overviewOf(source.id);
  const strip = source.kind === "video" ? view?.strip ?? null : null;
  const peaks = view?.peaks?.length ? view.peaks : null;
  const rowH = strip ? STRIP_ROW_H : USAGE_ROW_H;
  const usageH = LANE_PAD * 2 + rowH;
  const lanes = [{ key: "usage", label: source.kind === "video" ? "Vídeo" : "Áudio", short: "U",
    icon: source.kind === "video" ? "i-video" : "i-audio", color, rows: 1, rowH, y: 0, h: usageH, blocks: [base, ...used],
    strip, peaks: source.kind === "video" ? null : peaks, duration: source.duration_s }];
  if (source.kind === "video" && peaks) {
    lanes.push({ key: "wave", label: "Áudio", short: "A", icon: "i-audio", color: colors.audio, rows: 1, rowH: WAVE_ROW_H,
      y: usageH + LANE_GAP, h: LANE_PAD * 2 + WAVE_ROW_H, blocks: [], peaks, duration: source.duration_s, ranges: used });
  }
  contentHeight = lanes.reduce((total, lane) => total + lane.h + LANE_GAP, 0);
  return lanes;
}

/** Faixas do contexto atual: a montagem inteira, ou a barra de uso da fonte aberta (vazia sem fonte escolhida). */
function currentLanes() {
  contentHeight = 0;
  if (!state.plan) return [];
  if (state.mode === "assembly") return buildLanes(state.plan);
  const source = activeSource();
  return source === null ? [] : buildSourceLanes(source);
}

// --- Zoom e rolagem ---

function fitPps() {
  return Math.max(MIN_PPS, (viewW - labelWidth() - RIGHT_PAD) / Math.max(duration(), 0.001));
}

function maxPps() {
  return Math.max(fitPps(), fps() * MAX_FRAME_PX);
}

function clampPps(value) {
  return Math.min(maxPps(), Math.max(Math.min(fitPps(), maxPps()), value));
}

function sliderFromPps() {
  const fit = fitPps();
  const max = maxPps();
  return max <= fit ? 0 : (100 * Math.log(pps / fit)) / Math.log(max / fit);
}

function ppsFromSlider(value) {
  const fit = fitPps();
  return fit * (maxPps() / fit) ** (value / 100);
}

/** Aplica o zoom `next` mantendo o instante `anchorTime` na mesma posição da tela (`anchorX`). */
function applyZoom(next, anchorTime = null, anchorX = null) {
  const scroller = dom.scroller;
  const left = labelWidth();
  const anchor = anchorTime ?? (scroller.scrollLeft + (viewW - left) / 2) / pps;
  const x = anchorX ?? left + (viewW - left) / 2;
  pps = clampPps(next);
  syncSpacer();
  scroller.scrollLeft = Math.max(0, anchor * pps - (x - left));
  dom.zoom.value = String(Math.round(sliderFromPps()));
  requestDraw();
}

function syncSpacer() {
  dom.spacer.style.width = `${labelWidth() + duration() * pps + RIGHT_PAD}px`;
  dom.spacer.style.height = `${RULER_H + contentHeight + 8}px`;
}

/** Mantém o cursor à vista: rola a timeline quando ele sai da janela (reprodução, quadro a quadro, saltos). */
function keepCursorVisible() {
  const left = labelWidth();
  const x = left + state.cursor * pps - dom.scroller.scrollLeft;
  if (x > viewW - 24 || x < left) {
    dom.scroller.scrollLeft = Math.max(0, state.cursor * pps - 0.2 * (viewW - left));
  }
}

// --- Canvas: tamanho, hachura e desenho ---

/**
 * Mede a área da timeline e redimensiona o canvas (CSS e pixels do dispositivo), sem pedir desenho.
 *
 * Fonte única do tamanho: `layoutCanvas` (aviso do `ResizeObserver`) e `draw` a usam. O `draw` a chama quando a medida
 * guardada não bate com a área real: o aviso de tamanho pode chegar com a área ainda zerada (página aberta fora de vista,
 * janela restaurada num monitor grande) e, sem outro aviso, a timeline ficava vazia até o usuário redimensionar a janela.
 */
function resizeCanvas() {
  viewW = dom.scroller.clientWidth;
  viewH = dom.scroller.clientHeight;
  dpr = window.devicePixelRatio || 1;
  dom.canvas.style.width = `${viewW}px`;
  dom.canvas.style.height = `${viewH}px`;
  dom.canvas.width = Math.max(1, Math.round(viewW * dpr));
  dom.canvas.height = Math.max(1, Math.round(viewH * dpr));
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const tile = document.createElement("canvas");
  tile.width = tile.height = Math.round(HATCH_PX * dpr);
  const tileCtx = tile.getContext("2d");
  tileCtx.strokeStyle = "rgba(238, 240, 242, 0.22)";
  tileCtx.lineWidth = 2 * dpr;
  tileCtx.beginPath();
  tileCtx.moveTo(0, tile.height);
  tileCtx.lineTo(tile.width, 0);
  tileCtx.stroke();
  hatch = ctx.createPattern(tile, "repeat");
  hatch.setTransform(new DOMMatrix().scale(1 / dpr));
  if (zoomFit && state.plan) pps = fitPps();
  syncSpacer();
  dom.zoom.value = String(Math.round(sliderFromPps()));
}

function layoutCanvas() {
  resizeCanvas();
  requestDraw();
}

export function requestDraw() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(draw);
}

function xOf(seconds) {
  return labelWidth() + seconds * pps - dom.scroller.scrollLeft;
}

function fitText(text, maxWidth) {
  if (ctx.measureText(text).width <= maxWidth) return text;
  let low = 0;
  let high = text.length;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (ctx.measureText(`${text.slice(0, middle)}…`).width <= maxWidth) low = middle;
    else high = middle - 1;
  }
  return low > 0 ? `${text.slice(0, low)}…` : "";
}

/**
 * Rampas de fade e linha de ganho de uma trilha, dentro do bloco já recortado (`y` e `rowH` são os da linha dele).
 *
 * Os fades são lineares, como o `afade` do grafo: a parte atenuada vira um triângulo escuro e a borda dele, a rampa. A
 * linha de ganho liga o ganho total da trilha (`gain_db` mais os pontos) ao longo do bloco, numa escala vertical própria da
 * trilha, do menor ao maior nível dela com 3 px de folga; sem variação (nenhum ponto de ganho que mude o nível) ela não é desenhada,
 * porque uma reta no meio só cortaria o nome da fonte e o valor fixo já está na dica. Os fades não entram na linha.
 */
function drawTrackShape(track, x1, x2, y, rowH) {
  const pad = 3;
  ctx.fillStyle = "rgba(18, 18, 20, 0.45)";
  ctx.strokeStyle = "rgba(255, 255, 255, 0.85)";
  ctx.lineWidth = 1;
  const fadeIn = Math.min(track.fade_in_s, track.end_s - track.start_s) * pps;
  const fadeOut = Math.min(track.fade_out_s, track.end_s - track.start_s) * pps;
  if (fadeIn > 0) {
    ctx.beginPath();
    ctx.moveTo(x1, y);
    ctx.lineTo(x1 + fadeIn, y);
    ctx.lineTo(x1, y + rowH);
    ctx.closePath();
    ctx.fill();
    ctx.beginPath();
    ctx.moveTo(x1, y + rowH);
    ctx.lineTo(x1 + fadeIn, y);
    ctx.stroke();
  }
  if (fadeOut > 0) {
    ctx.beginPath();
    ctx.moveTo(x2 - fadeOut, y);
    ctx.lineTo(x2, y);
    ctx.lineTo(x2, y + rowH);
    ctx.closePath();
    ctx.fill();
    ctx.beginPath();
    ctx.moveTo(x2 - fadeOut, y);
    ctx.lineTo(x2, y + rowH);
    ctx.stroke();
  }
  const vertices = [[track.start_s, trackGainDb(track, track.start_s)]];
  for (const point of track.gain_points ?? []) vertices.push([track.start_s + point.t_s, trackGainDb(track, track.start_s + point.t_s)]);
  vertices.push([track.end_s, trackGainDb(track, track.end_s)]);
  const levels = vertices.map(([, level]) => level);
  const low = Math.min(...levels);
  const high = Math.max(...levels);
  if (high - low < 1e-6) return;
  const yOfLevel = (level) => y + pad + ((high - level) / (high - low)) * (rowH - 2 * pad);
  ctx.strokeStyle = "rgba(238, 240, 242, 0.8)";
  ctx.lineWidth = 1.4;
  ctx.beginPath();
  vertices.forEach(([seconds, level], index) => {
    const x = index === 0 ? x1 : index === vertices.length - 1 ? x2 : xOf(seconds);
    if (index === 0) ctx.moveTo(x, yOfLevel(level));
    else ctx.lineTo(x, yOfLevel(level));
  });
  ctx.stroke();
}

/** Tira de quadros da fonte na faixa de uso: cada quadro cobre a mesma fração da duração, só os visíveis são desenhados. */
function drawStrip(lane, top) {
  const { bitmap, tiles, tileWidth, tileHeight } = lane.strip;
  const y = top + LANE_PAD;
  const span = lane.duration / tiles;
  const left = labelWidth();
  for (let index = 0; index < tiles; index += 1) {
    const x1 = xOf(index * span);
    const x2 = xOf((index + 1) * span);
    if (x2 < left || x1 > viewW) continue;
    ctx.drawImage(bitmap, index * tileWidth, 0, tileWidth, tileHeight, x1, y, Math.max(1, x2 - x1), lane.rowH);
  }
}

/** Onda do áudio: um traço por faixa de picos, mais claro nos trechos usados quando a faixa os conhece. */
function drawWave(lane, top) {
  const y = top + LANE_PAD;
  const middle = y + lane.rowH / 2;
  const count = lane.peaks.length;
  const span = lane.duration / count;
  const left = labelWidth();
  const used = (seconds) => (lane.ranges ?? lane.blocks.filter((block) => block.box))
    .some((block) => seconds >= block.start && seconds <= block.end);
  for (let index = 0; index < count; index += 1) {
    const x = xOf((index + 0.5) * span);
    if (x < left || x > viewW) continue;
    const half = Math.max(0.5, (lane.peaks[index] / 255) * (lane.rowH / 2 - 1));
    ctx.fillStyle = lane.color.fill;
    ctx.globalAlpha = used((index + 0.5) * span) ? 0.9 : 0.35;
    ctx.fillRect(x - 0.5, middle - half, 1, half * 2);
  }
  ctx.globalAlpha = 1;
}

/** Caixa de um trecho usado (P2): contorno na cor do tipo, a escolhida em branco, e a mudança em curso por cima (A03). */
function drawBox(lane, block, y, rowH) {
  const x1 = xOf(block.start);
  const x2 = xOf(block.end);
  ctx.save();
  ctx.lineWidth = block === activeBox ? 2.5 : 2;
  ctx.strokeStyle = block === activeBox ? colors.text : lane.color.fill;
  ctx.beginPath();
  ctx.roundRect(x1 + 1, y + 1, Math.max(2, x2 - x1 - 2), rowH - 2, 5);
  ctx.stroke();
  if (block === activeBox) {
    // Alças nas bordas, como as de A02.
    ctx.fillStyle = colors.text;
    for (const x of [x1, x2]) ctx.fillRect(x - 2, y + rowH / 2 - 8, 4, 16);
  }
  const changed = boxEdit && boxEdit.block === block
    && (Math.abs(boxEdit.to.in - boxEdit.from.in) > 1e-6 || Math.abs(boxEdit.to.out - boxEdit.from.out) > 1e-6);
  if (changed) {
    const nx1 = xOf(block.start + (boxEdit.to.in - boxEdit.from.in));
    const nx2 = xOf(block.end + (boxEdit.to.out - boxEdit.from.out));
    ctx.setLineDash([4, 3]);
    ctx.strokeStyle = colors.text;
    ctx.lineWidth = 1;
    ctx.strokeRect(x1 + 0.5, y + 0.5, x2 - x1 - 1, rowH - 1);
    ctx.setLineDash([]);
    ctx.globalAlpha = 0.25;
    ctx.fillStyle = colors.accent;
    ctx.fillRect(nx1, y, nx2 - nx1, rowH);
    ctx.globalAlpha = 1;
    ctx.fillStyle = hatch;
    ctx.fillRect(nx1, y, nx2 - nx1, rowH);
    ctx.strokeStyle = colors.accent;
    ctx.lineWidth = 2;
    ctx.strokeRect(nx1 + 1, y + 1, nx2 - nx1 - 2, rowH - 2);
    const label = boxDelta(boxEdit);
    if (label) {
      ctx.font = `600 10.5px ${fonts.mono}`;
      const width = ctx.measureText(label).width + 10;
      const edgeX = boxEdit.which === "end" ? nx2 : nx1;
      const tagX = boxEdit.which === "end" ? edgeX + 4 : edgeX - width - 4;
      ctx.fillStyle = colors.accent;
      ctx.beginPath();
      ctx.roundRect(tagX, y + 4, width, 16, 3);
      ctx.fill();
      ctx.fillStyle = colors.accentText;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(label, tagX + 5, y + 12.5);
    }
  }
  if (block.label) {
    ctx.font = `600 10.5px ${fonts.mono}`;
    const text = fitText(block.label, Math.max(0, x2 - x1 - 12));
    if (text) {
      const width = ctx.measureText(text).width + 10;
      ctx.fillStyle = lane.color.tint;
      ctx.fillRect(x1 + 3, y + rowH - 18, width, 15);
      ctx.fillStyle = lane.color.text;
      ctx.textBaseline = "middle";
      ctx.textAlign = "left";
      ctx.fillText(text, x1 + 8, y + rowH - 10);
    }
  }
  ctx.restore();
}

/** Diferença da mudança em curso perto da borda ("+1.250 s"); a do meio da caixa diz quanto ela andou. */
function boxDelta(edit) {
  const delta = edit.which === "end" ? edit.to.out - edit.from.out : edit.which === "start" ? edit.from.in - edit.to.in
    : edit.to.in - edit.from.in;
  return Math.abs(delta) < 1e-6 ? "" : `${delta > 0 ? "+" : ""}${delta.toFixed(3)} s`;
}

/** Duas rampas cruzadas (a que sobe e a que desce) entre `xa` e `xb`, sobre a hachura do corte J ou L: o crossfade equal-power. */
function drawCrossfade(xa, xb, y, rowH) {
  ctx.strokeStyle = "rgba(255, 255, 255, 0.9)";
  ctx.lineWidth = 1.5;
  ctx.beginPath();
  ctx.moveTo(xa, y + rowH);
  ctx.lineTo(xb, y);
  ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(xa, y);
  ctx.lineTo(xb, y + rowH);
  ctx.stroke();
}

function drawBlock(lane, block, laneTop) {
  const left = labelWidth();
  const x1 = xOf(block.start);
  const x2 = xOf(block.end);
  const width = Math.max(1, x2 - x1);
  const rowH = lane.rowH ?? ROW_H;
  const color = block.color ?? lane.color;
  const y = laneTop + LANE_PAD + block.row * (rowH + ROW_GAP);
  ctx.save();
  ctx.beginPath();
  ctx.roundRect(x1, y, width, rowH, 5);
  if (block.muted) {
    ctx.setLineDash([4, 3]);
    ctx.strokeStyle = color.fill;
    ctx.lineWidth = 1;
    ctx.stroke();
  } else if (block.discarded) {
    // O descartado escurece o que está embaixo (a tira de quadros, quando há) e ganha a hachura, só fora dos trechos usados.
    ctx.clip();
    const boxes = lane.blocks.filter((item) => item.box).sort((a, b) => a.start - b.start);
    let from = block.start;
    const gaps = [];
    for (const box of boxes) {
      if (box.start > from) gaps.push([from, box.start]);
      from = Math.max(from, box.end);
    }
    if (from < block.end) gaps.push([from, block.end]);
    for (const [a, b] of gaps) {
      const gx = xOf(a);
      const gw = Math.max(1, xOf(b) - gx);
      ctx.fillStyle = lane.strip || lane.peaks ? "rgba(12, 13, 16, 0.62)" : colors.base;
      ctx.fillRect(gx, y, gw, rowH);
      ctx.fillStyle = hatch;
      ctx.fillRect(gx, y, gw, rowH);
    }
  } else if (block.box) {
    ctx.restore();
    drawBox(lane, block, y, rowH);
    return;
  } else {
    ctx.clip();
    ctx.fillStyle = color.tint;
    ctx.fillRect(x1, y, width, rowH);
    ctx.fillStyle = color.fill;
    ctx.fillRect(x1, y, width, 2);
    for (const [from, to] of [[block.start, block.solidStart], [block.solidEnd, block.end]]) {
      if (to - from <= 1e-6) continue;
      const a = xOf(from);
      const b = xOf(to);
      ctx.fillStyle = "rgba(18, 18, 20, 0.5)";
      ctx.fillRect(a, y, b - a, rowH);
      ctx.fillStyle = hatch;
      ctx.fillRect(a, y, b - a, rowH);
    }
    if (block.track) drawTrackShape(block.track, x1, x2, y, rowH);
    for (const [from, to] of block.crossfades ?? []) drawCrossfade(xOf(from), xOf(to), y, rowH);
    ctx.globalAlpha = 0.45;
    ctx.strokeStyle = color.fill;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.roundRect(x1 + 0.5, y + 0.5, width - 1, rowH - 1, 5);
    ctx.stroke();
    ctx.globalAlpha = 1;
  }
  ctx.restore();
  if (hover === block) {
    ctx.save();
    ctx.strokeStyle = colors.text;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.roundRect(x1 + 0.5, y + 0.5, width - 1, rowH - 1, 5);
    ctx.stroke();
    ctx.restore();
  }
  // Texto no trecho sólido do bloco, que acompanha a borda esquerda da janela quando o bloco passa dela.
  const solidStart = block.solidStart ?? block.start;
  const solidEnd = block.solidEnd ?? block.end;
  let textLeft = Math.max(xOf(solidStart), left) + 6;
  let textRight = Math.min(xOf(solidEnd), viewW) - 4;
  if (block.track) {
    // O triângulo escuro do fade rebaixa o fundo e o contraste de 4,5:1 do texto (escolhido para a cor cheia da faixa) deixa
    // de valer sob ele: o rótulo da trilha só ocupa o trecho fora das rampas.
    const length = block.track.end_s - block.track.start_s;
    textLeft = Math.max(textLeft, x1 + Math.min(block.track.fade_in_s, length) * pps + 6);
    textRight = Math.min(textRight, x2 - Math.min(block.track.fade_out_s, length) * pps - 4);
  }
  if (textRight - textLeft > 18) {
    ctx.fillStyle = block.muted ? colors.muted : color.text;
    const label = fitText(block.label, textRight - textLeft);
    if (label) ctx.fillText(label, textLeft, y + rowH / 2 + 0.5);
  }
}

function pickTickSteps() {
  const rate = fps();
  const candidates = [1, 2, 5, 10].map((frames) => frames / rate).filter((step) => step < 1);
  return [...candidates, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600];
}

function drawRuler(visibleStart, visibleEnd) {
  const left = labelWidth();
  ctx.fillStyle = colors.panel;
  ctx.fillRect(left, 0, viewW - left, RULER_H);
  ctx.strokeStyle = colors.border;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(left, RULER_H - 0.5);
  ctx.lineTo(viewW, RULER_H - 0.5);
  ctx.stroke();
  const steps = pickTickSteps();
  const major = steps.find((step) => step * pps >= 90) ?? steps[steps.length - 1];
  const minorDivisions = [5, 2].find((divisions) => (major / divisions) * pps >= 10) ?? 1;
  const minor = major / minorDivisions;
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, 0, viewW - left, RULER_H);
  ctx.clip();
  ctx.font = `500 10px ${fonts.mono}`;
  ctx.textBaseline = "alphabetic";
  ctx.textAlign = "left";
  for (let index = Math.floor(visibleStart / minor); index * minor <= visibleEnd; index += 1) {
    const seconds = index * minor;
    if (seconds < 0 || seconds > duration() + 1e-6) continue;
    const x = Math.round(xOf(seconds)) + 0.5;
    const isMajor = index % minorDivisions === 0;
    ctx.strokeStyle = isMajor ? colors.borderStrong : colors.border;
    ctx.beginPath();
    ctx.moveTo(x, RULER_H - 1);
    ctx.lineTo(x, RULER_H - (isMajor ? 10 : 6));
    ctx.stroke();
    if (isMajor) {
      ctx.fillStyle = colors.muted;
      ctx.fillText(timecode(seconds, fps()), x + 4, 14);
    }
  }
  ctx.restore();
}

function drawMarks() {
  const left = labelWidth();
  const { start, end } = state.marks;
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, 0, viewW - left, viewH);
  ctx.clip();
  if (state.selection) {
    const x1 = xOf(start);
    const x2 = xOf(end);
    ctx.fillStyle = colors.selection;
    ctx.fillRect(x1, 0, x2 - x1, viewH);
  }
  for (const [mark, direction, letter] of [[start, 1, "I"], [end, -1, "O"]]) {
    if (mark === null) continue;
    const x = Math.round(xOf(mark)) + 0.5;
    ctx.strokeStyle = colors.accent;
    ctx.fillStyle = colors.accent;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, viewH);
    ctx.stroke();
    // Alça na régua: etiqueta I (entrada) ou O (saída) colada na borda, voltada para dentro do trecho.
    const tagW = 13;
    const tagX = direction > 0 ? x : x - tagW;
    ctx.beginPath();
    ctx.roundRect(tagX, 4, tagW, 16, direction > 0 ? [0, 3, 3, 0] : [3, 0, 0, 3]);
    ctx.fill();
    ctx.fillStyle = colors.accentText;
    ctx.font = `700 10px ${fonts.mono}`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(letter, tagX + tagW / 2, 12.5);
  }
  ctx.restore();
}

function drawPlayhead() {
  const left = labelWidth();
  const x = Math.round(xOf(state.cursor)) + 0.5;
  if (x < left - 6 || x > viewW + 6) return;
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, 0, viewW - left, viewH);
  ctx.clip();
  ctx.strokeStyle = colors.playhead;
  ctx.fillStyle = colors.playhead;
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(x, 0);
  ctx.lineTo(x, viewH);
  ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(x - 7, 0);
  ctx.lineTo(x + 7, 0);
  ctx.lineTo(x + 7, 6);
  ctx.lineTo(x, 15);
  ctx.lineTo(x - 7, 6);
  ctx.closePath();
  ctx.fill();
  ctx.restore();
}

/** Path do ícone `id` do sprite do index.html, lido uma vez do DOM (fonte única do desenho dos ícones); `null` sem ele. */
const iconPaths = new Map();
function iconPath(id) {
  if (!iconPaths.has(id)) {
    const d = document.querySelector?.(`#${id} path`)?.getAttribute?.("d");
    iconPaths.set(id, typeof d === "string" && typeof Path2D === "function" ? new Path2D(d) : null);
  }
  return iconPaths.get(id);
}

/** Linha do meio da primeira linha de blocos da faixa (ou da faixa vazia): onde ficam o nome e o código. */
function laneMiddle(lane, top) {
  return lane.empty ? top + lane.h / 2 : top + LANE_PAD + (lane.rowH ?? ROW_H) / 2;
}

function drawLabels(scrollTop) {
  const left = labelWidth();
  ctx.fillStyle = colors.panel;
  ctx.fillRect(0, 0, left, viewH);
  ctx.save();
  ctx.beginPath();
  ctx.rect(0, RULER_H, left, viewH - RULER_H);
  ctx.clip();
  ctx.textBaseline = "middle";
  ctx.textAlign = "left";
  const short = narrowQuery.matches;
  for (const lane of lanes) {
    const top = RULER_H + lane.y - scrollTop;
    const middle = laneMiddle(lane, top);
    if (short) {
      ctx.font = `500 11px ${fonts.mono}`;
      ctx.fillStyle = colors.muted;
      ctx.fillText(lane.short, 8, middle);
      continue;
    }
    // Faixa de cor do papel, ícone, nome e, à direita, o código (V1, A1, "trilha" ou "vazia").
    ctx.fillStyle = lane.empty ? colors.border : lane.color.fill;
    ctx.fillRect(10, middle - 8, 3, 16);
    const icon = iconPath(lane.icon);
    if (icon && !lane.empty) {
      ctx.save();
      ctx.translate(20, middle - 7);
      ctx.scale(14 / 24, 14 / 24);
      ctx.strokeStyle = colors.muted;
      ctx.lineWidth = 1.75;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.stroke(icon);
      ctx.restore();
    }
    ctx.font = `500 12px ${fonts.ui}`;
    ctx.fillStyle = lane.empty ? colors.muted : colors.text;
    ctx.fillText(lane.label, lane.empty ? 20 : 40, middle);
    if (lane.code) {
      ctx.font = `500 10px ${fonts.mono}`;
      ctx.fillStyle = colors.muted;
      ctx.textAlign = "right";
      ctx.fillText(lane.code, left - 10, middle);
      ctx.textAlign = "left";
    }
  }
  ctx.restore();
  ctx.strokeStyle = colors.border;
  ctx.beginPath();
  ctx.moveTo(left - 0.5, 0);
  ctx.lineTo(left - 0.5, viewH);
  ctx.stroke();
}

function draw() {
  drawQueued = false;
  if (dom.scroller.clientWidth !== viewW || dom.scroller.clientHeight !== viewH) resizeCanvas();
  if (viewW === 0 || viewH === 0) return;
  ctx.clearRect(0, 0, viewW, viewH);
  ctx.fillStyle = colors.panel;
  ctx.fillRect(0, 0, viewW, viewH);
  if (!state.plan || lanes.length === 0) {
    ctx.fillStyle = colors.muted;
    ctx.font = `13px ${fonts.ui}`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(state.plan ? "Escolha uma fonte para ver o uso dela." : "Sem plano para mostrar.", viewW / 2, viewH / 2);
    return;
  }
  const left = labelWidth();
  const scrollLeft = dom.scroller.scrollLeft;
  const scrollTop = dom.scroller.scrollTop;
  const visibleStart = scrollLeft / pps;
  const visibleEnd = (scrollLeft + viewW - left) / pps;
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, RULER_H, viewW - left, viewH - RULER_H);
  ctx.clip();
  ctx.font = `500 11.5px ${fonts.ui}`;
  ctx.textBaseline = "middle";
  ctx.textAlign = "left";
  for (const lane of lanes) {
    const top = RULER_H + lane.y - scrollTop;
    if (top > viewH || top + lane.h < RULER_H) continue;
    ctx.fillStyle = lane.empty ? colors.base : colors.panel;
    ctx.fillRect(left, top, viewW - left, lane.h);
    ctx.fillStyle = colors.border;
    ctx.fillRect(0, top + lane.h, viewW, LANE_GAP);
    if (lane.strip) drawStrip(lane, top);
    if (lane.peaks) drawWave(lane, top);
    for (const block of lane.blocks) {
      if (block.end < visibleStart || block.start > visibleEnd) continue;
      drawBlock(lane, block, top);
    }
  }
  ctx.restore();
  drawRuler(visibleStart, visibleEnd);
  // A faixa discreta na régua identifica vídeo composto já disponível no disco. A esmaecida é o que a pré-carga do
  // servidor já deixou pronto no episódio inteiro (cresce à medida que fica pronto); a cheia, por cima, é o que o
  // navegador já recebeu para a reprodução.
  if (state.mode === "assembly") {
    ctx.save();
    ctx.beginPath();
    ctx.rect(left, 0, viewW - left, RULER_H);
    ctx.clip();
    ctx.fillStyle = colors.accent;
    ctx.globalAlpha = 0.4;
    for (const range of state.preloadRanges) {
      ctx.fillRect(xOf(range.start), RULER_H - 4, Math.max(1, xOf(range.end) - xOf(range.start)), 3);
    }
    ctx.globalAlpha = 1;
    for (const range of state.reviewRanges) {
      ctx.fillRect(xOf(range.start), RULER_H - 4, Math.max(1, xOf(range.end) - xOf(range.start)), 3);
    }
    ctx.restore();
  }
  drawItemMarkers(scrollTop);
  drawRangeMarkers();
  drawMarks();
  drawGuide();
  drawPlayhead();
  drawLabels(scrollTop);
}

// --- Acessibilidade do canvas (rótulo, valor do "slider" do cursor) ---

function updateAria() {
  dom.canvas.setAttribute("aria-label", state.mode === "source" ? "Posição na fonte" : "Posição na montagem");
  dom.canvas.setAttribute("aria-valuemax", String(duration()));
  dom.canvas.setAttribute("aria-valuenow", state.cursor.toFixed(3));
  dom.canvas.setAttribute("aria-valuetext", timecode(state.cursor, fps()));
}

// --- Magnetismo (P4) ---

/**
 * Pontos onde a borda pode grudar: a outra marca (nunca a que está sendo arrastada), o cursor e o início e o fim de cada
 * bloco das faixas do contexto. A ordem decide o empate em `snapTime`: marcas e cursor antes dos blocos.
 */
function snapCandidates(dragged = null) {
  const rate = fps();
  const at = (seconds) => timecode(seconds, rate);
  const list = [];
  if (dragged !== "start" && state.marks.start !== null) list.push({ t: state.marks.start, label: `entrada · ${at(state.marks.start)}` });
  if (dragged !== "end" && state.marks.end !== null) list.push({ t: state.marks.end, label: `saída · ${at(state.marks.end)}` });
  list.push({ t: state.cursor, label: `cursor · ${at(state.cursor)}` });
  // Concordância da etiqueta: "da legenda", "da camada", "da trilha"; o resto é masculino ("do segmento").
  const of = (name) => (/^(legenda|camada|trilha) /.test(name) ? `da ${name}` : `do ${name}`);
  for (const lane of lanes) {
    for (const block of lane.blocks) {
      if (!block.name) continue;
      list.push({ t: block.start, label: `início ${of(block.name)} · ${at(block.start)}` });
      list.push({ t: block.end, label: `fim ${of(block.name)} · ${at(block.end)}` });
    }
  }
  return list;
}

/** Instante do ponteiro com o ímã (sem Ctrl), atualizando a guia desenhada; `dragged` exclui a marca arrastada. */
function magnetTime(x, event, dragged = null) {
  const result = snapTime(timeAt(x), snapCandidates(dragged), pps, { enabled: !event.ctrlKey });
  guide = result.snapped ? { seconds: result.seconds, label: result.label } : null;
  return result.seconds;
}

/** Pedidos da lista que valem para o contexto exibido (Montagem, ou a fonte aberta no modo Fonte). */
function visibleMarkers() {
  return requestList()
    .map((item) => item.marker)
    .filter((marker) => marker && (state.mode === "assembly" ? !marker.sourceId : marker.sourceId === state.sourceId));
}

/** Contorno laranja no bloco de cada pedido de item, com um ponto na borda que diz que ele tem pedido (A06). */
function drawItemMarkers(scrollTop) {
  const items = visibleMarkers().filter((marker) => marker.type === "item");
  if (items.length === 0) return;
  const left = labelWidth();
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, RULER_H, viewW - left, viewH - RULER_H);
  ctx.clip();
  ctx.strokeStyle = colors.accent;
  ctx.fillStyle = colors.accent;
  ctx.lineWidth = 2;
  for (const lane of lanes) {
    const top = RULER_H + lane.y - scrollTop;
    for (const block of lane.blocks) {
      if (!block.ref || !items.some((marker) => marker.kind === block.ref.kind && marker.index === block.ref.index)) continue;
      const rowH = lane.rowH ?? ROW_H;
      const y = top + LANE_PAD + block.row * (rowH + ROW_GAP);
      const x1 = xOf(block.start);
      const width = Math.max(2, xOf(block.end) - x1);
      ctx.beginPath();
      ctx.roundRect(x1 + 1, y + 1, width - 2, rowH - 2, 5);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(x1 + width - 2, y + 1, 4, 0, Math.PI * 2);
      ctx.fill();
    }
  }
  ctx.restore();
}

/** Losango na régua e linha tracejada para os pedidos de quadro; faixa tracejada para os de trecho (A06). */
function drawRangeMarkers() {
  const markers = visibleMarkers().filter((marker) => marker.type !== "item");
  if (markers.length === 0) return;
  const left = labelWidth();
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, 0, viewW - left, viewH);
  ctx.clip();
  ctx.strokeStyle = colors.accent;
  ctx.lineWidth = 1;
  for (const marker of markers) {
    if (marker.type === "range") {
      const x1 = xOf(marker.start);
      const x2 = xOf(marker.end);
      ctx.globalAlpha = 0.08;
      ctx.fillStyle = colors.accent;
      ctx.fillRect(x1, RULER_H, x2 - x1, viewH - RULER_H);
      ctx.globalAlpha = 1;
      ctx.setLineDash([3, 3]);
      for (const x of [x1, x2]) {
        ctx.beginPath();
        ctx.moveTo(Math.round(x) + 0.5, RULER_H);
        ctx.lineTo(Math.round(x) + 0.5, viewH);
        ctx.stroke();
      }
      ctx.setLineDash([]);
    } else {
      const x = Math.round(xOf(marker.t)) + 0.5;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(x, RULER_H);
      ctx.lineTo(x, viewH);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = colors.accent;
      ctx.beginPath();
      ctx.moveTo(x, RULER_H - 13);
      ctx.lineTo(x + 6, RULER_H - 7);
      ctx.lineTo(x, RULER_H - 1);
      ctx.lineTo(x - 6, RULER_H - 7);
      ctx.closePath();
      ctx.fill();
    }
  }
  ctx.restore();
}

/** Linha guia tracejada na cor Agente e a etiqueta de onde grudou, no topo das faixas (A07). */
function drawGuide() {
  if (guide === null) return;
  const left = labelWidth();
  const x = Math.round(xOf(guide.seconds)) + 0.5;
  if (x < left || x > viewW) return;
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, 0, viewW - left, viewH);
  ctx.clip();
  ctx.strokeStyle = colors.agent;
  ctx.lineWidth = 1;
  ctx.setLineDash([3, 3]);
  ctx.beginPath();
  ctx.moveTo(x, RULER_H);
  ctx.lineTo(x, viewH);
  ctx.stroke();
  ctx.setLineDash([]);
  if (guide.label) {
    ctx.font = `500 10.5px ${fonts.mono}`;
    const width = ctx.measureText(guide.label).width + 12;
    const tagX = x + 6 + width > viewW ? x - 6 - width : x + 6;
    ctx.fillStyle = colors.agent;
    ctx.beginPath();
    ctx.roundRect(tagX, RULER_H + 4, width, 18, 4);
    ctx.fill();
    ctx.fillStyle = colors.agentText;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(guide.label, tagX + 6, RULER_H + 13.5);
  }
  ctx.restore();
}

/** Liga ou desliga a dica do ímã na barra da timeline enquanto há um arrasto de seleção. */
function setSnapHint(active) {
  dom.hint.textContent = active ? SNAP_HINT : state.mode === "source" ? sourceHint() : ASSEMBLY_HINT;
}

/**
 * Dica da barra no modo Fonte (S3): nome, duração, quantos trechos a montagem lê e quanto do bruto foi aproveitado
 * (`used_parts` e `used_fraction`, calculados no servidor), seguida dos gestos.
 */
function sourceHint() {
  const source = activeSource();
  if (!source || source.used_parts === undefined) return SOURCE_HINT;
  const parts = source.used_parts === 1 ? "1 trecho" : `${source.used_parts} trechos`;
  const percent = Math.round((source.used_fraction ?? 0) * 100);
  return `${source.id} · ${timecode(source.duration_s, source.frame_rate)} · ${parts} na montagem · ${percent}% aproveitado · ${SOURCE_HINT}`;
}

// --- Caixas dos trechos usados no modo Fonte (P2) ---

/** Uso que a caixa mexe: o de maior prioridade entre os que ela junta (segmento, camada, trilha, áudio de segmento). */
function primaryUse(block) {
  return [...block.uses].sort((a, b) => USE_PRIORITY[a.kind] - USE_PRIORITY[b.kind] || a.index - b.index)[0];
}

/** Caixa sob o ponteiro na faixa de uso e a parte dela (`start`, `end` ou `move`), ou `null`. */
function hitBox(x, y) {
  if (state.mode !== "source" || y < RULER_H || x < labelWidth()) return null;
  const lane = lanes.find((item) => item.key === "usage");
  if (!lane) return null;
  const inner = y - RULER_H + dom.scroller.scrollTop;
  if (inner < lane.y || inner >= lane.y + lane.h) return null;
  for (const block of lane.blocks) {
    if (!block.box) continue;
    const x1 = xOf(block.start);
    const x2 = xOf(block.end);
    if (Math.abs(x - x1) <= BOX_EDGE_PX) return { block, which: "start" };
    if (Math.abs(x - x2) <= BOX_EDGE_PX) return { block, which: "end" };
    if (x > x1 && x < x2) return { block, which: "move" };
  }
  return null;
}

function startBoxEdit(block, which) {
  const use = primaryUse(block);
  activeBox = block;
  boxEdit = { block, use, which, from: { in: use.source_in_s, out: use.source_out_s },
    to: { in: use.source_in_s, out: use.source_out_s } };
}

/** Aplica um deslocamento `delta` (segundos da fonte) à parte ativa da mudança, presa a quadro e dentro da fonte. */
function applyBoxDelta(delta) {
  const source = activeSource();
  if (!boxEdit || !source) return;
  const rate = source.frame_rate;
  const limit = source.duration_s;
  const frame = 1 / rate;
  const { from } = boxEdit;
  if (boxEdit.which === "start") {
    boxEdit.to.in = Math.min(Math.max(0, snapBoundary(from.in + delta, rate, limit)), boxEdit.to.out - frame);
  } else if (boxEdit.which === "end") {
    boxEdit.to.out = Math.max(Math.min(limit, snapBoundary(from.out + delta, rate, limit)), boxEdit.to.in + frame);
  } else {
    const length = from.out - from.in;
    const start = Math.min(Math.max(0, snapBoundary(from.in + delta, rate, limit)), Math.max(0, limit - length));
    boxEdit.to = { in: start, out: start + length };
  }
  requestDraw();
}

/** Termina a mudança: sem diferença não há pedido; com ela abre a confirmação "Adicionar aos pedidos" (A03). */
function finishBoxEdit(clientX, clientY) {
  if (!boxEdit) return;
  const edit = boxEdit;
  if (Math.abs(edit.to.in - edit.from.in) < 1e-6 && Math.abs(edit.to.out - edit.from.out) < 1e-6) {
    boxEdit = null;
    requestDraw();
    return;
  }
  const source = activeSource();
  const overlap = [...new Set(source.uses
    .filter((use) => use.kind === "segment" && !(edit.use.kind === "segment" && use.index === edit.use.index))
    .filter((use) => Math.min(use.source_out_s, edit.to.out) - Math.max(use.source_in_s, edit.to.in) > 1e-6)
    .map((use) => use.index))];
  openAdjust({
    clientX,
    clientY,
    sourceId: source.id,
    use: edit.use,
    from: edit.from,
    to: { ...edit.to },
    rate: source.frame_rate,
    overlap,
    onDone: () => {
      boxEdit = null;
      requestDraw();
    },
    returnFocus: dom.canvas,
  });
}

// --- Ponteiro: scrub, seleção, alças e dica dos blocos ---

function pointerPosition(event) {
  const rect = dom.canvas.getBoundingClientRect();
  return { x: event.clientX - rect.left, y: event.clientY - rect.top };
}

function timeAt(x) {
  const seconds = (x - labelWidth() + dom.scroller.scrollLeft) / pps;
  return Math.min(duration(), Math.max(0, seconds));
}

/** Bloco sob o ponteiro: o de cima quando há sobreposição (na barra de uso, o trecho usado sobre o fundo descartado). */
function hitBlock(x, y) {
  if (y < RULER_H || x < labelWidth() || !hasContext()) return null;
  const seconds = (x - labelWidth() + dom.scroller.scrollLeft) / pps;
  const inner = y - RULER_H + dom.scroller.scrollTop;
  for (const lane of lanes) {
    if (inner < lane.y || inner >= lane.y + lane.h) continue;
    const rowH = lane.rowH ?? ROW_H;
    const row = Math.floor((inner - lane.y - LANE_PAD) / (rowH + ROW_GAP));
    if (row < 0 || inner - lane.y - LANE_PAD - row * (rowH + ROW_GAP) > rowH) return null;
    return lane.blocks.findLast((block) => block.row === row && seconds >= block.start && seconds <= block.end) ?? null;
  }
  return null;
}

/** Alça de seleção sob o ponteiro na régua (`"start"` ou `"end"`), a mais próxima dentro do alcance. */
function hitHandle(x, y) {
  if (y >= RULER_H) return null;
  let best = null;
  for (const which of ["start", "end"]) {
    const mark = state.marks[which];
    if (mark === null) continue;
    const distance = Math.abs(x - xOf(mark));
    if (distance <= HANDLE_HIT_PX && (best === null || distance < best.distance)) best = { which, distance };
  }
  return best?.which ?? null;
}

function showTip(event, block) {
  const text = block === null ? "" : block.tipAt ? block.tipAt(timeAt(pointerPosition(event).x)) : block.tip;
  if (!text) {
    dom.tip.hidden = true;
    return;
  }
  dom.tip.textContent = text;
  dom.tip.hidden = false;
  const zone = dom.zone.getBoundingClientRect();
  const left = Math.min(event.clientX - zone.left + 12, zone.width - dom.tip.offsetWidth - 8);
  const top = Math.min(event.clientY - zone.top + 16, zone.height - dom.tip.offsetHeight - 4);
  dom.tip.style.left = `${Math.max(4, left)}px`;
  dom.tip.style.top = `${Math.max(4, top)}px`;
}

function onPointerDown(event) {
  if (event.button !== 0 || !hasContext()) return;
  const { x, y } = pointerPosition(event);
  dom.canvas.focus({ preventScroll: true });
  event.preventDefault();
  if (x < labelWidth()) return;
  showTip(event, null);
  const box = !event.shiftKey && !event.altKey ? hitBox(x, y) : null;
  if (box && (box.which !== "move" || box.block === activeBox)) {
    // Borda de qualquer caixa, ou o meio da caixa já escolhida: começa a mudança (P2).
    startBoxEdit(box.block, box.which);
    drag = { type: "box", anchor: timeAt(x) };
    try {
      dom.canvas.setPointerCapture(event.pointerId);
    } catch {
      // Ponteiro sintético: o arrasto segue pelos eventos do canvas.
    }
    requestDraw();
    return;
  }
  if (box) {
    activeBox = box.block;
    requestDraw();
  } else if (state.mode === "source" && activeBox) {
    activeBox = null;
    requestDraw();
  }
  const handle = hitHandle(x, y);
  if (handle) {
    drag = { type: "handle", which: handle };
    setSnapHint(true);
  } else if (event.altKey) {
    if (state.mode === "source") {
      goToUsedPart(timeAt(x));
      return;
    }
    const block = hitBlock(x, y);
    if (block) selection.selectRange(block.select[0], block.select[1], { exact: true });
    return;
  } else if (event.shiftKey) {
    drag = { type: "select", anchor: magnetTime(x, event) };
    setSnapHint(true);
    requestDraw();
  } else {
    drag = { type: "scrub" };
    player.scrubTo(timeAt(x));
  }
  try {
    dom.canvas.setPointerCapture(event.pointerId);
  } catch {
    // Ponteiro já encerrado ou sintético: o arrasto segue pelos eventos do próprio canvas.
  }
}

function onPointerMove(event) {
  const { x, y } = pointerPosition(event);
  if (drag) {
    if (drag.type === "box") {
      applyBoxDelta(magnetTime(x, event) - drag.anchor);
      return;
    }
    if (drag.type === "scrub") player.scrubTo(timeAt(x));
    else if (drag.type === "select") selection.selectRange(drag.anchor, magnetTime(x, event), { commit: false });
    else selection.moveMark(drag.which, magnetTime(x, event, drag.which), { commit: false });
    requestDraw();
    return;
  }
  const box = hitBox(x, y);
  dom.canvas.style.cursor = hitHandle(x, y) || (box && box.which !== "move") ? "ew-resize"
    : box && box.block === activeBox ? "grab" : "default";
  const block = hitBlock(x, y);
  if (block !== hover) {
    hover = block;
    requestDraw();
  }
  showTip(event, block);
}

function onPointerEnd(event) {
  if (!drag) return;
  const finished = drag;
  drag = null;
  if (dom.canvas.hasPointerCapture(event.pointerId)) dom.canvas.releasePointerCapture(event.pointerId);
  if (finished.type === "box") {
    guide = null;
    finishBoxEdit(event.clientX, event.clientY);
    return;
  }
  if (finished.type === "select") {
    const { x } = pointerPosition(event);
    selection.selectRange(finished.anchor, magnetTime(x, event), { commit: true });
  } else if (finished.type === "handle") {
    emit("selection", { commit: true });
  }
  if (finished.type !== "scrub") {
    guide = null;
    setSnapHint(false);
    requestDraw();
  }
}

/** Duplo clique num bloco da Montagem: abre a fonte de origem dele (P1) ou, sem origem, seleciona o bloco. */
function onDoubleClick(event) {
  if (state.mode !== "assembly" || !hasContext()) return;
  const { x, y } = pointerPosition(event);
  const block = hitBlock(x, y);
  if (!block) return;
  if (block.ref?.kind === "caption") {
    openCaptionEditor(block.ref.index, { clientX: event.clientX, clientY: event.clientY, returnFocus: dom.canvas });
    return;
  }
  if (!block.source) {
    selection.selectRange(block.select[0], block.select[1], { exact: true });
    return;
  }
  openSourceFrom(block.source.id, {
    at: block.source.in,
    range: { start: block.source.in, end: block.source.out },
    origin: { name: block.name, start: block.start, montage: state.cursor },
  });
}

/** Botão direito: o menu de pedidos com o bloco sob o ponteiro (o da Montagem; no modo Fonte não há item). */
function onContextMenu(event) {
  event.preventDefault();
  if (!hasContext()) return;
  const { x, y } = pointerPosition(event);
  const block = state.mode === "assembly" && x >= labelWidth() ? hitBlock(x, y) : null;
  openMenu({ clientX: event.clientX, clientY: event.clientY, block, returnFocus: dom.canvas });
}

/** Tecla Menu ou Shift+F10 no canvas: o mesmo menu, sob o cursor de reprodução e sem item (o teclado não aponta bloco). */
function onCanvasKey(event) {
  if (state.mode === "source" && activeBox && onBoxKey(event)) return;
  if (event.key !== "ContextMenu" && !(event.key === "F10" && event.shiftKey)) return;
  event.preventDefault();
  if (!hasContext()) return;
  const rect = dom.canvas.getBoundingClientRect();
  const x = Math.min(Math.max(xOf(state.cursor), labelWidth()), viewW);
  openMenu({ clientX: rect.left + x, clientY: rect.top + RULER_H, block: null, returnFocus: dom.canvas });
}

/**
 * Teclado da caixa escolhida (P2): ← e → movem a parte ativa um quadro (Shift: dez), Tab troca entre entrada, saída e
 * caixa, Enter confirma e Esc desfaz e solta a caixa. Devolve `true` quando a tecla era da caixa (e não chega aos atalhos).
 */
function onBoxKey(event) {
  const source = activeSource();
  if (!source) return false;
  if (event.key === "Escape") {
    boxEdit = null;
    activeBox = null;
    requestDraw();
  } else if (event.key === "Tab") {
    const order = ["start", "end", "move"];
    const which = boxEdit ? order[(order.indexOf(boxEdit.which) + (event.shiftKey ? 2 : 1)) % 3] : "start";
    const to = boxEdit?.to;
    startBoxEdit(activeBox, which);
    if (to) boxEdit.to = { ...to };
    requestDraw();
  } else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
    if (!boxEdit) startBoxEdit(activeBox, "start");
    const step = (event.shiftKey ? 10 : 1) / source.frame_rate * (event.key === "ArrowLeft" ? -1 : 1);
    const current = boxEdit.which === "end" ? boxEdit.to.out - boxEdit.from.out : boxEdit.to.in - boxEdit.from.in;
    applyBoxDelta(current + step);
  } else if (event.key === "Enter") {
    if (!boxEdit) return false;
    const rect = dom.canvas.getBoundingClientRect();
    finishBoxEdit(rect.left + xOf(boxEdit.block.start), rect.top + RULER_H);
  } else {
    return false;
  }
  event.preventDefault();
  return true;
}

dom.canvas.addEventListener("contextmenu", onContextMenu);
dom.canvas.addEventListener("keydown", onCanvasKey);
dom.canvas.addEventListener("dblclick", onDoubleClick);
dom.canvas.addEventListener("pointerdown", onPointerDown);
dom.canvas.addEventListener("pointermove", onPointerMove);
dom.canvas.addEventListener("pointerup", onPointerEnd);
dom.canvas.addEventListener("pointercancel", onPointerEnd);
dom.canvas.addEventListener("pointerleave", () => {
  showTip(null, null);
  if (hover !== null) {
    hover = null;
    requestDraw();
  }
});
dom.canvas.addEventListener(
  "wheel",
  (event) => {
    if (!hasContext()) return;
    if (event.ctrlKey) {
      event.preventDefault();
      zoomFit = false;
      const { x } = pointerPosition(event);
      applyZoom(pps * (event.deltaY < 0 ? 1.25 : 0.8), timeAt(x), x);
      return;
    }
    // Sem rolagem vertical a roda vertical anda na horizontal, que é o eixo da timeline.
    const noVertical = dom.scroller.scrollHeight <= dom.scroller.clientHeight + 1;
    if (!event.shiftKey && noVertical && Math.abs(event.deltaY) > Math.abs(event.deltaX)) {
      event.preventDefault();
      dom.scroller.scrollLeft += event.deltaY;
    }
  },
  { passive: false },
);
dom.scroller.addEventListener("scroll", requestDraw, { passive: true });
dom.zoom.addEventListener("input", () => {
  zoomFit = false;
  applyZoom(ppsFromSlider(Number(dom.zoom.value)));
});
dom.zoomFit.addEventListener("click", () => {
  zoomFit = true;
  applyZoom(fitPps(), 0, labelWidth());
});

// --- Ligação com o resto da interface ---

/** Plano novo: refaz as faixas e o tamanho do conteúdo, mantendo o zoom escolhido (ou o ajuste à largura). */
function onPlan() {
  lanes = currentLanes();
  hover = null;
  // A caixa escolhida (P2) é reencontrada pelo intervalo nas faixas novas (a tira que chega recria as faixas).
  const same = (block) => lanes.flatMap((lane) => lane.blocks)
    .find((item) => item.box && Math.abs(item.start - block.start) < 1e-6 && Math.abs(item.end - block.end) < 1e-6) ?? null;
  if (activeBox) activeBox = same(activeBox);
  if (boxEdit) {
    const block = same(boxEdit.block);
    boxEdit = block ? { ...boxEdit, block } : null;
  }
  dom.canvas.setAttribute("aria-valuemax", String(duration()));
  if (zoomFit || !state.plan) pps = fitPps();
  else pps = clampPps(pps);
  syncSpacer();
  dom.zoom.value = String(Math.round(sliderFromPps()));
  updateAria();
  requestDraw();
}

/** Trocou o modo ou a fonte aberta: outro tempo e outras faixas, então volta ao ajuste à largura e ao início. */
function onContext() {
  zoomFit = true;
  dom.scroller.scrollLeft = 0;
  dom.title.textContent = state.mode === "source" ? "Fonte inteira" : "Linha do tempo";
  dom.hint.textContent = state.mode === "source" ? sourceHint() : ASSEMBLY_HINT;
  activeBox = null;
  boxEdit = null;
  onPlan();
}

on("plan", onPlan);
on("context", onContext);
on("requests", requestDraw);
on("overview", (sourceId) => {
  if (state.mode === "source" && sourceId === state.sourceId) onPlan();
});
on("cursor", () => {
  updateAria();
  keepCursorVisible();
  requestDraw();
});
on("selection", requestDraw);
on("review", requestDraw);
new ResizeObserver(layoutCanvas).observe(dom.scroller);
// A página que volta a ficar visível redesenha: aberta em segundo plano, a medida da área pode ter ficado zerada.
document.addEventListener?.("visibilitychange", () => {
  if (document.visibilityState === "visible") layoutCanvas();
});
narrowQuery.addEventListener("change", () => {
  onPlan();
  layoutCanvas();
});
readColors();
layoutCanvas();
