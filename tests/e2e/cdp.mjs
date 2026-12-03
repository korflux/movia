// Cliente mínimo do Chrome DevTools Protocol (CDP) para abrir a interface de revisão real no Chrome headless.
//
// Consumidores: `tests/e2e/layout_probe.mjs` (sonda de layout de `tests/test_ui_layout.py`) e `scripts/readme_media.mjs`
// (capturas e GIF do README). Fonte única do lançamento do Chrome, do cliente CDP e da espera com prazo.
//
// Decisões:
// - Sem dependência nova: o Chrome vem do caminho informado (padrão: instalação do Windows) e o CDP usa o WebSocket
//   global do Node 24; o perfil é um diretório temporário descartado ao fim.
// - `close()` só encerra o Chrome que `openChrome` iniciou (`Browser.close` e, no limite, o filho direto); nunca o servidor.

import { spawn } from "node:child_process";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import process from "node:process";

// Instalação padrão do Chrome por sistema; `--chrome` (ou o parâmetro de `openChrome`) troca o executável.
const CHROME_BY_PLATFORM = {
  win32: "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
  darwin: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  linux: "/usr/bin/google-chrome",
};
export const DEFAULT_CHROME = CHROME_BY_PLATFORM[process.platform] ?? CHROME_BY_PLATFORM.linux;
export const READY_TIMEOUT_MS = 20_000;
const POLL_MS = 100;

/** Espera `check()` devolver verdadeiro até o prazo; devolve o último valor. */
export async function waitFor(check, timeoutMs, description) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = await check();
    if (value) return value;
    if (Date.now() > deadline) throw new Error(`tempo esgotado: ${description}`);
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
  }
}

/** Cliente CDP mínimo sobre o WebSocket global: `send(method, params)` devolve o `result` da resposta e `on` assina eventos. */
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

/**
 * Inicia o Chrome headless com perfil temporário e conecta o CDP à primeira página.
 * Devolve `{ client, evaluate, close }`: `evaluate(expression)` roda na página com `await` e devolve o valor;
 * `close()` fecha o Chrome iniciado aqui e apaga o perfil. Em falha antes de devolver, o Chrome já sai encerrado.
 */
export async function openChrome(chromePath = DEFAULT_CHROME) {
  const profile = await mkdtemp(join(tmpdir(), "movia-chrome-"));
  const chrome = spawn(
    chromePath,
    [
      "--headless=new",
      "--remote-debugging-port=0",
      `--user-data-dir=${profile}`,
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-extensions",
      "about:blank",
    ],
    { stdio: "ignore", windowsHide: true },
  );
  let client = null;
  const close = async () => {
    try {
      if (client) {
        await client.send("Browser.close").catch(() => {});
        client.close();
      }
    } catch {
      // O Chrome já fechou; o filho direto é encerrado abaixo.
    }
    await new Promise((resolve) => {
      if (chrome.exitCode !== null) return resolve();
      const timer = setTimeout(() => {
        chrome.kill();
        resolve();
      }, 5_000);
      chrome.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
    await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }).catch(() => {});
  };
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
  } catch (error) {
    await close();
    throw error;
  }
  const evaluate = async (expression) => {
    const { result, exceptionDetails } = await client.send("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (exceptionDetails) throw new Error(`erro na página: ${exceptionDetails.text}`);
    return result.value;
  };
  return { client, evaluate, close };
}
