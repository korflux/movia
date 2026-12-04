// Player e transporte (F3, parte de F4 e F6): stream ao vivo, quadro de scrub e controles.
//
// Na Montagem, `review.js` serve janelas compostas e áudio contínuo ao mesmo `<video>` via MSE.
// No modo Fonte, o stream e o JPEG de scrub existentes continuam no mesmo elemento e overlay.
//
// Os dois contextos (Montagem e Fonte, ver `store.js`) usam este mesmo player: no modo Fonte as URLs são as de
// `/api/source/stream` e `/api/source/frame` da fonte aberta, e o tempo, a taxa e a duração são os dela (a fonte
// só de áudio toca sem imagem e não tem quadro de scrub). Trocar de modo ou de fonte (`context`) para o stream.
//
// Na Fonte, o tempo do vídeo é relativo ao início do stream e a pausa é limitada pelo prazo legado.
// Na Montagem, o relógio MSE é o da timeline, a pausa preserva o áudio e o backend define a grade exata.
//
// Velocidade (Phase 9): 1x, 1,5x ou 2x só na Montagem (a Fonte usa sempre 1x). É propriedade do elemento `<video>`,
// então trocá-la não toca o servidor, o plano nem a mídia carregada. O carregamento do elemento (`load()` e a troca
// de `src`, que o `review.js` faz sozinho ao reabrir dentro de `seek`, no `pageshow` e na abertura) repõe
// `playbackRate` com o valor de `defaultPlaybackRate`; por isso `applySpeed` mantém os dois iguais e nenhuma
// reabertura precisa passar por aqui para preservar a velocidade.
//
import * as api from "./api.js";
import { createReviewPlayer, failureMessage, failureTag } from "./review.js";
import { toast } from "./status.js";
import {
  activeSource,
  cutPoints,
  duration,
  emit,
  fps,
  hasContext,
  on,
  PLAYBACK_SPEEDS,
  readPref,
  sourceList,
  state,
  writePref,
} from "./store.js";
import {
  frameIndex,
  frameRequestTime,
  lastFrameIndex,
  snap,
  snapBoundary,
  timecode,
} from "./timecode.js";

const RESUME_MAX_PAUSE_MS = 20_000; // abaixo do corte de 30 s do servidor (STREAM_STALL_TIMEOUT_S)
const MAX_AUTO_RETRIES = 2;
const REVEAL_FALLBACK_MS = 250; // com a página oculta não há quadros apresentados: `playing` basta depois deste prazo

const dom = {
  player: document.getElementById("player"),
  video: document.getElementById("video"),
  scrub: document.getElementById("scrub"),
  proxyBadge: document.getElementById("proxy-badge"),
  aspect: document.getElementById("player-aspect"),
  audioLabel: document.getElementById("player-audio-label"),
  audioName: document.getElementById("player-audio-name"),
  spinner: document.getElementById("spinner"),
  reviewStatus: document.getElementById("review-status"),
  loudnessNotice: document.getElementById("loudness-notice"),
  loudnessText: document.getElementById("loudness-text"),
  loudnessIcon: document.getElementById("loudness-icon"),
  loudnessProgress: document.getElementById("loudness-progress"),
  loudnessPercent: document.getElementById("loudness-percent"),
  loudnessBar: document.getElementById("loudness-bar"),
  colorNotice: document.getElementById("color-notice"),
  error: document.getElementById("player-error"),
  errorText: document.getElementById("player-error-text"),
  retry: document.getElementById("player-retry"),
  empty: document.getElementById("player-empty"),
  timecode: document.getElementById("timecode"),
  tcCurrent: document.getElementById("tc-current"),
  tcTotal: document.getElementById("tc-total"),
  btnPlay: document.getElementById("btn-play"),
  playIcon: document.getElementById("play-icon"),
  btnFramePrev: document.getElementById("btn-frame-prev"),
  btnFrameNext: document.getElementById("btn-frame-next"),
  btnCutPrev: document.getElementById("btn-cut-prev"),
  btnCutNext: document.getElementById("btn-cut-next"),
  btnPlaySelection: document.getElementById("btn-play-selection"),
  btnVolume: document.getElementById("btn-volume"),
  volumeIcon: document.getElementById("volume-icon"),
  volume: document.getElementById("volume"),
  speedGroup: document.getElementById("speed-group"),
};
const video = dom.video;
const speedInputs = dom.speedGroup.querySelectorAll('input[name="speed"]');
const speedGroupTitle = dom.speedGroup.title; // dica da Montagem; o modo Fonte a troca pelo aviso e a devolve

// --- Estado interno do stream e do quadro de scrub ---

let streamStart = null; // instante da montagem do primeiro quadro do stream carregado (null: sem stream aproveitável)
let generation = 0; // eventos e promessas de um stream antigo são ignorados quando este número muda
let streamLoading = false; // aguardando o primeiro quadro do stream
let buffering = false; // o vídeo parou por falta de dados com o stream já rodando
let pausedAt = 0;
let pausedFrame = null; // quadro em que a última pausa parou o `<video>` (só dele se retoma sem novo stream)
let stopAt = null; // fim da "Reproduzir seleção" (null: toca até o fim da montagem)
let retries = 0;
let raf = 0;

let frameBusy = false;
let framePending = null; // último instante pedido enquanto um quadro está em voo
let frameAbort = null;
let frameUrl = null;
let errorKind = null; // "playback", "frame" ou "source" (fonte indisponível no disco)
let reviewStarted = false;
let reviewOpening = null;
let reviewClosing = Promise.resolve();
let reviewRequest = 0;
let reviewBlocked = false;
let reviewRecoveryKey = null;

// O controlador tem o relógio absoluto da montagem; seus callbacks só atualizam a tela
// enquanto o contexto ainda é Montagem. Fonte continua usando o stream legado abaixo.
const review = createReviewPlayer({
  video,
  onStatus({ kind, message }) {
    if (state.mode !== "assembly") return;
    if (kind === "preparing") {
      streamLoading = true;
      dom.reviewStatus.hidden = false;
      dom.reviewStatus.textContent = message;
    } else if (kind === "version-change") {
      // Preserva play e cursor enquanto o estado validado da versão nova chega pelo poll.
      dom.reviewStatus.hidden = false;
      dom.reviewStatus.textContent = message;
    } else if (kind === "ready") {
      streamLoading = false;
      buffering = false;
      dom.scrub.hidden = true;
      showReadyRegions("Reprodução pronta");
    } else if (kind === "error") {
      streamLoading = false;
      buffering = false;
      const wasPlaying = state.playing;
      state.playing = false;
      video.pause();
      showError("playback", message || "Não foi possível preparar a reprodução.");
      if (wasPlaying) emit("play");
    }
    refreshSpinner();
  },
  onRanges(ranges) {
    state.reviewRanges = ranges;
    if (state.mode === "assembly" && !streamLoading && ranges.length) {
      showReadyRegions();
    }
    emit("review");
  },
  onFrame(time) {
    if (state.mode === "assembly") setCursor(time);
  },
  // Pré-carga do episódio (phase 9, passo 5): as regiões que o servidor já deixou prontas, para a régua da timeline.
  onPreload(ranges) {
    state.preloadRanges = ranges;
    emit("review");
  },
  // Phase 15 e UI-04 (2.23.0): enquanto o servidor mede a sonoridade (ganho da full) o áudio sai mudo até a estimativa e
  // depois com ela (`provisional`); o aviso fica visível até a medição terminar e diz em qual dos dois estados o áudio está.
  // Só vale na Montagem, como os demais avisos da revisão.
  onMeasuring(measuring, progress = null, provisional = false) {
    dom.loudnessNotice.hidden = !(measuring && state.mode === "assembly");
    dom.loudnessText.textContent = provisional
      ? "Confirmando sonoridade. O áudio toca com o ganho estimado."
      : "Medindo sonoridade. O áudio fica mudo até a estimativa.";
    dom.loudnessIcon.setAttribute("href", provisional ? "#i-volume" : "#i-volume-off");
    // S4: o percentual e a barra de andamento, quando o servidor já informa (antes da primeira passada, só o aviso).
    const percent = measuring && typeof progress === "number" ? Math.round(progress * 100) : null;
    dom.loudnessProgress.hidden = percent === null;
    dom.loudnessPercent.textContent = percent === null ? "" : `${percent}%`;
    dom.loudnessBar.style.width = `${percent ?? 0}%`;
  },
});

// --- Indicadores: carregamento, erro, selo de proxy, mensagem de estado vazio ---

function refreshSpinner() {
  dom.spinner.hidden = !(streamLoading || buffering || frameBusy);
}

/** Mantém uma única mensagem para as regiões disponíveis, mesmo após erro de outro trecho. */
function showReadyRegions(emptyMessage = "") {
  const ready = state.reviewRanges.length;
  dom.reviewStatus.hidden = ready === 0 && !emptyMessage;
  dom.reviewStatus.textContent = ready ? `Trechos preparados: ${ready}` : emptyMessage;
}

function showError(kind, message) {
  errorKind = kind;
  dom.errorText.textContent = message;
  dom.error.hidden = false;
  // O estado de erro encerra o preparo; regiões já prontas continuam informativas.
  if (state.mode === "assembly") showReadyRegions();
}

function clearError() {
  errorKind = null;
  dom.error.hidden = true;
}

/** Fonte aberta que sumiu do disco: o erro público do servidor (`SOURCE_INVALID`), em vez de um pedido que falharia. */
function sourceProblem() {
  const source = activeSource();
  return source !== null && source.available === false ? source.error : null;
}

function showSourceProblem(problem) {
  showError("source", `Fonte indisponível. ${problem.message} (${problem.code})`);
}

/** O contexto tem imagem: a montagem sempre, e no modo Fonte só a fonte de vídeo (a de áudio toca sem imagem). */
function hasImage() {
  return state.mode === "source" ? activeSource()?.kind === "video" : state.plan !== null;
}

/** Selo "Proxy": aparece nas frações quando a fonte lida (a aberta, no modo Fonte) tem proxy válido (a full nunca lê proxy). */
function renderProxyBadge() {
  const sources = state.mode === "source" ? [activeSource()].filter(Boolean) : (state.plan?.sources ?? []);
  dom.proxyBadge.hidden = !(state.res !== "full" && sources.some((source) => source.kind === "video" && source.proxy));
}

/**
 * Canto superior esquerdo do player: na Montagem, a proporção e o tamanho da full ("16:9 · 1920×1080", da visão validada
 * pelo servidor); no modo Fonte, o nome da fonte aberta (a visão não traz as dimensões de cada fonte).
 */
function renderAspect() {
  let text = "";
  if (state.mode === "assembly") {
    const profile = state.plan?.profile;
    if (profile) text = `${profile.aspect_ratio} · ${profile.full_width}×${profile.full_height}`;
  } else {
    text = activeSource()?.id ?? "";
  }
  dom.aspect.hidden = text === "";
  dom.aspect.textContent = text;
}

/**
 * O aviso de cor aproximada aparece na Montagem, numa fração (1/2, 1/3, 1/4), quando o plano usa LUT (`uses_lut`, calculado
 * pelo servidor): a fração aplica a LUT sobre a cópia leve e a imagem é só aproximada, e o Full é a cor exata. A decisão "tem
 * LUT" é do servidor; só "fração diferente de full" é estado do player. Exportada para o teste.
 */
export function colorNoticeVisible(plan, mode, res) {
  return mode === "assembly" && Boolean(plan?.uses_lut) && res !== "full";
}

function renderColorNotice() {
  dom.colorNotice.hidden = !colorNoticeVisible(state.plan, state.mode, state.res);
}

const EMPTY_MESSAGES = {
  loading: "Carregando o plano…",
  missing: "Nenhum plano neste trabalho. Peça à IA para montar o plano.",
  invalid: "Nenhum plano válido para exibir. Peça à IA para corrigir o plano.",
};

/** Mensagem central quando não há o que mostrar: sem plano, ou no modo Fonte sem fonte escolhida. */
function emptyMessage() {
  if (!state.plan) return state.connectionLost ? EMPTY_MESSAGES.invalid : EMPTY_MESSAGES[state.status];
  if (state.mode === "source" && activeSource() === null) {
    return sourceList().length > 0
      ? "Escolha uma fonte para ver o vídeo inteiro."
      : "Este plano não tem fontes de vídeo nem de áudio.";
  }
  return null;
}

/** Selo de proxy, mensagem central e rótulo da fonte só de áudio; somem sozinhos quando o contexto muda. */
function renderContext() {
  renderProxyBadge();
  renderAspect();
  renderColorNotice();
  const message = emptyMessage();
  dom.empty.hidden = message == null;
  dom.empty.textContent = message ?? "";
  const audio = activeSource();
  dom.audioLabel.hidden = audio === null || audio.kind !== "audio";
  dom.audioName.textContent = audio?.id ?? "";
  dom.scrub.alt = state.mode === "source" ? "Quadro da fonte na posição do cursor" : "Quadro composto na posição do cursor";
}

// --- Transporte: timecode, ícones e disponibilidade dos botões ---

/** Botão que continua focável quando indisponível (`aria-disabled`), para o foco não se perder ao chegar ao limite. */
function setAvailable(button, available) {
  button.setAttribute("aria-disabled", String(!available));
}

function renderTransport() {
  const context = hasContext();
  const rate = fps();
  dom.timecode.setAttribute("aria-label", state.mode === "source" ? "Posição na fonte" : "Posição na montagem");
  dom.tcCurrent.textContent = timecode(state.cursor, rate);
  dom.tcTotal.textContent = timecode(duration(), rate);
  dom.playIcon.setAttribute("href", state.playing ? "#i-pause" : "#i-play");
  const label = state.playing ? "Pausar (Espaço)" : "Reproduzir (Espaço)";
  dom.btnPlay.setAttribute("aria-label", label);
  dom.btnPlay.title = label;
  const frame = frameIndex(state.cursor, rate);
  const starts = cutPoints();
  const tolerance = 0.5 / rate;
  setAvailable(dom.btnPlay, context);
  setAvailable(dom.btnFramePrev, context && frame > 0);
  setAvailable(dom.btnFrameNext, context && frame < lastFrameIndex(duration(), rate));
  setAvailable(dom.btnCutPrev, starts.some((start) => start < state.cursor - tolerance));
  setAvailable(dom.btnCutNext, starts.some((start) => start > state.cursor + tolerance));
  dom.btnPlaySelection.hidden = state.selection === null;
}

function setCursor(seconds) {
  if (seconds !== state.cursor) {
    state.cursor = seconds;
    emit("cursor");
  }
}

// --- Quadro de scrub (overlay) ---

/**
 * Mostra o quadro de `t` (o composto da montagem ou o da fonte aberta): um pedido em voo, o último pendente vence
 * (F4, passo 2). A fonte só de áudio não tem quadro, e a fonte indisponível mostra o erro público dela.
 */
export function showFrame(t) {
  if (!hasContext()) return;
  if (state.mode === "assembly") {
    void showReviewFrame(t, false);
    return;
  }
  const problem = sourceProblem();
  if (problem !== null) {
    showSourceProblem(problem);
    return;
  }
  clearError();
  if (!hasImage()) {
    dom.scrub.hidden = true;
    return;
  }
  framePending = t;
  if (!frameBusy) void pumpFrames();
}

async function pumpFrames() {
  frameBusy = true;
  refreshSpinner();
  while (framePending !== null) {
    const t = framePending;
    framePending = null;
    const controller = new AbortController();
    frameAbort = controller;
    try {
      const blob =
        state.mode === "source"
          ? await api.getSourceFrame(state.sourceId, t, state.res, fps(), controller.signal)
          : await api.getFrame(t, state.res, fps(), controller.signal);
      if (!controller.signal.aborted) applyFrame(blob);
    } catch (error) {
      if (!controller.signal.aborted && framePending === null) {
        showError("frame", error.code === "FRAME_FAILED" ? error.message : "Não foi possível extrair este quadro.");
      }
    }
  }
  frameAbort = null;
  frameBusy = false;
  refreshSpinner();
}

function applyFrame(blob) {
  const previous = frameUrl;
  frameUrl = URL.createObjectURL(blob);
  dom.scrub.src = frameUrl;
  dom.scrub.hidden = false;
  if (previous) URL.revokeObjectURL(previous);
}

/** Cancela o quadro em voo e o pendente (o plano ou a resolução mudou, ou um stream vai cobrir a imagem). */
function cancelFrames() {
  framePending = null;
  frameAbort?.abort();
}

/** Abre uma revisão por página ou busca nela; somente o pedido mais recente é exibido. */
async function showReviewFrame(t, playAfter) {
  if (state.status !== "ready" || state.connectionLost || !state.plan) return;
  const mine = ++reviewRequest;
  // O centro do último quadro pode ultrapassar uma duração que termina no meio dele.
  const requested = Math.min(Number(frameRequestTime(t, fps())), duration());
  clearError();
  streamStart = 0;
  streamLoading = true;
  refreshSpinner();
  // Etapa em curso, para a etiqueta da falha dizer onde ela aconteceu.
  let step = "abertura";
  try {
    if (!reviewStarted) {
      await reviewClosing;
      if (mine !== reviewRequest || state.mode !== "assembly") return;
      if (!reviewOpening) {
        const plan = state.plan;
        const opening = review.open({ plan_sha256: plan.plan_sha256,
          sources_fingerprint: plan.sources_fingerprint, res: state.res }, requested);
        reviewOpening = opening;
        opening.then(() => { if (reviewOpening === opening) reviewOpening = null; },
          () => { if (reviewOpening === opening) reviewOpening = null; });
      }
      const opened = await reviewOpening;
      if (mine !== reviewRequest || state.mode !== "assembly") return;
      reviewStarted = true;
      applySpeed(); // a abertura trocou `video.src`; o padrão já valia, a reaplicação só confirma a velocidade
      const frame = Math.floor(requested * opened.rate.num / opened.rate.den + 1e-9);
      step = "busca";
      if (frame !== opened.firstFrame) await review.seek(requested);
    } else {
      step = "busca";
      await review.seek(requested);
    }
    if (mine !== reviewRequest || state.mode !== "assembly") return;
    if (!review.waitingForVersion()) reviewRecoveryKey = null;
    step = "reprodução";
    if (playAfter && state.playing) await review.play();
  } catch (error) {
    if (mine === reviewRequest && error?.name !== "AbortError") {
      streamLoading = false;
      if (review.waitForVersion(error)) { refreshSpinner(); return; }
      const wasPlaying = state.playing;
      state.playing = false;
      // Uma reabertura interna que falhou deixa a revisão sem sessão: descartá-la faz o "Tentar de novo" abrir uma nova
      // em vez de buscar numa que não existe mais. Com a sessão viva (erro de uma busca), ela e as regiões prontas ficam.
      if (!review.hasSession()) abandonStream();
      streamStart = null;
      // Erro da API já traz a mensagem segura do servidor; o do navegador ganha a etapa e a etiqueta (`failureTag`).
      showError("playback", error instanceof api.ApiError ? error.message
        : failureMessage("Não foi possível preparar a reprodução.", step, error));
      if (wasPlaying) emit("play");
      refreshSpinner();
    }
  }
}

// --- Stream: iniciar, retomar, pausar e abandonar ---

/** Tempo da montagem do quadro que o `<video>` mostra agora. */
function mediaTime() {
  return streamStart + video.currentTime;
}

/** Descarta o stream carregado (o plano ou a resolução mudou, ou ele falhou): o próximo play reinicia em T. */
function abandonStream() {
  generation += 1;
  reviewRequest += 1;
  if (reviewStarted || reviewOpening) reviewClosing = review.dispose().catch(() => {});
  reviewStarted = false;
  reviewOpening = null;
  streamStart = null;
  streamLoading = false;
  buffering = false;
  cancelAnimationFrame(raf);
  raf = 0;
  video.pause();
  video.removeAttribute("src");
  video.load();
  dom.reviewStatus.hidden = true;
  dom.loudnessNotice.hidden = true;
  renderColorNotice();
  refreshSpinner();
}

/** URL do stream do contexto atual: a montagem ou a fonte inteira aberta no modo Fonte. */
function currentStreamUrl(t) {
  return state.mode === "source"
    ? api.sourceStreamUrl(state.sourceId, t, state.res, fps())
    : api.streamUrl(t, state.res, fps());
}

/** Pede ao servidor o stream a partir de `t` e toca; o cursor fica em `t` até o primeiro quadro chegar. */
function startStream(t) {
  if (state.mode === "assembly") {
    clearError();
    cancelFrames();
    if (reviewStarted) review.pause();
    setCursor(reviewStarted ? review.snap(t) : snap(t, fps(), duration()));
    state.playing = true;
    emit("play");
    void showReviewFrame(t, true);
    scheduleTick();
    return;
  }
  const mine = ++generation;
  clearError();
  cancelFrames();
  streamStart = snap(t, fps(), duration());
  streamLoading = true;
  buffering = false;
  setCursor(streamStart);
  state.playing = true;
  emit("play");
  refreshSpinner();
  video.src = currentStreamUrl(streamStart);
  video.play().catch((error) => {
    // AbortError acontece quando um stream novo troca o `src`: o evento é de um stream antigo.
    if (mine === generation && error?.name !== "AbortError") failPlayback(`reprodução: ${failureTag(error)}`);
  });
  // O primeiro quadro apresentado encerra o carregamento e tira o overlay; `playing` cobre a página oculta,
  // onde o navegador não apresenta quadros.
  let revealed = false;
  const reveal = () => {
    if (mine !== generation || revealed) return;
    revealed = true;
    streamLoading = false;
    dom.scrub.hidden = true;
    refreshSpinner();
  };
  if ("requestVideoFrameCallback" in video) video.requestVideoFrameCallback(reveal);
  video.addEventListener("playing", () => setTimeout(reveal, REVEAL_FALLBACK_MS), { once: true });
  scheduleTick();
}

/** Retoma sem novo stream só no quadro em que pausou, com o stream ainda vivo (menos de 20 s parado). */
function canResume(t) {
  return (
    streamStart !== null &&
    !streamLoading &&
    !video.error &&
    pausedFrame === frameIndex(t, fps()) &&
    performance.now() - pausedAt < RESUME_MAX_PAUSE_MS
  );
}

function resume() {
  clearError();
  state.playing = true;
  emit("play");
  dom.scrub.hidden = true;
  video.play().catch((error) => {
    if (error?.name !== "AbortError") failPlayback(`reprodução: ${failureTag(error)}`);
  });
  scheduleTick();
}

/**
 * Para a reprodução por falha: mantém o cursor e mostra o erro inline com "Tentar de novo". `detail` diz a etapa e a
 * etiqueta (`failureTag`: o nome do erro do `play()` ou o código do `MediaError` do `<video>`), nunca a mensagem.
 */
function failPlayback(detail = null) {
  const wasPlaying = state.playing;
  state.playing = false;
  stopAt = null;
  abandonStream();
  showError("playback", detail ? `Não foi possível reproduzir este trecho. (${detail})` : "Não foi possível reproduzir este trecho.");
  if (wasPlaying) emit("play");
}

/** Laço leve de quadros (rAF): lê o tempo do vídeo e move o cursor; também aplica o fim da "Reproduzir seleção". */
function scheduleTick() {
  if (raf === 0) raf = requestAnimationFrame(tick);
}

function tick() {
  raf = 0;
  if (!state.playing || streamStart === null) return;
  if (!streamLoading) {
    const t = mediaTime();
    setCursor(state.mode === "assembly" ? review.snap(t) : snap(t, fps(), duration()));
    if (stopAt !== null && t >= stopAt - 0.5 / fps()) {
      finishSelectionPlayback();
      return;
    }
  }
  scheduleTick();
}

function finishSelectionPlayback() {
  const end = stopAt;
  pause();
  pausedFrame = null; // o vídeo parou perto do fim, mas o cursor fica nele: o próximo play reinicia o stream ali
  goTo(snap(end, fps(), duration()));
}

// --- API pública do player (transporte, scrub, resolução, recarga) ---

/** Início ou retomada da reprodução no cursor (no início se o cursor está no último quadro). */
export function play() {
  if (!hasContext() || state.playing) return;
  const problem = sourceProblem();
  if (problem !== null) {
    showSourceProblem(problem);
    return;
  }
  retries = 0;
  stopAt = null;
  clearError();
  const rate = fps();
  const at = frameIndex(state.cursor, rate) >= lastFrameIndex(duration(), rate) ? 0 : state.cursor;
  if (state.mode === "assembly") {
    if (reviewStarted && Math.abs(video.currentTime - at) < 0.5 / rate) {
      state.playing = true;
      emit("play");
      review.play().catch((error) => failPlayback(`reprodução: ${failureTag(error)}`));
      scheduleTick();
    } else startStream(at);
    return;
  }
  if (canResume(at)) resume();
  else startStream(at);
}

/** Pausa e fixa o cursor no quadro que estava na tela. */
export function pause() {
  if (!state.playing) return;
  if (state.mode === "assembly") {
    review.pause();
    if (!streamLoading && streamStart !== null) setCursor(review.snap(video.currentTime));
    state.playing = false;
    stopAt = null;
    buffering = false;
    refreshSpinner();
    emit("play");
    return;
  }
  const hadFirstFrame = streamStart !== null && !streamLoading;
  video.pause();
  if (hadFirstFrame) setCursor(snap(mediaTime(), fps(), duration()));
  state.playing = false;
  stopAt = null;
  pausedAt = performance.now();
  pausedFrame = hadFirstFrame ? frameIndex(state.cursor, fps()) : null;
  buffering = false;
  if (!hadFirstFrame) {
    // Pausou antes do primeiro quadro: o stream não serve para retomar.
    abandonStream();
    showFrame(state.cursor);
  }
  refreshSpinner();
  emit("play");
}

export function togglePlay() {
  if (state.playing) pause();
  else play();
}

/** Move o cursor para `t` sem tocar: quadro composto do instante (scrub). Pausa se estava tocando. */
export function scrubTo(t) {
  if (!hasContext()) return;
  if (state.playing) pause();
  stopAt = null;
  setCursor(snap(t, fps(), duration()));
  showFrame(state.cursor);
}

/** Move o cursor para `t` (já na grade) e mostra o quadro composto desse instante. */
function goTo(t) {
  setCursor(t);
  showFrame(t);
}

/** Quadro a quadro: pausa e mostra o quadro composto do quadro vizinho. */
export function stepFrame(direction) {
  if (!hasContext()) return;
  pause();
  const rate = fps();
  const frame = Math.min(lastFrameIndex(duration(), rate), Math.max(0, frameIndex(state.cursor, rate) + direction));
  goTo(frame / rate);
}

/** Salto de corte: início do segmento anterior ou seguinte; reinicia o stream ali se estava tocando. */
export function jumpCut(direction) {
  if (!hasContext()) return;
  const rate = fps();
  const tolerance = 0.5 / rate;
  const starts = cutPoints();
  const target =
    direction < 0
      ? [...starts].reverse().find((start) => start < state.cursor - tolerance)
      : starts.find((start) => start > state.cursor + tolerance);
  if (target === undefined) return;
  const snapped = snapBoundary(target, rate, duration());
  if (state.playing) {
    startStream(snapped);
  } else {
    stopAt = null;
    goTo(snapped);
  }
}

/** "Reproduzir seleção": toca do início ao fim do trecho selecionado e para. */
export function playSelection() {
  const selection = state.selection;
  if (!selection || !hasContext()) return;
  if (state.playing) pause();
  retries = 0;
  stopAt = selection.end;
  startStream(snap(selection.start, fps(), duration()));
}

/** Troca de resolução: reinicia no tempo atual na nova resolução, mantendo play ou pausa. */
export function setResolution(res) {
  if (res === state.res || !state.resolutions.includes(res)) return;
  state.res = res;
  writePref("res", res);
  emit("res");
  restartAfterChange();
}

/**
 * A página vai exibir outro plano (phase 12, A12): pausa onde está (o cursor fica no quadro que aparecia), descarta o
 * stream, o vínculo de revisão e a imagem do plano anterior e limpa o erro dele. Nunca retoma: quando o plano novo
 * chega, `reloadForPlan` só mostra o quadro do cursor (já limitado à nova duração), e tocar de novo é um gesto.
 */
export function stopForPlanChange() {
  pause();
  stopAt = null;
  retries = 0;
  pausedFrame = null;
  abandonStream();
  cancelFrames();
  clearError();
  dom.scrub.hidden = true;
  reviewBlocked = false;
  reviewRecoveryKey = null;
  renderTransport();
}

/** O stream ou o quadro carregado deixou de valer (plano ou resolução mudou): refaz a imagem no cursor. */
export function restartAfterChange() {
  if (!hasContext()) return;
  cancelFrames();
  if (state.playing) {
    // Reinicia onde o vídeo está agora (o cursor só anda a cada quadro do laço de reprodução).
    const at = streamStart !== null && !streamLoading ? snap(mediaTime(), fps(), duration()) : state.cursor;
    // A lease de Montagem pertence à versão e resolução anteriores; novas respostas precisam de nova geração.
    if (state.mode === "assembly") abandonStream();
    startStream(at);
  } else {
    abandonStream();
    showFrame(state.cursor);
  }
  applySpeed();
}

/**
 * Plano novo (ou o primeiro): o cursor já foi limitado à nova duração; descarta o stream antigo. No modo Fonte,
 * se a fonte aberta saiu do plano, o contexto inteiro recomeça sem fonte.
 */
export function reloadForPlan() {
  if (state.mode === "source" && !hasContext()) resetContext();
  else restartAfterChange();
}

/**
 * Mudou o modo ou a fonte aberta (`context`): para o que estava tocando, descarta o quadro e o erro do contexto
 * anterior e mostra o quadro do cursor do novo (ou o erro da fonte indisponível).
 */
export function resetContext() {
  stopAt = null;
  retries = 0;
  pausedFrame = null;
  const wasPlaying = state.playing;
  state.playing = false;
  abandonStream();
  applySpeed(); // a Fonte entra em 1x e a Montagem recupera a velocidade escolhida antes de qualquer novo carregamento
  cancelFrames();
  clearError();
  dom.scrub.hidden = true;
  renderContext();
  const unavailable = state.plan?.sources?.some((source) => source.available === false);
  reviewBlocked = state.mode === "assembly" && Boolean(state.plan) &&
    (state.status !== "ready" || state.connectionLost || unavailable);
  if (reviewBlocked) showError("playback", "A versão da montagem está indisponível. Aguarde a atualização do plano.");
  else showFrame(state.cursor);
  renderTransport();
  if (wasPlaying) emit("play");
}

/** A fonte aberta apareceu ou sumiu do disco sem o plano mudar: mostra ou tira o erro e, ao voltar, o quadro. */
function syncSourceProblem() {
  const problem = sourceProblem();
  if (problem !== null && errorKind !== "source") {
    const wasPlaying = state.playing;
    state.playing = false;
    stopAt = null;
    abandonStream();
    cancelFrames();
    showSourceProblem(problem);
    if (wasPlaying) emit("play");
  } else if (problem === null && errorKind === "source") {
    clearError();
    showFrame(state.cursor);
  }
}

// --- Volume (preferência por trabalho) ---

function renderVolume() {
  const muted = video.muted || video.volume === 0;
  dom.volumeIcon.setAttribute("href", muted ? "#i-volume-off" : "#i-volume");
  const label = muted ? "Ativar som (M)" : "Silenciar (M)";
  dom.btnVolume.setAttribute("aria-label", label);
  dom.btnVolume.title = label;
  dom.volume.value = String(video.muted ? 0 : video.volume);
}

export function toggleMute() {
  video.muted = !video.muted;
  if (!video.muted && video.volume === 0) video.volume = 0.5;
  writePref("muted", video.muted);
  renderVolume();
}

// --- Velocidade de reprodução (preferência por trabalho, só na Montagem) ---

const SOURCE_SPEED_TITLE = "No modo Fonte a reprodução é sempre 1x";
const SOURCE_SPEED_NOTICE = "A velocidade só vale na Montagem; no modo Fonte a reprodução é 1x.";

/** Rótulo com vírgula decimal do pt-BR: "1x", "1,5x", "2x". */
function speedLabel(speed) {
  return `${String(speed).replace(".", ",")}x`;
}

/** Velocidade que o `<video>` deve ter agora: a escolhida na Montagem, sempre 1x no modo Fonte (stream legado). */
function effectiveSpeed() {
  return state.mode === "assembly" ? state.speed : 1;
}

/** O controle mostra a velocidade efetiva (rádio marcado) e fica desabilitado, com o motivo, fora da Montagem. */
function renderSpeed() {
  const assembly = state.mode === "assembly";
  const shown = effectiveSpeed();
  for (const input of speedInputs) {
    input.checked = Number(input.value) === shown;
    input.disabled = !assembly;
  }
  dom.speedGroup.setAttribute("aria-disabled", String(!assembly));
  dom.speedGroup.title = assembly ? speedGroupTitle : SOURCE_SPEED_TITLE;
}

/**
 * Aplica a velocidade efetiva ao `<video>`: `defaultPlaybackRate` para que o carregamento do elemento a preserve e
 * `playbackRate` para valer já. O tom do áudio é preservado (`preservesPitch`, o padrão dos navegadores, afirmado aqui).
 * Não faz pedido ao servidor nem recarrega a mídia.
 */
function applySpeed() {
  const speed = effectiveSpeed();
  video.defaultPlaybackRate = speed;
  video.playbackRate = speed;
  video.preservesPitch = true;
  renderSpeed();
}

/**
 * Escolhe a velocidade da Montagem (1, 1,5 ou 2), grava a preferência do trabalho e aplica na hora, tocando ou não.
 * Fora da allowlist nada muda. No modo Fonte a escolha é recusada (a Fonte é 1x); com `announce`, o aviso vai ao
 * toast, que o leitor de tela anuncia (é o retorno do atalho, que não move o foco).
 */
export function setSpeed(speed, { announce = false } = {}) {
  if (!PLAYBACK_SPEEDS.includes(speed)) return;
  if (state.mode !== "assembly") {
    if (announce) toast(SOURCE_SPEED_NOTICE);
    return;
  }
  state.speed = speed;
  writePref("speed", speed);
  applySpeed();
  if (announce) toast(`Velocidade ${speedLabel(speed)}`);
}

/** Atalho (V): 1x, 1,5x, 2x e de volta a 1x. */
export function cycleSpeed() {
  setSpeed(PLAYBACK_SPEEDS[(PLAYBACK_SPEEDS.indexOf(state.speed) + 1) % PLAYBACK_SPEEDS.length], { announce: true });
}

/** Lê as preferências do trabalho (resolução, volume, mudo e velocidade) assim que o nome do trabalho é conhecido. */
export function restorePreferences() {
  const saved = readPref("res");
  state.res = saved && state.resolutions.includes(saved)
    ? saved : (state.resolutions.includes("1/2") ? "1/2" : state.resolutions[0] ?? "1/2");
  const volume = Number(readPref("volume"));
  if (readPref("volume") !== null && Number.isFinite(volume) && volume >= 0 && volume <= 1) video.volume = volume;
  video.muted = readPref("muted") === "true";
  renderVolume();
  // Valor salvo fora da allowlist (cookie adulterado ou de outra versão) volta a 1x; `Number(null)` é 0, também recusado.
  const speed = Number(readPref("speed"));
  state.speed = PLAYBACK_SPEEDS.includes(speed) ? speed : 1;
  applySpeed();
}

// --- Ligação com a página ---

function onClick(button, handler) {
  button.addEventListener("click", () => {
    if (button.getAttribute("aria-disabled") !== "true") handler();
  });
}

onClick(dom.btnPlay, togglePlay);
onClick(dom.btnFramePrev, () => stepFrame(-1));
onClick(dom.btnFrameNext, () => stepFrame(1));
onClick(dom.btnCutPrev, () => jumpCut(-1));
onClick(dom.btnCutNext, () => jumpCut(1));
dom.btnPlaySelection.addEventListener("click", playSelection);
dom.btnVolume.addEventListener("click", toggleMute);
dom.volume.addEventListener("input", () => {
  video.volume = Number(dom.volume.value);
  video.muted = video.volume === 0;
  writePref("volume", video.volume);
  writePref("muted", video.muted);
  renderVolume();
});
for (const input of speedInputs) {
  input.addEventListener("change", () => {
    if (input.checked) setSpeed(Number(input.value));
  });
}
dom.retry.addEventListener("click", () => {
  const kind = errorKind;
  clearError();
  if (kind === "frame" || kind === "source") showFrame(state.cursor);
  else play();
});
// Clique na imagem alterna play e pausa (como nos players comuns); os avisos sobre ela têm botões próprios.
dom.player.addEventListener("click", (event) => {
  if (event.target === dom.video || event.target === dom.scrub) togglePlay();
});

video.addEventListener("waiting", () => {
  if (state.playing && !streamLoading) {
    buffering = true;
    refreshSpinner();
  }
});
for (const name of ["playing", "canplay", "seeked"]) {
  video.addEventListener(name, () => {
    buffering = false;
    refreshSpinner();
  });
}
video.addEventListener("ended", () => {
  if (!state.playing || streamStart === null) return;
  const t = mediaTime();
  const prematurely = t < duration() - 2 / fps();
  if (prematurely && retries < MAX_AUTO_RETRIES) {
    retries += 1;
    startStream(snap(t, fps(), duration()));
  } else if (prematurely) {
    failPlayback("fim antecipado do vídeo");
  } else {
    // Fim da timeline: o player para no último quadro (F3, passo 6).
    state.playing = false;
    stopAt = null;
    pausedAt = performance.now();
    setCursor(snap(duration(), fps(), duration()));
    emit("play");
  }
});
video.addEventListener("error", () => {
  if (streamStart === null || !video.getAttribute("src")) return; // erro do `removeAttribute("src")` da troca de stream
  if (!state.playing) {
    // Parado: o stream caiu (ex.: encerrado pelo servidor), a imagem fica e o próximo play reinicia.
    generation += 1;
    streamStart = null;
  } else if (!streamLoading && retries < MAX_AUTO_RETRIES) {
    retries += 1;
    startStream(snap(mediaTime(), fps(), duration()));
  } else {
    failPlayback(`vídeo: MediaError ${video.error?.code ?? "?"}`);
  }
});

on("cursor", renderTransport);
on("play", renderTransport);
on("selection", renderTransport);
on("plan", () => {
  renderTransport();
  renderContext();
});
on("status", (detail) => {
  renderContext();
  syncSourceProblem();
  if (state.mode !== "assembly" || !state.plan) return;
  const unavailable = state.plan.sources?.some((source) => source.available === false);
  const blocked = state.status !== "ready" || state.connectionLost || unavailable;
  if (blocked && !reviewBlocked) {
    reviewBlocked = true;
    const wasPlaying = state.playing;
    state.playing = false;
    abandonStream();
    showError("playback", "A versão da montagem está indisponível. Aguarde a atualização do plano.");
    if (wasPlaying) emit("play");
  } else if (!blocked && reviewBlocked) {
    reviewBlocked = false;
    clearError();
    showFrame(state.cursor);
  } else if (!blocked && detail?.reviewValidated && review.waitingForVersion()) {
    // O poll pode confirmar a mesma versão após uma revalidação sem mudança de hash.
    // Uma recusa repetida para o mesmo contexto espera mudança real, sem tentar a cada poll.
    const key = JSON.stringify([state.plan.plan_sha256, state.plan.sources_fingerprint, state.res]);
    if (reviewRecoveryKey !== key) { reviewRecoveryKey = key; restartAfterChange(); }
  }
});
on("res", () => {
  renderProxyBadge();
  renderColorNotice();
});
on("context", resetContext);
renderTransport();
renderContext();
