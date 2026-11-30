// Edição do texto de uma legenda (P7, A09 a A11): o único lugar da interface que grava o plano.
//
// Abre um quadro flutuante sobre o ponto de onde veio (duplo clique na legenda, "Editar texto" no menu do botão direito ou o
// lápis do painel), com o texto atual selecionado, o contador do limite de 200 caracteres e o aviso de quantas vezes a
// legenda aparece na montagem (salvar muda todas). Enter salva, Shift+Enter quebra a linha, Esc cancela. Salvar manda a
// versão exibida (`plan_sha256`) a `POST /api/captions/text`; o servidor só grava se o plano ainda é essa versão. Em
// conflito (A11) nada é gravado, o texto digitado fica no campo e a tela recarrega a versão nova; salvar de novo grava
// nela, se a legenda ainda existe. Só o texto: tempos, estilo e posição continuam com a IA (pedido de alteração, P3).

import * as api from "./api.js";
import { refreshNow } from "./reload.js";
import { on, state } from "./store.js";
import { toast } from "./status.js";
import { timecode } from "./timecode.js";

const MAX_CHARS = 200; // `MAX_CAPTION_TEXT_CHARS` de `plan/schema.py`

let editor = null; // { node, index, field, info, save, returnFocus, conflict }

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/** Ocorrências da legenda `index` (base 1) na versão exibida, na ordem da montagem. */
function occurrencesOf(index) {
  return (state.plan?.captions?.occurrences ?? []).filter((occurrence) => occurrence.item === index);
}

export function closeCaptionEditor({ restoreFocus = true } = {}) {
  if (editor === null) return;
  const { node, returnFocus } = editor;
  editor = null;
  node.remove();
  if (restoreFocus) returnFocus?.focus?.({ preventScroll: true });
}

function renderCount() {
  const length = editor.field.value.length;
  editor.count.textContent = `${length}/${MAX_CHARS}`;
  editor.save.disabled = editor.saving || editor.missing || length === 0 || !editor.field.value.trim();
}

/** Aviso sob o campo: as ocorrências, ou o conflito e o erro da última tentativa. */
function renderInfo(message = null) {
  if (message !== null) {
    editor.info.textContent = message;
    return;
  }
  const count = occurrencesOf(editor.index).length;
  editor.info.textContent = count > 1 ? `Aparece ${count} vezes na montagem: salvar muda todas.` : "";
}

async function save() {
  if (editor === null || editor.saving || !state.plan) return;
  const current = editor;
  current.saving = true;
  renderCount();
  try {
    await api.captionText(state.plan.plan_sha256, current.index, current.field.value);
    if (editor !== current) return;
    closeCaptionEditor();
    toast("Legenda salva no plano. O trecho é renderizado de novo com o texto novo.");
    void refreshNow();
  } catch (error) {
    if (editor !== current) return;
    current.saving = false;
    if (error?.code === "PLAN_CHANGED") {
      // A11: nada gravado, o texto fica; a tela busca a versão nova e o próximo salvar grava nela.
      current.conflict = true;
      current.save.textContent = "Salvar na versão nova";
      current.cancel.textContent = "Descartar";
      renderInfo("O plano mudou enquanto você editava. Nada foi gravado; seu texto foi mantido.");
      void refreshNow();
    } else {
      renderInfo(error?.message || "Não foi possível salvar a legenda.");
    }
    renderCount();
  }
}

/** A versão nova chegou: confere se a legenda ainda existe nela (depois de um conflito, ou de outra mudança do plano). */
function onPlan() {
  if (editor === null) return;
  editor.missing = occurrencesOf(editor.index).length === 0 && (state.plan?.captions?.items ?? 0) < editor.index;
  if (editor.missing) renderInfo(`A legenda ${editor.index} não existe mais na versão nova. Nada foi gravado.`);
  else if (editor.conflict) renderInfo(`Seu texto foi mantido. A legenda ${editor.index} ainda existe na versão nova.`);
  renderCount();
}

/**
 * Abre o editor da legenda `index` (base 1) perto de `(clientX, clientY)`. `returnFocus` recebe o foco ao fechar.
 * Sem plano, fora da Montagem ou com a legenda fora da versão exibida, não abre.
 */
export function openCaptionEditor(index, { clientX = 0, clientY = 0, returnFocus = null } = {}) {
  closeCaptionEditor({ restoreFocus: false });
  const occurrences = occurrencesOf(index);
  if (!state.plan || state.mode !== "assembly" || occurrences.length === 0) return;
  const rate = state.plan.frame_rate;
  const node = element("div", "caption-editor");
  node.setAttribute("role", "dialog");
  node.setAttribute("aria-label", `Editar o texto da legenda ${index}`);
  const head = element("div", "caption-editor-head");
  head.append(element("span", "caption-editor-title", `Legenda ${index}`),
    element("span", "caption-editor-when", `${timecode(occurrences[0].start_s, rate)} → ${timecode(occurrences[0].end_s, rate)}`));
  const field = element("textarea", "caption-editor-field");
  field.rows = 2;
  field.maxLength = MAX_CHARS;
  field.value = occurrences[0].text;
  field.setAttribute("aria-label", `Texto da legenda ${index}`);
  const meta = element("div", "caption-editor-meta");
  const info = element("p", "caption-editor-info");
  info.setAttribute("role", "status");
  const count = element("span", "caption-editor-count");
  meta.append(info, count);
  const foot = element("div", "caption-editor-foot");
  const cancel = element("button", "btn", "Cancelar");
  cancel.type = "button";
  const saveButton = element("button", "btn btn-selection", "Salvar no plano");
  saveButton.type = "button";
  foot.append(element("span", "caption-editor-hint", "Enter salva · Shift+Enter quebra a linha · Esc cancela"), cancel, saveButton);
  node.append(head, field, meta, foot);
  document.body.append(node);
  editor = { node, index, field, info, count, save: saveButton, cancel, returnFocus, saving: false, conflict: false, missing: false };
  field.addEventListener("input", renderCount);
  field.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeCaptionEditor();
    } else if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void save();
    }
  });
  cancel.addEventListener("click", () => closeCaptionEditor());
  saveButton.addEventListener("click", () => void save());
  renderInfo();
  renderCount();
  const width = node.offsetWidth || 400;
  const height = node.offsetHeight || 200;
  node.style.left = `${Math.max(8, Math.min(clientX, window.innerWidth - width - 8))}px`;
  node.style.top = `${Math.max(8, clientY - height - 12 < 8 ? clientY + 12 : clientY - height - 12)}px`;
  field.focus();
  field.select?.();
}

on("plan", onPlan);
