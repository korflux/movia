"""Entrada permissiva (MEDIA-03): `source normalize`, JPEG sondado como `image2` e fonte girada no plano.

Cobre:

1. `source normalize` converte formatos fora do contrato (MKV com VP9 e Opus, ProRes 422 de 10 bits, vídeo com alfa,
   FLAC, JPEG) numa cópia que `media.inspect_source` aceita, em `sources/derived/`, com receita ao lado e sem
   alterar o original.
2. A rotação de exibição vira pixels (largura e altura trocadas, sem matriz na saída), a taxa variável vira constante
   e o pixel não quadrado vira quadrado.
3. Faixa de áudio escolhida por `--audio-stream`; faixa inexistente é `ARGUMENT_INVALID`.
4. Playlist HLS é recusada antes de qualquer conversão (o FFmpeg leria outros arquivos ou a rede).
5. JPEG que o FFprobe sonda como `image2` é aceito no plano, e a mensagem de fonte recusada nomeia o `source_id`.
6. Fonte girada no plano traz `rotation` no registro, com as dimensões exibidas e sem aviso (rotação nativa da 2.17.0,
   coberta por inteiro em `tests/test_rotated_sources.py`).

As mídias são geradas aqui por `ffmpeg -f lavfi` numa pasta descartável `tmp-normalize-<uuid4>`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from uuid import uuid4

from editor import media
from editor.contracts import CliError
from editor.normalize import normalize_source
from editor.plan.validation import source_warnings, validate_plan
from tests.support import remove_tree, require_tools

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def ffmpeg(*arguments: str) -> None:
    """Gera uma mídia de teste; falha do FFmpeg derruba o teste com a saída dele."""

    subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *arguments],
                   check=True, capture_output=True)


def probe_streams(path: Path) -> list[dict]:
    """Streams da cópia publicada, lidos direto do FFprobe."""

    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-print_format", "json", str(path)],
        check=True, capture_output=True, encoding="utf-8",
    )
    return json.loads(result.stdout)["streams"]


def mute_plan(source_id: str, path: str, out_s: float = 0.5) -> dict:
    """Plano mínimo com um segmento mudo da fonte dada."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [{"id": source_id, "kind": "video", "path": path}],
        "segments": [{"video": {"source_id": source_id, "in_s": 0, "out_s": out_s, "fit": "contain"},
                      "audio": {"mode": "mute", "tracks": []}}],
        "cuts": [],
        "layers": [],
        "audio_processing": {"normalize_loudness": False, "target_lufs": -16,
                             "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False},
    }


class NormalizeSourceTests(unittest.TestCase):
    """Conversões reais pelo FFmpeg e conferência da cópia pelo contrato de `media.py`."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def setUp(self) -> None:
        self.root = PROJECT_ROOT / f"tmp-normalize-{uuid4().hex}"
        (self.root / "inputs").mkdir(parents=True)
        self.addCleanup(remove_tree, self.root)

    def input(self, name: str) -> Path:
        return self.root / "inputs" / name

    def assert_contract(self, record: dict, *, image: bool = False, alpha: bool = False) -> Path:
        """A cópia existe, passa no contrato e tem a receita ao lado."""

        output = self.root / record["path"]
        self.assertTrue(output.is_file())
        self.assertTrue(record["path"].startswith("sources/derived/"))
        media.inspect_source(output, require_audio=False, require_video=False, allow_image=image,
                             allow_alpha_layer=alpha)
        recipe = json.loads((self.root / record["recipe"]).read_text(encoding="utf-8"))
        self.assertEqual(recipe["output"]["path"], record["path"])
        # A receita guarda só o nome da entrada, nunca o caminho absoluto.
        self.assertNotIn(str(self.root), json.dumps(recipe))
        return output

    def test_mkv_with_vp9_and_opus_becomes_h264_aac_mp4_and_the_original_is_untouched(self) -> None:
        source = self.input("gravacao.mkv")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30", "-f", "lavfi", "-i", "sine=d=2",
               "-t", "2", "-c:v", "libvpx-vp9", "-c:a", "libopus", str(source))
        before = source.read_bytes()
        record = normalize_source(self.root, source, "gravacao")
        self.assert_contract(record)
        self.assertEqual((record["video_codec"], record["audio_codec"], record["container"]), ("h264", "aac", "mp4"))
        self.assertEqual(source.read_bytes(), before)
        with self.assertRaises(CliError) as refused:
            media.inspect_source(source, require_audio=False)
        self.assertEqual(refused.exception.code, "MEDIA_UNSUPPORTED")

    def test_ten_bit_prores_becomes_hevc_main_10(self) -> None:
        source = self.input("camera.mov")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=1", "-c:v", "prores_ks",
               "-profile:v", "2", "-pix_fmt", "yuv422p10le", str(source))
        record = normalize_source(self.root, source, "camera")
        output = self.assert_contract(record)
        video = probe_streams(output)[0]
        self.assertEqual((video["codec_name"], video["profile"], video["pix_fmt"]), ("hevc", "Main 10", "yuv420p10le"))

    def test_video_with_alpha_becomes_prores_4444_for_the_video_layer(self) -> None:
        source = self.input("lower.mov")
        ffmpeg("-f", "lavfi", "-i", "color=c=red@0.5:size=320x180:rate=25:duration=1,format=rgba",
               "-c:v", "qtrle", str(source))
        record = normalize_source(self.root, source, "lower")
        self.assert_contract(record, alpha=True)
        self.assertEqual((record["video_codec"], record["video_alpha"], record["path"]),
                         ("prores", True, "sources/derived/lower.mov"))

    def test_rotation_is_baked_into_the_pixels(self) -> None:
        plain = self.input("plain.mp4")
        rotated = self.input("celular.mp4")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=1", "-c:v", "libx264", str(plain))
        ffmpeg("-display_rotation", "90", "-i", str(plain), "-c", "copy", str(rotated))
        self.assertEqual(media.inspect_source(rotated, require_audio=False).rotation, 90)
        record = normalize_source(self.root, rotated, "celular")
        output = self.assert_contract(record)
        self.assertEqual((record["video_width"], record["video_height"], record["rotation_applied"]), (240, 320, 90))
        self.assertEqual(media.inspect_source(output, require_audio=False).rotation, 0)

    def test_variable_frame_rate_and_non_square_pixels_become_constant_and_square(self) -> None:
        source = self.input("vfr.mp4")
        # Quadros com PTS irregulares (`setpts` com ruído) e SAR 2:1.
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=2,setpts='N/30/TB+0.01*random(1)/TB',setsar=2",
               "-fps_mode", "vfr", "-c:v", "libx264", str(source))
        record = normalize_source(self.root, source, "vfr")
        output = self.assert_contract(record)
        video = probe_streams(output)[0]
        self.assertEqual(video["avg_frame_rate"], video["r_frame_rate"])
        self.assertEqual((video["width"], video["height"]), (640, 240))
        self.assertIn(video.get("sample_aspect_ratio", "1:1"), ("1:1", "0:1"))

    def test_audio_stream_selects_the_track_and_a_missing_track_is_refused(self) -> None:
        source = self.input("duas.mkv")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=1",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
               "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-c:a", "flac", str(source))
        record = normalize_source(self.root, source, "duas", audio_stream=1)
        self.assert_contract(record)
        self.assertEqual((record["audio_stream"], record["audio_streams_in_input"]), (1, 2))
        with self.assertRaises(CliError) as missing:
            normalize_source(self.root, source, "duas", audio_stream=2)
        self.assertEqual(missing.exception.code, "ARGUMENT_INVALID")

    def test_audio_only_flac_becomes_wav_and_jpeg_becomes_png(self) -> None:
        flac = self.input("voz.flac")
        jpeg = self.input("foto.jpg")
        ffmpeg("-f", "lavfi", "-i", "sine=d=1", "-c:a", "flac", str(flac))
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240", "-frames:v", "1", str(jpeg))
        audio = normalize_source(self.root, flac, "voz")
        self.assert_contract(audio)
        self.assertEqual((audio["kind"], audio["audio_codec"], audio["path"]), ("audio", "pcm_s16le", "sources/derived/voz.wav"))
        image = normalize_source(self.root, jpeg, "foto")
        self.assert_contract(image, image=True)
        self.assertEqual((image["kind"], image["path"]), ("image", "sources/derived/foto.png"))

    def test_hls_playlist_is_refused_before_any_conversion(self) -> None:
        segment = self.input("parte.ts")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=1", "-c:v", "libx264", str(segment))
        playlist = self.input("lista.m3u8")
        playlist.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1.0,\nparte.ts\n#EXT-X-ENDLIST\n", encoding="utf-8")
        with self.assertRaises(CliError) as refused:
            normalize_source(self.root, playlist, "lista")
        self.assertIn(refused.exception.code, ("MEDIA_UNSUPPORTED", "MEDIA_PROBE_FAILED"))
        self.assertFalse((self.root / "sources" / "derived" / "lista.mp4").exists())

    def test_cli_envelope_derives_the_source_id_from_the_input(self) -> None:
        source = self.input("Clipe Final.webm")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=1", "-c:v", "libvpx-vp9", str(source))
        result = subprocess.run(
            [sys.executable, "-B", "-m", "editor", "source", "normalize", "--workdir", str(self.root),
             "--input", str(source), "--json"],
            capture_output=True, encoding="utf-8", cwd=PROJECT_ROOT,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        envelope = json.loads(result.stdout)
        self.assertEqual((envelope["command"], envelope["data"]["video_codec"]), ("source normalize", "h264"))
        self.assertTrue((self.root / envelope["data"]["path"]).is_file())


class PermissiveSourcesInPlanTests(unittest.TestCase):
    """JPEG `image2`, mensagem com o `source_id` e o aviso de rotação no `plan validate`."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def setUp(self) -> None:
        self.root = PROJECT_ROOT / f"tmp-normalize-{uuid4().hex}"
        (self.root / "sources").mkdir(parents=True)
        self.addCleanup(remove_tree, self.root)

    def write_plan(self, plan: dict) -> None:
        (self.root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def test_jpeg_probed_as_image2_is_accepted(self) -> None:
        jpeg = self.root / "sources" / "foto.jpg"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240", "-frames:v", "1", str(jpeg))
        metadata = media.inspect_source(jpeg, require_audio=False, allow_image=True)
        self.assertEqual((metadata.video_codec, metadata.video_width), ("mjpeg", 320))

    def test_refused_source_message_names_the_source_id(self) -> None:
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=1", "-c:v", "mpeg4",
               str(self.root / "sources" / "antigo.mp4"))
        self.write_plan(mute_plan("antigo", "sources/antigo.mp4"))
        with self.assertRaises(CliError) as refused:
            validate_plan(self.root)
        self.assertEqual(refused.exception.code, "PLAN_INVALID")
        self.assertIn("antigo", refused.exception.message)
        self.assertIn("source normalize", refused.exception.message)

    def test_rotated_source_is_recorded_with_displayed_dimensions_and_no_warning(self) -> None:
        plain = self.root / "plain.mp4"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=1", "-c:v", "libx264", str(plain))
        ffmpeg("-display_rotation", "-90", "-i", str(plain), "-c", "copy", str(self.root / "sources" / "cel.mp4"))
        self.write_plan(mute_plan("cel", "sources/cel.mp4"))
        result = validate_plan(self.root)
        record = result["sources"][0]
        self.assertEqual((record["rotation"], record["video_width"], record["video_height"]), (270, 240, 320))
        self.assertNotIn("warnings", result)

    def test_variable_frame_rate_source_warns_and_its_normalized_copy_does_not(self) -> None:
        """2.17.0: taxa nominal e média diferentes viram `variable_frame_rate` e `SOURCE_VFR`; a cópia CFR não avisa."""

        vfr = self.root / "sources" / "vfr.mp4"
        # 30 quadros por segundo no primeiro segundo e 15 depois, como o celular que reduz a taxa no escuro.
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=2,setpts='if(lt(N\,30)\,N/30\,1+(N-30)/15)/TB'",
               "-fps_mode", "vfr", "-c:v", "libx264", str(vfr))
        self.write_plan(mute_plan("vfr", "sources/vfr.mp4", out_s=1.5))
        result = validate_plan(self.root)
        self.assertEqual(result["sources"][0]["variable_frame_rate"], True)
        self.assertEqual(result["warnings"], [{"code": "SOURCE_VFR", "items": ["vfr"]}])
        copy = normalize_source(self.root, vfr, "cfr")
        self.write_plan(mute_plan("cfr", copy["path"]))
        result = validate_plan(self.root)
        self.assertNotIn("variable_frame_rate", result["sources"][0])
        self.assertNotIn("warnings", result)

    def test_warning_rules_are_pure_and_keep_hdr_first(self) -> None:
        sources = [{"id": "a", "hdr": True}, {"id": "b", "rotation": 90}, {"id": "c", "variable_frame_rate": True}]
        # A rotação é informativa desde a 2.17.0 e não gera aviso; HDR sem tone mapping vem antes da taxa variável.
        self.assertEqual(source_warnings(sources), [{"code": "HDR_NOT_TONEMAPPED", "items": ["a"]},
                                                    {"code": "SOURCE_VFR", "items": ["c"]}])
        self.assertEqual(source_warnings([{"id": "c"}]), [])


if __name__ == "__main__":
    unittest.main()
