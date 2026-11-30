"""Phase 21, passo 3: cor da fonte no registro de `plan validate`, HEVC `yuvj420p` e aviso `HDR_NOT_TONEMAPPED`.

Cobre:

1. A1: fonte HEVC Main `yuvj420p` bt709/pc (gerada por libx265) é aceita e o registro traz `color_range` `pc`,
   `color_space` `bt709` e `hdr` falso, sem aviso.
2. A8, parte do `plan validate` (preview e full ficam no passo 9): transferência `smpte2084`, transferência
   `arib-std-b67` e primárias `bt2020` trazem o aviso `HDR_NOT_TONEMAPPED` com o `source_id` quando o tone mapping está
   desligado (`profile.hdr_tonemap: false`); no padrão da 2.17.0 o registro traz `tonemap` verdadeiro e não há aviso. O
   side data estático de mastering display só vem do primeiro quadro, então uma fonte sem marcação de cor com
   `master-display` também é HDR; sem o side data, não é.
3. A regra pura da leitura de cor sobre payloads do FFprobe (sem FFmpeg): campos `unknown` viram `None`, `yuvj*`
   vale `pc`, side data de HDR e de Dolby Vision do stream entram em `hdr`.
4. `hdr_warnings` é a regra única do aviso e o envelope da CLI só ganha `warnings` com fonte HDR sem tone mapping.

As fontes são geradas aqui por `ffmpeg -f lavfi` + `libx265`, numa pasta descartável `tmp-color-metadata-<uuid4>`.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import unittest
from uuid import uuid4

from editor import media
from editor.integrity.approval import approve_workdir
from editor.plan.validation import hdr_warnings, validate_plan
from editor.render.full import render_full
from editor.render.preview import render_preview
from tests.support import remove_tree, require_tools

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MASTER_DISPLAY = (
    "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400"
)


def make_hevc(path: Path, *, pix_fmt: str = "yuv420p", x265: str = "", flags: tuple[str, ...] = ()) -> None:
    """HEVC de 1 s sem áudio, com a cor marcada por `x265-params` e/ou flags do encoder (`flags`)."""

    params = ":".join(item for item in ("log-level=error", x265) if item)
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=320x180:rate=25:duration=1", "-c:v", "libx265", "-preset", "ultrafast",
         "-pix_fmt", pix_fmt, *flags, "-x265-params", params, "-an", str(path)],
        check=True, capture_output=True,
    )


def plan_for(source_ids: list[str]) -> dict:
    """Plano mínimo com um segmento mudo por fonte (`sources/<id>.mp4`)."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [{"id": item, "kind": "video", "path": f"sources/{item}.mp4"} for item in source_ids],
        "segments": [
            {"video": {"source_id": item, "in_s": 0, "out_s": 0.5, "fit": "preserve"},
             "audio": {"mode": "mute", "tracks": []}}
            for item in source_ids
        ],
        "cuts": [],
        "layers": [],
        "audio_processing": {
            "normalize_loudness": False, "target_lufs": -16,
            "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False,
        },
    }


def stream(**fields: object) -> dict:
    """Stream de vídeo HEVC do FFprobe com os campos de cor dados."""

    return {"codec_type": "video", "codec_name": "hevc", "profile": "Main 10", "pix_fmt": "yuv420p10le",
            "width": 1920, "height": 1080, "avg_frame_rate": "30/1", "disposition": {"attached_pic": 0}, **fields}


def probe(video: dict) -> media.MediaMetadata:
    """Passa o stream pela validação de payload, como `inspect_source` faz depois do FFprobe."""

    payload = {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "1.0"}, "streams": [video]}
    return media._validate_probe_payload(
        Path("fonte.mp4"), 1, payload, require_audio=False, require_video=True, enforce_source_limits=True
    )


class ColorFieldsTests(unittest.TestCase):
    """A leitura de cor sobre payloads do FFprobe, sem FFmpeg."""

    def test_unmarked_fields_are_none_and_not_hdr(self) -> None:
        """Campos ausentes ou `unknown` viram `None` (sem marcação, tratada como BT.709) e a fonte não é HDR."""

        for fields in ({}, {"color_space": "unknown", "color_transfer": "unknown", "color_primaries": "unspecified"}):
            with self.subTest(fields=fields):
                metadata = probe(stream(**fields))
                self.assertEqual(
                    (metadata.color_space, metadata.color_transfer, metadata.color_primaries, metadata.color_range),
                    (None, None, None, None),
                )
                self.assertEqual((metadata.hdr, metadata.dolby_vision), (False, False))

    def test_full_range_comes_from_color_range_or_the_yuvj_pixel_format(self) -> None:
        for fields in ({"color_range": "pc"}, {"pix_fmt": "yuvj420p", "profile": "Main"}):
            with self.subTest(fields=fields):
                self.assertEqual(probe(stream(**fields)).color_range, "pc")
        self.assertEqual(probe(stream(color_range="tv")).color_range, "tv")

    def test_hdr_rule_covers_transfer_primaries_side_data_and_dolby_vision(self) -> None:
        for name, fields, hdr, dolby in (
            ("PQ", {"color_transfer": "smpte2084"}, True, False),
            ("HLG", {"color_transfer": "arib-std-b67"}, True, False),
            ("BT.2020", {"color_primaries": "bt2020"}, True, False),
            ("mastering no stream", {"side_data_list": [{"side_data_type": "Mastering display metadata"}]}, True, False),
            ("Dolby Vision", {"side_data_list": [{"side_data_type": "DOVI configuration record"}]}, True, True),
            ("BT.709 SDR", {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"}, False, False),
        ):
            with self.subTest(name=name):
                metadata = probe(stream(**fields))
                self.assertEqual((metadata.hdr, metadata.dolby_vision), (hdr, dolby))

    def test_hdr_warnings_lists_only_hdr_sources_in_plan_order(self) -> None:
        """A regra única: itens são os `id` com `hdr`, e sem fonte HDR a lista é vazia."""

        sources = [{"id": "a", "hdr": False}, {"id": "b", "hdr": True}, {"id": "c"}, {"id": "d", "hdr": True}]
        self.assertEqual(hdr_warnings(sources), [{"code": "HDR_NOT_TONEMAPPED", "items": ["b", "d"]}])
        self.assertEqual(hdr_warnings([{"id": "a", "hdr": False}]), [])


class ColorPlanValidateTests(unittest.TestCase):
    """A1 e A8 (`plan validate`) com fontes HEVC reais."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        cls.root = PROJECT_ROOT / f"tmp-color-metadata-{uuid4().hex}"
        (cls.root / "sources").mkdir(parents=True)
        cls.addClassCleanup(remove_tree, cls.root)
        sources = cls.root / "sources"
        make_hevc(sources / "full.mp4", pix_fmt="yuvj420p", flags=("-color_range", "pc", "-colorspace", "bt709"))
        make_hevc(sources / "sdr.mp4", x265="colorprim=bt709:transfer=bt709:colormatrix=bt709")
        make_hevc(sources / "pq.mp4", pix_fmt="yuv420p10le", x265="transfer=smpte2084")
        make_hevc(sources / "hlg.mp4", pix_fmt="yuv420p10le", x265="transfer=arib-std-b67")
        make_hevc(sources / "wide.mp4", pix_fmt="yuv420p10le", x265="colorprim=bt2020")
        make_hevc(sources / "mastering.mp4", pix_fmt="yuv420p10le", x265=MASTER_DISPLAY)
        make_hevc(sources / "plain.mp4", pix_fmt="yuv420p10le")

    def validate(self, *source_ids: str, tonemap: bool | None = False) -> dict:
        """Valida o plano das fontes dadas; `tonemap` é o `profile.hdr_tonemap` (`None` omite o campo, o padrão).

        Os testes do aviso (A8) desligam o tone mapping, o único caso em que a fonte HDR ainda avisa desde a 2.17.0.
        """

        document = plan_for(list(source_ids))
        if tonemap is not None:
            document["profile"]["hdr_tonemap"] = tonemap
        (self.root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        return validate_plan(self.root)

    def test_hdr_sources_are_tonemapped_by_default_and_do_not_warn(self) -> None:
        """2.17.0: sem `profile.hdr_tonemap` a fonte HDR é marcada com `tonemap` e o envelope não avisa."""

        result = self.validate("pq", "hlg", "sdr", tonemap=None)
        self.assertNotIn("warnings", result)
        self.assertEqual({record["id"]: record.get("tonemap") for record in result["sources"]},
                         {"pq": True, "hlg": True, "sdr": None})

    def test_a1_full_range_hevc_main_is_accepted_with_its_color_in_the_record(self) -> None:
        """A1: HEVC Main `yuvj420p` bt709/pc é aceito; o registro traz pc, bt709 e sem HDR, e o envelope sem aviso."""

        result = self.validate("full")
        record = result["sources"][0]
        self.assertEqual(record["video_codec"], "hevc")
        self.assertEqual((record["color_range"], record["color_space"]), ("pc", "bt709"))
        self.assertEqual((record["hdr"], record["dolby_vision"]), (False, False))
        self.assertNotIn("warnings", result)

    def test_a8_hdr_sources_carry_the_warning_with_their_source_id(self) -> None:
        """A8 (plan validate): PQ, HLG e BT.2020 trazem `HDR_NOT_TONEMAPPED` com o id; a fonte BT.709 não."""

        result = self.validate("pq", "hlg", "wide", "sdr")
        self.assertEqual(result["warnings"], [{"code": "HDR_NOT_TONEMAPPED", "items": ["pq", "hlg", "wide"]}])
        flags = {record["id"]: record["hdr"] for record in result["sources"]}
        self.assertEqual(flags, {"pq": True, "hlg": True, "wide": True, "sdr": False})
        self.assertEqual(self.validate("sdr")["sources"][0]["color_transfer"], "bt709")
        self.assertNotIn("warnings", self.validate("sdr"))

    def test_a8_mastering_side_data_of_an_unmarked_hevc_is_read_from_the_first_frame(self) -> None:
        """Sem marcação de cor, o `master-display` do primeiro quadro faz a fonte HDR; sem o side data, não faz."""

        result = self.validate("mastering", "plain")
        flags = {record["id"]: record["hdr"] for record in result["sources"]}
        self.assertEqual(flags, {"mastering": True, "plain": False})
        self.assertEqual(result["warnings"], [{"code": "HDR_NOT_TONEMAPPED", "items": ["mastering"]}])

    def test_a8_preview_and_full_carry_the_hdr_warning_and_stay_silent_without_hdr(self) -> None:
        """A8 (render): `render preview` e `render full` têm sucesso e trazem o aviso com o `source_id` HDR; BT.709 não traz."""

        self.validate("pq", "hlg", "wide", "sdr")
        expected = [{"code": "HDR_NOT_TONEMAPPED", "items": ["pq", "hlg", "wide"]}]
        self.assertEqual(render_preview(self.root)["warnings"], expected)
        approve_workdir(self.root)
        self.assertEqual(render_full(self.root)["warnings"], expected)
        self.validate("sdr")
        approve_workdir(self.root)
        self.assertNotIn("warnings", render_preview(self.root))
        self.assertNotIn("warnings", render_full(self.root))

    def test_cli_envelope_has_warnings_only_with_an_hdr_source(self) -> None:
        """O envelope de `plan validate` na CLI carrega `data.warnings` com a fonte HDR e não o traz sem ela."""

        def run() -> dict:
            result = subprocess.run(
                [sys.executable, "-B", "-m", "editor", "plan", "validate", "--workdir", str(self.root), "--json"],
                cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            return json.loads(result.stdout)["data"]

        self.validate("pq")
        self.assertEqual(run()["warnings"], [{"code": "HDR_NOT_TONEMAPPED", "items": ["pq"]}])
        self.validate("sdr")
        self.assertNotIn("warnings", run())


if __name__ == "__main__":
    unittest.main()
