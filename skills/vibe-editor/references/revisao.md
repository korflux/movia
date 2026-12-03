# Interface de revisão em detalhe

Referência da skill `vibe-editor` (ver `SKILL.md`, seção 6). Leia quando precisar explicar a interface ao usuário, investigar lentidão ou falha de preparo, limpar o cache ou exportar a preview.

#### O que o usuário tem na interface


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
  áudio mudo e mostra "Medindo sonoridade" até a estimativa do ganho (o primeiro terço da
  medição, mais ou menos); depois o áudio toca com a estimativa e o aviso passa a
  "Confirmando sonoridade" enquanto o ganho final é medido no AAC. Quando termina, o áudio
  segue com o mesmo ganho da full (a página só o reabre se o final diferir da estimativa,
  em geral por décimos de dB), sem recarregar a página. É espera, não falha: não é preciso reabrir nem recarregar a
  página. Fechar a página não cancela a medição, que segue no servidor; se ela for
  interrompida, a reabertura retoma das passadas já guardadas, sem recomeçar do zero.
  A janela da revisão de um segmento com zoom (`reframe` ou `motion`) não perde mais
  quadro, e a full e a preview mantêm os mesmos quadros.
  Confira a normalização final na full;
- timeline com vídeo, camadas, áudio (cortes J/L passando do limite do segmento),
  trilhas e legendas, com seleção de trecho por Shift e arraste, pelas teclas I e O ou
  por Alt e clique. Quando o plano declara `audio_tracks`, a timeline mostra uma faixa por papel (Voz, Música e Efeitos),
  só dos papéis usados, abaixo do áudio dos segmentos; trilhas sobrepostas do mesmo papel ficam em linhas separadas.
  Cada bloco desenha as rampas de fade e, só quando o ganho varia, a linha de ganho; a dica do bloco traz o papel,
  os intervalos e o valor em dB sob o ponteiro. Alt e clique num bloco seleciona o intervalo exato da trilha. Um corte
  com `crossfade` mostra duas rampas cruzadas sobre a hachura J/L, e o mesmo corte sem `crossfade` mostra só a
  hachura. As trilhas que cruzam o trecho aparecem na seção "Trilhas" do painel "Trecho", depois de
  "Segmentos". Plano sem `audio_tracks` e sem `crossfade` mantém a timeline e o painel de antes;
- modo Fonte, que toca cada fonte inteira e mostra o que foi usado e o que foi descartado;
- seletor de plano na barra superior, que só aparece quando o trabalho tem planos além da raiz
  (`plans/<nome>/plan.json`): a raiz é "Raiz (plan.json)" e cada plano da pasta aparece com o nome. A escolha é
  por página (duas abas podem mostrar planos diferentes) e a interface lembra o último plano usado no
  trabalho. Um plano ilegível ou inválido aparece marcado como "inválido" (também por escrito, não só pela
  cor), mostra o erro na faixa de estado e não abre revisão nem aprovação; os outros planos seguem normais.
  Trocar de plano com o player tocando pausa a reprodução, e ela não volta sozinha;
- "Copiar para IA": copia o trecho selecionado, com a linha `Plano:` (a raiz, sem `--plan`, ou o nome do
  plano com o `--plan <nome>` que a CLI usa), `plan_sha256`, timecode, segundos,
  segmentos (índice, `source_id` e intervalo na fonte), camadas, legendas, a seção `Trilhas:` (só quando o plano
  declara `audio_tracks`: cada trilha que cruza o trecho, com índice, `role`, `source_id`, intervalo na fonte e posição
  na montagem, e `em loop` quando ela repete; `- nenhum` se nenhuma cruza) e uma linha
  `Pedido:` para o usuário completar. Use esse bloco como fonte do pedido de alteração:
  os tempos dele são da fonte e do hash do plano, não precisam ser recalculados;
- magnetismo na seleção: ao marcar com Shift e arraste ou mover as alças I e O, a borda gruda no início ou no fim de um
  bloco, no cursor ou na outra marca (num raio de 8 px), com uma guia que diz onde grudou; Ctrl solta o ímã;
- duplo clique num segmento, áudio, trilha ou camada de vídeo abre a fonte inteira no ponto de entrada, com o trecho
  destacado e a faixa "Aberta pelo segmento N", que tem "Voltar para a montagem";
- botão direito na timeline (ou a tecla Menu): "Excluir" ou "Alterar…" para o item sob o ponteiro, o quadro do
  cursor ou o trecho marcado, com o pedido escrito na hora. Cada pedido entra na aba "Pedidos" do painel, e
  "Copiar pedidos para IA" copia todos juntos: o cabeçalho com `Trabalho:`, a linha `Plano:` e o `Plano (SHA-256):`, e
  uma linha numerada por pedido com a ação ("Excluir" ou "Alterar"), o alvo (item, quadro, trecho, quadro da fonte ou
  trecho da fonte), os tempos (timecode e segundos), os segmentos ou o lugar da fonte na montagem e, no "Alterar",
  `Pedido: "<texto>"`. Use esse bloco como a lista de mudanças a fazer: os tempos são da versão do hash. A lista some
  quando o plano muda de versão, porque os tempos deixam de valer;
- edição do texto da legenda: duplo clique na legenda, "Editar texto" no botão direito ou o lápis na seção Legendas do
  painel abrem um campo com o texto atual (até 200 caracteres). Salvar grava direto no `plan.json` do plano exibido, só
  o `text` daquele item (todas as aparições dele mudam), e só se o plano ainda é a versão da tela; se o agente mudou o
  plano no meio, nada é gravado e o campo mantém o texto digitado. Depois de salvar o hash muda e uma aprovação anterior
  fica desatualizada. Por isso releia o `plan.json` antes de cada edição sua. Tempos, estilo e posição da legenda
  continuam com o agente;
- botão "Aprovar esta versão" do plano exibido (seção 8).

#### Pré-carga, cache, diagnóstico e proxies explícitos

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
afeta a aprovação. Exporte-a só quando o usuário pedir um arquivo para assistir fora da
interface. Não a exporte para a sua auditoria: os quadros da seção 7 saem da própria
montagem por `extract frames --timeline`, sem `preview.mp4`:

```text
.venv\Scripts\python.exe -B -m editor render preview --workdir "<workdir>" --json
```

O atalho `preview` equivale ao longo acima com envelope `render preview`. Os longos permanecem válidos.

`render preview` e `render full` aceitam `--accel gpu` (padrão `none`), que usa decode CUDA e NVENC e cai
para CPU se a GPU falhar. Na preview ele deixa o render até 8x mais leve para a CPU, mas não é mais rápido.
Na full, que desde a 2.25.0 sai em trechos paralelos (`data.decode.chunks`), passe `--accel gpu` sempre que
`capabilities` informar `render.gpu_acceleration.status` como `available`: os trechos dividem a CPU e o NVENC
tira deles a codificação. O envelope informa o modo realmente usado em `video.accel`.

Os renders leem só os trechos das fontes que a timeline usa (janelas de decode), por padrão e
sem flag; `data.decode` informa se isso ocorreu. A preview usa `--proxy auto` (padrão), que lê
o proxy válido de cada fonte e o original das demais; `--proxy off` lê só os originais. O
envelope informa `data.proxy` com `sources` e `stale`.
