// Visão geral de cada fonte inteira no modo Fonte (P2, S1 e S2): a tira de quadros e a onda do áudio, carregadas uma vez.
//
// Ao entrar no modo Fonte a página pede, uma fonte por vez (o servidor também roda um FFmpeg por vez), a tira de quadros
// das fontes de vídeo e os picos de áudio de todas, a fonte aberta primeiro. Sair do modo Fonte para a fila: o pedido em
// curso termina e os seguintes não saem (antes eles seguiam e disputavam a CPU com a revisão, 2026-11-29); voltar retoma
// do que falta. O resultado fica guardado pela versão do
// plano e pela fonte; a timeline desenha a tira e a onda (`overviewOf`), e a lista de fontes usa um quadro da tira como
// miniatura. Falha ou navegador sem `createImageBitmap` deixam a barra de uso como antes, sem tira.

import * as api from "./api.js";
import { emit, on, sourceList, state } from "./store.js";

const entries = new Map(); // `${sha}:${id}` -> { strip: { bitmap, tiles, tileWidth, tileHeight } | null, peaks: number[] | null }
let queue = Promise.resolve();
let version = null;

const keyOf = (sourceId) => `${state.plan?.plan_sha256 ?? ""}:${sourceId}`;

/** O que já chegou da fonte `sourceId` (`{ strip, peaks }`), ou `null` antes da primeira resposta. */
export function overviewOf(sourceId) {
  return entries.get(keyOf(sourceId)) ?? null;
}

async function load(source) {
  const key = keyOf(source.id);
  if (entries.has(key)) return;
  const entry = { strip: null, peaks: null };
  entries.set(key, entry);
  if (source.kind === "video" && typeof createImageBitmap === "function") {
    try {
      const strip = await api.getSourceStrip(source.id);
      entry.strip = { bitmap: await createImageBitmap(strip.blob), tiles: strip.tiles, tileWidth: strip.tileWidth,
        tileHeight: strip.tileHeight };
    } catch {
      // Sem tira: a barra de uso continua com o fundo de antes.
    }
    emit("overview", source.id);
  }
  try {
    const peaks = await api.getSourcePeaks(source.id);
    entry.peaks = peaks.has_audio ? peaks.peaks : [];
  } catch {
    entry.peaks = [];
  }
  emit("overview", source.id);
}

/** Pede a visão das fontes do plano, a aberta primeiro, em série (o servidor também atende uma por vez). */
function loadAll() {
  if (state.mode !== "source" || !state.plan) return;
  if (version !== state.plan.plan_sha256) {
    version = state.plan.plan_sha256;
    entries.clear();
  }
  const sources = sourceList().filter((source) => source.available !== false);
  sources.sort((a, b) => (a.id === state.sourceId ? -1 : b.id === state.sourceId ? 1 : 0));
  const plan = version;
  for (const source of sources) {
    queue = queue.then(() => (state.mode === "source" && version === plan ? load(source) : undefined));
  }
}

on("context", loadAll);
on("plan", loadAll);
