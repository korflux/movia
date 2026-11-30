// Sonda do aviso de cor aproximada da revisão (phase 21, A14): abre a página real no Chrome headless por CDP, mede o
// `#color-notice` e o pixel central do `<video>` em `1/2` e em `full`.
//
// Uso: node color_probe.mjs --url <url com token> --shots <pasta> [--chrome <caminho>]
// Saída: um objeto JSON em stdout, `{ok: true, half: {...}, full: {...}, console: [...]}`, ou `ok: false` com `error` e
// exit 1. Grava `a14-fracao.png` e `a14-full.png` em `--shots`.
//
// Decisões:
// - Reaproveita `cdp.mjs` (Chrome, CDP e espera com prazo); o servidor é de quem chama (`ui start`/`ui stop` do mesmo
//   trabalho, E4). O seletor de resolução é o do próprio usuário: o rádio `#res-group input[value=...]`.
// - O pixel vem de `drawImage` do `<video>` num canvas (o vídeo é MSE do mesmo servidor, então o canvas não fica
//   contaminado). Cada medida espera o `videoWidth` da resolução pedida, para não ler o quadro da resolução anterior.

import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import process from "node:process";

import { DEFAULT_CHROME, openChrome, waitFor } from "./cdp.mjs";

const TIMEOUT_MS = 60_000;

/** Lê `--nome valor` de argv. */
function parseArguments(argv) {
  const values = { chrome: DEFAULT_CHROME };
  for (let index = 0; index < argv.length; index += 2) {
    const key = argv[index];
    if (!key.startsWith("--") || index + 1 >= argv.length) throw new Error(`argumento inválido: ${key}`);
    values[key.slice(2)] = argv[index + 1];
  }
  if (!values.url || !values.shots) throw new Error("--url e --shots são obrigatórios");
  return values;
}

/** O que a página mostra do aviso e do quadro neste instante. */
const SNAPSHOT = `(() => {
  const notice = document.getElementById('color-notice');
  const video = document.getElementById('video');
  const rect = notice.getBoundingClientRect();
  const canvas = document.createElement('canvas');
  canvas.width = video.videoWidth; canvas.height = video.videoHeight;
  const context = canvas.getContext('2d');
  context.drawImage(video, 0, 0);
  const pixel = context.getImageData(Math.floor(canvas.width / 2), Math.floor(canvas.height / 2), 1, 1).data;
  return {
    resolution: document.querySelector('#res-group input:checked')?.value ?? null,
    noticeHidden: notice.hidden,
    noticeVisible: !notice.hidden && rect.width > 0 && rect.height > 0 && getComputedStyle(notice).display !== 'none',
    noticeText: notice.textContent.replace(/\\s+/g, ' ').trim(),
    noticeRole: notice.getAttribute('role'),
    noticeLive: notice.getAttribute('aria-live'),
    videoWidth: video.videoWidth,
    readyState: video.readyState,
    pixel: [pixel[0], pixel[1], pixel[2]],
  };
})()`;

async function main() {
  const options = parseArguments(process.argv.slice(2));
  await mkdir(options.shots, { recursive: true });
  const browser = await openChrome(options.chrome);
  try {
    const { client, evaluate } = browser;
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
    await waitFor(() => evaluate(`document.querySelectorAll('#res-group input').length >= 2`), TIMEOUT_MS, "o seletor de resolução");

    /** Escolhe a resolução como o usuário e espera um quadro dela (largura do vídeo diferente da anterior e legível). */
    const measure = async (resolution, previousWidth) => {
      await evaluate(`(() => { const input = document.querySelector('#res-group input[value="${resolution}"]');
        if (!input.checked) input.click(); })()`);
      await waitFor(
        () => evaluate(`(() => { const v = document.getElementById('video');
          return document.querySelector('#res-group input:checked').value === '${resolution}'
            && v.readyState >= 2 && v.videoWidth > 0 && v.videoWidth !== ${previousWidth}; })()`),
        TIMEOUT_MS, `o quadro de ${resolution}`,
      );
      return evaluate(SNAPSHOT);
    };

    const half = await measure("1/2", 0);
    const halfShot = (await client.send("Page.captureScreenshot", { format: "png" })).data;
    await writeFile(join(options.shots, "a14-fracao.png"), Buffer.from(halfShot, "base64"));
    const full = await measure("full", half.videoWidth);
    const fullShot = (await client.send("Page.captureScreenshot", { format: "png" })).data;
    await writeFile(join(options.shots, "a14-full.png"), Buffer.from(fullShot, "base64"));
    process.stdout.write(JSON.stringify({ ok: true, half, full, console: consoleMessages }));
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  process.stdout.write(JSON.stringify({ ok: false, error: String(error?.message ?? error) }));
  process.exit(1);
});
