# Estudo: velocidade do render de áudio e vídeo na revisão (2026-11-28)

Estudo sem mudança de código. Responde a duas perguntas: por que o agente exporta `preview.mp4` se a revisão é
feita na interface, e onde está o tempo do render da revisão (janelas de vídeo e áudio contínuo).

## 1. Por que a preview é exportada

O produto não exige a preview: `approve` e a interface não dependem dela. Quem a exige é a skill
`skills/vibe-editor/SKILL.md`, seção 7:

- 7.1 manda rodar `render preview` como "prova estrutural", e o gate (item 1 da lista final da seção 7) só passa
  com `render preview` aprovado;
- 7.2 e 7.3 tiram os quadros de auditoria de `preview.mp4` (`extract frames --input "<workdir>\preview.mp4"`),
  porque `extract frames` só lê arquivo.

A seção "Preview como exportação opcional" diz o contrário (opcional), então a skill se contradiz. O motivo real
é só a extração de quadros compostos (texto, `reframe`, camadas). O produto já tem esse quadro sem preview:
`render/live.py::extract_frame` compõe o quadro de qualquer instante pelo mesmo `build_ffmpeg_graph` da full
(é o scrub da interface) e, em `full`, lê os originais no canvas da full.

## 2. Ambiente e método

- Máquina: i5-13600K (20 threads lógicas), RTX 3060 Ti, Windows 11, `.venv` Python 3.11; cerca de 22% de CPU
  ocupada por outra carga durante a medição.
- Fonte sintética: 60 s, 3840x2160, 29,97 qps, H.264 40 Mbit/s com ruído temporal, GOP de 10 s, AAC 48 kHz
  (gerada fora do repositório; nenhum episódio real foi lido).
- Planos: 4, 30 e 120 segmentos sobre a mesma fonte (timeline de cerca de 46 s), sem texto, camadas nem
  normalização.
- Ferramentas: `scripts/bench_review.py --mode final --cases cost` em `1/2`, e chamadas diretas a
  `live.prepare_review_audio`, `live.prepare_review_video` e `live.live_arguments` (o código do produto).
- Limitação: fonte sintética com ruído é mais cara de decodificar que gravação real; os números absolutos não
  valem para um episódio, as proporções sim. Não medido: navegador, episódio real, texto, `reframe`, ducking.

## 3. Resultados

### 3.1 Janela de vídeo de 5 s (bench do produto, 1/2, original 4K)

| Etapa | Mediana |
|---|---|
| Sondagem por FFprobe (`ffprobe_prepare`) | 0,74 s |
| Codificação (FFmpeg) | 3,25 s |
| Validação, SHA-256, publicação, registro, envio | 0,16 s |
| **Total** | **4,40 s** (28% de custo fixo) |

A janela leva quase o tempo real dela (4,4 s para 5 s): a pré-carga mal acompanha a reprodução em 1x enquanto o
proxy não está pronto.

### 3.2 Onde vai a codificação da janela (FFmpeg direto, 5 s)

| Variante | Tempo |
|---|---|
| Original 4K, decode CPU, 960x540, x264 veryfast | 3,66 s |
| Original 4K, NVDEC, 960x540, x264 veryfast | 3,27 s |
| Original 4K, NVDEC + `scale_cuda` + NVENC | 3,00 s |
| Só decodificar 4K, CPU | 2,18 s |
| Só decodificar 4K, NVDEC | 2,96 s |
| **Proxy 720p, 960x540, x264 veryfast** | **0,32 s** |
| Partida do FFmpeg com a fonte 4K (1 quadro) | 0,78 s |

O gargalo é decodificar o 4K, não o encoder: trocar x264 por NVENC ou usar NVDEC muda pouco (NVDEC sozinho foi
mais lento que a CPU nesta fonte). Ler o proxy deixa a janela 10x mais rápida.

Proxy automático de 720p de 60 s de fonte: 11,1 s com GPU e 13,4 s com CPU (cerca de 5x o tempo real). Para um
episódio de 441 s, da ordem de 80 s até o proxy cobrir tudo.

### 3.3 Sondagem por janela cresce com o número de cortes

`prepare_review_video` (janela fria, 1/2): 0,91 s com 4 segmentos, 1,59 s com 30 e **4,31 s com 120**. Cada
segmento que toca a janela custa um FFprobe de pacotes (`_review_first_source_pts`, cerca de 0,28 s cada), além
do quadro-chave (`_review_keyframe`, até dois FFprobe). A memória em processo ajuda só a segunda visita.

Um índice de pacotes da fonte inteira (`ffprobe -show_packets`, PTS, DTS e flags) levou **0,49 s** para os 60 s
de 4K e responde as duas perguntas (primeiro quadro do recorte e quadro-chave anterior) por busca em memória.

### 3.4 Áudio contínuo cresce com cortes x duração

| Segmentos | Grafo do produto, saída nula | Grafo do produto, AAC |
|---|---|---|
| 4 | 0,38 s | 0,88 s |
| 30 | 0,71 s | 0,98 s |
| 120 | 3,26 s | 3,24 s |

A codificação AAC não é o custo (nulo e AAC empatam com 120 cortes). A causa está no grafo
(`build_review_audio_graph`): cada segmento é um ramo `[0:a:0]atrim=...` da mesma entrada, então o FFmpeg
duplica o áudio inteiro da fonte para cada ramo, e cada ramo volta à timeline por `adelay` e soma num `amix` de N
entradas que processa N trilhas do comprimento total. O custo é segmentos x duração; com cerca de 300 cortes num
episódio de 441 s isso explica os cerca de 45 s que a phase 9 mediu para o áudio contínuo, e a mesma montagem do
mix entra em `loudness.render_mix` (medição do ganho) e na full.

Alternativas medidas nos mesmos 120 cortes:

| Variante | Tempo |
|---|---|
| Grafo atual (atrim em leque + adelay + amix) | 3,26 s |
| Mesmo MP4, atrim em leque + `concat` (sem amix) | 1,99 s |
| 120 entradas `-ss/-t` do MP4 4K + `concat` | 35,30 s (abrir o 4K 120 vezes; descartar) |
| Extrair o PCM da fonte uma vez (WAV float) | 0,37 s, uma vez por fonte |
| WAV + atrim em leque + `concat` | **0,27 s** |
| 120 entradas `-ss/-t` do WAV + `concat` | 0,30 s |

Ler o áudio de um PCM já extraído e emendar com `concat` dá cerca de 12x neste plano, e o ganho cresce com o
número de cortes.

## 4. Propostas, por impacto

| # | Proposta | Ganho medido ou estimado | Risco e prova exigida |
|---|---|---|---|
| 1 | **PCM por fonte no cache** (`.tmp/.review-cache`, chave `caminho, tamanho, mtime_ns`, como o proxy) e o grafo de áudio lendo o WAV; **`concat` para trilhas sequenciais** e `amix` só onde há sobreposição real (J/L, `music`, `effect`, `audio_tracks`) | áudio contínuo e `render_mix` cerca de 12x com 120 cortes; a full também ganha | toca o grafo único (UI-01, RENDER-07, AUDIO-01 a 03): prova de PCM byte a byte contra o grafo atual em todos os testes de áudio; muda a chave do áudio (`review_audio_key`), então o cache antigo é refeito uma vez |
| 2 | **Índice de pacotes por fonte** (uma passada de FFprobe, em memória e no cache por identidade da fonte) no lugar dos FFprobe por segmento em `_review_first_source_pts` e `_review_keyframe` | custo fixo da janela de 0,7 a 4,3 s para perto de zero; pesa mais quanto mais cortes | mesma resposta das funções atuais (as provas S04E41 de 149 de 150 quadros); incrementar `REVIEW_WINDOW_KEY_VERSION` só se algum quadro mudar |
| 3 | **Proxy antes das janelas nas frações**: na pré-carga, o proxy da fonte do cursor sobe na fila antes das janelas adiantadas do original, e as janelas lidas do original deixam de ser pré-carregadas em `1/2` a `1/4` enquanto o proxy está em preparo | janela de 4,4 s para cerca de 0,5 s depois do proxy (3.2); hoje a pré-carga gasta a vaga decodificando 4K que o proxy vai substituir | política de fila em `_preload_pass`; sem mudança de quadro (o proxy já é a leitura das frações) |
| 4 | Proxy em 540p quando o canvas da fração `1/2` é 960x540 ou menor | proxy mais barato de gerar e de ler | muda o proxy automático (RENDER-02); medir qualidade em `1/2` antes |
| 5 | NVDEC e NVENC na janela | pouco ou nenhum nesta fonte (3.2) | não priorizar sem medição em fonte real |

Situação em 2026-11-28: as propostas 1 e 2 entraram, com outro desenho na 1. Medido no mesmo plano de 120 cortes, o
gargalo não era ler a fonte e sim cada quadro AAC de 1.024 amostras atravessar os 120 ramos: um estágio único que junta
o áudio em blocos de 4.096 amostras antes do leque (`batched_audio_inputs`) deu 2,81 s para 0,61 s com o PCM idêntico, sem
WAV no cache. O `concat` foi descartado porque desloca amostras perto do fim. O índice de pacotes ficou como proposto,
construído em segundo plano pela pré-carga. Detalhes em `docs/ferramentas.md`, seção "Revisão mais rápida". As propostas
3 e 4 seguem em aberto.

Fora das propostas: o encoder de transmissão (x264 veryfast) não é gargalo, e janelas maiores que 5 s só
diluiriam um custo fixo que a proposta 2 já remove.

## 5. Remoção da exportação da preview (feito na 2.15.0)

1. `extract frames --timeline [--plan <nome>]`: quadros compostos da montagem nos instantes pedidos, em canvas
   da full e lidos dos originais, pelo mesmo caminho do scrub da interface, publicados em `frames/timeline/` (ou
   `frames/timeline-<nome>/`) como os demais frames (`docs/ferramentas.md`, seção "CLI 2.15.0").
2. Skill: a seção 7.1 passou a ser só `plan validate`; 7.2 e 7.3 tiram quadros por `--timeline`; o gate e a seção
   "Preview como exportação opcional" deixaram de pedir `render preview`; `tests/test_vibe_editor_skill.py` confere.
3. Decisão do dono (2026-11-28): `render preview` fica na CLI como exportação opcional, só para quando o usuário
   pedir um arquivo.

## 6. Troca de tela, proxy e camadas com alfa (2026-11-29, CLI 2.23.0)

Material real: S04E51 (134 segmentos, 19 camadas `video` ProRes 4444 com alfa, 21 fontes HEVC Main 10 2688x1512 e
13 `.mov` com alfa) e S04E52 (236 segmentos, 26 camadas ProRes 4444 de 12 bits a ~520 Mb/s). Navegador integrado do app
(Chromium), resolução 1/2, i5-13600K e RTX 3060 Ti. Os erros relatados no S04E51 (voltar ao início, trocar para Fonte,
clicar em outro ponto) não se reproduziram nesta versão: só cancelamentos normais (`AbortError`) de pedidos substituídos
por cliques rápidos. Os registros de `.erros-encontrados/` sobre a revisão seguem abertos.

| Medição | Resultado |
|---|---|
| Janela de 5 s em 1/2 com proxy, sem camada | 0,5 a 0,7 s de FFmpeg, mais 0,2 a 0,4 s de preparo (3 a 8 FFprobe sem o índice de pacotes) |
| Janela em 1/2 com proxy e camada ProRes com alfa | 1,7 a 2,5 s (a camada não tem proxy, MEDIA-02) |
| Janela do início do S04E51 | 2,4 s com proxy; 6,5 s lendo os originais pela CPU |
| 5 s decodificados e codificados para 1344x756 | proxy 0,73 s; original HEVC 10 bits 1,16 s (CPU) e 0,75 s (NVDEC); ProRes com alfa 0,8 a 1,2 s |
| Busca no navegador (pedido até o quadro) | 1,1 a 2,1 s em 1/2; em Full 2 s mais 1,2 a 1,7 s de decodificação do 2688x1512, e a reprodução trava entre janelas |
| Tira de quadros do modo Fonte, fonte HEVC de 234 s / 111 s | 14,4 a 16,6 s / 7,4 a 8,7 s na CPU; 3,4 s / 1,9 s com NVDEC; 0,9 s lendo o proxy (111 s) |
| Tira de uma camada ProRes de 4 a 12 s | 1,1 a 1,8 s (todo quadro é quadro-chave, `-skip_frame nokey` não economiza) |

Causas da lentidão de troca de tela:

1. Entrar no modo Fonte enfileira a tira e os picos de todas as fontes (`overview.js`), um FFmpeg por vez, lendo os
   originais pela CPU; a fila continua depois de voltar para a Montagem e disputa a CPU com as janelas. O resultado
   fica só na memória do servidor e é refeito a cada `ui start`.
2. Montagem e Fonte usam o mesmo `<video>`: trocar de aba descarta a revisão (`abandonStream`, fecha o vínculo) e a volta
   reabre tudo (vínculo, janela, áudio, `MediaSource`), com a reprodução pausada.
3. Camadas com alfa decodificam o ProRes 2688x1512 a cada janela que as cruza.

Propostas, por impacto e risco:

| # | Proposta | Ganho medido ou estimado | Risco e prova exigida |
|---|---|---|---|
| 1 | Tira lida do proxy da revisão quando ele existe, senão com NVDEC; tira e picos persistidos em `.tmp/.review-cache`; fila do modo Fonte parada ao sair dele e começando pela fonte aberta | tira de 7 a 16 s para cerca de 1 s; volta à Montagem sem FFmpeg concorrente | só visual (miniatura e tira); manifesto do cache ganha um tipo (UI-CACHE-01) |
| 2 | Proxy das camadas com alfa (ProRes 4444 no tamanho da fração, alfa preservado) | estimado: janela com camada de 1,7 a 2,5 s para perto da sem camada | muda MEDIA-02 (alfa nunca tem proxy); provar alfa e quadros na fração contra o original |
| 3 | Manter a revisão viva ao ir para a Fonte (pausar sem fechar o vínculo, ou um `<video>` por aba) | volta à Montagem sem reabrir | muda o ciclo de vida do player; testes JS de vínculo e E2E de troca de aba |
| 4 | Proxy em 540p (proposta 4 da seção 4) | pequeno: no proxy de 720p a decodificação já é a menor parte; o encoder x264 da janela pesa igual | não priorizar |
