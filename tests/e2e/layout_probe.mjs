// Sonda de layout da interface de revisão: abre a página real no Chrome headless por CDP, fixa a largura da
// janela e o estado do painel "Trecho", e imprime em JSON onde ficam o transporte, o tempo total e o painel.
//
// Uso: node layout_probe.mjs --url <url com token> --cases <largura:open|closed,...> [--height <px>]
//        [--chrome <caminho>] [--shots <pasta>]
// Saída: um objeto JSON em stdout, `{ok: true, cases: [...], console: [...]}` com as medidas de cada caso (transporte,
// painel, palco, timeline e a proporção de `<html data-aspect>`) e os
// erros e avisos do console, ou `ok: false` com `error` e exit 1. Com `--shots`, cada caso grava `<largura>-<estado>.png` na pasta.
//
// Decisões:
// - Sem dependência nova: Chrome headless e cliente CDP vêm de `tests/e2e/cdp.mjs` (`--chrome` troca o executável).
// - Todos os casos rodam na mesma página e na mesma sessão: o servidor aceita só 2 sessões simultâneas (120 s), então
//   uma execução por caso esgotaria o limite. O layout reage ao redimensionamento, como no uso real.
// - A página é a real (`/static/app.css` e `app.js` servidos pelo `ui start`): o que se mede é o layout que o
//   humano vê, não um HTML de teste. O painel é aberto ou fechado pelo botão real `#panel-toggle`.
// - "Visível" não é "tem retângulo": cada controle do transporte é testado com `elementFromPoint` no centro e na
//   borda direita, o que acusa tanto o painel por cima quanto o corte pela borda da janela.
// - Só encerra o Chrome que ele mesmo iniciou (`close()` de `cdp.mjs`); nunca o servidor.

import { writeFile } from "node:fs/promises";
import { join } from "node:path";
import process from "node:process";

import { DEFAULT_CHROME, READY_TIMEOUT_MS, openChrome, waitFor } from "./cdp.mjs";

const PLACEHOLDER_TIMECODE = "00:00:00:00";

/** Lê `--nome valor` de argv e expande `--cases` em `[{ width, panel }]`; o resto tem padrão. */
function parseArguments(argv) {
  const values = { height: "720", chrome: DEFAULT_CHROME };
  for (let index = 0; index < argv.length; index += 2) {
    const key = argv[index];
    if (!key.startsWith("--") || index + 1 >= argv.length) throw new Error(`argumento inválido: ${key}`);
    values[key.slice(2)] = argv[index + 1];
  }
  if (!values.url || !values.cases) throw new Error("--url e --cases são obrigatórios");
  const cases = values.cases.split(",").map((item) => {
    const [width, panel] = item.split(":");
    if (!Number.isInteger(Number(width)) || !["open", "closed"].includes(panel)) {
      throw new Error(`caso inválido: ${item} (use <largura>:open|closed)`);
    }
    return { width: Number(width), panel };
  });
  return { ...values, cases, height: Number(values.height) };
}

/** Medição executada na página: retângulos do transporte, do painel e a visibilidade real de cada controle. */
const MEASURE = `(() => {
  const rectOf = (element) => {
    const r = element.getBoundingClientRect();
    return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
  };
  const reachable = (element) => {
    // O ponto central e o da borda direita precisam cair no próprio controle: painel por cima ou corte pela janela falham aqui.
    const r = element.getBoundingClientRect();
    const y = r.top + r.height / 2;
    return [r.left + r.width / 2, r.right - 1].every((x) => {
      if (x < 0 || x >= window.innerWidth || y < 0 || y >= window.innerHeight) return false;
      const hit = document.elementFromPoint(x, y);
      return hit !== null && element.contains(hit);
    });
  };
  const transport = document.getElementById('transport');
  const tcTotal = document.getElementById('tc-total');
  const panel = document.getElementById('panel');
  const panelShown = getComputedStyle(panel).display !== 'none';
  const controls = {};
  for (const element of transport.querySelectorAll('[id]')) {
    if (!(element instanceof HTMLElement)) continue;
    if (getComputedStyle(element).display === 'none' || element.hidden) continue;
    controls[element.id] = { rect: rectOf(element), reachable: reachable(element) };
  }
  return {
    viewport: { width: window.innerWidth, height: window.innerHeight },
    pageScrollWidth: document.documentElement.scrollWidth,
    panelAttribute: document.getElementById('app').dataset.panel,
    panel: panelShown ? rectOf(panel) : null,
    aspect: document.documentElement.dataset.aspect ?? null,
    stage: rectOf(document.getElementById('stage')),
    timeline: rectOf(document.getElementById('timeline')),
    transport: rectOf(transport),
    transportOverflows: transport.scrollWidth > transport.clientWidth,
    tcTotalText: tcTotal.textContent,
    tcTotalReachable: reachable(tcTotal),
    controls,
    unreachable: Object.entries(controls).filter(([, value]) => !value.reachable).map(([id]) => id),
  };
})()`;

async function main() {
  const options = parseArguments(process.argv.slice(2));
  const { client, evaluate, close } = await openChrome(options.chrome);
  try {
    // Console: erro e aviso de qualquer origem (script, rede, CSP) entram em `console`, que a prova espera vazio.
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
    await client.send("Page.navigate", { url: options.url });
    // O app termina de carregar quando o tempo total deixa o valor inicial do HTML (o plano do trabalho tem duração).
    await waitFor(
      () => evaluate(`(document.getElementById('tc-total')?.textContent ?? '${PLACEHOLDER_TIMECODE}') !== '${PLACEHOLDER_TIMECODE}'`),
      READY_TIMEOUT_MS,
      "a interface carregar o plano",
    );
    const cases = [];
    for (const { width, panel } of options.cases) {
      await client.send("Emulation.setDeviceMetricsOverride", { width, height: options.height, deviceScaleFactor: 1, mobile: false });
      const isOpen = await evaluate(`document.getElementById('panel-toggle').getAttribute('aria-expanded') === 'true'`);
      if (isOpen !== (panel === "open")) {
        await evaluate(`document.getElementById('panel-toggle').click()`);
        await waitFor(
          () => evaluate(`document.getElementById('app').dataset.panel === '${panel}'`),
          READY_TIMEOUT_MS,
          "o painel mudar de estado",
        );
      }
      // Dois quadros de animação: o layout do estado novo já foi calculado e pintado.
      await evaluate(`new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))`);
      const measured = await evaluate(MEASURE);
      if (options.shots) {
        const { data } = await client.send("Page.captureScreenshot", { format: "png" });
        await writeFile(join(options.shots, `${width}-${panel}.png`), Buffer.from(data, "base64"));
      }
      cases.push({ requested: { width, panel }, ...measured });
    }
    process.stdout.write(`${JSON.stringify({ ok: true, cases, console: consoleMessages })}\n`);
  } finally {
    await close();
  }
}

main().catch((error) => {
  process.stdout.write(`${JSON.stringify({ ok: false, error: String(error.message ?? error) })}\n`);
  process.exit(1);
});
