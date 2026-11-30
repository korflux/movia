"""Lista de pedidos da revisão (P3, P5 e P6): validação de cada pedido e o texto "Copiar pedidos para IA".

Responsabilidade: a página guarda uma lista de pedidos (excluir ou alterar um item, um quadro ou um trecho, na montagem ou
numa fonte inteira) e pede ao servidor o texto que vai para a IA. Aqui cada pedido é validado contra o plano exibido e
descrito com as mesmas convenções do "Copiar para IA" (`selection.py`): timecode `HH:MM:SS:FF` na taxa de saída, segundos
com 3 casas, textos entre aspas em JSON, sem caminho nem token. A interface não grava nada: quem muda o plano é a IA.

Forma de um pedido (JSON do corpo de `POST /api/requests/text`, já com o teto de tamanho aplicado pela borda):
- `action`: `delete` (Excluir), `change` (Alterar, com `note` obrigatória) ou `adjust` (só com o alvo `source_use`: a
  caixa de um trecho usado mexida no modo Fonte, P2; o texto diz Expandir, Encurtar ou Mover conforme os números);
- `target`: `item` (`kind` em `segment`, `audio`, `layer`, `caption`, `track` e `index` base 1, como no plano),
  `frame` (`t` em segundos da montagem), `range` (`start` e `end` da montagem), `source_frame` (`source_id` e `t` da
  fonte), `source_range` (`source_id`, `start` e `end` da fonte) ou `source_use` (`source_id`, o uso `kind` e `index` como
  em `usage.source_uses`, a janela lida hoje `from_in`/`from_out` e a pedida `to_in`/`to_out`, na fonte);
- `note`: o que mudar, escrito pelo humano (1 a `REQUEST_NOTE_MAX_CHARS` caracteres); só no `change`.

Qualquer campo fora disso, tipo errado, número não finito, índice ou tempo fora do plano é `ARGUMENT_INVALID`, sem repetir
o corpo na mensagem. O hash do plano exibido é conferido pelo chamador (`server._serve_requests_text`).
"""

from __future__ import annotations

import json
import math
from typing import Any

from ..contracts import EXIT_CODES, CliError
from .limits import REQUEST_NOTE_MAX_CHARS, REQUESTS_MAX_ITEMS
from .selection import (
    EPSILON_S,
    LAYER_TYPE_LABELS,
    describe_source_selection,
    format_timecode,
    plan_line,
)
from .state import PlanSnapshot


ACTIONS = {"delete": "Excluir", "change": "Alterar", "adjust": "Ajustar"}
"""Ação do pedido e como ela aparece no texto."""

TARGET_LABELS = {
    "item": "item",
    "frame": "quadro",
    "range": "trecho",
    "source_frame": "quadro da fonte",
    "source_range": "trecho da fonte",
    "source_use": "trecho usado",
}
"""Alvo do pedido e como ele aparece no texto."""

ITEM_KINDS = ("segment", "audio", "layer", "caption", "track")
"""Tipos de item da timeline que um pedido pode citar (os blocos da montagem)."""

_TARGET_FIELDS = {
    "item": {"kind", "index"},
    "frame": {"t"},
    "range": {"start", "end"},
    "source_frame": {"source_id", "t"},
    "source_range": {"source_id", "start", "end"},
    "source_use": {"source_id", "kind", "index", "from_in", "from_out", "to_in", "to_out"},
}

USE_KINDS = ("segment", "audio", "layer", "track")
"""Usos de uma fonte que a caixa do modo Fonte pode mexer (os de `usage.source_uses`)."""

_USE_NAMES = {"segment": "segmento", "audio": "áudio do segmento", "layer": "camada", "track": "trilha"}

_DURATION_EPSILON_S = 1e-9


def _invalid() -> CliError:
    """Recusa segura e única para qualquer pedido malformado (a mensagem não repete o corpo)."""

    return CliError(code="ARGUMENT_INVALID", message="Os pedidos são inválidos.", exit_code=EXIT_CODES["ARGUMENT"])


def _number(value: Any) -> float:
    """Número JSON finito (nunca booleano)."""

    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise _invalid()
    return float(value)


def _index(value: Any) -> int:
    """Índice inteiro de base 1 (nunca booleano nem número com fração)."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _invalid()
    return value


def _note(value: Any) -> str:
    """Texto do humano: 1 a `REQUEST_NOTE_MAX_CHARS` caracteres, não só espaços, sem caracteres de controle."""

    if not isinstance(value, str) or not value.strip() or len(value) > REQUEST_NOTE_MAX_CHARS:
        raise _invalid()
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise _invalid()
    return value.strip()


def _when(start_s: float, end_s: float, rate: float) -> str:
    """Intervalo da montagem como no "Copiar para IA": timecodes e segundos."""

    return f"{format_timecode(start_s, rate)} a {format_timecode(end_s, rate)} ({start_s:.3f} s a {end_s:.3f} s)"


def _join(words: list[str]) -> str:
    """Lista em português: "a", "a e b", "a, b e c"."""

    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} e {words[-1]}"


def _segments_at(snapshot: PlanSnapshot, start_s: float, end_s: float) -> list[int]:
    """Índices dos segmentos cujo vídeo cruza `[start_s, end_s]` (um instante usa `end_s = start_s`)."""

    found = []
    for item in snapshot.validation["timeline"]["segments"]:
        if start_s == end_s:
            if item["start_s"] - EPSILON_S <= start_s < item["end_s"] - EPSILON_S:
                found.append(item["index"])
        elif min(item["end_s"], end_s) - max(item["start_s"], start_s) > EPSILON_S:
            found.append(item["index"])
    return found


def _segment_words(indices: list[int]) -> str:
    """ "segmento 5" ou "segmentos 4 e 5"."""

    noun = "segmento" if len(indices) == 1 else "segmentos"
    return f"{noun} {_join([str(index) for index in indices])}"


def _describe_item(snapshot: PlanSnapshot, kind: str, index: int) -> str:
    """Item da timeline pelo tipo e número, com o texto quando houver e o lugar na montagem."""

    rate = snapshot.frame_rate
    document, validation = snapshot.document, snapshot.validation
    if kind in ("segment", "audio"):
        segments = validation["timeline"]["segments"]
        if index > len(segments):
            raise _invalid()
        item = segments[index - 1]
        declared = document["segments"][index - 1]
        if kind == "segment":
            video = declared["video"]
            return (
                f'segmento {index} (fonte "{item["video_source_id"]}", {float(video["in_s"]):.3f} s a '
                f'{float(video["out_s"]):.3f} s), montagem {_when(item["start_s"], item["end_s"], rate)}'
            )
        tracks = declared["audio"].get("tracks") or []
        if declared["audio"].get("mode") == "mute" or not tracks:
            raise _invalid()
        sources = _join([f'"{track["source_id"]}"' for track in tracks])
        return f"áudio do segmento {index} (fonte {sources}), montagem {_when(item['audio_start_s'], item['audio_end_s'], rate)}"
    if kind == "layer":
        layers = document.get("layers") or []
        if index > len(layers):
            raise _invalid()
        layer = layers[index - 1]
        what = (
            json.dumps(str(layer["text"]), ensure_ascii=False)
            if layer["type"] == "text"
            else f'fonte "{layer["source_id"]}"'
        )
        return (
            f"camada {index} ({LAYER_TYPE_LABELS[layer['type']]}) {what}, montagem "
            f"{_when(float(layer['start_s']), float(layer['end_s']), rate)}"
        )
    if kind == "caption":
        mapped = validation.get("captions")
        items = (document.get("captions") or {}).get("items") or []
        if mapped is None or index > len(items):
            raise _invalid()
        places = [_when(item["start_s"], item["end_s"], rate) for item in mapped["occurrences"] if item["item"] == index]
        where = f"montagem {'; '.join(places)}" if places else "fora da montagem"
        return f"legenda {index} {json.dumps(str(items[index - 1]['text']), ensure_ascii=False)}, {where}"
    tracks = validation.get("audio_tracks") or []
    if index > len(tracks):
        raise _invalid()
    track = tracks[index - 1]
    loop = ", em loop" if track["loop"] else ""
    return (
        f'trilha {index} ({track["role"]}): fonte "{track["source_id"]}"{loop}, montagem '
        f'{_when(float(track["start_s"]), float(track["end_s"]), rate)}'
    )


def _source(snapshot: PlanSnapshot, source_id: Any) -> dict[str, Any]:
    """Fonte de vídeo ou áudio do plano exibido (a mesma regra do modo Fonte)."""

    if not isinstance(source_id, str):
        raise _invalid()
    for source in snapshot.view["sources"]:
        if source["id"] == source_id and source["kind"] in ("video", "audio"):
            return source
    raise _invalid()


def _describe_source(snapshot: PlanSnapshot, workdir_name: str, plan_name: str | None, request: dict[str, Any]) -> str:
    """Quadro ou trecho de uma fonte inteira, com onde ele aparece na montagem (as partes do modo Fonte)."""

    source = _source(snapshot, request["source_id"])
    duration = float(source["duration_s"])
    source_rate = float(source["frame_rate"])
    if request["target"] == "source_frame":
        t = _number(request["t"])
        if not 0 <= t <= duration + _DURATION_EPSILON_S:
            raise _invalid()
        start_s, end_s = t, min(duration, t + 1 / source_rate)
        if end_s <= start_s:
            start_s = max(0.0, end_s - 1 / source_rate)
        head = f'fonte "{source["id"]}" {format_timecode(t, source_rate)} ({t:.3f} s)'
    else:
        start_s, end_s = _number(request["start"]), _number(request["end"])
        if not 0 <= start_s < end_s <= duration + _DURATION_EPSILON_S:
            raise _invalid()
        head = f'fonte "{source["id"]}" {_when(start_s, end_s, source_rate)}'
    mapped = describe_source_selection(snapshot, workdir_name, source["id"], start_s, end_s, plan_name)
    if not mapped["parts"]:
        return f"{head}, não usada na montagem"
    places = [f'{part["start_timecode"]} ({_part_name(part)})' for part in mapped["parts"]]
    return f"{head}, aparece na montagem em {'; '.join(places)}"


def _describe_adjust(snapshot: PlanSnapshot, request: dict[str, Any]) -> str:
    """Caixa de um trecho usado mexida no modo Fonte (P2): Expandir, Encurtar ou Mover, com a diferença e a sobreposição.

    A janela de origem precisa ser a que a versão exibida lê (senão o pedido é de outra versão); a nova fica dentro da
    fonte. Uma borda que sai é Expandir, uma que entra é Encurtar, as duas juntas com a mesma duração é Mover; qualquer
    outra combinação (sem mudança, ou expandir de um lado e encurtar do outro) é recusada.
    """

    source = _source(snapshot, request["source_id"])
    kind, index = request["kind"], _index(request["index"])
    if kind not in USE_KINDS:
        raise _invalid()
    old_in, old_out = _number(request["from_in"]), _number(request["from_out"])
    new_in, new_out = _number(request["to_in"]), _number(request["to_out"])
    duration = float(source["duration_s"])
    if not 0 <= new_in < new_out <= duration + _DURATION_EPSILON_S:
        raise _invalid()
    use = next((item for item in source["uses"] if item["kind"] == kind and item["index"] == index
                and abs(item["source_in_s"] - old_in) <= 1e-3 and abs(item["source_out_s"] - old_out) <= 1e-3), None)
    if use is None:
        raise _invalid()
    moved_in, moved_out = abs(new_in - old_in) > 1e-6, abs(new_out - old_out) > 1e-6
    name = f'{_USE_NAMES[kind]} {index}, fonte "{source["id"]}"'
    if moved_in and moved_out:
        if abs((new_out - new_in) - (old_out - old_in)) > 1e-3:
            raise _invalid()
        delta = new_in - old_in
        line = (f"Mover: {name}, de {old_in:.3f} s a {old_out:.3f} s para {new_in:.3f} s a {new_out:.3f} s "
                f"({delta:+.3f} s)")
    elif moved_in:
        grows = new_in < old_in
        line = (f"{'Expandir' if grows else 'Encurtar'}: {name}, entrada de {old_in:.3f} s para {new_in:.3f} s "
                f"({old_in - new_in:+.3f} s)")
    elif moved_out:
        grows = new_out > old_out
        line = (f"{'Expandir' if grows else 'Encurtar'}: {name}, saída de {old_out:.3f} s para {new_out:.3f} s "
                f"({new_out - old_out:+.3f} s)")
    else:
        raise _invalid()
    others = sorted({item["index"] for item in source["uses"]
                     if item["kind"] == "segment" and not (kind == "segment" and item["index"] == index)
                     and min(item["source_out_s"], new_out) - max(item["source_in_s"], new_in) > EPSILON_S})
    if others:
        line += f"; sobrepõe o {_segment_words(others)}"
    return line


def _part_name(part: dict[str, Any]) -> str:
    """Nome curto de uma parte usada da fonte (segmento, áudio de segmento, camada ou trilha)."""

    names = {
        "segment": f"segmento {part['index']}",
        "audio": f"áudio do segmento {part['index']}",
        "layer": f"camada {part['index']}",
        "track": f"trilha {part['index']}",
    }
    return names[part["kind"]]


def _describe(snapshot: PlanSnapshot, workdir_name: str, plan_name: str | None, request: Any) -> str:
    """Uma linha do texto, sem o número: ação, alvo, descrição e o pedido escrito."""

    if not isinstance(request, dict):
        raise _invalid()
    action, target = request.get("action"), request.get("target")
    if action not in ACTIONS or target not in _TARGET_FIELDS or (action == "adjust") != (target == "source_use"):
        raise _invalid()
    expected = {"action", "target", *_TARGET_FIELDS[target], *({"note"} if action == "change" else set())}
    if set(request) != expected:
        raise _invalid()
    rate = snapshot.frame_rate
    duration = snapshot.duration_s
    if target == "source_use":
        return _describe_adjust(snapshot, request)
    if target == "item":
        if request["kind"] not in ITEM_KINDS:
            raise _invalid()
        what = _describe_item(snapshot, request["kind"], _index(request["index"]))
    elif target == "frame":
        t = _number(request["t"])
        if not 0 <= t <= duration + _DURATION_EPSILON_S:
            raise _invalid()
        what = f"montagem {format_timecode(t, rate)} ({t:.3f} s)"
        segments = _segments_at(snapshot, t, t)
        if segments:
            item = snapshot.validation["timeline"]["segments"][segments[0] - 1]
            video = snapshot.document["segments"][segments[0] - 1]["video"]
            source_t = float(video["in_s"]) + (t - item["start_s"])
            what += f', segmento {segments[0]} (fonte "{item["video_source_id"]}", {source_t:.3f} s)'
    elif target == "range":
        start_s, end_s = _number(request["start"]), _number(request["end"])
        if not 0 <= start_s < end_s <= duration + _DURATION_EPSILON_S:
            raise _invalid()
        what = f"montagem {_when(start_s, end_s, rate)}"
        segments = _segments_at(snapshot, start_s, end_s)
        if segments:
            what += f"; {_segment_words(segments)}"
    else:
        what = _describe_source(snapshot, workdir_name, plan_name, request)
    line = f"{ACTIONS[action]} {TARGET_LABELS[target]}: {what}"
    if action == "change":
        line += f". Pedido: {json.dumps(_note(request['note']), ensure_ascii=False)}"
    return line


def describe_requests(
    snapshot: PlanSnapshot, workdir_name: str, requests: Any, plan_name: str | None = None
) -> dict[str, Any]:
    """Valida a lista de pedidos contra o plano exibido e monta o texto "Copiar pedidos para IA".

    Devolve `{"text", "count"}`. Lista vazia, acima de `REQUESTS_MAX_ITEMS` ou com qualquer pedido inválido é
    `ARGUMENT_INVALID`, sem montar texto parcial.
    """

    if not isinstance(requests, list) or not 1 <= len(requests) <= REQUESTS_MAX_ITEMS:
        raise _invalid()
    lines = [
        f"{number}. {_describe(snapshot, workdir_name, plan_name, request)}"
        for number, request in enumerate(requests, start=1)
    ]
    text = "\n".join(
        [
            "Pedidos da revisão",
            f"Trabalho: {workdir_name}",
            plan_line(plan_name),
            f"Plano (SHA-256): {snapshot.plan_sha256}",
            *lines,
        ]
    )
    return {"text": text, "count": len(lines)}
