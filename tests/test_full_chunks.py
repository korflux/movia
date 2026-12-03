"""Full em trechos paralelos (2.25.0, `render/chunks.py`): emendas, igualdade com o render único, recuo e limpeza.

A prova central é sem perdas: o vídeo cru (`framemd5`) dos grafos dos trechos, um após o outro, é o do grafo único da
full, quadro a quadro, num plano com fonte de 50 fps numa saída de 29,97, `motion`, `reframe`, camada de texto que
atravessa uma emenda e camada de vídeo que as emendas evitam. Depois vem o render real: a full em trechos tem o número de
quadros da grade e o mesmo áudio (PCM) da full num processo só, e os recuos (trecho que falha, áudio que falha) deixam
`.tmp` vazio. `MIN_CHUNK_S` é reduzido nos testes para o plano curto ter quatro trechos.
"""

from __future__ import annotations

from contextlib import contextmanager
from fractions import Fraction
import math
from pathlib import Path
import shutil
import subprocess
import unittest
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from editor.contracts import CliError
from editor.integrity.approval import approve_workdir
from editor.render import chunks
from editor.render.ffmpeg_graph import build_ffmpeg_graph
from editor.render.full import render_full
from editor.render.live import _without_audio
from editor.render.windows import TimeWindow
from tests.support import remove_tree, require_tools
from tests.test_full_grid import NTSC, frame_digests, make_source, segment
from tests.test_live_stream import KEYFRAMES, TEXT_LAYER, load


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def frames(count: int) -> float:
    """Instante da vaga `count` da grade de 29,97, com as 6 casas do plano."""

    return round(float(count / NTSC), 6)


def chunk_plan(*, profile_filter: str | None = None) -> dict[str, Any]:
    """Plano curto com o que mexe no relógio: 50 fps, `motion`, `reframe`, texto na emenda e camada de vídeo."""

    def crop(item: dict[str, Any], **extras: Any) -> dict[str, Any]:
        item["video"] = {**item["video"], "fit": "crop", **extras}
        return item

    profile: dict[str, Any] = {"aspect_ratio": "16:9"}
    if profile_filter is not None:
        profile["filter"] = profile_filter
    segments = [
        segment("ntsc", 0.0, frames(60)),
        segment("fifty", 0.31, round(0.31 + frames(119), 6)),
        crop(segment("ntsc", frames(90), frames(150)),
             motion={"from": {"x": 0.5, "y": 0.5, "zoom": 1.0}, "to": {"x": 0.7, "y": 0.4, "zoom": 1.8}}),
        segment("fifty", 4.5, round(4.5 + frames(119), 6)),
        crop(segment("ntsc", frames(160), frames(280)), reframe={"keyframes": KEYFRAMES}),
        segment("ntsc", frames(300), frames(330)),
    ]
    start_of_fourth = frames(60) + frames(119) + frames(60)
    return {
        "schema_version": 2,
        "profile": profile,
        "sources": [
            {"id": "ntsc", "kind": "video", "path": "sources/ntsc.mp4"},
            {"id": "fifty", "kind": "video", "path": "sources/fifty.mp4"},
        ],
        "segments": segments,
        "cuts": [],
        "layers": [
            {**TEXT_LAYER, "start_s": 1.0, "end_s": 9.0},
            {
                "type": "video", "source_id": "ntsc", "in_s": 1.0, "out_s": 2.5,
                "start_s": round(start_of_fourth - 0.5, 6), "end_s": round(start_of_fourth + 1.0, 6),
                "x": 0.5, "y": 0.5, "width": 0.4, "height": 0.4, "fit": "contain",
            },
        ],
        "audio_processing": {
            "normalize_loudness": True,
            "target_lufs": -16,
            "limiter": {"enabled": True, "ceiling_dbfs": -2},
            "ducking": False,
        },
    }


@contextmanager
def chunk_workdir(cache: Path, document: dict[str, Any]) -> Iterator[Path]:
    """Trabalho descartável com as duas fontes sintéticas e o plano gravado."""

    path = PROJECT_ROOT / f"tmp-full-chunks-{uuid4().hex}"
    (path / "sources").mkdir(parents=True)
    (path / ".tmp").mkdir()
    try:
        for name in ("ntsc.mp4", "fifty.mp4"):
            shutil.copy2(cache / name, path / "sources" / name)
        load(path, document)
        yield path
    finally:
        remove_tree(path)


def leftovers(workdir: Path) -> list[str]:
    """Temporários que sobraram em `.tmp`, fora o cache da revisão, onde a medição de sonoridade guarda o ganho."""

    return sorted(path.name for path in (workdir / ".tmp").iterdir() if path.name != ".review-cache")


def decoded(path: Path, stream: str, fmt: str) -> bytes:
    """Um stream decodificado do MP4 publicado (`framemd5` do vídeo ou PCM `s16le` do áudio)."""

    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", stream, "-f", fmt, "-"],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


class ChunkedFullTests(unittest.TestCase):
    """Emendas, igualdade sem perdas com o grafo único e render real em trechos."""

    cache: Path

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        cls.cache = PROJECT_ROOT / f"tmp-full-chunks-sources-{uuid4().hex}"
        cls.cache.mkdir()
        make_source(cls.cache / "ntsc.mp4", "30000/1001")
        make_source(cls.cache / "fifty.mp4", "50")

    @classmethod
    def tearDownClass(cls) -> None:
        remove_tree(cls.cache)

    def setUp(self) -> None:
        patcher = patch.object(chunks, "MIN_CHUNK_S", 2.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_seams_fall_on_cuts_outside_media_layers(self) -> None:
        with chunk_workdir(self.cache, chunk_plan()) as workdir:
            document, validation = load(workdir, chunk_plan())
            planned = chunks.plan_chunks(document, validation)
            assert planned is not None
            self.assertGreaterEqual(len(planned), 3)
            cuts = {float(item["start_s"]) for item in validation["timeline"]["segments"][1:]}
            layer = document["layers"][1]
            for chunk in planned[1:]:
                self.assertIn(chunk.start_s, cuts)
                self.assertFalse(layer["start_s"] < chunk.start_s < layer["end_s"])
                self.assertEqual(chunk.first_slot, math.ceil(Fraction(str(chunk.start_s)) * NTSC))
            self.assertIsNone(planned[-1].end_s)
            self.assertEqual([chunk.end_s for chunk in planned[:-1]], [chunk.start_s for chunk in planned[1:]])

    def test_no_chunks_for_short_timeline_or_profile_filter(self) -> None:
        with chunk_workdir(self.cache, chunk_plan()) as workdir:
            document, validation = load(workdir, chunk_plan())
            self.assertIsNone(chunks.plan_chunks(document, validation, max_chunks=1))
            with patch.object(chunks, "MIN_CHUNK_S", 60.0):
                self.assertIsNone(chunks.plan_chunks(document, validation))
            document, validation = load(workdir, chunk_plan(profile_filter="tmix=frames=3"))
            self.assertIsNone(chunks.plan_chunks(document, validation))

    def test_chunk_graphs_concatenate_to_the_single_graph_frame_by_frame(self) -> None:
        with chunk_workdir(self.cache, chunk_plan()) as workdir:
            document, validation = load(workdir, chunk_plan())
            silent = _without_audio(document)
            width = int(validation["profile"]["full_width"])
            height = int(validation["profile"]["full_height"])
            duration = float(validation["timeline"]["duration_seconds"])
            planned = chunks.plan_chunks(document, validation)
            assert planned is not None
            single = frame_digests(
                workdir, build_ffmpeg_graph(silent, validation, canvas_width=width, canvas_height=height, windows=True),
                validation, duration,
            )
            joined: list[str] = []
            for index, chunk in enumerate(planned):
                graph = build_ffmpeg_graph(
                    silent, validation, canvas_width=width, canvas_height=height, windows=True,
                    time_window=TimeWindow(chunk.start_s, chunk.end_s),
                )
                part = frame_digests(
                    workdir, graph, validation, chunks._chunk_duration(chunk, planned, index, NTSC, duration),
                )
                if chunk.end_s is not None:
                    self.assertEqual(len(part), planned[index + 1].first_slot - chunk.first_slot)
                joined.extend(part)
            self.assertEqual(len(single), math.ceil(Fraction(str(duration)) * NTSC))
            self.assertEqual(joined, single)

    def test_chunked_full_matches_single_process_frames_count_and_audio(self) -> None:
        with chunk_workdir(self.cache, chunk_plan()) as workdir:
            approve_workdir(workdir)
            with patch("editor.render.full.plan_chunks", return_value=None):
                single = render_full(workdir)
            single_audio = decoded(workdir / "full.mp4", "0:a", "s16le")
            single_frames = decoded(workdir / "full.mp4", "0:v", "framemd5").decode().count("\n0,")
            result = render_full(workdir)
            self.assertEqual(single["decode"]["chunks"], 1)
            self.assertGreaterEqual(result["decode"]["chunks"], 3)
            self.assertEqual(result["audio"]["loudness"], single["audio"]["loudness"])
            self.assertEqual(decoded(workdir / "full.mp4", "0:a", "s16le"), single_audio)
            frames_published = decoded(workdir / "full.mp4", "0:v", "framemd5").decode().count("\n0,")
            self.assertEqual(frames_published, single_frames)
            duration = float(result["timeline_duration_seconds"])
            self.assertEqual(frames_published, math.ceil(Fraction(str(duration)) * NTSC))
            self.assertEqual(leftovers(workdir), [])

    def test_failed_chunk_falls_back_to_single_process(self) -> None:
        with chunk_workdir(self.cache, chunk_plan()) as workdir:
            approve_workdir(workdir)
            failing = patch("editor.render.chunks.process.run_tools_concurrently",
                            side_effect=lambda tool, commands, **_: [1] * len(commands))
            with failing as runner:
                result = render_full(workdir)
            self.assertEqual(result["decode"]["chunks"], 1)
            self.assertTrue((workdir / "full.mp4").is_file())
            self.assertGreaterEqual(runner.call_count, 1)
            self.assertEqual(leftovers(workdir), [])

    def test_rejected_join_falls_back_to_single_process(self) -> None:
        with chunk_workdir(self.cache, chunk_plan()) as workdir:
            approve_workdir(workdir)
            failure = CliError(code="RENDER_FAILED", message="junção recusada", exit_code=5)
            with patch("editor.render.chunks._join", side_effect=failure):
                result = render_full(workdir)
            self.assertEqual(result["decode"]["chunks"], 1)
            self.assertTrue((workdir / "full.mp4").is_file())
            self.assertEqual(leftovers(workdir), [])

    def test_audio_failure_stops_the_chunks_and_cleans_up(self) -> None:
        with chunk_workdir(self.cache, chunk_plan()) as workdir:
            approve_workdir(workdir)
            failure = CliError(code="RENDER_FAILED", message="falha simulada do áudio", exit_code=5)
            with patch("editor.render.chunks.render_mix", side_effect=failure):
                with self.assertRaises(CliError) as raised:
                    render_full(workdir)
            self.assertEqual(raised.exception.code, "RENDER_FAILED")
            self.assertFalse((workdir / "full.mp4").exists())
            self.assertEqual(leftovers(workdir), [])


if __name__ == "__main__":
    unittest.main()
