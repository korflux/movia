# Recursos do plano

Referência da skill `vibe-editor` (ver `SKILL.md`, seção 5). Leia a seção do recurso que o plano vai usar: filtro livre, sombra e contorno, caixa de fundo, trilhas de áudio, ducking, crossfade, proporção e reenquadramento, cor, acabamento global e vários planos.

#### Filtro FFmpeg livre (`filter`)

Quatro pontos do plano aceitam uma cadeia de filtros FFmpeg em texto, que entra no
mesmo grafo da full, da preview e da revisão e no hash da aprovação:

| Campo | Onde entra |
|---|---|
| `segments[].video.filter` | no fim do vídeo do segmento, antes da montagem |
| `segments[].audio.filter` | no áudio do segmento, depois das faixas somadas e antes do crossfade (recusado em `mute`) |
| `profile.filter` | na montagem inteira, depois de letterbox, grão e vinheta e abaixo das camadas e legendas |
| `audio_processing.filter` | no mix inteiro, antes da normalização e do limiter (a sonoridade mede o resultado filtrado) |

```json
{"video": {"source_id": "main", "in_s": 12, "out_s": 18, "fit": "crop", "filter": "eq=contrast=1.1:saturation=1.2,unsharp=5:5:0.6"},
 "audio": {"mode": "keep", "tracks": [{"source_id": "main", "in_s": 12, "out_s": 18, "gain_db": 0}], "filter": "highpass=f=80,acompressor=threshold=0.1:ratio=3"}}
```

Regras, conferidas pelo `plan validate` (`PLAN_INVALID` com o caminho do campo e o
motivo):

- cadeia linear de até 4.096 caracteres, filtros separados por vírgula, sem `[`, `]` e
  `;`; vírgula dentro de um valor vai entre aspas simples ou com `\,`;
- só filtros de uma entrada e uma saída do tipo do campo; a lista exata está em
  `capabilities` (`operations.plan_filter`);
- recusados: filtros que leem ou gravam arquivo (`lut3d`, `subtitles`, `ass`, `sendcmd`,
  vidstab), que mudam o tempo ou o número de quadros (`setpts`, `atempo`, `fps`,
  `zoompan`, `minterpolate`, `reverse`) e os de hardware (`*_cuda`), e qualquer opção que
  aponte para arquivo (`fontfile`, `textfile`, `file`); `drawtext` só com opções
  nomeadas;
- depois da cadeia o vídeo volta ao canvas cobrindo-o pelo centro (um `crop` vira
  aproximação), ao pixel quadrado e ao `yuv420p`, e o áudio a 48 kHz estéreo.

O que foi recusado entra por um derivado (seção anterior). Valores em pixel valem no
canvas de cada render (não escalam na preview nem nas frações), e expressões de tempo
(`t`, `n`) e filtros com estado recomeçam no instante em que a revisão começa a tocar:
confira o efeito na full quando ele depender disso.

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
  dê folga à caixa, ou use a caixa de fundo `box`, que já desloca o texto pela folga.

#### Caixa de fundo do texto (`box`)

A camada `text` e o `captions.style` aceitam `box` opcional, uma caixa colorida atrás do
texto para ele ler sobre qualquer fundo. Em camada `image` ou `video` o plano é recusado.

```json
{"type": "text", "start_s": 3.0, "end_s": 6.5, "x": 0.04, "y": 0.78, "width": 0.92, "height": 0.14,
 "text": "Nome do lugar", "font": "Arial", "size_px": 70, "color": "#FFFFFF", "align": "center", "wrap": true,
 "box": {"color": "#000000", "opacity": 0.6, "padding_px": 16}}
```

- Os campos são opcionais e `box: {}` vale caixa preta opaca com folga 10: `color`
  (`#RRGGBB`, padrão `#000000`), `opacity` (de 0 a 1, padrão 1), `padding_px` (inteiro de
  0 a 100, padrão 10), a folga entre o texto e a borda da caixa, e `mode` (`block`, padrão,
  ou `line`). Campo desconhecido, tipo errado ou valor fora da faixa é `PLAN_INVALID`.
- `padding_px` vale na largura da full, como o `size_px`, e a preview o escala na mesma
  proporção. O texto entra deslocado pela folga dentro da caixa da camada e a quebra
  automática desconta as duas folgas, igual na preview e na full.
- Com `mode: "block"` a caixa é uma só para o bloco inteiro, com a largura da linha mais
  longa e posicionada pelo `align`; com `mode: "line"` cada linha ganha a própria caixa, da
  largura dela (o estilo comum de legenda de rede social). A ordem é caixa embaixo, sombra
  sobre ela e texto com contorno por cima.
- A caixa também é recortada pela caixa da camada: se o bloco mais as duas folgas não
  couber na altura dela, aumente `height` ou reduza a folga. Na legenda, a caixa fica
  ancorada na base da caixa da legenda, como o texto.
- Mudar a caixa muda o hash e exige nova aprovação; plano sem `box` sai como antes.

#### Trilhas de áudio com posição própria (`audio_tracks`)

Use `audio_tracks` quando o som precisa atravessar os cortes do vídeo: música de fundo sob vários segmentos, um efeito sonoro num instante exato, uma voz extra (narração) sobre a montagem. É uma lista de topo opcional, ao lado de `segments`. O áudio de cada segmento (`keep`, `mute`, `replace`, `mix` e os cortes J/L) não muda: as trilhas somam por cima, inclusive sob um segmento `mute`, e entram no mix antes da normalização e do limiter, então `normalize_loudness` e `limiter` valem para o mix inteiro.

```json
{"audio_tracks": [
  {"source_id": "musica-01", "role": "music", "start_s": 2.0, "end_s": 8.0, "in_s": 10.0, "gain_db": -18,
   "fade_in_s": 1.0, "fade_out_s": 1.5, "gain_points": [{"t_s": 1.0, "gain_db": 0}, {"t_s": 3.0, "gain_db": -12}]}
]}
```

Cada item exige `source_id` (qualquer fonte declarada com áudio compatível, inclusive uma que nenhum segmento usa), `role` (`voice`, `music` ou `effect`; é o barramento do ducking, só `music` é reduzida), `start_s` e `end_s` (tempos da timeline, com `0 <= start_s < end_s` e `end_s` até a duração da montagem). São opcionais `in_s` (início na fonte, padrão 0), `gain_db` (padrão 0), `loop` (padrão `false`), `fade_in_s`, `fade_out_s` e `gain_points`. `fade_in_s`, `fade_out_s` e o `t_s` de cada ponto contam do início da trilha, não da timeline, como o `t_s` do `reframe`. Os fades são lineares e a soma deles não passa da duração da trilha. `gain_points` é uma lista de `{t_s, gain_db}` em ordem estritamente crescente de `t_s` dentro da trilha: o ganho é linear em dB entre os pontos, vale o do primeiro ponto antes dele e o do último depois, e soma ao `gain_db` da trilha. Sem `loop`, a fonte precisa cobrir `in_s` mais a duração da trilha; com `loop`, a fonte é repetida a partir de `in_s` até o fim da trilha.

Limites: até 32 trilhas por plano, até 64 pontos de ganho por trilha, e `gain_db` de -60 a +12 dB na trilha e em cada ponto. Qualquer violação, campo desconhecido ou `role` fora da lista retorna `PLAN_INVALID`. Para abaixar a música sozinha sob a fala, use `audio_processing.ducking` (seção abaixo); para um ajuste pontual, use `gain_db` ou `gain_points` nos trechos de fala. Alterar uma trilha muda o hash e exige nova aprovação antes da full. A revisão na interface toca as trilhas e a full e a preview soam iguais; a timeline as desenha, e o uso das fontes, o painel "Trecho" e o "Copiar para IA" as listam (seção 6). O crossfade entre trilhas está na seção acima.

#### Ducking da música sob a fala (`audio_processing.ducking`)

Ligue o ducking quando houver música em `audio_tracks` (`role: music`) tocando sob a voz e você quiser que ela abaixe sozinha enquanto alguém fala, sem automatizar `gain_points` à mão. O campo fica em `audio_processing` e é `false` por padrão (sem ele o plano, o hash e a full são os de antes); `{}` liga com os padrões e o objeto aceita só `reduction_db`, `attack_s` e `release_s`:

```json
{"audio_processing": {"ducking": {"reduction_db": -14, "attack_s": 0.15, "release_s": 0.8}}}
```

- `reduction_db` é quanto a música abaixa durante a fala, de -40 a 0 dB (padrão -12); `attack_s` é o tempo da descida, de 0,01 a 2 s (padrão 0,1); `release_s` é o tempo da volta, de 0,05 a 5 s (padrão 0,6). `true`, campo desconhecido, tipo errado e valor fora da faixa retornam `PLAN_INVALID`.
- É voz o áudio dos segmentos que não são `mute` (`keep`, `replace`, `mix`) e as trilhas `role: voice`. Só as trilhas `role: music` são reduzidas; `effect` e a voz nunca são.
- A fala vem da análise de silêncio das fontes de voz (não da transcrição): rode `analyze audio` em cada fonte de voz ANTES de `render preview`, `render full` e da revisão. `plan validate` não lê a análise e aceita o plano sem ela, mas a preview, a full e a revisão retornam `ANALYSIS_REQUIRED` (fonte sem análise), `ANALYSIS_STALE` (análise de outro arquivo: refaça `analyze audio` sobre a fonte atual) ou `ANALYSIS_INVALID` (artefato que não é um arquivo regular da análise); nada é gravado nesses casos. Mais de 20.000 trechos de fala é `PLAN_INVALID`.
- Mudar qualquer campo do ducking muda o hash e exige nova aprovação antes da full, e refaz a medição de sonoridade da revisão (o áudio da revisão fica mudo até a estimativa do ganho e toca com ela até o final, como em toda mudança de áudio). Refazer a análise de uma fonte de mesmo tamanho e duração pode mudar a curva sem invalidar a aprovação: peça nova aprovação depois de refazer uma análise.
- Sem trilha `music` o ducking não muda o som, mas a preview, a full e a revisão continuam exigindo a análise das fontes de voz. A timeline não desenha o ducking; a revisão toca a mesma curva da full.

#### Crossfade nos cortes J e L (`cuts[].crossfade`)

Num corte J ou L o áudio de um segmento passa para o do outro numa sobreposição de `duration_s`. Ligue `crossfade` quando quiser que essa passagem seja contínua, sem buraco nem soma em nível cheio das duas fontes (duas fontes somadas soam mais altas no meio da sobreposição). O campo é opcional e desligado por padrão: sem ele, o áudio, o hash e a full são os de antes, e só os cortes J e L aceitam o campo.

```json
{"cuts": [{"after_segment": 1, "type": "j", "duration_s": 0.5, "crossfade": true}]}
```

A duração é a `duration_s` do corte, sem outro parâmetro. A curva é equal-power e fixa (sem escolha de curva), o que mantém o nível da soma na sobreposição, e fora dela cada lado soa em nível cheio. O valor precisa ser booleano; qualquer outro retorna `PLAN_INVALID`. Mudar `crossfade` muda o hash e exige nova aprovação antes da full: uma full já aprovada passa a retornar `APPROVAL_STALE`. Corte J ou L com segmento `mute` continua recusado. A full, a preview e a revisão soam iguais, e a normalização e o limiter valem para o mix com o crossfade.

Entre duas `audio_tracks` não há campo de crossfade: ele se faz com `fade_out_s` e `fade_in_s` sobrepostos, o fade-out de uma trilha e o fade-in da outra no mesmo intervalo da timeline (os fades das trilhas são lineares, não equal-power).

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
plataformas mudam a interface: confira os quadros da montagem (`extract frames --timeline`) e ajuste `y` e `height`
do texto e os keyframes.

#### Cor da fonte, LUT de conversão e look (`input_lut`, `look`)

Depois de `plan validate`, leia a cor de cada fonte de vídeo em `data.sources[]`:
`color_space`, `color_transfer`, `color_primaries`, `color_range` (`null` quando o arquivo
não marca; o editor trata a fonte sem marcação como BT.709), `hdr` e `dolby_vision`.

- Fonte em faixa cheia (`color_range` `pc`, como o HEVC `yuvj420p` de algumas câmeras e
  celulares): o editor a converte sozinho para a faixa de TV na saída; não há campo a declarar.
- Fonte HDR (`hdr: true`): usada sem `input_lut`, recebe tone mapping para SDR BT.709 (o
  registro traz `tonemap: true`), ativa cor e a aprovação v3. Com `profile.hdr_tonemap: false`,
  ou com `input_lut` (a LUT do fabricante faz a conversão), fica sem tone mapping e `plan
  validate`, `render preview` e `render full` trazem o aviso `HDR_NOT_TONEMAPPED` com o
  `source_id` em `data.warnings`; repasse-o ao usuário. O tone mapping muda a aparência do
  vídeo: confira na revisão.
- `sources[].input_lut` é o caminho de um `.cube` que converte a fonte (por exemplo, de perfil
  log para BT.709), aceito só em fonte `kind: "video"`, e vale em todo uso dela, no segmento e
  na camada `type: "video"`. Declare-o só quando o usuário disser que gravou em log e indicar a
  LUT do fabricante. Nunca suponha pelo metadado: câmeras que gravam em log costumam marcar
  `bt709` mesmo assim.
- `segments[].video.look` é o look criativo do trecho, um objeto com `path` (o `.cube`) e
  `intensity`, de 0 a 1, padrão 1: 0 é o mesmo que sem look, 1 aplica a LUT inteira e os
  valores do meio misturam a imagem antes e depois dela. Dose a intensidade pelo feedback do
  usuário na revisão, em vez de trocar de LUT a cada pedido de "mais" ou "menos".
- A ordem é fixa: LUT de conversão da fonte, look do trecho e saída de 8 bits BT.709.
- O `.cube` segue a regra das fontes (relativo dentro do trabalho ou absoluto para arquivo
  regular, sem link) e precisa ter extensão `.cube`, até 16 MiB, `LUT_3D_SIZE` de 2 a 65, o
  domínio padrão de 0 a 1 e nenhum `LUT_1D_SIZE`. Fora disso o plano é `PLAN_INVALID`, sem
  gravar nada e sem citar o arquivo na mensagem: peça outro `.cube` ao usuário.

```json
{"source_id": "cam", "in_s": 0, "out_s": 8, "fit": "preserve",
 "look": {"path": "luts/quente.cube", "intensity": 0.6}}
```

Confira a cor na interface em `Full`. Nas frações (`1/2`, `1/3`, `1/4`) a LUT roda sobre a
cópia leve de 8 bits e a página avisa "Cor aproximada nesta resolução; use Full para conferir a
LUT.". Mudar `input_lut` ou `look` muda o plano e exige nova aprovação. A aprovação também
vincula o conteúdo de cada `.cube` e de cada arquivo de fonte tipográfica (seção 8): antes de
trocar um deles depois de aprovar, avise o usuário de que ele precisará revisar e aprovar de novo.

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
  quando há aviso e ele não bloqueia: confira nos quadros da montagem e ajuste `y` e `height`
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
`render full`, `render captions`, `proxy build` e `extract frames --timeline`, e nos atalhos `validate`, `preview`,
`full` e `frames --timeline`. Sem `--plan`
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
