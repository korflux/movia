// Recarga automática (F5): consulta o estado do servidor e aplica o plano novo mantendo o cursor.
//
// O servidor revalida `plan.json` e as fontes sozinho (até ~1 s de atraso); aqui só se consulta `GET /api/state`
// a cada segundo. Plano com hash ou impressão de fontes novos: recarrega timeline, painel e player, mantém o
// cursor no mesmo tempo (limitado à nova duração), descarta a seleção e avisa por toast. Plano inválido: a
// faixa de estado mostra o erro e a última versão válida continua na tela, marcada como desatualizada. No modo
// Fonte vale o mesmo para o tempo da fonte aberta (e a fonte que saiu do plano é fechada); ver `reconcileViews`.
// A resposta também traz a situação da aprovação (`state.approval`, o selo da barra superior), e `refreshNow` é a
// consulta fora de hora que a recusa de uma aprovação pede para recarregar a versão atual (F8, passo 3).
//
// Plano da página (phase 12): a consulta pede o plano que esta página exibe (`api.setPlan`) e a resposta traz a lista de
// planos do trabalho (`state.plans`, o seletor). `switchPlan` troca o plano exibido: pausa o player sem retomar, esquece a
// versão do plano anterior (a seleção, o selo e a aprovação eram dele), grava a preferência e busca o plano novo; uma
// resposta de outro plano que ainda estava em voo é descartada, para a tela nunca misturar dois planos. O último plano
// escolhido é restaurado na primeira leitura do trabalho, se ainda existir; plano que sai de `plans/` volta à raiz.

import * as api from "./api.js";
import * as player from "./player.js";
import { emit, readPref, reconcileViews, state, writePref } from "./store.js";
import { toast } from "./status.js";

const POLL_MS = 1000;
const LOADING_POLL_MS = 400; // primeira carga: o servidor ainda valida o plano
const LOST_POLL_MS = 2000;

let switching = false; // a troca de plano está esperando o primeiro estado do plano novo

/** Instala a versão nova do plano: cursores mantidos e limitados, seleções descartadas, player refeito. */
function loadPlan(plan) {
  const first = state.plan === null;
  state.plan = plan;
  // Uma recusa de aprovação fica na faixa de estado até a próxima ação; um plano novo a torna obsoleta.
  if (!first) state.approvalNotice = null;
  reconcileViews();
  // As marcas já foram limpas; o aviso faz o painel e a timeline largarem o trecho que mostravam.
  if (!first || switching) emit("selection", { commit: true });
  emit("plan");
  player.reloadForPlan();
  if (!first) toast("Plano atualizado");
  switching = false;
}

function sameVersion(plan) {
  return (
    state.plan !== null &&
    state.plan.plan_sha256 === plan.plan_sha256 &&
    state.plan.sources_fingerprint === plan.sources_fingerprint
  );
}

/** Troca o plano exibido por `name` (`null` é a raiz) e busca o estado dele; sem efeito se já é o exibido. */
export async function switchPlan(name) {
  if (name === state.planName) return;
  // Pausa antes de largar a versão: o cursor fica no quadro que aparecia e o stream e o vínculo do plano anterior caem.
  player.stopForPlanChange();
  api.setPlan(name);
  state.planName = name;
  writePref("plan", name ?? "");
  switching = true;
  state.plan = null;
  state.approval = null;
  state.approvalNotice = null;
  state.status = "loading";
  state.error = null;
  state.reviewRanges = [];
  state.preloadRanges = [];
  emit("plans");
  emit("plan");
  emit("status");
  await refreshNow();
}

/** Primeira leitura do trabalho: volta ao último plano escolhido, se ele ainda existe; verdadeiro se a troca foi iniciada. */
function restorePlan() {
  const saved = readPref("plan");
  if (saved === null || saved === "" || !state.plans.some((entry) => entry.name === saved)) return false;
  void switchPlan(saved);
  return true;
}

/** O servidor já não conhece o plano exibido (saiu de `plans/`, ou `plans/` ficou inseguro): a página volta à raiz e avisa. */
function leavePlan() {
  const gone = state.planName;
  void switchPlan(null).then(() => toast(`O plano ${gone} saiu do trabalho. Voltando à raiz.`));
}

/** Aplica uma resposta de `GET /api/state` ao estado da interface. */
function apply(data) {
  // Resposta de outro plano (a página trocou enquanto ela estava em voo): descartada, nunca misturada com o exibido.
  if ((data.plan_name ?? null) !== state.planName) return;
  const previous = state.status;
  const firstRead = state.workdirName === "";
  state.connectionLost = false;
  state.workdirName = data.workdir_name;
  state.preferencesId = data.preferences_id;
  state.resolutions = data.resolutions;
  state.plans = data.plans ?? [];
  state.plansError = data.plans_error ?? null;
  emit("plans");
  if (firstRead) {
    emit("workdir");
    if (restorePlan()) return;
  }
  state.status = data.state;
  state.error = data.error;
  state.approval = data.approval ?? null;
  // A recusa de uma aprovação é notícia da versão que estava na tela: um plano inválido a substitui (e ela não volta).
  if (data.state !== "ready") state.approvalNotice = null;
  const plan = data.plan;
  if (plan !== null) {
    if (!sameVersion(plan)) {
      loadPlan(plan);
    } else {
      // Mesma versão: só os indicadores vivos (selo de proxy) podem ter mudado.
      state.plan = plan;
      if (previous === "outdated" && data.state === "ready") toast("Plano atualizado");
    }
  }
  // Apenas esta resposta confirmou o estado atual; avisos locais também emitem "status".
  emit("status", { reviewValidated: data.state === "ready" && plan !== null });
}

/** Falha da consulta: sem rede o servidor caiu; com resposta de erro (sessão descartada) vale a mensagem segura dele. */
function fail(error) {
  // O servidor já não conhece o plano exibido (apagado, ou `plans/` ficou inseguro): a página volta à raiz em vez de ficar presa.
  if (error instanceof api.ApiError && state.planName !== null
      && ["PLAN_NOT_FOUND", "PLAN_NAME_INVALID", "WORKDIR_INVALID"].includes(error.code)) {
    leavePlan();
    return;
  }
  if (error instanceof api.ApiError) {
    state.connectionLost = false;
    state.status = state.plan ? "outdated" : "invalid";
    state.error = { code: error.code, message: error.message };
  } else {
    state.connectionLost = true;
  }
  emit("status");
}

async function cycle() {
  let delay = POLL_MS;
  try {
    apply(await api.getState());
    if (state.status === "loading") delay = LOADING_POLL_MS;
  } catch (error) {
    fail(error);
    delay = LOST_POLL_MS;
  }
  setTimeout(cycle, delay);
}

/** Consulta o estado agora, fora do ritmo da consulta periódica (e aplica o resultado como ela faria). */
export async function refreshNow() {
  try {
    apply(await api.getState());
  } catch (error) {
    fail(error);
  }
}

/** Inicia a consulta periódica (a primeira acontece na hora). */
export function startReload() {
  void cycle();
}
