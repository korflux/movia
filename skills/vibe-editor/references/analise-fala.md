# Cortes de fala e legendas com tempos da fonte

Referência da skill `vibe-editor` (ver `SKILL.md`, seção 4). Leia quando o pedido envolver cortar pausas e vícios de fala (`cuts suggest`) ou legendar falas em outro idioma (`captions suggest`).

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

O exemplo é um bloco para incorporar ao plano, não um plano completo. `style` e `items` são obrigatórios; o estilo único exige `font`, `size_px` e `color`, e aceita `align` (padrão `center`), `shadow`, `outline`, a caixa de fundo `box` (seção 5, "Caixa de fundo do texto") e a caixa `x`, `y`, `width`, `height`. Reutiliza as faixas de estilo dos textos abaixo. `size_px` e os pixels dos efeitos valem na full e escalam na preview. A quebra é obrigatória e aproximada; o texto fica ancorado na base da caixa, acima das camadas. Caixa padrão (x, y, width, height): 16:9 (0.05, 0.80, 0.90, 0.14), 9:16 (0.05, 0.62, 0.90, 0.14), 1:1 e 4:5 (0.05, 0.78, 0.90, 0.14).

Cada item exige `source_id`, `in_s`, `out_s`, `text`: sempre tempos da fonte, não da timeline. Limites: 1 a 2.000 itens, texto não vazio até 200 caracteres sem NUL e intervalo positivo até 30 s dentro da fonte com áudio. Sobreposição na mesma fonte ou entre itens na timeline acima da tolerância de 1 ms retorna `PLAN_INVALID`.

Execute `plan validate` e confira `data.captions.occurrences` e `unplaced`. O mapeamento segue as faixas de áudio e suas janelas nos cortes J/L, inclui cada repetição do trecho, une ocorrências contíguas do mesmo item e ignora faixas `loop`. Fragmentos menores que 0,3 s são omitidos; `unplaced` contém índices dos itens (base 1) sem ocorrência. Um b-roll com áudio `replace` só recebe a legenda da fonte realmente ouvida. Não grave tempos de timeline no plano.

Revise a montagem na interface (seção 6) e, para conferir por quadros, exporte a preview: confira quadros dentro e fora de cada ocorrência, sincronismo com a fala, tradução, leitura, caixa, contraste e safe area antes de pedir aprovação. Alterar `captions` muda o hash e exige nova aprovação antes da full. Com a aprovação vigente, `render captions` exporta as ocorrências em SRT/VTT (seção 8, "Exportar as legendas"). Não há tradução automática, trilha de legenda no MP4, estilo por item, animação ou karaokê. Use `layers` para letreiros com tempos da timeline; use `captions` para falas ancoradas na fonte.
