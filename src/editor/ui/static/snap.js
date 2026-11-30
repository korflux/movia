// Magnetismo da seleção (P4, A07): fonte única da regra "a borda gruda no ponto mais próximo".
//
// Ao marcar com o mouse (Shift+arraste), ao arrastar uma alça I ou O e, no modo Fonte, ao mexer numa caixa (P2), a borda
// gruda no candidato mais próximo dentro de um raio em pixels: início e fim de blocos, cortes, cursor e marcas I e O.
// Segurar Ctrl solta o ímã. O resultado ainda passa pela grade de quadros de quem chama (`selection.selectRange` cola no
// quadro), então sempre cai num quadro exato. Sem DOM nem estado: a timeline monta os candidatos e desenha a guia.

/** Raio do ímã em pixels da tela (A07). */
export const SNAP_RADIUS_PX = 8;

/**
 * Instante colado ao candidato mais próximo de `seconds`, ou o próprio `seconds` sem candidato no raio.
 *
 * `candidates` é uma lista de `{ t, label }` em segundos; `pps` é a escala atual (pixels por segundo), que converte o raio
 * em tempo. Empate de distância fica com o primeiro da lista (quem chama põe os mais importantes antes). Devolve
 * `{ seconds, snapped, label }`, com `label` do candidato escolhido ou `null`.
 */
export function snapTime(seconds, candidates, pps, { radiusPx = SNAP_RADIUS_PX, enabled = true } = {}) {
  if (!enabled || !(pps > 0) || !Number.isFinite(seconds)) return { seconds, snapped: false, label: null };
  const radius = radiusPx / pps;
  let best = null;
  for (const candidate of candidates) {
    if (!Number.isFinite(candidate?.t)) continue;
    const distance = Math.abs(candidate.t - seconds);
    if (distance <= radius && (best === null || distance < best.distance)) best = { distance, candidate };
  }
  return best === null
    ? { seconds, snapped: false, label: null }
    : { seconds: best.candidate.t, snapped: true, label: best.candidate.label ?? null };
}
