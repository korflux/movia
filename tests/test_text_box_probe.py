"""Sondagem da phase 20 (passo 1): o que o `drawtext` do FFmpeg instalado faz com `box=1`.

Decide COMO o grafo desenhará a caixa de fundo (decisões 4 e 7 da spec) antes de o plano aceitar o campo.
Cada teste renderiza UM quadro RGBA num pipe (nada em disco) com o `ffmpeg` que o projeto resolve
(`dependencies.resolve_executable`) e mede pixels. Fatos confirmados:

1. `box=1` desenha UMA caixa contínua por bloco de texto, com a largura da linha mais longa, e `boxborderw`
   estende a caixa pela folga nos quatro lados: com o texto em `x=p:y=p` e `boxborderw=p`, a caixa começa
   exatamente em (0, 0) da superfície (é a base do deslocamento da folga da spec).
2. `boxcolor=cor@alfa` direto numa superfície RGBA transparente NÃO dá a opacidade pedida: o `drawtext`
   multiplica o alfa da caixa pelo alfa do fundo (que é 0) e a composição sobre o vídeo sai errada. A forma
   que funciona é a da sombra do projeto: caixa opaca numa superfície própria e `colorchannelmixer=aa=<opacidade>`
   depois, uma vez só.
3. Com a caixa numa superfície própria sob a da sombra e a do texto, a sombra cai SOBRE a caixa e o texto com
   contorno fica por cima da sombra (ordem da spec: caixa, sombra, texto).

O quadro de 300x100 usa a fonte `arialbd.ttf` do Windows (a mesma família que os demais testes de texto usam).
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import unittest
from typing import Callable

from editor import dependencies
from editor.render.ffmpeg_graph import _escape_filter_value
from tests.support import require_fixtures, require_tools


def _bold_font_path() -> Path:
    """Arial Bold do sistema, achada como o editor acha (registro no Windows, fontconfig nos demais); sem ela, o caminho
    padrão do Windows, que `require_fixtures` aponta como ausente."""

    from editor.plan.validation import _resolve_font_file

    return _resolve_font_file("Arial Bold") or Path("C:/Windows/Fonts/arialbd.ttf")


FONT_PATH = _bold_font_path()
# Mesma escapada do grafo (`_escape_filter_value`): o `:` do Windows e qualquer separador dentro de um valor entre aspas.
FONT_OPTION = _escape_filter_value(FONT_PATH.as_posix())
WIDTH, HEIGHT = 300, 100
GRAY = (128, 128, 128, 255)
Pixel = tuple[int, int, int, int]
MULTILINE = "HHHHHH\nH\nHHH"  # três linhas de larguras diferentes


def render_frame(filter_complex: str, width: int = WIDTH, height: int = HEIGHT) -> list[list[Pixel]]:
    """Renderiza o rótulo `[o]` do grafo em UM quadro RGBA e devolve as linhas de pixels (R, G, B, A)."""

    require_tools("ffmpeg")
    require_fixtures(FONT_PATH)
    ffmpeg = dependencies.resolve_executable("ffmpeg")
    completed = subprocess.run(
        [str(ffmpeg), "-v", "error", "-filter_complex", filter_complex, "-map", "[o]",
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "-"],
        capture_output=True, timeout=60, check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f"ffmpeg falhou: {completed.stderr.decode(errors='replace')[:400]}")
    data = completed.stdout
    return [
        [tuple(data[(y * width + x) * 4:(y * width + x) * 4 + 4]) for x in range(width)]  # type: ignore[misc]
        for y in range(height)
    ]


def bbox(frame: list[list[Pixel]], predicate: Callable[[Pixel], bool]) -> tuple[int, int, int, int] | None:
    """Retângulo (x0, y0, x1, y1) dos pixels que satisfazem `predicate`, ou `None` sem nenhum."""

    points = [(x, y) for y, row in enumerate(frame) for x, pixel in enumerate(row) if predicate(pixel)]
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def surface(color: str = "black@0", size: str = f"{WIDTH}x{HEIGHT}") -> str:
    """Superfície RGBA de um quadro só, transparente por padrão (a construção de `_text_layer_filter`)."""

    return f"color=c={color}:s={size}:r=25,trim=end_frame=1,format=rgba"


def drawtext(options: str, text: str = "HH", size: int = 40) -> str:
    """`drawtext` com a fonte, o corpo e o texto da sondagem mais as `options` do caso."""

    return f"drawtext=fontfile='{FONT_OPTION}':fontsize={size}:text='{text}':{options}"


class TextBoxProbeTests(unittest.TestCase):
    """Fatos do `drawtext` com `box=1` no FFmpeg instalado, medidos por pixel."""

    def test_box_is_one_rectangle_that_starts_padding_before_the_text(self) -> None:
        """Caixa opaca com `boxborderw=10` e texto em (20, 20): a caixa vai de (10, 10) e cobre o texto com folga 10."""

        frame = render_frame(
            f"{surface()},{drawtext('fontcolor=white:x=20:y=20:box=1:boxcolor=#FF0000:boxborderw=10')}[o]"
        )
        box = bbox(frame, lambda p: p == (255, 0, 0, 255))
        glyphs = bbox(frame, lambda p: p[0] > 200 and p[1] > 200 and p[2] > 200)
        self.assertIsNotNone(box)
        self.assertIsNotNone(glyphs)
        # A caixa estende o bloco (glifos) em 10 px para cada lado, até o pixel (a tolerância de 6 px cobre
        # o avanço e o espaço lateral do glifo, que não é a tinta).
        self.assertEqual((box[0], box[1]), (10, 10))
        self.assertLessEqual(glyphs[0] - box[0], 10 + 6)
        self.assertLessEqual(box[2] - glyphs[2], 10 + 6)
        self.assertGreaterEqual(glyphs[1], box[1] + 10)
        # Nada fora da caixa recebe alfa.
        self.assertEqual(bbox(frame, lambda p: p[3] > 0), box)

    def test_padding_equal_to_text_position_puts_the_box_at_the_surface_corner(self) -> None:
        """Texto em (p, p) com `boxborderw=p`: a caixa começa em (0, 0), sem recorte (base do A5 da spec)."""

        padding = 30
        frame = render_frame(
            f"{surface()},"
            f"{drawtext(f'fontcolor=#FF0000:x={padding}:y={padding}:box=1:boxcolor=#FF0000:boxborderw={padding}')}[o]"
        )
        box = bbox(frame, lambda p: p[3] > 0)
        self.assertIsNotNone(box)
        self.assertEqual((box[0], box[1]), (0, 0))

    def test_multiline_text_gets_a_single_continuous_box_as_wide_as_the_longest_line(self) -> None:
        """Três linhas de larguras diferentes: caixa única e contínua, de largura igual em todas as linhas de pixels."""

        frame = render_frame(
            f"{surface(size='300x150')},"
            f"{drawtext('fontcolor=#FF0000:x=20:y=20:box=1:boxcolor=#FF0000:boxborderw=10', MULTILINE, 30)}[o]",
            300, 150,
        )
        box = bbox(frame, lambda p: p[3] > 0)
        self.assertIsNotNone(box)
        widths = {sum(1 for p in frame[y] if p[3] > 0) for y in range(box[1], box[3] + 1)}
        self.assertEqual(widths, {box[2] - box[0] + 1})  # toda linha de pixels da caixa tem a mesma largura

    def test_direct_alpha_in_boxcolor_does_not_give_the_requested_opacity(self) -> None:
        """Refutação: `boxcolor=#FF0000@0.5` sobre superfície transparente compõe errado sobre o vídeo.

        O esperado de 50% de vermelho sobre cinza 128 é (191, 64, 64); o `drawtext` multiplica o alfa da caixa
        pelo do fundo e a composição sai (128, 96, 96), longe do esperado. Por isso o grafo da caixa NÃO usa
        `boxcolor=cor@alfa`.
        """

        box = f"{surface()},{drawtext('fontcolor=#FF0000@0:x=20:y=20:box=1:boxcolor=#FF0000@0.5:boxborderw=10')}[b]"
        frame = render_frame(f"{box};{surface(f'#808080', f'{WIDTH}x{HEIGHT}')}[bg];[bg][b]overlay=format=auto[o]")
        inside = frame[12][12]
        self.assertNotEqual(inside[:3], (191, 64, 64))
        self.assertGreater(abs(inside[0] - 191), 20)

    def test_opaque_box_surface_plus_alpha_mixer_gives_the_requested_opacity(self) -> None:
        """Forma adotada: caixa opaca numa superfície e `colorchannelmixer=aa=0.5`: 50% vermelho sobre cinza 128 é (192, 64, 64)."""

        box = (
            f"{surface()},{drawtext('fontcolor=#FF0000:x=20:y=20:box=1:boxcolor=#FF0000:boxborderw=10')},"
            "colorchannelmixer=aa=0.5[b]"
        )
        frame = render_frame(f"{box};{surface('#808080')}[bg];[bg][b]overlay=format=auto[o]")
        for x, y in ((12, 12), (85, 56), (50, 12)):  # cantos e meio da caixa, fora e dentro dos glifos
            red, green, blue, alpha = frame[y][x]
            self.assertLessEqual(abs(red - 192), 2, (x, y))
            self.assertLessEqual(abs(green - 64), 2, (x, y))
            self.assertLessEqual(abs(blue - 64), 2, (x, y))
            self.assertEqual(alpha, 255)
        self.assertEqual(frame[2][2], GRAY)  # fora da caixa fica o vídeo

    def test_shadow_falls_over_the_box_and_the_outlined_text_over_the_shadow(self) -> None:
        """Ordem caixa, sombra, texto: pixel só da sombra é azul sobre a caixa, o miolo do texto é branco e o contorno verde fica por cima."""

        box = (
            f"{surface()},{drawtext('fontcolor=#FF0000:x=20:y=20:box=1:boxcolor=#FF0000:boxborderw=10')},"
            "colorchannelmixer=aa=0.5[b]"
        )
        shadow = f"{surface('#0000FF@0')},{drawtext('fontcolor=#0000FF:x=26:y=26')}[sh]"
        face = f"{surface()},{drawtext('fontcolor=white:borderw=2:bordercolor=#00FF00:x=20:y=20')}[fa]"
        frame = render_frame(
            f"{box};{shadow};{face};[b][sh]overlay=format=auto[bs];[bs][fa]overlay=format=auto[surf];"
            f"{surface('#808080')}[bg];[bg][surf]overlay=format=auto[o]"
        )
        blue_only = bbox(frame, lambda p: p[2] > 200 and p[0] < 60 and p[1] < 60)
        white = bbox(frame, lambda p: min(p[:3]) > 240)
        green = bbox(frame, lambda p: p[1] > 200 and p[0] < 60 and p[2] < 60)
        self.assertIsNotNone(blue_only, "a sombra azul cai sobre a caixa e fica visível")
        self.assertIsNotNone(white, "o miolo branco do texto fica por cima da sombra")
        self.assertIsNotNone(green, "o contorno verde do texto fica por cima da sombra")
        # A sombra (deslocada +6,+6) alcança pixels abaixo e à direita do texto nítido, dentro da caixa.
        self.assertGreater(blue_only[3], white[3])
        self.assertEqual(frame[2][2], GRAY)


if __name__ == "__main__":
    unittest.main()
