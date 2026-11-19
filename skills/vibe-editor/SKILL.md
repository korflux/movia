---
name: vibe-editor
description: >-
  Use quando o usuário solicitar editar, montar, cortar, juntar, sonorizar,
  legendar ou exportar um vídeo a partir de arquivos locais. Conduza o trabalho
  do briefing à análise, plano, revisão na interface do navegador, aprovação
  explícita e full.mp4 usando a CLI local editor. Não use para editar imagens
  isoladas ou apenas explicar o projeto.
---

# vibe-editor

Use esta skill para transformar um pedido de edição de vídeo em uma execução local,
reproduzível e aprovada pelo usuário no MovIA. O agente conduz a conversa e usa a CLI
`editor` (identificador técnico preservado) para analisar fontes, montar o plano, abrir a interface de revisão no
navegador e publicar a full depois da aprovação do usuário.

## Limites da skill

- Use somente quando o usuário pedir uma edição de vídeo real com fontes locais.
- Não envie vídeos, áudios, transcrições, frames ou planos para serviços externos.
- Não baixe silenciosamente FFmpeg, modelos ou qualquer dependência.
- Não crie cópias convertidas para substituir fontes incompatíveis sem avisar o custo (tempo,
  disco, uma geração de compressão) e obter o aceite do usuário. Isso não exige um
  novo aceite para os derivados automáticos e temporários da revisão descritos na
  seção 6. Os originais nunca são alterados.
- Não escolha cortes, música, textos ou ordem dos trechos sem confirmar a intenção
  do usuário quando ela não estiver clara.
- Nunca trate a existência da preview, nem a interface aberta, como aprovação. A
  aprovação precisa ser explícita e humana antes da full: o botão da interface ou um
  "aprovado" claro do usuário no chat, e o agente nunca aprova no lugar dele.
- Não use esta skill para editar imagens isoladas, criar um vídeo sem fontes locais,
  ou apenas explicar como o editor funciona.

## Primeira execução e dependências

Se o ambiente ainda não tiver sido verificado, se uma dependência estiver ausente
ou se o comando não estiver disponível, leia
[references/installation.md](references/installation.md) antes de orientar o usuário.

O editor possui `editor init` para preparar a estrutura técnica sem criar estado
editorial. Use um diretório de trabalho local, absoluto, regular e aprovado pelo
usuário. Não invente um caminho de fonte ou de saída. Prefira executar a CLI pelo
Python do ambiente virtual do repositório:

```text
.venv\Scripts\python.exe -B -m editor <comando>
```

Use `editor <comando>` somente quando o executável instalado estiver confirmado no
ambiente atual.

Para qualquer vídeo, de qualquer pessoa, leia
[references/youtube-editing.md](references/youtube-editing.md) antes de fechar o
briefing. Ele define o padrão de qualidade da skill (processo com prova, cortes que
não comem palavras, texto na tela com fonte, áudio nivelado, imagem íntegra, entrega),
como esse padrão vira campos do plano (inclusive proporção vertical e reenquadramento) e
as limitações do editor (texto sem caixa de fundo, uma proporção por plano). O
estilo do vídeo (ritmo, b-roll,
zoom, música, aparência do texto, gancho e fecho) é decisão do briefing: pergunte só
o que o usuário ainda não definiu. Perfis de estilo de canal são pessoais e
opcionais: se existir `references/canais/LEIA-ME.md`, leia-o, porque ele lista os
perfis de canal do usuário, a que canal cada um se aplica e em que ordem valem. Um
usuário sem perfil pode criar essa pasta com o dele; sem ela, o estilo sai do briefing.
Não imponha o estilo, os arquivos nem o fecho de um canal a vídeos de outras pessoas.

O editor lê direto fontes `.mp4` e `.mov` com vídeo H.264 ou HEVC (Main e Main 10, 8
ou 10 bits) e áudio AAC. Os brutos de câmera (DJI) e os vídeos de celular (HEVC, MOV)
entram sem conversão: trilhas de dados (`tmcd`, telemetria) e miniatura anexada são
ignoradas, e toda saída é H.264/AAC `yuv420p` de 8 bits. Uma fonte HDR (HLG ou PQ,
`color_transfer` `arib-std-b67` ou `smpte2084`) é convertida para 8 bits sem tone mapping e
aparece lavada: avise o usuário antes de seguir com ela.

Se o editor recusar uma fonte (`MEDIA_UNSUPPORTED` ou "formato ou metadados
compatíveis"), o que acontece com `.mkv` e outros contêineres, mais de uma faixa de
áudio, vídeo extra, legenda, codecs fora da lista (VP9, AV1) e HEVC em 4:2:2, 4:4:4 ou
12 bits, leia [references/source-preparation.md](references/source-preparation.md)
antes de orientar o usuário. A conversão para cópias H.264 é testada e resolve, mas
só se faz depois de avisar o custo e obter o aceite.

## Fluxo obrigatório

### 1. Confirmar o pedido e localizar os arquivos

Entenda, em linguagem simples:

- qual vídeo o usuário quer obter;
- quais arquivos são vídeo principal, apoio, voz e música;
- quais trechos devem entrar ou sair;
- quais textos devem aparecer;
- onde o vídeo será publicado, que define a proporção (YouTube horizontal, Shorts,
  Reels e TikTok vertical, feed quadrado ou 4:5);
- duração, formato e restrições relevantes.

Se os arquivos não estiverem acessíveis localmente, peça ao usuário que os coloque
em uma pasta acessível ao agente. Não substitua essa etapa por uma URL ou upload.

Para um trabalho novo, depois de confirmar o diretório absoluto com o usuário,
prepare a estrutura antes de analisar as fontes:

```text
.venv\Scripts\python.exe -B -m editor init --workdir "<workdir>" --json
```

`init` é idempotente, cria somente `.tmp`, `analysis/audio`,
`analysis/transcription` e `frames`, e preserva qualquer plano, análise, preview,
aprovação ou full já existente. Não crie `plan.json` ou fontes nessa etapa.

### 2. Consultar as capacidades locais

Execute primeiro:

```text
.venv\Scripts\python.exe -B -m editor capabilities --json
```

Confira se as operações necessárias estão disponíveis, especialmente FFmpeg,
FFprobe, transcrição local, modelo Whisper e os encoders de renderização. Se faltar
algo, informe o bloqueio e siga [references/installation.md](references/installation.md).
Não faça fallback remoto.

### 3. Fechar o briefing com o usuário

Use o resultado das capacidades para evitar perguntas desnecessárias. Pergunte
somente as decisões editoriais que ainda faltarem. Antes de criar `plan.json`,
apresente um resumo do que será feito e confirme se esse resumo está correto.

Não peça ao usuário para preencher JSON ou comandos. Traduza as respostas dele para
o plano internamente.

### 4. Gerar as evidências das fontes

Execute as análises necessárias, sempre preservando os originais:

```text
.venv\Scripts\python.exe -B -m editor analyze transcribe --workdir "<workdir>" --source-id "<id>" --input "<arquivo>" --device auto --json
.venv\Scripts\python.exe -B -m editor analyze audio --workdir "<workdir>" --source-id "<id>" --input "<arquivo>" --json
.venv\Scripts\python.exe -B -m editor extract frames --workdir "<workdir>" --source-id "<id>" --input "<video>" --interval-s "<segundos>" --json
```

Atalhos planos `audio`, `transcribe` e `frames` equivalem aos longos acima e retornam os mesmos envelopes canônicos (`analyze audio`, `analyze transcribe`, `extract frames`). Os exemplos desta skill usam os longos, que permanecem válidos.

O `source-id` usa até 64 caracteres minúsculos, números, hífen ou sublinhado e não pode ser nome
reservado do Windows (`con`, `prn`, `aux`, `nul`, `com0` a `com9`, `lpt0` a `lpt9`), nem na CLI
nem no `plan.json` (`PLAN_INVALID`). Sem `--source-id`, o ID sai do nome do arquivo; um arquivo
como `nul.mp4` é recusado e pede `--source-id` com outro nome.

Use transcrição para localizar falas e momentos importantes, análise de áudio para
entender níveis e silêncios e frames para conferir o conteúdo visual. Não declare
que um intervalo é fala, ruído ou intenção editorial apenas por causa da análise de
amplitude.

#### Como cruzar a análise de um vídeo

Para um vídeo que contém imagem e fala, execute transcrição e áudio sobre o mesmo
arquivo, usando o mesmo `source-id`. Depois extraia frames para conferir o que
aparece na imagem nos momentos relevantes:

```text
.venv\Scripts\python.exe -B -m editor analyze transcribe --workdir "<workdir>" --source-id "main" --input "<video-principal>" --device auto --json
.venv\Scripts\python.exe -B -m editor analyze audio --workdir "<workdir>" --source-id "main" --input "<video-principal>" --json
.venv\Scripts\python.exe -B -m editor extract frames --workdir "<workdir>" --source-id "main" --input "<video-principal>" --interval-s "5" --json
```

Use os resultados assim:

- a transcrição mostra o que foi dito e em que momento, incluindo as palavras;
- a análise de áudio mostra volume, picos e possíveis silêncios;
- os frames mostram o que estava aparecendo na imagem;
- o plano combina essas três evidências com o pedido do usuário.

Por exemplo, uma fala importante entre 12 e 18 segundos pode indicar um trecho
relevante. Os frames próximos mostram se a imagem acompanha essa fala, e o áudio
ajuda a identificar uma pausa. O agente ainda precisa decidir o corte de acordo com
o briefing. A CLI não transforma silêncio em corte automático nem interpreta a
intenção do vídeo.

Os resultados publicados ficam em:

```text
<workdir>\analysis\transcription\main.json
<workdir>\analysis\audio\main.json
<workdir>\frames\main\manifest.json
```

Se a fonte de voz for um arquivo separado, use outro `source-id` e analise esse
arquivo separadamente. O agente deve relacionar os tempos entre as fontes antes de
escrever o plano.

#### Cortar pausas e achar vícios de fala com tempos da fonte

Com a transcrição da fonte publicada por `analyze transcribe`, `cuts suggest` aplica a regra de pausas do perfil vlog e devolve os trechos a manter já alinhados aos quadros, para montar `segments` direto:

```text
.venv\Scripts\python.exe -B -m editor cuts suggest --workdir "<workdir>" --source-id "<id>" --json
```

Somente leitura: não escreve arquivo nem altera o plano. A resposta traz `source_id`, `language`, `source_sha256`, `fillers_checked`, `frame_rate` (razão, como `30000/1001`; `null` em fonte só de áudio, que sai com tempos brutos em 6 casas), `keep[]` (`source_id`, `in_s`, `out_s`) e `candidates[]`, cada um com `type`, `in_s`, `out_s`, `reason` e as palavras das bordas (`word_before`, `word_after`). Os tipos são `pause` (pausa entre palavras), `filler` (vício da lista fechada do português, e `é` só com pausa ao lado), `repeat` (mesma palavra em seguida; vai do início da primeira ao início da última, que é a mantida) e `short_keep` (trecho de fala mais curto que `--min-keep-s`, que não entra em `keep` e traz as `words`, para nenhuma fala sumir sem aviso). Fora do idioma `pt`, `fillers_checked` é `false` e nenhum `filler` é sugerido.

Os parâmetros opcionais da regra e seus padrões: `--min-pause-s` 0,5 (0,1 a 10), `--pad-before-s` 0,05 (0 a 1), `--pad-after-s` 0,23 (0 a 1), `--max-pause-keep-s` 3 (1 a 30) e `--min-keep-s` 0,6 (0 a 5); `--start-s` e `--end-s` limitam a janela pelo início da palavra, como em `captions suggest`. Só pausas viram `keep`: vícios, repetições e hesitações são candidatos, nunca cortes automáticos, e a decisão de cortar fala é do usuário e do agente (hesitação breve que faz parte da experiência fica). Argumento fora da faixa retorna `ARGUMENT_INVALID`; transcrição ausente, `ANALYSIS_REQUIRED`; fora do formato, `ANALYSIS_INVALID`; fonte ausente, de outro tamanho ou de outra duração que a registrada na transcrição, `ANALYSIS_STALE` (transcreva de novo); sem FFprobe, `DEPENDENCY_MISSING`.

#### Legendar falas estrangeiras com tempos da fonte

Localize a troca no áudio e transcreva no idioma da fala com `analyze transcribe --language <idioma>`. Confira as palavras ouvindo o trecho: baixa confiança e silêncio podem gerar alucinações. O agente traduz conforme o briefing confirmado; a CLI não traduz nem consulta serviços externos.

```text
.venv\Scripts\python.exe -B -m editor captions suggest --workdir "<workdir>" --source-id "<id>" --start-s 12 --end-s 18 --max-chars 84 --max-duration-s 6 --json
```

`captions suggest` lê `analysis/transcription/<source-id>.json`, sem escrever arquivos. Retorna `source_id`, `language`, `source_sha256` e `chunks[]` com `in_s`, `out_s`, `text`, `words[]` e `min_probability` (null se nenhuma palavra tiver probabilidade). Os padrões são 84 caracteres (faixa 20 a 200) e 6 s (faixa 1 a 10); a quebra fecha também por pausa de pelo menos 0,6 s, pontuação `.`, `?`, `!`, `…` e troca de segmento. Uma palavra indivisível pode ultrapassar os limites sozinha. A janela seleciona pelo início da palavra: `start_s <= início < end_s`; a cauda pode passar de `end_s`. Confira os limites antes de escrever o plano. Transcrição ausente retorna `ANALYSIS_REQUIRED`; formato inválido, `ANALYSIS_INVALID`.

ponytail: uma transcrição por fonte, preservar uma cópia da análise anterior antes de transcrever outro idioma; ampliar o armazenamento somente quando houver demanda real. O comando lê apenas a transcrição publicada para aquele source ID.

Depois de traduzir e conferir a fala, escreva `captions` opcional na raiz do schema v2:

```json
{
  "captions": {
    "style": {"font": "Arial", "size_px": 70, "color": "#FFFFFF"},
    "items": [{"source_id": "main", "in_s": 12, "out_s": 14, "text": "Olá, sejam bem-vindos!"}]
  }
}
```

O exemplo é um bloco para incorporar ao plano, não um plano completo. `style` e `items` são obrigatórios; o estilo único exige `font`, `size_px` e `color`, e aceita `align` (padrão `center`), `shadow`, `outline` e a caixa `x`, `y`, `width`, `height`. Reutiliza as faixas de estilo dos textos abaixo. `size_px` e os pixels dos efeitos valem na full e escalam na preview. A quebra é obrigatória e aproximada; o texto fica ancorado na base da caixa, acima das camadas. Caixa padrão (x, y, width, height): 16:9 (0.05, 0.80, 0.90, 0.14), 9:16 (0.05, 0.62, 0.90, 0.14), 1:1 e 4:5 (0.05, 0.78, 0.90, 0.14).

Cada item exige `source_id`, `in_s`, `out_s`, `text`: sempre tempos da fonte, não da timeline. Limites: 1 a 2.000 itens, texto não vazio até 200 caracteres sem NUL e intervalo positivo até 30 s dentro da fonte com áudio. Sobreposição na mesma fonte ou entre itens na timeline acima da tolerância de 1 ms retorna `PLAN_INVALID`.

Execute `plan validate` e confira `data.captions.occurrences` e `unplaced`. O mapeamento segue as faixas de áudio e suas janelas nos cortes J/L, inclui cada repetição do trecho, une ocorrências contíguas do mesmo item e ignora faixas `loop`. Fragmentos menores que 0,3 s são omitidos; `unplaced` contém índices dos itens (base 1) sem ocorrência. Um b-roll com áudio `replace` só recebe a legenda da fonte realmente ouvida. Não grave tempos de timeline no plano.

Revise a montagem na interface (seção 6) e, para conferir por quadros, exporte a preview: confira quadros dentro e fora de cada ocorrência, sincronismo com a fala, tradução, leitura, caixa, contraste e safe area antes de pedir aprovação. Alterar `captions` muda o hash e exige nova aprovação antes da full. Não há tradução automática, SRT/VTT, trilha de legenda no MP4, estilo por item, animação, fundo ou karaokê. Use `layers` para letreiros com tempos da timeline; use `captions` para falas ancoradas na fonte.

### 5. Escrever e validar o plano

Escreva `<workdir>\plan.json` apenas com decisões confirmadas. O contrato vigente
é o schema v2: a raiz exige `schema_version: 2`, `profile`, `sources`, `segments`,
`cuts`, `layers` e `audio_processing`. `cuts` e `layers` devem ser listas explícitas,
mesmo quando vazias.

O plano deve descrever explicitamente a timeline linear, as faixas de áudio, ganhos,
música, normalização, limiter e letterings. Use `video.motion` opcional com estados
`from` e `to`, cada um com `x`, `y` e `zoom` entre `0.5` e `4.0`, interpolados
linearmente. Declare cortes J/L em `cuts[]`, com `type` `j` ou `l` e sua duração.

`layers[]` é a composição visual ordenada sobre o vídeo-base e aceita
`type: "text"`, `type: "image"` e `type: "video"`, sempre com `start_s`, `end_s`, `x`,
`y`, `width` e `height` normalizados sobre o canvas do perfil. O `size_px` do texto vale
na largura da full e a preview o escala na mesma proporção, então o texto da preview
representa o da full. Imagens aceitas são PNG, JPEG/JPG e WebP estáticos, até 100 MiB
e 8.192 pixels por dimensão. Use `fit: contain` ou `fit: crop` nas camadas e nas
fontes quando necessário. Não use campos fora do contrato.

#### Sombra e contorno do texto

A camada `text` aceita `shadow` e `outline` opcionais, para texto claro ler sobre fundo
claro. Em camada `image` ou `video` o plano é recusado.

```json
{"type": "text", "start_s": 3.0, "end_s": 6.5, "x": 0.04, "y": 0.78, "width": 0.92, "height": 0.14,
 "text": "Nome do lugar", "font": "Arial", "size_px": 70, "color": "#FFFFFF", "align": "center", "wrap": true,
 "shadow": {"offset_x_px": 4, "offset_y_px": 4, "blur_px": 6, "color": "#000000", "opacity": 0.5},
 "outline": {"width_px": 2, "color": "#000000"}}
```

- `shadow` é uma cópia do texto (com o mesmo contorno) atrás dele. `offset_x_px` e
  `offset_y_px` são inteiros de -100 a 100 (positivo desloca para a direita e para
  baixo) e `blur_px` é um inteiro de 0 a 50 (0 é sombra nítida); os três são
  obrigatórios. `color` (`#RRGGBB`, padrão `#000000`) e `opacity` (0 a 1, padrão 0.5)
  são opcionais.
- `outline` contorna as letras: `width_px` é um inteiro de 1 a 30, obrigatório, e
  `color` (`#RRGGBB`, padrão `#000000`) é opcional.
- Os valores em pixels valem na largura da full, como o `size_px`, e a preview os
  escala na mesma proporção; o efeito da preview representa o da full.
- Sombra e contorno são recortados pela caixa da camada, e o texto parte do topo dela:
  dê folga à caixa. Não há caixa de fundo; o editor não a oferece.

#### Proporção de saída e reenquadramento

`profile.aspect_ratio` aceita `16:9`, `9:16`, `1:1` e `4:5`. Um plano tem uma única
proporção, com uma revisão, uma aprovação e uma full; para entregar em outra
proporção, abra outro trabalho (outra pasta) com outro plano. Escolha pelo destino:
`16:9` para YouTube, `9:16` para Shorts, Reels e TikTok, `1:1` e `4:5` para feed.
Fora do 16:9 o tamanho é fixo de plataforma, qualquer que seja a fonte: a full sai em
1080x1920 (9:16), 1080x1080 (1:1) ou 1080x1350 (4:5) e a preview em até 720 pixels
(404x720, 720x720 e 576x720). `max_full_width` só vale no 16:9; em outra proporção o
plano é recusado.

Uma fonte horizontal vira vertical por `fit: crop`, que recorta a fonte na proporção
do canvas, ou por `fit: contain`, que mantém a imagem inteira com barras. Para seguir
o sujeito use `video.reframe` (só com `fit: crop`):

```json
"video": {"source_id": "main", "in_s": 12.0, "out_s": 18.0, "fit": "crop",
  "reframe": {"keyframes": [
    {"t_s": 0, "x": 0.3, "y": 0.5},
    {"t_s": 2.5, "x": 0.7, "y": 0.45, "zoom": 1.5, "interpolation": "linear"},
    {"t_s": 6.0, "x": 0.7, "y": 0.45, "zoom": 1.5}
  ]}}
```

- Cada keyframe tem `t_s` (segundos desde o início do segmento, estritamente
  crescente, de 0 até `out_s - in_s`), `x` e `y` (0 a 1), `zoom` opcional (1.0 a 4.0,
  padrão 1.0) e `interpolation` opcional (`ease`, o padrão, parte e chega suave;
  `linear`, velocidade constante). A interpolação do keyframe vale até o seguinte.
  São de 1 a 32 keyframes por segmento; um só é um foco estático.
- `x` e `y` são a posição do sujeito sobre a largura e a altura da fonte original, com
  origem no canto superior esquerdo, e ficam no centro do recorte. Quando o centro
  levaria o recorte para fora da fonte, ele encosta na borda e nunca mostra preto.
  Antes do primeiro keyframe e depois do último vale o estado do primeiro e do último.
- Para marcar, extraia frames da fonte original com `extract frames`, abra cada frame,
  leia onde está o sujeito como fração do quadro inteiro e converta o tempo do frame
  para `t_s = tempo na fonte - video.in_s`. Crie um keyframe quando o sujeito muda de
  lugar; use `zoom` acima de 1.0 só para aproximar de propósito.
- Em trabalhos novos prefira `reframe` a `motion`, inclusive para um punch-in em 16:9.
  O mesmo segmento não aceita os dois. `motion` continua válido nos planos que o usam.

`plan validate` informa `data.profile.full_width`, `full_height` e `upscale`: a lista
de segmentos (`segment`, a posição de 1 em diante na timeline) em que a fonte original é
ampliada no canvas da full, com o `factor` arredondado em 2 casas. No `crop` o fator é a
largura do canvas sobre a do recorte usado (o do maior `zoom` do `reframe`, ou o recorte
central sem `reframe`); no `contain` e no `preserve` é a escala da imagem inteira no
canvas; em qualquer `fit`, um `motion` multiplica o fator pelo maior `zoom` entre `from`
e `to`. Uma fonte 1080p em 9:16 com `crop` amplia cerca de 1.78 vezes; uma 4K em 9:16 não
amplia. Lista vazia significa que nenhum segmento é ampliado. Ampliar não bloqueia o
render: informe o usuário que a imagem perde nitidez nesses trechos (mais com `zoom`
alto) e siga se ele aceitar.

Zonas seguras do Shorts, Reels e TikTok são orientação editorial; o editor não as valida.
Essas plataformas cobrem a faixa inferior (título, legenda e botões) e o lado direito
com a interface. Mantenha rosto e texto longe delas, com margens conservadoras
sugeridas, por exemplo cerca de 20% da altura livre embaixo, 10% no topo e 10% nas
laterais, com um pouco mais à direita. São valores sugeridos, não medidas oficiais, e as
plataformas mudam a interface: confira os quadros da preview e ajuste `y` e `height`
do texto e os keyframes.

### Acabamento global: letterbox, grão e vinheta

Três campos opcionais de `profile`, para dar acabamento de cinema ao vídeo inteiro. Sem
eles a saída é a de sempre. Peça-os só quando o usuário quiser esse visual:

```json
{"aspect_ratio": "16:9", "letterbox": "2.39:1", "grain": 8, "vignette": 0.4}
```

- `letterbox` aceita só `"2.39:1"` e só com `aspect_ratio` 16:9 (em 9:16, 1:1 e 4:5 o
  plano é recusado). Pinta uma faixa preta em cima e outra embaixo, cada uma com cerca de
  0,1281 da altura do canvas, e deixa a área visível em 2.39:1. A faixa fica por baixo das
  camadas e das legendas: texto ou logo colocado sobre ela aparece por cima do preto.
  A caixa padrão das legendas é recalculada para a área visível; só a caixa que você
  declara pode cair sobre a faixa.
- `plan validate` avisa em `data.profile.letterbox_warnings` quando a caixa explícita de
  uma camada (`layer`, a posição de 1 em diante em `layers`) ou do estilo das legendas
  (`captions`) cruza a borda de uma faixa, com `edges` (`top`, `bottom`). O campo só existe
  quando há aviso e ele não bloqueia: confira nos quadros da preview e ajuste `y` e `height`
  se o texto ficou cortado pelo meio da borda. Texto inteiro sobre a faixa não gera aviso.
- `grain` é um inteiro de 1 a 20 (força do ruído; 5 a 10 é sutil, 20 é marcado). O grão é
  estático: o mesmo padrão em todos os quadros, igual em toda renderização, não anima
  como filme real.
- `vignette` é um número de 0 a 1 que escurece os cantos e mantém o centro; 0 não tem
  efeito, 0,3 a 0,6 é discreto e 1 é o máximo permitido.
- Vinheta e grão valem em qualquer proporção e atingem só o vídeo: texto, legendas e
  camadas ficam sem grão e sem vinheta. A revisão na interface e a full mostram o mesmo
  quadro; mudar qualquer um dos três campos muda o plano e exige nova aprovação.

Valide antes de renderizar:

```text
.venv\Scripts\python.exe -B -m editor plan validate --workdir "<workdir>" --json
```

O atalho `validate` equivale ao longo acima com envelope `plan validate`. Os longos permanecem válidos.

Se falhar, corrija a causa no plano ou nos arquivos declarados e valide novamente.
Não ignore erro nem force a renderização.

#### Vários planos no mesmo trabalho (`--plan`)

O plano padrão é o `<workdir>\plan.json` da raiz. Para guardar outra montagem do mesmo
trabalho (por exemplo uma versão curta), crie à mão `<workdir>\plans\<nome>\plan.json`:
não existe comando para isso. O `<nome>` usa até 64 caracteres minúsculos, números,
hífen ou sublinhado e não pode ser nome reservado do Windows (`con`, `prn`, `aux`, `nul`,
`com0` a `com9`, `lpt0` a `lpt9`); `plans/` aceita até 100 planos. As fontes do plano
extra continuam relativas à raiz do trabalho (`sources/main.mp4`), nunca à pasta do plano.

Escolha o plano com `--plan "<nome>"` em `plan validate`, `approve`, `render preview`,
`render full` e `proxy build`, e nos atalhos `validate`, `preview` e `full`. Sem `--plan`
tudo funciona na raiz, como antes.

```text
.venv\Scripts\python.exe -B -m editor plan validate --workdir "<workdir>" --plan "<nome>" --json
```

Cada plano tem a própria aprovação: `approval.json`, `preview.mp4` e `full.mp4` ficam ao
lado do `plan.json` dele (o envelope informa o caminho, como `plans/<nome>/full.mp4`), e
a aprovação de um plano nunca libera a full de outro. `.tmp/` e `proxy/` ficam na raiz e
são compartilhados.

O `source_id` vale para o trabalho inteiro: o mesmo id apontando para arquivos diferentes
em planos diferentes é recusado com `SOURCE_ID_CONFLICT` (use um id por arquivo). Um
`plan.json` ilegível em outra pasta não bloqueia: o envelope traz `data.unreadable_plans`
com os caminhos relativos, campo que só existe quando há aviso; corrija ou apague esse
plano. Os outros erros do `--plan` são `PLAN_NAME_INVALID` (nome fora do padrão, exit 2),
`PLAN_NOT_FOUND` (pasta ou `plan.json` ausente) e `WORKDIR_INVALID` (`plans/` ou um plano
é link, junction ou reparse point, ou há mais de 100 planos: nada é lido nem gravado).

A interface (`ui start`, `ui stop` e `ui clean`) não tem `--plan`: o plano é escolhido por página, no
seletor da barra superior (seção 6), e a revisão, o "Copiar para IA" e o botão de aprovação valem para o
plano exibido, a raiz ou um plano de `plans/`. `ui start`, `ui stop` e `ui clean` ficam iguais, sem plano,
e a regra de encerrar a interface só por `ui stop` não muda. O `SOURCE_ID_CONFLICT` também recusa a
aprovação pelo botão, antes de gravar, em qualquer plano (a raiz inclusive).

### 6. Abrir a interface de revisão e colher o feedback

Com o plano validado, abra a interface do MovIA no navegador do usuário. A revisão
prepara e reutiliza trechos compostos automaticamente, com as regras do grafo da full,
sem exigir `preview.mp4`, render do episódio inteiro ou preparo manual de proxy.
Trechos novos podem mostrar "Preparando reprodução" até a mídia ficar disponível:

```text
.venv\Scripts\python.exe -B -m editor ui start --workdir "<workdir>" --json
```

O envelope traz `data.state` (`started`, ou `running` quando já havia uma instância viva
no trabalho, caso em que a URL é a mesma), `data.url`, `data.pid` e `data.port`. O
servidor escuta só em `127.0.0.1`, numa porta livre, e a URL leva um token que o
navegador troca por um cookie de sessão; o comando abre o navegador padrão, a menos que
`--no-open` seja informado (então entregue `data.url` ao usuário). Não registre nem
repita o token fora dessa entrega.

O que o usuário tem na interface:

- player com play, pausa, quadro a quadro, salto de corte, a resolução `Full`, `1/2`,
  `1/3` ou `1/4` e a velocidade `1x`, `1,5x` ou `2x`. A resolução inicial é `1/2`,
  respeitando a preferência explícita válida salva para o trabalho. As frações usam
  mídia leve quando disponível; `Full` lê os originais para inspeção, ainda com
  compressão de transmissão. A velocidade vale só na Montagem (o modo Fonte toca em 1x),
  é escolhida no controle do transporte ou pela tecla V, é salva por trabalho, preserva o
  tom do áudio e não altera plano, hash, aprovação, preview nem full. Regiões prontas na
  timeline indicam o vídeo que já está preparado. Com `limiter` ou `normalize_loudness`,
  o áudio do episódio é processado desde a origem e servido do disco quando fica pronto;
  enquanto não está, o áudio a partir do cursor começa sem histórico. Pausa/retomada e
  emendas entre janelas de vídeo mantêm o processamento contínuo. Com `normalize_loudness`
  e sem o ganho de sonoridade ainda medido, a revisão serve vídeo e scrub na hora, deixa o
  áudio mudo e mostra "Medindo sonoridade" enquanto o ganho é medido (de 4 a 10 minutos
  num episódio de 33 minutos); quando termina, o áudio entra com o mesmo ganho da full,
  sem recarregar a página. É espera, não falha: não reabra nem recarregue a página.
  Confira a normalização final na full;
- timeline com vídeo, camadas, áudio (cortes J/L passando do limite do segmento),
  trilhas e legendas, com seleção de trecho por Shift e arraste, pelas teclas I e O ou
  por Alt e clique;
- modo Fonte, que toca cada fonte inteira e mostra o que foi usado e o que foi descartado;
- seletor de plano na barra superior, que só aparece quando o trabalho tem planos além da raiz
  (`plans/<nome>/plan.json`): a raiz é "Raiz (plan.json)" e cada plano da pasta aparece com o nome. A escolha é
  por página (duas abas podem mostrar planos diferentes) e a interface lembra o último plano usado no
  trabalho. Um plano ilegível ou inválido aparece marcado como "inválido" (também por escrito, não só pela
  cor), mostra o erro na faixa de estado e não abre revisão nem aprovação; os outros planos seguem normais.
  Trocar de plano com o player tocando pausa a reprodução, e ela não volta sozinha;
- "Copiar para IA": copia o trecho selecionado, com a linha `Plano:` (a raiz, sem `--plan`, ou o nome do
  plano com o `--plan <nome>` que a CLI usa), `plan_sha256`, timecode, segundos,
  segmentos (índice, `source_id` e intervalo na fonte), camadas, legendas e uma linha
  `Pedido:` para o usuário completar. Use esse bloco como fonte do pedido de alteração:
  os tempos dele são da fonte e do hash do plano, não precisam ser recalculados;
- botão "Aprovar esta versão" do plano exibido (seção 8).

A interface é só leitura editorial: o agente é quem altera o `plan.json` do plano exibido (`plan.json` da raiz ou
`plans/<nome>/plan.json`). Além da
aprovação humana, ela escreve apenas registros técnicos e derivados temporários próprios. Ao salvar uma versão
válida, a interface recarrega sozinha em até 2 s, mantém o cursor no mesmo tempo, descarta
a seleção e avisa "Plano atualizado". Um plano inválido aparece numa faixa com o código e
a mensagem, e a tela segue na última versão válida, marcada como desatualizada e sem
permitir a aprovação. Traduza o feedback do usuário em alterações no plano, valide com
`plan validate` e deixe a interface recarregar.

A mídia leve é automática e o play nunca espera o episódio: o trecho do cursor vem
primeiro e, com uma página aberta, o servidor pré-carrega o episódio inteiro em segundo
plano, em volta do cursor (as janelas seguintes, depois as anteriores próximas e então o
resto), e a timeline mostra as regiões já prontas. Levar a agulha a outro ponto reordena
a pré-carga sem refazer o que está pronto; sem página aberta ela para. O preparo de fundo
usa no máximo duas das três vagas de FFmpeg da sessão, com prioridade abaixo do normal no
Windows, e deixa uma para o cursor. O vídeo composto usa janelas nominais de 5 s
ajustadas à grade de quadros e a do cursor chega ao navegador em fragmentos enquanto é
codificada, sem esperar a fonte inteira virar proxy. O áudio contínuo do episódio é
codificado uma vez, desde a origem, e servido do disco de qualquer ponto: buscar ou
voltar a um trecho já tocado reaproveita vídeo e áudio sem esperar. Com GPU NVIDIA
disponível a revisão a usa na leitura dos originais e nos proxies automáticos, e volta à
CPU sem erro. Não prometa latência fixa nem 4K em tempo real. Falta de espaço ou falha
de preparo aparece como erro seguro.

Os derivados automáticos (janelas, proxies e áudio contínuo) ficam em
`<workdir>/.tmp/.review-cache` e persistem depois de fechar a página e de `ui stop`:
reabrir a interface, mesmo outro dia, reaproveita o que continua válido. O cache é
chaveado pelo conteúdo de cada janela, então alterar o plano refaz só as janelas cujo
conteúdo mudou (encurtar um trecho do início desloca e refaz as seguintes); fonte
alterada (tamanho ou `mtime_ns`) ou checksum divergente refaz o derivado afetado. O teto
é de 30 GiB por trabalho (medido em `1/2`: 0,70 GiB e 2,89 GiB em dois episódios de
cerca de 7 e 10 min; `Full` não foi medido). Acima do teto saem primeiro as janelas, depois o áudio e por
último os proxies que a versão exibida não usa; o que ela usa não sai. Sob pressão de
disco o descarte vai além e, sem nada descartável, o preparo falha com erro seguro, sem
derivado parcial. Cada página renova seu vínculo a cada 30 s, inclusive pausada; sem
renovação por 120 s, ele expira. Fechar a última página ou executar `ui stop` interrompe
o preparo, mas mantém o cache. Fontes, `plan.json`, `approval.json`, `preview.mp4`,
`full.mp4` e proxies CLI são preservados.

O ganho de sonoridade medido também é um derivado do cache (`<chave>.gain`), com o mesmo
teto, a mesma pressão de disco e o mesmo `ui clean`; alterar alvo, teto ou mix mede de novo.
O servidor grava o diagnóstico em `<workdir>/.tmp/ui-server.log` (1 MiB por geração, mais
uma geração anterior `ui-server.log.1`, só no Windows). Quando uma janela da revisão for
interrompida, a linha `ui: janela da revisão interrompida na etapa <etapa> (saida=<código
do FFmpeg>, motivo=<motivo>, <Tipo>)` traz o motivo, um entre `saida_ffmpeg`, `preempcao`,
`abandono` e `validacao_publicacao`, sem caminho nem token. Leia esse arquivo, e não o
`stderr` do `ui start` (que é descartado), ao investigar "Não foi possível preparar este
trecho"; `abandono` é a página que desistiu do pedido e não é falha do plano.

O comando explícito abaixo continua opcional para manter proxies em `<workdir>/proxy/`
entre revisões ou usá-los na preview:

```text
.venv\Scripts\python.exe -B -m editor proxy build --workdir "<workdir>" [--source-id "<id>"] --json
```

Ele decodifica cada fonte inteira, reutiliza proxies válidos e refaz os obsoletos.
A revisão só reutiliza um proxy CLI quando seu checksum SHA-256 confere; um proxy antigo
sem checksum continua aceito pela CLI/preview, mas a revisão lê o original até haver
um derivado automático válido. Não apague nem refaça o proxy antigo apenas para abrir
a interface. A detecção de mudanças na fonte usa tamanho e `mtime_ns` e não percebe
uma troca que preserve ambos; os hashes completos da aprovação continuam protegendo
a full. Derivados de revisão e proxies não entram no hash de aprovação, e a full
sempre usa os originais.

Ao terminar a revisão (depois da full, ou quando o usuário desistir), encerre a interface:

```text
.venv\Scripts\python.exe -B -m editor ui stop --workdir "<workdir>" --json
```

`data.state` é `stopped`, ou `not_running` sem instância (exit 0). O encerramento também
encerra os FFmpeg filhos e mantém o cache da revisão. Uma instância esquecida encerra
sozinha após 2 h sem pedidos, e são no máximo duas sessões de navegador por instância,
com até três FFmpeg por sessão compartilhados entre reprodução, vídeo preparado, áudio e
proxy. Preparo em segundo plano cede prioridade ao trecho solicitado pelo usuário.

#### Ciclo de vida da interface

- `--workdir` sempre absoluto em `ui start` e `ui stop`, o mesmo caminho nos dois.
- Na resposta `started`, anote o `pid` e a `porta` (`data.pid` e `data.port`).
- Encerre a interface só por `editor ui stop --workdir "<workdir>" --json` no mesmo
  trabalho, nunca por encerramento de árvore de processos (`taskkill /T` ou parecido):
  ele pode atingir o processo errado, e o `ui stop` só encerra o pid cuja identidade provou
  pela porta.
- Desde a 2.2.1, sem o registro do servidor, `ui stop` e `ui start` o acham pela posse do
  servidor. Se a posse existe e o servidor não prova a identidade, a resposta é
  `UI_STOP_FAILED` ou `UI_START_FAILED`: relate ao usuário, sem forçar o encerramento e
  sem subir outro servidor ao lado.

#### Limpar o cache da revisão (só com o trabalho encerrado)

O cache sobrevive ao `ui stop` de propósito: depois da `full.mp4` o cliente pode reprovar
a versão, e a revisão recomeça reaproveitando o que já foi preparado. Por isso:

- não limpe o cache logo depois de gerar a `full.mp4`, nem durante a revisão, nem com a
  full em avaliação pelo cliente;
- só sugira a limpeza quando o usuário declarar o trabalho encerrado (full aceita pelo
  cliente ou publicada), e rode o comando somente se ele aceitar;
- pare a interface antes (`ui stop`); com ela aberta o comando recusa e nada é apagado.

```text
.venv\Scripts\python.exe -B -m editor ui clean --workdir "<workdir>" --json
```

`data.state` é `cleaned`, ou `empty` sem cache (idempotente), com `files` e `bytes`
apagados e `preserved` (arquivos em quarentena que ficaram). O comando apaga só o conteúdo
próprio de `.tmp/.review-cache` e nunca toca as fontes, `plan.json`, `approval.json`,
`preview.mp4`, `full.mp4` nem `proxy/`. Com planos extras, protege as fontes de todos os
planos (a raiz e `plans/<nome>/`) e nunca toca `plans/`; um `plan.json` ilegível preserva o
que não tem identidade provada e entra em `data.unreadable_plans`, e `plans/` inseguro
(link ou mais de 100 planos) recusa com `UI_CLEAN_UNSAFE`, até sem cache. Os erros não
levam caminho na mensagem:
`UI_CLEAN_RUNNING` (interface aberta: rode `ui stop` e repita), `UI_CLEAN_BUSY` (outra
operação da interface em andamento: tente de novo), `UI_CLEAN_UNSAFE` e
`UI_CLEAN_NOT_OWNED` (o cache tem link ou entrada que não se prova própria; nada é
apagado, e não force nem apague à mão sem avisar o usuário) e `UI_CLEAN_FAILED` (falha de
disco ao apagar: rode de novo).

#### Preview como exportação opcional

`render preview` continua disponível como exportação, não como etapa obrigatória, e não
afeta a aprovação. Use-a quando o usuário quiser um arquivo para assistir fora da
interface ou quando você precisar de quadros para a sua própria auditoria (a seção 7
extrai frames de `preview.mp4`, pois `extract frames` lê arquivos e não a interface):

```text
.venv\Scripts\python.exe -B -m editor render preview --workdir "<workdir>" --json
```

O atalho `preview` equivale ao longo acima com envelope `render preview`. Os longos permanecem válidos.

`render preview` e `render full` aceitam `--accel gpu` (padrão `none`), que usa decode CUDA e NVENC e cai
para CPU se a GPU falhar. Ele deixa o render até 8x mais leve para a CPU, mas não é mais rápido; use
somente quando `capabilities` informar `render.gpu_acceleration.status` como `available` e o usuário
precisar da CPU livre. O envelope informa o modo realmente usado em `video.accel`.

Os renders leem só os trechos das fontes que a timeline usa (janelas de decode), por padrão e
sem flag; `data.decode` informa se isso ocorreu. A preview usa `--proxy auto` (padrão), que lê
o proxy válido de cada fonte e o original das demais; `--proxy off` lê só os originais. O
envelope informa `data.proxy` com `sources` e `stale`.

Ainda não peça aprovação: execute primeiro o gate editorial e visual da seção 7. Se o
usuário disser apenas “parece bom”, registre isso como feedback e conclua as auditorias
obrigatórias. Não interprete aprovação implícita nem pule o gate.

### 7. Auditar a versão antes de pedir aprovação

A versão revisada só fica elegível para aprovação depois de duas provas independentes:
validação estrutural do plano e inspeção editorial/visual da mídia renderizada (o
usuário assistindo à montagem na interface e os quadros que você extrai da
`preview.mp4` exportada). Passar no `plan validate` ou abrir a interface com sucesso não
substitui assistir à montagem. Se qualquer uma das duas provas faltar,
não peça aprovação e não rode a operação `approve`.

#### 7.1 Prova estrutural

Execute novamente os comandos que certificam o contrato e, para a inspeção por quadros,
a saída exportada:

```text
.venv\Scripts\python.exe -B -m editor plan validate --workdir "<workdir>" --json
.venv\Scripts\python.exe -B -m editor render preview --workdir "<workdir>" --json
```

Registre o resultado como evidência estrutural, incluindo a timeline, os cortes,
as camadas, as fontes e os caminhos dos artefatos. Essa prova confirma que o
plano é permitido e que a preview é um MP4 válido, mas não confirma continuidade,
legibilidade ou intenção editorial.

#### 7.2 Auditoria temporal e editorial

Cruze cada fronteira de segmento e cada corte com o campo `words[]` e as palavras publicadas em
`<workdir>\analysis\transcription\<source-id>.json`. Para cada fronteira, registre
se ela preserva a palavra inteira, termina em uma pausa natural ou remove fala de
forma intencional. Não use apenas o nível de áudio para classificar uma pausa.

Extraia frames nos dois lados dos cortes que envolvam movimento, revelação visual
ou mudança de enquadramento. Use os tempos reais do plano e da transcrição, não
valores inventados:

```text
.venv\Scripts\python.exe -B -m editor extract frames --workdir "<workdir>" --source-id "preview" --input "<workdir>\preview.mp4" --timestamps "<corte-1-0.5>,<corte-1>,<corte-1+0.5>" --json
```

Repita a extração para o início e fim de cada movimento e para o último segundo
do vídeo. Com `reframe`, extraia também um frame da preview em cada keyframe (tempo
da timeline = início do segmento na timeline + `t_s`) e confira se o sujeito está no
enquadramento esperado e dentro das zonas seguras. Na auditoria, confirme
continuidade de ação, olhar, enquadramento e áudio; confirme que o movimento não
corta o assunto nem começa ou termina de forma abrupta; e confirme que o último
plano e o áudio encerram naturalmente, sem frame preto, congelamento ou corte
prematuro.

#### 7.3 Auditoria visual do lettering

Assista à montagem em tamanho normal (na interface em `Full`, ou na `preview.mp4`)
e confira cada camada de texto. A validação
estrutural só prova que a fonte e a geometria são aceitas pelo schema. A inspeção
visual deve confirmar a fonte real, a caixa, a safe area, a quebra de linha, o
contraste, o tamanho e a leitura, sem texto cortado ou sobreposto a informação
essencial. Se houver dúvida de leitura, ajuste o plano (por exemplo com `shadow` ou
`outline`), valide e deixe a interface recarregar (ou gere outra preview, se exportou uma).

#### 7.4 Decisões humanas e resumo de exclusões

Antes de pedir aprovação, apresente um resumo textual com uma decisão humana para
cada item aplicável:

- falas em idioma diferente do destino: manter o original, traduzir ou legendar,
  com intervalo e justificativa;
- arquivos excluídos: ID ou caminho declarado e motivo da exclusão;
- falas removidas intencionalmente: fonte, intervalo, palavras afetadas e motivo,
  separadas de pausas naturais;
- cortes, movimentos, encerramento e textos: observação objetiva e evidência usada.

Não traduza, escolha cortes ou declare qualidade editorial automaticamente. Quando
um item não se aplicar, registre explicitamente “não se aplica”. O resumo e as
evidências precisam estar completos antes de perguntar ao usuário se a versão
está aprovada.

O gate só passa quando os estados abaixo forem verdadeiros ao mesmo tempo:

1. `plan validate` e `render preview` passaram, prova estrutural registrada.
2. A montagem foi assistida (na interface ou na preview) e os frames de cortes,
   movimentos e encerramento foram conferidos, prova visual registrada.
3. As decisões sobre tradução, arquivos excluídos e fala removida estão no resumo.

Se algum estado estiver ausente, corrija o plano ou a análise e repita a validação
e a revisão (e a preview, se exportou uma). Somente depois mostre o resumo ao usuário
e solicite a aprovação explícita.

### 8. Registrar a aprovação e gerar a full

A aprovação é do usuário e vale para a versão que ele viu. Ela vincula o hash canônico
do plano (`plan_sha256`) e o SHA-256 de cada fonte declarada em `approval.json`
(schema_version 2); a preview, a resolução assistida e a qualidade da full não entram.
Há dois caminhos, e o agente não escolhe a aprovação por ele:

1. **Pela interface (caminho padrão).** O usuário clica em "Aprovar esta versão" e
   confirma o popup, que mostra o arquivo do plano exibido (`plan.json` da raiz ou
   `plans/<nome>/plan.json`), o hash curto, a duração e a nota "visualizado com
   proxy" quando for o caso. A interface envia o plano, o `plan_sha256` e a impressão das
   fontes da versão exibida, e a aprovação é gravada só no `approval.json` desse plano; se o
   plano ou uma fonte mudou desde o carregamento, é recusada com `APPROVAL_PLAN_CHANGED`,
   sem gravar nada, e a interface recarrega para ele revisar a versão atual. Como na CLI,
   `SOURCE_ID_CONFLICT` (o mesmo `source_id` com arquivos diferentes entre os planos) recusa a
   aprovação antes de gravar. O selo do topo é do plano exibido: "Aprovado às HH:MM" e, se o
   plano mudar depois, "Aprovação desatualizada". O botão fica desabilitado com o plano
   inválido ou desatualizado.
2. **Pela CLI**, somente após uma confirmação clara do usuário no chat, como "Aprovado,
   pode gerar a versão final". `approve` não exige `preview.mp4` e grava o mesmo
   registro v2:

```text
.venv\Scripts\python.exe -B -m editor approve --workdir "<workdir>" --json
```

Com a aprovação gravada, gere a versão final:

```text
.venv\Scripts\python.exe -B -m editor render full --workdir "<workdir>" --json
```

O atalho `full` equivale a `render full` com envelope canônico. `init`, `approve`, `ui` e `capabilities` não têm atalhos e permanecem inalterados.

`render full` recalcula o plano e as fontes e só então publica `full.mp4`; o envelope
informa `approval` com `approved_at` e `plan_sha256`. Se o editor responder
`APPROVAL_STALE` (plano ou fonte mudou depois da aprovação, ou o registro é o v1 de
versões anteriores à 2.0.0, que vinculava a preview), não force a execução: deixe o
usuário revisar a versão atual do mesmo plano na interface e aprovar de novo. `APPROVAL_REQUIRED`
significa que ainda não há aprovação.

Com `audio_processing.normalize_loudness` ligado, a full aplica um ganho estático medido
de verdade e o envelope traz `data.audio.loudness` com `target_lufs`, `integrated_lufs`,
`true_peak_dbfs`, `gain_db`, `tolerance_lu` e `within_tolerance`; sem normalização o campo
não existe. Se `within_tolerance` for falso, o envelope traz `warning`
`integrated_lufs_outside_tolerance`: a sonoridade medida ficou a mais de 1 LU do alvo
porque ele não cabe no teto do limiter ou, sem limiter, no pico de -1 dBFS. O valor alcançado
depende do material e do pico real do AAC, que o editor confere e que pode rebaixar o ganho
(no episódio de referência, alvo -9 com teto -2,5 saiu em -13,1 LUFS), então não há platô
fixo a prometer. O comando termina com sucesso; informe o
valor medido ao usuário e, se ele quiser o alvo, proponha um `target_lufs` mais baixo ou um
teto mais alto, sem aplicar a troca sozinho. O alvo do plano vale como pedido e não precisa
mais ser compensado à mão: use o `target_lufs` que o canal quer e confira o campo.

#### Qualidade da full (`--quality`)

`render full` (e o atalho `full`) aceita `--quality standard|high|max`, padrão `standard`. A opção
escolhe só o preset de qualidade do vídeo e existe apenas na full: a preview usa sempre `standard`
(`render preview --quality` é recusado), e a escolha não entra no plano, no hash nem em
`approval.json`, então a mesma aprovação vale para uma full re-renderizada com outra qualidade. O
envelope informa o preset usado em `video.quality` e `capabilities` lista os presets e os parâmetros
em `render.quality`. Valor fora da lista é recusado com `ARGUMENT_INVALID`, sem renderizar.

| Preset | CPU (`libx264`) | GPU (`--accel gpu`, NVENC) | Uso |
|---|---|---|---|
| `standard` | `crf 23` | `cq 31` | padrão: conferência e entrega leve |
| `high` | `crf 18` | `cq 22` | entrega final |
| `max` | `crf 14` | `cq 18` | entrega final de filmagem de câmera em 2,7K ou 4K, quando o bitrate da full ficou abaixo do da fonte |

`high` e `max` reduzem `crf` e `cq` pela equivalência de SSIM medida (o `cq` de cada preset acompanha o
SSIM do `crf` do mesmo nome) e, na GPU, fixam o nível H.264 5.2: sem ele o NVENC limita a full a cerca de
17 Mb/s e `max` sairia igual a `high`. Se o fallback trocar a GPU pela CPU, vale o `crf` do preset
pedido. Custo medido, como **orientação** (fonte sintética exigente de 1080p30, i5-13600K e RTX 3060 Ti; o
efeito real depende da fonte): o arquivo cresce 2,1x no `high` e 3,3x no `max` em relação ao
`standard` na CPU (3,2x e 4,9x na GPU, onde o `standard` é menor; 4,4x no `max` da CPU com ruído leve)
e o tempo de codificação da CPU sobe até 1,3x no `high` e 1,7x no `max` (praticamente igual na GPU).
Depois da full, meça o bitrate com `ffprobe` e, se ainda ficar abaixo da fonte, suba o preset e avise
o usuário do tamanho final.

```text
.venv\Scripts\python.exe -B -m editor render full --workdir "<workdir>" --quality high --json
```

### 9. Entregar o resultado

Informe ao usuário o caminho da `full.mp4`, a duração e as principais escolhas
realizadas. Também informe se algo ficou fora do pedido. Encerre a interface com
`ui stop`, mas não limpe o cache da revisão agora: o cliente pode reprovar a full, e
`ui clean` só é sugerido quando o usuário declarar o trabalho encerrado (seção 6).
Preserve os artefatos do trabalho para inspeção:

```text
<workdir>\
  .tmp\
  analysis\
  plan.json
  approval.json
  preview.mp4    (opcional, só se exportada)
  full.mp4
  plans\<nome>\  (opcional, planos extras: plan.json, approval.json, preview.mp4 e full.mp4 de cada um)
  analysis\
  frames\
```

## Comunicação com o usuário

O usuário não precisa conhecer nomes de comandos, JSON, hashes ou codecs. Faça as
perguntas em linguagem editorial comum e mostre apenas o necessário para ele
decidir. Detalhes técnicos entram na resposta somente quando explicam um bloqueio
ou uma limitação real.

O fluxo termina em uma destas condições:

- `full.mp4` foi gerada e entregue;
- faltam arquivos ou dependências locais, com orientação objetiva para resolver;
- o usuário ainda precisa decidir algo editorial;
- o usuário pediu para parar.
