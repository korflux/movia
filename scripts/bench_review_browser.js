/* Instrumentação de desenvolvimento para injeção no DOM real do MovIA.
   Não integra a aplicação, não registra token e não certifica sincronismo físico. */
(function () {
  "use strict";

  /** Registra faixas apresentadas pelo navegador, não um suposto cache da aplicação. */
  function ranges(buffered) {
    const result = [];
    for (let i = 0; i < buffered.length; i += 1) result.push([buffered.start(i), buffered.end(i)]);
    return result;
  }

  /** Faixas do MSE com o tipo de cada uma, quando o rastro de mídia está instalado; vazio sem ele. */
  function bufferStates() {
    const trace = globalThis.MovIAReviewTrace;
    return trace ? trace.sourceBuffers() : [];
  }

  /** Amostra visibilidade, relógio e contadores para separar buscas de reprodução contínua. */
  function snapshot(video) {
    const quality = video.getVideoPlaybackQuality();
    return { clock: performance.now(), mediaTime: video.currentTime, paused: video.paused,
      visibility: document.visibilityState, focus: document.hasFocus(), buffered: ranges(video.buffered),
      sourceBuffers: bufferStates(),
      totalVideoFrames: quality.totalVideoFrames, droppedVideoFrames: quality.droppedVideoFrames };
  }

  /** Inscreve o callback antes da busca e aceita somente o quadro pedido na grade indicada. */
  function seek(video, target, fps, timeoutMs = 30000, request = () => { video.currentTime = target; }) {
    if (!Number.isFinite(target) || !Number.isFinite(fps) || fps <= 0 || target < 0) {
      return Promise.reject(new Error("Instante ou taxa inválidos."));
    }
    return new Promise((resolve, reject) => {
      const started = performance.now();
      let callback;
      const timer = setTimeout(() => {
        video.cancelVideoFrameCallback(callback);
        reject(new Error("O quadro solicitado não foi apresentado no prazo da medição."));
      }, timeoutMs);
      const observe = (now, metadata) => {
        if (Math.abs(metadata.mediaTime - target) >= 0.5 / fps) {
          callback = video.requestVideoFrameCallback(observe);
          return;
        }
        clearTimeout(timer);
        resolve({ requested: target, start: started, callbackTime: now, mediaTime: metadata.mediaTime,
          expectedDisplayTime: metadata.expectedDisplayTime, presentationTime: metadata.presentationTime,
          presentedFrames: metadata.presentedFrames, visibility: document.visibilityState, focus: document.hasFocus() });
      };
      callback = video.requestVideoFrameCallback(observe);
      try { request(); } catch (error) {
        clearTimeout(timer);video.cancelVideoFrameCallback(callback);reject(error);
      }
    });
  }

  /** Eventos e quadros têm relógio bruto; início e fim de cada fase são marcados pelo operador. */
  function watch(video) {
    const events = [], frames = [], names = ["waiting", "playing", "pause", "seeking", "seeked", "ended", "error"];
    const handlers = names.map(name => {
      const handler = () => events.push({name, ...snapshot(video)});
      video.addEventListener(name, handler);return [name, handler];
    });
    let stopped = false, id;
    const frame = (now, metadata) => {
      if (stopped) return;
      frames.push({now, mediaTime:metadata.mediaTime, expectedDisplayTime:metadata.expectedDisplayTime,
        presentationTime:metadata.presentationTime, presentedFrames:metadata.presentedFrames});
      id=video.requestVideoFrameCallback(frame);
    };
    id=video.requestVideoFrameCallback(frame);
    return {events, frames, mark: label => ({label, ...snapshot(video)}), stop() {
      stopped=true;video.cancelVideoFrameCallback(id);
      for(const [name,handler] of handlers) video.removeEventListener(name, handler);
      return {events, frames};
    }};
  }

  /** Captura PCM antes do ganho zero; o elemento permanece com volume e mute originais.
      Com `capture:false` só roteia o elemento por um ganho zero, para a reprodução não sair nas caixas de som
      sem o custo do ScriptProcessor (o pipeline de áudio do elemento segue ativo, como na reprodução real). */
  async function audio(video, {capture: wantCapture = true} = {}) {
    if(video.muted || video.volume===0) return {available:false,reason:"Captura de áudio indisponível com o elemento silenciado."};
    if (typeof AudioContext !== "function") return {available:false,reason:"Captura de áudio indisponível neste navegador."};
    let context, source, capture, gain;
    try {
      context = new AudioContext();
      if (typeof context.createScriptProcessor !== "function" || typeof context.createMediaElementSource !== "function") {
        await context.close();return {available:false,reason:"Captura de áudio indisponível neste navegador."};
      }
      await context.resume();
      if (!wantCapture) {
        gain = context.createGain();gain.gain.value = 0;
        source = context.createMediaElementSource(video);
        source.connect(gain).connect(context.destination);
        return {available:true, mechanism:"MediaElementSource->Gain0", elementVolume:video.volume, context,
          sampleRate:context.sampleRate};
      }
    // ScriptProcessor respeita a CSP existente; a captura na thread principal pode afetar o desempenho.
    // Comparar sempre com uma execução de controle sem captura usando o mesmo protocolo.
      capture = context.createScriptProcessor(4096, 2, 2);
      gain = context.createGain();gain.gain.value = 0;
      source = context.createMediaElementSource(video);
      source.connect(capture).connect(gain).connect(context.destination);
    } catch (_) {
      if(source) {try{source.disconnect();source.connect(context.destination);}catch{}}
      else if(context) {try{await context.close();}catch{}}
      return {available:false,reason:"Captura de áudio indisponível nesta sessão."};
    }
    const chunks = [];
    capture.onaudioprocess = event => {
      const input=event.inputBuffer, output=event.outputBuffer, channels=[];
      for(let i=0;i<input.numberOfChannels;i++) channels.push(new Float32Array(input.getChannelData(i)));
      for(let i=0;i<output.numberOfChannels;i++) output.getChannelData(i).set(channels[Math.min(i,channels.length-1)]);
      chunks.push({playbackTime:event.playbackTime,clock:performance.now(),channels});
    };
    return {
      available:true, mechanism:"ScriptProcessor", interference:"processamento na thread principal; comparar controle sem captura",
      elementVolume:video.volume,
      context, chunks,
      clocks() { return {sampleRate:context.sampleRate, contextTime:context.currentTime,
        outputTimestamp:typeof context.getOutputTimestamp === "function" ? context.getOutputTimestamp() : null, baseLatency:context.baseLatency,
        outputLatency:context.outputLatency, ...snapshot(video)}; },
      stop() { capture.onaudioprocess=null;source.disconnect();capture.disconnect();gain.disconnect();
        source.connect(context.destination);return chunks; },
    };
  }

  /** Define a velocidade da medição e a reaplica quando o carregamento do elemento a repõe.
      O produto ainda não tem controle de velocidade: `defaultPlaybackRate` sobrevive à troca de `src` e o
      ouvinte cobre qualquer reposição residual, contando cada reaplicação como evidência. */
  function speed(video, rate) {
    if (!Number.isFinite(rate) || rate <= 0) throw new Error("Velocidade inválida.");
    let count = 0, active = true;
    const names = ["loadstart", "emptied", "loadedmetadata", "durationchange", "ratechange"];
    const apply = () => { video.defaultPlaybackRate = rate; video.playbackRate = rate; };
    const handler = () => { if (active && video.playbackRate !== rate) { count += 1; apply(); } };
    apply();
    for (const name of names) video.addEventListener(name, handler);
    return { rate, reapplied: () => count, stop() { active = false;
      for (const name of names) video.removeEventListener(name, handler); } };
  }

  /** Registra cada mudança de visibilidade e de texto dos elementos de erro, estado e carregamento da tela,
      com o relógio do navegador, para contar os erros que o operador veria. `selectors` mapeia nome a seletor. */
  function ui(selectors) {
    const items = Object.entries(selectors).map(([name, selector]) => {
      const element = document.querySelector(selector);
      if (!element) throw new Error(`Elemento ausente: ${name}.`);
      return [name, element];
    });
    const events = [];
    const note = (name, element) => events.push({ clock: performance.now(), name, hidden: Boolean(element.hidden),
      text: element.textContent ?? "" });
    for (const [name, element] of items) note(name, element);
    const owners = new Map(items.map(([name, element]) => [element, name]));
    const observer = new MutationObserver(records => {
      for (const record of records) {
        const owner = owners.get(record.target) ??
          items.find(([, element]) => element.contains?.(record.target))?.[0];
        if (owner) note(owner, items.find(([name]) => name === owner)[1]);
      }
    });
    for (const [, element] of items) observer.observe(element,
      { attributes: true, attributeFilter: ["hidden"], childList: true, characterData: true, subtree: true });
    return { events, errors: () => events.filter(event => event.name === "error" && event.hidden === false),
      stop() { observer.disconnect(); } };
  }

  /** Instala, uma única vez, o rastro de mídia: pedidos da API (sem o vínculo) e eventos das faixas do MSE.
      Deve rodar antes de os scripts da página criarem o MediaSource e fazerem o primeiro pedido. */
  function trace() {
    if (globalThis.MovIAReviewTrace) return globalThis.MovIAReviewTrace;
    const events = [], buffers = [];
    const log = entry => events.push({ clock: performance.now(), ...entry });
    const record = { events, sourceBuffers: () => buffers.map(item => ({ kind: item.kind, mime: item.mime,
      ranges: (() => { try { return ranges(item.buffer.buffered); } catch { return []; } })() })) };
    const add = MediaSource.prototype.addSourceBuffer;
    MediaSource.prototype.addSourceBuffer = function (mime) {
      const buffer = add.call(this, mime), kind = String(mime).startsWith("audio/") ? "audio" : "video";
      buffers.push({ kind, mime, buffer });
      for (const name of ["updateend", "error", "abort"]) buffer.addEventListener(name, () => {
        let current = []; try { current = ranges(buffer.buffered); } catch { /* buffer removido */ }
        log({ type: name, kind, ranges: current, offset: buffer.timestampOffset });
      });
      log({ type: "add", kind, mime });
      return buffer;
    };
    const original = globalThis.fetch;
    globalThis.fetch = async function (input) {
      const url = new URL(typeof input === "string" ? input : input.url, globalThis.location.href);
      if (!url.pathname.startsWith("/api/") || url.pathname === "/api/state") return original.apply(this, arguments);
      // O vínculo (lease) nunca entra no rastro: só rota, quadro, instante e prioridade.
      const info = { route: url.pathname, frame: url.searchParams.get("frame"), t: url.searchParams.get("t"),
        priority: url.searchParams.get("priority") };
      log({ type: "fetch-start", ...info });
      try {
        const response = await original.apply(this, arguments);
        log({ type: "fetch-headers", ...info, status: response.status, cache: response.headers.get("x-editor-cache"),
          first: response.headers.get("x-editor-first-frame"), end: response.headers.get("x-editor-end-frame") });
        const read = response.arrayBuffer?.bind(response);
        if (read) response.arrayBuffer = async () => {
          const bytes = await read();
          log({ type: "fetch-body", ...info, bytes: bytes.byteLength });
          return bytes;
        };
        return response;
      } catch (error) { log({ type: "fetch-error", ...info, name: error.name }); throw error; }
    };
    return (globalThis.MovIAReviewTrace = record);
  }

  /** Resume uma passagem de reprodução em [start, end] (relógio do navegador, em ms): episódios de espera, com as
      faixas do MSE no instante de cada um, intervalos entre quadros apresentados e velocidade efetiva. As bordas
      da janela contam como quadros virtuais, então uma passagem sem quadros no início ou no fim aparece como
      intervalo longo. Um `waiting` sem `playing` depois fica aberto até `end` e é marcado como não resolvido. */
  function summarize({ events, frames, start, end, rate }) {
    const episodes = [];
    let open = null;
    for (const event of events) {
      if (event.clock < start || event.clock > end) continue;
      if (event.name === "waiting") {
        if (!open) open = { start: event.clock, mediaTime: event.mediaTime, sourceBuffers: event.sourceBuffers ?? [] };
      } else if ((event.name === "playing" || event.name === "seeked") && open) {
        episodes.push({ ...open, end: event.clock, duration: event.clock - open.start });
        open = null;
      }
    }
    if (open) episodes.push({ ...open, end, duration: end - open.start, unresolved: true });
    const inside = frames.filter(frame => frame.now >= start && frame.now <= end);
    const gaps = [];
    let previous = start;
    for (const frame of inside) { gaps.push(frame.now - previous); previous = frame.now; }
    if (inside.length) gaps.push(end - previous);
    const wallMs = end - start;
    const advanced = inside.length ? inside[inside.length - 1].mediaTime - inside[0].mediaTime : 0;
    return { waitingCount: episodes.length, waitingMs: episodes.reduce((sum, item) => sum + item.duration, 0),
      longestWaitMs: episodes.reduce((max, item) => Math.max(max, item.duration), 0), episodes,
      frameCount: inside.length, maxFrameGapMs: gaps.length ? Math.max(...gaps) : null,
      frameGapsOver250Ms: gaps.filter(gap => gap > 250).length, mediaAdvancedS: advanced, wallMs,
      requestedRate: rate, achievedRate: wallMs > 0 ? advanced / (wallMs / 1000) : null };
  }

  globalThis.MovIAReviewProbe = Object.freeze({seek, snapshot, watch, audio, speed, ui, trace, summarize});
})();
