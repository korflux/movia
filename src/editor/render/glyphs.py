"""Largura real do texto pela fonte tipográfica (2.17.0), para a quebra de linha das camadas de texto e das legendas.

Responsabilidade: medir quanto uma linha ocupa, em pixels, no corpo `size_px` de uma fonte `.ttf`, `.otf`, `.ttc` ou
`.otc`, pela soma dos avanços (`hmtx`) dos glifos que o `cmap` da fonte associa a cada caractere. É a mesma métrica que o
`drawtext` do FFmpeg (FreeType) usa para posicionar os glifos, então a quebra calculada aqui cabe na caixa que o grafo
desenha. Coleções (`.ttc`, `.otc`) usam a primeira face, a mesma que o `drawtext` abre.

Decisões não óbvias:
- A fonte é lida uma vez por caminho, tamanho e `mtime_ns` (`_font_metrics`, cache em memória), porque o grafo mede
  cada palavra de cada camada.
- Caractere sem glifo na fonte mede o avanço do `.notdef`, que é o que o FreeType desenha no lugar dele.
- Fonte que o `fontTools` não lê devolve `None` em `font_metrics`, e quem chama volta à largura média de antes: a quebra
  continua determinística e o render não falha por uma fonte que o FFmpeg aceita.

ponytail: soma de avanços sem kerning nem ligaduras (o `drawtext` também não aplica `GPOS`/`kern`), medir com shaping
(HarfBuzz) se um texto em escrita complexa (árabe, índico) precisar quebrar certo.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

AVERAGE_CHARACTER_EM = 0.6
"""Largura média de um caractere em em, a aproximação de antes da 2.17.0, usada quando a fonte não pôde ser lida."""


@dataclass(frozen=True)
class FontMetrics:
    """Avanços da fonte em unidades de design: por código de caractere, o do `.notdef` e as unidades por em."""

    advances: dict[int, int]
    missing_advance: int
    units_per_em: int

    def width(self, text: str, size_px: int) -> float:
        """Largura de `text` em pixels no corpo `size_px`: soma dos avanços na escala `size_px / units_per_em`."""

        total = sum(self.advances.get(ord(character), self.missing_advance) for character in text)
        return total * size_px / self.units_per_em


@lru_cache(maxsize=64)
def _font_metrics(path: str, mtime_ns: int) -> FontMetrics | None:
    """Lê `cmap`, `hmtx` e `head` da primeira face da fonte; `None` quando o arquivo não é uma fonte que o fontTools lê.

    `mtime_ns` só entra na chave do cache, para uma fonte regravada ser lida de novo.
    """

    from fontTools.ttLib import TTFont, TTLibError

    try:
        font = TTFont(path, fontNumber=0, lazy=True)
        try:
            cmap = font.getBestCmap() or {}
            metrics = font["hmtx"].metrics
            units_per_em = int(font["head"].unitsPerEm)
            missing = int(metrics.get(".notdef", (units_per_em // 2, 0))[0])
            advances = {code: int(metrics[name][0]) for code, name in cmap.items() if name in metrics}
        finally:
            font.close()
    except (TTLibError, KeyError, OSError, ValueError, AttributeError, TypeError, AssertionError):
        return None
    if units_per_em <= 0:
        return None
    return FontMetrics(advances=advances, missing_advance=missing, units_per_em=units_per_em)


def font_metrics(path: str | None) -> FontMetrics | None:
    """Métricas da fonte do caminho (já resolvido e validado pelo plano), ou `None` sem caminho ou fonte ilegível."""

    if not path:
        return None
    try:
        mtime_ns = os.stat(path).st_mtime_ns
    except OSError:
        return None
    return _font_metrics(path, mtime_ns)


def wrap_by_width(line: str, max_width: float, measure) -> list[str]:  # noqa: ANN001 - `measure` é `str -> float`
    """Quebra `line` em linhas que cabem em `max_width` pela medida `measure`, palavra a palavra.

    Espaços consecutivos separam palavras como no `textwrap` (a linha quebrada não começa nem termina com espaço); uma
    palavra que sozinha não cabe é partida no último caractere que cabe, com pelo menos um caractere por linha.
    """

    words = line.split()
    if not words:
        return [""]
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}" if current else word
        if measure(candidate) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        while measure(word) > max_width and len(word) > 1:
            cut = 1
            while cut < len(word) and measure(word[: cut + 1]) <= max_width:
                cut += 1
            lines.append(word[:cut])
            word = word[cut:]
        current = word
    lines.append(current)
    return lines
