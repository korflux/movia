// Lista de pedidos da revisão (P3, P5 e P6, A06): fonte única da lista da página e da aba "Pedidos" do painel.
//
// Cada pedido é o que o humano quer que a IA faça (excluir ou alterar um item, um quadro ou um trecho, na montagem ou numa
// fonte inteira). A lista vale para uma versão do plano: ela é guardada por página em `sessionStorage` sob o plano e o
// SHA-256 exibidos (decisão D2 do plano aprovado), sobrevive ao recarregar e some quando o plano muda de versão, porque os
// tempos deixam de valer. O texto copiado vem do servidor (`POST /api/requests/text`), com as convenções do "Copiar para
// IA"; aqui fica só o que a tela mostra. A interface nunca grava o plano: quem muda é a IA.
//
// Forma de um pedido: `{ id, payload, title, detail, note, marker }`. `payload` é exatamente o que a rota aceita (ver
// `ui/requests.py`); `marker` diz onde desenhar a marca na timeline (`timeline.js` lê `requestMarkers`).

import * as api from "./api.js";
import { emit, on, state } from "./store.js";
import { toast } from "./status.js";

const STORAGE_PREFIX = "movia.requests:";
const MAX_ITEMS = 50; // `REQUESTS_MAX_ITEMS` de `ui/limits.py`: o servidor recusa acima disso

const ACTION_LABELS = { delete: "Excluir", change: "Alterar", adjust: "Ajustar" };
const TARGET_LABELS = { item: "item", frame: "quadro", range: "trecho", source_frame: "quadro", source_range: "trecho",
  source_use: "trecho usado" };

const dom = {
  tabRange: document.getElementById("tab-range"),
  tabRequests: document.getElementById("tab-requests"),
  count: document.getElementById("requests-count"),
  viewRange: document.getElementById("panel-range"),
  viewRequests: document.getElementById("panel-requests"),
  head: document.getElementById("requests-head"),
  list: document.getElementById("requests-list"),
  empty: document.getElementById("requests-empty"),
  copy: document.getElementById("btn-copy-requests"),
  clear: document.getElementById("btn-clear-requests"),
};

let items = [];
let key = null; // chave da versão exibida em `sessionStorage`
let nextId = 1;

/** Chave da lista para o plano e a versão exibidos, ou `null` sem plano. */
function currentKey() {
  const sha = state.plan?.plan_sha256;
  return sha ? `${STORAGE_PREFIX}${state.planName ?? ""}:${sha}` : null;
}

function save() {
  try {
    if (key === null) return;
    if (items.length === 0) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, JSON.stringify(items));
  } catch {
    // Sem armazenamento a lista vale até a página recarregar.
  }
}

/** Troca de plano ou de versão: carrega a lista guardada dessa versão e apaga a da versão anterior. */
function syncVersion() {
  const next = currentKey();
  if (next === key) return;
  try {
    if (key !== null && next !== null && key.split(":").slice(0, 2).join(":") === next.split(":").slice(0, 2).join(":")) {
      sessionStorage.removeItem(key); // o mesmo plano mudou de versão: a lista antiga deixou de valer
    }
  } catch {
    // Sem armazenamento não há o que apagar.
  }
  key = next;
  items = [];
  try {
    const stored = key === null ? null : JSON.parse(sessionStorage.getItem(key) ?? "null");
    if (Array.isArray(stored)) items = stored.filter((item) => item && typeof item === "object" && item.payload).slice(0, MAX_ITEMS);
  } catch {
    items = [];
  }
  nextId = items.reduce((max, item) => Math.max(max, Number(item.id) || 0), 0) + 1;
  changed();
}

function changed() {
  render();
  emit("requests");
}

/** Pedidos da versão exibida, na ordem em que foram feitos (a timeline desenha as marcas a partir daqui). */
export function requestList() {
  return items;
}

/**
 * Acrescenta um pedido. `payload` segue o contrato da rota; `title`, `detail` e `marker` são da tela. Devolve `false`
 * quando a lista está cheia (o servidor recusaria).
 */
export function addRequest({ payload, detail, marker, title = null, target = null }) {
  if (items.length >= MAX_ITEMS) {
    toast(`A lista aceita até ${MAX_ITEMS} pedidos. Copie e limpe antes de continuar.`);
    return false;
  }
  items = [...items, { id: nextId++, payload, title: title ?? ACTION_LABELS[payload.action],
    target: target ?? TARGET_LABELS[payload.target],
    detail, note: payload.note ?? null, marker }];
  save();
  changed();
  toast(`Pedido adicionado (${items.length} na lista).`);
  return true;
}

export function removeRequest(id) {
  items = items.filter((item) => item.id !== id);
  save();
  changed();
}

export function clearRequests() {
  items = [];
  save();
  changed();
}

// --- Abas do painel ---

/** Mostra a aba `"range"` (Trecho) ou `"requests"` (Pedidos); o painel abre se estiver fechado. */
export function showTab(tab) {
  const requests = tab === "requests";
  dom.tabRange.setAttribute("aria-selected", String(!requests));
  dom.tabRequests.setAttribute("aria-selected", String(requests));
  dom.tabRange.tabIndex = requests ? -1 : 0;
  dom.tabRequests.tabIndex = requests ? 0 : -1;
  dom.viewRange.hidden = requests;
  dom.viewRequests.hidden = !requests;
}

function onTabKey(event) {
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
  event.preventDefault();
  const target = event.currentTarget === dom.tabRange ? dom.tabRequests : dom.tabRange;
  showTab(target === dom.tabRequests ? "requests" : "range");
  target.focus();
}

// --- Desenho da aba "Pedidos" ---

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function render() {
  dom.count.hidden = items.length === 0;
  dom.count.textContent = String(items.length);
  const sha = state.plan?.plan_sha256 ?? "";
  dom.head.textContent = `${items.length} ${items.length === 1 ? "pedido" : "pedidos"} para a IA · plano ${sha.slice(0, 8)}`;
  dom.empty.hidden = items.length > 0;
  dom.copy.disabled = items.length === 0;
  dom.clear.disabled = items.length === 0;
  dom.list.replaceChildren(...items.map((item) => {
    const row = element("li", `request-item action-${item.payload.action}`);
    const head = element("div", "request-head");
    head.append(element("span", "request-action", item.title), element("span", "request-target", item.target));
    const remove = element("button", "icon-btn request-remove", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", `Remover o pedido: ${item.title} ${item.target}, ${item.detail}`);
    remove.addEventListener("click", () => removeRequest(item.id));
    row.append(head, element("div", "request-detail", item.detail));
    if (item.note) row.append(element("div", "request-note", JSON.stringify(item.note)));
    row.append(remove);
    return row;
  }));
}

// --- Copiar pedidos para IA ---

/** Pede o texto ao servidor e o copia; a lista fica. Versão nova do plano no meio descarta a lista (os tempos mudaram). */
export async function copyRequests() {
  if (items.length === 0 || !state.plan) return;
  let text;
  try {
    text = (await api.requestsText(state.plan.plan_sha256, items.map((item) => item.payload))).text;
  } catch (error) {
    if (error?.code === "PLAN_CHANGED") {
      clearRequests();
      toast("O plano mudou e a lista foi descartada: os tempos valiam para a versão anterior.");
    } else {
      toast(error?.message || "Não foi possível montar o texto dos pedidos.");
    }
    return;
  }
  try {
    await navigator.clipboard.writeText(text);
    toast(`${items.length} ${items.length === 1 ? "pedido copiado" : "pedidos copiados"}. Cole na conversa com a IA.`);
  } catch {
    // Sem a área de transferência: o mesmo campo de cópia manual do trecho, na aba Trecho.
    showTab("range");
    emit("manual-copy", { text });
  }
}

dom.tabRange.addEventListener("click", () => showTab("range"));
dom.tabRequests.addEventListener("click", () => showTab("requests"));
dom.tabRange.addEventListener("keydown", onTabKey);
dom.tabRequests.addEventListener("keydown", onTabKey);
dom.copy.addEventListener("click", () => void copyRequests());
dom.clear.addEventListener("click", clearRequests);
on("plan", syncVersion);
on("status", syncVersion);
showTab("range");
syncVersion();
