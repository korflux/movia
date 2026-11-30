"""Testes da full autorizada, da revalidação de hashes e da publicação atômica."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from collections.abc import Callable, Iterator
from unittest.mock import patch
from uuid import uuid4

from editor import process
from editor.analysis.audio import _parse_ebur128_report
from editor.contracts import CliError
from editor.media import MAX_SOURCE_SIZE_BYTES, inspect_source
from editor.render.full import render_full
from editor.render.preview import _validate_rendered_preview
from tests.support import remove_tree, require_fixtures, require_tools
from tests.test_approval import remove_layers, write_legacy_approval


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"
WORKFLOW_PLAN = WORKFLOW_DIR / "plan.json"
WORKFLOW_SOURCES = WORKFLOW_DIR / "sources"
IMAGE_FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "phase-1" / "images"


def run_module(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Executa o ponto de entrada real para provar o contrato público da full."""

    return subprocess.run(
        [sys.executable, "-m", "editor", *arguments],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


@contextmanager
def workspace_tempdir() -> Iterator[Path]:
    """Cria um trabalho isolado para que a prova não altere fixtures versionados."""

    temporary_path = PROJECT_ROOT / f"tmp-full-render-{uuid4().hex}"
    temporary_path.mkdir()
    try:
        yield temporary_path
    finally:
        remove_tree(temporary_path)


def plan_normalizes(workdir: Path) -> bool:
    """O plano da raiz (ou algum de `plans/<nome>/`) liga `audio_processing.normalize_loudness`."""

    candidates = [workdir / "plan.json", *sorted((workdir / "plans").glob("*/plan.json"))]
    for candidate in candidates:
        if candidate.is_file():
            processing = json.loads(candidate.read_text(encoding="utf-8")).get("audio_processing") or {}
            if processing.get("normalize_loudness") is True:
                return True
    return False


def temporary_leftovers(workdir: Path) -> list[str]:
    """Nomes que sobram em `.tmp` depois de um render; `.tmp` vazio é o esperado.

    Só em plano com normalização o cache da revisão sobrevive de propósito (o ganho `.gain`, phase 15), e mesmo assim só se
    ele contém exatamente o que é nosso (marcador `.owner`, manifesto e `.gain`): qualquer `.part`, temporário de manifesto ou
    outro derivado vira sobra. Em plano sem normalização nada vai ao cache, então `.review-cache` também é sobra.
    """

    tmp = workdir / ".tmp"
    names = []
    for item in tmp.iterdir():
        if item.name == ".review-cache" and plan_normalizes(workdir):
            names.extend(f".review-cache/{inner.name}" for inner in item.iterdir()
                         if inner.name not in {".owner", ".manifest.json"} and not inner.name.endswith(".gain"))
        else:
            names.append(item.name)
    return sorted(names)


def copy_workflow(workdir: Path) -> None:
    """Copia plano e fontes locais para reproduzir o cenário aprovado do MVP."""

    shutil.copy2(WORKFLOW_PLAN, workdir / "plan.json")
    shutil.copytree(WORKFLOW_SOURCES, workdir / "sources")


def configure_layered_workflow(workdir: Path) -> None:
    """Adiciona imagem e vídeo em camada para testar a integridade da composição v2."""

    shutil.copy2(IMAGE_FIXTURES / "alpha.png", workdir / "sources" / "layer-image.png")
    shutil.copy2(WORKFLOW_SOURCES / "broll.mp4", workdir / "sources" / "layer-video.mp4")
    document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    document["sources"].extend(
        [
            {"id": "layer-image", "kind": "image", "path": "sources/layer-image.png"},
            {"id": "layer-video", "kind": "video", "path": "sources/layer-video.mp4"},
        ]
    )
    document["layers"].extend(
        [
            {
                "type": "image",
                "start_s": 0.25,
                "end_s": 1.0,
                "x": 0.1,
                "y": 0.1,
                "width": 0.25,
                "height": 0.25,
                "source_id": "layer-image",
                "fit": "contain",
            },
            {
                "type": "video",
                "start_s": 1.0,
                "end_s": 1.75,
                "x": 0.5,
                "y": 0.25,
                "width": 0.4,
                "height": 0.5,
                "source_id": "layer-video",
                "in_s": 0.25,
                "out_s": 1.0,
                "fit": "crop",
            },
        ]
    )
    (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")


def configure_cut_workflow(workdir: Path) -> None:
    """Declara um corte J com cobertura suficiente para testar seu hash aprovado."""

    document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    document["cuts"] = [{"after_segment": 1, "type": "j", "duration_s": 0.1}]
    document["segments"][1]["audio"]["tracks"][0]["in_s"] = 0.55
    (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")


def render_preview(workdir: Path) -> None:
    """Gera a preview, exportação opcional que não participa da aprovação nem da full."""

    preview = run_module(
        "render",
        "preview",
        "--workdir",
        str(workdir.resolve()),
        "--json",
    )
    if preview.returncode != 0:
        raise AssertionError(f"preview não publicada: {preview.stderr}\n{preview.stdout}")


def approve_workflow(workdir: Path) -> None:
    """Publica a aprovação v2 antes de uma prova de renderização final, sem preview no trabalho."""

    approval = run_module(
        "approve",
        "--workdir",
        str(workdir.resolve()),
        "--json",
    )
    if approval.returncode != 0:
        raise AssertionError(f"aprovação não publicada: {approval.stderr}\n{approval.stdout}")


class FullRenderTests(unittest.TestCase):
    """Garante que somente o estado aprovado pode produzir uma full completa."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe locais para os cenários reais de renderização final."""

        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_PLAN, WORKFLOW_SOURCES)

    def test_a30_without_normalization_the_full_envelope_has_no_measured_loudness(self) -> None:
        """A30: plano sem `normalize_loudness`: `data.audio` é só `present` e `codec`, sem LUFS medida nem aviso."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            plan = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            plan["audio_processing"]["normalize_loudness"] = False
            (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            approve_workflow(workdir)

            result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(payload["data"]["audio"], {"codec": "aac", "present": True})
            self.assertFalse((workdir / ".tmp" / ".review-cache").exists(), "sem normalização nada é medido nem gravado")

    def assert_audio_envelope_with_loudness(self, audio: dict[str, object]) -> None:
        """`data.audio` do plano `workflow` (normalização ligada): `present` e `codec` de sempre mais `loudness` (D4).

        O campo `loudness` só existe com `normalize_loudness`; o plano do fixture o liga (alvo -16 LUFS, limiter -1 dBFS),
        então a full informa a sonoridade medida, e o conteúdo exato é provado em `tests/test_loudness.py`.
        """

        self.assertEqual(set(audio), {"present", "codec", "loudness"})
        self.assertEqual((audio["present"], audio["codec"]), (True, "aac"))
        self.assertEqual(audio["loudness"]["target_lufs"], -16.0)
        self.assertTrue(audio["loudness"]["within_tolerance"])

    def test_real_cli_publishes_full_from_current_approval(self) -> None:
        """Confirma timeline, perfil final, hashes vigentes e preservação dos insumos."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            approve_workflow(workdir)
            self.assertFalse((workdir / "preview.mp4").exists())
            plan_before = (workdir / "plan.json").read_bytes()
            approval_before = (workdir / "approval.json").read_bytes()
            sources_before = {
                path.name: path.read_bytes() for path in (workdir / "sources").iterdir()
            }

            result = run_module(
                "render",
                "full",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["command"], "render full")
            self.assertEqual(payload["data"]["timeline_duration_seconds"], 2.0)
            self.assertEqual(
                set(payload["data"]["approval"]), {"approved_at", "plan_sha256"}
            )
            self.assertEqual(payload["data"]["approval"]["plan_sha256"], payload["data"]["plan_sha256"])
            self.assertEqual(payload["data"]["video"]["max_dimension"], 320)
            self.assertEqual(payload["data"]["profile"]["max_full_width"], 1920)
            self.assertEqual(payload["data"]["profile"]["effective_full_width"], 320)
            self.assertEqual(payload["data"]["cut_count"], 0)
            self.assertEqual(payload["data"]["layer_count"], 1)
            self.assert_audio_envelope_with_loudness(payload["data"]["audio"])

            full_path = Path(payload["data"]["artifact_path"])
            self.assertEqual(full_path, workdir / "full.mp4")
            self.assertTrue(full_path.is_file())
            metadata = inspect_source(full_path, require_audio=True, require_video=True)
            self.assertEqual((metadata.video_width, metadata.video_height), (320, 180))
            self.assertEqual(metadata.video_codec, "h264")
            self.assertEqual(metadata.audio_codec, "aac")
            self.assertAlmostEqual(metadata.duration_seconds, 2.0, places=1)
            self.assertEqual((workdir / "plan.json").read_bytes(), plan_before)
            self.assertEqual((workdir / "approval.json").read_bytes(), approval_before)
            self.assertEqual(
                {path.name: path.read_bytes() for path in (workdir / "sources").iterdir()},
                sources_before,
            )
            self.assertEqual(temporary_leftovers(workdir), [])
            # A full sai sem que a preview exista em nenhum momento do trabalho.
            self.assertFalse((workdir / "preview.mp4").exists())

    def test_a9_approval_recorded_before_the_audio_correction_still_authorizes_the_full(self) -> None:
        """A9: o `approval.json` v2 gravado antes da correção do limiter segue valendo, com o mesmo hash.

        A correção de áudio da phase 10 muda o áudio da full, mas não o plano canônico nem as fontes, que são o que a
        aprovação vincula. Critério de preservação: passa antes e depois da correção. O plano não tem texto: com texto a
        aprovação vincula também a fonte tipográfica e o registro v2 deixa de bastar (phase 21).
        """

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            remove_layers(workdir)
            recorded = write_legacy_approval(workdir)
            self.assertEqual(recorded["schema_version"], 2)

            result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["data"]["plan_sha256"], recorded["plan_sha256"])
            self.assertEqual(payload["data"]["approval"]["plan_sha256"], recorded["plan_sha256"])
            self.assertEqual(json.loads((workdir / "approval.json").read_text(encoding="utf-8")), recorded)
            self.assertTrue((workdir / "full.mp4").is_file())

    def test_explicit_max_full_width_limits_only_full_without_upscaling(self) -> None:
        """Renderiza teto explícito e confirma que preview e fonte menor não são ampliadas."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document["profile"]["max_full_width"] = 160
            (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            approve_workflow(workdir)
            render_preview(workdir)

            preview_metadata = inspect_source(
                workdir / "preview.mp4", require_audio=True, require_video=True
            )
            result = run_module(
                "render", "full", "--workdir", str(workdir.resolve()), "--json"
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                (preview_metadata.video_width, preview_metadata.video_height),
                (320, 180),
            )
            self.assertEqual(payload["data"]["profile"]["max_full_width"], 160)
            self.assertEqual(payload["data"]["profile"]["effective_full_width"], 160)
            self.assertEqual(
                (payload["data"]["video"]["width"], payload["data"]["video"]["height"]),
                (160, 90),
            )

            document["profile"]["max_full_width"] = 1_920
            (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            stale = run_module(
                "render", "full", "--workdir", str(workdir.resolve()), "--json"
            )
            self.assertEqual(json.loads(stale.stdout)["error"]["code"], "APPROVAL_STALE")

    def test_real_cli_publishes_full_with_v2_media_layers(self) -> None:
        """Confirma que a full consome a composição v2 completa e seus contadores."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            configure_layered_workflow(workdir)
            approve_workflow(workdir)

            result = run_module(
                "render",
                "full",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["data"]["cut_count"], 0)
            self.assertEqual(payload["data"]["layer_count"], 3)
            self.assertEqual(payload["data"]["video"]["max_dimension"], 320)
            self.assert_audio_envelope_with_loudness(payload["data"]["audio"])
            full_path = Path(payload["data"]["artifact_path"])
            self.assertEqual(full_path, workdir / "full.mp4")
            self.assertTrue(full_path.is_file())
            metadata = inspect_source(full_path, require_audio=True, require_video=True)
            self.assertEqual((metadata.video_width, metadata.video_height), (320, 180))
            self.assertAlmostEqual(metadata.duration_seconds, 2.0, places=1)
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_layer_source_mutations_make_approval_stale(self) -> None:
        """Confirma que mutar a imagem ou o vídeo usado em camada bloqueia a full."""

        mutations: dict[str, str] = {
            "image": "layer-image.png",
            "video": "layer-video.mp4",
        }
        for kind, filename in mutations.items():
            with self.subTest(source=kind):
                with workspace_tempdir() as workdir:
                    copy_workflow(workdir)
                    configure_layered_workflow(workdir)
                    approve_workflow(workdir)
                    approval_before = (workdir / "approval.json").read_bytes()
                    full_path = workdir / "full.mp4"
                    previous_full = b"previous-full"
                    full_path.write_bytes(previous_full)
                    source_path = workdir / "sources" / filename
                    source_path.write_bytes(source_path.read_bytes() + b"stale")

                    result = run_module(
                        "render",
                        "full",
                        "--workdir",
                        str(workdir.resolve()),
                        "--json",
                    )
                    payload = json.loads(result.stdout)

                    self.assertEqual(result.returncode, 5)
                    self.assertEqual(payload["error"]["code"], "APPROVAL_STALE")
                    self.assertEqual(full_path.read_bytes(), previous_full)
                    self.assertEqual((workdir / "approval.json").read_bytes(), approval_before)
                    self.assertEqual(temporary_leftovers(workdir), [])

    def test_layer_plan_mutation_makes_approval_stale(self) -> None:
        """Confirma que mudar a geometria declarada da camada invalida a aprovação."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            configure_layered_workflow(workdir)
            approve_workflow(workdir)
            approval_before = (workdir / "approval.json").read_bytes()
            full_path = workdir / "full.mp4"
            previous_full = b"previous-full"
            full_path.write_bytes(previous_full)

            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document["layers"][1]["x"] = 0.51
            (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")

            result = run_module(
                "render",
                "full",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 5)
            self.assertEqual(payload["error"]["code"], "APPROVAL_STALE")
            self.assertEqual(full_path.read_bytes(), previous_full)
            self.assertEqual((workdir / "approval.json").read_bytes(), approval_before)
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_cut_plan_mutation_makes_approval_stale(self) -> None:
        """Confirma que mudar a duração de um corte J invalida a aprovação vigente."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            configure_cut_workflow(workdir)
            approve_workflow(workdir)
            approval_before = (workdir / "approval.json").read_bytes()
            full_path = workdir / "full.mp4"
            previous_full = b"previous-full"
            full_path.write_bytes(previous_full)

            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document["cuts"][0]["duration_s"] = 0.2
            (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")

            result = run_module(
                "render",
                "full",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 5)
            self.assertEqual(payload["error"]["code"], "APPROVAL_STALE")
            self.assertEqual(full_path.read_bytes(), previous_full)
            self.assertEqual((workdir / "approval.json").read_bytes(), approval_before)
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_missing_approval_blocks_full_without_output(self) -> None:
        """Confirma que a existência do plano e da preview não substitui aprovação explícita."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            preview = run_module(
                "render",
                "preview",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            self.assertEqual(preview.returncode, 0, preview.stderr)

            result = run_module(
                "render",
                "full",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 5)
            self.assertEqual(result.stderr, "")
            self.assertEqual(payload["error"]["code"], "APPROVAL_REQUIRED")
            self.assertFalse((workdir / "full.mp4").exists())

    def test_source_cannot_alias_full_destination(self) -> None:
        """Confirma que a full vigente nunca pode ser usada como entrada do próprio render."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            approve_workflow(workdir)
            published = run_module(
                "render",
                "full",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            self.assertEqual(published.returncode, 0, published.stderr)
            full_path = workdir / "full.mp4"
            previous_hash = hashlib.sha256(full_path.read_bytes()).hexdigest()

            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document["sources"][0]["path"] = "full.mp4"
            (workdir / "plan.json").write_text(
                json.dumps(document),
                encoding="utf-8",
            )

            with self.assertRaises(CliError) as raised:
                render_full(workdir)

            self.assertEqual(raised.exception.code, "OUTPUT_INVALID")
            self.assertEqual(
                hashlib.sha256(full_path.read_bytes()).hexdigest(),
                previous_hash,
            )
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_separate_plan_and_source_mutations_make_approval_stale(self) -> None:
        """Confirma que mutar o plano ou uma fonte bloqueia a full e preserva a saída vigente."""

        mutations: dict[str, Callable[[Path], None]] = {
            "plan": self._mutate_plan,
            "source": self._mutate_source,
        }
        for name, mutation in mutations.items():
            with self.subTest(artifact=name):
                with workspace_tempdir() as workdir:
                    copy_workflow(workdir)
                    approve_workflow(workdir)
                    approval_before = (workdir / "approval.json").read_bytes()
                    previous_full = b"previous-full"
                    (workdir / "full.mp4").write_bytes(previous_full)
                    mutation(workdir)

                    result = run_module(
                        "render",
                        "full",
                        "--workdir",
                        str(workdir.resolve()),
                        "--json",
                    )
                    payload = json.loads(result.stdout)

                    self.assertEqual(result.returncode, 5)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(payload["error"]["code"], "APPROVAL_STALE")
                    self.assertEqual((workdir / "full.mp4").read_bytes(), previous_full)
                    self.assertEqual((workdir / "approval.json").read_bytes(), approval_before)
                    self.assertEqual(temporary_leftovers(workdir), [])

    def test_preview_never_gates_or_stales_the_approval(self) -> None:
        """Confirma que preview gerada, alterada ou apagada não muda a decisão da full."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            approve_workflow(workdir)
            approval_before = (workdir / "approval.json").read_bytes()

            render_preview(workdir)
            preview_path = workdir / "preview.mp4"
            preview_path.write_bytes(preview_path.read_bytes() + b"stale")

            altered = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
            self.assertEqual(altered.returncode, 0, altered.stderr)

            preview_path.unlink()
            removed = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
            self.assertEqual(removed.returncode, 0, removed.stderr)
            self.assertEqual((workdir / "approval.json").read_bytes(), approval_before)

    def test_v1_approval_is_stale_even_when_its_hashes_match(self) -> None:
        """Confirma que um registro v1 (com `preview_sha256`) é obsoleto e preserva a full vigente."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            render_preview(workdir)
            approve_workflow(workdir)
            previous_full = b"previous-full"
            (workdir / "full.mp4").write_bytes(previous_full)
            # Reproduz o contrato antigo com hashes ainda coincidentes: só a versão a torna obsoleta.
            document = json.loads((workdir / "approval.json").read_text(encoding="utf-8"))
            document["schema_version"] = 1
            document["preview_sha256"] = hashlib.sha256((workdir / "preview.mp4").read_bytes()).hexdigest()
            (workdir / "approval.json").write_text(json.dumps(document), encoding="utf-8")
            approval_before = (workdir / "approval.json").read_bytes()

            result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 5)
            self.assertEqual(result.stderr, "")
            self.assertEqual(payload["error"]["code"], "APPROVAL_STALE")
            self.assertIn("obsoleta", payload["error"]["message"])
            self.assertEqual((workdir / "full.mp4").read_bytes(), previous_full)
            self.assertEqual((workdir / "approval.json").read_bytes(), approval_before)
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_invalid_approval_is_stale_without_rendering(self) -> None:
        """Confirma que approval.json corrompido não libera uma renderização final."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            approve_workflow(workdir)
            (workdir / "approval.json").write_text(
                '{"schema_version":1,"schema_version":1}',
                encoding="utf-8",
            )

            result = run_module(
                "render",
                "full",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 5)
            self.assertEqual(payload["error"]["code"], "APPROVAL_STALE")
            self.assertFalse((workdir / "full.mp4").exists())

    def test_render_failure_preserves_previous_full_and_cleans_temp(self) -> None:
        """Confirma que uma falha do FFmpeg não substitui a full vigente nem deixa parcial."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            approve_workflow(workdir)
            previous_full = b"previous-full"
            full_path = workdir / "full.mp4"
            full_path.write_bytes(previous_full)
            original_run_tool = process.run_tool

            def fake_run_tool(
                tool: str,
                arguments: list[str],
                *,
                timeout_seconds: float,
            ) -> subprocess.CompletedProcess[str]:
                """Mantém sondagens reais e simula falha somente no render final."""

                if tool == "ffmpeg" and "-encoders" not in arguments:
                    return subprocess.CompletedProcess(
                        args=[tool, *arguments],
                        returncode=1,
                        stdout="",
                        stderr="simulated render failure",
                    )
                return original_run_tool(
                    tool,
                    arguments,
                    timeout_seconds=timeout_seconds,
                )

            with patch("editor.render.preview.process.run_tool", side_effect=fake_run_tool):
                with self.assertRaises(CliError) as raised:
                    render_full(workdir)

            self.assertEqual(raised.exception.code, "RENDER_FAILED")
            self.assertEqual(full_path.read_bytes(), previous_full)
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_full_policy_accepts_large_long_rendered_artifact(self) -> None:
        """Aceita a full válida acima dos limites exclusivos das fontes de entrada."""

        with workspace_tempdir() as workdir:
            staging = workdir / "rendered-full.mp4"
            staging.write_bytes(b"staging")
            payload = {
                "format": {
                    "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                    "duration": "7200.0",
                },
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 1920,
                        "height": 1080,
                        "avg_frame_rate": "25/1",
                    },
                    {
                        "codec_type": "audio",
                        "codec_name": "aac",
                        "sample_rate": "48000",
                        "channels": 2,
                    },
                ],
            }
            probe = subprocess.CompletedProcess(
                args=["ffprobe"],
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            )
            oversized = type(
                "StatResult",
                (),
                {"st_size": MAX_SOURCE_SIZE_BYTES + 1},
            )()

            with patch("editor.media.Path.stat", return_value=oversized), patch(
                "editor.media.process.run_tool", return_value=probe
            ) as run_tool:
                metadata = _validate_rendered_preview(
                    staging,
                    expected_duration=7_200.0,
                    expected_audio=True,
                    canvas_width=1_920,
                    canvas_height=1_080,
                    max_dimension=None,
                    artifact_name="full",
                )

            self.assertEqual(metadata.size_bytes, MAX_SOURCE_SIZE_BYTES + 1)
            self.assertEqual(metadata.duration_seconds, 7_200.0)
            run_tool.assert_called_once()

    @staticmethod
    def _mutate_plan(workdir: Path) -> None:
        """Altera semanticamente o plano sem torná-lo inválido para testar apenas o hash."""

        document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
        document["segments"][0]["audio"]["tracks"][0]["gain_db"] = -1
        (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")

    @staticmethod
    def _mutate_source(workdir: Path) -> None:
        """Muda os bytes de uma fonte local preservando o arquivo para a inspeção do plano."""

        source_path = workdir / "sources" / "music.mp3"
        source_path.write_bytes(source_path.read_bytes() + b"stale")


# --- Áudio da full e da preview: teto do limiter e timestamps (phase 10, E10 e E11) -----------------------------

AUDIO_SOURCE_SECONDS = 8
"""Duração da fonte sintética de áudio dos testes desta seção (vídeo preto 320x180 a 25 quadros por segundo)."""

TRANSIENT_AUDIO_EXPRESSION = "0.12*(2*random(1)-1)+0.9*(lt(mod(t,0.5),0.01))*(2*random(0)-1)"
"""Impulsos de ruído de 10 ms a 0,9 de amplitude a cada 0,5 s sobre um leito de ruído de 0,12: o transiente que passa do teto.

O leito não é enfeite: o `bit_rate` do MP4 é a média real do encoder, e um áudio quase silencioso gasta menos que o
bitrate pedido, o que impediria conferir os 192k da full e os 128k da preview pelo `ffprobe`. Com o leito a média
medida fica em 0,2% do pedido."""

TONE_AUDIO_EXPRESSION = "0.5*sin(2*PI*220*t)*(1+0.5*sin(2*PI*0.7*t))"
"""Tom modulado e sem transientes: o `loudnorm` o normaliza sem tocar o teto, o que isola a prova de timestamps."""


def create_audio_source(path: Path, expression: str) -> None:
    """Gera um MP4 H.264/AAC de `AUDIO_SOURCE_SECONDS` com o áudio dado por `aevalsrc` (estéreo, 48 kHz)."""

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=black:s=320x180:r=25:d={AUDIO_SOURCE_SECONDS}",
            "-f", "lavfi", "-i", f"aevalsrc='{expression}':s=48000:c=stereo:d={AUDIO_SOURCE_SECONDS}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-shortest", str(path),
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))


def audio_plan(
    duration_s: float,
    *,
    normalize: bool,
    target_lufs: float,
    ceiling_dbfs: float,
    limiter: bool = True,
) -> dict[str, object]:
    """Plano de um segmento de `duration_s` sobre `sources/main.mp4`, com o processamento de áudio dado."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [{"id": "main", "kind": "video", "path": "sources/main.mp4"}],
        "segments": [
            {
                "video": {"source_id": "main", "in_s": 0, "out_s": duration_s, "fit": "preserve"},
                "audio": {
                    "mode": "keep",
                    "tracks": [{"source_id": "main", "in_s": 0, "out_s": duration_s, "gain_db": 0}],
                },
            }
        ],
        "cuts": [],
        "layers": [],
        "audio_processing": {
            "normalize_loudness": normalize,
            "target_lufs": target_lufs,
            "limiter": {"enabled": limiter, "ceiling_dbfs": ceiling_dbfs},
            "ducking": False,
        },
    }


def render_full_cli(workdir: Path) -> None:
    """Gera a full pela CLI real; a aprovação v2 é publicada antes, sem preview."""

    approve_workflow(workdir)
    result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
    if result.returncode != 0:
        raise AssertionError(f"full não publicada: {result.stderr}\n{result.stdout}")


def true_peak_dbfs(path: Path) -> float:
    """Pico real do áudio de um MP4: `ebur128=peak=true` sobre o sinal sobreamostrado a 192 kHz (4x os 48 kHz).

    É o critério de A3 (o pico entre amostras, que o decodificador do player reproduz). O relatório é lido pelo
    mesmo analisador do produto (`analysis.audio._parse_ebur128_report`).
    """

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-i", str(path),
            "-map", "0:a:0", "-af", "aresample=192000,ebur128=peak=true:framelog=quiet", "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return _parse_ebur128_report(result.stderr)["true_peak_dbfs"]


def audio_bit_rate(path: Path) -> int:
    """`bit_rate` do stream de áudio do MP4 (a média real registrada, não o valor pedido ao encoder)."""

    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=bit_rate", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(result.stdout.strip())


def audio_packets(path: Path) -> list[tuple[int, int]]:
    """`(pts, duration)` de cada pacote AAC do MP4, em amostras de 48 kHz (`ffprobe -show_entries packet=pts,duration`)."""

    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "packet=pts,duration", "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return [(int(item["pts"]), int(item["duration"])) for item in json.loads(result.stdout)["packets"]]


class AudioCeilingTests(unittest.TestCase):
    """A3: o teto do limiter vale para o pico real do MP4 já codificado em AAC, na full e na preview.

    O `alimiter` fecha o PCM, mas o AAC devolve picos acima dele, então o limiter trabalha sobre o sinal
    sobreamostrado, com margem interna fixa (`ffmpeg_graph.LIMITER_MARGIN_DB`), e a full sai em AAC 192k
    (`preview.FULL_AUDIO_BITRATE`) contra os 128k da preview. A fonte é feita de impulsos de ruído acima do
    teto. Os casos cobrem os dois tetos de episódio (-2 e -1 dBFS) com e sem `loudnorm` e um teto abaixo do
    piso do `alimiter` (-30 dBFS; o piso é cerca de -24 dBFS), onde o ganho que falta entra depois do limiter.
    """

    # (teto em dBFS, normalize_loudness, alvo em LUFS)
    CASES = (
        (-2.0, True, -16.0),
        (-1.0, True, -14.0),
        (-2.0, False, -16.0),
        (-30.0, False, -16.0),
        (-30.0, True, -16.0),
    )

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe e gera uma única fonte de impulsos para todos os casos."""

        require_tools("ffmpeg", "ffprobe")
        cls.source_dir = PROJECT_ROOT / f"tmp-full-render-source-{uuid4().hex}"
        cls.source_dir.mkdir()
        cls.source = cls.source_dir / "transients.mp4"
        create_audio_source(cls.source, TRANSIENT_AUDIO_EXPRESSION)

    @classmethod
    def tearDownClass(cls) -> None:
        """Remove a pasta da fonte sintética."""

        remove_tree(cls.source_dir)

    def test_a3_true_peak_of_the_full_and_the_preview_is_at_or_below_the_ceiling(self) -> None:
        """A3: pico real (`ebur128`, 4x) igual ou abaixo de `limiter.ceiling_dbfs`; full em AAC 192k, preview em 128k."""

        for ceiling, normalize, target in self.CASES:
            with self.subTest(ceiling_dbfs=ceiling, normalize_loudness=normalize), workspace_tempdir() as workdir:
                (workdir / "sources").mkdir()
                shutil.copy2(self.source, workdir / "sources" / "main.mp4")
                plan = audio_plan(
                    AUDIO_SOURCE_SECONDS, normalize=normalize, target_lufs=target, ceiling_dbfs=ceiling
                )
                (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
                render_preview(workdir)
                render_full_cli(workdir)

                for artifact, bit_rate in (("preview", 128_000), ("full", 192_000)):
                    path = workdir / f"{artifact}.mp4"
                    with self.subTest(artifact=artifact, check="true_peak"):
                        self.assertLessEqual(true_peak_dbfs(path), ceiling, "pico real acima do teto")
                    with self.subTest(artifact=artifact, check="bit_rate"):
                        # O `bit_rate` do MP4 é a média real do encoder: tolerância de 8% sobre o pedido.
                        self.assertAlmostEqual(audio_bit_rate(path), bit_rate, delta=bit_rate * 0.08)


class AudioTimestampTests(unittest.TestCase):
    """A5: o `loudnorm` não desloca o timestamp do áudio nem faz a full perder o final dele.

    O `loudnorm` guarda cerca de 3 s de áudio e reemite o resto no fim com outro timestamp quando a duração da
    montagem não é múltipla de 100 ms (4,597 s aqui): um passo de `pts` diferente de 1.024 amostras perto do fim e,
    na full, o `-t` cortando as amostras que ficaram além da duração. O grafo refaz o timestamp pela contagem de
    amostras (`asetpts=round(N/SR/TB)`, `ffmpeg_graph.SAMPLE_COUNT_TIMESTAMPS`) sempre que aplica `loudnorm` ou
    limiter.
    """

    DURATION_S = 4.597
    PRIMING_SAMPLES = 1024

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe e gera a fonte de tom modulado."""

        require_tools("ffmpeg", "ffprobe")
        cls.source_dir = PROJECT_ROOT / f"tmp-full-render-source-{uuid4().hex}"
        cls.source_dir.mkdir()
        cls.source = cls.source_dir / "tone.mp4"
        create_audio_source(cls.source, TONE_AUDIO_EXPRESSION)

    @classmethod
    def tearDownClass(cls) -> None:
        """Remove a pasta da fonte sintética."""

        remove_tree(cls.source_dir)

    def test_a5_full_audio_has_1024_sample_steps_and_the_timeline_samples(self) -> None:
        """A5: todo passo de `pts` do áudio da full vale 1.024 amostras e a soma das durações é a da timeline."""

        # (normalize_loudness, limiter): o `loudnorm` salta com e sem limiter; o limiter sozinho não salta e
        # mantém os mesmos passos (preservação).
        for normalize, limiter in ((True, True), (True, False), (False, True)):
            with self.subTest(normalize_loudness=normalize, limiter=limiter), workspace_tempdir() as workdir:
                (workdir / "sources").mkdir()
                shutil.copy2(self.source, workdir / "sources" / "main.mp4")
                plan = audio_plan(
                    self.DURATION_S, normalize=normalize, target_lufs=-16.0, ceiling_dbfs=-2.0, limiter=limiter
                )
                (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
                render_full_cli(workdir)

                packets = audio_packets(workdir / "full.mp4")
                pts = [item[0] for item in packets]
                steps = {later - earlier for earlier, later in zip(pts, pts[1:])}
                self.assertEqual(steps, {1024}, "passo de pts diferente de 1.024 amostras")
                self.assertEqual(pts[0], -self.PRIMING_SAMPLES, "o primeiro pacote deve ser o de priming do AAC")
                # A soma das durações menos o priming é o que o player toca: a duração da timeline, sem perder o final.
                samples = sum(duration for _, duration in packets) - self.PRIMING_SAMPLES
                self.assertAlmostEqual(samples, round(self.DURATION_S * 48_000), delta=1)


if __name__ == "__main__":
    unittest.main()
