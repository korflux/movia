// Roteiro de captura das imagens do README na interface de revisão real, chamado por `scripts/readme_media.py`.
//
// Uso: node scripts/readme_media.mjs --url <url com token> --out <pasta> [--chrome <caminho>]
// Saída: PNGs `montagem`, `trecho`, `aprovacao`, `fonte` e `vertical` em `--out`, os quadros do GIF em `--out/gif/`
// (`quadro-NNNN.png`) e `--out/gif/quadros.txt` no formato do demuxer concat do FFmpeg, com a duração real de cada
// quadro; em stdout, `{ok: true, shots, frames, retries, console}` ou `{ok: false, error}` com exit 1.
//
// Decisões:
// - A página é a real servida por `ui start`; nada é simulado. A jornada usa os atalhos e botões do humano (I e O,
//   setas, espaço, `#panel-toggle`, `#btn-approve`), e o diálogo de aprovação é só aberto e cancelado, nunca confirmado.
// - Chrome headless e CDP vêm de `tests/e2e/cdp.mjs`, a mesma base da sonda de layout.
// - Os quadros do GIF são capturas seguidas com o relógio real entre elas: a duração vai para `quadros.txt` e o GIF
//   anda na velocidade em que a interface respondeu, sem acelerar nem inventar quadro.

import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import process from "node:process";

import { DEFAULT_CHROME, READY_TIMEOUT_MS, openChrome, waitFor } from "../tests/e2e/cdp.mjs";

const WIDTH = 1440;
const HEIGHT = 900;
const PLACEHOLDER_TIMECODE = "00:00:00:00";
// Teclas usadas na jornada, com o `code` e o `keyCode` que o `keydown` real teria.
const KEYS = {
  " ": { code: "Space", keyCode: 32 },
  ArrowLeft: { code: "ArrowLeft", keyCode: 37 },
  ArrowRight: { code: "ArrowRight", keyCode: 39 },
  ArrowDown: { code: "ArrowDown", keyCode: 40 },
  Home: { code: "Home", keyCode: 36 },
  i: { code: "KeyI", keyCode: 73 },
  o: { code: "KeyO", keyCode: 79 },
  Escape: { code: "Escape", keyCode: 27 },
};

/** Lê `--nome valor` de argv; `--url` e `--out` são obrigatórios. */
function parseArguments(argv) {
  const values = { chrome: DEFAULT_CHROME };
  for (let index = 0; index < argv.length; index += 2) {
    const key = argv[index];
    if (!key.startsWith("--") || index + 1 >= argv.length) throw new Error(`argumento inválido: ${key}`);
    values[key.slice(2)] = argv[index + 1];
  }
  if (!values.url || !values.out) throw new Error("--url e --out são obrigatórios");
  return values;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// Erros e avisos do console vão para o relatório, de sucesso ou de falha, para nada sumir em silêncio.
const consoleMessages = [];

async function main() {
  const options = parseArguments(process.argv.slice(2));
  const gifDir = join(options.out, "gif");
  await mkdir(gifDir, { recursive: true });
  const { client, evaluate, close } = await openChrome(options.chrome);
  const shots = [];
  const frames = [];
  const retries = [];
  try {
    client.on("Runtime.consoleAPICalled", (event) => {
      if (event.type === "error" || event.type === "warning") {
        consoleMessages.push(`${event.type}: ${event.args.map((arg) => arg.value ?? arg.description).join(" ").slice(0, 300)}`);
      }
    });
    client.on("Runtime.exceptionThrown", (event) => consoleMessages.push(`exception: ${event.exceptionDetails.text}`));
    client.on("Log.entryAdded", (event) => {
      // O 401 de `/api/review/status` vem da espera da pré-carga (em `load`) consultando um vínculo já encerrado pela
      // página, não da interface; só ele fica de fora.
      const ownProbe = event.entry.url?.includes("/api/review/status") && event.entry.text.includes("401");
      if (!ownProbe && (event.entry.level === "error" || event.entry.level === "warning")) {
        consoleMessages.push(`${event.entry.level}: ${event.entry.text.slice(0, 300)}`);
      }
    });
    await client.send("Runtime.enable");
    await client.send("Log.enable");
    await client.send("Page.enable");
    await client.send("Emulation.setDeviceMetricsOverride", { width: WIDTH, height: HEIGHT, deviceScaleFactor: 1, mobile: false });

    const capture = async () => Buffer.from((await client.send("Page.captureScreenshot", { format: "png" })).data, "base64");
    const shot = async (name) => {
      await writeFile(join(options.out, `${name}.png`), await capture());
      shots.push(name);
    };
    const press = async (key, times = 1) => {
      const { code, keyCode } = KEYS[key];
      for (let count = 0; count < times; count += 1) {
        const base = { key, code, windowsVirtualKeyCode: keyCode, nativeVirtualKeyCode: keyCode };
        await client.send("Input.dispatchKeyEvent", { type: "keyDown", ...base, text: key.length === 1 ? key : undefined });
        await client.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
      }
    };
    // A imagem está pronta quando o indicador de carga sumiu e dois quadros de animação foram pintados.
    const settle = async (extraMs = 600) => {
      await waitFor(
        () => evaluate(`(() => { const s = document.getElementById('spinner'); return !s || s.hidden || getComputedStyle(s).display === 'none'; })()`),
        READY_TIMEOUT_MS * 3,
        "a imagem da revisão carregar",
      );
      await evaluate(`new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))`);
      await sleep(extraMs);
    };
    // Se o player mostrar "Não foi possível preparar a reprodução", usa o "Tentar de novo" da própria interface até
    // três vezes e registra cada tentativa em `retries`; se não resolver, interrompe a geração. Com cache frio o áudio
    // da revisão pode responder 500 na abertura (`.erros-encontrados/2026-11-19-audio-da-revisao-500-na-abertura-com-cache-frio.md`).
    const recover = async (step) => {
      const failed = () => evaluate(`!document.getElementById('player-error').hidden`);
      for (let attempt = 1; attempt <= 3; attempt += 1) {
        if (!(await failed())) return;
        retries.push(`${step} (${attempt})`);
        await evaluate(`document.getElementById('player-retry').click(); true`);
        await sleep(3000);
        await settle(1500);
      }
      if (await failed()) throw new Error(`o player não preparou a reprodução em ${step}`);
    };
    // Grava quadros do GIF por `durationMs`, cada um com o tempo real até o próximo.
    let last = null;
    const record = async (durationMs) => {
      const until = Date.now() + durationMs;
      do {
        const image = await capture();
        const now = Date.now();
        if (last) frames[frames.length - 1].duration = (now - last) / 1000;
        last = now;
        const name = `quadro-${String(frames.length + 1).padStart(4, "0")}.png`;
        await writeFile(join(gifDir, name), image);
        frames.push({ name, duration: 0.1 });
      } while (Date.now() < until);
    };
    const load = async (url) => {
      await client.send("Page.navigate", { url });
      await waitFor(
        () => evaluate(`(document.getElementById('tc-total')?.textContent ?? '${PLACEHOLDER_TIMECODE}') !== '${PLACEHOLDER_TIMECODE}'`),
        READY_TIMEOUT_MS,
        "a interface carregar o plano",
      );
      // Espera a pré-carga terminar (sem medição de ganho nem preparo pendentes e todos os trechos prontos), lendo o
      // mesmo `/api/review/status` que a página consulta: capturar com o cache frio expõe o 500 do áudio registrado
      // em `recover`, e a imagem tem de mostrar a revisão pronta.
      await waitFor(
        () => evaluate(`(async () => {
          const url = performance.getEntriesByType('resource').map((entry) => entry.name)
            .filter((name) => name.includes('/api/review/status')).at(-1);
          if (!url) return false;
          // Vínculo já encerrado pela página (401) ou resposta sem corpo: espera o próximo pedido dela.
          const response = await fetch(url);
          if (!response.ok) return false;
          const status = (await response.json()).data;
          return !status.measuring && !status.preparing && status.total > 0 && status.ready === status.total;
        })()`),
        180_000,
        "a pré-carga da revisão terminar",
      );
      await settle(1500);
    };
    const panelOpen = (wanted) =>
      evaluate(`(() => {
        const toggle = document.getElementById('panel-toggle');
        if ((toggle.getAttribute('aria-expanded') === 'true') !== ${wanted}) toggle.click();
        return true;
      })()`);

    await load(options.url);
    await panelOpen(false);
    await evaluate(`document.getElementById('tl-canvas').focus?.(); document.activeElement?.blur?.(); true`);

    // 1. Montagem: o título do primeiro trecho na tela (1,6 s), painel fechado.
    await press("Home");
    await press("ArrowRight", 48);
    await settle();
    await recover("montagem");
    await shot("montagem");

    // 2. GIF, parte 1: reprodução do início, passando pelo corte para o b-roll.
    await press("Home");
    await settle();
    await recover("início do GIF");
    await record(800);
    await press(" ");
    await record(6500);
    await press(" ");
    await settle(300);

    // 3. Trecho: seleção do terceiro segmento por I e O, com o painel "Trecho" e o "Copiar para IA".
    await press("Home");
    await press("ArrowDown", 2);
    await settle(300);
    await recover("trecho");
    await record(700);
    await press("i");
    await press("ArrowDown");
    await press("ArrowLeft");
    await press("o");
    await settle(300);
    await record(900);
    await panelOpen(true);
    await settle(400);
    await record(2200);
    await shot("trecho");

    // 4. Aprovação: o diálogo do botão "Aprovar esta versão" aberto e cancelado, sem gravar nada.
    await evaluate(`document.getElementById('btn-approve').click(); true`);
    await waitFor(() => evaluate(`document.getElementById('approve-dialog').open`), READY_TIMEOUT_MS, "o diálogo de aprovação abrir");
    await settle(400);
    await record(2600);
    await shot("aprovacao");
    await evaluate(`document.getElementById('approve-cancel').click(); true`);
    await record(500);

    // 5. Fonte: a fonte `fala` inteira, com o uso dela na montagem (claro: usado; escuro: descartado).
    const mode = (value) => evaluate(`document.querySelector('#mode-group input[value=${value}]').click(); true`);
    await panelOpen(false);
    await mode("source");
    await waitFor(() => evaluate(`document.querySelector('#source-list button') !== null`), READY_TIMEOUT_MS, "a lista de fontes");
    await evaluate(`document.querySelector('#source-list button').click(); true`);
    await settle(1500);
    await press("ArrowDown", 2);
    await settle(1500);
    await shot("fonte");

    // 6. Vertical: o plano `shorts` (9:16) pelo seletor de planos, numa página recarregada na Montagem. Trocar de plano
    // no fim da jornada longa deixava o player em erro com cache frio (ver o registro citado em `recover`).
    await mode("assembly");
    await load(options.url);
    await evaluate(`(() => {
      const select = document.getElementById('plan-select');
      select.value = [...select.options].find((option) => option.textContent.includes('shorts')).value;
      select.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    })()`);
    await sleep(1500);
    await waitFor(
      () => evaluate(`document.documentElement.dataset.mode === 'assembly' && document.getElementById('tc-total').textContent !== '${PLACEHOLDER_TIMECODE}'`),
      READY_TIMEOUT_MS,
      "o plano shorts carregar na Montagem",
    );
    await settle(1500);
    await press("Home");
    await press("ArrowRight", 45);
    await settle(1200);
    await recover("vertical");
    await shot("vertical");

    const list = frames.map((frame) => `file '${frame.name}'\nduration ${frame.duration.toFixed(3)}`).join("\n");
    // O demuxer concat ignora a duração do último arquivo sem repeti-lo.
    await writeFile(join(gifDir, "quadros.txt"), `${list}\nfile '${frames.at(-1).name}'\n`);
    process.stdout.write(`${JSON.stringify({ ok: true, shots, frames: frames.length, retries, console: consoleMessages })}\n`);
  } finally {
    await close();
  }
}

main().catch((error) => {
  process.stdout.write(`${JSON.stringify({ ok: false, error: String(error.message ?? error), console: consoleMessages })}\n`);
  process.exit(1);
});
