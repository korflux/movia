// Menu do botão direito da timeline (P3 e P5, A04 e A05): excluir ou alterar um item, o quadro do cursor ou o trecho.
//
// Abre sobre o ponto clicado (ou sob o cursor, pelo teclado: tecla Menu ou Shift+F10 no canvas). Cada alvo tem "Excluir" e
// "Alterar…"; "Alterar…" troca o menu por um campo para escrever o que mudar, e Enter adiciona o pedido à lista
// (`requests.js`). Na Montagem os alvos são o bloco sob o ponteiro (segmento, áudio, camada, legenda ou trilha), o quadro
// do cursor e a seleção I a O; no modo Fonte são o quadro e o trecho do bruto, e o texto copiado diz onde eles aparecem na
// montagem. Teclado: setas movem entre as opções, Esc fecha (ou volta do campo ao menu) e o foco retorna ao canvas.

import { openCaptionEditor } from "./caption-edit.js";
import { addRequest } from "./requests.js";
import * as selection from "./selection.js";
import { activeSource, fps, state } from "./store.js";
import { timecode } from "./timecode.js";

const NOTE_MAX_CHARS = 300; // `REQUEST_NOTE_MAX_CHARS` de `ui/limits.py`

let menu = null; // { node, returnFocus }

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/** Segmento da montagem cujo vídeo está em `seconds` (o que o quadro do cursor mostra), ou `null`. */
function segmentAt(seconds) {
  return state.plan?.segments.find((segment) => seconds >= segment.start_s - 1e-6 && seconds < segment.end_s - 1e-6) ?? null;
}

/** Os alvos do menu no contexto atual: `{ label, summary, payload, detail, marker, select? }` por alvo disponível. */
function targets(block) {
  const rate = fps();
  const tc = (seconds) => timecode(seconds, rate);
  const list = [];
  if (state.mode === "assembly") {
    if (block?.ref) {
      // O texto entre aspas só para o que tem texto (legenda e letreiro), como em A04: legenda 3 · "Agora a parte boa".
      const text = block.ref.text ? ` · "${block.ref.text}"` : "";
      list.push({
        key: "item",
        label: "Item",
        summary: `${block.name}${text}`,
        payload: { target: "item", kind: block.ref.kind, index: block.ref.index },
        detail: `${block.name}${text} · ${tc(block.start)} → ${tc(block.end)}`,
        marker: { type: "item", kind: block.ref.kind, index: block.ref.index },
        select: [block.select[0], block.select[1]],
        caption: block.ref.kind === "caption" ? block.ref.index : null,
      });
    }
    const cursor = state.cursor;
    const segment = segmentAt(cursor);
    const where = segment ? ` · segmento ${segment.index}` : "";
    list.push({
      key: "frame",
      label: "Quadro",
      summary: `${tc(cursor)}${where}`,
      payload: { target: "frame", t: cursor },
      detail: `${tc(cursor)}${where}`,
      marker: { type: "frame", t: cursor },
    });
    if (state.selection) {
      const { start, end } = state.selection;
      list.push({
        key: "range",
        label: "Trecho",
        summary: `${tc(start)} → ${tc(end)}`,
        payload: { target: "range", start, end },
        detail: `${tc(start)} → ${tc(end)}`,
        marker: { type: "range", start, end },
      });
    }
    return list;
  }
  const source = activeSource();
  if (source === null) return list;
  const sourceRate = source.frame_rate;
  const stc = (seconds) => timecode(seconds, sourceRate);
  list.push({
    key: "frame",
    label: "Quadro da fonte",
    summary: `${source.id} · ${stc(state.cursor)}`,
    payload: { target: "source_frame", source_id: source.id, t: state.cursor },
    detail: `fonte "${source.id}" · ${stc(state.cursor)}`,
    marker: { type: "frame", t: state.cursor, sourceId: source.id },
  });
  if (state.selection) {
    const { start, end } = state.selection;
    list.push({
      key: "range",
      label: "Trecho da fonte",
      summary: `${stc(start)} → ${stc(end)}`,
      payload: { target: "source_range", source_id: source.id, start, end },
      detail: `fonte "${source.id}" · ${stc(start)} → ${stc(end)}`,
      marker: { type: "range", start, end, sourceId: source.id },
    });
  }
  return list;
}

export function closeMenu({ restoreFocus = true } = {}) {
  if (menu === null) return;
  const { node, returnFocus, onClose } = menu;
  menu = null;
  node.remove();
  onClose?.(); // a confirmação da caixa (P2) solta a mudança em curso também quando fecha por Esc ou clique fora
  document.removeEventListener("pointerdown", onOutside, true);
  window.removeEventListener("blur", onBlur);
  if (restoreFocus) returnFocus?.focus?.({ preventScroll: true });
}

function onOutside(event) {
  if (menu !== null && !menu.node.contains(event.target)) closeMenu({ restoreFocus: false });
}

function onBlur() {
  closeMenu({ restoreFocus: false });
}

/** Itens focáveis do menu, na ordem visual (para as setas). */
function menuItems() {
  return [...menu.node.querySelectorAll("[role='menuitem']:not(:disabled)")];
}

function onMenuKey(event) {
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    closeMenu();
    return;
  }
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
  event.preventDefault();
  const items = menuItems();
  const index = items.indexOf(document.activeElement);
  const next = event.key === "ArrowDown" ? (index + 1) % items.length : (index - 1 + items.length) % items.length;
  items[next]?.focus();
}

function menuButton(className, text, onClick) {
  const button = element("button", `ctx-item ${className}`, text);
  button.type = "button";
  button.setAttribute("role", "menuitem");
  button.addEventListener("click", onClick);
  return button;
}

/** Corpo do menu com os alvos; "Alterar…" troca o corpo pelo campo do pedido. */
function renderTargets(list) {
  const body = [];
  for (const target of list) {
    const head = element("div", "ctx-head");
    head.append(element("span", "ctx-label", target.label), element("span", "ctx-summary", target.summary));
    if (target.caption) {
      // P7: o texto da legenda se corrige na hora, sem passar pela IA ("Editar texto" acima de Excluir e Alterar).
      const { anchor: { left, top }, returnFocus } = menu;
      body.push(head, menuButton("ctx-edit", "Editar texto", () => {
        closeMenu({ restoreFocus: false });
        openCaptionEditor(target.caption, { clientX: left, clientY: top, returnFocus });
      }));
    }
    const row = element("div", "ctx-row");
    row.append(
      menuButton("ctx-delete", "Excluir", () => {
        addRequest({ payload: { action: "delete", ...target.payload }, detail: target.detail, marker: target.marker });
        closeMenu();
      }),
      menuButton("ctx-change", "Alterar…", () => renderNote(target)),
    );
    body.push(...(target.caption ? [] : [head]), row);
  }
  if (state.mode === "assembly" && !list.some((target) => target.key === "range")) {
    const head = element("div", "ctx-head is-off");
    head.append(element("span", "ctx-label", "Trecho"), element("span", "ctx-summary", "sem seleção · marque com I e O"));
    body.push(head);
  }
  const item = list.find((target) => target.select);
  if (item) {
    body.push(element("div", "ctx-sep"));
    body.push(menuButton("ctx-extra", "Selecionar o intervalo do item", () => {
      selection.selectRange(item.select[0], item.select[1], { exact: true });
      closeMenu();
    }));
  }
  menu.node.replaceChildren(...body);
  menuItems()[0]?.focus();
}

/** Campo do "Alterar…" (P5): o que mudar, escrito na hora; Enter adiciona à lista, Esc volta ao menu. */
function renderNote(target) {
  const label = element("label", "ctx-note-label", `Alterar ${target.label.toLowerCase()}: o que mudar?`);
  const input = element("input", "ctx-note");
  input.type = "text";
  input.maxLength = NOTE_MAX_CHARS;
  input.autocomplete = "off";
  input.id = "ctx-note-input";
  label.htmlFor = input.id;
  const hint = element("p", "ctx-note-hint", "Enter adiciona aos pedidos · Esc volta");
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      const note = input.value.trim();
      if (!note) return;
      addRequest({ payload: { action: "change", ...target.payload, note }, detail: target.detail, marker: target.marker });
      closeMenu();
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      renderTargets(menu.list);
    }
  });
  menu.node.replaceChildren(element("p", "ctx-note-target", target.detail), label, input, hint);
  input.focus();
}

/**
 * Abre o menu em `(clientX, clientY)` para o bloco sob o ponteiro (`block`, ou `null`: só quadro e trecho). `returnFocus`
 * recebe o foco ao fechar (o canvas da timeline).
 */
export function openMenu({ clientX, clientY, block = null, returnFocus = null }) {
  closeMenu({ restoreFocus: false });
  if (!state.plan) return;
  const list = targets(block);
  if (list.length === 0) return;
  const node = element("div", "ctx-menu");
  node.setAttribute("role", "menu");
  node.setAttribute("aria-label", "Pedidos para a IA");
  node.addEventListener("keydown", onMenuKey);
  document.body.append(node);
  menu = { node, returnFocus, list, anchor: { left: clientX, top: clientY } };
  renderTargets(list);
  // Dentro da janela: abre para cima ou para a esquerda quando não cabe a partir do ponto.
  const width = node.offsetWidth || 360;
  const height = node.offsetHeight || 240;
  node.style.left = `${Math.max(8, Math.min(clientX, window.innerWidth - width - 8))}px`;
  node.style.top = `${Math.max(8, clientY + height > window.innerHeight - 8 ? clientY - height : clientY)}px`;
  document.addEventListener("pointerdown", onOutside, true);
  window.addEventListener("blur", onBlur);
}

// --- Confirmação da caixa mexida no modo Fonte (P2, A03) ---

const USE_NAMES = { segment: "segmento", audio: "áudio do segmento", layer: "camada", track: "trilha" };

/** Verbo e descrição da mudança, com a mesma regra do servidor (`ui/requests.py::_describe_adjust`). */
function describeAdjust(sourceId, use, from, to) {
  const name = `${USE_NAMES[use.kind]} ${use.index}`;
  const movedIn = Math.abs(to.in - from.in) > 1e-6;
  const movedOut = Math.abs(to.out - from.out) > 1e-6;
  const signed = (value) => `${value > 0 ? "+" : ""}${value.toFixed(3)} s`;
  if (movedIn && movedOut) {
    return { verb: "Mover", detail: `${name} · fonte "${sourceId}" · ${from.in.toFixed(3)} s → ${to.in.toFixed(3)} s (${signed(to.in - from.in)})` };
  }
  if (movedIn) {
    return { verb: to.in < from.in ? "Expandir" : "Encurtar",
      detail: `${name} · fonte "${sourceId}" · entrada ${from.in.toFixed(3)} s → ${to.in.toFixed(3)} s (${signed(from.in - to.in)})` };
  }
  return { verb: to.out > from.out ? "Expandir" : "Encurtar",
    detail: `${name} · fonte "${sourceId}" · saída ${from.out.toFixed(3)} s → ${to.out.toFixed(3)} s (${signed(to.out - from.out)})` };
}

/**
 * Confirmação da caixa mexida (P2): mostra a mudança e a sobreposição com outro segmento (sem bloquear) e oferece
 * "Adicionar aos pedidos" e "Desfazer" (Esc). `onDone` roda ao fechar, por qualquer caminho, para a timeline soltar a
 * mudança em curso.
 */
export function openAdjust({ clientX, clientY, sourceId, use, from, to, overlap = [], onDone, returnFocus = null }) {
  closeMenu({ restoreFocus: false });
  const { verb, detail } = describeAdjust(sourceId, use, from, to);
  const node = element("div", "ctx-menu ctx-adjust");
  node.setAttribute("role", "menu");
  node.setAttribute("aria-label", `${verb}: ${detail}`);
  node.addEventListener("keydown", onMenuKey);
  const done = () => onDone?.();
  const head = element("div", "ctx-head");
  head.append(element("span", "ctx-label", verb), element("span", "ctx-summary", detail));
  const body = [head];
  if (overlap.length) {
    body.push(element("p", "ctx-note-hint ctx-overlap",
      `Sobrepõe o ${overlap.length === 1 ? "segmento" : "segmentos"} ${overlap.join(", ")}: o pedido avisa a IA.`));
  }
  const row = element("div", "ctx-row");
  row.append(
    menuButton("ctx-change", "Adicionar aos pedidos", () => {
      addRequest({
        payload: { action: "adjust", target: "source_use", source_id: sourceId, kind: use.kind, index: use.index,
          from_in: from.in, from_out: from.out, to_in: to.in, to_out: to.out },
        detail: overlap.length ? `${detail} · sobrepõe o segmento ${overlap.join(", ")}` : detail,
        marker: { type: "range", start: to.in, end: to.out, sourceId },
        title: verb,
        target: USE_NAMES[use.kind],
      });
      closeMenu();
      done();
    }),
    menuButton("ctx-extra", "Desfazer", () => {
      closeMenu();
      done();
    }),
  );
  body.push(row);
  node.replaceChildren(...body);
  document.body.append(node);
  menu = { node, returnFocus, list: [], anchor: { left: clientX, top: clientY }, onClose: done };
  const width = node.offsetWidth || 360;
  const height = node.offsetHeight || 160;
  node.style.left = `${Math.max(8, Math.min(clientX, window.innerWidth - width - 8))}px`;
  node.style.top = `${Math.max(8, clientY + height > window.innerHeight - 8 ? clientY - height : clientY)}px`;
  document.addEventListener("pointerdown", onOutside, true);
  window.addEventListener("blur", onBlur);
  menuItems()[0]?.focus();
}
