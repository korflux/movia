"""Provas estáticas do gate editorial e visual da skill de edição local."""

from __future__ import annotations

import argparse
import json
import re
import unittest
from pathlib import Path

from editor import media
from editor.capabilities import collect_capabilities
from editor.cli import build_parser
from editor.plan import schema as plan_schema
from editor.plan.validation import _validate_layers_structure, _validate_profile, _validate_reframe
from editor.render import live
from editor.ui import instance as ui_instance
from editor.ui import limits as ui_limits


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = PROJECT_ROOT / "skills" / "vibe-editor" / "SKILL.md"
YOUTUBE_REFERENCE_PATH = (
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "youtube-editing.md"
)
SOURCE_PREPARATION_PATH = (
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "source-preparation.md"
)
UI_STATIC_PATH = PROJECT_ROOT / "src" / "editor" / "ui" / "static"

# Frases que a sombra e o contorno do texto (A12, phase 5) tornaram falsas.
STALE_NO_SHADOW_CLAIMS = (
    "texto sem sombra nem contorno",
    "o texto não tem sombra",
    "O editor não tem sombra",
    "sem sombra nem contorno",
    "não tem sombra, contorno nem fundo",
)


# Frases anteriores à T8 (phase 5) que a leitura direta de HEVC e MOV tornou falsas.
STALE_H264_ONLY_CLAIMS = (
    "o editor só lê H.264 em MP4",
    "O editor só aceita vídeo H.264 em MP4",
    "`.mov` recebe `PLAN_INVALID`",
    "comprovadamente faz o editor recusar a fonte",
    "Original recusado; MP4 aceito",
    "preparar as fontes com [source-preparation.md](source-preparation.md) antes de usar o editor",
    "o que é comum em vídeos de câmera e de celular (HEVC, MOV, trilhas extras)",
)


# Frases da aprovação ligada à preview, que a aprovação v2 (2.0.0) tornou falsas.
STALE_PREVIEW_BOUND_CLAIMS = (
    "registra qual plano, preview e fontes foram aprovados",
    "registra o plano, a preview e as fontes que foram revisados",
    "A preview só fica elegível para aprovação",
    "Uma preview publicada é necessária antes da aprovação",
    "gere uma nova preview e peça aprovação novamente",
    "Gerar a preview e colher revisão",
    "um trabalho próprio (pasta, plano, preview, aprovação e full)",
    "aprovação humana da preview",
    "Alterar `captions` muda o hash e exige nova preview/aprovação",
)


# Frases do preparo de uma janela adiante e do descarte do cache, que a phase 9 tornou falsas.
STALE_PHASE_9_CACHE_CLAIMS = (
    "no máximo uma janela adiante",
    "adianta no máximo uma janela",
    "Reabrir outro dia prepara de novo",
    "não sobrevivem ao encerramento da última revisão",
    "antes de remover os derivados próprios",
    "Ao fechar a última revisão, expirar seu último vínculo ou executar `ui stop`, o preparo termina e a limpeza",
)
# As constantes acima também são conferidas nos perfis de canal privados por `tests/test_private_docs.py`,
# que fica só no repositório privado de desenvolvimento.


def read_skill_document(path: Path) -> str:
    """Lê uma instrução da skill em UTF-8 para testar o contrato que o agente recebe."""

    return path.read_text(encoding="utf-8")


class VibeEditorSkillTests(unittest.TestCase):
    """Garante que nenhuma aprovação seja solicitada sem prova estrutural e visual."""

    @classmethod
    def setUpClass(cls) -> None:
        """Carrega os documentos uma vez para manter os testes focados no contrato publicado."""

        cls.skill = read_skill_document(SKILL_PATH)
        cls.youtube_reference = read_skill_document(YOUTUBE_REFERENCE_PATH)
        cls.source_preparation = read_skill_document(SOURCE_PREPARATION_PATH)

    def test_skill_teaches_the_reserved_source_id_names_from_the_capabilities_inventory(self) -> None:
        """A12 e A13: a skill cita os nomes reservados que `capabilities` publica para `source_id` e a saída por `--source-id`."""

        inventory = collect_capabilities()["source_id"]
        # O texto cita os nomes isolados e as faixas `com0 a com9` e `lpt0 a lpt9`; o inventário lista cada nome.
        for name in ("con", "prn", "aux", "nul", "com0", "com9", "lpt0", "lpt9"):
            self.assertIn(name, inventory["reserved_names"])
            self.assertIn(f"`{name}`", self.skill)
        self.assertIn("`nul.mp4`", self.skill)
        self.assertIn("`PLAN_INVALID`", self.skill)

    def test_a14_documents_teach_cuts_suggest_and_keep_speech_cuts_as_candidates(self) -> None:
        """A14: a skill e a referência do YouTube ensinam `cuts suggest` com todos os parâmetros de `capabilities`, sem dizer que o corte tira hesitação (o backlog privado é conferido em `tests/test_private_docs.py`)."""

        cuts = collect_capabilities()["operations"]["cuts_suggest"]
        for document in (self.skill, self.youtube_reference):
            self.assertIn("cuts suggest", document)
        for name in cuts["optional"]:
            self.assertIn("--" + name.replace("_", "-"), self.skill)
        for code in ("ANALYSIS_STALE", "short_keep", "fillers_checked"):
            self.assertIn(code, self.skill)
        # A hesitação é candidato do `cuts suggest`, nunca corte automático: o texto antigo, em conflito com
        # a preservação de hesitações breves do perfil do canal, não pode voltar.
        self.assertNotIn("O corte tira pausa, falso início e hesitação", self.youtube_reference)
        # Cada documento declara que vícios, repetições e hesitações são candidatos e nunca corte automático.
        self.assertIn(
            "vícios, repetições e hesitações são candidatos, nunca cortes automáticos", " ".join(self.skill.split())
        )
        self.assertIn(
            "vício, repetição e hesitação são candidatos do `cuts suggest`, nunca corte automático",
            " ".join(self.youtube_reference.split()),
        )

    def test_documents_teach_source_captions_and_preview_review(self) -> None:
        """Cruza a jornada publicada: sugestão, tradução pelo agente e ocorrências auditadas."""

        for document in (self.skill, self.youtube_reference):
            for marker in ("captions suggest", "tempos da fonte", "occurrences", "unplaced", "preview", "uma transcrição por fonte", "palavra indivisível", "cauda pode passar", "loop", "0,3 s", "SRT/VTT"):
                self.assertIn(marker, document)

    def test_skill_orders_editorial_gate_before_approval_command(self) -> None:
        """Confirma que o gate aparece antes do comando que registra a aprovação humana."""

        gate_start = self.skill.index("### 7. Auditar a versão antes de pedir aprovação")
        approval_start = self.skill.index("### 8. Registrar a aprovação e gerar a full")
        approval_command = self.skill.index("editor approve", approval_start)

        self.assertLess(gate_start, approval_start)
        self.assertLess(approval_start, approval_command)
        self.assertIn("ainda não peça aprovação", self.skill[:gate_start].lower())
        gate = self.skill[gate_start:approval_start]
        self.assertIn("validação estrutural", gate)
        self.assertIn("inspeção editorial/visual", gate)
        self.assertIn("não peça aprovação", gate)

    def test_skill_documents_temporal_visual_and_lettering_evidence(self) -> None:
        """Confirma comandos e evidências para fronteiras, movimento, fim e lettering."""

        gate_start = self.skill.index("### 7. Auditar a versão antes de pedir aprovação")
        approval_start = self.skill.index("### 8. Registrar a aprovação e gerar a full")
        gate = self.skill[gate_start:approval_start]

        for marker in (
            r"analysis\transcription\<source-id>.json",
            "words[]",
            "extract frames",
            "movimento",
            "último segundo",
            "safe area",
            "fonte real",
            "plan validate",
            "render preview",
        ):
            self.assertIn(marker, gate)

    def test_skill_requires_human_decisions_and_rejects_automation(self) -> None:
        """Confirma registro de tradução, exclusões e falas removidas sem decisão automática."""

        gate_start = self.skill.index("### 7. Auditar a versão antes de pedir aprovação")
        approval_start = self.skill.index("### 8. Registrar a aprovação e gerar a full")
        gate = self.skill[gate_start:approval_start]

        gate_lower = gate.lower()
        for marker in (
            "manter o original, traduzir ou legendar",
            "arquivos excluídos",
            "falas removidas intencionalmente",
            "decisão humana",
            "não se aplica",
        ):
            self.assertIn(marker, gate_lower)
        self.assertIn("não traduza, escolha cortes", gate_lower)

    def test_youtube_reference_repeats_the_approval_gate(self) -> None:
        """Mantém a referência de YouTube alinhada ao fluxo obrigatório da skill principal."""

        audit_start = self.youtube_reference.index("### 1.6 Auditar a versão antes da aprovação")
        approval_start = self.youtube_reference.index("### 1.7 Aprovar e gerar a versão final")
        audit = self.youtube_reference[audit_start:approval_start]

        audit_lower = audit.lower()
        for marker in (
            "validação estrutural",
            "inspeção visual",
            "extract frames",
            "words[]",
            "safe area",
            "fala estrangeira",
            "arquivo excluído",
            "fala removida intencionalmente",
            "não pedir aprovação",
        ):
            self.assertIn(marker, audit_lower)

    def test_youtube_reference_is_the_universal_quality_standard(self) -> None:
        """Mantém a referência válida para qualquer vídeo, sem arquivos ou estilo do canal embutidos."""

        for marker in (
            "# Padrão de qualidade de edição para YouTube",
            "qualquer vídeo, de qualquer pessoa",
            "0,5 s ou mais",
            "-17 LUFS",
            "`size_px` vale na largura da full",
            "## 3. Estilo: decisões do briefing",
            "source-preparation.md",
            "references/canais/LEIA-ME.md",
        ):
            self.assertIn(marker, self.youtube_reference)
        # arquivos e estilo do canal vivem no perfil; técnicas genéricas antigas foram descartadas
        for absent in ("QRtiger.png", "Ending.mp4", "Tahoma", "Pattern interrupt", "### 2.3 B-roll e inserções"):
            self.assertNotIn(absent, self.youtube_reference)

    def test_documents_drop_the_claims_the_phase_5_contract_replaced(self) -> None:
        """Garante que nenhum documento da skill ainda diga que a saída é só 16:9 ou que `size_px` não escala."""

        for name, document in (
            ("SKILL.md", self.skill),
            ("youtube-editing.md", self.youtube_reference),
            ("source-preparation.md", self.source_preparation),
        ):
            for stale in (
                "saída sempre 16:9",
                "saída é sempre 16:9",
                "O perfil é horizontal 16:9",
                "não existe entregável 9:16",
                "não é escalado entre preview e full",
                "não escala entre preview e full",
            ):
                self.assertNotIn(stale, document, f"{name}: {stale}")

    def test_skill_teaches_aspect_ratio_vertical_and_reframe_keyframes(self) -> None:
        """Confirma que a skill cobre a escolha da proporção, o vertical, os keyframes e o aviso de ampliação."""

        # Quebras de linha do Markdown não podem esconder uma frase: compara com espaços normalizados.
        skill = " ".join(self.skill.split())
        youtube = " ".join(self.youtube_reference.split())
        # Proporções e tamanhos vêm das mesmas constantes que a validação e `capabilities` leem.
        for aspect_ratio in plan_schema.ASPECT_RATIOS:
            self.assertIn(aspect_ratio, skill)
        for sizes in plan_schema.FIXED_CANVAS_DIMENSIONS.values():
            for width, height in (sizes["full"], sizes["preview"]):
                self.assertIn(f"{width}x{height}", skill)
                self.assertIn(f"{width}x{height}", youtube)
        for marker in (
            "Shorts, Reels e TikTok",
            "um trabalho",
            "outro trabalho",
            "`fit: crop`",
            "`fit: contain`",
            "`video.reframe`",
            "`extract frames`",
            "`t_s`",
            "`x` e `y`",
            "`ease`",
            "`linear`",
            f"{plan_schema.REFRAME_ZOOM_MIN} a {plan_schema.REFRAME_ZOOM_MAX}",
            f"1 a {plan_schema.MAX_REFRAME_KEYFRAMES} keyframes",
            "foco estático",
            "nunca mostra preto",
            "prefira `reframe` a `motion`",
            "não aceita os dois",
            "`upscale`",
            "Ampliar não bloqueia",
            "`size_px` do texto vale",
        ):
            self.assertIn(marker, skill)
        for marker in (
            "| Shorts, Reels, TikTok | `9:16` |",
            "`t_s = tempo na fonte - in_s`",
            "`data.profile.upscale`",
            "`max_full_width` é recusado",
            f"{plan_schema.MAX_REFRAME_KEYFRAMES} itens por segmento",
        ):
            self.assertIn(marker, youtube)

    def test_skill_gives_safe_zones_as_editorial_guidance_not_validation(self) -> None:
        """Garante as zonas seguras do Shorts e do Reels, rotuladas como sugestão e não como regra do editor."""

        for name, document in (("SKILL.md", self.skill), ("youtube-editing.md", self.youtube_reference)):
            # Quebras de linha do Markdown não podem esconder uma frase: compara com espaços normalizados.
            flat = " ".join(document.lower().split())
            self.assertIn("zonas seguras", flat, name)
            self.assertIn("orientação editorial", flat, name)
            self.assertIn("margens conservadoras sugeridas", flat, name)
            self.assertIn("não medidas oficiais", flat, name)
            self.assertIn("faixa inferior", flat, name)
            self.assertIn("lado direito", flat, name)
        self.assertIn("o editor não as valida", " ".join(self.skill.split()))
        self.assertIn("sem validação no código", self.youtube_reference)

    def test_skill_reframe_example_is_accepted_by_the_plan_validator(self) -> None:
        """O JSON de `reframe` mostrado na skill passa pela mesma validação do `plan validate`."""

        example = next(
            block
            for block in re.findall(r"```json\n(.*?)```", self.skill, flags=re.DOTALL)
            if '"reframe"' in block
        )
        video = json.loads("{" + example + "}")["video"]
        normalized = _validate_reframe(video, "segments[].video")
        keyframes = normalized["keyframes"]

        self.assertEqual(video["fit"], "crop")
        self.assertEqual([item["t_s"] for item in keyframes], [0.0, 2.5, 6.0])
        self.assertEqual([item["interpolation"] for item in keyframes], ["ease", "linear", "ease"])
        self.assertEqual([item["zoom"] for item in keyframes], [1.0, 1.5, 1.5])

    def test_documents_drop_the_claim_that_text_has_no_shadow_or_outline(self) -> None:
        """A12 tornou falsas as frases que diziam que o texto não tem sombra nem contorno; a caixa de fundo segue ausente."""

        for name, document in (
            ("SKILL.md", self.skill),
            ("youtube-editing.md", self.youtube_reference),
        ):
            flat = " ".join(document.split())
            for stale in STALE_NO_SHADOW_CLAIMS:
                self.assertNotIn(stale, flat, f"{name}: {stale}")
        # A limitação que continua valendo: não existe caixa de fundo no texto.
        for name, document in (("SKILL.md", self.skill), ("youtube-editing.md", self.youtube_reference)):
            self.assertIn("caixa de fundo", " ".join(document.split()), name)

    def test_skill_teaches_text_shadow_and_outline(self) -> None:
        """A skill e a referência ensinam os campos, as faixas, a escala em pixels da full e o recorte pela caixa."""

        skill = " ".join(self.skill.split())
        youtube = " ".join(self.youtube_reference.split())
        # Faixas lidas das mesmas constantes que a validação e `capabilities` usam.
        offsets = f"de {plan_schema.SHADOW_OFFSET_MIN} a {plan_schema.SHADOW_OFFSET_MAX}"
        blur = f"de {plan_schema.SHADOW_BLUR_MIN} a {plan_schema.SHADOW_BLUR_MAX}"
        width = f"de {plan_schema.OUTLINE_WIDTH_MIN} a {plan_schema.OUTLINE_WIDTH_MAX}"
        for name, document in (("SKILL.md", skill), ("youtube-editing.md", youtube)):
            for marker in (
                "`shadow`",
                "`outline`",
                "`offset_x_px`",
                "`offset_y_px`",
                "`blur_px`",
                "`width_px`",
                offsets,
                blur,
                width,
                "padrão `#000000`",
                f"padrão {plan_schema.DEFAULT_SHADOW_OPACITY}",
                "largura da full",
                "recortados pela caixa da camada",
                "caixa de fundo",
            ):
                self.assertIn(marker, document, f"{name}: {marker}")
        self.assertIn("a preview os escala", skill)
        self.assertIn("recusado", skill)  # em camada `image` ou `video` o plano é recusado
        self.assertIn("Sombra e contorno do texto", youtube)

    def test_skill_teaches_letterbox_grain_and_vignette(self) -> None:
        """A12: a skill descreve os três campos, as faixas das constantes, a faixa por baixo do texto, o aviso e o grão estático."""

        skill = " ".join(self.skill.split())
        for marker in (
            "`letterbox`",
            f"`\"{plan_schema.LETTERBOX_ASPECT_RATIO}\"`",
            "só com `aspect_ratio` 16:9",
            "cerca de 0,1281",
            "A faixa fica por baixo das camadas e das legendas",
            "A caixa padrão das legendas é recalculada para a área visível",
            "`data.profile.letterbox_warnings`",
            "cruza a borda de uma faixa",
            "não bloqueia",
            f"inteiro de {plan_schema.GRAIN_MIN} a {plan_schema.GRAIN_MAX}",
            "O grão é estático",
            f"número de {plan_schema.VIGNETTE_MIN:g} a {plan_schema.VIGNETTE_MAX:g}",
            "texto, legendas e camadas ficam sem grão e sem vinheta",
            "exige nova aprovação",
        ):
            self.assertIn(marker, skill)
        self.assertAlmostEqual(plan_schema.LETTERBOX_BAND_FRACTION, 0.1281, places=4)

    def test_skill_finish_example_is_accepted_by_the_profile_validator(self) -> None:
        """O JSON de `profile` com letterbox, grão e vinheta mostrado na skill passa pela validação do perfil."""

        example = next(
            block
            for block in re.findall(r"```json\n(.*?)```", self.skill, flags=re.DOTALL)
            if '"letterbox"' in block
        )
        profile = json.loads(example)
        self.assertEqual(_validate_profile(profile), ("16:9", plan_schema.DEFAULT_MAX_FULL_WIDTH, True))
        self.assertTrue(plan_schema.GRAIN_MIN <= profile["grain"] <= plan_schema.GRAIN_MAX)
        self.assertTrue(plan_schema.VIGNETTE_MIN <= profile["vignette"] <= plan_schema.VIGNETTE_MAX)

    def test_skill_shadow_and_outline_example_is_accepted_by_the_plan_validator(self) -> None:
        """O JSON de `shadow` e `outline` mostrado na skill passa pela mesma validação do `plan validate`."""

        example = next(
            block
            for block in re.findall(r"```json\n(.*?)```", self.skill, flags=re.DOTALL)
            if '"shadow"' in block
        )
        layer = json.loads(example)
        layers, styles = _validate_layers_structure([layer])

        self.assertEqual(layers, [layer])
        self.assertEqual(layer["type"], "text")
        self.assertEqual(
            styles,
            {0: {
                "shadow": {"offset_x_px": 4, "offset_y_px": 4, "blur_px": 6, "color": "#000000", "opacity": 0.5},
                "outline": {"width_px": 2, "color": "#000000"},
            }},
        )

    def test_documents_state_native_hevc_and_mov_and_keep_the_conversion_for_the_rest(self) -> None:
        """A13 (T8): HEVC e MOV são lidos direto, e a preparação fica só para o que o editor ainda recusa."""

        skill = " ".join(self.skill.split())
        preparation = " ".join(self.source_preparation.split())
        youtube = " ".join(self.youtube_reference.split())
        for name, document in (("SKILL.md", skill), ("source-preparation.md", preparation), ("youtube-editing.md", youtube)):
            for marker in ("HEVC", "`.mov`", "Main 10", "tone mapping"):
                self.assertIn(marker, document, f"{name}: {marker}")
        # Perfis e formatos de pixel do HEVC lidos das mesmas constantes que a validação usa.
        for value in (*media.HEVC_PROFILES, *media.HEVC_PIXEL_FORMATS):
            self.assertIn(value, preparation)
        for marker in (
            "não precisam",
            "`.mkv`",
            "`tmcd`",
            "miniatura anexada",
            "ignoradas",
            "4:2:2",
            "12 bits",
            "Sem bruto real de câmera",
            "ponytail: fonte HDR",
        ):
            self.assertIn(marker, preparation)
        self.assertIn("sem conversão", skill)
        # A conversão testada segue documentada para o que continua recusado.
        self.assertIn("-map 0:v:0 -map 0:a:0", preparation)
        # Afirmações anteriores à T8 que o contrato tornou falsas.
        for name, document in (
            ("SKILL.md", skill), ("source-preparation.md", preparation),
            ("youtube-editing.md", youtube),
        ):
            for stale in STALE_H264_ONLY_CLAIMS:
                self.assertNotIn(stale, document, f"{name}: {stale}")

    def test_source_preparation_documents_the_tested_conversion(self) -> None:
        """Garante que a conversão do que o editor ainda recusa (MKV, vários áudios, vídeo extra) continue documentada."""

        for marker in (
            "MEDIA_UNSUPPORTED",
            "-map 0:v:0 -map 0:a:0",
            "-write_tmcd 0",
            "-pix_fmt yuv420p",
            "libx264",
            "h264_nvenc",
            "HDR",
            "aceite",
        ):
            self.assertIn(marker, self.source_preparation)

    def test_skill_links_every_reference_and_does_not_impose_the_channel_style(self) -> None:
        """Garante que o agente descubra as referências e não aplique o estilo do canal a outras pessoas."""

        for marker in (
            "references/youtube-editing.md",
            "references/canais/LEIA-ME.md",
            "references/source-preparation.md",
            "references/installation.md",
            "qualquer vídeo, de qualquer pessoa",
            "Não imponha o estilo",
            "Não crie cópias convertidas",
        ):
            self.assertIn(marker, self.skill)


    def test_skill_teaches_the_review_interface_journey_in_order(self) -> None:
        """A7 (phase 7, A11): ui start, revisão, aprovação na interface e render full, nessa ordem, com a preview opcional."""

        skill = " ".join(self.skill.split())
        review = self.skill.index("### 6. Abrir a interface de revisão e colher o feedback")
        gate = self.skill.index("### 7. Auditar a versão antes de pedir aprovação")
        approval = self.skill.index("### 8. Registrar a aprovação e gerar a full")
        quality = self.skill.index("#### Qualidade da full (`--quality`)")
        self.assertLess(review, gate)
        self.assertLess(gate, approval)
        self.assertLess(approval, quality)
        # `ui start` e `ui stop` ficam na revisão; `approve` e `render full` na aprovação, depois do gate.
        self.assertGreater(self.skill.index("editor ui start", review), review)
        self.assertLess(self.skill.index("editor ui start", review), gate)
        self.assertLess(self.skill.index("editor ui stop", review), gate)
        self.assertGreater(self.skill.index("editor approve", approval), approval)
        self.assertGreater(
            self.skill.index("editor render full", approval), self.skill.index("editor approve", approval)
        )
        for marker in (
            "`data.state` (`started`, ou `running`",
            "`data.url`",
            "`--no-open`",
            "`127.0.0.1`",
            "token",
            "Copiar para IA",
            "`plan_sha256`",
            "`Pedido:`",
            "Aprovar esta versão",
            "`APPROVAL_PLAN_CHANGED`",
            "`APPROVAL_STALE`",
            "`APPROVAL_REQUIRED`",
            "`approval.json`",
            "schema_version 2",
            "`approve` não exige `preview.mp4`",
            "Preview como exportação opcional",
            "não afeta a aprovação",
            "só leitura",
            "o agente não escolhe a aprovação por ele",
            "nunca aprova no lugar dele",
        ):
            self.assertIn(marker, skill)
        # Resoluções, limite de sessões e inatividade lidos das constantes que o servidor usa.
        for resolution in live.RESOLUTIONS:
            self.assertIn(f"`{resolution.replace('full', 'Full')}`", skill)
        self.assertEqual(ui_limits.SESSION_LIMIT, 2)
        self.assertIn("no máximo duas sessões de navegador", skill)
        self.assertEqual(ui_limits.IDLE_TIMEOUT_S, 2 * 60 * 60)
        self.assertIn("após 2 h sem pedidos", skill)
        self.assertEqual(ui_limits.HOST, "127.0.0.1")

    def test_documents_drop_the_claims_the_preview_bound_approval_made_true(self) -> None:
        """A aprovação v2 não vincula a preview: nenhum documento da skill pode dizer o contrário (quebra do 2.0.0)."""

        for name, document in (
            ("SKILL.md", self.skill),
            ("youtube-editing.md", self.youtube_reference),
            ("source-preparation.md", self.source_preparation),
        ):
            flat = " ".join(document.split())
            for stale in STALE_PREVIEW_BOUND_CLAIMS:
                self.assertNotIn(stale, flat, f"{name}: {stale}")

    def test_youtube_reference_teaches_the_interface_review_and_approval(self) -> None:
        """A referência de qualidade espelha a jornada da skill: interface, popup de aprovação, `approve` sem preview e a tabela de comandos."""

        reference = " ".join(self.youtube_reference.split())
        for marker in (
            "### 1.5 Revisar na interface e ajustar",
            "editor ui start --workdir",
            "ui stop --workdir",
            "Copiar para IA",
            "Aprovar esta versão",
            "`APPROVAL_PLAN_CHANGED`",
            "`APPROVAL_STALE`",
            "`approve` não exige `preview.mp4`",
            "nunca a preview",
            "exportação opcional",
            "| Abrir a interface de revisão no navegador | `editor ui start ... --json` |",
            "| Encerrar a interface | `editor ui stop ... --json` |",
        ):
            self.assertIn(marker, reference)
        for resolution in live.RESOLUTIONS:
            self.assertIn(f"`{resolution.replace('full', 'Full')}`", reference)

    def test_skill_teaches_the_ui_lifecycle_rule_checked_against_the_cli(self) -> None:
        """E4 (phase 10): a regra do ciclo de vida da interface só cita comandos, flags e códigos que a CLI e o código realmente têm."""

        skill = " ".join(self.skill.split())
        review = skill.index("### 6. Abrir a interface de revisão e colher o feedback")
        end = skill.index("### 7. Auditar a versão antes de pedir aprovação")
        section = skill[review:end]
        rule_start = section.index("#### Ciclo de vida da interface")
        rule = section[rule_start : section.index("####", rule_start + 5) if "####" in section[rule_start + 5 :] else len(section)]
        # Os comandos documentados existem no parser real, com `--workdir` aceito.
        parser = build_parser()
        top = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        ui_actions = next(a for a in top.choices["ui"]._actions if isinstance(a, argparse._SubParsersAction))
        for name in ("start", "stop"):
            self.assertIn(f"editor ui {name}", skill)
            self.assertIn("--workdir", {o for act in ui_actions.choices[name]._actions for o in act.option_strings})
        # Campos do envelope e códigos de recusa citados vêm do inventário real (`operations.ui.commands`).
        commands = collect_capabilities()["operations"]["ui"]["commands"]
        for field in ("pid", "port"):
            self.assertIn(field, commands["start"]["envelope_fields"])
            self.assertIn(f"`data.{field}`", rule)
        for name, code in (("start", "UI_START_FAILED"), ("stop", "UI_STOP_FAILED")):
            self.assertIn(code, commands[name]["errors"])
            self.assertIn(f"`{code}`", rule)

    def test_skill_teaches_plan_selection_checked_against_the_cli_and_the_inventory(self) -> None:
        """A18 (phase 11): `--plan` e `plans/` só citam comandos, flags e códigos que a CLI e o inventário realmente têm."""

        skill = " ".join(self.skill.split())
        start = skill.index("#### Vários planos no mesmo trabalho (`--plan`)")
        end = skill.index("### 6. Abrir a interface de revisão e colher o feedback")
        section = skill[start:end]
        # Todo comando citado como aceitando `--plan` o aceita no parser real, e nenhum outro (a interface fica de fora).
        parser = build_parser()
        top = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))

        def options(path):
            """Opções do subparser alcançado por `path` (por exemplo `("plan", "validate")`)."""
            current = top.choices[path[0]]
            for name in path[1:]:
                nested = next(a for a in current._actions if isinstance(a, argparse._SubParsersAction))
                current = nested.choices[name]
            return {o for act in current._actions for o in act.option_strings}

        for path in (("plan", "validate"), ("approve",), ("render", "preview"), ("render", "full"),
                     ("proxy", "build"), ("validate",), ("preview",), ("full",)):
            self.assertIn("--plan", options(path), path)
        for path in (("ui", "start"), ("ui", "stop"), ("ui", "clean"), ("init",)):
            self.assertNotIn("--plan", options(path), path)
        inventory = collect_capabilities()["plan_selection"]
        for command in inventory["commands"]:
            name = command.split()[-1]
            self.assertIn(f"`{command}`" if " " in command else f"`{name}`", section)
        for shortcut in ("validate", "preview", "full"):
            self.assertIn(f"`{shortcut}`", section)
        # Códigos de erro, aviso e regras do inventário: o texto cita exatamente o que existe.
        for code in inventory["errors"]:
            self.assertIn(f"`{code}`", section)
        for field in inventory["envelope_fields_when_present"]:
            self.assertIn(f"`data.{field}`", section)
        self.assertIn("até 100 planos", section)
        self.assertEqual(inventory["max_plans"], 100)
        for name in ("con", "prn", "aux", "nul", "com0", "com9", "lpt0", "lpt9"):
            self.assertIn(name, inventory["reserved_names"])
            self.assertIn(f"`{name}`", section)
        for marker in (
            "`<workdir>\plans\<nome>\plan.json`",
            "não existe comando para isso",
            "relativas à raiz do trabalho",
            "Sem `--plan` tudo funciona na raiz, como antes",
            "Cada plano tem a própria aprovação",
            "nunca libera a full de outro",
            "`ui start`, `ui stop` e `ui clean`) não tem `--plan`: o plano é escolhido por página",
            "seletor da barra superior",
            "`ui start`, `ui stop` e `ui clean` ficam iguais, sem plano",
            "também recusa a aprovação pelo botão, antes de gravar",
            "campo que só existe quando há aviso",
        ):
            self.assertIn(marker, section)
        # A escolha de plano na interface (phase 12, A17): o que o inventário declara aparece no texto da jornada.
        interface_plans = collect_capabilities()["operations"]["ui"]["plan_selection"]
        self.assertEqual(interface_plans["scope"], "per_page")
        for command in interface_plans["commands_without_plan"]:
            self.assertIn(f"`{command}`", section)
        for marker in (
            "o plano é escolhido por página, no seletor da barra superior",
            "só aparece quando o trabalho tem planos além da raiz",
            "lembra o último plano usado no trabalho",
            "aparece marcado como \"inválido\"",
            "não abre revisão nem aprovação",
            "Trocar de plano com o player tocando pausa a reprodução, e ela não volta sozinha",
            "linha `Plano:`",
            "`--plan <nome>`",
            "gravada só no `approval.json` desse plano",
            "`SOURCE_ID_CONFLICT` (o mesmo `source_id` com arquivos diferentes entre os planos) recusa a aprovação antes de gravar",
            "O selo do topo é do plano exibido",
        ):
            self.assertIn(marker, skill, marker)
        self.assertNotIn("segue só na raiz", skill)
        self.assertNotIn("aprova apenas o `plan.json` da raiz", skill)
        # O `ui clean` documentado protege os planos extras e a árvore do trabalho mostra a pasta.
        self.assertIn("protege as fontes de todos os planos", skill)
        self.assertIn("nunca toca `plans/`", skill)
        self.assertIn("plans\<nome>\  (opcional", self.skill)

    def test_skill_keeps_the_review_cache_until_the_work_is_declared_finished(self) -> None:
        """A13 (phase 9): não limpar logo depois da full, sugerir `ui clean` só com o trabalho encerrado e nunca durante a revisão."""

        skill = " ".join(self.skill.split())
        review = skill.index("### 6. Abrir a interface de revisão e colher o feedback")
        stop = skill.index("editor ui stop", review)
        clean_start = skill.index("#### Limpar o cache da revisão (só com o trabalho encerrado)")
        preview_start = skill.index("#### Preview como exportação opcional")
        gate = skill.index("### 7. Auditar a versão antes de pedir aprovação")
        approval = skill.index("### 8. Registrar a aprovação e gerar a full")
        delivery = skill.index("### 9. Entregar o resultado")
        # `ui clean` fica na seção da revisão, depois de `ui stop` e antes da exportação opcional da preview.
        self.assertLess(stop, clean_start)
        self.assertLess(clean_start, preview_start)
        self.assertLess(preview_start, gate)
        clean = skill[clean_start:preview_start]
        for marker in (
            "O cache sobrevive ao `ui stop` de propósito",
            "o cliente pode reprovar a versão",
            "não limpe o cache logo depois de gerar a `full.mp4`",
            "nem durante a revisão",
            "nem com a full em avaliação pelo cliente",
            "só sugira a limpeza quando o usuário declarar o trabalho encerrado",
            "full aceita pelo cliente ou publicada",
            "rode o comando somente se ele aceitar",
            "pare a interface antes (`ui stop`)",
            "editor ui clean --workdir",
            "`cleaned`",
            "`empty`",
            "nunca toca as fontes, `plan.json`, `approval.json`, `preview.mp4`, `full.mp4` nem `proxy/`",
        ):
            self.assertIn(marker, clean)
        # Os códigos de recusa citados são os que o comando devolve (fonte única em `ui/instance.py`).
        for code in ui_instance.CLEAN_ERROR_CODES:
            self.assertIn(f"`{code}`", clean)
        # Fora da seção da revisão a limpeza nunca vira passo: o gate e a aprovação não a executam e a entrega a adia.
        self.assertNotIn("ui clean", skill[gate:delivery])
        delivery_text = skill[delivery : skill.index("## Comunicação com o usuário")]
        for marker in ("não limpe o cache da revisão agora", "o cliente pode reprovar a full", "só é sugerido quando o usuário declarar o trabalho encerrado"):
            self.assertIn(marker, delivery_text)
        # A referência de YouTube repete a regra e a tabela de comandos ganha a limpeza.
        reference = " ".join(self.youtube_reference.split())
        for marker in (
            "Não limpar o cache logo depois da `full.mp4`",
            "o cliente pode reprovar a full",
            "só sugerir `ui clean` quando o usuário declarar o trabalho encerrado",
            "full aceita pelo cliente ou publicada",
            "| `editor ui clean ... --json` |",
        ):
            self.assertIn(marker, reference)

    def test_documents_teach_preload_persistent_cache_ceiling_and_speeds(self) -> None:
        """Phase 9: pré-carga, cache persistente com o teto de `limits.py` e as velocidades lidas do código da tela."""

        skill = " ".join(self.skill.split())
        reference = " ".join(self.youtube_reference.split())
        ceiling_gib = ui_limits.REVIEW_CACHE_CEILING_BYTES // 1024**3
        self.assertEqual(ui_limits.REVIEW_CACHE_CEILING_BYTES, ceiling_gib * 1024**3)
        for document in (skill, reference):
            self.assertIn(f"{ceiling_gib} GiB por trabalho", document)
            self.assertIn(".tmp/.review-cache", document)
        for marker in (
            "o play nunca espera o episódio",
            "pré-carrega o episódio inteiro em segundo plano",
            "sem página aberta ela para",
            "persistem depois de fechar a página e de `ui stop`",
            "chaveado pelo conteúdo de cada janela",
            "alterar o plano refaz só as janelas cujo conteúdo mudou",
            "fonte alterada (tamanho ou `mtime_ns`) ou checksum divergente refaz o derivado afetado",
            "`Full` não foi medido",
        ):
            self.assertIn(marker, skill)
        # Velocidades e atalho saem de `store.js` e `shortcuts.js`, não de um literal copiado para o texto.
        store = (UI_STATIC_PATH / "store.js").read_text(encoding="utf-8")
        match = re.search(r"PLAYBACK_SPEEDS\s*=\s*Object\.freeze\(\[([^\]]+)\]\)", store)
        self.assertIsNotNone(match)
        speeds = [float(value) for value in match.group(1).split(",")]
        self.assertEqual(speeds, [1.0, 1.5, 2.0])
        labels = [f"`{str(int(v) if v == int(v) else v).replace('.', ',')}x`" for v in speeds]
        for document in (skill, reference):
            for label in labels:
                self.assertIn(label, document)
        shortcuts = (UI_STATIC_PATH / "shortcuts.js").read_text(encoding="utf-8")
        self.assertRegex(shortcuts, r"\bv:\s*\(\)\s*=>\s*player\.cycleSpeed\(\)")
        self.assertIn("tecla V", skill)
        self.assertIn("tecla V", reference)

    def test_documents_drop_the_claims_the_phase_9_cache_replaced(self) -> None:
        """O preparo de uma janela adiante e o descarte do cache ao fechar a revisão deixaram de valer na phase 9."""

        for name, document in (
            ("SKILL.md", self.skill),
            ("youtube-editing.md", self.youtube_reference),
            ("source-preparation.md", self.source_preparation),
        ):
            flat = " ".join(document.split())
            for stale in STALE_PHASE_9_CACHE_CLAIMS:
                self.assertNotIn(stale, flat, f"{name}: {stale}")


if __name__ == "__main__":
    unittest.main()
