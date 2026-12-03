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
![CLI 2.12.0](https://img.shields.io/badge/CLI-2.12.0-3B2A8F)

[Recursos](#recursos) · [Capturas](#capturas) · [Como funciona](#como-funciona) · [Começar](#começar) · [Licença](#licença)

<br>

<img src="docs/media/demo-revisao.gif" alt="Demonstração da revisão: a montagem toca e corta para o b-roll, um trecho é selecionado com I e O, o painel mostra segmentos e camadas com Copiar para IA, e o diálogo de aprovação abre" width="880">

</div>

## Por que o MovIA

Editores de vídeo foram feitos para mãos humanas. Agentes de IA trabalham melhor com comandos previsíveis, entradas
validadas e saídas estruturadas. O MovIA separa os papéis:

- **O agente faz o trabalho braçal.** Transcreve, acha pausas e vícios de fala, monta a timeline, posiciona letreiros,
  reenquadra para vertical e nivela o áudio, tudo por uma CLI com resposta JSON estável.
- **Você decide.** A revisão abre no navegador com player, linha do tempo e um botão "Copiar para IA" que transforma o
  trecho selecionado num pedido pronto para o agente. Nada vai para a versão final sem a sua aprovação.
- **Nada sai da sua máquina.** Mídia, transcrição e render ficam locais. Sem upload, sem serviço remoto, sem conta.

## Recursos

| | |
|---|---|
| **CLI feita para agentes** | Envelope JSON em `stdout`, códigos de erro estáveis e exit codes fixos. `capabilities` diz ao agente o que está disponível na máquina. |
| **Plano declarativo** | Um `plan.json` (schema v2) descreve segmentos, cortes J e L, camadas de texto, imagem e vídeo, legendas e áudio. Validado antes de tocar na mídia. |
| **Revisão no navegador** | Player com Full, 1/2, 1/3 e 1/4, linha do tempo em canvas, aba Fonte com o que foi usado e descartado de cada bruto, atalhos de teclado e "Copiar para IA". |
| **Aprovação por hash** | O botão "Aprovar esta versão" grava o SHA-256 do plano e das fontes. Mudou o plano ou um arquivo? A versão final é recusada até nova aprovação. |
| **Quatro proporções** | 16:9, 9:16, 1:1 e 4:5, com `reframe` por keyframes que acompanha o sujeito sem nunca mostrar borda preta. Vários planos por trabalho. |
| **Transcrição local** | `faster-whisper` na CPU ou na GPU, com sugestão de legendas e de cortes de silêncio. Vícios, repetições e hesitações viram candidatos, nunca corte automático. |
| **Áudio nivelado** | Normalização por LUFS com ganho medido em malha fechada no AAC final e limiter de pico real, igual na revisão e na versão final. |
| **Letreiros com acabamento** | Texto com sombra e contorno, camadas de imagem e vídeo, letterbox 2.39:1, grão e vinheta. |
| **Brutos de câmera direto** | MP4 e MOV com H.264 ou HEVC de 8 e 10 bits (DJI, celular), sem conversão prévia. |
| **Rápido no PC comum** | Decodifica só as janelas usadas, gera proxies automáticos para a revisão e usa NVENC quando há GPU NVIDIA, com retorno à CPU. |
| **Skill pronta** | A skill `vibe-editor` ensina o agente a conduzir o trabalho do briefing à versão final aprovada. |

## Capturas

<table>
  <tr>
    <td width="50%"><img src="docs/media/montagem.png" alt="Aba Montagem com o player mostrando o letreiro Dia 1 · Chegada e a linha do tempo com faixas de texto, vídeo e áudio"><br><sub><b>Montagem.</b> Player e linha do tempo com texto, vídeo e duas faixas de áudio.</sub></td>
    <td width="50%"><img src="docs/media/trecho.png" alt="Trecho de 8 a 12,3 segundos selecionado, com o painel lateral listando o segmento, a camada de texto e o botão Copiar para IA"><br><sub><b>Trecho.</b> Selecione com I e O e copie o pedido para o agente.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/media/aprovacao.png" alt="Diálogo Aprovar esta versão com o arquivo do plano, o hash e a duração"><br><sub><b>Aprovação.</b> Você aprova a versão exibida; o hash do plano vai junto.</sub></td>
    <td><img src="docs/media/fonte.png" alt="Aba Fonte com a lista de fontes e a faixa de uso mostrando os cinco trechos aproveitados da fala"><br><sub><b>Fonte.</b> O bruto inteiro, com o que entrou na montagem e o que ficou de fora.</sub></td>
  </tr>
</table>

<p align="center">
  <img src="docs/media/vertical.png" alt="Plano shorts em 9:16 aberto pelo seletor de planos, com o letreiro centralizado" width="720">
  <br><sub><b>Vertical.</b> O mesmo material num plano 9:16 próprio, escolhido no seletor de planos.</sub>
</p>

<sub>Capturas e GIF gerados da interface real com mídia sintética (`scripts/readme_media.py`).</sub>

## Como funciona

```mermaid
flowchart LR
  A[Agente de IA<br/>Claude Code, Codex...] -- "editor ... --json" --> C[CLI MovIA]
  C --> B[(Trabalho local<br/>sources, analysis,<br/>plan.json)]
  C -- "ui start" --> U[Revisão no navegador<br/>127.0.0.1]
  H((Você)) -- "assiste, seleciona,<br/>Copiar para IA" --> U
  U -- "pedido" --> A
  H -- "Aprovar esta versão" --> U
  U -- "approval.json<br/>(hash do plano e das fontes)" --> B
  C -- "render full" --> F[full.mp4]
```

1. O agente roda `capabilities`, prepara o trabalho com `init` e analisa os brutos (áudio, transcrição, quadros).
2. Escreve o `plan.json` e valida com `plan validate`, que recusa campo, limite ou referência inválidos antes de renderizar.
3. Abre a revisão com `ui start`. Você assiste e, para cada ajuste, seleciona o trecho e cola o "Copiar para IA" na conversa.
4. Quando a versão estiver certa, você clica em **Aprovar esta versão**. `render full` confere o hash e gera a `full.mp4`.

A revisão e a versão final usam o mesmo grafo de filtros do FFmpeg: o que você aprova é o que sai.

## Começar

**Requisitos:** Python 3.11 x64, FFmpeg e FFprobe locais, um modelo Whisper em formato CTranslate2 (`tiny`, `base` ou
`small`) e, no Windows, PowerShell 7. GPU NVIDIA é opcional. O instalador não baixa nada sozinho: binários e modelos vêm
de pastas locais que você indica.

```powershell
git clone https://github.com/korflux/movia.git
cd movia
pwsh -NoProfile -File scripts/install.ps1 -Install
pwsh -NoProfile -File scripts/install.ps1 -InstallFfmpeg -FfmpegSource "C:\origens\ffmpeg"          # se o FFmpeg não estiver no PATH
pwsh -NoProfile -File scripts/install.ps1 -InstallModels -ModelSource "C:\origens\whisper-models"
pwsh -NoProfile -File scripts/install.ps1 -Verify
```

No macOS, o mesmo fluxo vale com `scripts/install.sh` (`--install`, `--install-ffmpeg`, `--install-models`, `--verify`).
No Mac, use o FFmpeg completo do Homebrew (`brew install ffmpeg-full`; o `ffmpeg` padrão vem sem `drawtext` e `zscale`,
e `capabilities` marca o render como não suportado) e copie-o com
`scripts/install.sh --install-ffmpeg --ffmpeg-source /opt/homebrew/Cellar/ffmpeg-full/<versão>/bin`. A suíte de testes
chama `ffmpeg` e `ffprobe` pelo PATH, então ponha `/opt/homebrew/opt/ffmpeg-full/bin` antes do Homebrew (o
`ffmpeg-full` é keg-only e não entra no PATH sozinho). Repositório e trabalhos não podem ficar em pasta que um serviço
de sincronização ou backup acompanha (o backup de Mesa e Documentos do Google Drive foi o caso medido): o serviço cria um
segundo link físico em cada arquivo novo, e o editor recusa, por segurança, arquivo de cache com mais de um link. Tire a
pasta do serviço ou use outra (por exemplo `~/Developer`).
Os detalhes estão em [`skills/vibe-editor/references/installation.md`](skills/vibe-editor/references/installation.md).

**Ligue a skill ao seu agente** (cria links em `~/.claude/skills` e `~/.agents/skills`, sem sobrescrever nada):

```powershell
pwsh -NoProfile -File scripts/install.ps1 -InstallSkill
```

Depois é só pedir ao agente, por exemplo: *"Edite os vídeos de `D:\viagem\dia1` num vlog de 8 minutos, com letreiros
nos lugares e uma versão vertical de 60 s."* Ele conduz o resto e chama você para revisar.

**Ou use a CLI direto:**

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
| `analyze audio` · `transcribe` · `extract frames` | Níveis de áudio, transcrição por fonte e quadros para conferência visual. |
| `captions suggest` · `cuts suggest` | Legendas a partir da transcrição e cortes de pausa, com vícios de fala como candidatos. |
| `plan validate` | Valida o plano e devolve a timeline resultante. |
| `ui start` · `ui stop` · `ui clean` | Abre e encerra a revisão no navegador e limpa o cache dela. |
| `approve` | Registra a aprovação pela CLI, depois de um "aprovado" explícito seu. |
| `render preview` · `render full` | Prévia leve opcional e a versão final, com `--quality standard`, `high` ou `max`. |
| `proxy build` | Proxies leves das fontes para acelerar a prévia. |

O contrato completo de cada comando está em [`docs/ferramentas.md`](docs/ferramentas.md) e o mapa do código em
[`docs/estrutura.md`](docs/estrutura.md).

## Segurança e integridade

- Toda entrada (argumentos, `plan.json`, caminhos e mídia) é validada por allowlist e limites antes de qualquer
  processamento. Caminhos ficam presos ao diretório do trabalho.
- FFmpeg e demais processos rodam com argumentos estruturados, sem shell intermediário.
- Os artefatos são publicados de forma atômica; os originais nunca são alterados.
- A revisão escuta só em `127.0.0.1`, com token, cookie de sessão, conferência de `Host` e `Origin`, CSP restritiva e
  limites de corpo e de sessões. O servidor encerra sozinho após 2 h sem uso.
- O log do servidor registra etapa, saída e motivo, sem caminhos nem token.

Encontrou uma vulnerabilidade? Abra um [security advisory privado](../../security/advisories/new) em vez de uma issue pública.

## Desenvolvimento

| Pasta | Papel |
|---|---|
| `src/editor/` | CLI, contrato JSON, validação do plano, mídia, render (grafo FFmpeg, áudio e proxies) e aprovação |
| `src/editor/ui/` | Servidor da revisão (só biblioteca padrão) e a interface em HTML, CSS e JS puros, sem build |
| `skills/vibe-editor/` | Skill do agente e as referências de qualidade de edição |
| `scripts/` | Instaladores, benchmarks e o gerador das imagens deste README |
| `tests/` | Unitários, integração com FFmpeg real e jornadas E2E da interface |

```powershell
.venv\Scripts\python.exe -B -m unittest discover -s tests -v
node --experimental-vm-modules --test tests/ui/review.test.mjs tests/ui/speed.test.mjs tests/ui/dom.test.mjs
```

Os testes usam FFmpeg, servidor HTTP e Chrome reais; a suíte completa leva cerca de 25 minutos.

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
