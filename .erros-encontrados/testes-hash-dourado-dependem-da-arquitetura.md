# Testes com hash dourado de vídeo e PCM falham no Apple Silicon

- **Data:** 2026-12-03
- **Local:** `tests/test_aspect_ratio.py`, `LandscapeAudioPreservationTests.test_a7_audio_variant_graph_output_is_unchanged` (constantes `AUDIO_GOLDEN_PREVIEW` e `AUDIO_GOLDEN_FULL`); vale para qualquer teste que compare `framemd5` ou PCM com constante gravada no Windows.
- **Descrição:**
  - `filter_complex`: o hash bate com o gravado, então o grafo montado pelo MovIA é idêntico.
  - `video_framemd5`: estável no Mac, mas diferente do valor gravado num PC x86, porque o escalonador de imagem do FFmpeg usa rotinas otimizadas por arquitetura (NEON no arm64).
  - `pcm_s16le`: varia entre execuções no próprio Mac. Cerca de 200 amostras diferem em 1 unidade (inaudível), só no trecho de 0,42 s a 0,84 s, onde o `amix` soma faixas. O mesmo grafo só de áudio é determinístico; com o vídeo no mesmo processo, o tamanho dos blocos que chegam ao `amix` muda com o escalonamento de threads, e o arredondamento acompanha. Limitar threads (`-threads 1 -filter_threads 1 -filter_complex_threads 1`) não resolve.
- **Impacto:** só nos testes; o resultado audível e visual é equivalente. No Mac esses testes não passam de forma estável.
- **Sugestão:** gravar constantes por arquitetura para o vídeo e comparar o PCM com tolerância de 1 LSB (ou SNR mínimo), em vez de hash exato; decisão do mantenedor, porque muda o oráculo do teste.
- **Relação com a tarefa:** apareceu na validação do MovIA no macOS. Não alterei o teste (regra: não afrouxar teste).

## Caso relacionado: processo de áudio que termina rápido demais

- **Local:** `tests/test_ui_review.py`, `ReviewStopTests.test_audio_waits_for_a_slot_and_an_abandoned_request_never_replaces_the_newer_one`.
- **Descrição:** o teste espera que, 0,5 s depois do primeiro byte do áudio, o FFmpeg do pedido novo ainda esteja rodando, como prova de que o pedido velho não o matou. No Mac (Apple Silicon, buffer de socket local grande) o áudio inteiro é codificado e cabe no buffer antes disso: o processo termina sozinho com código 0 (conferido), não é morto, e sai da tabela de vagas.
- **Sugestão:** aceitar "vivo ou terminou com código 0" como não morto, ou usar uma fonte longa o bastante para o encoder bloquear no pipe.

## Caso relacionado: alvo "inalcançável" do A3 de loudness fica no limite

- **Local:** `tests/test_loudness.py`, `FullLoudnessTests.test_a3_a_target_the_limiter_cannot_reach_warns_in_the_real_envelope_and_the_file_peak_stays_under_the_ceiling`.
- **Descrição:** o teste pressupõe que, com limiter e alvo -9 LUFS, a malha fica mais de 1 LU abaixo do alvo e avisa. No Mac (FFmpeg 9.1, arm64) a full sai com exatamente -10,0 LUFS (ganho 15,2 dB, pico -4,6 dBTP), que está dentro da tolerância de 1,0 LU; o MovIA então, corretamente pela própria regra, não avisa. A medição do arquivo confirma -10,0. A diferença para o ambiente onde o teste foi escrito é de décimos de LU.
- **Impacto:** só no teste; o produto aplica a regra de tolerância como documentado.
- **Sugestão:** usar um alvo com folga real (por exemplo -6 LUFS) para que a premissa "inalcançável" não dependa de décimos de LU.
