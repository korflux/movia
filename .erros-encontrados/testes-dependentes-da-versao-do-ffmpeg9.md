# Testes que dependem de detalhes do FFmpeg 9.x (não do macOS)

- **Data:** 2026-12-03

## Caso 1: duração do áudio pela soma dos pacotes AAC

- **Local:** `tests/test_full_render.py`, `AudioTimestampTests.test_a5_full_audio_has_1024_sample_steps_and_the_timeline_samples` (asserção da soma de `packet.duration`).
- **Descrição:** o teste soma `duration` de todos os pacotes AAC menos o priming e espera a duração da timeline (220656 amostras para 4,597 s). Com o FFmpeg 9.1 o último pacote sai com duração cheia (1024) e o corte final (528 amostras) vai para a lista de edição do MP4, então a soma dá 221184.
- **Prova de que o arquivo está correto:** um AAC simples de 4,597 s gerado pelo FFmpeg 9.1 decodifica 220656 amostras; o `afinfo` do macOS informa "220656 valid frames + 1024 priming + 528 remainder". O mesmo vale para a `full.mp4` do MovIA.
- **Impacto:** só no teste; falha com FFmpeg 9.x em qualquer sistema (não é específico do Mac). O produto entrega a duração certa.
- **Sugestão:** medir o que o player toca (amostras decodificadas, ou `stream=duration` do `ffprobe`) em vez da soma das durações dos pacotes; manter a checagem de passo de 1024 e de priming.
- **Relação com a tarefa:** apareceu na validação do MovIA no macOS (FFmpeg 9.1 do Homebrew). Não alterei o teste porque a regra do projeto proíbe afrouxar teste; a troca do oráculo é decisão do mantenedor.

## Caso 2: tamanho fixo do `moov` no índice do áudio fragmentado

- **Local:** `tests/test_review_render.py`, `test_the_index_maps_every_packet_with_the_contiguous_ticks_the_encoder_wrote` (`index.init_end - 700`).
- **Descrição:** o teste supõe que a caixa `moov` tem 700 bytes. O FFmpeg 9.1 grava a etiqueta `Lavf63.16.100`, um caractere mais longa que a da versão em que o teste foi escrito, e o `moov` passa a ter 701 bytes (medido num MP4 fragmentado simples). O índice do MovIA continua certo; só a posição fixa do teste erra por 1 byte.
- **Impacto:** só no teste; falha com qualquer FFmpeg cuja etiqueta tenha outro comprimento.
- **Sugestão:** ler o tamanho do `moov` do próprio cabeçalho da caixa (os 4 bytes antes de `moov`) em vez de supor 700.
