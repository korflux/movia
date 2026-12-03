# Legendas exportadas e qualidade da full

Referência da skill `vibe-editor` (ver `SKILL.md`, seção 8). Leia quando o usuário pedir o arquivo de legenda (`render captions`) ou uma full de qualidade maior (`--quality`).

#### Exportar as legendas (`render captions`)

Quando o plano tem `captions` e o usuário quer o arquivo de legenda (para subir na
plataforma junto da full), exporte com a mesma aprovação da full:

```text
.venv\Scripts\python.exe -B -m editor render captions --workdir "<workdir>" --format srt --json
```

`--format` aceita `srt` ou `vtt` (outro valor ou a falta dele é `ARGUMENT_INVALID`) e
`--plan "<nome>"` escolhe o plano, como nos outros comandos. O comando passa pela mesma
barreira da full: sem aprovação é `APPROVAL_REQUIRED` e plano ou fonte mudado depois da
aprovação é `APPROVAL_STALE`, sem gravar nada. Plano sem `captions`, ou com todos os
itens em `unplaced`, é `CAPTIONS_REQUIRED`; destino que é link ou diretório é
`OUTPUT_INVALID`. Não renderiza mídia e não mexe em `approval.json`, `preview.mp4`,
`full.mp4` nem `plan.json`.

O arquivo `captions.srt` ou `captions.vtt` fica na pasta do plano (a raiz ou
`plans/<nome>/`) e é substituído por inteiro a cada exportação. O envelope traz
`data.artifact_path`, `data.relative_artifact_path`, `data.format`, `data.cue_count`,
`data.plan_sha256` e `data.warnings`; um aviso `CAPTIONS_UNPLACED` lista os itens que
ficaram fora por não terem ocorrência. Cada ocorrência de `plan validate` vira um cue, com
os tempos da timeline em milissegundos arredondados meio para cima: um item que aparece
duas vezes (corte J/L, trecho repetido) gera dois cues com o mesmo texto. Só as quebras de
linha que você escreveu no texto entram, sem a quebra automática do vídeo, e linhas vazias
saem. O arquivo é UTF-8 sem BOM com fim de linha LF; o VTT começa por `WEBVTT` e escapa
`&`, `<` e `>`, e sai sem posição nem estilo.

A aprovação cobre o arquivo da fonte tipográfica (trocá-lo dá `APPROVAL_STALE`), mas não a
versão do FFmpeg: atualizar o FFmpeg não deixa a aprovação desatualizada. Isso não muda o
texto nem os tempos da legenda exportada, mas pode mudar o desenho da caixa e do texto na
full; se o FFmpeg mudou depois de aprovar, peça nova revisão antes da entrega.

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

Com GPU disponível (`capabilities`: `render.gpu_acceleration.status` `available`), acrescente `--accel gpu`: a full
sai em trechos paralelos (`data.decode.chunks`) e o NVENC libera a CPU para eles.

```text
.venv\Scripts\python.exe -B -m editor render full --workdir "<workdir>" --quality high --accel gpu --json
```
