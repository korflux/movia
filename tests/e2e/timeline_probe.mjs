// Sonda da timeline da interface de revisão (phase 18): abre a página real no Chrome headless por CDP, captura a timeline de cada
// plano pedido e percorre a jornada do modo Montagem (abrir, selecionar, Alt+clique num bloco de trilha, dica do ponteiro).
//
// Uso: node timeline_probe.mjs --url <url com token> --plans <nome,nome,...> --shots <pasta> --journey <nome do plano>
//        [--chrome <caminho>] [--width <px>] [--height <px>]
// `--plans` lista os planos a capturar na ordem; `root` é o plano da raiz. Cada plano grava `<nome>.png` (página inteira) em
// `--shots`, e a jornada grava `a17-painel-trilhas.png` (o painel "Trecho" depois do Alt+clique). `--journey` escolhe o plano em que a jornada roda (precisa ter `audio_tracks`).
// Saída: um objeto JSON em stdout, `{ok: true, shots, journey, console}` (console: erros e avisos de qualquer origem, que a
// prova espera vazio), ou `{ok: false, error}` com exit 1.
//
// Decisões:
// - Sem dependência nova: Chrome headless e cliente CDP vêm de `tests/e2e/cdp.mjs`, como `layout_probe.mjs`; uma só página e uma
//   só sessão (o servidor aceita 2 sessões simultâneas), trocando de plano pelo seletor real `#plan-select`.
// - O canvas da timeline não expõe os blocos, então a sonda recalcula a posição de cada faixa e linha com as mesmas constantes
//   de `timeline.js` (régua 28 px, linha 24 px, espaço 2 px, folga 5 px, vão 1 px, faixa vazia 22 px, rótulo 132 px, direita
//   24 px; valores da marca MovIA, Etapa 2) a partir de `/api/state`.
//   Se o desenho mudar essas constantes, a jornada deixa de acertar o bloco e a prova acusa.
// - Os gestos são eventos reais do mouse do CDP (`Input.dispatchMouseEvent`), com Alt em `modifiers`.
// - Só encerra o Chrome que ele mesmo iniciou (`close()` de `cdp.mjs`); nunca o servidor.

import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import process from "node:process";

import { DEFAULT_CHROME, READY_TIMEOUT_MS, openChrome, waitFor } from "./cdp.mjs";

const PLACEHOLDER_TIMECODE = "00:00:00:00";
const RULER_H = 28;
const ROW_H = 24;
const ROW_GAP = 2;
const LANE_PAD = 5;
const LANE_GAP = 1;
const EMPTY_LANE_H = 22;
const LABEL_W = 132;
const RIGHT_PAD = 24;
const ALT = 1;
const ROLE_LANES = [["voice", "Voz"], ["music", "Música"], ["effect", "Efeitos"]];

/** Lê `--nome valor` de argv; `--url`, `--plans`, `--shots` e `--journey` são obrigatórios. */
function parseArguments(argv) {
  const values = { chrome: DEFAULT_CHROME, width: "1280", height: "960" };
  for (let index = 0; index < argv.length; index += 2) {
    const key = argv[index];
    if (!key.startsWith("--") || index + 1 >= argv.length) throw new Error(`argumento inválido: ${key}`);
    values[key.slice(2)] = argv[index + 1];
  }
  for (const required of ["url", "plans", "shots", "journey"]) if (!values[required]) throw new Error(`--${required} é obrigatório`);
  return { ...values, plans: values.plans.split(","), width: Number(values.width), height: Number(values.height) };
}

/** Distribui blocos `[start, end]` em linhas sem sobreposição (mesma regra de `packRows` de `timeline.js`); devolve a linha de cada um e o total. */
function packRows(blocks) {
  const ends = [];
  const rows = new Map();
  for (const block of [...blocks].sort((a, b) => a[0] - b[0] || a[1] - b[1])) {
    let row = ends.findIndex((end) => end <= block[0] + 1e-6);
    if (row === -1) {
      row = ends.length;
      ends.push(0);
    }
    ends[row] = block[1];
    rows.set(block, row);
  }
  return { rows, count: ends.length };
}

/** Faixas da montagem como `timeline.js` as empilha, com a posição vertical de cada papel de trilha e o centro de cada bloco. */
function trackBlocks(plan) {
  const lanes = [];
  const add = (key, blocks) => lanes.push({ key, blocks, ...packRows(blocks) });
  add("caption", (plan.captions?.occurrences ?? []).map((item) => [item.start_s, item.end_s]));
  add("text", plan.layers.filter((layer) => layer.type === "text").map((layer) => [layer.start_s, layer.end_s]));
  add("layer", plan.layers.filter((layer) => layer.type !== "text").map((layer) => [layer.start_s, layer.end_s]));
  add("video", plan.segments.map((segment) => [segment.start_s, segment.end_s]));
  const audioLanes = Math.max(1, ...plan.segments.map((segment) => segment.tracks.length));
  for (let index = 0; index < audioLanes; index += 1) {
    add(`audio${index}`, plan.segments.filter((segment) => segment.tracks[index] || (index === 0 && segment.audio_mode === "mute"))
      .map((segment) => [segment.audio_start_s, segment.audio_end_s]));
  }
  const byRole = new Map();
  for (const track of plan.audio_tracks ?? []) {
    const block = [track.start_s, track.end_s];
    byRole.set(track.role, [...(byRole.get(track.role) ?? []), { block, track }]);
  }
  for (const [role] of ROLE_LANES) if (byRole.has(role)) add(`role-${role}`, byRole.get(role).map((item) => item.block));
  let y = 0;
  const positioned = lanes.map((lane) => {
    const top = y;
    // Faixa sem blocos encolhe para `EMPTY_LANE_H`, como em `buildLanes`.
    y += (lane.count === 0 ? EMPTY_LANE_H : LANE_PAD * 2 + lane.count * ROW_H + (lane.count - 1) * ROW_GAP) + LANE_GAP;
    return { ...lane, top };
  });
  return { positioned, byRole };
}

/**
 * Coordenadas (px da janela) do centro do bloco `block` da faixa `lane`, dado o retângulo do canvas, a duração e a rolagem
 * vertical da timeline (`scrollTop` do `#tl-scroller`, que a jornada ajusta para a faixa caber na área visível).
 */
function centerOf(lane, block, rect, duration, scrollTop = 0) {
  const pps = (rect.width - LABEL_W - RIGHT_PAD) / duration;
  const row = lane.rows.get(block);
  return {
    x: rect.left + LABEL_W + ((block[0] + block[1]) / 2) * pps,
    y: rect.top + RULER_H + lane.top - scrollTop + LANE_PAD + row * (ROW_H + ROW_GAP) + ROW_H / 2,
  };
}

async function main() {
  const options = parseArguments(process.argv.slice(2));
  const { client, evaluate, close } = await openChrome(options.chrome);
  try {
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
    await client.send("Emulation.setDeviceMetricsOverride", { width: options.width, height: options.height, deviceScaleFactor: 1, mobile: false });
    await client.send("Page.navigate", { url: options.url });
    const loaded = () => evaluate(`(document.getElementById('tc-total')?.textContent ?? '${PLACEHOLDER_TIMECODE}') !== '${PLACEHOLDER_TIMECODE}'`);
    await waitFor(loaded, READY_TIMEOUT_MS, "a interface carregar o plano");
    const settleFrames = () => evaluate("new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(resolve, 300))))");
    const shots = [];
    let journey = null;
    for (const name of options.plans) {
      const value = name === "root" ? "" : name;
      if ((await evaluate("document.getElementById('plan-select')?.value ?? ''")) !== value) {
        await evaluate(`(() => { const select = document.getElementById('plan-select'); select.value = ${JSON.stringify(value)}; select.dispatchEvent(new Event('change')); })()`);
        await waitFor(() => evaluate(`document.getElementById('plan-select').value === ${JSON.stringify(value)}`), READY_TIMEOUT_MS, "o plano trocar");
      }
      await waitFor(loaded, READY_TIMEOUT_MS, "o plano carregar");
      await settleFrames();
      const { data } = await client.send("Page.captureScreenshot", { format: "png" });
      await writeFile(join(options.shots, `${name}.png`), Buffer.from(data, "base64"));
      shots.push(`${name}.png`);
      if (name === options.journey) journey = await runJourney(client, evaluate, settleFrames, value, options.shots);
    }
    process.stdout.write(`${JSON.stringify({ ok: true, shots, journey, console: consoleMessages })}\n`);
  } finally {
    await close();
  }
}

/** Jornada do modo Montagem no plano com trilhas: dica de cada papel, Alt+clique num bloco de música e o painel "Trecho". */
async function runJourney(client, evaluate, settleFrames, planValue, shotsDir) {
  const query = planValue === "" ? "" : `?plan=${encodeURIComponent(planValue)}`;
  const state = await evaluate(`fetch('/api/state${query}', { credentials: 'same-origin' }).then((response) => response.json())`);
  const plan = state.data.plan;
  const rect = await evaluate(`(() => { const r = document.getElementById('tl-canvas').getBoundingClientRect(); return { left: r.left, top: r.top, width: r.width, height: r.height }; })()`);
  const { positioned, byRole } = trackBlocks(plan);
  const mouse = (type, point, extra = {}) =>
    client.send("Input.dispatchMouseEvent", { type, x: point.x, y: point.y, button: "left", buttons: type === "mouseReleased" ? 0 : 1, clickCount: 1, ...extra });
  const hover = async (point) => {
    await client.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: point.x, y: point.y, button: "none", buttons: 0 });
    await settleFrames();
    return evaluate("(() => { const tip = document.getElementById('tl-tip'); return tip.hidden ? '' : tip.textContent; })()");
  };
  // Com as faixas da marca MovIA (linha de 24 px) as trilhas de papel podem ficar abaixo da área visível da timeline: antes de
  // apontar uma faixa, a jornada rola o `#tl-scroller` até ela (rolagem nativa, como o humano faria) e desconta a rolagem.
  const reveal = async (lane) => {
    const top = await evaluate(`(() => { const scroller = document.getElementById('tl-scroller');
      scroller.scrollTop = ${Math.max(0, lane.top - ROW_H)}; return scroller.scrollTop; })()`);
    await settleFrames();
    return top;
  };
  const tips = {};
  for (const [role] of ROLE_LANES) {
    const lane = positioned.find((item) => item.key === `role-${role}`);
    if (!lane) continue;
    const first = byRole.get(role)[0];
    tips[role] = await hover(centerOf(lane, first.block, rect, plan.duration_s, await reveal(lane)));
  }
  // Dica do bloco de áudio de um segmento com crossfade (primeiro com `crossfade_in_s`).
  const crossed = plan.segments.find((segment) => segment.crossfade_in_s);
  let crossfadeTip = null;
  if (crossed) {
    const lane = positioned.find((item) => item.key === "audio0");
    const block = [...lane.rows.keys()].find((item) => Math.abs(item[0] - crossed.audio_start_s) < 1e-6);
    crossfadeTip = await hover(centerOf(lane, block, rect, plan.duration_s, await reveal(lane)));
  }
  // Alt+clique no primeiro bloco de música: seleciona o intervalo exato dela e o painel lista a trilha.
  const musicLane = positioned.find((item) => item.key === "role-music");
  const music = byRole.get("music")[0];
  const point = centerOf(musicLane, music.block, rect, plan.duration_s, await reveal(musicLane));
  await mouse("mousePressed", point, { modifiers: ALT });
  await mouse("mouseReleased", point, { modifiers: ALT });
  await settleFrames();
  // O painel carrega a seleção pelo servidor: espera a seção "Trilhas" aparecer em vez de um tempo fixo.
  await waitFor(() => evaluate(`[...document.querySelectorAll('#panel-body h3')].some((node) => node.textContent.includes('Trilhas'))`), READY_TIMEOUT_MS, "o painel Trecho listar as trilhas");
  const panel = await evaluate(`(() => {
    const headings = [...document.querySelectorAll('#panel-body h3')].map((node) => node.textContent);
    return { headings, text: document.getElementById('panel-body').textContent };
  })()`);
  // Captura do painel "Trecho" depois do Alt+clique (A17): a seção "Trilhas" só é afirmada pelo DOM acima, a imagem é para o olho.
  const { data } = await client.send("Page.captureScreenshot", { format: "png" });
  await writeFile(join(shotsDir, "a17-painel-trilhas.png"), Buffer.from(data, "base64"));
  return { tips, crossfadeTip, panel, musicBlock: music.block, panelShot: "a17-painel-trilhas.png" };
}

main().catch((error) => {
  process.stdout.write(`${JSON.stringify({ ok: false, error: String(error.message ?? error) })}\n`);
  process.exit(1);
});
