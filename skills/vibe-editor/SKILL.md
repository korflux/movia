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
- Não crie cópias convertidas em silêncio: ao converter uma fonte incompatível ou gerar
  um derivado fora do contrato (seção "Fora do contrato"), informe o usuário do que foi
  feito e do custo (tempo, disco, uma geração de compressão), sem bloquear o trabalho à
  espera de aceite. Os derivados automáticos e temporários da revisão (seção 6) não
  precisam de aviso. Os originais nunca são alterados.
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

No macOS e no Linux o Python do ambiente virtual fica em `.venv/bin/python`:

```text
.venv/bin/python -B -m editor <comando>
```

Os exemplos desta skill e das referências usam a forma do Windows; fora dele, troque
`.venv\Scripts\python.exe` por `.venv/bin/python` e mantenha o resto do comando.

Use `editor <comando>` somente quando o executável instalado estiver confirmado no
ambiente atual.

Para qualquer vídeo, de qualquer pessoa, leia
[references/youtube-editing.md](references/youtube-editing.md) antes de fechar o
briefing. Ele define o padrão de qualidade da skill (processo com prova, cortes que
não comem palavras, texto na tela com fonte, áudio nivelado, imagem íntegra, entrega),
como esse padrão vira campos do plano (inclusive proporção vertical e reenquadramento) e
as limitações do editor (uma proporção por plano). Leia sempre a introdução e as seções
2 (padrão de qualidade) e 3 (estilo); a seção 1 detalha cada etapa do fluxo abaixo e é
lida na etapa correspondente (1.3 na análise, 1.4 no plano, 1.5 na revisão, 1.6 na
auditoria, 1.7 na aprovação), e as seções 4 e 5 na entrega. O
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
ignoradas, e toda saída é H.264/AAC `yuv420p` de 8 bits. O HEVC em faixa cheia (`yuvj420p`)
também entra e sai na faixa de TV. Uma fonte HDR (HLG ou PQ, `color_transfer` `arib-std-b67`
ou `smpte2084`) recebe tone mapping para SDR BT.709 sozinha (`zscale` e `tonemap` com a curva
`hable`); `profile.hdr_tonemap: false` desliga e volta à conversão direta, que sai lavada e
traz o aviso `HDR_NOT_TONEMAPPED`. Uma fonte com
rotação de exibição (vídeo de celular gravado em pé) entra direto: o registro traz
`rotation` e as dimensões já exibidas, em pé, então o encaixe e o recorte do plano partem
do vídeo como o usuário o vê. Uma fonte de taxa de quadros provavelmente variável
(celular que muda a taxa no escuro) traz `variable_frame_rate` no registro e o aviso
`SOURCE_VFR`: converta-a com `source normalize`, que sai em taxa constante, para cortes na
grade e sincronia confiáveis.

Nenhum formato fica de fora. Se o editor recusar uma fonte (`MEDIA_UNSUPPORTED` ou
"não possui formato ou metadados compatíveis", que nomeia o `source_id`), o que
acontece com `.mkv`, `.webm`, `.avi` e outros contêineres, mais de uma faixa de áudio,
vídeo extra, legenda, VP9, AV1, ProRes, DNxHD, HEVC 4:2:2, 4:4:4 ou 12 bits, FLAC,
Opus e HEIC, converta-a com `source normalize`, que publica em
`<workdir>\sources\derived\<id>` uma cópia que o plano aceita, sem alterar o original:

```text
.venv\Scripts\python.exe -B -m editor source normalize --workdir "<workdir>" --input "<arquivo>" [--source-id <id>] [--audio-stream <n>] --json
```

A cópia grava a rotação nos pixels, sai em taxa de quadros constante e pixel quadrado,
usa H.264 CRF 12 (HEVC Main 10 para fonte de 10 bits, ProRes 4444 para vídeo com alfa,
WAV para fonte só de áudio, PNG para imagem) e traz `<id>.normalize.json` com a receita.
`--audio-stream` escolhe a faixa de áudio (0 é a primeira) quando a gravação tem várias:
pergunte ao usuário qual é a fala principal se não for óbvio. Playlists (HLS, concat)
são recusadas. Informe o usuário do custo (tempo e disco) e use `path` do resultado em
`sources[].path`. Para o diagnóstico manual, leia
[references/source-preparation.md](references/source-preparation.md).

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

#### Cortes de fala e legendas

Para cortar pausas e vícios de fala (`cuts suggest`) ou legendar falas estrangeiras com tempos da fonte
(`captions suggest`), leia [references/analise-fala.md](references/analise-fala.md).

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
fontes quando necessário. Campo desconhecido é recusado; o que o contrato não cobre
entra pelo filtro livre do plano ou por um derivado (seção "Fora do contrato").

Gráfico animado com transparência (lower third, vinheta, transição, tela final) entra
como camada `type: "video"` de uma fonte `kind: "video"` em `.mov` ProRes 4444 com
alfa, nunca como sequência de PNG. Essa fonte só serve à camada: como vídeo de
segmento o plano é recusado. Ela não ganha proxy e a revisão a decodifica pela CPU.

#### Fora do contrato: derivados feitos pelo agente

Nada do que o usuário pede fica de fora por falta de campo no plano. Quando o contrato
não cobre o efeito, escolha o primeiro caminho que resolve:

1. um campo nativo do plano (cortes, `reframe`, `motion`, camadas, cor, áudio);
2. o filtro FFmpeg livre do plano (`filter`, em [references/plano-recursos.md](references/plano-recursos.md)), para efeitos
   que não mudam a duração nem leem arquivo: cor fina (`eq`, `curves`, `colorbalance`),
   nitidez, espelho, desfoque, chroma key sem fundo externo, equalização e compressão do
   áudio;
3. um **derivado** gerado por você com FFmpeg, FFprobe ou Python e importado como fonte
   ou camada: estabilização (`vidstabdetect` e `vidstabtransform`), velocidade, rampa e
   congelamento de quadro, tone mapping de HDR (`zscale` e `tonemap`), interpolação de
   quadros, legenda ASS estilizada, LUT 1D, motion graphics (ProRes 4444 com alfa) e
   qualquer filtro com mais de uma entrada.

Regras do derivado:

- rode cada processo com a lista de argumentos, nunca montando uma linha de shell com
  caminhos ou textos vindos de fora;
- grave só em `<workdir>\sources\derived\`, com nome que siga a regra do `source_id`;
  nunca sobrescreva nem altere um original;
- ao lado de cada derivado grave `<nome>.recipe.json` com o `argv` usado, cada arquivo
  de entrada (caminho, tamanho e SHA-256) e a saída de `ffmpeg -version` (primeira
  linha), para o derivado poder ser refeito igual;
- o derivado entra no plano como qualquer fonte (`sources[].path` relativo à raiz do
  trabalho) e passa pela mesma validação, revisão, aprovação por hash e full. Se ele
  não couber no contrato de mídia, passe-o antes por `source normalize`;
- avise o usuário do que foi gerado, por que e quanto custou (tempo e disco).

Derivado não dispensa a revisão: o usuário aprova a versão com o derivado na timeline,
e a aprovação liga o hash do arquivo, como o de qualquer fonte.

#### Recursos do plano

Os campos de cada recurso, com faixas, padrões, exemplos aceitos pelo validador e limitações, estão em
[references/plano-recursos.md](references/plano-recursos.md). Leia só a seção do recurso que o plano vai usar:

| Recurso | Seção |
|---|---|
| Filtro FFmpeg livre (`filter`) em segmento, perfil e áudio | Filtro FFmpeg livre |
| Sombra e contorno do texto (`shadow`, `outline`) | Sombra e contorno do texto |
| Caixa de fundo do texto e da legenda (`box`, por bloco ou por linha) | Caixa de fundo do texto |
| Trilhas de áudio com posição própria (`audio_tracks`, fades, pontos de ganho) | Trilhas de áudio |
| Música abaixando sob a fala (`audio_processing.ducking`) | Ducking |
| Crossfade nos cortes J e L (`cuts[].crossfade`) | Crossfade |
| Proporção vertical, quadrada ou 4:5 e reenquadramento (`aspect_ratio`, `reframe`) | Proporção e reenquadramento |
| LUT de conversão, look e HDR (`input_lut`, `look`, `hdr_tonemap`) | Cor da fonte |
| Letterbox, grão e vinheta (`profile`) | Acabamento global |
| Mais de uma saída no mesmo trabalho (`--plan`, `plans/<nome>/`) | Vários planos |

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

A interface tem player (resoluções `Full`, `1/2`, `1/3` e `1/4`, velocidades `1x`, `1,5x` e `2x`), timeline com
vídeo, camadas, áudio, trilhas e legendas, modo Fonte, seletor de plano e o botão de aprovação. O detalhe de cada
parte, para explicar ao usuário, está em [references/revisao.md](references/revisao.md). O que o agente usa:

- "Copiar para IA": copia o trecho selecionado, com a linha `Plano:` (a raiz, sem `--plan`, ou o nome do
  plano com o `--plan <nome>` que a CLI usa), `plan_sha256`, timecode, segundos,
  segmentos (índice, `source_id` e intervalo na fonte), camadas, legendas, a seção `Trilhas:` (só quando o plano
  declara `audio_tracks`: cada trilha que cruza o trecho, com índice, `role`, `source_id`, intervalo na fonte e posição
  na montagem, e `em loop` quando ela repete; `- nenhum` se nenhuma cruza) e uma linha
  `Pedido:` para o usuário completar. Use esse bloco como fonte do pedido de alteração:
  os tempos dele são da fonte e do hash do plano, não precisam ser recalculados;
- botão "Aprovar esta versão" do plano exibido (seção 8).

O agente é quem altera o `plan.json` do plano exibido (`plan.json` da raiz ou `plans/<nome>/plan.json`). Única
exceção: o usuário pode corrigir o texto de uma legenda na própria interface, que grava só esse campo; por isso
releia o `plan.json` antes de cada edição (o hash muda e a aprovação fica desatualizada). Fora isso, a interface
grava só a aprovação e derivados temporários. "Copiar pedidos para IA" traz a lista numerada de pedidos do usuário. Ao salvar uma versão
válida, a interface recarrega sozinha em até 2 s, mantém o cursor no mesmo tempo, descarta
a seleção e avisa "Plano atualizado". Um plano inválido aparece numa faixa com o código e
a mensagem, e a tela segue na última versão válida, marcada como desatualizada e sem
permitir a aprovação. Traduza o feedback do usuário em alterações no plano, valide com
`plan validate` e deixe a interface recarregar.

A pré-carga é automática: o trecho do cursor vem primeiro e o servidor prepara o episódio em segundo plano, com
cache persistente em `<workdir>/.tmp/.review-cache` (teto de 30 GiB). Com `normalize_loudness`, o áudio fica mudo
com o aviso "Medindo sonoridade" até a estimativa do ganho e depois toca com ela ("Confirmando sonoridade") até o
ganho final: é espera, não falha. Para investigar "Não foi possível
preparar este trecho", leia `<workdir>/.tmp/ui-server.log`. Cache, diagnóstico, proxies explícitos (`proxy build`),
limpeza (`ui clean`) e a preview opcional estão em [references/revisao.md](references/revisao.md).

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

Ainda não peça aprovação: execute primeiro o gate editorial e visual da seção 7. Se o
usuário disser apenas “parece bom”, registre isso como feedback e conclua as auditorias
obrigatórias. Não interprete aprovação implícita nem pule o gate.

### 7. Auditar a versão antes de pedir aprovação

A versão revisada só fica elegível para aprovação depois de duas provas independentes:
validação estrutural do plano e inspeção editorial/visual da mídia renderizada (o
usuário assistindo à montagem na interface e os quadros da montagem que você extrai com
`extract frames --timeline`). Passar no `plan validate` ou abrir a interface com sucesso não
substitui assistir à montagem. Nenhuma das duas provas exige `render preview`. Se qualquer uma das duas provas faltar,
não peça aprovação e não rode a operação `approve`.

#### 7.1 Prova estrutural

Execute novamente o comando que certifica o contrato:

```text
.venv\Scripts\python.exe -B -m editor plan validate --workdir "<workdir>" --json
```

Registre o resultado como evidência estrutural, incluindo a timeline, os cortes,
as camadas, as fontes e o `plan_sha256`. Essa prova confirma que o plano é permitido,
mas não confirma continuidade, legibilidade ou intenção editorial.

#### 7.2 Auditoria temporal e editorial

Cruze cada fronteira de segmento e cada corte com o campo `words[]` e as palavras publicadas em
`<workdir>\analysis\transcription\<source-id>.json`. Para cada fronteira, registre
se ela preserva a palavra inteira, termina em uma pausa natural ou remove fala de
forma intencional. Não use apenas o nível de áudio para classificar uma pausa.

Extraia frames da montagem nos dois lados dos cortes que envolvam movimento, revelação visual
ou mudança de enquadramento. Os tempos são da timeline (0 até a duração da montagem); use os
tempos reais do plano e da transcrição, não valores inventados:

```text
.venv\Scripts\python.exe -B -m editor extract frames --workdir "<workdir>" --timeline --timestamps "<corte-1-0.5>,<corte-1>,<corte-1+0.5>" --json
```

`--timeline` compõe cada quadro pelo grafo da full, no canvas da full e lendo os originais
(texto, legendas, camadas, `reframe`, acabamento e cor iguais aos da full), e publica os PNGs
em `frames\timeline\` com `manifest.json` (`source.kind` `"timeline"`, `plan_sha256` e o
instante efetivo de cada quadro, colado na grade de quadros). Com `--plan "<nome>"` os quadros
são do plano extra e vão para `frames\timeline-<nome>\`. Não exige preview nem aprovação, e
`--plan` sem `--timeline` é `ARGUMENT_INVALID`.

Repita a extração para o início e fim de cada movimento e para o último segundo
do vídeo. Com `reframe`, extraia também um frame da montagem em cada keyframe (tempo
da timeline = início do segmento na timeline + `t_s`) e confira se o sujeito está no
enquadramento esperado e dentro das zonas seguras. Na auditoria, confirme
continuidade de ação, olhar, enquadramento e áudio; confirme que o movimento não
corta o assunto nem começa ou termina de forma abrupta; e confirme que o último
plano e o áudio encerram naturalmente, sem frame preto, congelamento ou corte
prematuro.

#### 7.3 Auditoria visual do lettering

Assista à montagem em tamanho normal (na interface em `Full`) e confira cada camada de
texto também nos quadros de `extract frames --timeline`, que saem no tamanho da full. A validação
estrutural só prova que a fonte e a geometria são aceitas pelo schema. A inspeção
visual deve confirmar a fonte real, a caixa, a safe area, a quebra de linha, o
contraste, o tamanho e a leitura, sem texto cortado ou sobreposto a informação
essencial. Se houver dúvida de leitura, ajuste o plano (por exemplo com `shadow` ou
`outline`), valide, deixe a interface recarregar e extraia de novo os quadros da montagem.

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

1. `plan validate` passou, prova estrutural registrada.
2. A montagem foi assistida na interface e os frames da montagem de cortes,
   movimentos e encerramento foram conferidos, prova visual registrada.
3. As decisões sobre tradução, arquivos excluídos e fala removida estão no resumo.

Se algum estado estiver ausente, corrija o plano ou a análise e repita a validação
e a revisão (e os quadros da montagem). Somente depois mostre o resumo ao usuário
e solicite a aprovação explícita.

### 8. Registrar a aprovação e gerar a full

A aprovação é do usuário e vale para a versão que ele viu. Ela vincula o hash canônico
do plano (`plan_sha256`) e o SHA-256 de cada fonte declarada em `approval.json`
(schema_version 2). Com camada de texto, legenda, LUT, look ou fonte de vídeo em faixa cheia,
o registro é o schema_version 3, que soma o SHA-256 de cada arquivo de fonte tipográfica
(`fonts`) e de cada `.cube` (`luts`). A preview, a resolução assistida e a qualidade da full
não entram.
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
   registro (v2 ou v3, conforme o plano):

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
`APPROVAL_STALE` (plano, fonte, `.cube` ou fonte tipográfica mudou depois da aprovação; o
registro é o v1 de versões anteriores à 2.0.0, que vinculava a preview; ou é o v2 de um plano
com texto ou faixa cheia aprovado antes da 2.14.0, que pede reaprovação uma vez), não force a
execução: deixe o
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

Arquivo de legenda (`render captions --format srt|vtt`) e qualidade maior da full (`--quality high|max`): leia
[references/entrega.md](references/entrega.md).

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
