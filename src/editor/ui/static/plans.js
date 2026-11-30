// Seletor de plano da barra superior (phase 12): a raiz (`plan.json`) e os planos de `plans/<nome>/`.
//
// Cada página escolhe o seu plano: a escolha vive só aqui e em `state.planName`, nunca no servidor, então duas abas do
// mesmo navegador exibem planos diferentes sem se afetar. A lista vem de `GET /api/state` (`state.plans`, uma linha por
// plano com o estado seguro dele) e o seletor só aparece quando o trabalho tem planos além da raiz (sem `plans/` a tela é
// a da 2.3.0). Quem troca o plano é `switchPlan` (`reload.js`): pausa o player sem retomar, limita o cursor e busca o estado
// do plano novo; o último plano escolhido fica como preferência local do trabalho (`store.js`, como a resolução).
//
// Acessibilidade: é um `<select>` nativo com rótulo (`index.html`), então o foco e as setas são do navegador. O plano
// inválido, em carregamento ou sem `plan.json` leva o estado por extenso no texto da opção, não só na cor, e o seletor marca
// `aria-invalid` quando o plano exibido é inválido. Plano inválido continua escolhível, para a faixa de estado mostrar o
// erro dele, mas nenhuma revisão nem aprovação abre (o player e a aprovação só agem sobre um plano válido).

import { switchPlan } from "./reload.js";
import { on, state } from "./store.js";

const ROOT_LABEL = "Raiz (plan.json)";

/** Estados do plano que impedem revisar e aprovar, com o texto que a opção mostra (`StateReading.status` do servidor). */
const STATE_LABELS = Object.freeze({
  invalid: "inválido",
  outdated: "inválido",
  missing: "sem plan.json",
  loading: "carregando…",
});

const dom = {
  picker: document.getElementById("plan-picker"),
  select: document.getElementById("plan-select"),
};

let signature = "";

/** Situação da aprovação de cada plano no seletor (S5), por extenso; "verificando" enquanto as fontes são conferidas. */
const APPROVAL_LABELS = Object.freeze({ current: "aprovado", stale: "aprovação desatualizada", none: "rascunho",
  checking: "verificando" });

/**
 * Texto da opção: o nome (ou "Raiz") e, se o plano não está pronto, o estado por extenso; pronto, a proporção e a situação
 * da aprovação (S5, quando o servidor as informa): "shorts · 9:16 · aprovado".
 */
function optionText(entry) {
  const label = STATE_LABELS[entry.state];
  const name = entry.name ?? ROOT_LABEL;
  if (label) return `${name}, ${label}`;
  return [name, entry.aspect_ratio, APPROVAL_LABELS[entry.approval]].filter(Boolean).join(" · ");
}

/** O plano exibido não pode ser revisado nem aprovado agora (inválido, desatualizado ou sem arquivo). */
function shownIsBroken() {
  const entry = state.plans.find((item) => item.name === state.planName);
  return entry !== undefined && ["invalid", "outdated", "missing"].includes(entry.state);
}

/** Refaz as opções só quando a lista ou um estado mudou (a consulta a cada segundo não pode roubar o foco do seletor). */
function render() {
  dom.picker.hidden = state.plans.length <= 1;
  const next = JSON.stringify(state.plans.map((entry) => [entry.name, entry.state, entry.aspect_ratio, entry.approval]));
  if (next !== signature) {
    signature = next;
    dom.select.replaceChildren(...state.plans.map((entry) => {
      const option = document.createElement("option");
      option.value = entry.name ?? "";
      option.textContent = optionText(entry);
      return option;
    }));
  }
  dom.select.value = state.planName ?? "";
  if (shownIsBroken()) dom.select.setAttribute("aria-invalid", "true");
  else dom.select.removeAttribute("aria-invalid");
}

dom.select.addEventListener("change", () => {
  void switchPlan(dom.select.value === "" ? null : dom.select.value);
});

on("plans", render);
on("status", render);
render();
