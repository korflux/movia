<div align="center">

<img src="docs/media/capa.svg" alt="MovIA: editor de vídeo que agentes de IA operam pela linha de comando, com revisão humana no navegador" width="880">

### Seu agente de IA monta o vídeo. Você revisa, aprova e só então a versão final é renderizada.

MovIA é um editor de vídeo local feito para ser operado por agentes de IA de linha de comando (Claude Code, Codex e
similares). O agente analisa os brutos, escreve um plano JSON e abre uma revisão no navegador; você assiste, marca o que
mudar e aprova. A versão final sai exatamente do plano aprovado, conferido por hash.

[![Licença: FSL-1.1-ALv2](https://img.shields.io/badge/licen%C3%A7a-FSL--1.1--ALv2-FF6A3D)](LICENSE.md)
![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-local-007808?logo=ffmpeg&logoColor=white)
![Windows e macOS](https://img.shields.io/badge/Windows%20%7C%20macOS-local-18C6B4)
![CLI 2.26.0](https://img.shields.io/badge/CLI-2.26.0-3B2A8F)

[Recursos](#recursos) · [Capturas](#capturas) · [Como funciona](#como-funciona) · [Começar](#começar) · [Licença](#licença)

<br>

<img src="docs/media/demo-revisao.gif" alt="Demonstração da revisão: a montagem toca e corta para o b-roll, um trecho é selecionado com I e O, o painel mostra segmentos e camadas com Copiar para IA, e o diálogo de aprovação abre" width="880">

</div>

## Por que o MovIA

Editores de vídeo foram feitos para mãos humanas. Agentes de IA trabalham melhor com comandos previsíveis, entradas
validadas e saídas estruturadas. O MovIA separa os papéis:

- **O agente faz o trabalho braçal.** Transcreve, acha pausas e vícios de fala, monta a timeline, posiciona letreiros,
  reenquadra para vertical, corrige a cor e nivela o áudio, tudo por uma CLI com resposta JSON estável.
- **Você decide.** A revisão abre no navegador com player, linha do tempo e uma lista de pedidos: clique com o botão
  direito no que quer mudar, escreva o que mudar e copie a lista para o agente. Nada vai para a versão final sem a sua
  aprovação.
- **Nada sai da sua máquina.** Mídia, transcrição e render ficam locais. Sem upload, sem serviço remoto, sem conta.

## Recursos

### Revisão no navegador

| | |
|---|---|
| **Montagem** | Player com Full, 1/2, 1/3 e 1/4, velocidade de 1x a 2x, linha do tempo com legendas, texto, camadas, vídeo e trilhas de áudio, e tela cheia (tecla F). |
| **Pedidos para a IA** | Botão direito num bloco, no quadro do cursor ou no trecho de I a O: "Excluir" ou "Alterar…" com uma nota. A aba Pedidos junta tudo, marca cada pedido na timeline e copia a lista pronta para o agente. |
| **Seleção precisa** | I e O, Shift+arraste e Alt+clique, sempre em quadro exato; as bordas grudam em cortes, no cursor e nas marcas (Ctrl solta o ímã). |
| **Modo Fonte** | O bruto inteiro com tira de quadros e forma de onda, o que entrou na montagem e o que ficou de fora. Arrastar a caixa de um trecho usado vira pedido de expandir, encurtar ou mover. Duplo clique num segmento abre a fonte no ponto de entrada. |
| **Legenda corrigida na hora** | Duplo clique na legenda edita o texto direto no plano, sem passar pela IA. |
| **Vários planos** | Um trabalho pode ter versões 16:9, 9:16, 1:1 e 4:5. O seletor mostra a proporção e a situação de cada plano (rascunho, aprovado, aprovação desatualizada); num plano 9:16 o palco vira uma coluna à direita. |
| **Aprovação por hash** | "Aprovar esta versão" grava o SHA-256 do plano e das fontes. Mudou o plano ou um arquivo? A versão final é recusada até nova aprovação. |

### Edição

| | |
|---|---|
| **CLI feita para agentes** | Envelope JSON em `stdout`, códigos de erro estáveis e exit codes fixos. `capabilities` diz ao agente o que está disponível na máquina. |
| **Plano declarativo** | Um `plan.json` (schema v2) descreve segmentos, cortes J e L com crossfade, camadas de texto, imagem e vídeo, legendas e trilhas de áudio. Validado antes de tocar na mídia. |
| **Reenquadramento** | `reframe` por keyframes que acompanha o sujeito sem nunca mostrar borda preta, além de `crop`, `contain` e `motion`. |
| **Transcrição local** | `faster-whisper` na CPU ou na GPU, com sugestão de legendas e de cortes de pausa. Vícios, repetições e hesitações viram candidatos, nunca corte automático. |
| **Áudio** | Trilhas com posição própria, fades e pontos de ganho; a música abaixa sob a fala (ducking); normalização por LUFS medida no AAC final e limiter de pico real, iguais na revisão e na versão final. |
| **Letreiros e legendas** | Texto com sombra, contorno e caixa de fundo (por bloco ou por linha), quebra pela largura real da fonte, e exportação das legendas em SRT ou VTT. |
| **Cor** | LUT `.cube` para converter brutos em perfil log, look criativo com intensidade por trecho, fontes em faixa cheia e HDR (PQ e HLG) convertido para SDR. Letterbox 2.39:1, grão e vinheta. |
| **Qualquer arquivo de entrada** | MP4 e MOV com H.264 ou HEVC de 8 e 10 bits direto da câmera; o resto (outros formatos, vídeo com alfa, rotação, taxa variável) vira fonte por `source normalize`, sem tocar no original. |
| **Filtro FFmpeg livre** | Quando o plano não tem o campo, o agente pode usar uma cadeia de filtros do FFmpeg, validada por allowlist. |
| **Rápido no PC comum** | Decodifica só as janelas usadas, gera proxies para a revisão (também de camadas com alfa), renderiza a versão final em até 4 trechos em paralelo e usa NVENC quando há GPU NVIDIA, com retorno à CPU. |
| **Skill pronta** | A skill `vibe-editor` ensina o agente a conduzir o trabalho do briefing à versão final aprovada. |

## Capturas

<table>
  <tr>
    <td width="50%"><img src="docs/media/montagem.png" alt="Aba Montagem com o player mostrando o letreiro Dia 1 · Chegada e a linha do tempo com faixas de texto, vídeo e duas de áudio"><br><sub><b>Montagem.</b> Player e linha do tempo com texto, vídeo e duas faixas de áudio.</sub></td>
    <td width="50%"><img src="docs/media/pedidos.png" alt="Aba Pedidos com dois pedidos, alterar o segmento 4 com uma nota e excluir um letreiro, marcados na timeline, e o botão Copiar pedidos para IA"><br><sub><b>Pedidos.</b> Botão direito no que mudar; a lista vai inteira para o agente.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/media/trecho.png" alt="Trecho de 8 a 12,3 segundos selecionado, com o painel listando o segmento, a camada de texto e o botão Copiar para IA"><br><sub><b>Trecho.</b> Selecione com I e O e veja o que há nele.</sub></td>
    <td><img src="docs/media/fonte.png" alt="Modo Fonte com a lista de fontes com miniaturas, a tira de quadros e a forma de onda do bruto, com os cinco trechos usados em caixas e o descartado hachurado"><br><sub><b>Fonte.</b> O bruto inteiro, com o que entrou na montagem e o que ficou de fora.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/media/aprovacao.png" alt="Diálogo Aprovar esta versão com o arquivo do plano, o hash e a duração"><br><sub><b>Aprovação.</b> Você aprova a versão exibida; o hash do plano vai junto.</sub></td>
    <td><img src="docs/media/vertical.png" alt="Plano shorts em 9:16 com o palco vertical numa coluna à direita e a linha do tempo à esquerda"><br><sub><b>Vertical.</b> O mesmo material num plano 9:16 próprio, com o palco à direita.</sub></td>
  </tr>
</table>

<sub>Capturas e GIF gerados da interface real com mídia sintética (`scripts/readme_media.py`).</sub>

## Como funciona

```mermaid
flowchart LR
  A[Agente de IA<br/>Claude Code, Codex...] -- "editor ... --json" --> C[CLI MovIA]
  C --> B[(Trabalho local<br/>sources, analysis,<br/>plan.json)]
  C -- "ui start" --> U[Revisão no navegador<br/>127.0.0.1]
  H((Você)) -- "assiste, marca pedidos,<br/>Copiar pedidos para IA" --> U
  U -- "pedidos" --> A
  H -- "Aprovar esta versão" --> U
  U -- "approval.json<br/>(hash do plano e das fontes)" --> B
  C -- "render full" --> F[full.mp4]
```

1. O agente roda `capabilities`, prepara o trabalho com `init` e analisa os brutos (áudio, transcrição, quadros).
2. Escreve o `plan.json` e valida com `plan validate`, que recusa campo, limite ou referência inválidos antes de renderizar.
3. Abre a revisão com `ui start`. Você assiste, marca o que mudar com o botão direito e cola a lista de pedidos na conversa.
4. Quando a versão estiver certa, você clica em **Aprovar esta versão**. `render full` confere o hash e gera a `full.mp4`.

A revisão e a versão final usam o mesmo grafo de filtros do FFmpeg: o que você aprova é o que sai.

## Começar

**Requisitos:** Python 3.11 de 64 bits, FFmpeg e FFprobe locais (com `drawtext` e `zscale`) e um modelo Whisper em
formato CTranslate2 (`tiny`, `base` ou `small`). No Windows, PowerShell 7. GPU NVIDIA é opcional. A revisão abre no
navegador padrão. O instalador não baixa nada sozinho: binários e modelos vêm de pastas locais que você indica. Os
modelos estão no Hugging Face (por exemplo `Systran/faster-whisper-base`, com `config.json`, `model.bin`,
`tokenizer.json` e `vocabulary.txt`).

**Windows**

```powershell
git clone https://github.com/korflux/movia.git
cd movia
pwsh -NoProfile -File scripts/install.ps1 -Install
pwsh -NoProfile -File scripts/install.ps1 -InstallFfmpeg -FfmpegSource "C:\origens\ffmpeg"          # se o FFmpeg não estiver no PATH
pwsh -NoProfile -File scripts/install.ps1 -InstallModels -ModelSource "C:\origens\whisper-models"
pwsh -NoProfile -File scripts/install.ps1 -Verify
pwsh -NoProfile -File scripts/install.ps1 -InstallSkill
```

**macOS (Apple Silicon)**

```bash
git clone https://github.com/korflux/movia.git
cd movia
brew install ffmpeg-full uv
uv python install 3.11
bash scripts/install.sh --install --python-path "$(uv python find 3.11)"
bash scripts/install.sh --install-ffmpeg --ffmpeg-source "$(cd "$(brew --prefix ffmpeg-full)/bin" && pwd -P)"
bash scripts/install.sh --install-models --model-source ~/origens/whisper-models
bash scripts/install.sh --verify
bash scripts/install.sh --install-skill
```

No Mac:

- O `ffmpeg` padrão do Homebrew vem sem `drawtext` e `zscale`, e `capabilities` marca o render como não suportado; por
  isso o `ffmpeg-full`. O instalador recusa link simbólico, então a origem é a pasta real dele no Cellar.
- A suíte de testes chama `ffmpeg` e `ffprobe` pelo PATH. Ponha `/opt/homebrew/opt/ffmpeg-full/bin` antes do Homebrew
  no `~/.zprofile` (o `ffmpeg-full` é keg-only e não entra no PATH sozinho).
- Repositório e trabalhos não podem ficar em pasta que um serviço de sincronização ou backup acompanha (o backup de Mesa
  e Documentos do Google Drive foi o caso medido): o serviço cria um segundo link físico em cada arquivo novo, e o editor
  recusa, por segurança, arquivo de cache com mais de um link. Tire a pasta do serviço ou use outra (por exemplo
  `~/Developer`).

`InstallSkill` e `--install-skill` criam links em `~/.claude/skills` e `~/.agents/skills`, sem sobrescrever nada. Os
detalhes estão em [`skills/vibe-editor/references/installation.md`](skills/vibe-editor/references/installation.md).

Depois é só pedir ao agente, por exemplo: *"Edite os vídeos de `D:\viagem\dia1` num vlog de 8 minutos, com letreiros
nos lugares e uma versão vertical de 60 s."* Ele conduz o resto e chama você para revisar.

**Ou use a CLI direto** (no Mac, troque `.venv\Scripts\python.exe` por `.venv/bin/python`):

```powershell
.venv\Scripts\python.exe -B -m editor capabilities --json
.venv\Scripts\python.exe -B -m editor init --workdir "D:\trabalhos\vlog-dia-1" --json
.venv\Scripts\python.exe -B -m editor transcribe --workdir "D:\trabalhos\vlog-dia-1" --input "D:\trabalhos\vlog-dia-1\sources\fala.mp4" --json
.venv\Scripts\python.exe -B -m editor plan validate --workdir "D:\trabalhos\vlog-dia-1" --json
.venv\Scripts\python.exe -B -m editor ui start --workdir "D:\trabalhos\vlog-dia-1" --json
.venv\Scripts\python.exe -B -m editor render full --workdir "D:\trabalhos\vlog-dia-1" --json
```

| Comando | Para quê |
|---|---|
| `capabilities` | Inventário do que a máquina oferece: formatos, limites, GPU, modelos e operações. |
| `init` | Prepara a estrutura técnica do trabalho, sem criar estado editorial. |
| `source normalize` | Converte qualquer mídia que o FFmpeg leia numa fonte aceita, em `sources/derived/`, sem alterar o original. |
| `analyze audio` · `transcribe` | Níveis de áudio e silêncio, e transcrição local com tempo por palavra. |
| `extract frames` | Quadros de uma fonte ou, com `--timeline`, da própria montagem composta, para conferência visual. |
| `captions suggest` · `cuts suggest` | Legendas a partir da transcrição e cortes de pausa, com vícios de fala como candidatos. |
| `plan validate` | Valida o plano e devolve a timeline resultante; `--plan <nome>` escolhe um plano de `plans/`. |
| `ui start` · `ui stop` · `ui clean` | Abre e encerra a revisão no navegador e limpa o cache dela. |
| `approve` | Registra a aprovação pela CLI, depois de um "aprovado" explícito seu. |
| `render full` · `render preview` | A versão final (`--quality standard`, `high` ou `max`, `--accel gpu`) e uma prévia leve opcional. |
| `render captions` | Exporta as legendas do plano aprovado em `captions.srt` ou `captions.vtt`. |
| `proxy build` | Proxies leves das fontes para acelerar a revisão. |

O contrato completo de cada comando está em [`docs/ferramentas.md`](docs/ferramentas.md) e o mapa do código em
[`docs/estrutura.md`](docs/estrutura.md).

## Segurança e integridade

- Toda entrada (argumentos, `plan.json`, caminhos e mídia) é validada por allowlist e limites antes de qualquer
  processamento. Caminhos ficam presos ao diretório do trabalho, e o filtro FFmpeg livre só aceita filtros revisados,
  sem os que leem arquivo, carregam modelo ou mudam o tempo.
- FFmpeg e demais processos rodam com argumentos estruturados, sem shell intermediário.
- Os artefatos são publicados de forma atômica; os originais nunca são alterados. A revisão só grava a aprovação e, ao
  corrigir o texto de uma legenda, o `plan.json`.
- A revisão escuta só em `127.0.0.1`, com token, cookie de sessão, conferência de `Host` e `Origin`, CSP restritiva e
  limites de corpo e de sessões. O servidor encerra sozinho após 2 h sem uso.
- O log do servidor registra etapa, saída e motivo, sem caminhos nem token.

Encontrou uma vulnerabilidade? Abra um [security advisory privado](../../security/advisories/new) em vez de uma issue pública.

## Desenvolvimento

| Pasta | Papel |
|---|---|
| `src/editor/` | CLI, contrato JSON, validação do plano, mídia, render (grafo FFmpeg, áudio, cor e proxies) e aprovação |
| `src/editor/ui/` | Servidor da revisão (só biblioteca padrão) e a interface em HTML, CSS e JS puros, sem build |
| `skills/vibe-editor/` | Skill do agente e as referências de qualidade de edição |
| `scripts/` | Instaladores, executor paralelo dos testes, benchmarks e o gerador das imagens deste README |
| `tests/` | Unitários, integração com FFmpeg real e jornadas E2E da interface |

```powershell
.venv\Scripts\python.exe -B scripts/run_tests_parallel.py
node --experimental-vm-modules --test tests/ui/review.test.mjs tests/ui/speed.test.mjs tests/ui/dom.test.mjs
```

Os testes usam FFmpeg, servidor HTTP e Chrome reais; a suíte completa leva de 25 a 30 minutos com o executor paralelo
(`scripts/run_tests_parallel.py`, que também aceita módulos avulsos). No Mac, alguns testes comparam valores gravados
no Windows (caminho da fonte no grafo, pixels do escalonador do FFmpeg) e falham por construção; os casos estão em
`.erros-encontrados/`.

## Licença

O MovIA é **source-available** sob a [Functional Source License 1.1, com licença futura Apache 2.0](LICENSE.md)
(FSL-1.1-ALv2). Não é open source no sentido da OSI enquanto a restrição vale, e cada versão vira Apache 2.0 dois anos
depois de publicada.

| Pode | Não pode |
|---|---|
| Usar para editar os seus vídeos, inclusive em canal monetizado ou trabalho para clientes | Vender o MovIA, ou um produto com a mesma função, a terceiros |
| Usar dentro da sua empresa ou agência | Oferecer o MovIA como SaaS ou serviço concorrente |
| Ler, estudar, modificar e redistribuir o código com a licença | Usar o nome MovIA como marca de outro produto |
| Usar em ensino e pesquisa | |

Quer usar o MovIA de um jeito que a licença não cobre? Abra uma issue e conversamos.

<div align="center">
<br>
<sub>Feito por <a href="https://github.com/korflux">korflux</a></sub>
</div>
