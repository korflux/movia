// Cliente da API local da interface (`ui/server.py`): estado, seleção, quadro de scrub, URL do stream, da
// montagem e (modo Fonte) de cada fonte inteira, e a aprovação da versão exibida.
//
// Todas as rotas exigem o cookie de sessão (`credentials: same-origin`) e respondem no envelope padrão
// `{ ok, data | error: { code, message } }`. O vídeo é consumido direto pelo `<video>` (URL do stream);
// aqui só se monta essa URL, porque o elemento não lê cabeçalhos nem corpo de erro.
//
// Plano da página (phase 12): `setPlan(nome)` fixa o plano que esta página exibe e toda chamada que depende dele (estado,
// seleção, quadro, stream, modo Fonte, abertura da revisão e aprovação) passa a levar `plan=<nome>`. Sem plano (`null`, a
// raiz) nenhuma chamada muda: URLs e corpos são os da 2.3.0. As chamadas do vínculo de revisão (janela, áudio, status,
// batimento, cancelamento e fechamento) seguem o `lease`, que já pertence ao plano.

import { frameRequestTime, selectionParam } from "./timecode.js";

let activePlan = null;

/** Plano que esta página exibe: `null` é a raiz (sem `plan` nos pedidos), um nome é `plans/<nome>/`. */
export function setPlan(name) {
  activePlan = name ?? null;
}

/** Parâmetro `plan=` do plano exibido, com o separador pedido (`?` ou `&`), ou nada na raiz. */
function planParam(separator) {
  return activePlan === null ? "" : `${separator}plan=${encodeURIComponent(activePlan)}`;
}

/** Erro da API com o código público e a mensagem segura do servidor. */
export class ApiError extends Error {
  constructor(code, message, status) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

/** Lê um erro de resposta: o envelope JSON quando existe, um código genérico senão. */
async function failure(response) {
  let envelope = null;
  try {
    envelope = await response.json();
  } catch {
    // Corpo que não é JSON (queda do servidor, proxy): o status basta.
  }
  const error = envelope?.error;
  return new ApiError(error?.code ?? "REQUEST_FAILED", error?.message ?? "A requisição falhou.", response.status);
}

async function getJson(path, signal) {
  const response = await fetch(path, { credentials: "same-origin", cache: "no-store", signal });
  if (!response.ok) throw await failure(response);
  return (await response.json()).data;
}

/**
 * Estado do plano exibido: `{ workdir_name, state, error, resolutions, plan, approval, plan_name, plans, plans_error }`.
 * `plans` lista a raiz e cada plano do trabalho com o estado dele (o seletor); `plan_name` diz de qual plano são o `plan` e
 * o `approval`.
 */
/** Última resposta de `getState` com o `ETag` e o caminho dela (que inclui o plano pedido). */
let lastState = { path: null, etag: null, data: null };

export async function getState() {
  // `ETag` (2.18.0): a consulta de cada segundo manda a versão que já tem; 304 reaplica a mesma resposta, sem o JSON
  // inteiro. A lembrança é por caminho, então a troca de plano (outro `?plan=`) nunca reaproveita o estado de outro plano.
  const path = `/api/state${planParam("?")}`;
  const headers = lastState.path === path && lastState.etag ? { "If-None-Match": lastState.etag } : {};
  const response = await fetch(path, { credentials: "same-origin", cache: "no-store", headers });
  if (response.status === 304 && lastState.path === path) return lastState.data;
  if (!response.ok) throw await failure(response);
  const data = (await response.json()).data;
  lastState = { path, etag: response.headers.get("ETag"), data };
  return data;
}

// --- Revisão: vínculo por página, janelas de vídeo e áudio contínuo ---

/** Abre a versão exibida e recebe a grade exata e o vínculo desta página. */
export async function openReview(request, signal) {
  const response = await fetch("/api/review/open", {
    method: "POST", credentials: "same-origin", cache: "no-store", signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(activePlan === null ? request : { ...request, plan: activePlan }),
  });
  if (!response.ok) throw await failure(response);
  return (await response.json()).data;
}

/** Libera somente o vínculo desta página; o servidor preserva os demais vínculos. */
export async function closeReview(lease, { keepalive = false } = {}) {
  const response = await fetch("/api/review/close", {
    method: "POST", credentials: "same-origin", cache: "no-store", keepalive,
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ lease }),
  });
  if (!response.ok) throw await failure(response);
  return (await response.json()).data;
}

/** Renova apenas a página identificada pela lease, inclusive quando o player está pausado. */
export async function heartbeatReview(lease) {
  const response = await fetch("/api/review/heartbeat", {
    method: "POST", credentials: "same-origin", cache: "no-store",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ lease }),
  });
  if (!response.ok) throw await failure(response);
  return (await response.json()).data;
}

/** Libera a antecipação obsoleta sem afetar outra página que a esteja usando. */
export async function cancelReviewAhead(lease, frame) {
  const response = await fetch("/api/review/cancel", {
    method: "POST", credentials: "same-origin", cache: "no-store",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ lease, frame: String(frame) }),
  });
  if (!response.ok) throw await failure(response);
  return (await response.json()).data;
}

/** Lê inteiro não negativo, recusando metadado ausente, truncado ou impreciso. */
function reviewInteger(headers, name) {
  const value = headers.get(name);
  if (!value || !/^\d+$/.test(value) || !Number.isSafeInteger(Number(value))) {
    throw new ApiError("PLAYBACK_FAILED", "Os metadados da revisão são inválidos.", 0);
  }
  return Number(value);
}

/** Preserva a razão recebida do servidor para converter índices sem usar o fps público arredondado. */
function reviewRatio(headers, name) {
  const raw = headers.get(name);
  const match = raw?.match(/^(\d+)(?:\/(\d+))?$/);
  const num = Number(match?.[1]);
  const den = Number(match?.[2] ?? 1);
  if (!match || !Number.isSafeInteger(num) || !Number.isSafeInteger(den) || num <= 0 || den <= 0) {
    throw new ApiError("PLAYBACK_FAILED", "Os metadados da revisão são inválidos.", 0);
  }
  return { num, den };
}

/** Cabeçalhos de uma janela de vídeo: intervalo de quadros exclusivo, razão da grade, codec MSE e origem. */
function reviewWindowHeaders(response) {
  const firstFrame = reviewInteger(response.headers, "X-Editor-First-Frame");
  const endFrame = reviewInteger(response.headers, "X-Editor-End-Frame");
  if (endFrame <= firstFrame) throw new ApiError("PLAYBACK_FAILED", "A janela de vídeo é inválida.", 0);
  return { firstFrame, endFrame, rate: reviewRatio(response.headers, "X-Editor-Rate"),
    codec: response.headers.get("X-Editor-Codec"), cache: response.headers.get("X-Editor-Cache") };
}

/** Retorna apenas uma janela completa e validada, com seu intervalo de quadros exclusivo (antecipação). */
export async function getReviewVideo(lease, frame, signal, priority = "foreground") {
  const query = new URLSearchParams({ lease, frame: String(frame), priority });
  const response = await fetch(`/api/review/video?${query}`, {
    credentials: "same-origin", cache: "no-store", signal,
  });
  if (!response.ok) throw await failure(response);
  return { ...reviewWindowHeaders(response), bytes: await response.arrayBuffer() };
}

/**
 * Abre a janela do cursor e devolve os metadados com o corpo ainda em streaming (`body`): o servidor entrega o
 * primeiro fragmento enquanto o FFmpeg codifica (`Transfer-Encoding: chunked`) e só encerra o corpo normalmente
 * depois de validar e publicar a janela. Quem lê `body` só dá a janela por completa quando `read()` devolve `done`
 * sem erro: resposta interrompida (falha de validação ou do FFmpeg depois do primeiro fragmento) rejeita a leitura.
 */
export async function openReviewVideo(lease, frame, signal, priority = "foreground") {
  const query = new URLSearchParams({ lease, frame: String(frame), priority });
  const response = await fetch(`/api/review/video?${query}`, {
    credentials: "same-origin", cache: "no-store", signal,
  });
  if (!response.ok) throw await failure(response);
  if (!response.body) throw new ApiError("PLAYBACK_FAILED", "O vídeo da revisão está indisponível.", 0);
  return { ...reviewWindowHeaders(response), body: response.body };
}

/**
 * Mantém o corpo em streaming; 204 indica que não há trilha audível a partir do cursor.
 *
 * `firstFrame` é o quadro pedido. `originFrame` só vem quando o servidor entrega o áudio persistido do disco (P21): é o quadro
 * em que a linha do tempo do arquivo começa (0, a origem do episódio), e o deslocamento do SourceBuffer parte dele. Sem o
 * cabeçalho (`null`) o áudio é o fluxo do FFmpeg a partir do cursor, e a origem é o próprio `firstFrame`.
 */
export async function getReviewAudio(lease, t, signal) {
  const query = new URLSearchParams({ lease, t: String(t) });
  const response = await fetch(`/api/review/audio?${query}`, {
    credentials: "same-origin", cache: "no-store", signal,
  });
  if (response.status === 204) return null;
  if (!response.ok) throw await failure(response);
  if (!response.body) throw new ApiError("PLAYBACK_FAILED", "O áudio da revisão está indisponível.", 0);
  return { firstFrame: reviewInteger(response.headers, "X-Editor-First-Frame"),
    originFrame: response.headers.has("X-Editor-Audio-Origin-Frame")
      ? reviewInteger(response.headers, "X-Editor-Audio-Origin-Frame") : null,
    rate: reviewRatio(response.headers, "X-Editor-Rate"),
    primingSamples: reviewInteger(response.headers, "X-Editor-Priming-Samples"),
    primingTimeBase: reviewRatio(response.headers, "X-Editor-Priming-Time-Base"),
    codec: response.headers.get("X-Editor-Codec"), body: response.body };
}

/**
 * Regiões do episódio já prontas no servidor e situação da pré-carga (phase 9, passo 5), e o quadro `frame` do cursor,
 * que o servidor usa para ordenar a fila em volta dele. Devolve `{ resolution, total, ready, ranges, preparing, measuring }`,
 * com `ranges` em quadros da grade da abertura (`[primeiro, fim)`) e `measuring` verdadeiro enquanto o servidor mede o ganho
 * de normalização do áudio (phase 15). Durante a medição, `gain_provisional` diz que o áudio já sai com a estimativa (UI-04)
 * e `audio_gain_db` é o ganho que o áudio servido leva; antes da estimativa ele sai mudo. Resposta fora do formato é recusada.
 */
export async function getReviewStatus(lease, frame, signal) {
  const query = new URLSearchParams({ lease, frame: String(frame) });
  const response = await fetch(`/api/review/status?${query}`, {
    credentials: "same-origin", cache: "no-store", signal,
  });
  if (!response.ok) throw await failure(response);
  const data = (await response.json()).data;
  const valid = Number.isSafeInteger(data?.total) && Number.isSafeInteger(data?.ready) && typeof data?.preparing === "boolean"
    && typeof data?.measuring === "boolean" && Array.isArray(data?.ranges)
    // `measuring_progress` (S4, 2.22.0) é opcional: de 0 a 1 enquanto mede, nulo fora disso.
    && (data.measuring_progress == null || (typeof data.measuring_progress === "number" && data.measuring_progress >= 0
      && data.measuring_progress <= 1))
    // `gain_provisional` e `audio_gain_db` (UI-04, 2.23.0) são opcionais: booleano e número finito de -30 a +30 dB ou nulo.
    && (data.gain_provisional == null || typeof data.gain_provisional === "boolean")
    && (data.audio_gain_db == null || (Number.isFinite(data.audio_gain_db) && Math.abs(data.audio_gain_db) <= 30))
    && data.ranges.every((range) => Array.isArray(range) && range.length === 2 && Number.isSafeInteger(range[0])
      && Number.isSafeInteger(range[1]) && range[0] >= 0 && range[0] < range[1]);
  if (!valid) throw new ApiError("PLAYBACK_FAILED", "Os metadados da revisão são inválidos.", 0);
  return data;
}

/** Trecho da montagem `[start, end]`: segmentos, camadas, legendas e o texto "Copiar para IA"; com `audio_tracks` no plano vem também `tracks`. */
export function getSelection(start, end, signal) {
  return getJson(`/api/selection?start=${selectionParam(start)}&end=${selectionParam(end)}${planParam("&")}`, signal);
}

/** URL do stream MP4 da montagem a partir de `t` (colado na grade pelo servidor) na resolução `res`. */
export function streamUrl(t, res, fps) {
  return `/api/stream?t=${frameRequestTime(t, fps)}&res=${encodeURIComponent(res)}${planParam("&")}`;
}

/** JPEG do quadro composto de `t` na resolução `res`, como Blob. */
export async function getFrame(t, res, fps, signal) {
  const response = await fetch(`/api/frame?t=${frameRequestTime(t, fps)}&res=${encodeURIComponent(res)}${planParam("&")}`, {
    credentials: "same-origin",
    cache: "no-store",
    signal,
  });
  if (!response.ok) throw await failure(response);
  return response.blob();
}

/**
 * Aprova a versão que o operador viu: devolve o hash do plano e a impressão das fontes do carregamento, e o
 * servidor recusa com `APPROVAL_PLAN_CHANGED` se qualquer um deles já não for o do disco. A origem própria que a
 * rota exige é a que o navegador envia sozinho em todo POST do mesmo site. Devolve `{ approved_at, plan_sha256 }`.
 *
 * `plan` é o plano da versão que o operador viu (o popup o guarda ao abrir, junto do hash): a aprovação vai ao
 * `approval.json` dele e a raiz (`null`) é a 2.3.0, sem o campo.
 */
export async function approve(planSha256, sourcesFingerprint, plan = activePlan) {
  const response = await fetch("/api/approve", {
    method: "POST",
    credentials: "same-origin",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ plan_sha256: planSha256, sources_fingerprint: sourcesFingerprint, ...(plan === null ? {} : { plan }) }),
  });
  if (!response.ok) throw await failure(response);
  return (await response.json()).data;
}

/**
 * Texto "Copiar pedidos para IA" da lista de pedidos (P6): `{ text, count }`. `planSha256` é a versão que a página exibe; se
 * o plano mudou, o servidor responde `PLAN_CHANGED` e a lista deixa de valer. Só lê: nada é gravado.
 */
export async function requestsText(planSha256, requests, plan = activePlan) {
  const response = await fetch("/api/requests/text", {
    method: "POST",
    credentials: "same-origin",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ plan_sha256: planSha256, requests, ...(plan === null ? {} : { plan }) }),
  });
  if (!response.ok) throw await failure(response);
  return (await response.json()).data;
}

/**
 * Grava o texto da legenda `index` (base 1) no plano da página (P7): `{ plan_sha256, index, occurrences }` da versão gravada.
 * `planSha256` é a versão exibida; se o plano mudou no meio, o servidor responde `PLAN_CHANGED` e não grava nada.
 */
export async function captionText(planSha256, index, text, plan = activePlan) {
  const response = await fetch("/api/captions/text", {
    method: "POST",
    credentials: "same-origin",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ plan_sha256: planSha256, index, text, ...(plan === null ? {} : { plan }) }),
  });
  if (!response.ok) throw await failure(response);
  return (await response.json()).data;
}

// --- Modo Fonte: o mesmo conjunto de chamadas, sobre uma fonte inteira (`source_id` do plano) ---

/** Trecho `[start, end]` da fonte: situação (usado, descartado, parcial), partes usadas e o texto "Copiar para IA". */
export function getSourceSelection(sourceId, start, end, signal) {
  const id = encodeURIComponent(sourceId);
  return getJson(
    `/api/source/selection?source_id=${id}&start=${selectionParam(start)}&end=${selectionParam(end)}${planParam("&")}`, signal);
}

/** URL do stream MP4 da fonte inteira a partir de `t` (colado na grade da fonte pelo servidor) na resolução `res`. */
export function sourceStreamUrl(sourceId, t, res, fps) {
  const id = encodeURIComponent(sourceId);
  return `/api/source/stream?source_id=${id}&t=${frameRequestTime(t, fps)}&res=${encodeURIComponent(res)}${planParam("&")}`;
}

/** JPEG do quadro da fonte de vídeo em `t` na resolução `res`, como Blob. */
export async function getSourceFrame(sourceId, t, res, fps, signal) {
  const id = encodeURIComponent(sourceId);
  const response = await fetch(
    `/api/source/frame?source_id=${id}&t=${frameRequestTime(t, fps)}&res=${encodeURIComponent(res)}${planParam("&")}`,
    { credentials: "same-origin", cache: "no-store", signal },
  );
  if (!response.ok) throw await failure(response);
  return response.blob();
}

/**
 * Tira de quadros da fonte de vídeo inteira (P2, S2): `{ blob, tiles, tileWidth, tileHeight }`, um JPEG em mosaico de uma
 * linha com `tiles` quadros espalhados pela duração.
 */
export async function getSourceStrip(sourceId, signal) {
  const response = await fetch(`/api/source/strip?source_id=${encodeURIComponent(sourceId)}${planParam("&")}`,
    { credentials: "same-origin", cache: "no-store", signal });
  if (!response.ok) throw await failure(response);
  const header = (name) => Number(response.headers.get(name));
  return { blob: await response.blob(), tiles: header("X-Editor-Tiles"), tileWidth: header("X-Editor-Tile-Width"),
    tileHeight: header("X-Editor-Tile-Height") };
}

/** Picos do áudio da fonte inteira (P2): `{ buckets, peaks, has_audio }`, cada pico de 0 a 255. */
export function getSourcePeaks(sourceId, signal) {
  return getJson(`/api/source/peaks?source_id=${encodeURIComponent(sourceId)}${planParam("&")}`, signal);
}
