// Sonda da revisão durante a medição do ganho de normalização (phase 15, A27 e A28; UI-04, 2.23.0): abre a página real
// no Chrome headless por CDP, observa o aviso "medindo sonoridade" com o áudio mudo, move o cursor, aperta o play,
// acompanha a entrada do áudio com o ganho estimado ("confirmando sonoridade", aviso ainda visível) e o fim da medição,
// sem recarregar a página.
//
// Uso: node loudness_probe.mjs --url <url com token> --shots <pasta> [--chrome <caminho>] [--wait-s <segundos>]
// Saída: um objeto JSON em stdout, `{ok: true, measuring: {...}, estimated: {...}, released: {...}, console: [...]}`, ou
// `ok: false` com `error` e exit 1. Grava `a27-medindo-sonoridade.png` (aviso na tela, áudio mudo),
// `a27-audio-estimado.png` (aviso de confirmação, áudio tocando com a estimativa) e `a28-audio-liberado.png` (aviso
// sumido, áudio tocando) em `--shots`.
//
// Decisões:
// - Mesmo método de `layout_probe.mjs` (Chrome headless, CDP pelo WebSocket global do Node, perfil temporário descartado,
//   só encerra o Chrome que iniciou); o servidor é de quem chama (`ui start`/`ui stop` do mesmo trabalho).
// - "Sem recarregar": a página recebe um marcador em `window` antes da medição acabar; se o marcador sobrevive ao fim dela,
//   a página não foi recarregada (a reabertura do áudio acontece no controlador da revisão, não por navegação).
// - "Áudio tocando": `webkitAudioDecodedByteCount` do `<video>` (Chrome) sai de zero só quando o decodificador recebe áudio;
//   antes da estimativa ele fica em zero porque o servidor responde 204 à rota de áudio.
// - O play é acionado por `Runtime.evaluate` com `userGesture`, o que libera a reprodução com som no Chrome headless.

import { spawn } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import process from "node:process";

const DEFAULT_CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const READY_TIMEOUT_MS = 30_000;
const POLL_MS = 100;
const MARKER = "movia-loudness-probe";

/** Lê `--nome valor` de argv. */
function parseArguments(argv) {
  const values = { chrome: DEFAULT_CHROME, "wait-s": "240" };
  for (let index = 0; index < argv.length; index += 2) {
    const key = argv[index];
    if (!key.startsWith("--") || index + 1 >= argv.length) throw new Error(`argumento inválido: ${key}`);
    values[key.slice(2)] = argv[index + 1];
  }
  if (!values.url || !values.shots) throw new Error("--url e --shots são obrigatórios");
  return { ...values, waitMs: Number(values["wait-s"]) * 1000 };
}

/** Espera `check()` devolver verdadeiro até o prazo; devolve o último valor. */
async function waitFor(check, timeoutMs, description) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await check();
    if (value) return value;
    if (Date.now() > deadline) throw new Error(`tempo esgotado: ${description}`);
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
  }
}

/** Cliente CDP mínimo sobre o WebSocket global: `send(method, params)` devolve o `result` e `on` assina eventos. */
function connect(webSocketUrl) {
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(webSocketUrl);
    const pending = new Map();
    const listeners = new Map();
    let nextId = 1;
    socket.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      if (message.method) {
        for (const listener of listeners.get(message.method) ?? []) listener(message.params);
        return;
      }
      const entry = pending.get(message.id);
      if (!entry) return;
      pending.delete(message.id);
      if (message.error) entry.reject(new Error(`${entry.method}: ${message.error.message}`));
      else entry.resolve(message.result);
    });
    socket.addEventListener("error", () => reject(new Error("falha ao abrir o WebSocket do CDP")));
    socket.addEventListener("open", () =>
      resolve({
        send: (method, params = {}) =>
          new Promise((resolveSend, rejectSend) => {
            const id = nextId++;
            pending.set(id, { method, resolve: resolveSend, reject: rejectSend });
            socket.send(JSON.stringify({ id, method, params }));
          }),
        on: (method, listener) => listeners.set(method, [...(listeners.get(method) ?? []), listener]),
        close: () => socket.close(),
      }),
    );
  });
}

/** O que a página mostra do aviso e do vídeo neste instante. */
const SNAPSHOT = `(() => {
  const notice = document.getElementById('loudness-notice');
  const video = document.getElementById('video');
  const rect = notice.getBoundingClientRect();
  return {
    noticeHidden: notice.hidden,
    noticeVisible: !notice.hidden && rect.width > 0 && rect.height > 0 && getComputedStyle(notice).display !== 'none',
    noticeText: notice.textContent.replace(/\\s+/g, ' ').trim(),
    noticeRole: notice.getAttribute('role'),
    noticeLive: notice.getAttribute('aria-live'),
    marker: window.__movia_probe ?? null,
    currentTime: video.currentTime,
    paused: video.paused,
    readyState: video.readyState,
    videoWidth: video.videoWidth,
    audioDecodedBytes: video.webkitAudioDecodedByteCount ?? null,
    videoDecodedBytes: video.webkitVideoDecodedByteCount ?? null,
    status: document.getElementById('review-status').textContent,
  };
})()`;

async function main() {
  const options = parseArguments(process.argv.slice(2));
  await mkdir(options.shots, { recursive: true });
  const profile = await mkdtemp(join(tmpdir(), "movia-loudness-"));
  const chrome = spawn(
    options.chrome,
    [
      "--headless=new",
      "--remote-debugging-port=0",
      `--user-data-dir=${profile}`,
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-extensions",
      "--autoplay-policy=no-user-gesture-required",
      "about:blank",
    ],
    { stdio: "ignore", windowsHide: true },
  );
  let client = null;
  try {
    const port = await waitFor(async () => {
      try {
        return Number((await readFile(join(profile, "DevToolsActivePort"), "utf8")).split("\n")[0]) || null;
      } catch {
        return null;
      }
    }, READY_TIMEOUT_MS, "Chrome expor a porta de depuração");
    const target = await waitFor(async () => {
      try {
        const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
        return list.find((item) => item.type === "page") ?? null;
      } catch {
        return null;
      }
    }, READY_TIMEOUT_MS, "Chrome abrir uma página");
    client = await connect(target.webSocketDebuggerUrl);
    const evaluate = async (expression, userGesture = false) => {
      const { result, exceptionDetails } = await client.send("Runtime.evaluate", {
        expression,
        returnByValue: true,
        awaitPromise: true,
        userGesture,
      });
      if (exceptionDetails) throw new Error(`erro na página: ${exceptionDetails.text}`);
      return result.value;
    };
    const shot = async (name) => {
      const { data } = await client.send("Page.captureScreenshot", { format: "png" });
      await writeFile(join(options.shots, name), Buffer.from(data, "base64"));
      return join(options.shots, name);
    };

    const consoleMessages = [];
    const remember = (kind, text) => consoleMessages.push({ kind, text: String(text ?? "").slice(0, 300) });
    client.on("Runtime.consoleAPICalled", (event) => {
      if (event.type === "error" || event.type === "warning") remember(event.type, event.args.map((arg) => arg.value ?? arg.description).join(" "));
    });
    client.on("Runtime.exceptionThrown", (event) => remember("exception", event.exceptionDetails.text));
    client.on("Log.entryAdded", (event) => {
      if (event.entry.level === "error" || event.entry.level === "warning") remember(event.entry.level, event.entry.text);
    });
    await client.send("Runtime.enable");
    await client.send("Log.enable");
    await client.send("Page.enable");
    await client.send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 800, deviceScaleFactor: 1, mobile: false });
    await client.send("Page.navigate", { url: options.url });

    // O aviso aparece quando o primeiro estado da pré-carga chega dizendo que o servidor mede o ganho.
    await waitFor(() => evaluate(`document.getElementById('loudness-notice') !== null`), READY_TIMEOUT_MS, "a interface carregar");
    await evaluate(`window.__movia_probe = '${MARKER}'`);
    await waitFor(
      () => evaluate(`!document.getElementById('loudness-notice').hidden`),
      options.waitMs,
      "o aviso de medição de sonoridade aparecer",
    );
    const measuringShot = await shot("a27-medindo-sonoridade.png");
    const atStart = await evaluate(SNAPSHOT);

    // Cursor e scrub durante a medição: clica na linha do tempo a 40% e confere que o quadro chega sem esperar a medição.
    const canvas = await evaluate(`(() => { const r = document.getElementById('tl-canvas').getBoundingClientRect();
      return { x: r.left + r.width * 0.4, y: r.top + r.height / 2 }; })()`);
    for (const type of ["mousePressed", "mouseReleased"]) {
      await client.send("Input.dispatchMouseEvent", { type, x: canvas.x, y: canvas.y, button: "left", clickCount: 1 });
    }
    const movedAt = await waitFor(
      () => evaluate(`document.getElementById('video').currentTime > 1 ? document.getElementById('video').currentTime : 0`),
      30_000,
      "o cursor ir para o ponto clicado",
    );
    await waitFor(() => evaluate(`document.getElementById('video').readyState >= 2`), 30_000, "o quadro do cursor chegar");
    const whileMeasuring = await evaluate(SNAPSHOT);
    await evaluate(`document.getElementById('btn-play').click()`, true);
    await waitFor(() => evaluate(`!document.getElementById('video').paused`), 30_000, "o play começar");

    // UI-04: a estimativa no PCM chega antes das passadas do AAC; o aviso muda de texto e o áudio entra com ela, com a
    // medição ainda em curso.
    await waitFor(
      () => evaluate(`document.getElementById('loudness-notice').textContent.includes('Confirmando sonoridade')`),
      options.waitMs,
      "o áudio entrar com o ganho estimado",
    );
    // Espera por estado, não por tempo (registro de 2026-11-15): sob carga a reabertura do áudio ainda não religou o play.
    await waitFor(
      () => evaluate(`(() => { const v = document.getElementById('video'); return (v.webkitAudioDecodedByteCount ?? 0) > 0 && !v.paused; })()`),
      60_000,
      "o áudio estimado começar a tocar",
    );
    const estimated = await evaluate(SNAPSHOT);
    const estimatedShot = await shot("a27-audio-estimado.png");

    // Quando a medição termina o aviso some, o áudio entra e a página continua a mesma.
    await waitFor(
      () => evaluate(`document.getElementById('loudness-notice').hidden`),
      options.waitMs,
      "o aviso de medição sumir",
    );
    await waitFor(
      () => evaluate(`(() => { const v = document.getElementById('video'); return (v.webkitAudioDecodedByteCount ?? 0) > 0 && !v.paused; })()`),
      60_000,
      "o áudio começar a tocar",
    );
    const released = await evaluate(SNAPSHOT);
    const releasedShot = await shot("a28-audio-liberado.png");

    process.stdout.write(
      JSON.stringify({
        ok: true,
        measuring: { atStart, movedAt, whileMeasuring, screenshot: measuringShot },
        estimated: { ...estimated, screenshot: estimatedShot },
        released: { ...released, screenshot: releasedShot },
        console: consoleMessages,
      }),
    );
  } finally {
    try {
      await client?.send("Browser.close");
    } catch {
      /* o Chrome pode já ter encerrado */
    }
    client?.close();
    if (!chrome.killed) chrome.kill();
    await rm(profile, { recursive: true, force: true }).catch(() => {});
  }
}

main().catch((error) => {
  process.stdout.write(JSON.stringify({ ok: false, error: String(error?.message ?? error) }));
  process.exit(1);
});
