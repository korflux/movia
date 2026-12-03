// Sonda da tela cheia do palco (P8, `static/fullscreen.js`): abre a página real no Chrome headless por CDP, entra na tela
// cheia pelo botão do transporte, mede as faixas e a barra da montagem, clica na barra, marca I e O e sai pela tecla F.
//
// Uso: node fullscreen_probe.mjs --url <url com token> [--width 1440] [--height 900] [--chrome <caminho>] [--shots <pasta>]
// Saída: `{ok: true, entered, afterBarClick, selection, exited, console}` em stdout, ou `ok: false` com `error` e exit 1.
//
// Decisões:
// - O Chrome headless recusa a API de tela cheia ("not granted"), então a sonda a simula: `requestFullscreen`,
//   `exitFullscreen` e `document.fullscreenElement` passam a ligar e desligar uma classe no `#stage` e disparam o
//   `fullscreenchange` de verdade, e a folha real (`/static/app.css`) é injetada de novo com `:fullscreen` trocado por essa
//   classe. O que se prova é o `fullscreen.js` e o CSS do produto; a entrada no modo de tela cheia do sistema fica fora.
// - A injeção exige `Page.setBypassCSP` só neste Chrome de teste: a CSP do servidor continua recusando `<style>` em linha.
// - A reprodução fica fora: o Chrome headless não decodifica H.264, então o sumiço das faixas com o mouse parado (que só
//   vale reproduzindo) não é medido aqui.
// - Só encerra o Chrome que ele mesmo iniciou (`close()` de `cdp.mjs`); nunca o servidor.

import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import process from "node:process";

import { DEFAULT_CHROME, READY_TIMEOUT_MS, openChrome, waitFor } from "./cdp.mjs";

const PLACEHOLDER_TIMECODE = "00:00:00:00";
const SIM_CLASS = "fs-probe";

function parseArguments(argv) {
  const values = { width: "1440", height: "900", chrome: DEFAULT_CHROME };
  for (let index = 0; index < argv.length; index += 2) {
    const key = argv[index];
    if (!key.startsWith("--") || index + 1 >= argv.length) throw new Error(`argumento inválido: ${key}`);
    values[key.slice(2)] = argv[index + 1];
  }
  if (!values.url) throw new Error("--url é obrigatório");
  return { ...values, width: Number(values.width), height: Number(values.height) };
}

/** Troca a API de tela cheia pela classe `SIM_CLASS` e injeta a folha real com `:fullscreen` trocado por ela. */
const SIMULATE = `(async () => {
  const css = await (await fetch('/static/app.css')).text();
  const style = document.createElement('style');
  style.textContent = css.split(':fullscreen').join('.${SIM_CLASS}') + ' #stage.${SIM_CLASS} { position: fixed !important; inset: 0; z-index: 100; }';
  document.head.append(style);
  const stage = document.getElementById('stage');
  const set = (on) => { stage.classList.toggle('${SIM_CLASS}', on); document.dispatchEvent(new Event('fullscreenchange')); };
  Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => (stage.classList.contains('${SIM_CLASS}') ? stage : null) });
  document.exitFullscreen = async () => set(false);
  stage.requestFullscreen = async () => set(true);
  return true;
})()`;

/** Estado visível da tela cheia: rótulos, textos das faixas e retângulos do palco, do transporte e da barra. */
const MEASURE = `(() => {
  const rect = (id) => { const r = document.getElementById(id).getBoundingClientRect(); return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height }; };
  const text = (id) => document.getElementById(id).textContent;
  const sel = document.getElementById('fs-sel');
  return {
    fullscreen: document.fullscreenElement?.id ?? null,
    buttonLabel: document.getElementById('btn-fullscreen').getAttribute('aria-label'),
    icon: document.getElementById('fullscreen-icon').getAttribute('href'),
    topDisplay: getComputedStyle(document.getElementById('fs-top')).display,
    title: text('fs-title'), meta: text('fs-meta'), seal: text('fs-seal'), hint: text('fs-hint'),
    cuts: document.getElementById('fs-cuts').children.length,
    selection: sel.hidden ? null : { left: sel.style.left, width: sel.style.width },
    current: text('tc-current'),
    viewport: { width: innerWidth, height: innerHeight },
    stage: rect('stage'), transport: rect('transport'), bar: rect('fs-bar'),
    transportStart: rect('btn-play'), timecode: rect('timecode'),
  };
})()`;

async function main() {
  const options = parseArguments(process.argv.slice(2));
  const { client, evaluate, close } = await openChrome(options.chrome);
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const frames = () => evaluate("new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))");
  const key = async (name) => {
    await client.send("Input.dispatchKeyEvent", { type: "keyDown", key: name, text: name });
    await client.send("Input.dispatchKeyEvent", { type: "keyUp", key: name });
  };
  const shot = async (name) => {
    if (!options.shots) return;
    const { data } = await client.send("Page.captureScreenshot", { format: "png" });
    await writeFile(join(options.shots, `${name}.png`), Buffer.from(data, "base64"));
  };
  try {
    const consoleMessages = [];
    const remember = (kind, text) => consoleMessages.push({ kind, text: String(text ?? "").slice(0, 300) });
    client.on("Runtime.consoleAPICalled", (event) => {
      if (event.type === "error" || event.type === "warning") remember(event.type, event.args.map((arg) => arg.value ?? arg.description).join(" "));
    });
    client.on("Runtime.exceptionThrown", (event) => remember("exception", event.exceptionDetails.text));
    await client.send("Runtime.enable");
    await client.send("Page.enable");
    await client.send("Page.setBypassCSP", { enabled: true });
    await client.send("Emulation.setDeviceMetricsOverride", { width: options.width, height: options.height, deviceScaleFactor: 1, mobile: false });
    await client.send("Page.navigate", { url: options.url });
    await waitFor(
      () => evaluate(`(document.getElementById('tc-total')?.textContent ?? '${PLACEHOLDER_TIMECODE}') !== '${PLACEHOLDER_TIMECODE}'`).catch(() => false),
      READY_TIMEOUT_MS,
      "a interface carregar o plano",
    );
    await evaluate(SIMULATE);
    await evaluate("document.getElementById('btn-fullscreen').click()");
    await frames();
    const entered = await evaluate(MEASURE);
    await shot("entered");
    // Clique no meio da barra da montagem: o cursor vai para o quadro do meio, como um clique na timeline.
    const bar = entered.bar;
    for (const type of ["mousePressed", "mouseReleased"]) {
      await client.send("Input.dispatchMouseEvent", { type, x: bar.left + bar.width / 2, y: bar.top + bar.height / 2, button: "left", clickCount: 1 });
    }
    await sleep(300);
    const afterBarClick = await evaluate(MEASURE);
    // I aqui, dez quadros adiante, O: o trecho aparece sobre a barra.
    await key("i");
    for (let step = 0; step < 10; step += 1) await evaluate("document.getElementById('btn-frame-next').click()");
    await key("o");
    await frames();
    const selection = await evaluate(MEASURE);
    await shot("selection");
    await key("f");
    await frames();
    const exited = await evaluate(MEASURE);
    process.stdout.write(`${JSON.stringify({ ok: true, entered, afterBarClick, selection, exited, console: consoleMessages })}\n`);
  } finally {
    await close();
  }
}

main().catch((error) => {
  process.stdout.write(`${JSON.stringify({ ok: false, error: String(error.message ?? error) })}\n`);
  process.exit(1);
});
