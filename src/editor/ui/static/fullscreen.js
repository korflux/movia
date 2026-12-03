// Tela cheia do palco (P8 de docs/design/adicoes.md, telas A12 e A13): o botão do transporte e a tecla F (shortcuts.js)
// põem só o `#stage` em tela cheia pela API do navegador; Esc (do próprio navegador) ou F saem.
//
// Na tela cheia ficam a imagem, o transporte de sempre (o mesmo elemento, reposicionado pelo CSS) e duas faixas só dela:
// no topo o trabalho, o plano, a proporção e o selo da versão; na base a barra da montagem (cortes, trecho de I a O e
// cursor), onde clique e arraste movem o cursor como na timeline (`player.scrubTo`). Reproduzindo, depois de `IDLE_MS`
// sem mexer o mouse, `.fs-idle` esconde as faixas e o ponteiro; pausado, elas ficam. Nada aqui muda o estado da revisão:
// o cursor, a seleção e o modo são os de `store.js`, então ao sair a timeline já está no mesmo quadro.
//
// Limitação: toast, faixa de erro geral e rodapé (sonoridade, cor aproximada) ficam fora do `#stage` e não aparecem na
// tela cheia; o erro do player, que fica dentro dele, aparece.

import * as player from "./player.js";
import { activeSource, cutPoints, duration, fps, hasContext, on, state } from "./store.js";
import { timecode } from "./timecode.js";
import { toast } from "./status.js";

const IDLE_MS = 2000; // mouse parado durante a reprodução até as faixas sumirem
const HINT_MS = 3000; // aviso "Esc ou F para sair" ao entrar

const dom = {
  stage: document.getElementById("stage"),
  button: document.getElementById("btn-fullscreen"),
  icon: document.getElementById("fullscreen-icon"),
  exit: document.getElementById("fs-exit"),
  title: document.getElementById("fs-title"),
  meta: document.getElementById("fs-meta"),
  seal: document.getElementById("fs-seal"),
  hint: document.getElementById("fs-hint"),
  bar: document.getElementById("fs-bar"),
  cuts: document.getElementById("fs-cuts"),
  sel: document.getElementById("fs-sel"),
  done: document.getElementById("fs-done"),
  knob: document.getElementById("fs-knob"),
  hover: document.getElementById("fs-hover"),
  sealLabels: document.querySelectorAll("#version-seal .seal-label"),
};

let idleTimer = 0;
let hintTimer = 0;
let dragging = false;

/** O palco está em tela cheia nesta página. */
export function isFullscreen() {
  return document.fullscreenElement === dom.stage;
}

/** Entra ou sai da tela cheia do palco; uma recusa do navegador deixa a tela como estava e avisa pelo toast. */
export async function toggleFullscreen() {
  if (isFullscreen()) {
    await document.exitFullscreen().catch(() => {});
    return;
  }
  if (typeof dom.stage.requestFullscreen !== "function") {
    toast("Este navegador não permite tela cheia.");
    return;
  }
  try {
    await dom.stage.requestFullscreen({ navigationUI: "hide" });
  } catch {
    toast("O navegador recusou a tela cheia.");
  }
}

// --- Faixa do topo ---

/** Trabalho e plano, proporção (ou a fonte aberta, no modo Fonte) e o rótulo visível do selo da versão. */
function renderHeader() {
  dom.title.textContent = `${state.workdirName || "Editor"} / ${state.planName ?? "Raiz"}`;
  let meta = "";
  if (state.mode === "source") {
    const source = activeSource();
    if (source) meta = `Fonte · ${source.id}`;
  } else if (state.plan?.profile) {
    const { aspect_ratio: ratio, full_width: width, full_height: height } = state.plan.profile;
    meta = `${ratio} · ${width}×${height}`;
  }
  dom.meta.textContent = meta;
  // O selo da barra superior mostra um rótulo por vez, escolhido pelo CSS; a tela cheia repete o que estiver visível.
  const visible = [...dom.sealLabels].find((label) => !label.hidden && getComputedStyle(label).display !== "none");
  dom.seal.textContent = visible?.textContent.trim() ?? "";
}

// --- Barra da montagem ---

function percent(seconds) {
  const total = duration();
  return total > 0 ? `${(Math.min(Math.max(seconds / total, 0), 1) * 100).toFixed(4)}%` : "0%";
}

/** Marcas dos cortes do contexto (início de cada segmento, ou bordas dos trechos usados no modo Fonte). */
function renderCuts() {
  const marks = cutPoints()
    .filter((point) => point > 0)
    .map((point) => {
      const mark = document.createElement("i");
      mark.style.left = percent(point);
      return mark;
    });
  dom.cuts.replaceChildren(...marks);
}

/** Cursor, parte já reproduzida e trecho de I a O (só uma marca vira um traço fino nela). */
function renderPosition() {
  const at = percent(state.cursor);
  dom.done.style.width = at;
  dom.knob.style.left = at;
  const { start, end } = state.marks;
  if (start === null && end === null) {
    dom.sel.hidden = true;
    return;
  }
  const from = start ?? end;
  const to = end ?? start;
  dom.sel.hidden = false;
  dom.sel.style.left = percent(from);
  dom.sel.style.width = `calc(${percent(to)} - ${percent(from)})`;
}

function renderBar() {
  renderCuts();
  renderPosition();
}

/** Instante da montagem (ou da fonte) sob o ponteiro na barra, de 0 à duração. */
function timeAt(clientX) {
  const rect = dom.bar.getBoundingClientRect();
  const fraction = rect.width > 0 ? Math.min(Math.max((clientX - rect.left) / rect.width, 0), 1) : 0;
  return fraction * duration();
}

/** Dica sobre a barra: timecode do ponto e, na Montagem, o segmento dele. */
function showHover(clientX) {
  const t = timeAt(clientX);
  let text = timecode(t, fps());
  if (state.mode === "assembly") {
    const segment = state.plan?.segments.find((item) => t >= item.start_s - 1e-6 && t < item.end_s - 1e-6);
    if (segment) text += ` · ${segment.index} · ${segment.source_id}`;
  }
  dom.hover.textContent = text;
  dom.hover.style.left = percent(t);
  dom.hover.hidden = false;
}

dom.bar.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || !hasContext()) return;
  event.preventDefault();
  dragging = true;
  dom.bar.setPointerCapture(event.pointerId);
  player.scrubTo(timeAt(event.clientX));
});
dom.bar.addEventListener("pointermove", (event) => {
  showHover(event.clientX);
  if (dragging) player.scrubTo(timeAt(event.clientX));
});
const endDrag = () => {
  dragging = false;
};
dom.bar.addEventListener("pointerup", endDrag);
dom.bar.addEventListener("pointercancel", endDrag);
dom.bar.addEventListener("pointerleave", () => {
  if (!dragging) dom.hover.hidden = true;
});

// --- Faixas que somem com o mouse parado ---

/** Mostra as faixas e, se estiver reproduzindo, agenda escondê-las depois de `IDLE_MS` sem movimento. */
function wake() {
  dom.stage.classList.remove("fs-idle");
  clearTimeout(idleTimer);
  if (isFullscreen() && state.playing) {
    idleTimer = setTimeout(() => dom.stage.classList.add("fs-idle"), IDLE_MS);
  }
}

function showHint() {
  const key = (text) => {
    const node = document.createElement("kbd");
    node.className = "kbd";
    node.textContent = text;
    return node;
  };
  dom.hint.replaceChildren("Tela cheia · ", key("Esc"), " ou ", key("F"), " para sair");
  clearTimeout(hintTimer);
  hintTimer = setTimeout(() => dom.hint.replaceChildren(), HINT_MS);
}

function onFullscreenChange() {
  const active = isFullscreen();
  const label = active ? "Sair da tela cheia (F)" : "Tela cheia (F)";
  dom.button.setAttribute("aria-label", label);
  dom.button.title = label;
  dom.icon.setAttribute("href", active ? "#i-fullscreen-exit" : "#i-fullscreen");
  dom.hover.hidden = true;
  dragging = false;
  if (active) {
    renderHeader();
    renderBar();
    showHint();
    wake();
  } else {
    clearTimeout(idleTimer);
    clearTimeout(hintTimer);
    dom.hint.replaceChildren();
    dom.stage.classList.remove("fs-idle");
  }
}

document.addEventListener("fullscreenchange", onFullscreenChange);
dom.button.addEventListener("click", () => void toggleFullscreen());
dom.exit.addEventListener("click", () => void toggleFullscreen());
dom.stage.addEventListener("pointermove", wake);
dom.stage.addEventListener("pointerdown", wake);
document.addEventListener("keydown", () => {
  if (isFullscreen()) wake();
});

// O estado é o da revisão: só redesenha enquanto a tela cheia está aberta (ao entrar, tudo é desenhado de uma vez).
const whenFullscreen = (render) => () => {
  if (isFullscreen()) render();
};
on("cursor", whenFullscreen(renderPosition));
on("selection", whenFullscreen(renderPosition));
on("plan", whenFullscreen(() => (renderHeader(), renderBar())));
on("context", whenFullscreen(() => (renderHeader(), renderBar())));
on("status", whenFullscreen(renderHeader));
on("plans", whenFullscreen(renderHeader));
on("play", whenFullscreen(wake));
