"""Grade de quadros da full: cada segmento ocupa as vagas que o plano define, como na revisão.

Defeito corrigido (registro de 2026-11-30, S04E54): o vídeo da full seguia o relógio do `concat`, em que cada
segmento começa onde terminou o último quadro mantido pelo `trim` do anterior, enquanto o áudio segue o `start_s` do
plano. Um segmento de fonte a 50 fps numa saída de 29,97 empurrava esse relógio e o vídeo de todo o resto da full saía
2 quadros (67 ms) atrás do áudio.

A prova compara quadros crus (`framemd5`, sem encoder): o grafo da full inteira contra o grafo com janela de tempo que
começa no corte seguinte, cujo primeiro quadro está, por construção, no instante do plano. Com a grade os dois
coincidem quadro a quadro a partir da vaga do corte; sem ela a full fica deslocada. É também a propriedade de que o
render da full em trechos paralelos depende (emendas sempre em cortes).
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
import subprocess
import unittest
from typing import Any
from uuid import uuid4

from editor import dependencies
from editor.render.ffmpeg_graph import FfmpegGraph, build_ffmpeg_graph
from editor.render.live import _without_audio
from editor.render.preview import _build_ffmpeg_arguments, _number
from editor.render.windows import TimeWindow
from tests.support import require_tools
from tests.test_live_stream import live_workdir, load


NTSC = Fraction(30000, 1001)
SOURCE_DURATION_S = 12


def make_source(path: Path, rate: str) -> None:
    """Fonte H.264/AAC 160x90 de imagem sempre diferente (`testsrc2`) na taxa pedida, com GOP curto."""

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate={rate}:duration={SOURCE_DURATION_S}",
            "-f", "lavfi", "-i", f"sine=frequency=330:sample_rate=48000:duration={SOURCE_DURATION_S}",
            "-c:v", "libx264", "-g", "12", "-pix_fmt", "yuv420p", "-c:a", "aac", "-aac_pns", "0",
            "-movflags", "+faststart", "-y", str(path),
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))


def segment(source_id: str, in_s: float, out_s: float) -> dict[str, Any]:
    """Segmento de vídeo com o áudio da própria fonte no mesmo recorte."""

    return {
        "video": {"source_id": source_id, "in_s": in_s, "out_s": out_s, "fit": "preserve"},
        "audio": {"mode": "keep", "tracks": [{"source_id": source_id, "in_s": in_s, "out_s": out_s, "gain_db": 0}]},
    }


def grid_plan() -> dict[str, Any]:
    """Plano no formato do S04E54: cortes na grade de 29,97 e um trecho de 50 fps cuja duração não cabe na grade dele.

    119 quadros de 29,97 (3,970633 s) valem 198,53 quadros de 50 fps: o `trim` mantém um número inteiro de quadros e
    o relógio do `concat` passa do corte do plano.
    """

    def frames(count: int) -> float:
        return round(float(count / NTSC), 6)

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "ntsc", "kind": "video", "path": "sources/ntsc.mp4"},
            {"id": "fifty", "kind": "video", "path": "sources/fifty.mp4"},
        ],
        "segments": [
            segment("ntsc", 0.0, frames(60)),
            segment("fifty", 0.31, round(0.31 + frames(119), 6)),
            segment("fifty", 4.5, round(4.5 + frames(119), 6)),
            segment("ntsc", frames(90), frames(240)),
            segment("ntsc", frames(250), frames(280)),
        ],
        "cuts": [],
        "layers": [],
        "audio_processing": {
            "normalize_loudness": False,
            "target_lufs": -16,
            "limiter": {"enabled": False, "ceiling_dbfs": -1},
            "ducking": False,
        },
    }


def frame_digests(workdir: Path, graph: FfmpegGraph, validation: dict[str, Any], seconds: float) -> list[str]:
    """`framemd5` do vídeo cru do grafo, na taxa da full (`-r` da primeira fonte), com as entradas reais do render."""

    filter_option = dependencies.ffmpeg_filter_option()
    command = _build_ffmpeg_arguments(
        graph, validation["sources"], Path("out.mp4"), filter_script=Path("filter.txt"),
        duration_seconds=seconds, frame_rate=float(NTSC),
    )
    inputs = command[: command.index(filter_option)]
    script = workdir / f"filter-{uuid4().hex}.txt"
    script.write_bytes(graph.filter_complex.encode("utf-8"))
    result = subprocess.run(
        ["ffmpeg", *inputs, filter_option, str(script), "-map", f"[{graph.video_label}]",
         "-r", _number(float(NTSC)), "-t", _number(seconds), "-f", "framemd5", "-"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return [line.rsplit(",", 1)[1].strip() for line in result.stdout.decode().splitlines()
            if line and not line.startswith("#")]


class FullFrameGridTests(unittest.TestCase):
    """O vídeo da full segue a grade do plano depois de um segmento de taxa diferente da saída."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def test_full_frames_after_a_fifty_fps_segment_stay_on_the_plan_grid(self) -> None:
        with live_workdir() as workdir:
            make_source(workdir / "sources" / "ntsc.mp4", "30000/1001")
            make_source(workdir / "sources" / "fifty.mp4", "50")
            document, validation = load(workdir, grid_plan())
            # Só o vídeo: o áudio segue o plano por `adelay` e não é o que está em prova aqui.
            document = _without_audio(document)
            width = int(validation["profile"]["full_width"])
            height = int(validation["profile"]["full_height"])
            duration = float(validation["timeline"]["duration_seconds"])
            full = frame_digests(
                workdir, build_ffmpeg_graph(document, validation, canvas_width=width, canvas_height=height,
                                            windows=True), validation, duration)
            self.assertEqual(len(full), round(duration * NTSC))
            for index in (2, 3, 4):
                cut = float(validation["timeline"]["segments"][index]["start_s"])
                with self.subTest(cut_segment=index):
                    window = build_ffmpeg_graph(document, validation, canvas_width=width, canvas_height=height,
                                                windows=True, time_window=TimeWindow(cut))
                    tail = frame_digests(workdir, window, validation, duration - cut)
                    slot = round(cut * NTSC)
                    self.assertEqual(tail, full[slot:slot + len(tail)])


if __name__ == "__main__":
    unittest.main()
