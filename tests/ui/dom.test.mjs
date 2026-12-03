// Contrato de DOM da interface de revisão (Etapa 2, passo 0): o que o JavaScript de `static/` e os probes E2E esperam
// encontrar no `index.html`, e a ordem de Tab da página.
//
// Por que existe: a reskin da Etapa 2 move elementos de lugar (barra superior em três zonas, resolução no canto do
// player, avisos no rodapé). Este teste prova que cada id consumido continua existindo uma vez só, com a mesma tag e os
// mesmos atributos de acessibilidade, e que a ordem de Tab só muda quando a fotografia abaixo muda junto, num commit que
// diz por quê. Elementos novos não quebram o teste; tirar ou alterar um registrado quebra.
//
// Sem dependência: o HTML é lido por expressões simples, suficientes para o `index.html` do projeto (atributos entre aspas
// duplas, sem `>` dentro de valor). Comentários e o sprite de ícones (`<symbol>`) ficam fora.
import assert from 'node:assert/strict';
import { readFile, readdir } from 'node:fs/promises';
import { resolve } from 'node:path';
import test from 'node:test';

const STATIC = resolve('src/editor/ui/static');
const E2E = resolve('tests/e2e');

/** Abre-tags do HTML na ordem do documento, com o nome e os atributos; comentários removidos antes. */
function tags(html) {
  const clean = html.replace(/<!--[\s\S]*?-->/g, '');
  const result = [];
  for (const match of clean.matchAll(/<([a-z][a-z0-9-]*)\b([^>]*)>/g)) {
    const attrs = {};
    for (const attr of match[2].matchAll(/([a-zA-Z_:][-a-zA-Z0-9_:.]*)(?:\s*=\s*"([^"]*)")?/g)) attrs[attr[1]] = attr[2] ?? '';
    result.push({ tag: match[1], attrs });
  }
  return result;
}

/** Atributos que fazem parte do contrato de um elemento: papel, acessibilidade e identidade de controle. */
function contractOf(element) {
  const picked = { tag: element.tag };
  for (const [name, value] of Object.entries(element.attrs)) {
    if (name === 'role' || name === 'type' || name === 'name' || name.startsWith('aria-') || name === 'tabindex') picked[name] = value;
  }
  return picked;
}

/** Ids pedidos por `getElementById` e seletores `#id` nos arquivos dados. */
async function referencedIds(paths) {
  const ids = new Set();
  for (const path of paths) {
    const source = await readFile(path, 'utf8');
    for (const match of source.matchAll(/getElementById\(\s*["'`]([A-Za-z][\w-]*)["'`]\s*\)/g)) ids.add(match[1]);
    for (const match of source.matchAll(/querySelector(?:All)?\(\s*["'`]#([A-Za-z][\w-]*)/g)) ids.add(match[1]);
  }
  return ids;
}

const listJs = async (dir, suffix) => (await readdir(dir)).filter(name => name.endsWith(suffix)).map(name => resolve(dir, name));

/** Paradas de Tab estáticas, na ordem do DOM: id do controle, ou `radio:<name>` uma vez por grupo de rádios. */
function tabStops(elements) {
  const stops = [];
  let insideDialog = false;
  for (const element of elements) {
    const { tag, attrs } = element;
    if (tag === 'dialog') insideDialog = true;
    // `tabindex="-1"` tira até um controle nativo da ordem de Tab (a aba não escolhida de um tablist).
    const focusable = attrs.tabindex === '-1' ? false : ['button', 'select', 'textarea'].includes(tag)
      || (tag === 'input' && attrs.type !== 'hidden') || (tag === 'a' && 'href' in attrs) || attrs.tabindex !== undefined;
    if (!focusable || tag === 'dialog') continue;
    const key = tag === 'input' && attrs.type === 'radio' ? `radio:${attrs.name}` : attrs.id ?? `${tag}?`;
    if (!stops.includes(key)) stops.push(insideDialog ? `dialog/${key}` : key);
  }
  return stops;
}

// Fotografia de 2026-11-29 (CLI 2.18.0), antes da reskin: id -> contrato. Alterar só junto da mudança que o justifica.
const CONTRACT = {
  'app': { tag: 'div' },
  'topbar': { tag: 'header' },
  'workdir-name': { tag: 'h1' },
  'plan-picker': { tag: 'div' },
  'plan-select': { tag: 'select' },
  'plan-hash': { tag: 'span' },
  'stale-badge': { tag: 'span' },
  'approval-seal': { tag: 'span', role: 'status' },
  'mode-group': { tag: 'div', role: 'radiogroup', 'aria-label': 'Modo de revisão' },
  'res-group': { tag: 'div', role: 'radiogroup', 'aria-label': 'Resolução do player' },
  'btn-approve': { tag: 'button', type: 'button', 'aria-haspopup': 'dialog', 'aria-controls': 'approve-dialog' },
  'panel-toggle': { tag: 'button', type: 'button', 'aria-controls': 'panel', 'aria-expanded': 'true', 'aria-label': 'Painel do trecho (\\)' },
  'statusbar': { tag: 'div', role: 'alert' },
  'sources': { tag: 'nav', 'aria-label': 'Fontes do plano' },
  'source-list': { tag: 'ul' },
  'source-list-empty': { tag: 'p' },
  'stage': { tag: 'main' },
  'source-select': { tag: 'select' },
  'player': { tag: 'div' },
  'video': { tag: 'video' },
  'scrub': { tag: 'img' },
  'proxy-badge': { tag: 'span' },
  'player-audio-label': { tag: 'div' },
  'player-audio-name': { tag: 'span' },
  'spinner': { tag: 'div', role: 'status', 'aria-label': 'Carregando' },
  'review-status': { tag: 'p', role: 'status', 'aria-live': 'polite' },
  'loudness-notice': { tag: 'p', role: 'status', 'aria-live': 'polite' },
  'color-notice': { tag: 'p', role: 'status', 'aria-live': 'polite' },
  'player-error': { tag: 'div', role: 'alert' },
  'player-error-text': { tag: 'p' },
  'player-retry': { tag: 'button', type: 'button' },
  'player-empty': { tag: 'p' },
  'transport': { tag: 'div', role: 'toolbar', 'aria-label': 'Controles de reprodução' },
  'btn-cut-prev': { tag: 'button', type: 'button', 'aria-label': 'Corte anterior (↑)' },
  'btn-frame-prev': { tag: 'button', type: 'button', 'aria-label': 'Quadro anterior (←)' },
  'btn-play': { tag: 'button', type: 'button', 'aria-label': 'Reproduzir (Espaço)' },
  'play-icon': { tag: 'use' },
  'btn-frame-next': { tag: 'button', type: 'button', 'aria-label': 'Quadro seguinte (→)' },
  'btn-cut-next': { tag: 'button', type: 'button', 'aria-label': 'Corte seguinte (↓)' },
  'timecode': { tag: 'span', role: 'timer', 'aria-label': 'Posição na montagem' },
  'tc-current': { tag: 'span' },
  'tc-total': { tag: 'span' },
  'btn-play-selection': { tag: 'button', type: 'button' },
  'speed-group': { tag: 'div', role: 'radiogroup', 'aria-label': 'Velocidade de reprodução' },
  'btn-volume': { tag: 'button', type: 'button', 'aria-label': 'Silenciar (M)' },
  'volume-icon': { tag: 'use' },
  'volume': { tag: 'input', type: 'range', 'aria-label': 'Volume' },
  'timeline': { tag: 'section', 'aria-label': 'Linha do tempo' },
  'tl-title': { tag: 'span' },
  'tl-hint': { tag: 'span' },
  'zoom': { tag: 'input', type: 'range', 'aria-label': 'Zoom da linha do tempo' },
  'zoom-fit': { tag: 'button', type: 'button' },
  'tl-scroller': { tag: 'div' },
  'tl-canvas': { tag: 'canvas', tabindex: '0', role: 'slider', 'aria-label': 'Posição na montagem', 'aria-valuemin': '0',
    'aria-valuemax': '0', 'aria-valuenow': '0', 'aria-valuetext': '00:00:00:00' },
  'tl-spacer': { tag: 'div', 'aria-hidden': 'true' },
  'tl-tip': { tag: 'div', role: 'tooltip' },
  'panel': { tag: 'aside', 'aria-label': 'Trecho' },
  'panel-title': { tag: 'h2' },
  'panel-body': { tag: 'div' },
  'manual-copy': { tag: 'div' },
  'manual-copy-note': { tag: 'p' },
  'manual-text': { tag: 'textarea', 'aria-labelledby': 'manual-copy-note' },
  'btn-copy': { tag: 'button', type: 'button' },
  'approve-dialog': { tag: 'dialog', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'approve-title',
    'aria-describedby': 'approve-body', tabindex: '-1' },
  'approve-title': { tag: 'h2' },
  'approve-body': { tag: 'div' },
  'approve-file': { tag: 'dd' },
  'approve-hash': { tag: 'dd' },
  'approve-duration': { tag: 'dd' },
  'approve-proxy': { tag: 'p' },
  'approve-cancel': { tag: 'button', type: 'button' },
  'approve-confirm': { tag: 'button', type: 'button' },
  'toast': { tag: 'div', role: 'status', 'aria-live': 'polite' },
};

// Ordem de Tab de 2026-11-29 (CLI 2.18.0). Os rádios de resolução e as linhas da lista de fontes nascem no JS e não
// entram aqui; o grupo de resolução é conferido pela posição do contêiner no teste abaixo. Na reskin R3 (Etapa 2) a
// resolução saiu da barra superior para o canto do player (T01): os rádios passaram de "entre os modos e o Aprovar" para
// "no palco, antes do transporte", e a lista estática não mudou. Na R6 o painel ganhou "Limpar" no cabeçalho (T02, o mesmo
// que o Esc), entre a timeline e a cópia manual. Na A2 (P1) o palco ganhou "Voltar para a montagem" na faixa de origem
// da fonte, antes do seletor de fontes. Na A3 (P6) o painel ganhou as abas Trecho e Pedidos (só a escolhida entra no Tab)
// e os botões da aba Pedidos.
// 2026-12-02 (P8, tela cheia): `fs-exit` abre o palco (visível só na tela cheia) e `btn-fullscreen` fecha o transporte.
const TAB_ORDER = [
  'plan-select', 'radio:mode', 'btn-approve', 'panel-toggle', 'fs-exit', 'source-origin-back', 'source-select', 'player-retry',
  'btn-cut-prev', 'btn-frame-prev', 'btn-play', 'btn-frame-next', 'btn-cut-next', 'btn-play-selection', 'radio:speed',
  'btn-volume', 'volume', 'btn-fullscreen', 'zoom', 'zoom-fit', 'tl-canvas', 'tab-range', 'panel-clear', 'manual-text', 'btn-copy',
  'btn-copy-requests', 'btn-clear-requests',
  'dialog/approve-cancel', 'dialog/approve-confirm',
];

const page = async () => tags(await readFile(resolve(STATIC, 'index.html'), 'utf8')).filter(element => element.tag !== 'symbol');

test('todo id usado pelo JavaScript da interface e pelos probes E2E existe uma vez só no index.html', async () => {
  const elements = await page();
  const count = id => elements.filter(element => element.attrs.id === id).length;
  const used = await referencedIds([...await listJs(STATIC, '.js'), ...await listJs(E2E, '.mjs')]);
  assert.ok(used.size > 50, 'a busca de ids não achou os consumidores');
  for (const id of used) assert.equal(count(id), 1, `#${id}: ${count(id)} elementos no index.html`);
});

test('cada elemento registrado mantém tag, papel e atributos de acessibilidade', async () => {
  const elements = await page();
  for (const [id, expected] of Object.entries(CONTRACT)) {
    const element = elements.find(candidate => candidate.attrs.id === id);
    assert.ok(element, `#${id} sumiu do index.html`);
    assert.deepEqual(contractOf(element), expected, `#${id} mudou de contrato`);
  }
});

test('a ordem de Tab da página é a registrada, com o grupo de resolução no palco, antes do transporte', async () => {
  const elements = await page();
  assert.deepEqual(tabStops(elements), TAB_ORDER);
  const position = id => elements.findIndex(element => element.attrs.id === id);
  assert.ok(position('source-select') < position('res-group') && position('res-group') < position('player-retry'),
    'os rádios de resolução (criados no JS dentro de #res-group) ficam no canto do player, antes do transporte');
});

// Textos visíveis do index.html em 2026-11-29 (CLI 2.18.0): conteúdo de elementos e `title`, `aria-label` e `alt`. A reskin
// muda onde cada um aparece, não o que diz; um texto que sair da página precisa sair desta lista no mesmo commit, com o
// motivo. Vale achar o texto no index.html ou no JavaScript de `static/`, porque um aviso pode passar a ser montado no JS.
const VISIBLE_TEXTS = [
  'Editor, revisão da montagem', 'Editor', 'Plano do trabalho', 'Versão desatualizada', 'Montagem', 'Fonte',
  'Aprovar esta versão', 'Aprovar', 'Esta interface foi feita para tela de computador.', 'Fontes',
  'Este plano não tem fontes de vídeo nem de áudio.', 'Proxy', 'Fonte de áudio, sem imagem',
  'Medindo sonoridade. O áudio fica mudo até a estimativa.', 'Confirmando sonoridade. O áudio toca com o ganho estimado.',
  'Cor aproximada nesta resolução; use Full para conferir a LUT.',
  'Tentar de novo', 'Reproduzir seleção', 'Linha do tempo',
  'Clique: mover cursor · Shift+arraste, I e O: selecionar · Alt+clique: bloco', 'Ajustar', 'Trecho',
  'Não foi possível usar a área de transferência. Copie o texto abaixo (Ctrl+C).', 'Copiar para IA', 'Aprovar esta versão?',
  'Arquivo', 'Plano', 'Duração', 'Visualizado com proxy', 'A full será renderizada a partir desta versão.', 'Cancelar',
  'Plano exibido nesta página', 'Modo de revisão', 'Conferir cada fonte inteira, com o que a montagem usa e descarta',
  'Resolução do player', 'Painel do trecho (\\)', 'Fontes do plano', 'Quadro composto na posição do cursor',
  'Esta resolução lê a cópia leve (proxy) das fontes', 'Carregando', 'Controles de reprodução', 'Corte anterior (↑)',
  'Quadro anterior (←)', 'Reproduzir (Espaço)', 'Quadro seguinte (→)', 'Corte seguinte (↓)', 'Posição na montagem',
  'Reproduzir só o trecho selecionado', 'Velocidade de reprodução', 'Velocidade de reprodução (V)', 'Silenciar (M)', 'Volume',
  'Zoom da linha do tempo', 'Zoom da linha do tempo (Ctrl+roda)', 'Ajustar a montagem inteira à largura',
  'Copiar o trecho para colar no pedido à IA (Ctrl+Shift+C)',
];

test('os textos visíveis registrados continuam na página ou no JavaScript da interface', async () => {
  const html = (await readFile(resolve(STATIC, 'index.html'), 'utf8')).replace(/<!--[\s\S]*?-->/g, '').replace(/\s+/g, ' ');
  const scripts = (await Promise.all((await listJs(STATIC, '.js')).map(path => readFile(path, 'utf8')))).join('\n');
  for (const text of VISIBLE_TEXTS) assert.ok(html.includes(text) || scripts.includes(text), `texto sumiu: ${text}`);
});
