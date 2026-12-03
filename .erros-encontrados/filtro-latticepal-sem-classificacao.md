# Filtro `latticepal` do FFmpeg 9.1 sem classificação na allowlist

- **Data:** 2026-12-03
- **Local:** `src/editor/plan/filters.py` (listas de filtros) e `tests/test_plan_filters.py` (`test_every_installed_single_io_filter_is_classified_and_every_allowed_name_exists`).
- **Descrição:** o `ffmpeg-full` 9.1 do Homebrew traz `latticepal` ("Convert RGB to PAL8 using a per-frame FCC lattice palette"), ausente da lista feita sobre o FFmpeg 9.0.1. Os demais filtros novos desse build (Vulkan, VideoToolbox, Core Image, `frei0r`, `ocr`, `qrencode`, `whisper`) foram classificados como bloqueados (hardware ou I/O). O `latticepal` não se encaixa em nenhuma categoria bloqueada: é um conversor de paleta comum.
- **Impacto:** baixo. A regra é fechada por padrão, então hoje o filtro é recusado num plano; só o teste de classificação falha.
- **Decisão pendente:** liberar como filtro de vídeo (`VIDEO_FILTERS`) ou bloquear. Liberar exige que ele exista em todo FFmpeg suportado, porque o teste também confere que todo filtro liberado está instalado; no build do Windows ele não existe. Bloquear exige escolher a categoria ou criar uma.
- **Relação com a tarefa:** apareceu na validação do MovIA no macOS com o `ffmpeg-full`.
