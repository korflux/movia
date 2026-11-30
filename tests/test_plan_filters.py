"""Filtro FFmpeg livre do plano (PLAN-03): classificação, validação, grafo e equivalência entre revisão e full.

Cobre:

1. A classificação de `plan/filters.py` está completa para o FFmpeg instalado: todo filtro de uma entrada e uma saída
   (V->V, A->A) está aceito ou bloqueado, e todo nome aceito existe. Um FFmpeg novo com filtro não classificado
   derruba este teste em vez de liberar o filtro em silêncio.
2. `validate_filter_chain` aceita cadeias lineares de filtros comuns e recusa rótulos e ramos, filtros de arquivo, de
   tempo e de hardware, opção de arquivo (pelo nome e posicional), tipo trocado, controle e tamanho.
3. O plano aceita `filter` nos quatro pontos e recusa com `PLAN_INVALID` e o caminho do campo; `filter` em segmento
   `mute` é recusado; o hash do plano muda com o filtro.
4. O grafo: sem filtro o texto não muda; com filtro a cadeia entra fechada pelas invariantes; a chave da janela da
   revisão muda com o filtro.
5. Equivalência sem perdas (framemd5 e PCM do grafo): `hflip,hflip` por segmento é o plano sem filtro; `hflip` por
   segmento é o `hflip` global; `volume=0.5` no grupo é o mesmo no mix global; o stream ao vivo a partir de T e as
   janelas da revisão batem com a full com filtros de vídeo e de áudio.
6. Render real: `render full` de um plano aprovado com os quatro filtros publica H.264/AAC.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
import unittest
from pathlib import Path
from typing import Any

from editor import dependencies
from editor.contracts import CliError
from editor.integrity.approval import approve_workdir
from editor.plan import filters
from editor.plan.validation import load_validated_plan
from editor.render import live
from editor.render.ffmpeg_graph import USER_AUDIO_TAIL, build_ffmpeg_graph
from editor.render.full import render_full
from tests.support import require_tools
from tests.test_decode_windows import plan, segment
from tests.test_finish_review import window_digests
from tests.test_live_stream import LiveStreamTestCase, full_outputs, live_outputs, live_workdir, load


def installed_single_io_filters() -> tuple[set[str], set[str]]:
    """Filtros de vídeo e de áudio de uma entrada e uma saída do FFmpeg instalado (`ffmpeg -filters`)."""

    output = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, encoding="utf-8",
                            check=True).stdout
    video, audio = set(), set()
    for line in output.splitlines():
        match = re.match(r"\s*[T.][S.]\s+(\S+)\s+(\S+->\S+)\s", line)
        if match is None:
            continue
        name, arity = match.groups()
        if arity == "V->V":
            video.add(name)
        elif arity == "A->A":
            audio.add(name)
    return video, audio


class FilterClassificationTests(unittest.TestCase):
    """A lista revisada acompanha o FFmpeg instalado e a validação pura recusa o que deve."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg")

    def test_every_installed_single_io_filter_is_classified_and_every_allowed_name_exists(self) -> None:
        video, audio = installed_single_io_filters()
        self.assertTrue(video and audio, "a listagem do FFmpeg não foi lida")
        classified = filters.VIDEO_FILTERS | filters.AUDIO_FILTERS | filters.BLOCKED_FILTERS
        self.assertEqual(sorted((video | audio) - classified), [],
                         f"classifique em plan/filters.py os filtros novos (lista feita na {filters.FFMPEG_CLASSIFIED_VERSION})")
        self.assertEqual(sorted(filters.VIDEO_FILTERS - video), [])
        self.assertEqual(sorted(filters.AUDIO_FILTERS - audio), [])
        self.assertFalse(filters.VIDEO_FILTERS & filters.BLOCKED_FILTERS)
        self.assertFalse(filters.AUDIO_FILTERS & filters.BLOCKED_FILTERS)

    def test_linear_chains_of_common_filters_are_accepted(self) -> None:
        for chain, kind in (
            ("eq=contrast=1.1:saturation=1.2,unsharp=5:5:0.8", "video"),
            ("  hflip  ", "video"),
            ("colorbalance=rs=0.1,curves=preset=vintage", "video"),
            ("drawtext=text='Olá\\, mundo':x=10:y=10:fontsize=24", "video"),
            ("geq=lum='p(X\\,Y)':cb=128:cr=128", "video"),
            ("highpass=f=80,acompressor=threshold=0.1:ratio=3,loudnorm=I=-16", "audio"),
            ("volume@ganho=0.5", "audio"),
        ):
            with self.subTest(chain=chain):
                self.assertEqual(filters.validate_filter_chain(chain, kind), chain.strip())

    def test_unsafe_or_ill_formed_chains_are_refused_with_the_reason(self) -> None:
        for chain, kind, marker in (
            ("[0:v]hflip", "video", "cadeia linear"),
            ("hflip;movie=x.mp4", "video", "cadeia linear"),
            ("lut3d=file=x.cube", "video", "lê ou grava arquivos"),
            ("subtitles=legenda.srt", "video", "lê ou grava arquivos"),
            ("sendcmd=f=comandos.txt", "video", "lê ou grava arquivos"),
            ("setpts=0.5*PTS", "video", "muda o tempo"),
            ("atempo=2", "audio", "muda o tempo"),
            ("zoompan=z=2", "video", "muda o tempo"),
            ("scale_cuda=1280:720", "video", "hardware"),
            ("drawtext=arial.ttf:text=a", "video", "só aceita opções nomeadas"),
            ("drawtext=textfile=segredo.txt", "video", "aponta para arquivo"),
            ("drawtext=FontFile=x.ttf", "video", "aponta para arquivo"),
            ("loudnorm=stats_file=x.json", "audio", "aponta para arquivo"),
            ("metadata=mode=print:file=log.txt", "video", "aponta para arquivo"),
            ("volume=2", "video", "não é um filtro de vídeo"),
            ("hflip", "audio", "não é um filtro de áudio"),
            ("filtro_inexistente", "video", "não é um filtro"),
            ("eq=contrast=1\n,hflip", "video", "controle"),
            ("drawtext=text='aberto", "video", "sem fechamento"),
            ("", "video", "de 1 a"),
            ("hflip," * 1000, "video", "de 1 a"),
            ("Hflip", "video", "nome válido"),
        ):
            with self.subTest(chain=chain[:40]):
                with self.assertRaises(filters.FilterError) as refused:
                    filters.validate_filter_chain(chain, kind)
                self.assertIn(marker, str(refused.exception))
        with self.assertRaises(filters.FilterError):
            filters.validate_filter_chain(["hflip"], "video")


class FilterPlanAndGraphTests(LiveStreamTestCase):
    """Campos do plano, grafo e equivalência sem perdas com a fonte sintética de `test_live_stream`."""

    def filtered(self, **fields: Any) -> dict[str, Any]:
        """Plano de dois segmentos com os filtros dados: `video`, `audio` (segmento), `profile` e `processing`."""

        document = plan([segment(2, 4), segment(10, 12)])
        for item in document["segments"]:
            if "video" in fields:
                item["video"]["filter"] = fields["video"]
            if "audio" in fields:
                item["audio"]["filter"] = fields["audio"]
        if "profile" in fields:
            document["profile"]["filter"] = fields["profile"]
        if "processing" in fields:
            document["audio_processing"] = {**document["audio_processing"], "filter": fields["processing"]}
        return document

    def test_plan_accepts_the_four_fields_and_refuses_with_the_field_path(self) -> None:
        with live_workdir() as workdir:
            self.install_sources(workdir)
            plain_document, plain = load(workdir, self.filtered())
            document, validation = load(workdir, self.filtered(
                video="eq=contrast=1.1", audio="highpass=f=80", profile="vignette", processing="acompressor",
            ))
            self.assertEqual(validation["audio_processing"]["filter"], "acompressor")
            self.assertNotIn("filter", plain["audio_processing"])
            self.assertNotEqual(validation["plan_sha256"], plain["plan_sha256"])
            for fields, location in (
                ({"video": "setpts=2*PTS"}, "segments[].video.filter"),
                ({"audio": "hflip"}, "segments[].audio.filter"),
                ({"profile": "lut3d=file=x.cube"}, "profile.filter"),
                ({"processing": "[a]anull"}, "audio_processing.filter"),
            ):
                with self.subTest(campo=location):
                    with self.assertRaises(CliError) as refused:
                        load(workdir, self.filtered(**fields))
                    self.assertEqual(refused.exception.code, "PLAN_INVALID")
                    self.assertIn(location, refused.exception.message)
            muted = self.filtered()
            muted["segments"][0]["audio"] = {"mode": "mute", "tracks": [], "filter": "volume=0.5"}
            with self.assertRaises(CliError) as refused:
                load(workdir, muted)
            self.assertIn("mute", refused.exception.message)

    def test_graph_without_filter_is_unchanged_and_with_filter_closes_the_chain(self) -> None:
        with live_workdir() as workdir:
            self.install_sources(workdir)
            document, validation = load(workdir, self.filtered())
            plain = build_ffmpeg_graph(document, validation, canvas_width=160, canvas_height=90).filter_complex
            self.assertNotIn("user]", plain)
            self.assertNotIn("vprofile", plain)
            document, validation = load(workdir, self.filtered(
                video="hflip", audio="volume=0.5", profile="negate", processing="volume=0.8",
            ))
            graph = build_ffmpeg_graph(document, validation, canvas_width=160, canvas_height=90).filter_complex
            self.assertIn("[v0user]hflip,scale=160:90:force_original_aspect_ratio=increase,crop=160:90:(iw-ow)/2:(ih-oh)/2,"
                          "setsar=1,format=yuv420p[v0]", graph)
            self.assertIn("negate,scale=160:90", graph)
            self.assertIn(f"volume=0.5,{USER_AUDIO_TAIL}[", graph)
            self.assertIn(f"volume=0.8,{USER_AUDIO_TAIL},atrim=start=0", graph)
            keys = set()
            for chain in (None, "hflip", "vflip"):
                fields = {} if chain is None else {"video": chain}
                document, validation = load(workdir, self.filtered(**fields))
                keys.add(live.review_window_key(workdir, document, validation, 0, 25, "1/2"))
            self.assertEqual(len(keys), 3)

    def test_segment_and_global_filters_are_equivalent_losslessly(self) -> None:
        with live_workdir() as workdir:
            self.install_sources(workdir)

            def outputs(**fields: Any):
                document, validation = load(workdir, self.filtered(**fields))
                return full_outputs(workdir, document, validation)

            plain = outputs()
            frames = [digest for _, _, digest in plain.frames]
            self.assertEqual(len(frames), 100)
            self.assertEqual([digest for _, _, digest in outputs(video="hflip,hflip").frames], frames)
            flipped = [digest for _, _, digest in outputs(video="hflip").frames]
            self.assertNotEqual(flipped, frames)
            self.assertEqual([digest for _, _, digest in outputs(profile="hflip").frames], flipped)
            segment_audio = outputs(audio="volume=0.5").pcm
            self.assertNotEqual(segment_audio, plain.pcm)
            self.assertEqual(outputs(processing="volume=0.5").pcm, segment_audio)

    def test_live_stream_and_review_windows_equal_the_full_with_filters(self) -> None:
        with live_workdir() as workdir:
            self.install_sources(workdir)
            document, validation = load(workdir, self.filtered(
                video="eq=contrast=1.3:saturation=1.4,hflip", audio="volume=0.5", profile="negate",
                processing="volume=0.9",
            ))
            reference = full_outputs(workdir, document, validation)
            # Dois segmentos de 2 s a 25 qps: a comparação nunca é entre listas vazias.
            self.assertEqual(len(reference.frames), 100)
            self.assertTrue(reference.pcm)
            for start in (0.0, 1.0, 2.04, 3.0):
                with self.subTest(t=start):
                    document, validation = load(workdir, copy.deepcopy(document))
                    state, produced = live_outputs(workdir, document, validation, start)
                    first = round(start * state.frame_rate)
                    self.assertEqual([digest for _, _, digest in produced.frames],
                                     [digest for _, _, digest in reference.frames[first:]])
            digests = [digest for _, _, digest in reference.frames]
            for first, count in ((0, 100), (17, 30)):
                with self.subTest(janela=(first, count)):
                    document, validation = load(workdir, copy.deepcopy(document))
                    state = live.prepare_review_video(workdir, document, validation, first, count, "full")
                    self.assertEqual(window_digests(workdir, state), digests[first:first + count])

    def test_full_render_of_an_approved_plan_with_the_four_filters(self) -> None:
        require_tools("ffprobe")
        with live_workdir() as workdir:
            self.install_sources(workdir)
            (workdir / "plan.json").write_text(json.dumps(self.filtered(
                video="eq=saturation=1.5", audio="highpass=f=100", profile="vignette", processing="acompressor",
            )), encoding="utf-8")
            load_validated_plan(workdir)
            approve_workdir(workdir)
            render_full(workdir, accel="none")
            full = workdir / "full.mp4"
            probe = subprocess.run(
                [str(dependencies.resolve_executable("ffprobe")), "-v", "error", "-show_entries", "stream=codec_name",
                 "-of", "csv=p=0", str(full)], capture_output=True, encoding="utf-8", check=True,
            ).stdout.split()
            self.assertEqual(sorted(probe), ["aac", "h264"])


if __name__ == "__main__":
    unittest.main()
