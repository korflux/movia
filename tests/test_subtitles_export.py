"""Testes da phase 20 (passo 5): serialização pura das ocorrências de legenda em SRT e VTT (A13 e A15).

`editor.render.subtitles` não faz I/O: recebe as `occurrences` já em tempo de timeline (as de
`validation["captions"]["occurrences"]`) e os `items` do plano e devolve os bytes do arquivo. Aqui só entram
tabelas de exemplo e a checagem de bytes; a CLI que publica o arquivo é do passo 6.
"""

from __future__ import annotations

import unittest
from typing import Any

from editor.render.subtitles import subtitle_document


def occurrence(item: int, start_s: float, end_s: float) -> dict[str, Any]:
    """Ocorrência de legenda no formato de `validation["captions"]["occurrences"]` (item de 1 em diante, tempos da timeline)."""

    return {"item": item, "start_s": start_s, "end_s": end_s}


def items(*texts: str) -> list[dict[str, Any]]:
    """Itens de `captions.items` só com o texto (a serialização não lê fonte nem intervalo da fonte)."""

    return [{"source_id": "main", "in_s": 0, "out_s": 1, "text": text} for text in texts]


def render(fmt: str, cues: list[dict[str, Any]], texts: list[dict[str, Any]]) -> str:
    """Arquivo decodificado como UTF-8 estrito, para comparar o texto da tabela."""

    return subtitle_document(fmt, cues, texts).decode("utf-8")


class SubtitleTimesTests(unittest.TestCase):
    """A13: milissegundos arredondados meio para cima e formatados com vírgula (SRT) ou ponto (VTT)."""

    def test_a13_half_millisecond_rounds_up_and_formats_per_format(self) -> None:
        """0,0005 a 1,2345 s vira 1 ms a 1.235 ms: `00:00:00,001 --> 00:00:01,235` (SRT) e com ponto (VTT)."""

        cues, texts = [occurrence(1, 0.0005, 1.2345)], items("Olá")

        self.assertEqual(render("srt", cues, texts), "1\n00:00:00,001 --> 00:00:01,235\nOlá\n\n")
        self.assertEqual(render("vtt", cues, texts), "WEBVTT\n\n00:00:00.001 --> 00:00:01.235\nOlá\n\n")

    def test_a13_hours_carry_and_values_below_the_half_round_down(self) -> None:
        """3600,0004 a 3601,9996 s vira `01:00:00,000 --> 01:00:02,000`: 0,4 ms desce e 1,9996 s sobe a 2,000 s."""

        cues, texts = [occurrence(1, 3600.0004, 3601.9996)], items("Hora")

        self.assertIn("01:00:00,000 --> 01:00:02,000\n", render("srt", cues, texts))
        self.assertIn("01:00:00.000 --> 01:00:02.000\n", render("vtt", cues, texts))

    def test_a13_exact_millisecond_values_and_the_rounding_boundary_are_stable(self) -> None:
        """Valores já em ms ficam como estão (0,001, 0,999), 0,0015 sobe a 2 ms (meio) e 0,00149 desce a 1 ms."""

        for start, end, expected in (
            (0.001, 0.999, "00:00:00,001 --> 00:00:00,999"),
            (0.0015, 0.00251, "00:00:00,002 --> 00:00:00,003"),
            (0.00149, 59.9995, "00:00:00,001 --> 00:01:00,000"),
        ):
            with self.subTest(start=start, end=end):
                self.assertIn(f"{expected}\n", render("srt", [occurrence(1, start, end)], items("x")))


class SubtitleCuesTests(unittest.TestCase):
    """A13: um cue por ocorrência, índices na ordem dos tempos, quebras explícitas e escape do VTT."""

    def test_a13_one_item_with_two_occurrences_gives_two_cues_with_the_same_text(self) -> None:
        """Item 2 com duas ocorrências vira dois cues com o texto do item 2, cada um no seu tempo (item 1 sem cue)."""

        cues = [occurrence(2, 1.0, 2.0), occurrence(2, 5.0, 6.5)]

        self.assertEqual(
            render("srt", cues, items("Primeiro", "Segundo")),
            "1\n00:00:01,000 --> 00:00:02,000\nSegundo\n\n2\n00:00:05,000 --> 00:00:06,500\nSegundo\n\n",
        )

    def test_a13_indexes_follow_the_time_order_even_when_items_are_out_of_order(self) -> None:
        """Três ocorrências têm índices 1, 2 e 3 na ordem dos tempos, não na ordem dos itens."""

        cues = [occurrence(3, 4.0, 5.0), occurrence(1, 0.5, 1.5), occurrence(2, 2.0, 3.0)]
        text = render("srt", cues, items("a", "b", "c"))

        self.assertEqual(
            text,
            "1\n00:00:00,500 --> 00:00:01,500\na\n\n2\n00:00:02,000 --> 00:00:03,000\nb\n\n3\n00:00:04,000 --> 00:00:05,000\nc\n\n",
        )

    def test_a13_explicit_line_breaks_are_normalized_and_empty_lines_dropped(self) -> None:
        """`A\\r\\nB` e `A\\rB` viram as linhas A e B; `A\\n\\nB` e linhas só de espaço também, sem linha vazia."""

        for raw in ("A\r\nB", "A\rB", "A\nB", "A\n\nB", "A\n   \nB", "A\n\t\n\nB\n"):
            with self.subTest(raw=raw):
                text = render("srt", [occurrence(1, 0.0, 1.0)], items(raw))
                self.assertEqual(text, "1\n00:00:00,000 --> 00:00:01,000\nA\nB\n\n")
                self.assertNotIn("\r", text)

    def test_a13_vtt_escapes_ampersand_and_angle_brackets_but_srt_does_not(self) -> None:
        """`Tom & <Jerry>` fica igual no SRT e vira `Tom &amp; &lt;Jerry&gt;` no VTT; o `&` é escapado primeiro."""

        cues, texts = [occurrence(1, 0.0, 1.0)], items("Tom & <Jerry>")

        self.assertEqual(render("srt", cues, texts), "1\n00:00:00,000 --> 00:00:01,000\nTom & <Jerry>\n\n")
        self.assertEqual(render("vtt", cues, texts), "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nTom &amp; &lt;Jerry&gt;\n\n")
        # `&lt;` já escrito pelo operador não é reinterpretado: o `&` dele também é escapado.
        self.assertIn("&amp;lt;", render("vtt", cues, items("&lt;")))
        # `-->` dentro do texto não pode abrir um cue falso no VTT.
        self.assertNotIn("-->", render("vtt", cues, items("a --> b")).split("\n", 3)[3])

    def test_a13_vtt_starts_with_webvtt_and_srt_does_not(self) -> None:
        """O VTT começa por `WEBVTT` e uma linha vazia; o SRT começa pelo índice 1."""

        cues, texts = [occurrence(1, 0.0, 1.0)], items("x")

        self.assertTrue(render("vtt", cues, texts).startswith("WEBVTT\n\n"))
        self.assertTrue(render("srt", cues, texts).startswith("1\n"))

    def test_unknown_format_is_refused(self) -> None:
        """Só `srt` e `vtt` existem; outro valor é erro de programação do chamador, que valida o argumento antes."""

        with self.assertRaises(ValueError):
            subtitle_document("ass", [occurrence(1, 0.0, 1.0)], items("x"))


class SubtitleBytesTests(unittest.TestCase):
    """A15: UTF-8 sem BOM, todas as quebras LF, acentos preservados."""

    def test_a15_bytes_are_utf8_without_bom_and_lf_only(self) -> None:
        """Acentos e emoji saem em UTF-8, sem BOM e sem CR em nenhum lugar, nos dois formatos."""

        cues = [occurrence(1, 0.0, 1.0), occurrence(2, 2.0, 3.0)]
        texts = items("Ação rápida\r\nsegunda linha", "Coração 😀")

        for fmt in ("srt", "vtt"):
            with self.subTest(fmt=fmt):
                data = subtitle_document(fmt, cues, texts)
                self.assertIsInstance(data, bytes)
                self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
                self.assertNotIn(b"\r", data)
                self.assertIn("Ação rápida".encode("utf-8"), data)
                self.assertIn("Coração 😀".encode("utf-8"), data)
                self.assertTrue(data.endswith(b"\n\n"))
                data.decode("utf-8")  # estrito: bytes inválidos levantam


if __name__ == "__main__":
    unittest.main()
