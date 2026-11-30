"""Testes do índice de pacotes por fonte (`live.build_packet_index`): as janelas da revisão sondam a fonte uma vez só.

A prova central compara, com o índice pronto, as respostas de `_review_first_source_pts` (com o oráculo de quadros
decodificados de `test_review_render.ReviewFirstFrameProbeTests`), de `_review_keyframe` e de `_review_video_clock` com as das sondagens de
sempre, em fontes de GOP longo com B-frames (NTSC), HEVC com B-frames e origem de contêiner deslocada, em posições num
quadro-chave, um tick de cada lado dele e entre o DTS e o PTS de um quadro-chave. Depois vêm: nenhum FFprobe com o índice
pronto, fonte alterada invalida o índice, índice não limpo devolve o primeiro quadro às sondagens, posição sem quadro-chave
é o mesmo erro seguro, e `stop_packet_index_builds` encerra a passada em andamento sem guardar nada.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from editor.render import live
from editor.ui.review import ReviewManager
from editor.ui.sessions import SessionStore
from editor.ui.state import PlanState
from tests.support import require_tools
from tests.test_decode_windows import create_gop_source, plan, segment
from tests.test_live_stream import live_workdir
from tests.test_ui_server import ui_workdir, wait_until
from tests import test_review_render


KEYFRAME_POSITIONS = {
    "h264.mp4": (0.0, 0.0334, 4.1, 8.0, 8.008, 8.341666, 8.341667, 8.3417, 8.5, 16.68, 16.683333, 19.9),
    "hevc.mp4": (0.0, 0.04, 1.99, 2.0, 2.0000001, 3.97, 4.0, 7.3, 14.96, 19.9),
    "shifted.mp4": (0.0, 0.02, 1.0, 1.99, 2.0, 3.1, 7.9),
}
"""Posições do quadro-chave: num chave (8,008 é o 2º da NTSC de GOP 250), um tick antes e depois, e entre DTS e PTS."""


def unindexed(function, *arguments):
    """Chama `function` como se a fonte não tivesse índice (a sondagem de sempre), sem apagar o índice pronto."""

    with patch.object(live, "ready_packet_index", return_value=None):
        return function(*arguments)


class PacketIndexTests(unittest.TestCase):
    """Índice pronto: mesmas respostas das sondagens por janela, sem processo."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def setUp(self) -> None:
        # A memória do primeiro quadro guardaria a resposta de uma camada para a outra; cada caso parte dela vazia.
        live._FIRST_FRAME_CACHE.clear()
        self.addCleanup(live._FIRST_FRAME_CACHE.clear)

    def test_index_answers_like_the_probes_and_the_decoded_oracle(self) -> None:
        probes = test_review_render.ReviewFirstFrameProbeTests()
        with live_workdir() as root:
            for path, positions in probes._sources(root):
                clock = unindexed(live._review_video_clock, str(path))
                self.assertTrue(live.build_packet_index(path))
                index = live.ready_packet_index(path)
                self.assertIsNotNone(index)
                self.assertTrue(index.clean)
                self.assertEqual(live._review_video_clock(str(path)), clock)
                for position in positions:
                    with self.subTest(source=path.name, first_frame=position):
                        live._FIRST_FRAME_CACHE.clear()
                        expected = probes._oracle(path, position, 20.0)
                        self.assertEqual(live._indexed_first_pts(index, position), expected)
                        self.assertEqual(live._review_first_source_pts(str(path), position, 20.0), expected)
                for position in KEYFRAME_POSITIONS[path.name]:
                    with self.subTest(source=path.name, keyframe=position):
                        self.assertEqual(live._review_keyframe(str(path), position),
                                         unindexed(live._review_keyframe, str(path), position))

    def test_ready_index_runs_no_ffprobe_and_a_changed_source_drops_it(self) -> None:
        probes = test_review_render.ReviewFirstFrameProbeTests()
        with live_workdir() as root:
            h264 = root / "sources" / "h264.mp4"
            probes._make(h264, "30000/1001", ["-c:v", "libx264", "-g", "250", "-bf", "2"])
            self.assertTrue(live.build_packet_index(h264))
            calls, popen, run_tool = probes._recording()
            with patch.object(subprocess, "Popen", popen), patch.object(live.process, "run_tool", run_tool):
                live._review_video_clock(str(h264))
                live._review_first_source_pts(str(h264), 8.5, 20.0)
                live._review_keyframe(str(h264), 12.0)
            self.assertEqual(calls, [], "com o índice pronto nenhuma sondagem deve rodar")
            info = h264.stat()
            os.utime(h264, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
            self.assertIsNone(live.ready_packet_index(h264), "fonte alterada (mtime) não pode usar o índice antigo")

    def test_unclean_index_returns_the_first_frame_to_the_frame_probe(self) -> None:
        probes = test_review_render.ReviewFirstFrameProbeTests()
        with live_workdir() as root:
            h264 = root / "sources" / "h264.mp4"
            probes._make(h264, "30000/1001", ["-c:v", "libx264", "-g", "250", "-bf", "2"])
            self.assertTrue(live.build_packet_index(h264))
            key = live._source_identity(h264)
            with live._PACKET_INDEX_LOCK:
                index = live._PACKET_INDEXES[key]
                live._PACKET_INDEXES[key] = live.PacketIndex(index.time_base, index.origin, index.pts, index.keyframes, False)
            self.assertIsNone(live._indexed_first_pts(live.ready_packet_index(h264), 8.008))
            expected = probes._oracle(h264, 8.008, 20.0)
            calls, popen, run_tool = probes._recording()
            with patch.object(subprocess, "Popen", popen), patch.object(live.process, "run_tool", run_tool):
                self.assertEqual(live._review_first_source_pts(str(h264), 8.008, 20.0), expected)
            self.assertTrue(any("-show_frames" in call for call in calls), "o retorno aos quadros não aconteceu")

    def test_position_before_any_keyframe_is_the_same_safe_error(self) -> None:
        probes = test_review_render.ReviewFirstFrameProbeTests()
        with live_workdir() as root:
            h264 = root / "sources" / "h264.mp4"
            probes._make(h264, "25", ["-c:v", "libx264", "-g", "50"], seconds=2)
            self.assertTrue(live.build_packet_index(h264))
            index = live.ready_packet_index(h264)
            empty = live.PacketIndex(index.time_base, index.origin, index.pts, type(index.keyframes)("q"), True)
            with self.assertRaises(live.CliError) as context:
                live._indexed_keyframe(empty, 1.0)
            self.assertEqual(context.exception.code, "MEDIA_PROBE_FAILED")
            self.assertNotIn(str(root), context.exception.message)

    def test_stop_ends_a_running_build_without_storing_an_index(self) -> None:
        """A passada presa (um processo que nunca escreve) só termina por `stop_packet_index_builds`, e nada é guardado."""

        probes = test_review_render.ReviewFirstFrameProbeTests()
        with live_workdir() as root:
            h264 = root / "sources" / "h264.mp4"
            probes._make(h264, "25", ["-c:v", "libx264", "-g", "50"], seconds=2)
            real_popen = subprocess.Popen

            def stuck_popen(command, *args, **kwargs):
                """No lugar do FFprobe, um processo real que dorme sem escrever nada no stdout."""
                return real_popen([sys.executable, "-c", "import time; time.sleep(60)"], *args, **kwargs)

            results: list[bool] = []
            key = live._source_identity(h264)
            clock = live._review_video_clock(str(h264))  # fora do patch: só a passada dos pacotes fica presa
            with patch.object(subprocess, "Popen", stuck_popen):
                worker = threading.Thread(target=lambda: results.append(live.build_packet_index(h264, clock)))
                worker.start()
                deadline = time.monotonic() + 10
                while key not in live._PACKET_INDEX_BUILDS and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertIn(key, live._PACKET_INDEX_BUILDS, "a passada deveria estar registrada em andamento")
                live.stop_packet_index_builds()
                worker.join(15)
            self.assertFalse(worker.is_alive())
            self.assertEqual(results, [False])
            self.assertIsNone(live.ready_packet_index(h264))
            self.assertNotIn(key, live._PACKET_INDEX_BUILDS)


class ReviewManagerIndexTests(unittest.TestCase):
    """A pré-carga da revisão indexa as fontes da versão exibida, e o `shutdown` não deixa passada viva."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def test_preload_indexes_the_video_sources_and_shutdown_leaves_no_build(self) -> None:
        with ui_workdir() as root:
            create_gop_source(root / "sources" / "main.mp4")
            (root / "plan.json").write_text(json.dumps(plan([segment(0, 4), segment(10, 14)])), encoding="utf-8")
            snapshot = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: snapshot, preload=True)
            session = SessionStore().open()
            source = root / "sources" / "main.mp4"
            try:
                manager.open(session, snapshot, "full", 0)
                wait_until(lambda: live.ready_packet_index(source) is not None, timeout_s=60,
                           message="a pré-carga não indexou a fonte")
            finally:
                manager.shutdown()
            self.assertNotIn(live._source_identity(source), live._PACKET_INDEX_BUILDS)
            indexer = manager._index_thread
            self.assertTrue(indexer is None or not indexer.is_alive(), "a thread de indexação sobreviveu ao shutdown")

    def test_manager_without_preload_never_indexes(self) -> None:
        with ui_workdir() as root:
            create_gop_source(root / "sources" / "main.mp4")
            (root / "plan.json").write_text(json.dumps(plan([segment(0, 4)])), encoding="utf-8")
            snapshot = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: snapshot)
            session = SessionStore().open()
            try:
                manager.open(session, snapshot, "full", 0)
                time.sleep(1.0)
            finally:
                manager.shutdown()
            self.assertIsNone(live.ready_packet_index(root / "sources" / "main.mp4"))
            self.assertIsNone(manager._index_thread)
