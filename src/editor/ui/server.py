"""Servidor HTTP local da interface de revisão: sessão por token, allowlists e rotas da API (phase 7, T3).

Executado em segundo plano por `ui start` (`python -m editor.ui.server --workdir <abs>`). Só biblioteca
padrão: `ThreadingHTTPServer` preso a `127.0.0.1` numa porta livre, uma thread por pedido.

Ordem das checagens de todo pedido (nada é aberto antes de a anterior passar):
1. `Host` igual a `127.0.0.1:<porta>` (`UI_HOST_INVALID`, contra DNS rebinding);
2. troca do token por cookie em `GET /?token=` (`UI_TOKEN_INVALID`, `UI_SESSION_LIMIT`), ou cookie de sessão
   reconhecido em tempo constante (`UI_TOKEN_INVALID`; HTML da tela "Sessão inválida" fora de `/api/`);
3. `Origin`, quando presente, igual à origem própria, e obrigatória no POST (`UI_ORIGIN_INVALID`);
4. rota e método da allowlist (404 e 405, ambos `ARGUMENT_INVALID`);
5. query e corpo da allowlist da rota, com tamanhos e formato (`ARGUMENT_INVALID`);
6. o tratamento da rota.

Rotas (a forma é escolha do plano; a interface não é contrato externo):
- `GET /` e `GET /static/<nome>`: estáticos empacotados (só o que existe em `ui/static/`);
- `GET /api/state[?plan=]`: estado do plano (visão, erro seguro, impressão das fontes) e a situação da aprovação (a visão
  traz, só quando o plano os declara, `audio_tracks` e o `crossfade_in_s`/`crossfade_out_s` dos segmentos vizinhos de um
  corte com `crossfade`, phase 18; sem eles as chaves são as da 2.9.0), mais
  `plans`, a raiz e cada plano de `plans/` com o estado dele (inclusive `invalid`), e `plans_error` quando `plans/` é
  inseguro; sem `plan` é a raiz, como na 2.3.0;
- `GET /api/stream?t=&res=[&plan=]`: MP4 fragmentado H.264/AAC da montagem a partir de `t` (núcleo da T1);
- `GET /api/frame?t=&res=`: JPEG do quadro composto de `t` (scrub);
- `GET /api/selection?start=&end=`: segmentos, camadas e legendas do trecho (e, só com `audio_tracks` no plano, as trilhas em
  `tracks` e a seção "Trilhas:") e o texto "Copiar para IA";
- `GET /api/source/stream?source_id=&t=&res=`: MP4 fragmentado da fonte inteira a partir de `t` (modo Fonte, T5);
- `GET /api/source/frame?source_id=&t=&res=`: JPEG do quadro da fonte em `t` (scrub do modo Fonte);
- `GET /api/source/strip?source_id=` e `GET /api/source/peaks?source_id=`: a tira de quadros (JPEG em mosaico) e os picos do
  áudio da fonte inteira (P2, S2, `overview.py`), um FFmpeg por vez no servidor, guardados pela identidade do arquivo;
- `GET /api/source/selection?source_id=&start=&end=`: situação (usado, descartado, parcial), partes usadas e a
  posição de cada uma na montagem, mais o texto "Copiar para IA" da fonte;
- `POST /api/requests/text`: texto "Copiar pedidos para IA" da lista de pedidos da página (P6, `requests.py`), só leitura,
  com corpo de até `REQUESTS_BODY_MAX_BYTES` e `PLAN_CHANGED` quando a versão exibida não é mais a vigente;
- `POST /api/captions/text`: troca o texto de uma legenda no `plan.json` do plano da página (P7, `caption_edit.py`), a
  única escrita da interface no plano: só com o SHA-256 exibido igual ao vigente (`PLAN_CHANGED` sem gravar, senão), com
  validação completa e publicação atômica, uma gravação por plano de cada vez; o log registra só etapa e resultado;
- `POST /api/approve`: aprova a versão que o operador viu, pelo `plan_sha256` e a `sources_fingerprint` do
  corpo (T6; com a edição da legenda, P7, uma das duas escritas editoriais da interface);
- `POST /api/review/open|close|heartbeat|cancel`: abre, libera e renova o vínculo de revisão por página e
  cancela a janela adiantada que a página não quer mais;
- `GET /api/review/video`: janela composta e validada, guardada no cache persistente da revisão por chave de
  conteúdo (`.tmp/.review-cache`, que sobrevive às páginas e ao `ui stop`); enquanto ela é
  preparada o servidor vigia a conexão (`_client_gone`) e, se o navegador a fechar, encerra o FFmpeg e libera a
  vaga (phase 9, A4). O pedido do cursor de um cliente HTTP/1.1 recebe a janela em `Transfer-Encoding: chunked`
  enquanto o FFmpeg codifica (`_ChunkedWindow`, phase 9 passo 4): cabeçalhos e primeiro fragmento saem juntos, o
  terminador só depois da validação e da publicação no cache, e uma falha depois do primeiro envio fecha a conexão
  sem terminador, que o navegador lê como resposta incompleta e refaz. Acerto de cache, antecipação (`priority=ahead`)
  e cliente HTTP/1.0 recebem o arquivo inteiro e validado, com `Content-Length`;
- `GET /api/review/audio`: AAC fragmentado contínuo e metadados de priming do encoder. Com o áudio do episódio já persistido
  no cache (phase 9, passo 8b) sai do disco, sem FFmpeg, a partir do fragmento que cobre o cursor (`X-Editor-Audio-Origin-Frame`
  e `X-Editor-Cache: hit`); senão é o fluxo do FFmpeg a partir do cursor;
- `GET /api/review/status?lease=&frame=`: regiões do episódio já prontas no cache e situação da pré-carga (phase 9,
  passo 5), e o caminho pelo qual o navegador informa em que quadro está o cursor para a fila de pré-carga se reordenar
  em volta dele. Passa por todas as checagens de sessão, `Host`, rota, método e query como as demais, não cria
  derivado e só aceita o vínculo da própria sessão na versão vigente do plano.

As duas respostas de mídia incluem `X-Editor-Codec` derivado do arquivo ou da inicialização
efetivamente codificados, para o navegador escolher o tipo compatível com cada SourceBuffer.

Respostas JSON usam o envelope padrão de `contracts`; todas levam CSP, `nosniff` e `Referrer-Policy`.
Erros nunca carregam token, caminho nem detalhe interno, e o log do servidor registra só método, rota
casada e status (a query, onde viaja o token, nunca é registrada).

A fonte do modo Fonte (T5) é sempre um `source_id` de vídeo ou áudio do plano, validado pelo padrão do
trabalho e contra o plano antes de abrir arquivo ou processo; o arquivo vem do plano, nunca do navegador.

Plano da página (phase 12): o nome (`plan`) vem do navegador na query ou no corpo, nunca é caminho e passa por um ponto
único, `UiServer.plan_context`: `validate_plan_name` antes de qualquer acesso ao disco (`PLAN_NAME_INVALID`, 400), depois a
allowlist `list_plan_names` (`PLAN_NOT_FOUND`, 404) e só então o `PlanState` daquele plano, criado sob demanda. Sem `plan` o
contexto é o da raiz (`UiServer.plan_state`), idêntico à 2.3.0. As rotas de mídia, de seleção e do modo Fonte aceitam `plan`
na query (`Route.query_optional`), e `POST /api/review/open` e `POST /api/approve` no corpo: o vínculo da página guarda o plano
(`Lease.plan`) e as demais rotas de revisão seguem o vínculo, sem receber o nome. Nenhuma rota serve a raiz no lugar do plano
pedido.

Aprovação (T6): `POST /api/approve` usa a allowlist de corpo de `Route.body_fields` (JSON só com esses campos,
cada um com 64 hexadecimais minúsculos, até 1 KiB, mais o `plan` opcional) e chama `approve_workdir_if_unchanged` para o
plano da página, que revalida o plano em disco, recusa `SOURCE_ID_CONFLICT` como a CLI e `APPROVAL_PLAN_CHANGED` (409) se
plano ou fontes não são mais os exibidos, e grava só no `approval.json` desse plano. A resposta nunca leva o caminho do
`approval.json`.

ponytail: HTTP/1.0 sem keep-alive (cada pedido abre uma conexão local), troque por HTTP/1.1 com
`Content-Length` se o custo de conexão aparecer no scrub.
ponytail: o stream não aceita `Range` (sempre recomeça em `t`, que é o contrato do player), acrescentar
se o navegador precisar de busca dentro do trecho já transmitido.
Log de diagnóstico (phase 15, decisão 6): o stderr do servidor em segundo plano é descartado por `ui start`, então toda
linha de `UiServer.log` também vai a `.tmp/ui-server.log` (`DiagnosticLog`), com teto por geração e uma geração anterior.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Iterator, Mapping
import contextlib
import ctypes
import errno
from ctypes import wintypes
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.resources
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qsl

from ..contracts import (
    EXIT_CODES,
    CliError,
    error_envelope,
    reject_duplicate_json_keys,
    serialize_envelope,
    success_envelope,
)
from ..dependencies import has_reparse_ancestor, is_regular_path
from ..integrity.approval import approve_workdir_if_unchanged
from ..render import live
from ..workdir import list_plan_names, validate_plan_name, validate_source_id, validate_workdir
from . import playback, review
from .approval import ApprovalTracker
from .instance import Instance, remove_instance, write_instance
from .limits import (
    BODY_DRAIN_MAX_BYTES,
    BODY_MAX_BYTES,
    CAPTION_BODY_MAX_BYTES,
    REQUESTS_BODY_MAX_BYTES,
    BODY_VALUE_PATTERN,
    CONTENT_SECURITY_POLICY,
    DECIMAL_PATTERN,
    HOST,
    IDLE_TIMEOUT_S,
    INSTANCE_HEADER,
    PID_HEADER,
    PRELOAD_ENV,
    QUERY_MAX_BYTES,
    QUERY_VALUE_MAX_CHARS,
    REFERRER_POLICY,
    SERVER_LOG_CEILING_BYTES,
    SERVER_LOG_LINE_MAX_BYTES,
    SERVER_LOG_NAME,
    SESSION_ACTIVE_S,
    SOURCE_ID_MAX_CHARS,
    STATE_POLL_INTERVAL_S,
    STATIC_NAME_PATTERN,
    STREAM_STALL_TIMEOUT_S,
    TOKEN_BYTES,
    TOKEN_MAX_CHARS,
    TOKEN_PATTERN,
)
from . import overview
from .caption_edit import write_caption_text
from .requests import describe_requests
from .selection import describe_selection, describe_source_selection
from .sessions import Session, SessionStore, cookie_name, read_cookie, token_invalid
from .state import PlanSnapshot, PlanState, StateReading, proxy_source_ids, unavailable_source_ids


_STATIC_ROOT = importlib.resources.files("editor.ui").joinpath("static")
_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    # Fontes da marca (Space Grotesk e JetBrains Mono, OFL), locais: a CSP `default-src 'self'` as cobre, sem CDN.
    ".ttf": "font/ttf",
    ".woff2": "font/woff2",
}
_STYLE_BLOCK = re.compile(rb"<style>(.*?)</style>", re.DOTALL)
_INVALID_HINT = b'<p>Abra a interface de novo pela CLI:</p>\n  <p class="cmd"><code>editor ui start</code></p>'
"""Orientação da tela "Sessão inválida" (`invalid.html`, T17), trocada pela do limite de sessões em `_invalid_page`."""
_SERVE_POLL_S = 0.25
_DURATION_EPSILON_S = 1e-9

_STATUS_BY_CODE = {
    "ARGUMENT_INVALID": 400,
    "UI_TOKEN_INVALID": 401,
    "UI_HOST_INVALID": 403,
    "UI_ORIGIN_INVALID": 403,
    "UI_SESSION_LIMIT": 429,
    "APPROVAL_PLAN_CHANGED": 409,
    "PLAN_CHANGED": 409,
    "OVERVIEW_FAILED": 500,
    "PLAN_NAME_INVALID": 400,
    "PLAN_NOT_FOUND": 404,
    "PLAN_INVALID": 409,
    "PLAN_REQUIRED": 409,
    "PLAYBACK_FAILED": 500,
    "FRAME_FAILED": 500,
}
"""Status HTTP por código público (spec F2, F3, F4 e F8); o que não está aqui segue o `exit_code` do erro."""

_STATUS_BY_EXIT_CODE = {
    EXIT_CODES["ARGUMENT"]: 400,
    EXIT_CODES["STATE"]: 409,
    EXIT_CODES["MEDIA"]: 409,
    EXIT_CODES["DEPENDENCY"]: 503,
    EXIT_CODES["OPERATION"]: 500,
    EXIT_CODES["INTERNAL"]: 500,
}


# --- Erros e estáticos ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Route:
    """Uma rota da allowlist: caminho exato, métodos, parâmetros de query exigidos e corpo permitido.

    `query` lista os nomes que o pedido precisa trazer (todos, sem repetição e sem outros); `body_fields`
    é `None` quando a rota não aceita corpo, ou os campos exatos do JSON aceito no POST. `query_optional` e
    `body_optional` são os nomes que o pedido pode trazer a mais (hoje só `plan`, o plano da página); o pedido sem
    eles é o da 2.3.0. `body_max_bytes` é o teto do corpo: `BODY_MAX_BYTES` em todas, salvo a lista de pedidos.
    """

    path: str
    methods: tuple[str, ...]
    handler: str
    query: tuple[str, ...] = ()
    body_fields: tuple[str, ...] | None = None
    query_optional: tuple[str, ...] = ()
    body_optional: tuple[str, ...] = ()
    body_max_bytes: int = BODY_MAX_BYTES


ROUTES = (
    Route("/", ("GET",), "_serve_index"),
    Route("/api/state", ("GET",), "_serve_state", query_optional=("plan",)),
    Route("/api/stream", ("GET",), "_serve_stream", query=("t", "res"), query_optional=("plan",)),
    Route("/api/frame", ("GET",), "_serve_frame", query=("t", "res"), query_optional=("plan",)),
    Route("/api/selection", ("GET",), "_serve_selection", query=("start", "end"), query_optional=("plan",)),
    Route("/api/source/stream", ("GET",), "_serve_source_stream", query=("source_id", "t", "res"),
          query_optional=("plan",)),
    Route("/api/source/frame", ("GET",), "_serve_source_frame", query=("source_id", "t", "res"),
          query_optional=("plan",)),
    Route("/api/source/selection", ("GET",), "_serve_source_selection", query=("source_id", "start", "end"),
          query_optional=("plan",)),
    Route("/api/source/strip", ("GET",), "_serve_source_strip", query=("source_id",), query_optional=("plan",)),
    Route("/api/source/peaks", ("GET",), "_serve_source_peaks", query=("source_id",), query_optional=("plan",)),
    Route("/api/requests/text", ("POST",), "_serve_requests_text", body_fields=("plan_sha256", "requests"),
          body_optional=("plan",), body_max_bytes=REQUESTS_BODY_MAX_BYTES),
    Route("/api/captions/text", ("POST",), "_serve_caption_text", body_fields=("plan_sha256", "index", "text"),
          body_optional=("plan",), body_max_bytes=CAPTION_BODY_MAX_BYTES),
    Route("/api/approve", ("POST",), "_serve_approve", body_fields=("plan_sha256", "sources_fingerprint"),
          body_optional=("plan",)),
    Route("/api/review/open", ("POST",), "_serve_review_open", body_fields=("plan_sha256", "sources_fingerprint", "res", "t"),
          body_optional=("plan",)),
    Route("/api/review/close", ("POST",), "_serve_review_close", body_fields=("lease",)),
    Route("/api/review/heartbeat", ("POST",), "_serve_review_heartbeat", body_fields=("lease",)),
    Route("/api/review/cancel", ("POST",), "_serve_review_cancel", body_fields=("lease", "frame")),
    Route("/api/review/video", ("GET",), "_serve_review_video", query=("lease", "frame")),
    Route("/api/review/audio", ("GET",), "_serve_review_audio", query=("lease", "t")),
    Route("/api/review/status", ("GET",), "_serve_review_status", query=("lease", "frame")),
)
"""Allowlist de rotas dinâmicas; os estáticos entram por `/static/<nome>` com a própria allowlist de nomes."""

STATIC_PREFIX = "/static/"
API_PREFIX = "/api/"


class HttpRefusal(Exception):
    """Recusa com status próprio: 404 e 405 carregam `ARGUMENT_INVALID` com status que o código não diz."""

    def __init__(self, error: CliError, status: int, headers: Mapping[str, str] | None = None) -> None:
        self.error = error
        self.status = status
        self.headers = dict(headers or {})
        super().__init__(error.code)


def _argument_error(message: str = "Os parâmetros do pedido são inválidos.") -> CliError:
    """Erro público de entrada fora da allowlist; a mensagem é fixa e nunca repete o que foi recebido."""

    return CliError(code="ARGUMENT_INVALID", message=message, exit_code=EXIT_CODES["ARGUMENT"])


def _host_invalid() -> CliError:
    """Erro público de `Host` fora de `127.0.0.1:<porta>`."""

    return CliError(
        code="UI_HOST_INVALID",
        message="O endereço de acesso não é permitido.",
        exit_code=EXIT_CODES["STATE"],
    )


def _origin_invalid() -> CliError:
    """Erro público de `Origin` estranha ou ausente no POST."""

    return CliError(
        code="UI_ORIGIN_INVALID",
        message="A origem do pedido não é permitida.",
        exit_code=EXIT_CODES["STATE"],
    )


def status_for(error: CliError) -> int:
    """Status HTTP do erro: o da tabela por código, ou o derivado do `exit_code` (500 se desconhecido)."""

    return _STATUS_BY_CODE.get(error.code) or _STATUS_BY_EXIT_CODE.get(error.exit_code, 500)


def read_static(name: str) -> tuple[bytes, str] | None:
    """Conteúdo e tipo de um estático empacotado, ou `None` se o nome não é permitido ou não existe.

    O nome passa pelo padrão sem separador de caminho e só serve arquivo regular que exista dentro de
    `ui/static/`, então nada fora dessa pasta é alcançável por entrada do navegador.
    """

    if STATIC_NAME_PATTERN.fullmatch(name) is None:
        return None
    content_type = _STATIC_TYPES.get(Path(name).suffix)
    entry = _STATIC_ROOT.joinpath(name)
    if content_type is None or not entry.is_file():
        return None
    return entry.read_bytes(), content_type


def _invalid_page(code: str = "UI_TOKEN_INVALID") -> tuple[bytes, str]:
    """Telas "Sessão inválida" e "Limite de sessões", com texto fixo e CSP pelo hash do estilo embutido.

    A tela não pode depender de estático (todo estático exige sessão) nem de estilo em linha sem
    permissão; o hash do bloco de estilo, calculado sobre o texto como o navegador o lê (quebras de
    linha normalizadas), libera só ele e mantém a CSP restritiva.
    """

    found = read_static("invalid.html")
    if found is None:
        raise CliError(code="INTERNAL_ERROR", message="Falha interna.", exit_code=EXIT_CODES["INTERNAL"])
    page = found[0]
    if code == "UI_SESSION_LIMIT":
        page = page.replace(b"Sess\xc3\xa3o inv\xc3\xa1lida", "Limite de sessões".encode("utf-8"))
        # A orientação da sessão inválida (frase e comando em linhas próprias) vira a do limite, sem comando.
        page = page.replace(
            _INVALID_HINT,
            "<p>Duas sessões estão ativas. Feche uma delas e aguarde dois minutos antes de tentar novamente.</p>".encode("utf-8"),
        )
    policy = CONTENT_SECURITY_POLICY
    match = _STYLE_BLOCK.search(page)
    if match is not None:
        text = match.group(1).replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        policy += f"; style-src 'sha256-{base64.b64encode(hashlib.sha256(text).digest()).decode('ascii')}'"
    return page, policy


# --- Entrada: query e corpo -----------------------------------------------------------------------


def parse_query(
    raw_query: str,
    names: tuple[str, ...],
    *,
    optional: tuple[str, ...] = (),
    max_chars: Mapping[str, int] | None = None,
) -> dict[str, str]:
    """Query da allowlist: os `names` (todos) mais, se vierem, os `optional`, sem repetição, não vazios e com o tamanho máximo de cada um.

    Recusa tudo o que não casar com `ARGUMENT_INVALID` sem repetir o conteúdo: query acima de 2 KiB,
    campo fora da lista, repetido, ausente, vazio ou longo demais, e escape inválido. O que o valor significa
    (o nome do plano, por exemplo) é conferido por quem usa, depois deste formato.
    """

    if len(raw_query.encode("utf-8", "replace")) > QUERY_MAX_BYTES:
        raise _argument_error()
    try:
        pairs = (
            parse_qsl(raw_query, keep_blank_values=True, strict_parsing=True, max_num_fields=len(names) + len(optional) + 1)
            if raw_query
            else []
        )
    except ValueError as error:
        raise _argument_error() from error
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys) or not set(names) <= set(keys) or not set(keys) <= {*names, *optional}:
        raise _argument_error()
    limits = {name: QUERY_VALUE_MAX_CHARS for name in (*names, *optional)} | dict(max_chars or {})
    for key, value in pairs:
        if not value or len(value) > limits[key]:
            raise _argument_error()
    return dict(pairs)


def _decimal(value: str) -> float:
    """Decimal finito sem sinal nem expoente (`t`, `start`, `end`); o intervalo é conferido contra a duração depois."""

    if DECIMAL_PATTERN.fullmatch(value) is None:
        raise _argument_error()
    return float(value)


def _resolution(value: str) -> str:
    """Resolução da allowlist do player (`full`, `1/2`, `1/3`, `1/4`)."""

    if value not in live.RESOLUTIONS:
        raise _argument_error()
    return value


# --- Servidor ---------------------------------------------------------------------------------------


def _plan_not_found() -> CliError:
    """Erro público de plano pedido pela página que não está em `list_plan_names`; a mensagem não cita caminho nem o nome recebido."""

    return CliError(
        code="PLAN_NOT_FOUND",
        message="O plano informado não existe neste trabalho.",
        exit_code=EXIT_CODES["STATE"],
    )


@dataclass(frozen=True)
class PlanContext:
    """O estado vivo de um plano que uma página pode exibir: `name` é `None` para a raiz ou o nome em `plans/`.

    É o que `UiServer.plan_context` devolve; a rota usa o `PlanState` e o `ApprovalTracker` dele (o selo e o
    `approval.json` daquele plano) e nunca os da raiz diretamente, para que o plano pedido não seja trocado pelo da raiz
    sem aviso.
    """

    name: str | None
    plan_state: PlanState
    approval: ApprovalTracker


def _plan_entry(context: PlanContext) -> dict[str, Any]:
    """Linha do seletor de planos: o nome (nulo é a raiz), o estado seguro dele (`StateReading.status` e o erro público) e,
    desde a 2.22.0 (S5), a proporção da última versão válida (`aspect_ratio`, nula sem versão válida) e a situação da
    aprovação (`approval`: `none`, `checking`, `current` ou `stale`, a mesma do selo; nunca bloqueia na leitura das fontes).
    """

    reading: StateReading = context.plan_state.read()
    snapshot = reading.snapshot
    return {
        "name": context.name,
        "state": reading.status,
        "error": reading.error,
        "aspect_ratio": snapshot.view["profile"]["aspect_ratio"] if snapshot is not None else None,
        "approval": context.approval.status(reading)["state"],
    }


LOGGED_METHODS = frozenset({"GET", "POST", "HEAD", "PUT", "DELETE", "PATCH", "OPTIONS"})
"""Métodos HTTP que `log_request` grafa como vieram; qualquer outro (o cliente escolhe a palavra) vira `?`."""


_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _create_file(path: Path, access: int, flags: int) -> int | None:
    """`CreateFileW` de uma entrada existente, com `FILE_FLAG_OPEN_REPARSE_POINT`, ou `None` se o Windows recusa.

    Camada ctypes única dos dois usos do log (a pasta presa por `_pin_directory` e a entrada do log por
    `_open_log_entry`). `OPEN_REPARSE_POINT` abre o próprio link, junction ou symlink em vez do alvo, e o atributo lido
    no handle o denuncia; o compartilhamento é leitura e escrita, sem `FILE_SHARE_DELETE`. O motivo da falha fica em
    `ctypes.get_last_error()` (`use_last_error`), que `_open_log_entry` converte em `OSError`.
    """

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    open_existing, share_read_write, open_reparse_point = 3, 0x1 | 0x2, 0x00200000
    handle = kernel32.CreateFileW(os.fspath(path), access, share_read_write, None, open_existing,
                                  flags | open_reparse_point, None)
    return None if handle in (None, wintypes.HANDLE(-1).value) else handle


def _close_handle(handle: int) -> None:
    """Fecha um handle do Windows ainda não convertido em descritor (depois da conversão o dono é o descritor)."""

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle(handle)


def _handle_information(handle: int) -> tuple[int, int] | None:
    """`(atributos, número de links)` lidos no próprio handle (`GetFileInformationByHandle`), ou `None` se a leitura falha."""

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    # BY_HANDLE_FILE_INFORMATION tem 52 bytes: atributos nos 4 primeiros e `nNumberOfLinks` nos bytes 40 a 43.
    information = ctypes.create_string_buffer(52)
    if not kernel32.GetFileInformationByHandle(handle, information):
        return None
    return int.from_bytes(information.raw[:4], "little"), int.from_bytes(information.raw[40:44], "little")


@contextlib.contextmanager
def _pin_directory(path: Path) -> Iterator[bool]:
    """Prende `path` (uma pasta) enquanto o bloco roda e entrega `True` só se ela é uma pasta comum, sem reparse point.

    Abre a pasta pelo handle (`_create_file` com `FILE_FLAG_BACKUP_SEMANTICS`, sem `FILE_SHARE_DELETE`): o Windows
    então recusa renomear ou apagar a pasta e qualquer ancestral enquanto o handle vive, o que impede trocá-la por
    junction depois da prova. O atributo lido no handle denuncia a pasta que já era link. Fora do Windows, abre a pasta
    com `O_DIRECTORY | O_NOFOLLOW` (link no próprio nome é recusado) e confere no descritor que é pasta. Se a pasta não
    abre, entrega `False`.

    ponytail: o handle só prende o que existe quando o bloco abre e dura a gravação de uma linha; a prova dos ancestrais
    (`has_reparse_ancestor`) tem de rodar dentro do bloco, depois do handle, para valer; o `CreateFileW` resolve o
    caminho inteiro e, se um ancestral do trabalho virou junction antes do pin, a abertura segue esse ancestral até uma
    pasta de fora; nada é gravado porque `has_reparse_ancestor` recusa logo depois, e o caso está fora do modelo de
    SEC-01 (que cobre `.tmp`); fechar isso exige abrir cada componente relativo ao handle do anterior (`NtCreateFile`),
    a fazer se o trabalho puder ficar sob pasta controlada por terceiros.
    ponytail: fora do Windows o descritor não impede renomear a pasta, então trocar `.tmp` por link entre a prova e a
    gravação de uma linha não é barrado; a entrada do log continua aberta com `O_NOFOLLOW`, e o risco é o dono do trabalho
    contra si mesmo; abrir as entradas relativas ao descritor (`dir_fd`) se o trabalho puder ficar sob pasta de terceiros.
    """

    if os.name != "nt":
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            yield False
            return
        try:
            yield stat.S_ISDIR(os.fstat(descriptor).st_mode)
        finally:
            os.close(descriptor)
        return
    file_list_directory, backup_semantics = 0x1, 0x02000000
    handle = _create_file(path, file_list_directory, backup_semantics)
    if handle is None:
        yield False
        return
    try:
        information = _handle_information(handle)
        yield information is not None and not information[0] & _FILE_ATTRIBUTE_REPARSE_POINT
    finally:
        _close_handle(handle)


class _UnsafeLogEntry(OSError):
    """A entrada do log existe, mas não é arquivo regular com um só link; quem abre descarta a linha."""


def _open_log_entry(path: Path) -> int:
    """Abre o log existente para acrescentar e devolve o descritor do CRT, sem nunca seguir link.

    Abre a própria entrada de nome (`_create_file`, `FILE_FLAG_OPEN_REPARSE_POINT`, só `FILE_APPEND_DATA`, então toda
    escrita vai ao fim) e confere no handle, não no nome, que não é reparse point (symlink ou junction), nem pasta, e
    que `nNumberOfLinks == 1` (hardlink). Nome ausente levanta `FileNotFoundError`; entrada insegura, `_UnsafeLogEntry`.
    Como a abertura não segue link, o handle nunca tem nome fora de `.tmp`. No hardlink o inode de fora é alcançado (o
    handle o abre antes de conferir `nNumberOfLinks`) e é recusado sem escrita. Os demais `OSError` (acesso negado,
    violação de compartilhamento) propagam e `DiagnosticLog.write` os descarta junto com a linha.
    Depois de `open_osfhandle` o dono do handle é o descritor (fechado por `os.close`); antes disso, `_close_handle`.
    Fora do Windows: `O_APPEND | O_NOFOLLOW` (link no nome falha com `ELOOP`) e a mesma conferência no descritor.
    """

    if os.name != "nt":
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise _UnsafeLogEntry("entrada do log é link") from error
            raise
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(descriptor)
            raise _UnsafeLogEntry("entrada do log não é arquivo regular com um só link")
        return descriptor

    import msvcrt

    file_append_data = 0x4
    handle = _create_file(path, file_append_data, 0)
    if handle is None:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        information = _handle_information(handle)
        if (information is None or information[0] & (_FILE_ATTRIBUTE_REPARSE_POINT | _FILE_ATTRIBUTE_DIRECTORY)
                or information[1] != 1):
            raise _UnsafeLogEntry("entrada do log não é arquivo regular com um só link")
        return msvcrt.open_osfhandle(handle, os.O_APPEND | os.O_WRONLY | os.O_BINARY)
    except BaseException:
        _close_handle(handle)
        raise


class DiagnosticLog:
    """Log de diagnóstico do servidor em `.tmp/ui-server.log`, com teto e rotação simples; `write` nunca levanta.

    Responsabilidade: dar destino durável às linhas seguras do servidor (etapa, código de saída e motivo da janela
    interrompida), já que o stderr do servidor em segundo plano é descartado. Quem escreve garante que a linha não tem
    caminho, token nem dado pessoal; aqui só se limita o tamanho (`SERVER_LOG_LINE_MAX_BYTES`).

    Rotação: se a linha não cabe no teto da geração atual, ela substitui a anterior (`<nome>.1`, via `os.replace`) e a
    gravação recomeça num arquivo novo, então o total em disco não passa de duas vezes `ceiling`. Uma única trava
    serializa gravação e rotação entre as threads do servidor.

    Segurança (SEC-01, D6): nada é criado, renomeado nem apagado fora de `.tmp` do trabalho e a abertura do log não
    segue link. Cada gravação roda com `.tmp` preso por handle (`_pin_directory`): o Windows recusa trocá-lo por
    junction enquanto o handle vive, então a prova feita dentro do bloco (`has_reparse_ancestor`, `is_regular_path`,
    nomes sem link nem hardlink) vale até o fim da gravação, inclusive para o `os.replace` da rotação e para a criação
    do log. Se `.tmp` já era junction antes do handle, o atributo do handle o denuncia e nada é feito. Qualquer dúvida
    descarta a linha: o servidor segue servindo. Ressalva: um ancestral do trabalho que virou junction antes do pin é
    seguido pela abertura da pasta, e nada é gravado porque `has_reparse_ancestor` recusa (ponytail de `_pin_directory`).

    Dentro de `.tmp` os nomes são provados e, ainda assim, podem mudar entre a prova e o uso: o `os.replace` e o
    `os.rename` operam sobre a entrada de nome, nunca sobre o alvo de um link (um link posto no lugar do `.1` é
    substituído como entrada; um link posto no lugar do log vai para o `.1`), e o log é aberto por `_open_log_entry`,
    que abre a própria entrada sem seguir reparse point e confere no handle (não no nome) que é arquivo regular com
    `nNumberOfLinks == 1`; a troca por symlink, junction ou hardlink é recusada na abertura e o handle nunca tem nome fora
    de `.tmp` (no hardlink o inode de fora é alcançado e recusado sem escrita).

    Criação do log: um arquivo vazio de nome aleatório (`<nome>.<hex>.new`, `O_EXCL`) é renomeado para o nome do log com
    `os.rename`, que falha se o nome está ocupado e não segue link (`O_CREAT` sobre symlink pendente criaria o alvo
    fora do trabalho). Não há hardlink, então volume sem hardlink (exFAT) funciona e o `.new` não deixa `nlink=2`.

    ponytail: `.tmp` ausente descarta a linha (o `ui start` o cria antes de subir o servidor); a troca do log por
    hardlink ou pelo `.1` entre a prova e o `os.replace` move esse arquivo para `.1` sem alterá-lo, perde-se só o próprio
    log (o `.1` com `st_nlink != 1` passa a ser recusado e a rotação seguinte descarta a linha até alguém apagar o
    `.1`), e exigiria um escritor hostil já dentro de `.tmp`, fora do modelo de SEC-01; um `.new` pode sobrar se a
    queda do processo ocorrer entre a criação e o `os.rename` (inofensivo, só o próprio nome em `.tmp`).
    """

    def __init__(self, root: Path, *, ceiling: int = SERVER_LOG_CEILING_BYTES) -> None:
        self._directory = root / ".tmp"
        self._path = self._directory / SERVER_LOG_NAME
        self._previous = self._directory / f"{SERVER_LOG_NAME}.1"
        self._ceiling = ceiling
        self._lock = threading.Lock()

    def write(self, line: str) -> None:
        """Acrescenta `line` (com data UTC) ao log, rotacionando antes se ela não coubesse; descarta em silêncio se inseguro."""

        try:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            # O corte é por bytes, mas em fronteira de caractere: `ignore` descarta a sequência UTF-8 partida no fim.
            cut = f"{stamp} {line}".encode("utf-8", "replace")[:SERVER_LOG_LINE_MAX_BYTES - 1]
            data = cut.decode("utf-8", "ignore").encode("utf-8") + b"\n"
            with self._lock:
                self._append(data)
        except Exception:  # noqa: BLE001 - o diagnóstico nunca pode afetar o servidor
            pass

    def _append(self, data: bytes) -> None:
        """Prende `.tmp`, prova o destino, rotaciona se preciso e grava `data`; chamado sob a trava."""

        with _pin_directory(self._directory) as pinned:
            if not pinned or has_reparse_ancestor(self._directory) or not is_regular_path(self._directory, directory=True):
                return
            self._append_pinned(data)

    def _append_pinned(self, data: bytes) -> None:
        """Parte de `_append` que roda com `.tmp` preso e provado."""

        for path in (self._path, self._previous):
            # Nome ocupado por link, junction, pasta, hardlink ou qualquer não regular: não se grava nem se apaga.
            if os.path.lexists(path) and (not is_regular_path(path) or os.lstat(path).st_nlink != 1):
                return
        size = os.lstat(self._path).st_size if os.path.lexists(self._path) else 0
        if size and size + len(data) > self._ceiling:
            os.replace(self._path, self._previous)
        try:
            descriptor = _open_log_entry(self._path)
        except FileNotFoundError:
            probe = self._directory / f"{SERVER_LOG_NAME}.{secrets.token_hex(8)}.new"
            os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600))
            try:
                os.rename(probe, self._path)
            except OSError:
                # Nome ocupado entre a prova e agora (ou rename recusado): remove só o próprio `.new`, sem tocar o resto.
                try:
                    os.unlink(probe)
                except OSError:
                    pass
                return
            try:
                descriptor = _open_log_entry(self._path)
            except _UnsafeLogEntry:
                return
        except _UnsafeLogEntry:
            return
        try:
            os.write(descriptor, data)
        finally:
            os.close(descriptor)


class UiServer(ThreadingHTTPServer):
    """Servidor da interface de um trabalho: token, sessões, estado do plano e prazo de inatividade.

    `run()` bloqueia até o encerramento (prazo de inatividade ou `close()` de outra thread) e libera tudo
    ao sair: sessões, FFmpeg filhos e vigia do plano. Os parâmetros de prazo e relógio existem para o
    teste reduzi-los; o padrão é o da spec. `preload` liga a pré-carga do episódio inteiro (phase 9, passo 5): sem valor
    explícito ela fica ligada, salvo `EDITOR_UI_PRELOAD=0` no ambiente (`PRELOAD_ENV`, interna: medição isolada e teste de
    outro comportamento, que não pode ver janelas que ninguém pediu).
    """

    daemon_threads = True
    # Windows: SO_REUSEADDR deixaria outro processo escutar a mesma porta ao mesmo tempo.
    allow_reuse_address = False
    # Fila do `listen`. O padrão do `socketserver` é 5: o Windows absorve a rajada acima disso, mas o macOS recusa a
    # conexão excedente com reset, e a página abre vídeo, áudio, scrub e estado em paralelo (a rajada de áudio do A17
    # tem 9). A thread por pedido continua sendo o limite real de concorrência; isto só evita o reset na chegada.
    request_queue_size = 64

    def __init__(
        self,
        root: Path,
        *,
        token: str | None = None,
        instance_id: str | None = None,
        idle_timeout_s: float = IDLE_TIMEOUT_S,
        session_active_s: float = SESSION_ACTIVE_S,
        poll_interval_s: float = STATE_POLL_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] | None = None,
        preload: bool | None = None,
    ) -> None:
        super().__init__((HOST, 0), UiRequestHandler)
        self.root = root
        self.port: int = self.server_address[1]
        self.token = token or secrets.token_urlsafe(TOKEN_BYTES)
        self.instance_id = instance_id or secrets.token_hex(16)
        self.cookie = cookie_name(self.port)
        self.idle_timeout_s = idle_timeout_s
        self._poll_interval_s = poll_interval_s
        # `plan_state` é o plano da raiz; os de `plans/<nome>/` entram em `_contexts` sob demanda (`plan_context`).
        self.plan_state = PlanState(root, poll_interval_s=poll_interval_s, on_valid=self._protect_sources)
        self.approval = ApprovalTracker(root)
        self._root_context = PlanContext(None, self.plan_state, self.approval)
        self._contexts: dict[str, PlanContext] = {}
        self._contexts_lock = threading.Lock()
        # Uma gravação de legenda por plano de cada vez (P7); a chave é o nome do plano (`None` é a raiz).
        self._plan_write_locks: dict[str | None, threading.Lock] = {}
        if preload is None:
            preload = os.environ.get(PRELOAD_ENV) != "0"
        self.review = review.ReviewManager(root, current=self.plan_state.require_review_snapshot,
                                           current_of=self.review_snapshot, clock=clock,
                                           preload=preload, log=lambda line: self.log(line))
        self.sessions = SessionStore(active_s=session_active_s, clock=clock, on_discard=self.review.discard_session)
        self._clock = clock
        self._last_activity = clock()
        if log is None:
            # Sem `log` explícito (o servidor real): stderr, útil em primeiro plano, e o arquivo, que sobrevive ao descarte.
            diagnostic = DiagnosticLog(root)

            def log(line: str) -> None:
                print(line, file=sys.stderr, flush=True)
                diagnostic.write(line)
        self._log = log
        self._stopped = threading.Event()
        self._serving = False
        self._closed = False
        self._close_lock = threading.Lock()

    def server_bind(self) -> None:
        """Liga o socket sem a resolução reversa de nome do `HTTPServer` (lenta no Windows e inútil em loopback)."""

        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port

    def _protect_sources(self, snapshot: PlanSnapshot) -> None:
        """Cessão durável das fontes de qualquer plano validado, antes de a vigia publicá-lo (`review.protect_validated_sources`)."""

        review.protect_validated_sources(self.root, snapshot.validation["sources"])

    def plan_context(self, name: str | None) -> PlanContext:
        """Ponto único que resolve o plano de um pedido: a raiz (`None`) ou um plano de `plans/` já listado.

        Um nome vindo do navegador só chega ao disco depois de `validate_plan_name` (`PLAN_NAME_INVALID`, 400) e só vale se
        estiver em `list_plan_names` (`PLAN_NOT_FOUND`, 404; `plans/` inseguro é `WORKDIR_INVALID`). Nome inválido nunca cria
        `PlanState`, pasta nem processo. A raiz não olha `plans/`, então ela continua servida mesmo com `plans/` inseguro.
        """

        if name is None:
            return self._root_context
        validate_plan_name(name)
        if name not in list_plan_names(self.root):
            raise _plan_not_found()
        return self._context_of(name)

    def review_snapshot(self, name: str) -> PlanSnapshot:
        """Versão vigente (atual e estável) de um plano de `plans/`, para o gerenciador da revisão conferir o vínculo da página.

        Só lê o contexto que o servidor já acompanha, sem criá-lo: plano que saiu de `plans/` (o contexto é descartado na
        listagem) ou ainda não visto é `PLAN_INVALID`, e a página recarrega. Plano inválido ou em validação levanta o erro
        dele, então não há revisão de plano quebrado.
        """

        with self._contexts_lock:
            context = self._contexts.get(name)
        if context is None:
            raise CliError(code="PLAN_INVALID", message="O plano mudou. Recarregue a revisão.", exit_code=EXIT_CODES["STATE"])
        return context.plan_state.require_review_snapshot()

    def plan_listing(self) -> tuple[list[PlanContext], dict[str, str] | None]:
        """A raiz e cada plano de `plans/`, nessa ordem, para o seletor da página; e a recusa segura de `plans/`, se houver.

        `plans/` inseguro (link, tipo especial ou planos demais) devolve só a raiz e o erro público dele. Os planos que
        saíram da lista perdem o contexto (a vigia deles para), então um plano apagado não fica sendo validado.

        ponytail: um `PlanState` (e uma thread de vigia) por plano listado, até os 100 de `MAX_PLANS`, validados já na
        primeira consulta do seletor; trocar por validação sob demanda se trabalhos com dezenas de planos pesarem.
        """

        failure: dict[str, str] | None = None
        try:
            names = list_plan_names(self.root)
        except CliError as error:
            names, failure = [], {"code": error.code, "message": error.message}
        contexts = [self._root_context, *(self._context_of(name) for name in names)]
        with self._contexts_lock:
            for gone in [name for name in self._contexts if name not in names]:
                self._contexts.pop(gone).plan_state.stop()
        return contexts, failure

    def _context_of(self, name: str) -> PlanContext:
        """O contexto de um plano listado, criado e com a vigia ligada na primeira vez (já validado por quem chama)."""

        with self._contexts_lock:
            context = self._contexts.get(name)
            if context is None:
                if self._closed:
                    raise CliError(code="INTERNAL_ERROR", message="Falha interna.", exit_code=EXIT_CODES["INTERNAL"])
                try:
                    state = PlanState(self.root, plan_name=name, poll_interval_s=self._poll_interval_s,
                                      on_valid=self._protect_sources)
                    approval = ApprovalTracker(self.root, name)
                except CliError as error:
                    # O plano saiu entre a listagem e agora: a mesma recusa, sem a mensagem do `--plan` da CLI.
                    raise _plan_not_found() if error.code == "PLAN_NOT_FOUND" else error
                state.start()
                context = self._contexts[name] = PlanContext(name, state, approval)
            return context

    def plan_write_lock(self, name: str | None) -> threading.Lock:
        """Trava das gravações do plano `name` (a raiz com `None`): duas edições de legenda do mesmo plano nunca se cruzam."""

        with self._contexts_lock:
            return self._plan_write_locks.setdefault(name, threading.Lock())

    def log(self, line: str) -> None:
        """Registra uma linha segura de log (o chamador nunca passa query, cookie nem token)."""

        self._log(line)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Falha não tratada ao atender um pedido: o padrão imprime o traceback, aqui só entra texto fixo."""

        self.log("ui: erro ao atender pedido")

    def touch(self) -> None:
        """Marca atividade autenticada, que adia o encerramento por inatividade."""

        self._last_activity = self._clock()

    def run(self) -> None:
        """Atende pedidos até o encerramento e libera os recursos; bloqueia a thread chamadora."""

        self.plan_state.start()
        threading.Thread(target=self._watch_idle, name="editor-ui-idle", daemon=True).start()
        self.log(f"ui: escutando em {HOST}:{self.port}")
        try:
            self._serving = True
            self.serve_forever(poll_interval=_SERVE_POLL_S)
        finally:
            self._serving = False
            self.close()

    def _watch_idle(self) -> None:
        """Encerra o servidor quando passa o prazo sem pedido autenticado (suposição 9)."""

        interval = min(1.0, max(0.05, self.idle_timeout_s / 4))
        while not self._stopped.wait(interval):
            try:
                self.review.expire()
                self.review.invalidate_stale()
            except (CliError, OSError):
                self.log("ui: descarte de revisão recusado por segurança")
            if self._clock() - self._last_activity >= self.idle_timeout_s:
                self.log("ui: encerrando por inatividade")
                self.close()
                return

    def close(self) -> None:
        """Para de atender e encerra sessões, FFmpeg filhos e a vigia do plano; seguro de qualquer thread e repetível."""

        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._stopped.set()
        self.plan_state.stop()
        with self._contexts_lock:
            for context in self._contexts.values():
                context.plan_state.stop()
        if self._serving:
            self.shutdown()
        self.server_close()
        self.sessions.close_all()
        self.review.shutdown()


class _ChunkedWindow:
    """Resposta `chunked` da janela do cursor, entregue enquanto o FFmpeg codifica (sink de `ReviewManager.video`).

    `start` envia os cabeçalhos e o primeiro bloco (inicialização mais primeiro fragmento); `write` envia cada bloco
    seguinte; `finish`, chamado só depois de a janela ser validada e publicada, envia o terminador que o navegador usa
    para saber que a resposta terminou de verdade. Sem terminador (falha, abandono, cliente HTTP/1.0 nunca usa esta
    classe) o navegador vê uma resposta incompleta e descarta o trecho recebido.

    A linha de status vai como `HTTP/1.1` só nesta resposta (o servidor é HTTP/1.0, onde não existe `chunked`) e com
    `Connection: close`, então a conexão fecha ao fim do pedido como nas demais. Erro de escrita (o navegador fechou) nunca
    sobe ao job: marca `broken`, e quem encerra o FFmpeg sem outro interessado é a vigia de conexão da revisão.
    """

    def __init__(self, handler: "UiRequestHandler") -> None:
        self._handler = handler
        self.started = False
        self.broken = False

    def start(self, first: int, end: int, rate: Fraction, codec: str, head: bytes) -> None:
        """Cabeçalhos e primeiro bloco; `started` vale desde antes da escrita, pois uma resposta já começada não admite JSON de erro."""
        handler = self._handler
        self.started = True
        try:
            handler.protocol_version = "HTTP/1.1"
            handler.close_connection = True
            handler.send_response(200)
            handler.send_header("Content-Type", "video/mp4")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.send_header("Connection", "close")
            handler.send_header("X-Editor-First-Frame", str(first))
            handler.send_header("X-Editor-End-Frame", str(end))
            handler.send_header("X-Editor-Rate", str(rate))
            handler.send_header("X-Editor-Cache", "miss")
            handler.send_header("X-Editor-Codec", codec)
            handler._send_security_headers()
            handler.end_headers()
        except OSError:
            self.broken = True
            return
        self.write(head)

    def write(self, data: bytes) -> None:
        """Um bloco `chunked`; depois de uma falha de escrita não escreve mais nada."""
        if self.broken or not data:
            return
        try:
            self._handler.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
            self._handler.server.touch()
        except OSError:
            self.broken = True

    def finish(self) -> None:
        """Terminador `chunked`: a janela chegou inteira, validada e publicada."""
        if self.broken:
            return
        try:
            self._handler.wfile.write(b"0\r\n\r\n")
        except OSError:
            self.broken = True


class UiRequestHandler(BaseHTTPRequestHandler):
    """Um pedido: aplica a ordem de checagens do módulo e despacha para a rota, com respostas seguras."""

    server: UiServer
    # HTTP/1.0: sem keep-alive e com o stream delimitado pelo fechamento da conexão.
    protocol_version = "HTTP/1.0"
    # Também é o prazo de escrita: cliente que para de consumir o stream por 30 s encerra o FFmpeg.
    timeout = STREAM_STALL_TIMEOUT_S

    _log_path = "(desconhecida)"
    _body_consumed = False
    _session: Session | None = None

    # --- Log e erros de protocolo ---

    def version_string(self) -> str:
        """Identifica só o produto: nada da versão do Python no cabeçalho `Server`."""

        return "editor-ui"

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        """Registra método, rota casada e status; a linha do pedido (com a query e o token) nunca entra."""

        # O método vem do cliente (o caminho 501 aceita qualquer palavra, com caracteres de controle): só os conhecidos entram.
        method = self.command if self.command in LOGGED_METHODS else "?"
        self.server.log(f"ui: {method} {self._log_path} {code}")

    def log_error(self, format: str, *args: Any) -> None:
        """Erro de protocolo do `http.server`: os argumentos citam a linha do pedido, então só entra texto fixo."""

        self.server.log("ui: erro de protocolo")

    def log_message(self, format: str, *args: Any) -> None:
        """Mensagens genéricas do `http.server` não carregam dado do pedido nesta classe e não são registradas."""

    def send_error(self, code: Any, message: str | None = None, explain: str | None = None) -> None:
        """Erro de protocolo no envelope padrão (o `http.server` responderia HTML com a mensagem recebida).

        Método sem `do_*` (PUT, DELETE, OPTIONS, HEAD...) chega aqui como 501 e vira 405 com `Allow`.
        """

        status = 405 if code == HTTPStatus.NOT_IMPLEMENTED else int(code)
        headers = {"Allow": "GET, POST"} if status == 405 else None
        text = "Método não permitido." if status == 405 else "Pedido inválido."
        try:
            self._send_json(status, error_envelope(_argument_error(text)), headers)
        except OSError:
            pass
        self.close_connection = True

    # --- Escrita de respostas ---

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        headers: Mapping[str, str] | None = None,
        policy: str = CONTENT_SECURITY_POLICY,
    ) -> None:
        """Resposta completa com os cabeçalhos de segurança de toda resposta."""

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers(policy)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_security_headers(self, policy: str = CONTENT_SECURITY_POLICY) -> None:
        """CSP, `nosniff`, `Referrer-Policy`, sem cache e a identidade e o pid da instância, em toda resposta."""

        self.send_header("Content-Security-Policy", policy)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", REFERRER_POLICY)
        self.send_header("Cache-Control", "no-store")
        self.send_header(INSTANCE_HEADER, self.server.instance_id)
        self.send_header(PID_HEADER, str(os.getpid()))

    def _send_json(self, status: int, envelope: Mapping[str, Any], headers: Mapping[str, str] | None = None) -> None:
        """Resposta JSON no envelope padrão, UTF-8 e com tamanho conhecido."""

        self._send(
            status,
            serialize_envelope(envelope).encode("utf-8"),
            "application/json; charset=utf-8",
            headers=headers,
        )

    def _drain_body(self) -> None:
        """Lê (até um teto) o corpo que será recusado, para fechar a conexão sem RST sobre a resposta.

        Corpo de tamanho desconhecido (`Transfer-Encoding`) ou acima do teto não é lido.
        """

        if self._body_consumed:
            return
        self._body_consumed = True
        raw = self.headers.get("Content-Length")
        if raw is None or not raw.isascii() or not raw.isdigit() or len(raw) > 12:
            return
        length = min(int(raw), BODY_DRAIN_MAX_BYTES)
        if length:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _send_error(self, path: str, error: CliError, status: int | None = None, headers: Mapping[str, str] | None = None) -> None:
        """Responde navegação sem sessão ou acima do limite com página segura; APIs recebem o envelope JSON."""

        self._drain_body()
        status = status if status is not None else status_for(error)
        if status >= 500:
            # A linha de acesso só diz "500": aqui fica a causa, só por código e tipo (a mensagem e o encadeamento podem ter
            # caminho do disco), na rota registrada, sem query. Foi o que faltou para o áudio 500 do S04E53 (2026-11-29).
            cause = error.__cause__ or error.__context__
            self.server.log(f"ui: falha em {self._log_path}: {error.code}"
                            + (f" ({type(cause).__name__})" if cause is not None else ""))
        if error.code in {"UI_TOKEN_INVALID", "UI_SESSION_LIMIT"} and not path.startswith(API_PREFIX):
            page, policy = _invalid_page(error.code)
            # A tela não traz o código no corpo; o cabeçalho o deixa legível a quem chama por script.
            self._send(
                status,
                page,
                "text/html; charset=utf-8",
                headers={**(headers or {}), "X-Editor-Error": error.code},
                policy=policy,
            )
        else:
            self._send_json(status, error_envelope(error), headers)

    # --- Despacho ---

    def do_GET(self) -> None:
        """Método GET da allowlist: segue a ordem de checagens de `_dispatch`."""

        self._dispatch("GET")

    def do_POST(self) -> None:
        """POST de aprovação ou revisão permitido em `ROUTES`: exige `Origin` própria e segue `_dispatch`."""

        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        """Aplica as checagens na ordem do módulo e chama a rota; qualquer falha vira resposta segura."""

        path = "/"
        try:
            if not self.path.startswith("/"):
                raise _argument_error()
            path, _, raw_query = self.path.partition("?")
            self._check_host()
            if method == "GET" and path == "/" and raw_query:
                self._log_path = "/"
                self._login(raw_query)
                return
            self._session = self.server.sessions.authenticate(
                read_cookie(self.headers.get("Cookie"), self.server.cookie)
            )
            self.server.touch()
            self._check_origin(method)
            route = self._find_route(path, method)
            if route is None:
                self._log_path = STATIC_PREFIX
                self._serve_static(path[len(STATIC_PREFIX):], raw_query)
            else:
                self._log_path = route.path
                self._check_no_unexpected_body(route)
                getattr(self, route.handler)(route, raw_query)
        except HttpRefusal as refusal:
            self._send_error(path, refusal.error, refusal.status, refusal.headers)
        except CliError as error:
            self._send_error(path, error)
        except OSError:
            # Cliente que fechou a conexão ou estourou o prazo de leitura ou escrita: não há a quem responder.
            self.close_connection = True
        except Exception as error:
            self.server.log(f"ui: erro interno ({type(error).__name__})")
            self._send_error(
                path,
                CliError(code="INTERNAL_ERROR", message="Falha interna.", exit_code=EXIT_CODES["INTERNAL"]),
            )

    def _check_host(self) -> None:
        """`Host` exatamente igual a `127.0.0.1:<porta>`, uma única vez (defesa contra DNS rebinding)."""

        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() != f"{HOST}:{self.server.port}":
            raise _host_invalid()

    def _check_origin(self, method: str) -> None:
        """`Origin`, quando presente, é a origem própria; o POST exige a presença (nenhum CORS)."""

        origins = self.headers.get_all("Origin", [])
        if len(origins) > 1 or (origins and origins[0] != f"http://{HOST}:{self.server.port}"):
            raise _origin_invalid()
        if method == "POST" and not origins:
            raise _origin_invalid()

    def _login(self, raw_query: str) -> None:
        """`GET /?token=`: confere o token, abre (ou reaproveita) a sessão, entrega o cookie e tira o token do endereço."""

        token = parse_query(raw_query, ("token",), max_chars={"token": TOKEN_MAX_CHARS})["token"]
        if TOKEN_PATTERN.fullmatch(token) is None or not hmac.compare_digest(
            token.encode("utf-8"), self.server.token.encode("ascii")
        ):
            raise token_invalid()
        self._check_origin("GET")
        headers = {"Location": "/"}
        try:
            # O mesmo navegador reabrindo a URL mantém a sessão (e não gasta uma das duas vagas).
            self.server.sessions.authenticate(read_cookie(self.headers.get("Cookie"), self.server.cookie))
        except CliError:
            session = self.server.sessions.open()
            headers["Set-Cookie"] = (
                f"{self.server.cookie}={session.identifier}; HttpOnly; SameSite=Strict; Path=/"
            )
        self.server.touch()
        self.send_response(302)
        self.send_header("Content-Length", "0")
        for name, value in headers.items():
            self.send_header(name, value)
        self._send_security_headers()
        self.end_headers()

    def _find_route(self, path: str, method: str) -> Route | None:
        """Rota da allowlist pelo caminho exato; `None` para o prefixo de estáticos, 404 e 405 para o resto."""

        for route in ROUTES:
            if route.path == path:
                if method not in route.methods:
                    raise HttpRefusal(
                        _argument_error("Método não permitido."), 405, {"Allow": ", ".join(route.methods)}
                    )
                return route
        if path.startswith(STATIC_PREFIX):
            if method != "GET":
                raise HttpRefusal(_argument_error("Método não permitido."), 405, {"Allow": "GET"})
            return None
        raise HttpRefusal(_argument_error("Rota não encontrada."), 404)

    def _check_no_unexpected_body(self, route: Route) -> None:
        """Recusa corpo em rota que não o aceita (e `Transfer-Encoding`, que não é suportado)."""

        if self.headers.get("Transfer-Encoding") is not None:
            raise _argument_error()
        raw = self.headers.get("Content-Length")
        if route.body_fields is None and raw not in (None, "0"):
            raise _argument_error()

    def _read_json_object(self, route: Route) -> dict[str, Any]:
        """Lê o corpo JSON da rota: `Content-Length` decimal até `route.body_max_bytes`, UTF-8, objeto sem chave repetida.

        Fonte única da leitura do corpo das rotas POST; os valores de cada campo são validados por quem chama. A recusa é
        sempre `ARGUMENT_INVALID`, sem repetir o corpo.
        """

        raw = self.headers.get("Content-Length")
        if (
            route.body_fields is None
            or raw is None
            or not raw.isascii()
            or not raw.isdigit()
            or not 0 < int(raw) <= route.body_max_bytes
        ):
            raise _argument_error()
        content = self.rfile.read(int(raw))
        self._body_consumed = True
        try:
            body = json.loads(content.decode("utf-8"), object_pairs_hook=reject_duplicate_json_keys)
        except (UnicodeError, ValueError) as error:
            raise _argument_error() from error
        if not isinstance(body, dict):
            raise _argument_error()
        return body

    def read_json_body(self, route: Route) -> dict[str, str]:
        """Corpo JSON da rota: objeto com os campos de `route.body_fields`, cada um com 64 hexadecimais, até 1 KiB.

        Os campos de `route.body_optional` (o `plan`) podem vir a mais, como texto não vazio (o tamanho cabe ao teto do corpo); o que o nome
        significa é de `UiServer.plan_context`, não daqui. Usada pela aprovação (`_serve_approve`); a recusa é sempre
        `ARGUMENT_INVALID`, sem repetir o corpo.
        """

        body = self._read_json_object(route)
        if (
            not set(route.body_fields) <= set(body) <= {*route.body_fields, *route.body_optional}
            or any(
                not isinstance(value, str)
                or (not value if name in route.body_optional else BODY_VALUE_PATTERN.fullmatch(value) is None)
                for name, value in body.items()
            )
        ):
            raise _argument_error()
        return body

    # --- Rotas ---

    def _query_context(self, route: Route, raw_query: str, *, max_chars: Mapping[str, int] | None = None
                       ) -> tuple[dict[str, str], PlanContext]:
        """Query da rota e o plano que ela pede (`plan`, opcional; sem ele, a raiz), resolvido antes de qualquer outra coisa.

        O nome passa por `UiServer.plan_context`: formato e allowlist antes do disco, e a rota usa o `PlanState` devolvido,
        nunca o da raiz por padrão. O que sobra da query (tempo, resolução, fonte) é validado depois, por quem chama.
        """

        params = parse_query(raw_query, route.query, optional=route.query_optional,
                             max_chars={"plan": QUERY_MAX_BYTES, **(max_chars or {})})
        return params, self.server.plan_context(params.get("plan"))

    def _body_context(self, body: Mapping[str, str]) -> PlanContext:
        """Plano do corpo (`plan`), resolvido antes de qualquer outra coisa; sem o campo, a raiz."""

        return self.server.plan_context(body.get("plan"))

    def _review_body(self, route: Route) -> dict[str, str]:
        """Lê um corpo pequeno com campos exatos (mais o `plan`, se a rota o aceita); cada rota valida os valores na borda."""
        value = self._read_json_object(route)
        required = set(route.body_fields or ())
        if (not required <= set(value) <= required | set(route.body_optional)
            or any(not isinstance(v, str) or not v or (k not in route.body_optional and len(v) > TOKEN_MAX_CHARS)
                   for k, v in value.items())):
            raise _argument_error()
        return value

    def _review_lease(self, value: str, *, current: bool = True) -> review.Lease:
        """Confere formato e posse do vínculo sem aceitar caminhos fornecidos pelo cliente."""
        if TOKEN_PATTERN.fullmatch(value) is None:
            raise _argument_error()
        assert self._session is not None
        lease = self.server.review.get(self._session, value)
        if current:
            self.server.review.require_current(lease)
        return lease

    def _serve_review_open(self, route: Route, raw_query: str) -> None:
        """Abre vínculo por página para a versão exibida e devolve sua grade exata."""
        parse_query(raw_query, route.query)
        body = self._review_body(route)
        context = self._body_context(body)
        if any(BODY_VALUE_PATTERN.fullmatch(body[name]) is None for name in ("plan_sha256", "sources_fingerprint")):
            raise _argument_error()
        resolution = _resolution(body["res"])
        start = _decimal(body["t"])
        # Plano quebrado, em validação ou que mudou não abre revisão: a vigente do plano da página é a única que vale.
        snapshot = context.plan_state.require_review_snapshot()
        if snapshot.plan_sha256 != body["plan_sha256"] or snapshot.sources_fingerprint != body["sources_fingerprint"]:
            raise CliError(code="APPROVAL_PLAN_CHANGED", message="A versão exibida mudou. Recarregue a interface.",
                           exit_code=EXIT_CODES["STATE"])
        assert self._session is not None
        data = self.server.review.open(self._session, snapshot, resolution, start, plan=context.name)
        self._send_json(200, success_envelope("ui review open", data))

    def _serve_review_close(self, route: Route, raw_query: str) -> None:
        """Libera explicitamente o vínculo de uma página."""
        parse_query(raw_query, route.query)
        body = self._review_body(route)
        if TOKEN_PATTERN.fullmatch(body["lease"]) is None:
            raise _argument_error()
        assert self._session is not None
        self.server.review.close(self._session, body["lease"])
        self._send_json(200, success_envelope("ui review close", {"closed": True}))

    def _serve_review_heartbeat(self, route: Route, raw_query: str) -> None:
        """Renova apenas o vínculo desta página, inclusive durante pausa."""
        parse_query(raw_query, route.query)
        body = self._review_body(route)
        self._review_lease(body["lease"])
        self._send_json(200, success_envelope("ui review heartbeat", {"active": True}))

    def _serve_review_cancel(self, route: Route, raw_query: str) -> None:
        """Libera uma antecipação da página sem cancelar um job adotado por outra."""
        parse_query(raw_query, route.query)
        body = self._review_body(route)
        lease = self._review_lease(body["lease"], current=False)
        if not body["frame"].isascii() or not body["frame"].isdigit() or len(body["frame"]) > 16:
            raise _argument_error()
        self.server.review.cancel_ahead(lease, int(body["frame"]))
        self._send_json(200, success_envelope("ui review cancel", {"cancelled": True}))

    def _client_gone(self) -> bool:
        """O navegador fechou ou abortou a conexão deste pedido?

        Conferida por outra thread (a vigia da janela em preparo) enquanto esta aguarda o FFmpeg, que é quando o
        servidor ainda não escreveu nada e, sozinho, só notaria o abandono ao tentar escrever. O pedido é um GET
        sem corpo e o servidor responde HTTP/1.0: depois dos cabeçalhos o navegador não envia mais nada, então um
        soquete legível só pode estar com o fim da conexão (leitura vazia) ou com a conexão derrubada (erro).
        `MSG_PEEK` não consome bytes; qualquer dado inesperado conta como cliente ainda presente.
        """
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _serve_review_video(self, route: Route, raw_query: str) -> None:
        """Entrega somente vídeo validado e publicado; pedidos repetidos reutilizam o arquivo.

        O cursor de um cliente HTTP/1.1 recebe a janela enquanto o FFmpeg codifica (`_ChunkedWindow`) e o servidor só
        encerra a resposta, com o terminador, depois da validação e da publicação; os demais pedidos recebem o arquivo
        publicado, com `Content-Length`.
        """
        if len(raw_query.encode("utf-8", "replace")) > QUERY_MAX_BYTES:
            raise _argument_error()
        try:
            keys = {key for key, _ in parse_qsl(raw_query, keep_blank_values=True, strict_parsing=True, max_num_fields=4)}
        except ValueError as error:
            raise _argument_error() from error
        names = (*route.query, "priority") if "priority" in keys else route.query
        params = parse_query(raw_query, names, max_chars={"lease": TOKEN_MAX_CHARS})
        priority = params.get("priority", "foreground")
        if priority not in ("foreground", "ahead"):
            raise _argument_error()
        lease = self._review_lease(params["lease"])
        if not params["frame"].isascii() or not params["frame"].isdigit() or len(params["frame"]) > 16:
            raise _argument_error()
        # Só o cursor de um cliente HTTP/1.1 recebe a janela enquanto ela é codificada; antecipação e HTTP/1.0 não
        # sabem terminar uma resposta `chunked`, então esperam a janela inteira, validada e com `Content-Length`.
        sink = _ChunkedWindow(self) if priority == "foreground" and self.request_version == "HTTP/1.1" else None
        try:
            # `hold`: a janela devolvida é aberta logo abaixo (`open_video`), e até lá nenhum descarte pode levá-la.
            path, first, end, rate, hit, codec = self.server.review.video(
                lease, int(params["frame"]), priority=priority, abandoned=self._client_gone, sink=sink, hold=True)
        except Exception:
            if sink is not None and sink.started:
                # A resposta já começou: sem terminador, o navegador a lê como incompleta e pede a janela de novo. A causa
                # vai ao log em `ReviewManager._render_window` (etapa e tipo da exceção, uma vez por `FAILURE_LOG_REPEAT_S`),
                # onde a etapa é conhecida; aqui o pedido só encerra a conexão.
                self.close_connection = True
                return
            raise
        if sink is not None and sink.started:
            sink.finish()
            return
        with self.server.review.open_video(lease, path) as (source, size):
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(size))
            self.send_header("X-Editor-First-Frame", str(first))
            self.send_header("X-Editor-End-Frame", str(end))
            self.send_header("X-Editor-Rate", str(rate))
            self.send_header("X-Editor-Cache", "hit" if hit else "miss")
            self.send_header("X-Editor-Codec", codec)
            self._send_security_headers()
            self.end_headers()
            while chunk := source.read(65536):
                self.wfile.write(chunk)

    def _serve_review_status(self, route: Route, raw_query: str) -> None:
        """Regiões prontas do episódio e situação da pré-carga, e o quadro do cursor da página (A2, A3 e A18).

        O vínculo precisa ser da sessão do cookie e da versão vigente (`PLAN_INVALID` 409 se o plano mudou), o quadro é
        decimal sem sinal até 16 dígitos e conferido contra a duração; nada é preparado por esta rota, que só lê o que há
        e move o cursor da fila.
        """
        params = parse_query(raw_query, route.query, max_chars={"lease": TOKEN_MAX_CHARS})
        lease = self._review_lease(params["lease"])
        if not params["frame"].isascii() or not params["frame"].isdigit() or len(params["frame"]) > 16:
            raise _argument_error()
        self._send_json(200, success_envelope("ui review status", self.server.review.status(lease, int(params["frame"]))))

    def _serve_persisted_audio(self, lease: review.Lease, frame: int, rate: Fraction) -> bool:
        """Entrega o áudio contínuo persistido do disco, sem abrir FFmpeg; falso quando o fluxo do cursor deve assumir.

        É o caminho rápido da P21: o áudio do episódio inteiro, codificado uma vez pela pré-carga desde a origem (mesmo
        normalizador e limiter da full, um priming só), sai a partir do fragmento que cobre o cursor, com um pacote de pré-roll.
        Os cabeçalhos são os do fluxo do cursor (`X-Editor-First-Frame` é o quadro pedido, o navegador o confere) mais
        `X-Editor-Audio-Origin-Frame` (0: o arquivo parte da origem do episódio, então o `timestampOffset` é `origem - priming`
        e não `quadro - priming`) e `X-Editor-Cache: hit`. Cursor depois do último pacote responde 204, como o fluxo do cursor
        sem áudio audível. A resposta tem `Content-Length`; uma queda do navegador no meio só encerra o envio.

        ponytail: a resposta vai do cursor até o fim do arquivo (cerca de 10 a 13 MB num episódio de 8 a 10 min) e o navegador
        lê o quanto precisa e aborta o resto na busca seguinte; entregar por trechos, com um sinal de "há mais", se o buffer
        de rede do navegador ou do servidor pesar (visto uma vez `ERR_NO_BUFFER_SPACE` em 40 execuções no navegador real, sem
        reprodução, causa não provada).
        """
        with self.server.review.open_audio(lease, frame) as delivery:
            if delivery is None:
                return False
            if delivery.silent:
                self._send(204, b"", "audio/mp4")
                return True
            self.send_response(200)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(delivery.length))
            self.send_header("X-Editor-First-Frame", str(frame))
            self.send_header("X-Editor-Audio-Origin-Frame", "0")
            self.send_header("X-Editor-Rate", str(rate))
            self.send_header("X-Editor-Priming-Samples", str(delivery.priming))
            self.send_header("X-Editor-Priming-Time-Base", str(Fraction(1, live.LIVE_AUDIO_SAMPLE_RATE)))
            self.send_header("X-Editor-Codec", delivery.codec)
            self.send_header("X-Editor-Cache", "hit")
            self._send_security_headers()
            self.end_headers()
            # A pausa do player não derruba o envio nem usa o prazo do stream legado, como no fluxo do cursor.
            self.connection.settimeout(None)
            for chunk in delivery.chunks():
                self.wfile.write(chunk)
                self.server.touch()
        return True

    def _serve_review_audio(self, route: Route, raw_query: str) -> None:
        """Entrega o áudio da revisão: do disco quando está persistido, senão uma codificação AAC contínua a partir do cursor.

        O persistido (`_serve_persisted_audio`) é preferido: sem FFmpeg e com o normalizador contínuo desde a origem. Enquanto a
        pré-carga não o terminou, ou se ele não se provar íntegro, vale o fluxo do cursor, com priming obtido do mesmo encoder
        (P11): normalizador e limiter partem frios no cursor e o processo segue até o fim da montagem.

        Um pedido substituído por outro mais novo do mesmo vínculo (o encoder é trocado por tipo) responde 409, não 500, e toda
        falha antes do primeiro byte registra no log só a etapa e o motivo (SEC-01; erro de 2026-11-19, A17).
        """
        params = parse_query(raw_query, route.query, max_chars={"lease": TOKEN_MAX_CHARS})
        lease = self._review_lease(params["lease"])
        start = _decimal(params["t"])
        snapshot = lease.snapshot
        rate = live.review_frame_rate(snapshot.document, snapshot.validation)
        frame = live.review_frame_index(start, snapshot.duration_s, rate)
        if self._serve_persisted_audio(lease, frame, rate):
            return
        # Plano que normaliza: o áudio sai com o ganho da full já medido ou, durante a medição, com a estimativa no PCM
        # (UI-04, 2.23.0); antes da estimativa a rota responde como "sem áudio" (204) e a página o pede de novo, sem recarregar.
        gain_ready, gain_db = self.server.review.audio_gain(snapshot)
        if not gain_ready:
            self._send(204, b"", "audio/mp4")
            return
        render = live.prepare_review_audio(self.server.root, snapshot.document, snapshot.validation, start, gain_db)
        if render.graph.audio_label is None:
            self._send(204, b"", "audio/mp4")
            return
        kind = playback.review_audio_kind(lease.token)
        with live.filter_script(self.server.root, render) as script:
            child = self.server.review.start_audio(lease, live.live_arguments(render, script,
                live.review_audio_output_arguments(render)), abandoned=self._client_gone)
            ready = threading.Event()
            metadata: list[Any] = []

            def drain() -> None:
                """Uma única leitora extrai metadados e drena stderr até o encoder terminar."""
                try:
                    assert child.stderr is not None
                    with child.stderr:
                        metadata.append(live.read_review_priming(child.stderr))
                        ready.set()
                        while child.stderr.read(65536):
                            pass
                except (OSError, ValueError):
                    ready.set()
                    playback.kill_process(child)

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            stage = "inicialização do encoder"
            try:
                assert child.stdout is not None
                timer = threading.Timer(30, playback.kill_process, args=(child,))
                timer.daemon = True
                timer.start()
                try:
                    initialization, first = review.read_audio_initialization(child.stdout)
                    codec = review.audio_codec(initialization)
                finally:
                    timer.cancel()
                stage = "metadados do encoder"
                if not ready.wait(30) or not metadata or child.poll() not in (None, 0):
                    raise playback.playback_failed()
                priming = metadata[0]
                self.send_response(200)
                self.send_header("Content-Type", "audio/mp4")
                self.send_header("X-Editor-First-Frame", str(frame))
                self.send_header("X-Editor-Rate", str(rate))
                self.send_header("X-Editor-Priming-Samples", str(priming.samples))
                self.send_header("X-Editor-Priming-Time-Base", str(priming.time_base))
                self.send_header("X-Editor-Codec", codec)
                self._send_security_headers()
                self.end_headers()
                # A pausa do player não reinicia o normalizador nem usa o prazo do stream legado.
                self.connection.settimeout(None)
                self.wfile.write(first)
                assert child.stdout is not None
                while chunk := child.stdout.read1(65536):
                    self.wfile.write(chunk)
                    self.server.touch()
            except CliError as error:
                # Antes do primeiro byte: um encoder que morreu porque um pedido mais novo o substituiu (busca do cursor,
                # nova tentativa da página) não é falha do servidor (A17): responde 409, sem 500. Qualquer outra falha
                # segue como erro público e deixa no log só a etapa e o motivo (SEC-01), sem caminho, comando nem token.
                superseded = self.server.review.audio_superseded(lease, child)
                code = child.poll()
                reason = "substituído por pedido mais novo" if superseded else (
                    f"encoder encerrou com código {code}" if code is not None else "encoder sem resposta no prazo")
                self.server.log(f"ui: áudio da revisão falhou etapa={stage} motivo={reason}")
                if superseded:
                    raise HttpRefusal(error, 409) from error
                raise
            finally:
                playback.finalize_process(child)
                lease.session.slots.release(kind, child)
                reader.join(timeout=5)

    def _serve_static(self, name: str, raw_query: str) -> None:
        """`GET /static/<nome>`: estático empacotado; nome fora da allowlist ou inexistente é 404."""

        parse_query(raw_query, ())
        found = read_static(name)
        if found is None:
            raise HttpRefusal(_argument_error("Rota não encontrada."), 404)
        self._send(200, found[0], found[1])

    def _serve_index(self, route: Route, raw_query: str) -> None:
        """`GET /`: a página da interface, só com sessão (sem sessão a tela "Sessão inválida" já foi servida)."""

        parse_query(raw_query, route.query)
        found = read_static("index.html")
        if found is None:
            raise CliError(code="INTERNAL_ERROR", message="Falha interna.", exit_code=EXIT_CODES["INTERNAL"])
        self._send(200, found[0], found[1])

    def _serve_state(self, route: Route, raw_query: str) -> None:
        """`GET /api/state[?plan=]`: estado do plano pedido (a raiz sem `plan`), com proxy, disponibilidade de cada fonte e
        situação da aprovação a cada consulta, e a lista de planos do trabalho.

        O plano pedido passa por `UiServer.plan_context` antes de tudo. `plans` traz a raiz (`name` nulo) e cada plano de
        `plans/` com `state` e `error` seguros (`invalid`, `missing`, `loading`...), então um plano quebrado aparece marcado e
        não bloqueia os outros; `plans_error` é a recusa segura quando `plans/` é inseguro (a raiz segue servida). `approval`
        é a situação da aprovação do plano pedido (o selo da página), nunca a de outro plano.
        """

        _, context = self._query_context(route, raw_query)
        reading = context.plan_state.read()
        contexts, plans_error = self.server.plan_listing()
        plan = None
        if reading.snapshot is not None:
            proxies = proxy_source_ids(self.server.root, reading.snapshot.validation)
            missing = unavailable_source_ids(reading.snapshot.validation)
            failure = live.source_unavailable()
            unavailable = {"code": failure.code, "message": failure.message}
            plan = dict(reading.snapshot.view)
            plan["sources"] = [
                {
                    **source,
                    "proxy": source["id"] in proxies,
                    # Fonte que sumiu do disco: a linha do modo Fonte vira "Indisponível" com o erro público.
                    "available": source["id"] not in missing,
                    "error": unavailable if source["id"] in missing else None,
                }
                for source in plan["sources"]
            ]
        data = {
            "workdir_name": self.server.root.name,
            # Identidade opaca e estável: preferências do navegador atravessam a troca de porta,
            # sem publicar caminho nem misturar trabalhos com nomes iguais.
            "preferences_id": hashlib.sha256(os.fsencode(self.server.root)).hexdigest(),
            "state": reading.status,
            "error": reading.error,
            "resolutions": list(live.RESOLUTIONS),
            "plan": plan,
            # `{state: none|checking|current|stale, approved_at}`: o selo da barra superior (ver `ui/approval.py`).
            "approval": context.approval.status(reading),
            "plan_name": context.name,
            "plans": [_plan_entry(item) for item in contexts],
            "plans_error": plans_error,
        }
        # `ETag` (2.18.0): a página consulta o estado a cada segundo e quase sempre nada mudou. O corpo é o mesmo texto
        # enquanto nada muda, então o hash dele identifica a versão; com o `If-None-Match` igual a resposta é 304 sem corpo
        # e a página reaplica a resposta que já tem. O corpo ainda é montado aqui (o estado vem do disco e das vagas), o que
        # se poupa é o envio e o `JSON.parse` de uma visão que pesa em planos grandes.
        body = serialize_envelope(success_envelope("ui state", data)).encode("utf-8")
        etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self._send_security_headers()
            self.end_headers()
            return
        self._send(200, body, "application/json; charset=utf-8", headers={"ETag": etag})

    def _serve_stream(self, route: Route, raw_query: str) -> None:
        """`GET /api/stream`: MP4 fragmentado da montagem de `t` ao fim, pelo mesmo núcleo da T1.

        Tudo é validado antes de abrir o FFmpeg. Falha antes do primeiro byte responde `PLAYBACK_FAILED`
        (500); depois dele a conexão é só encerrada. O cabeçalho `X-Editor-Start-S` traz o instante do
        primeiro quadro (o `t` colado na grade de quadros), base do timecode do player.
        """

        params, context = self._query_context(route, raw_query)
        start_s, resolution = _decimal(params["t"]), _resolution(params["res"])
        snapshot = context.plan_state.require_snapshot()
        # O stream legado leva o mesmo ganho do áudio da revisão (o final ou a estimativa, UI-04); sem nenhum dos dois sai sem áudio.
        gain_ready, gain_db = self.server.review.audio_gain(snapshot)
        render = live.prepare_live(self.server.root, snapshot.document, snapshot.validation, start_s, resolution,
                                   audio=gain_ready, audio_gain_db=gain_db)
        with live.filter_script(self.server.root, render) as script:
            try:
                assert self._session is not None
                kind = playback.slot_kind("stream", context.name)
                process = self._session.slots.start(kind, live.stream_arguments(render, script), replace=True)
            except OSError as error:
                raise playback.playback_failed() from error
            # O script do filtro precisa existir enquanto o FFmpeg lê o grafo, então o relé fica dentro do `with`.
            self._relay_stream(kind, process, render.start_s)

    def _relay_stream(self, kind: str, process: subprocess.Popen[bytes], start_s: float) -> None:
        """Repassa o stdout do FFmpeg ao cliente como `video/mp4`, na vaga `kind` da sessão (`playback.slot_kind`: do plano da página).

        O cabeçalho de sucesso, com `X-Editor-Start-S` (instante do primeiro quadro, base do timecode do
        player), só sai depois do primeiro byte do FFmpeg: antes disso uma falha ainda vira `PLAYBACK_FAILED`.
        Comum ao stream da montagem e ao da fonte inteira.
        """

        assert self._session is not None

        def send_headers() -> None:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("X-Editor-Start-S", f"{start_s:.6f}")
            self._send_security_headers()
            self.end_headers()

        try:
            playback.relay_stream(
                self._session.slots,
                kind,
                process,
                send_headers=send_headers,
                write=self.wfile.write,
                touch=self.server.touch,
            )
        except OSError:
            # O cliente fechou a conexão (ou parou de consumir): o relé já encerrou o FFmpeg.
            self.close_connection = True

    def _serve_frame(self, route: Route, raw_query: str) -> None:
        """`GET /api/frame`: JPEG do quadro composto de `t`, o primeiro quadro do mesmo grafo do stream."""

        params, context = self._query_context(route, raw_query)
        start_s, resolution = _decimal(params["t"]), _resolution(params["res"])
        snapshot = context.plan_state.require_snapshot()
        # `frames=1`: o grafo só cruza o quadro pedido, como no `live.extract_frame`; de T ao fim do plano, o quadro de
        # um episódio longo levava de 20 a 83 s e estourava `SCRUB_TIMEOUT_S`.
        render = live.prepare_live(
            self.server.root, snapshot.document, snapshot.validation, start_s, resolution, audio=False, frames=1
        )
        assert self._session is not None
        with live.filter_script(self.server.root, render) as script:
            jpeg = playback.capture_frame(
                self._session.slots, live.live_arguments(render, script, live.frame_output_arguments(render)),
                playback.slot_kind("frame", context.name),
            )
        self._send(200, jpeg, "image/jpeg", headers={"X-Editor-Start-S": f"{render.start_s:.6f}"})

    def _serve_selection(self, route: Route, raw_query: str) -> None:
        """`GET /api/selection`: o que há no trecho `[start, end]` da montagem e o texto "Copiar para IA"."""

        params, context = self._query_context(route, raw_query)
        start_s, end_s = _decimal(params["start"]), _decimal(params["end"])
        snapshot = context.plan_state.require_snapshot()
        if not 0 <= start_s < end_s <= snapshot.duration_s + _DURATION_EPSILON_S:
            raise _argument_error()
        data = describe_selection(snapshot, self.server.root.name, start_s, end_s, context.name)
        self._send_json(200, success_envelope("ui selection", data))

    def _serve_approve(self, route: Route, raw_query: str) -> None:
        """`POST /api/approve`: aprova a versão exibida do plano da página (F8, phase 12); com a edição da legenda (P7), uma das duas escritas editoriais da interface.

        O corpo já passou pela allowlist (`plan_sha256` e `sources_fingerprint`, 64 hexadecimais, e o `plan` opcional, a raiz
        sem ele); o plano é resolvido por `UiServer.plan_context` antes de tudo e a gravação vai só ao `approval.json` dele. A
        aprovação condicionada revalida o plano em disco, recusa `plans/` inseguro (`WORKDIR_INVALID`) e `source_id` em conflito
        entre os planos (`SOURCE_ID_CONFLICT`, também ao aprovar a raiz, como a CLI), compara os dois valores com os atuais,
        calcula os SHA-256 das fontes, confere a impressão de novo e só então publica `approval.json` v2 atomicamente;
        divergência é `APPROVAL_PLAN_CHANGED` sem gravar, plano inválido é `PLAN_INVALID` e fonte ilegível,
        `SOURCE_INVALID`. A resposta traz só o instante e o hash (o resultado interno tem o caminho do arquivo).
        """

        parse_query(raw_query, route.query)
        body = self.read_json_body(route)
        context = self._body_context(body)
        result = approve_workdir_if_unchanged(context.approval.resolved, body["plan_sha256"], body["sources_fingerprint"])
        context.approval.remember_current(body["plan_sha256"], body["sources_fingerprint"], result["approved_at"])
        data = {"approved_at": result["approved_at"], "plan_sha256": result["plan_sha256"]}
        self._send_json(200, success_envelope("ui approve", data))

    def _serve_requests_text(self, route: Route, raw_query: str) -> None:
        """`POST /api/requests/text`: o texto "Copiar pedidos para IA" da lista de pedidos da página (P6). Só lê.

        Corpo: `plan_sha256` (64 hexadecimais, a versão que a página exibe), `requests` (a lista, validada pedido a pedido em
        `requests.describe_requests`) e o `plan` opcional. Versão diferente da vigente é `PLAN_CHANGED` (409): os tempos da
        lista deixaram de valer e a página a descarta. Nada é gravado e o log registra só método, rota e status, nunca a
        nota escrita pelo humano.
        """

        parse_query(raw_query, route.query)
        body = self._read_json_object(route)
        required = set(route.body_fields or ())
        plan_sha256 = body.get("plan_sha256")
        if (
            not required <= set(body) <= required | set(route.body_optional)
            or not isinstance(plan_sha256, str)
            or BODY_VALUE_PATTERN.fullmatch(plan_sha256) is None
            or ("plan" in body and (not isinstance(body["plan"], str) or not body["plan"]))
        ):
            raise _argument_error()
        context = self._body_context(body)
        snapshot = context.plan_state.require_snapshot()
        if snapshot.plan_sha256 != plan_sha256:
            raise CliError(
                code="PLAN_CHANGED",
                message="O plano mudou depois que a lista foi feita. Os pedidos valiam para a versão anterior.",
                exit_code=EXIT_CODES["STATE"],
            )
        data = describe_requests(snapshot, self.server.root.name, body["requests"], context.name)
        self._send_json(200, success_envelope("ui requests", data))

    def _serve_caption_text(self, route: Route, raw_query: str) -> None:
        """`POST /api/captions/text`: grava o texto de uma legenda no plano da página (P7), a única escrita da interface no plano.

        Corpo: `plan_sha256` (64 hexadecimais, a versão exibida), `index` (inteiro JSON, item de `captions.items` em base 1),
        `text` (o texto novo) e o `plan` opcional. A gravação é de `caption_edit.write_caption_text`, sob a trava do plano;
        o log diz só se gravou ou o código da recusa, nunca o texto.
        """

        parse_query(raw_query, route.query)
        body = self._read_json_object(route)
        required = set(route.body_fields or ())
        plan_sha256 = body.get("plan_sha256")
        index = body.get("index")
        if (
            not required <= set(body) <= required | set(route.body_optional)
            or not isinstance(plan_sha256, str)
            or BODY_VALUE_PATTERN.fullmatch(plan_sha256) is None
            or isinstance(index, bool)
            or not isinstance(index, int)
            or ("plan" in body and (not isinstance(body["plan"], str) or not body["plan"]))
        ):
            raise _argument_error()
        context = self._body_context(body)
        with self.server.plan_write_lock(context.name):
            try:
                result = write_caption_text(context.approval.resolved, plan_sha256, index, body["text"])
            except CliError as error:
                self.server.log(f"ui: legenda não gravada ({error.code})")
                raise
        self.server.log("ui: legenda gravada")
        self._send_json(200, success_envelope("ui caption text", result))

    # --- Rotas do modo Fonte (T5) ---

    def _source_params(self, route: Route, raw_query: str) -> tuple[dict[str, str], str, PlanContext]:
        """Query da rota do modo Fonte, o `source_id` dela, validado pelo padrão do trabalho (a existência no plano vem
        depois), e o plano pedido (`plan`; sem ele, a raiz), resolvido antes do `source_id`."""

        params, context = self._query_context(route, raw_query, max_chars={"source_id": SOURCE_ID_MAX_CHARS})
        return params, validate_source_id(params["source_id"]), context

    def _serve_source_stream(self, route: Route, raw_query: str) -> None:
        """`GET /api/source/stream`: MP4 fragmentado da fonte inteira de `t` ao fim (original em `full`, proxy nas frações).

        Mesmas garantias do stream da montagem (tudo validado antes do FFmpeg, falha antes do primeiro byte
        é `PLAYBACK_FAILED`, o cliente que fecha encerra o processo), na vaga `source` do plano da página (`playback.slot_kind`), dentro do teto de três FFmpeg da sessão.
        """

        params, source_id, context = self._source_params(route, raw_query)
        start_s, resolution = _decimal(params["t"]), _resolution(params["res"])
        snapshot = context.plan_state.require_snapshot()
        render = live.prepare_source_live(self.server.root, snapshot.validation, source_id, start_s, resolution)
        try:
            assert self._session is not None
            kind = playback.slot_kind("source", context.name)
            process = self._session.slots.start(kind, live.source_stream_arguments(render), replace=True)
        except OSError as error:
            raise playback.playback_failed() from error
        self._relay_stream(kind, process, render.start_s)

    def _serve_source_frame(self, route: Route, raw_query: str) -> None:
        """`GET /api/source/frame`: JPEG do quadro da fonte de vídeo em `t` (fonte só de áudio não tem imagem: 400)."""

        params, source_id, context = self._source_params(route, raw_query)
        start_s, resolution = _decimal(params["t"]), _resolution(params["res"])
        snapshot = context.plan_state.require_snapshot()
        render = live.prepare_source_live(self.server.root, snapshot.validation, source_id, start_s, resolution)
        assert self._session is not None
        jpeg = playback.capture_frame(
            self._session.slots, live.source_frame_arguments(render), playback.slot_kind("frame", context.name)
        )
        self._send(200, jpeg, "image/jpeg", headers={"X-Editor-Start-S": f"{render.start_s:.6f}"})

    def _serve_source_strip(self, route: Route, raw_query: str) -> None:
        """`GET /api/source/strip`: JPEG da tira de quadros da fonte de vídeo inteira, com o número e o tamanho dos quadros.

        Só fonte de vídeo do plano (a de áudio é `ARGUMENT_INVALID`); o arquivo vem do plano, nunca do navegador.
        """

        params, source_id, context = self._source_params(route, raw_query)
        snapshot = context.plan_state.require_snapshot()
        record = live.source_record(snapshot.validation, source_id)
        # Proxy da fonte quando existe, senão NVDEC antes da CPU (`ReviewManager.overview_read`, 2026-11-29).
        review_manager = self.server.review
        with review_manager.overview_read(record) as (proxy_path, gpu):
            strip = overview.build_strip(record, proxy_path, gpu=gpu, on_gpu_failure=review_manager.gpu_failed)
        self._send(200, strip["jpeg"], "image/jpeg", headers={
            "X-Editor-Tiles": str(strip["tiles"]),
            "X-Editor-Tile-Width": str(strip["tile_width"]),
            "X-Editor-Tile-Height": str(strip["tile_height"]),
        })

    def _serve_source_peaks(self, route: Route, raw_query: str) -> None:
        """`GET /api/source/peaks`: picos do áudio da fonte inteira (`buckets`, `peaks` de 0 a 255 e `has_audio`)."""

        params, source_id, context = self._source_params(route, raw_query)
        snapshot = context.plan_state.require_snapshot()
        data = overview.build_peaks(live.source_record(snapshot.validation, source_id))
        self._send_json(200, success_envelope("ui source peaks", data))

    def _serve_source_selection(self, route: Route, raw_query: str) -> None:
        """`GET /api/source/selection`: o trecho `[start, end]` da fonte: situação, partes usadas e texto "Copiar para IA".

        Só lê o plano (não abre a fonte), então responde também com a fonte indisponível no disco.
        """

        params, source_id, context = self._source_params(route, raw_query)
        start_s, end_s = _decimal(params["start"]), _decimal(params["end"])
        snapshot = context.plan_state.require_snapshot()
        record = live.source_record(snapshot.validation, source_id)
        if not 0 <= start_s < end_s <= float(record["duration_seconds"]) + _DURATION_EPSILON_S:
            raise _argument_error()
        data = describe_source_selection(snapshot, self.server.root.name, source_id, start_s, end_s, context.name)
        self._send_json(200, success_envelope("ui source selection", data))


# --- Processo do servidor ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Entrada de `python -m editor.ui.server`: escuta, registra a instância e atende até o encerramento.

    O registro (com o token) só é escrito depois de a porta estar escutando, e é removido ao sair. O
    prazo de inatividade pode ser reduzido (para provar o encerramento sem esperar 2 h), nunca ampliado.
    """

    parser = argparse.ArgumentParser(prog="python -m editor.ui.server", allow_abbrev=False)
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--idle-timeout-s", type=float, default=IDLE_TIMEOUT_S)
    args = parser.parse_args(argv)
    if not 0 < args.idle_timeout_s <= IDLE_TIMEOUT_S:
        parser.error("prazo de inatividade fora do intervalo permitido")
    try:
        root = validate_workdir(args.workdir)
    except CliError:
        return EXIT_CODES["STATE"]
    server = UiServer(root, idle_timeout_s=args.idle_timeout_s)
    instance = Instance(
        pid=os.getpid(), port=server.port, token=server.token, instance_id=server.instance_id
    )
    try:
        write_instance(root, instance)
    except BaseException:
        server.close()
        raise
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        remove_instance(root, instance.instance_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
