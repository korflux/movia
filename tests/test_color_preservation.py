"""Phase 21, passo 1: caracterização do render de planos SEM cor, gravada antes de qualquer mudança de cor.

Prova de preservação (item 20 do CLAUDE do humano, critério A12): a cor da phase 21 (faixa cheia, `input_lut`,
`look` e a marcação BT.709/tv) só pode agir quando o plano a ativa. Um plano sem LUT, sem look e sem fonte em faixa
cheia tem de produzir, byte a byte, o mesmo `plan_sha256`, o mesmo grafo (`filter_complex`) e o mesmo comando do FFmpeg
da 2.13.0, na revisão ao vivo (`full` e fração, vídeo e stream), na preview e na full.

Os `GOLDEN_*` abaixo foram gerados no HEAD da 2.13.0, antes de qualquer outra edição da phase, por
`characterize_plan` sobre dois planos representativos:

- `workflow`: o fixture versionado (`tests/fixtures/workflow`), com texto, camada, áudio `keep`/`replace`/`mix`,
  música em laço, normalização e limiter;
- `ramos`: plano gerado aqui por `ffmpeg -f lavfi` com os cinco ramos de `fit` (`preserve`, `crop`, `contain`,
  `reframe`, `motion`), camada de vídeo, camada de texto e áudio. O digest depende do FFmpeg local só pelos metadados
  das fontes geradas (a mesma premissa dos `GOLDEN_*` de `tests/test_aspect_ratio.py`).

Cada digest é o SHA-256 do texto do grafo e, à parte, o da lista de argumentos do comando com os caminhos
normalizados (`src/<id>`, `filter.txt`, `staging.mp4`), para que a falha diga se mudou o filtro ou o comando.

Este teste é de caracterização: não pode ser afrouxado nem regenerado para "passar" depois de uma mudança. Se o
grafo de um plano sem cor mudar, o defeito é da mudança, não do valor esperado.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from uuid import uuid4

from editor.plan.validation import load_validated_plan
from editor.render.ffmpeg_graph import build_ffmpeg_graph
from editor.render.live import (
    live_arguments,
    prepare_live,
    prepare_review_video,
    review_video_output_arguments,
    stream_output_arguments,
)
from editor.render.preview import (
    FULL_AUDIO_BITRATE,
    PREVIEW_AUDIO_BITRATE,
    _build_ffmpeg_arguments,
    _preview_dimensions,
)
from tests.support import (
    remove_tree, require_fixtures, require_tools, with_average_width_wrap, with_rounded_layer_placement, without_layer_pad,
    without_frame_grid, without_position_retiming,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"

GAIN_DB = -2.5
"""Ganho estático de normalização fixo: o plano real o mede em malha fechada, aqui só importa que ele entre no grafo."""

# Digests registrados no HEAD da 2.13.0 (nome do plano -> artefato -> (grafo, comando)); `plan_sha256` à parte.
GOLDEN_PLAN_SHA256: dict[str, str] = {
    "workflow": (
        "2e2c5ac861f835c8f7921dca0c5c0a921d8183211fd0f5fccd46823fe073c3fc"
    ),
    "ramos": (
        "26e34227fa9b8a9458369f93e24392c62cab8813f5098f4aa75befa26988e3cc"
    ),
}
GOLDEN_DIGESTS: dict[str, dict[str, tuple[str, str]]] = {
    "workflow": {
        "preview-janelas": (
            "b6acb9199d4b0b13ed942cebec09a0374e54a55166c2dc3114a95b4a33e0375d",
            "7450c0bbcce00ef969303ecdaa71aa81d53010304414f1cdc1e553b4bcf3a9c0",
        ),
        "preview-plano": (
            "b6acb9199d4b0b13ed942cebec09a0374e54a55166c2dc3114a95b4a33e0375d",
            "7450c0bbcce00ef969303ecdaa71aa81d53010304414f1cdc1e553b4bcf3a9c0",
        ),
        "full-janelas": (
            "b6acb9199d4b0b13ed942cebec09a0374e54a55166c2dc3114a95b4a33e0375d",
            "4afdbfef48b795e1bb34546bf468982cfd3b918eefdd0ca3eeefc9292358bf61",
        ),
        "full-plano": (
            "b6acb9199d4b0b13ed942cebec09a0374e54a55166c2dc3114a95b4a33e0375d",
            "4afdbfef48b795e1bb34546bf468982cfd3b918eefdd0ca3eeefc9292358bf61",
        ),
        "full-gpu": (
            "b6acb9199d4b0b13ed942cebec09a0374e54a55166c2dc3114a95b4a33e0375d",
            "3b2b87fce6ef02130c8f0648ab452d06625ed81b9061da5195bb4d4e63c19a09",
        ),
        "revisao-full-0": (
            "9eb99b68511679e6d02bfdc0d6b7a180dd49150016c26b97118fc25c8baec2cf",
            "8a4840cd933817b4f219fff5e0e9d6be3abe7b32b98e4700ae40c6daa8a4b1b8",
        ),
        "revisao-full-10": (
            "5caa1c3ef0e8ba6db1a32c7610f5e6ae62228b2863f750c3a4f5606258fe99ba",
            "b2fc8d755e0005e6ccca09cf87c76e2d20f0bc9b0aba65ca4dff2d0aefe3f883",
        ),
        "revisao-1/2-10": (
            "da61a0de1b0addcb904c7d61f0cde35ce313457e218094f43e0ab99eca01a8b6",
            "b2fc8d755e0005e6ccca09cf87c76e2d20f0bc9b0aba65ca4dff2d0aefe3f883",
        ),
        "stream-full": (
            "eb40742e545b6f6a83ae1ff2def4de5ffeb2d3964c9a444457419bc9eb189aea",
            "022d63d514085ccb5071e9fc0d9582ee8d6146a53267d8fb37e11e1247efa868",
        ),
    },
    "ramos": {
        "preview-janelas": (
            "2e9c2d28ae5071ea607df2884a8bc803d4dc5ff6e36b394d62202bee93e05b96",
            "888b4144c10c140e3af516181aa865f6ce540a7b9eb9cb12c893ff04276c0980",
        ),
        "preview-plano": (
            "2e9c2d28ae5071ea607df2884a8bc803d4dc5ff6e36b394d62202bee93e05b96",
            "888b4144c10c140e3af516181aa865f6ce540a7b9eb9cb12c893ff04276c0980",
        ),
        "full-janelas": (
            "2e9c2d28ae5071ea607df2884a8bc803d4dc5ff6e36b394d62202bee93e05b96",
            "97cc6c45e37b4d0972066959e1945c138b698ac2e8433a0f9c4ab0916340dc78",
        ),
        "full-plano": (
            "2e9c2d28ae5071ea607df2884a8bc803d4dc5ff6e36b394d62202bee93e05b96",
            "97cc6c45e37b4d0972066959e1945c138b698ac2e8433a0f9c4ab0916340dc78",
        ),
        "full-gpu": (
            "2e9c2d28ae5071ea607df2884a8bc803d4dc5ff6e36b394d62202bee93e05b96",
            "94fcc32740c809858fb2c13cd3faf1be5db329fa68a5cede7b664c0be44d0d97",
        ),
        "revisao-full-0": (
            "b9ffccd97f11866419cb4c90232eeadfeb8a4e8e2dcfdd62c727b3427a8798f9",
            "5cc14ccd4ce2e4c697b1289d8d19bc45fd55a78957f8ebe3542884941a18515c",
        ),
        "revisao-full-10": (
            "90caa43e9247a243db02a51bb433307b092608e1b67c7dc4cffcdf9a195ebb43",
            "84c222a6f9c074e3635750b13aede63824dc3257c9c425350d439187e3d282bd",
        ),
        "revisao-1/2-10": (
            "0cfbb24e797dd947df00fc6f9a1cb1ebd157237d253381e537a9f30173de9ba3",
            "84c222a6f9c074e3635750b13aede63824dc3257c9c425350d439187e3d282bd",
        ),
        "stream-full": (
            "c45576a3cd3c507cbaed9f2dd3420ba8a8275cb8d0de3499a3c85584fcda7bac",
            "a27de13f82d7877ca1a5de0249dfe9b2deb056fb42456c8f51f07ff45ec1c3d5",
        ),
    },
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalized_records(validation: dict) -> list[dict]:
    """Registros das fontes com o caminho trocado por `src/<id>`: o comando não depende de onde o teste roda."""

    return [{**record, "path": f"src/{record['id']}"} for record in validation["sources"]]


def _command_digest(arguments: list[str], validation: dict | None = None) -> str:
    """Digest da lista de argumentos; com `validation`, o caminho de cada fonte vira `src/<id>` antes."""

    if validation is not None:
        names = {str(record["path"]): f"src/{record['id']}" for record in validation["sources"]}
        arguments = [names.get(item, item) for item in arguments]
    return _sha(json.dumps(arguments, ensure_ascii=False))


def _artifact_digests(graph, records: list[dict], duration: float, rate: float | None,
                      audio_bitrate: str, accel: str) -> tuple[str, str]:
    """Digest do grafo e do comando que a preview e a full montam (`_build_ffmpeg_arguments`).

    O grafo entra sem o timestamp refeito no posicionamento do áudio da 2.16.1 (`without_position_retiming`) e sem a
    borda transparente da camada da 2.17.0 (`without_layer_pad`) e com a quebra de "Paraty" de antes da 2.17.0
    (`with_average_width_wrap`) e, na preview e na full, sem a grade de quadros do plano da 2.25.0 (`without_frame_grid`;
    os grafos da revisão já tinham a dela), as únicas mudanças de texto desde o golden; as provas de cada uma estão em
    `tests/test_audio_tracks_render.py`, `tests/test_layer_position.py`, `tests/test_preview_render.py` e
    `tests/test_full_grid.py`.
    """

    command = _build_ffmpeg_arguments(
        graph, records, Path("staging.mp4"), filter_script=Path("filter.txt"), duration_seconds=duration,
        frame_rate=rate, accel=accel, audio_bitrate=audio_bitrate,
    )
    return _sha(with_average_width_wrap(without_layer_pad(without_position_retiming(without_frame_grid(graph.filter_complex))))), _command_digest(command)


def characterize_plan(workdir: Path) -> tuple[str, dict[str, tuple[str, str]]]:
    """`plan_sha256` e os digests (grafo, comando) da preview, da full e da revisão do plano do trabalho."""

    document, validation = load_validated_plan(workdir)
    records = _normalized_records(validation)
    duration = float(validation["timeline"]["duration_seconds"])
    first_id = str(document["segments"][0]["video"]["source_id"])
    rate = next(item for item in validation["sources"] if item["id"] == first_id).get("video_frame_rate")
    rate = float(rate) if rate is not None else None
    preview_canvas = _preview_dimensions(document, validation)
    full_canvas = (int(validation["profile"]["full_width"]), int(validation["profile"]["full_height"]))
    gain = GAIN_DB if document["audio_processing"]["normalize_loudness"] else None

    digests: dict[str, tuple[str, str]] = {}
    for name, (width, height), bitrate in (
        ("preview", preview_canvas, PREVIEW_AUDIO_BITRATE), ("full", full_canvas, FULL_AUDIO_BITRATE),
    ):
        for windows in (True, False):
            graph = build_ffmpeg_graph(
                document, validation, canvas_width=width, canvas_height=height, windows=windows,
                audio_gain_db=gain,
            )
            digests[f"{name}-{'janelas' if windows else 'plano'}"] = _artifact_digests(
                graph, records, duration, rate, bitrate, "cpu"
            )
    graph = build_ffmpeg_graph(
        document, validation, canvas_width=full_canvas[0], canvas_height=full_canvas[1], windows=True,
        audio_gain_db=gain,
    )
    digests["full-gpu"] = _artifact_digests(graph, records, duration, rate, FULL_AUDIO_BITRATE, "gpu")

    # Revisão ao vivo: vídeo por janela de quadros (`full` e fração) e stream do player (`full`).
    for resolution, first_frame in (("full", 0), ("full", 10), ("1/2", 10)):
        live = prepare_review_video(workdir, document, validation, first_frame, 8, resolution)
        arguments = live_arguments(live, Path("filter.txt"), review_video_output_arguments(live))
        digests[f"revisao-{resolution}-{first_frame}"] = (
            _sha(with_average_width_wrap(without_layer_pad(without_position_retiming(live.graph.filter_complex)))), _command_digest(arguments, validation)
        )
    live = prepare_live(workdir, document, validation, 0.3, "full", audio_gain_db=gain)
    arguments = live_arguments(live, Path("filter.txt"), stream_output_arguments(live))
    digests["stream-full"] = (_sha(with_rounded_layer_placement(with_average_width_wrap(without_layer_pad(without_position_retiming(without_frame_grid(live.graph.filter_complex)))))), _command_digest(arguments, validation))
    return str(validation["plan_sha256"]), digests


def _lavfi(path: Path, size: str, *, audio: bool, seconds: int = 2) -> None:
    """Fonte H.264 sintética (AAC opcional): quadro vermelho com terço central verde, para o recorte ser legível."""

    width, height = size.split("x")
    arguments = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
        f"color=c=0xFF0000:s={size}:r=25:d={seconds},drawbox=x=iw/3:y=0:w=iw/3:h=ih:color=0x00FF00:t=fill,format=yuv420p",
    ]
    if audio:
        arguments += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac", "-shortest"]
    else:
        arguments += ["-an"]
    arguments += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(arguments, check=True)


def _branches_plan() -> dict:
    """Plano 16:9 com os cinco ramos de `fit`, camada de vídeo, texto e áudio normalizado."""

    def keep(source_id: str, out_s: float) -> dict:
        return {"mode": "keep", "tracks": [{"source_id": source_id, "in_s": 0, "out_s": out_s, "gain_db": 0}]}

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "wide", "kind": "video", "path": "sources/wide.mp4"},
            {"id": "tall", "kind": "video", "path": "sources/tall.mp4"},
        ],
        "segments": [
            {"video": {"source_id": "wide", "in_s": 0, "out_s": 0.4, "fit": "preserve"}, "audio": keep("wide", 0.4)},
            {"video": {"source_id": "tall", "in_s": 0, "out_s": 0.4, "fit": "crop"}, "audio": keep("tall", 0.4)},
            {"video": {"source_id": "tall", "in_s": 0.4, "out_s": 0.8, "fit": "contain"}, "audio": keep("tall", 0.4)},
            {
                "video": {"source_id": "wide", "in_s": 0.4, "out_s": 0.8, "fit": "crop",
                          "reframe": {"keyframes": [{"t_s": 0, "x": 0.3, "y": 0.5}]}},
                "audio": {"mode": "mute", "tracks": []},
            },
            {
                "video": {"source_id": "wide", "in_s": 0.8, "out_s": 1.2, "fit": "crop",
                          "motion": {"from": {"x": 0.5, "y": 0.5, "zoom": 1.0}, "to": {"x": 0.4, "y": 0.5, "zoom": 1.5}}},
                "audio": {"mode": "mute", "tracks": []},
            },
        ],
        "cuts": [],
        "layers": [
            {"type": "video", "start_s": 0.2, "end_s": 1.0, "x": 0.6, "y": 0.6, "width": 0.3, "height": 0.3,
             "source_id": "tall", "in_s": 0.2, "out_s": 1.0, "fit": "contain"},
            {"type": "text", "start_s": 0.3, "end_s": 1.2, "x": 0.1, "y": 0.1, "width": 0.4, "height": 0.1,
             "text": "Cor", "font": "Arial", "size_px": 40, "color": "#FFFFFF", "align": "left", "wrap": True},
        ],
        "audio_processing": {
            "normalize_loudness": True, "target_lufs": -16,
            "limiter": {"enabled": True, "ceiling_dbfs": -1}, "ducking": False,
        },
    }


class ColorPreservationTests(unittest.TestCase):
    """Planos sem cor ativa mantêm `plan_sha256`, grafo e comando da 2.13.0 (critério A12, parte do grafo)."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_DIR / "plan.json", WORKFLOW_DIR / "sources")
        cls.root = PROJECT_ROOT / f"tmp-color-preservation-{uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(remove_tree, cls.root)
        cls.workflow = cls.root / "workflow"
        cls.workflow.mkdir()
        shutil.copy2(WORKFLOW_DIR / "plan.json", cls.workflow / "plan.json")
        shutil.copytree(WORKFLOW_DIR / "sources", cls.workflow / "sources")
        cls.ramos = cls.root / "ramos"
        (cls.ramos / "sources").mkdir(parents=True)
        _lavfi(cls.ramos / "sources" / "wide.mp4", "640x360", audio=True)
        _lavfi(cls.ramos / "sources" / "tall.mp4", "360x640", audio=True)
        (cls.ramos / "plan.json").write_text(json.dumps(_branches_plan()), encoding="utf-8")

    def check(self, name: str, workdir: Path) -> None:
        plan_sha, digests = characterize_plan(workdir)
        self.assertEqual(plan_sha, GOLDEN_PLAN_SHA256[name], "plan_sha256 mudou")
        self.assertEqual(sorted(digests), sorted(GOLDEN_DIGESTS[name]))
        for artifact, (graph_sha, command_sha) in digests.items():
            with self.subTest(plan=name, artifact=artifact):
                expected_graph, expected_command = GOLDEN_DIGESTS[name][artifact]
                self.assertEqual(graph_sha, expected_graph, "o grafo de um plano sem cor mudou")
                self.assertEqual(command_sha, expected_command, "o comando de um plano sem cor mudou")

    def test_workflow_plan_is_byte_identical_to_2_13_0(self) -> None:
        """A12: o fixture `workflow` (texto, camada, áudio) mantém hash, grafo e comando de revisão, preview e full."""

        self.check("workflow", self.workflow)

    def test_branches_plan_is_byte_identical_to_2_13_0(self) -> None:
        """A12: reframe, motion, crop, contain e camada de vídeo mantêm hash, grafo e comando."""

        self.check("ramos", self.ramos)


if __name__ == "__main__":
    unittest.main()
