"""Leitura e validação pura de LUT 3D `.cube` (phase 21), usada por `sources[].input_lut` e `segments[].video.look`.

Responsabilidade: dizer se um arquivo `.cube` é aceito pelo editor, sem aplicá-lo (o grafo entrega o caminho ao
`lut3d` do FFmpeg). A validação é estrita porque o `.cube` é entrada não confiável que chega a um filtro do FFmpeg:

- tamanho do arquivo até `CUBE_MAX_BYTES`, checado antes de ler o conteúdo;
- só `LUT_3D_SIZE` de `CUBE_SIZE_RANGE` (2 a 65); `LUT_1D_SIZE` e qualquer palavra-chave desconhecida são recusados;
- `TITLE` é aceito e ignorado; `DOMAIN_MIN` e `DOMAIN_MAX` só com o domínio padrão (0 0 0 e 1 1 1), porque o grafo
  entrega o quadro em RGB 0 a 1 e outro domínio mudaria o significado da LUT sem declará-lo;
- exatamente `N^3` linhas de dados, cada uma com 3 números decimais finitos (sem `nan`, `inf`, sublinhado nem hexadecimal);
- comentários `#` e linhas vazias são ignorados; o arquivo é ASCII/UTF-8.

Nenhuma mensagem cita o caminho nem o conteúdo do arquivo (o caminho é entrada do plano e o conteúdo é dado do usuário).
A resolução do caminho (confinamento, sem link nem reparse point) é de `plan/validation.py`, a mesma das fontes.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re

from .schema import CUBE_EXTENSION, CUBE_MAX_BYTES, CUBE_SIZE_RANGE

DECIMAL_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
"""Número decimal do `.cube`; mais estrito que `float()`, que aceitaria `nan`, `inf`, `1_0` e espaços."""

DEFAULT_DOMAIN = {"DOMAIN_MIN": (0.0, 0.0, 0.0), "DOMAIN_MAX": (1.0, 1.0, 1.0)}


class CubeError(ValueError):
    """Recusa de um `.cube`; a mensagem é fixa e segura para o envelope (sem caminho nem conteúdo)."""


@dataclass(frozen=True)
class CubeLut:
    """Resultado da validação: o tamanho `N` da grade 3D (o arquivo tem `N^3` linhas de dados)."""

    size: int


def _numbers(tokens: list[str]) -> tuple[float, ...] | None:
    """Converte tokens decimais finitos; `None` se algum não for número finito."""

    values = []
    for token in tokens:
        if not DECIMAL_NUMBER.match(token):
            return None
        value = float(token)
        if not math.isfinite(value):
            return None
        values.append(value)
    return tuple(values)


def validate_cube_bytes(raw: bytes) -> CubeLut:
    """Valida o conteúdo de um `.cube` e devolve o tamanho da grade; levanta `CubeError` com mensagem fixa."""

    if len(raw) > CUBE_MAX_BYTES:
        raise CubeError("O arquivo .cube excede o tamanho máximo permitido.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise CubeError("O arquivo .cube não é um texto válido.") from error
    size: int | None = None
    data_lines = 0
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        tokens = line.split()
        keyword = tokens[0]
        if keyword[0].isalpha():
            if data_lines:
                raise CubeError("O arquivo .cube tem cabeçalho depois dos dados.")
            if keyword == "TITLE":
                continue
            if keyword == "LUT_3D_SIZE":
                if size is not None or len(tokens) != 2 or not tokens[1].isascii() or not tokens[1].isdecimal():
                    raise CubeError("O LUT_3D_SIZE do arquivo .cube é inválido.")
                size = int(tokens[1])
                if not CUBE_SIZE_RANGE[0] <= size <= CUBE_SIZE_RANGE[1]:
                    raise CubeError("O LUT_3D_SIZE do arquivo .cube está fora da faixa aceita.")
                continue
            if keyword in DEFAULT_DOMAIN:
                if _numbers(tokens[1:]) != DEFAULT_DOMAIN[keyword]:
                    raise CubeError("O arquivo .cube só aceita o domínio padrão de 0 a 1.")
                continue
            raise CubeError("O arquivo .cube só aceita LUT 3D com os campos conhecidos.")
        if size is None:
            raise CubeError("O arquivo .cube não declara o LUT_3D_SIZE antes dos dados.")
        if len(tokens) != 3 or _numbers(tokens) is None:
            raise CubeError("O arquivo .cube tem uma linha de dados inválida.")
        data_lines += 1
        if data_lines > size**3:
            raise CubeError("O arquivo .cube não tem o número de linhas do LUT_3D_SIZE.")
    if size is None or data_lines != size**3:
        raise CubeError("O arquivo .cube não tem o número de linhas do LUT_3D_SIZE.")
    return CubeLut(size=size)


def validate_cube_file(path: Path) -> CubeLut:
    """Valida o `.cube` já resolvido: extensão, tamanho antes da leitura e conteúdo.

    O chamador entrega um arquivo regular sem link (`resolve_source_path`); aqui só se lê. A leitura é limitada a
    `CUBE_MAX_BYTES + 1` bytes para que um arquivo que cresça entre o `stat` e a leitura também seja recusado.
    """

    if path.suffix.lower() != CUBE_EXTENSION:
        raise CubeError("O arquivo de LUT deve ter a extensão .cube.")
    try:
        if path.stat().st_size > CUBE_MAX_BYTES:
            raise CubeError("O arquivo .cube excede o tamanho máximo permitido.")
        with path.open("rb") as handle:
            raw = handle.read(CUBE_MAX_BYTES + 1)
    except OSError as error:
        raise CubeError("Não foi possível ler o arquivo .cube.") from error
    return validate_cube_bytes(raw)
