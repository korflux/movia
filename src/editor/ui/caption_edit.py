"""Edição do texto de uma legenda pela revisão (P7): a única escrita da interface no `plan.json`.

Responsabilidade: trocar só `captions.items[i].text` do plano exibido, com as garantias decididas em 2026-11-29
(`docs/design/adicoes.md`, P7) e aprovadas no plano de implementação:

1. lê os bytes do `plan.json` do plano da página (raiz ou `plans/<nome>/`, pelo resolvedor único) e o valida por inteiro;
2. grava só se o SHA-256 canônico do plano lido é o da versão que a tela exibe (`PLAN_CHANGED` sem gravar, senão);
3. troca só o campo `text` do item pedido, valida o documento novo por inteiro (`validate_document`, a mesma regra da
   CLI, inclusive o limite de `MAX_CAPTION_TEXT_CHARS`) e o serializa com indentação de 2, chaves na ordem lida e UTF-8
   sem escape (decisão D3: o hash canônico ignora a formatação);
4. lê os bytes de novo logo antes de publicar e recusa com `PLAN_CHANGED` se o arquivo mudou desde o passo 1;
5. publica o arquivo inteiro de uma vez (`workdir.publish_plan_atomic`).

Quem chama (`server._serve_caption_text`) serializa as gravações do mesmo plano com uma trava do processo e registra no log só
a etapa e o resultado, nunca o texto. Depois da gravação a vigia do plano (`PlanState`) recarrega a versão nova e a
aprovação anterior passa a "desatualizada" pela regra de sempre (`APPROVAL_STALE` na full).

ponytail: o agente edita o `plan.json` sem trava cooperativa; uma escrita dele entre a segunda leitura (passo 4) e a troca
do arquivo (passo 5) se perde; trocar por uma trava compartilhada se a CLI passar a gravar o plano.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from ..contracts import EXIT_CODES, CliError
from ..plan.schema import MAX_CAPTION_TEXT_CHARS
from ..plan.validation import read_plan_bytes, validate_document
from ..workdir import ResolvedPlan, publish_plan_atomic


def plan_changed() -> CliError:
    """O plano mudou desde a versão que a tela exibe: nada é gravado e a página mostra o conflito (A11)."""

    return CliError(
        code="PLAN_CHANGED",
        message="O plano mudou enquanto a legenda era editada. Nada foi gravado; confira a versão nova.",
        exit_code=EXIT_CODES["STATE"],
    )


def _argument_invalid() -> CliError:
    return CliError(code="ARGUMENT_INVALID", message="O texto da legenda é inválido.", exit_code=EXIT_CODES["ARGUMENT"])


def check_caption_text(text: Any) -> str:
    """Texto aceito na borda: string não vazia de até `MAX_CAPTION_TEXT_CHARS` caracteres, sem caractere de controle
    além da quebra de linha (que o plano aceita e a legenda desenha). A validação do plano confere de novo depois."""

    if not isinstance(text, str) or not text.strip() or len(text) > MAX_CAPTION_TEXT_CHARS:
        raise _argument_invalid()
    if any((ord(character) < 32 and character != "\n") or ord(character) == 127 for character in text):
        raise _argument_invalid()
    return text


def serialize_plan(document: dict[str, Any]) -> bytes:
    """Bytes do `plan.json` gravado pela revisão: indentação de 2, chaves na ordem lida, UTF-8 sem escape e quebra final."""

    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_caption_text(plan: ResolvedPlan, shown_sha256: str, index: int, text: str) -> dict[str, Any]:
    """Grava o texto da legenda `index` (base 1) no plano `plan`, se ele ainda é a versão `shown_sha256`.

    Devolve `{"plan_sha256", "index", "occurrences"}` da versão gravada. `PLAN_CHANGED` quando o plano mudou (antes ou durante),
    `ARGUMENT_INVALID` para índice fora do plano ou texto recusado na borda, `PLAN_INVALID` se o documento novo não passa na
    validação, e os erros de leitura e publicação do trabalho como são.
    """

    text = check_caption_text(text)
    _, before, document = read_plan_bytes(plan)
    current = validate_document(plan, document)
    if current["plan_sha256"] != shown_sha256:
        raise plan_changed()
    items = (document.get("captions") or {}).get("items") or []
    if isinstance(index, bool) or not isinstance(index, int) or not 1 <= index <= len(items):
        raise _argument_invalid()
    edited = copy.deepcopy(document)
    edited["captions"]["items"][index - 1]["text"] = text
    result = validate_document(plan, edited)
    payload = serialize_plan(edited)
    _, again, _ = read_plan_bytes(plan)
    if again != before:
        raise plan_changed()
    publish_plan_atomic(plan, payload)
    occurrences = sum(1 for item in (result.get("captions") or {}).get("occurrences", ()) if item["item"] == index)
    return {"plan_sha256": result["plan_sha256"], "index": index, "occurrences": occurrences}
