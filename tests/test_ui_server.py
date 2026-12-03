"""Testes do servidor local da interface (T3 da phase 7): `ui start` e `ui stop`, sessão, allowlists e API.

Prova em quatro frentes, todas com HTTP e FFmpeg reais:
- processo real (`python -m editor ui ...`): `start` duas vezes, `stop` sem processo nem FFmpeg órfão,
  `stop` sem instância, registro obsoleto, falha de início e encerramento por inatividade (prazo reduzido
  pelo argumento interno do servidor);
- segurança: token, cookie, `Host`, `Origin`, teto de sessões (com duas instâncias no mesmo cliente de
  cookies), allowlists de rota, método, query e corpo, cabeçalhos e ausência do token em log e stderr;
- estado do plano: revalidação em até 2 s, plano inválido com a última versão válida mantida, impressão das fontes;
- API de mídia e seleção: o stream é o comando do núcleo da T1 e termina com o cliente, o scrub devolve JPEG
  e o texto "Copiar para IA" confere com `plan validate` (segmentos, J e L, camadas, legendas, timecode e segundos);
- modo Fonte (T5): uso de cada fonte conferido contra o plano e `source_intervals`, seleção na fonte (usado,
  descartado, parcial e posição na montagem) conferida contra `plan validate`, stream e quadro da fonte inteira
  (comando do núcleo, original em `full` e proxy nas frações, fonte só de áudio, termina com o cliente),
  `SOURCE_INVALID` para fonte ausente e as recusas da allowlist;
- aprovação (T6): `POST /api/approve` grava o `approval.json` v2 e a `render full` real o aceita, plano ou fonte
  alterados depois do carregamento são `APPROVAL_PLAN_CHANGED` sem gravar, as recusas de `Origin`, cookie e corpo,
  e a situação da aprovação no estado (nenhuma, em verificação, em dia e desatualizada) sem hashear a cada consulta.
"""

from __future__ import annotations

import base64
import copy
from contextlib import contextmanager
import ctypes
import hashlib
import http.client
import http.cookiejar
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import unittest
import urllib.error
import urllib.request
import warnings
from collections.abc import Callable, Iterator
from contextlib import redirect_stderr
from typing import Any
from types import SimpleNamespace
from unittest.mock import call, patch
from uuid import uuid4

from editor.contracts import CliError
from editor.integrity.approval import approve_workdir, verify_approval
from editor import dependencies
from editor.plan.canonical import canonical_sha256
from editor.plan.schema import MAX_CAPTION_TEXT_CHARS
from editor.plan.validation import load_validated_plan, validate_plan
from editor.render import live
from editor.render.proxy import build_proxies
from editor.render.windows import source_intervals
from editor.workdir import resolve_plan
from editor.ui import approval as ui_approval
from editor.ui import instance as ui_instance
from editor.ui import playback as ui_playback
from editor.ui import review as ui_review
from editor.ui import limits as ui_limits
from editor.ui import server as ui_server
from editor.ui.limits import (
    CONTENT_SECURITY_POLICY,
    INSTANCE_HEADER,
    LIVE_FILTER_PREFIX,
    MAX_PROCESSES_PER_SESSION,
    PID_HEADER,
    PRELOAD_ENV,
    PROCESS_KINDS,
    SESSION_LIMIT,
)
from editor.ui.playback import ProcessSlots
from editor.ui.selection import format_timecode
from editor.ui.sessions import SessionStore
from editor.ui.state import PlanState
from tests.support import make_directory_link, remove_directory_link, remove_tree
from tests.test_decode_windows import create_gop_source, plan as base_plan, segment, track
from tests.test_live_stream import probe, run_ffmpeg, top_level_boxes
from tests.test_proxy_build import make_source


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
DEADLINE_S = 20.0


# --- Infraestrutura -------------------------------------------------------------------------------


@contextmanager
def ui_workdir() -> Iterator[Path]:
    """Trabalho descartável no workspace, com `sources/` e `.tmp`, removido ao final.

    Antes de apagar a pasta encerra qualquer servidor que o teste tenha deixado vivo pelo `ui start`
    (sem o registro em `.tmp` ele não poderia mais ser encontrado nem encerrado). A remoção fica num `finally`
    interno: roda também se `stop_ui` levantar algo além de `CliError` (A20), que antes deixava `tmp-ui-*` na raiz.
    """

    path = PROJECT_ROOT / f"tmp-ui-{uuid4().hex}"
    (path / "sources").mkdir(parents=True)
    (path / ".tmp").mkdir()
    try:
        yield path
    finally:
        try:
            ui_instance.stop_ui(path)
        except CliError:
            pass
        finally:
            remove_tree(path)


def wait_until(predicate: Callable[[], Any], timeout_s: float = DEADLINE_S, message: str = "condição não atingida") -> Any:
    """Repete `predicate` até devolver algo verdadeiro; falha com `message` se o prazo passar."""

    deadline = time.monotonic() + timeout_s
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(0.05)


def process_alive(pid: int) -> bool:
    """Se o processo existe, sem sinalizá-lo (no Windows `os.kill` termina o processo, então usa a API do sistema)."""

    if WINDOWS:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # acesso negado: existe
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def plant_presence(workdir: Path, record: bytes) -> Callable[[], None]:
    """Planta a posse com `record` como se fosse de outro processo e devolve quem a solta.

    No Windows é o mapeamento nomeado (`_create_mapping`); nos demais, o arquivo da posse com `flock` exclusivo num descritor
    próprio, que conflita com o das consultas mesmo dentro deste processo (a trava é por abertura do arquivo).
    """

    if WINDOWS:
        handle = ui_instance._create_mapping(ui_instance.presence_data_name(workdir), record)
        assert handle is not None, "o teste não conseguiu plantar o mapeamento"
        return lambda: ui_instance._kernel32().CloseHandle(handle)
    import fcntl

    descriptor = ui_instance.open_posix_lock_file(ui_instance.presence_name(workdir), create=True)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, record, 0)
    return lambda: os.close(descriptor)


def raw_presence(workdir: Path) -> bytes:
    """Conteúdo bruto do objeto da posse: a página do mapeamento no Windows, o arquivo inteiro nos demais."""

    if WINDOWS:
        kernel32 = ui_instance._kernel32()
        handle = kernel32.OpenFileMappingW(0x0004, False, ui_instance.presence_data_name(workdir))
        assert handle, "o mapeamento da posse não existe"
        try:
            view = kernel32.MapViewOfFile(handle, 0x0004, 0, 0, 4096)
            assert view, "o mapeamento da posse não abriu"
            raw = ctypes.string_at(view, 4096)
            kernel32.UnmapViewOfFile(view)
        finally:
            kernel32.CloseHandle(handle)
        return raw
    descriptor = ui_instance.open_posix_lock_file(ui_instance.presence_name(workdir), create=False)
    try:
        return os.pread(descriptor, 4096, 0)
    finally:
        os.close(descriptor)


def _posix_processes() -> list[tuple[int, int, str]]:
    """`(pid, ppid, linha de comando)` de todos os processos, pelo `ps` (macOS e Linux)."""

    result = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, text=True, check=True,
                            timeout=60)
    processes = []
    for line in result.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            processes.append((int(parts[0]), int(parts[1]), parts[2]))
    return processes


def ffmpeg_pids_using(marker: str) -> list[int]:
    """PIDs de FFmpeg cuja linha de comando cita `marker` (o nome único do trabalho), para provar que não sobrou órfão."""

    if not WINDOWS:
        return [pid for pid, _, command in _posix_processes()
                if Path(command.split(" ", 1)[0]).name == "ffmpeg" and marker in command]
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*{marker}*' }} | ForEach-Object {{ $_.ProcessId }}"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, check=True, timeout=60,
    )
    return [int(line) for line in result.stdout.split() if line.strip().isdigit()]


def server_count(marker: str) -> int:
    """Quantos servidores da interface (`editor.ui.server`) vivem num trabalho cujo nome tem `marker`.

    No Windows o `python.exe` de um venv é um lançador que cria o interpretador real como filho, então um servidor aparece
    como dois processos de mesma linha de comando; o servidor é o que não tem o pai na lista. Só processos Python entram:
    o PowerShell desta consulta cita a mesma linha de comando e não deve contar. Fora do Windows o `python` do venv é o
    próprio interpretador (sem lançador), e a consulta é o `ps`, que não cita o marcador.
    """

    if not WINDOWS:
        return sum(1 for _, _, command in _posix_processes()
                   if "editor.ui.server" in command and marker in command and "python" in Path(command.split(" ", 1)[0]).name)
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*editor.ui.server*' -and $_.CommandLine -like '*{marker}*' }} | "
        "ForEach-Object { \"$($_.ProcessId) $($_.ParentProcessId)\" }"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, check=True, timeout=60,
    )
    pairs = [tuple(int(value) for value in line.split()) for line in result.stdout.splitlines() if line.strip()]
    pids = {pid for pid, _ in pairs}
    return sum(1 for _, parent in pairs if parent not in pids)


def free_port() -> int:
    """Uma porta de loopback sem ninguém escutando (a que acabou de ser liberada)."""

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    return port


def run_cli(*arguments: str, cwd: Path = PROJECT_ROOT) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """Executa `python -m editor` e devolve o processo e o envelope JSON lido do stdout (o stdout é só ele)."""

    result = subprocess.run(
        [sys.executable, "-m", "editor", *arguments],
        cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
    )
    stdout = result.stdout.strip()
    envelope = json.loads(stdout) if stdout else {}
    return result, envelope


class Response:
    """Resposta HTTP lida por inteiro: status, cabeçalhos em minúsculas e corpo."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self.body = body

    @property
    def json(self) -> dict[str, Any]:
        """Corpo lido como JSON."""

        return json.loads(self.body.decode("utf-8"))

    @property
    def code(self) -> str:
        """Código público do envelope de erro."""

        return self.json["error"]["code"]


class Client:
    """Cliente HTTP mínimo de um servidor da interface, com o cookie de sessão que o login entregou."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.cookie: str | None = None

    def request(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None,
        cookie: bool = True,
    ) -> Response:
        """Faz o pedido com o cookie da sessão (se houver) e os cabeçalhos dados, sem seguir redirecionamento."""

        merged = {"Cookie": self.cookie} if cookie and self.cookie else {}
        merged.update(headers or {})
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            connection.request(method, path, body=body, headers=merged)
            response = connection.getresponse()
            return Response(response.status, {k.lower(): v for k, v in response.getheaders()}, response.read())
        finally:
            connection.close()

    def get(self, path: str, **kwargs: Any) -> Response:
        """GET com as mesmas opções de `request`."""

        return self.request("GET", path, **kwargs)

    def login(self, token: str, *, send_cookie: bool = True) -> Response:
        """Troca o token da URL pelo cookie de sessão, como o navegador ao abrir a URL do `ui start`.

        O navegador reenvia o cookie que já tem; `send_cookie=False` simula um navegador novo.
        """

        response = self.get(f"/?token={token}", cookie=send_cookie)
        set_cookie = response.headers.get("set-cookie")
        if set_cookie:
            self.cookie = set_cookie.split(";", 1)[0]
        return response


class Harness:
    """Servidor da interface em uma thread do teste, com o log capturado e clientes prontos."""

    def __init__(self, server: ui_server.UiServer, logs: list[str]) -> None:
        self.server = server
        self.logs = logs
        self.port = server.port
        self.token = server.token

    def client(self, *, logged_in: bool = True) -> Client:
        """Cliente novo, já com a sessão aberta pelo token (como uma aba que abriu a URL)."""

        client = Client(self.port)
        if logged_in:
            response = client.login(self.token)
            assert response.status == 302, response.body
        return client

    def wait_ready(self) -> None:
        """Espera a primeira validação do plano, que roda na vigia e não no pedido."""

        wait_until(lambda: self.server.plan_state.read().loaded, message="o plano não foi carregado")


@contextmanager
def serving(workdir: Path, *, ready: bool = True, **options: Any) -> Iterator[Harness]:
    """Sobe um `UiServer` em thread no trabalho dado; encerra e libera tudo ao sair (inclusive FFmpeg filhos).

    A pré-carga do episódio (phase 9, passo 5) vem desligada: quase todo teste confere o que o servidor prepara para o
    pedido que ele fez (contagem de FFmpeg, vagas, arquivos do cache) e a pré-carga acrescentaria trabalho de fundo que
    ele não pediu. Os testes dela passam `preload=True`.
    """

    logs: list[str] = []
    options.setdefault("poll_interval_s", 0.05)
    options.setdefault("preload", False)
    server = ui_server.UiServer(workdir, log=logs.append, **options)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    harness = Harness(server, logs)
    try:
        if ready:
            harness.wait_ready()
        yield harness
    finally:
        server.close()
        thread.join(timeout=10)


def raw_request(port: int, payload: bytes) -> bytes:
    """Envia bytes crus ao servidor (para o que `http.client` não deixa fazer, como omitir o `Host`)."""

    with socket.create_connection(("127.0.0.1", port), timeout=30) as connection:
        connection.sendall(payload)
        chunks = []
        while True:
            try:
                data = connection.recv(65536)
            except ConnectionResetError:
                break
            if not data:
                break
            chunks.append(data)
    return b"".join(chunks)


# --- Planos e fontes de teste ---------------------------------------------------------------------


TEXT_LAYER = {
    "type": "text", "start_s": 1.0, "end_s": 5.0, "x": 0.05, "y": 0.5, "width": 0.9, "height": 0.3,
    "text": "Primeira camada de texto com mais de sessenta caracteres para provar o corte exato",
    "font": "Arial", "size_px": 20, "color": "#FFFFFF", "align": "left", "wrap": True,
}
IMAGE_LAYER = {
    "type": "image", "source_id": "logo", "start_s": 3.0, "end_s": 7.0,
    "x": 0.7, "y": 0.05, "width": 0.25, "height": 0.25, "fit": "contain",
}
VIDEO_LAYER = {
    "type": "video", "source_id": "main", "in_s": 24, "out_s": 26, "start_s": 5.0, "end_s": 7.0,
    "x": 0.5, "y": 0.5, "width": 0.4, "height": 0.4, "fit": "contain",
}


def rich_plan() -> dict[str, Any]:
    """Plano com J e L, as três camadas e duas legendas, cujos tempos de timeline são conhecidos à mão.

    Segmentos na montagem: S1 em [0, 4] (fonte 2 a 6), S2 em [4, 6] (fonte 12 a 14) e S3 em [6, 8] (fonte
    22 a 24). O corte J de 0,3 s depois de S1 antecipa o áudio de S2 para 3,7 s; o corte L de 0,5 s depois
    de S2 o estende até 6,5 s. As legendas caem em 0,5 a 1,5 s (item 1) e 4,2 a 4,9 s (item 2).
    """

    document = base_plan(
        [segment(2, 6), segment(12, 14, [track(11.7, 14.5)]), segment(22, 24)],
        cuts=[
            {"after_segment": 1, "type": "j", "duration_s": 0.3},
            {"after_segment": 2, "type": "l", "duration_s": 0.5},
        ],
        layers=[TEXT_LAYER, IMAGE_LAYER, VIDEO_LAYER],
        sources=[
            {"id": "main", "kind": "video", "path": "sources/main.mp4"},
            {"id": "logo", "kind": "image", "path": "sources/logo.png"},
        ],
    )
    document["captions"] = {
        "style": {"font": "Arial", "size_px": 32, "color": "#FFFFFF"},
        "items": [
            {"source_id": "main", "in_s": 2.5, "out_s": 3.5, "text": "Primeira fala"},
            {"source_id": "main", "in_s": 12.2, "out_s": 12.9, "text": "Segunda\nfala com \"aspas\""},
        ],
    }
    return document


def simple_plan() -> dict[str, Any]:
    """Plano curto de dois segmentos (4 s e 3 s), o suficiente para estado, stream e scrub."""

    return base_plan([segment(1, 5), segment(7, 10)])


SOURCE_NAMES = ("main.mp4", "logo.png", "voice.wav")
"""Fontes que `source_plan` declara, na ordem de `UiTestCase.install(names=...)`."""

EXPECTED_MAIN_USES = [
    # (tipo, índice, fonte de, fonte até, montagem de, montagem até, loop), na ordem de `usage.source_uses`.
    ("segment", 4, 2.0, 4.0, 8.0, 10.0, False),
    ("segment", 1, 2.0, 6.0, 0.0, 4.0, False),
    ("audio", 1, 2.0, 6.0, 0.0, 4.0, False),
    ("audio", 4, 5.0, 6.0, 8.0, 10.0, True),
    ("audio", 2, 11.7, 14.5, 3.7, 6.5, False),
    ("segment", 2, 12.0, 14.0, 4.0, 6.0, False),
    ("segment", 3, 22.0, 24.0, 6.0, 8.0, False),
    ("layer", 3, 24.0, 26.0, 5.0, 7.0, False),
]
"""Usos de `main` em `source_plan`, calculados à mão a partir do docstring dele."""


def source_plan() -> dict[str, Any]:
    """Plano do modo Fonte, com J e L, camadas, uma trilha declarada além do que se ouve e uma em loop.

    Montagem: S1 em [0, 4] (main 2 a 6), S2 em [4, 6] (main 12 a 14, áudio 3,7 a 6,5 pelos cortes J de 0,3 s e L
    de 0,5 s), S3 em [6, 8] (main 22 a 24, com a trilha `voice` 0 a 10 sobre uma janela de 2 s) e S4 em [8, 10]
    (main 2 a 4, com a trilha `main` 5 a 6 em loop). A camada de vídeo mostra main 24 a 26 em [5, 7].
    """

    return base_plan(
        [
            segment(2, 6),
            segment(12, 14, [track(11.7, 14.5)]),
            segment(22, 24, [track(0, 10, source_id="voice")], mode="replace"),
            segment(2, 4, [track(5, 6, loop=True)], mode="replace"),
        ],
        cuts=[
            {"after_segment": 1, "type": "j", "duration_s": 0.3},
            {"after_segment": 2, "type": "l", "duration_s": 0.5},
        ],
        layers=[TEXT_LAYER, IMAGE_LAYER, VIDEO_LAYER],
        sources=[
            {"id": "main", "kind": "video", "path": "sources/main.mp4"},
            {"id": "logo", "kind": "image", "path": "sources/logo.png"},
            {"id": "voice", "kind": "audio", "path": "sources/voice.wav"},
        ],
    )


class UiTestCase(unittest.TestCase):
    """Fontes sintéticas compartilhadas: vídeo H.264/AAC de 30 s, logo PNG e um áudio WAV de 10 s."""

    cache: Path

    @classmethod
    def setUpClass(cls) -> None:
        """Gera as fontes sintéticas uma vez para a classe e desliga a pré-carga dos servidores que ela inicia.

        Os servidores reais (`ui start`, o da bench) herdam o ambiente: com `EDITOR_UI_PRELOAD=0` preparam só o que o teste
        pede, como o `serving()`. Os testes da própria pré-carga passam `preload=True` explicitamente, e as jornadas E2E,
        que não derivam desta classe, rodam com o padrão do produto (pré-carga ligada).
        """

        environment = patch.dict(os.environ, {PRELOAD_ENV: "0"})
        environment.start()
        cls.addClassCleanup(environment.stop)
        cls.cache = PROJECT_ROOT / f"tmp-ui-source-{uuid4().hex}"
        cls.cache.mkdir()
        # Registrada logo depois de criar a pasta: `tearDownClass` não roda se o resto de `setUpClass` falhar (A20).
        cls.addClassCleanup(remove_tree, cls.cache)
        create_gop_source(cls.cache / "main.mp4")
        run_ffmpeg(
            ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=1:duration=1",
             "-frames:v", "1", "-y", str(cls.cache / "logo.png")]
        )
        run_ffmpeg(
            ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=10:sample_rate=48000",
             "-ac", "2", "-c:a", "pcm_s16le", "-y", str(cls.cache / "voice.wav")]
        )

    def install(self, workdir: Path, document: dict[str, Any] | None, *, names: tuple[str, ...] = ("main.mp4", "logo.png")) -> None:
        """Copia as fontes pedidas para `sources/` e grava o plano (se houver)."""

        for name in names:
            shutil.copy2(self.cache / name, workdir / "sources" / name)
        if document is not None:
            self.write_plan(workdir, document)

    @staticmethod
    def write_plan(workdir: Path, document: dict[str, Any]) -> None:
        """Grava `plan.json` do trabalho."""

        (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")


class BigSourceTestCase(UiTestCase):
    """Acrescenta um vídeo 1280x720 de 20 s cujo stream é grande demais para caber nos buffers do socket."""

    @classmethod
    def setUpClass(cls) -> None:
        """Acrescenta o vídeo grande às fontes comuns da classe."""

        super().setUpClass()
        run_ffmpeg(
            ["-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25:duration=20",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-pix_fmt", "yuv420p", "-c:a", "aac",
             "-y", str(cls.cache / "big.mp4")]
        )

    def big_plan(self) -> dict[str, Any]:
        """Plano de um segmento de 20 s sobre o vídeo grande (`sources/big.mp4`)."""

        return {**simple_plan(), "sources": [{"id": "main", "kind": "video", "path": "sources/big.mp4"}],
                "segments": [segment(0, 20)]}


class UiTestCleanupTests(unittest.TestCase):
    """A20: a limpeza das pastas `tmp-ui-*` da infraestrutura roda mesmo com exceção no teste ou no preparo."""

    def test_a20_ui_workdir_is_removed_even_when_the_body_raises_or_stop_ui_raises_something_else(self) -> None:
        """A pasta do trabalho some com falha no corpo e com `stop_ui` levantando outra exceção que `CliError`."""

        paths: list[Path] = []
        with patch.object(ui_instance, "stop_ui", side_effect=RuntimeError("stop falhou")):
            with self.assertRaises(RuntimeError):
                with ui_workdir() as workdir:
                    paths.append(workdir)
                    self.assertTrue(workdir.is_dir())
        with self.assertRaises(KeyError):
            with ui_workdir() as workdir:
                paths.append(workdir)
                raise KeyError("falha no corpo")
        self.assertEqual(len(paths), 2)
        for path in paths:
            self.assertFalse(path.exists(), f"a pasta sobrou: {path.name}")

    def run_dummy(self, setup_fails: bool) -> type[UiTestCase]:
        """Roda uma subclasse de `UiTestCase` num runner próprio (sem FFmpeg), com `setUpClass` falhando ou não."""

        class Dummy(UiTestCase):
            def test_noop(self) -> None:
                self.assertTrue(self.cache.is_dir())

        failing = RuntimeError("fonte sintética falhou")
        module = sys.modules[__name__]
        with patch.object(module, "create_gop_source", side_effect=failing if setup_fails else None),                 patch.object(module, "run_ffmpeg"):
            suite = unittest.TestLoader().loadTestsFromTestCase(Dummy)  # loader próprio: o `-k` da execução não o filtra
            result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        self.assertEqual(bool(result.errors), setup_fails)
        return Dummy

    def test_a20_the_source_folder_is_removed_when_set_up_class_fails_after_creating_it(self) -> None:
        """`setUpClass` cria `tmp-ui-source-*` e falha em seguida: a limpeza de classe já registrada apaga a pasta."""

        dummy = self.run_dummy(setup_fails=True)
        self.assertTrue(dummy.cache.name.startswith("tmp-ui-source-"))
        self.assertFalse(dummy.cache.exists(), "a pasta das fontes sobrou depois da falha do preparo")

    def test_a20_the_source_folder_is_removed_after_a_normal_run(self) -> None:
        """Sem falha, a pasta das fontes existe durante a classe e some ao fim dela."""

        dummy = self.run_dummy(setup_fails=False)
        self.assertFalse(dummy.cache.exists(), "a pasta das fontes sobrou depois da classe")


# --- Processo real: ui start e ui stop ------------------------------------------------------------


class InstanceProcessTests(BigSourceTestCase):
    """`python -m editor ui start|stop` com o processo, o registro e os FFmpeg filhos reais."""

    def start(self, workdir: Path) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
        """`ui start --no-open` pela CLI real."""

        return run_cli("ui", "start", "--workdir", str(workdir), "--no-open", "--json")

    def stop(self, workdir: Path) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
        """`ui stop` pela CLI real."""

        return run_cli("ui", "stop", "--workdir", str(workdir), "--json")

    def test_start_twice_reuses_the_instance_and_stop_leaves_no_process_behind(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, self.big_plan(), names=("big.mp4",))
            first, envelope = self.start(workdir)
            self.assertEqual(first.returncode, 0, first.stderr)
            # O envelope é a única saída: uma linha no stdout e nada no stderr.
            self.assertEqual(first.stdout.count("\n"), 1)
            self.assertEqual(first.stderr, "")
            data = envelope["data"]
            self.assertEqual(envelope["command"], "ui start")
            self.assertEqual(data["state"], "started")
            self.assertRegex(data["url"], rf"^http://127\.0\.0\.1:{data['port']}/\?token=[A-Za-z0-9_-]{{43}}$")
            self.assertTrue(process_alive(data["pid"]))
            registry = workdir / ".tmp" / "ui-instance.json"
            self.assertTrue(registry.is_file() and not registry.is_symlink())

            second, again = self.start(workdir)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(again["data"], {**data, "state": "running"})

            # Um stream aberto mantém um FFmpeg filho; o servidor responde com o token da URL.
            client = Client(data["port"])
            token = data["url"].split("token=", 1)[1]
            self.assertEqual(client.login(token).status, 302)
            self.assertEqual(client.get("/api/state").status, 200)
            marker = workdir.name
            connection = socket.socket()
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            connection.settimeout(30)
            connection.connect(("127.0.0.1", data["port"]))
            connection.sendall(
                f"GET /api/stream?t=0&res=full HTTP/1.0\r\nHost: 127.0.0.1:{data['port']}\r\n"
                f"Cookie: {client.cookie}\r\n\r\n".encode()
            )
            try:
                self.assertIn(b"200", connection.recv(64))
                if WINDOWS:
                    self.assertTrue(wait_until(lambda: ffmpeg_pids_using(marker), message="FFmpeg do stream não apareceu"))
                scripts = list((workdir / ".tmp").glob(f"{LIVE_FILTER_PREFIX}*.txt"))
                self.assertEqual(len(scripts), 1, "o stream em andamento mantém o script do filtro em .tmp")
                (workdir / ".tmp" / "preview-em-uso.tmp").write_text("não é do render ao vivo", encoding="utf-8")

                stopped, envelope = self.stop(workdir)
                self.assertEqual(stopped.returncode, 0, stopped.stderr)
                self.assertEqual(envelope["data"], {"state": "stopped"})
            finally:
                connection.close()
            self.assertTrue(wait_until(lambda: not process_alive(data["pid"]), message="o servidor continua vivo"))
            self.assertFalse(registry.exists())
            # O encerramento à força não deixa o script do filtro, e o resto de `.tmp` não é tocado.
            self.assertEqual(list((workdir / ".tmp").glob(f"{LIVE_FILTER_PREFIX}*")), [])
            self.assertTrue((workdir / ".tmp" / "preview-em-uso.tmp").is_file())
            if WINDOWS:
                self.assertEqual(ffmpeg_pids_using(marker), [])
            with self.assertRaises((ConnectionError, OSError)):
                client.get("/api/state")

            again_stop, envelope = self.stop(workdir)
            self.assertEqual(again_stop.returncode, 0)
            self.assertEqual(envelope["data"], {"state": "not_running"})

    def test_start_without_a_plan_uses_the_current_folder_and_does_not_lock_it(self) -> None:
        with ui_workdir() as workdir:
            # Sem `--workdir` vale o diretório atual; sem `plan.json` a interface abre e mostra o estado "missing".
            started, envelope = run_cli("ui", "start", "--no-open", "--json", cwd=workdir)
            self.assertEqual(started.returncode, 0, started.stderr)
            data = envelope["data"]
            self.assertEqual(data["state"], "started")
            client = Client(data["port"])
            self.assertEqual(client.login(data["url"].split("token=", 1)[1]).status, 302)
            state = wait_until(
                lambda: (lambda reading: reading if reading["state"] != "loading" else None)(
                    client.get("/api/state").json["data"]
                ),
                message="o estado não saiu de loading",
            )
            self.assertEqual((state["state"], state["error"]["code"], state["workdir_name"]), ("missing", "PLAN_REQUIRED", workdir.name))
            # O servidor não usa o trabalho como diretório atual: no Windows renomear a pasta falha se algum processo a usa.
            renamed = workdir.with_name(workdir.name + "-renamed")
            os.rename(workdir, renamed)
            os.rename(renamed, workdir)
            stopped, envelope = run_cli("ui", "stop", "--json", cwd=workdir)
            self.assertEqual((stopped.returncode, envelope["data"]), (0, {"state": "stopped"}))

    def test_start_opens_the_browser_on_the_url_unless_told_not_to(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            # `start_ui` em processo cria o servidor de verdade; o `Popen` solto no retorno avisa que o filho segue vivo.
            with patch.object(ui_instance.webbrowser, "open") as opened, warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                started = ui_instance.start_ui(workdir)
                reused = ui_instance.start_ui(workdir)
                quiet = ui_instance.start_ui(workdir, open_browser=False)
            self.assertEqual((started["state"], reused["state"], quiet["state"]), ("started", "running", "running"))
            self.assertEqual({started["pid"], reused["pid"], quiet["pid"]}, {started["pid"]})
            self.assertEqual({started["url"], reused["url"], quiet["url"]}, {started["url"]})
            # Abre o navegador na URL com o token a cada `start` sem `--no-open`, também ao reaproveitar a instância.
            self.assertEqual(opened.call_args_list, [call(started["url"]), call(reused["url"])])
            self.assertEqual(ui_instance.stop_ui(workdir), {"state": "stopped"})

    def test_stop_without_instance_reports_not_running(self) -> None:
        with ui_workdir() as workdir:
            result, envelope = self.stop(workdir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(envelope["data"], {"state": "not_running"})
            # Um `stop` sem instância não cria registro.
            self.assertFalse((workdir / ".tmp" / "ui-instance.json").exists())

    def test_a_stale_registry_is_treated_as_absent_and_replaced(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            # Registro de processo que já morreu: porta sem ninguém escutando.
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            dead_port = listener.getsockname()[1]
            listener.close()
            stale = {"pid": 999999, "port": dead_port, "token": "x" * 43, "instance_id": "0" * 32}
            (workdir / ".tmp" / "ui-instance.json").write_text(json.dumps(stale), encoding="utf-8")
            stopped, envelope = self.stop(workdir)
            self.assertEqual(envelope["data"], {"state": "not_running"})
            self.assertFalse((workdir / ".tmp" / "ui-instance.json").exists())
            (workdir / ".tmp" / "ui-instance.json").write_text(json.dumps(stale), encoding="utf-8")
            started, envelope = self.start(workdir)
            self.assertEqual(started.returncode, 0, started.stderr)
            self.assertEqual(envelope["data"]["state"], "started")
            self.assertNotEqual(envelope["data"]["pid"], stale["pid"])
            self.assertEqual(ui_instance.read_instance(workdir).pid, envelope["data"]["pid"])

    def test_a_forged_registry_never_makes_stop_kill_another_process(self) -> None:
        with ui_workdir() as real, ui_workdir() as forged:
            self.install(real, simple_plan())
            started, envelope = self.start(real)
            self.assertEqual(started.returncode, 0, started.stderr)
            instance = ui_instance.read_instance(real)
            victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdout=subprocess.DEVNULL)
            self.addCleanup(self.reap_process, victim)
            # Registro de outro trabalho com a porta e a identidade de um servidor real, mas o pid de outro programa.
            tampered = {"pid": victim.pid, "port": instance.port, "token": instance.token, "instance_id": instance.instance_id}
            (forged / ".tmp" / "ui-instance.json").write_text(json.dumps(tampered), encoding="utf-8")
            result, answer = self.stop(forged)
            self.assertEqual((result.returncode, answer["data"]), (0, {"state": "not_running"}))
            self.assertIsNone(victim.poll(), "o stop encerrou um processo que o registro forjado apontava")
            self.assertTrue(ui_instance.probe(instance), "o stop encerrou o servidor de outro trabalho")
            self.assertFalse((forged / ".tmp" / "ui-instance.json").exists())
            # O registro verdadeiro continua funcionando.
            _, answer = self.stop(real)
            self.assertEqual(answer["data"], {"state": "stopped"})
            self.assertTrue(wait_until(lambda: not process_alive(envelope["data"]["pid"])))

    @unittest.skipUnless(WINDOWS, "junção é um conceito do Windows")
    def test_a_tmp_folder_replaced_by_a_junction_is_never_trusted_or_touched(self) -> None:
        with ui_workdir() as workdir, ui_workdir() as elsewhere:
            self.install(workdir, simple_plan())
            valid = {"pid": 1, "port": 1, "token": "a" * 43, "instance_id": "0" * 32}
            outside = elsewhere / ".tmp" / "ui-instance.json"
            outside.write_text(json.dumps(valid), encoding="utf-8")
            shutil.rmtree(workdir / ".tmp")
            junction = workdir / ".tmp"
            make_directory_link(junction, elsewhere / ".tmp")
            try:
                self.assertIsNone(ui_instance.read_instance(workdir))
                started, envelope = self.start(workdir)
                self.assertEqual((started.returncode, envelope["error"]["code"]), (5, "WORKDIR_INVALID"))
                stopped, envelope = self.stop(workdir)
                self.assertEqual(envelope["data"], {"state": "not_running"})
                with self.assertRaises(CliError):
                    ui_instance.write_instance(workdir, ui_instance.Instance(2, 2, "b" * 43, "1" * 32))
                # Nada foi lido, apagado nem escrito pela junção.
                self.assertEqual(json.loads(outside.read_text(encoding="utf-8")), valid)
            finally:
                remove_directory_link(junction)

    @staticmethod
    def reap_process(process: subprocess.Popen[bytes]) -> None:
        """Mata o processo de apoio do teste e recolhe o status."""

        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)

    def test_malformed_or_hostile_registries_are_ignored(self) -> None:
        with ui_workdir() as workdir:
            registry = workdir / ".tmp" / "ui-instance.json"
            valid = {"pid": 1, "port": 1, "token": "a" * 43, "instance_id": "0" * 32}
            for payload in (
                "isto não é json", "[]", json.dumps({**valid, "extra": 1}), json.dumps({**valid, "pid": True}),
                json.dumps({**valid, "port": 70000}), json.dumps({**valid, "token": "../etc"}),
                json.dumps({**valid, "instance_id": "XYZ"}), '{"pid": 1, "pid": 2}', "x" * 5000,
            ):
                with self.subTest(payload=payload[:30]):
                    registry.write_text(payload, encoding="utf-8")
                    self.assertIsNone(ui_instance.read_instance(workdir))
            registry.write_text(json.dumps(valid), encoding="utf-8")
            self.assertEqual(ui_instance.read_instance(workdir), ui_instance.Instance(1, 1, "a" * 43, "0" * 32))

    def test_start_failures_are_public_errors(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            exits_at_once = [sys.executable, "-c", "raise SystemExit(3)"]
            never_ready = [sys.executable, "-c", "import time; time.sleep(60)"]
            for name, command, timeout in (("morre", exits_at_once, 30.0), ("não responde", never_ready, 1.0)):
                with self.subTest(name):
                    def spawn(root: Path, command: list[str] = command) -> subprocess.Popen[bytes]:
                        """Substitui o servidor por um processo que morre ou nunca responde."""

                        return subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

                    with patch.object(ui_instance, "_spawn_server", spawn), patch.object(ui_instance, "START_TIMEOUT_S", timeout):
                        with self.assertRaises(CliError) as caught:
                            ui_instance.start_ui(workdir, open_browser=False)
                    self.assertEqual(caught.exception.code, "UI_START_FAILED")
                    self.assertEqual(caught.exception.exit_code, 6)
                    self.assertFalse((workdir / ".tmp" / "ui-instance.json").exists())

    def test_cli_argument_and_workdir_errors(self) -> None:
        with ui_workdir() as workdir:
            for arguments, code in (
                (("ui", "start", "--workdir", "relativo", "--json"), "WORKDIR_INVALID"),
                (("ui", "start", "--workdir", str(workdir / "nao-existe"), "--json"), "WORKDIR_INVALID"),
                (("ui", "stop", "--workdir", "relativo", "--json"), "WORKDIR_INVALID"),
                (("ui", "--json"), "ARGUMENT_INVALID"),
                (("ui", "start", "--workdir", str(workdir), "--abrir", "--json"), "ARGUMENT_INVALID"),
                (("ui", "restart", "--json"), "ARGUMENT_INVALID"),
            ):
                with self.subTest(arguments=arguments):
                    result, envelope = run_cli(*arguments)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(envelope["error"]["code"], code)
            self.assertFalse((workdir / ".tmp" / "ui-instance.json").exists())

    # --- Phase 9, passo 7: trava de ciclo de vida compartilhada por `ui start` e `ui clean`, e códigos do `ui clean` ---

    LOCK_NAME = ".ui-lifecycle.lock"
    """Nome do arquivo de trava em `.tmp` do trabalho: é parte do contrato lido por `capabilities`."""

    def hold_lock(self, workdir: Path) -> subprocess.Popen[bytes]:
        """Faz de um processo vivo à parte (que dorme) o dono da trava de ciclo de vida do trabalho."""

        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdout=subprocess.DEVNULL)
        self.addCleanup(self.reap_process, holder)
        (workdir / ".tmp" / self.LOCK_NAME).write_text(str(holder.pid), encoding="ascii")
        return holder

    def spawn_start(self, workdir: Path) -> subprocess.Popen[str]:
        """`ui start` pela CLI real sem esperar o fim, para observar o que ele faz enquanto a trava está ocupada."""

        process = subprocess.Popen(
            [sys.executable, "-m", "editor", "ui", "start", "--workdir", str(workdir), "--no-open", "--json"],
            cwd=PROJECT_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        return process

    def test_the_lock_file_name_is_part_of_the_documented_contract(self) -> None:
        self.assertEqual(ui_instance.LIFECYCLE_LOCK_NAME, self.LOCK_NAME)

    def test_start_waits_while_a_live_process_holds_the_lifecycle_lock_and_goes_on_when_it_is_released(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            self.hold_lock(workdir)
            registry = workdir / ".tmp" / "ui-instance.json"
            starting = self.spawn_start(workdir)
            # Enquanto o dono vive, o `ui start` espera: não sobe servidor nem desiste logo.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                self.assertIsNone(starting.poll(), "o ui start não esperou a trava ocupada")
                self.assertFalse(registry.exists(), "o ui start subiu um servidor com a trava ocupada")
                time.sleep(0.1)
            (workdir / ".tmp" / self.LOCK_NAME).unlink()  # o dono a libera
            stdout, stderr = starting.communicate(timeout=120)
            self.assertEqual(starting.returncode, 0, stdout + stderr)
            self.assertEqual(json.loads(stdout)["data"]["state"], "started")
            self.assertFalse((workdir / ".tmp" / self.LOCK_NAME).exists(), "o ui start deixou a trava para trás")
            self.assertEqual(self.stop(workdir)[1]["data"], {"state": "stopped"})

    def test_an_orphan_lock_of_a_dead_process_is_recovered_by_start_and_by_clean(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            lock = workdir / ".tmp" / self.LOCK_NAME
            holder = self.hold_lock(workdir)
            holder.kill()
            holder.wait(timeout=10)
            cleaned, envelope = self.clean(workdir)
            self.assertEqual((cleaned.returncode, envelope["data"]["state"]), (0, "empty"), cleaned.stdout)
            self.assertFalse(lock.exists(), "a trava órfã não foi recuperada nem liberada")
            lock.write_text(str(holder.pid), encoding="ascii")
            started, envelope = self.start(workdir)
            self.assertEqual((started.returncode, envelope["data"]["state"]), (0, "started"), started.stdout)
            self.assertFalse(lock.exists())
            self.assertEqual(self.stop(workdir)[1]["data"], {"state": "stopped"})

    def test_clean_is_refused_as_busy_while_another_live_process_holds_the_lifecycle_lock(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            directory = ui_review._cache_directory(workdir)
            survivor = directory / ("a" * 32 + ".part")
            survivor.write_bytes(b"deve sobreviver")
            ui_review._record_owned(survivor, None)
            holder = self.hold_lock(workdir)
            # `ui clean` não espera a trava (o `ui start` espera dezenas de segundos): a recusa é imediata. Medido em processo,
            # sem o custo de subir o interpretador; o limite é folgado para a máquina e muito abaixo de qualquer espera.
            began = time.monotonic()
            with self.assertRaises(CliError) as refused:
                ui_instance.clean_ui(workdir)
            elapsed = time.monotonic() - began
            self.assertEqual(refused.exception.code, "UI_CLEAN_BUSY")
            self.assertLess(elapsed, 2.0, "o ui clean esperou a trava ocupada em vez de recusar na hora")
            result, envelope = self.clean(workdir)
            self.assertEqual((result.returncode, envelope["error"]["code"], envelope["error"]["exit_code"]),
                             (6, "UI_CLEAN_BUSY", 6), result.stdout)
            self.assertNotIn(workdir.name, result.stdout + result.stderr)
            self.assertEqual(survivor.read_bytes(), b"deve sobreviver")
            self.assertEqual((workdir / ".tmp" / self.LOCK_NAME).read_text(encoding="ascii"), str(holder.pid),
                             "a recusa tomou ou apagou a trava de outro processo")

    HOLDER_SCRIPT = "; ".join((
        "import sys, time",
        "from pathlib import Path",
        "from editor.ui import instance",
        "instance.write_instance(Path(sys.argv[1]), instance.Instance(1, 1, 'a' * 43, '0' * 32))",
        "print('held', flush=True)",
        "time.sleep(120)",
    ))
    """Processo que se registra como servidor pelo mesmo ponto que o servidor real (`write_instance`) e fica vivo."""

    def plant_owned_derivative(self, workdir: Path) -> Path:
        """Derivado próprio (`.part` do inventário) no cache do trabalho, o que `ui clean` não pode apagar com o servidor vivo."""

        directory = ui_review._cache_directory(workdir)
        survivor = directory / ("a" * 32 + ".part")
        survivor.write_bytes(b"deve sobreviver")
        ui_review._record_owned(survivor, None)
        return survivor

    def test_clean_is_refused_while_the_server_lives_even_when_the_registry_is_gone(self) -> None:
        """A12: a prova de servidor vivo é a posse que ele mantém, não o registro nem a sonda HTTP.

        Com o registro apagado e o servidor real vivo, `ui clean` recusa com `UI_CLEAN_RUNNING` e não apaga o derivado. O teste
        restaura o registro e encerra o servidor que subiu por `ui stop` (nada fica vivo mesmo se uma asserção falhar).
        """

        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            started, envelope = self.start(workdir)
            self.assertEqual(started.returncode, 0, started.stderr)
            pid = envelope["data"]["pid"]
            registry = workdir / ".tmp" / "ui-instance.json"
            saved = registry.read_bytes()
            survivor = self.plant_owned_derivative(workdir)
            try:
                registry.unlink()
                result, answer = self.clean(workdir)
                self.assertEqual((result.returncode, answer.get("error", {}).get("code")), (5, "UI_CLEAN_RUNNING"), result.stdout)
                self.assertIn("ui stop", answer["error"]["message"])
                self.assertNotIn(workdir.name, result.stdout + result.stderr)
                self.assertEqual(survivor.read_bytes(), b"deve sobreviver", "o ui clean apagou com o servidor vivo")
                self.assertTrue(process_alive(pid))
            finally:
                registry.write_bytes(saved)
                stopped, answer = self.stop(workdir)
            self.assertEqual((stopped.returncode, answer["data"]), (0, {"state": "stopped"}))
            self.assertTrue(wait_until(lambda: not process_alive(pid), message="o servidor do teste continua vivo"))
            self.assertEqual(survivor.read_bytes(), b"deve sobreviver")
            cleaned, answer = self.clean(workdir)
            self.assertEqual((cleaned.returncode, answer["data"]["state"], answer["data"]["files"]), (0, "cleaned", 1), cleaned.stdout)

    def test_the_presence_name_follows_the_directory_identity_and_not_its_path(self) -> None:
        with ui_workdir() as one, ui_workdir() as two:
            name = ui_instance.presence_name(one)
            self.assertRegex(name, r"^Local\\editor-ui-[0-9a-f]{32}$")
            self.assertNotEqual(name, ui_instance.presence_name(two), "dois trabalhos diferentes não podem partilhar a posse")
            self.assertNotIn(one.name, name, "o nome não pode carregar o caminho")
            renamed = one.with_name(one.name + "-renomeada")
            os.rename(one, renamed)
            try:
                self.assertEqual(ui_instance.presence_name(renamed), name, "renomear a pasta mudou a posse")
            finally:
                os.rename(renamed, one)
            self.assertEqual(ui_instance.presence_name(one), name)

    def test_a_volume_without_a_file_index_falls_back_to_the_canonical_path_and_never_shares_a_name_between_workdirs(self) -> None:
        with ui_workdir() as one, ui_workdir() as two:
            real_stat = os.stat

            def without_index(path: Any, *arguments: Any, **options: Any) -> os.stat_result:
                """O mesmo `os.stat`, com o índice de arquivo zerado, como um volume que não o fornece."""

                info = real_stat(path, *arguments, **options)
                return os.stat_result((info.st_mode, 0, info.st_dev, info.st_nlink, info.st_uid, info.st_gid, info.st_size,
                                       info.st_atime, info.st_mtime, info.st_ctime))

            by_identity = ui_instance.presence_name(one)
            with patch.object(ui_instance.os, "stat", without_index):
                first, second, again = (ui_instance.presence_name(one), ui_instance.presence_name(two),
                                        ui_instance.presence_name(one))
            self.assertNotEqual(first, second, "índice zero faria todo trabalho do volume partilhar a posse")
            self.assertEqual(first, again)
            self.assertNotEqual(first, by_identity, "sem índice o nome devia vir do caminho, não da identidade")

    def test_clean_is_refused_while_the_server_lives_after_the_work_folder_is_renamed_and_the_registry_is_gone(self) -> None:
        """A12: a posse é do diretório (volume e índice), então renomear a pasta com a interface aberta não a esconde.

        Servidor real, pasta renomeada, registro apagado: `ui clean` pelo caminho novo recusa com `UI_CLEAN_RUNNING`. O teste
        devolve o nome à pasta, restaura o registro e encerra o servidor por `ui stop`, mesmo se uma asserção falhar.
        O rename só acontece com o plano `ready`: a primeira validação (FFprobe sobre `sources/main.mp4`, na vigia) ainda
        mantém a fonte aberta logo depois do `ui start`, e o Windows recusa o rename com `PermissionError` nessa janela.
        """

        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            started, envelope = self.start(workdir)
            self.assertEqual(started.returncode, 0, started.stderr)
            pid = envelope["data"]["pid"]
            client = Client(envelope["data"]["port"])
            self.assertEqual(client.login(envelope["data"]["url"].split("token=", 1)[1]).status, 302)
            wait_until(lambda: client.get("/api/state").json["data"]["state"] == "ready", message="o plano não ficou pronto")
            saved = (workdir / ".tmp" / "ui-instance.json").read_bytes()
            renamed = workdir.with_name(workdir.name + "-renomeada")
            survivor = None
            try:
                os.rename(workdir, renamed)  # nada na pasta fica aberto, então o Windows deixa renomear (outro teste prova isso)
                survivor = self.plant_owned_derivative(renamed)
                (renamed / ".tmp" / "ui-instance.json").unlink()
                result, answer = self.clean(renamed)
                self.assertEqual((result.returncode, answer.get("error", {}).get("code")), (5, "UI_CLEAN_RUNNING"), result.stdout)
                self.assertNotIn(workdir.name, result.stdout + result.stderr)
                self.assertEqual(survivor.read_bytes(), b"deve sobreviver", "o ui clean apagou com o servidor vivo")
                self.assertTrue(process_alive(pid))
            finally:
                if renamed.exists():
                    os.rename(renamed, workdir)
                (workdir / ".tmp" / "ui-instance.json").write_bytes(saved)
                stopped, answer = self.stop(workdir)
            self.assertEqual((stopped.returncode, answer["data"]), (0, {"state": "stopped"}))
            self.assertTrue(wait_until(lambda: not process_alive(pid), message="o servidor do teste continua vivo"))
            cleaned, answer = self.clean(workdir)
            self.assertEqual((cleaned.returncode, answer["data"]["state"], answer["data"]["files"]), (0, "cleaned", 1), cleaned.stdout)

    def test_the_presence_of_a_server_ends_with_its_process_so_a_killed_server_never_blocks_the_clean(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            survivor = self.plant_owned_derivative(workdir)
            holder = subprocess.Popen([sys.executable, "-c", self.HOLDER_SCRIPT, str(workdir)], cwd=PROJECT_ROOT,
                                      stdout=subprocess.PIPE, text=True)
            self.addCleanup(self.reap_process, holder)
            self.addCleanup(holder.stdout.close)
            self.assertEqual(holder.stdout.readline().strip(), "held")
            # O registro dele aponta uma porta onde ninguém escuta: só a posse prova que ele está vivo.
            registered = ui_instance.read_instance(workdir)
            self.assertIsNotNone(registered)
            self.assertFalse(ui_instance.probe(registered))
            with self.assertRaises(CliError) as refused:
                ui_instance.clean_ui(workdir)
            self.assertEqual((refused.exception.code, refused.exception.exit_code), ("UI_CLEAN_RUNNING", 5))
            self.assertEqual(survivor.read_bytes(), b"deve sobreviver")
            holder.kill()  # sem rodar nenhum `finally`, como o `taskkill /F` do `ui stop`
            holder.wait(timeout=10)
            report = ui_instance.clean_ui(workdir)
            self.assertEqual(report, {"state": "cleaned", "files": 1, "bytes": len(b"deve sobreviver"), "preserved": 0})

    # --- Phase 10, passo 5b (E9): a prova de vida no mapeamento nomeado alcança o servidor sem o registro ---

    FAKE_SERVER_SCRIPT = "; ".join((
        "import os, sys, time",
        "from pathlib import Path",
        "from editor.ui import instance",
        "instance.write_instance(Path(sys.argv[1]), instance.Instance(os.getpid(), int(sys.argv[2]), 'a' * 43, 'c' * 32))",
        "print('held', os.getpid(), flush=True)",
        "time.sleep(120)",
    ))
    """Processo alheio que se faz passar por servidor: toma a posse e registra o próprio pid numa porta onde ninguém responde."""

    def reap_servers(self, workdir: Path, *known: tuple[int, bytes]) -> None:
        """Rede de segurança dos testes de E9: reencerra pelo registro (pid, conteúdo) cada servidor que o teste subiu e ainda vive.

        Em caso de falha da asserção o servidor sem registro não seria alcançado nem pelo `ui_workdir`; restaurar o registro
        dele devolve o caminho de sempre do `ui stop`. Nada fica vivo no fim.
        """

        for pid, registry in known:
            if process_alive(pid):
                (workdir / ".tmp" / "ui-instance.json").write_bytes(registry)
                self.stop(workdir)

    def test_a11_stop_without_the_registry_finds_the_live_server_and_ends_it_with_its_ffmpeg_and_frees_the_port(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, self.big_plan(), names=("big.mp4",))
            started, envelope = self.start(workdir)
            self.assertEqual(started.returncode, 0, started.stderr)
            data = envelope["data"]
            registry = workdir / ".tmp" / "ui-instance.json"
            saved = registry.read_bytes()
            client = Client(data["port"])
            self.assertEqual(client.login(data["url"].split("token=", 1)[1]).status, 302)
            wait_until(lambda: client.get("/api/state").json["data"]["state"] == "ready", message="o plano não ficou pronto")
            marker = workdir.name
            connection = socket.socket()
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            connection.settimeout(30)
            connection.connect(("127.0.0.1", data["port"]))
            connection.sendall(
                f"GET /api/stream?t=0&res=full HTTP/1.0\r\nHost: 127.0.0.1:{data['port']}\r\n"
                f"Cookie: {client.cookie}\r\n\r\n".encode()
            )
            try:
                self.assertIn(b"200", connection.recv(64))
                self.assertTrue(wait_until(lambda: ffmpeg_pids_using(marker), message="FFmpeg do stream não apareceu"))
                registry.unlink()
                self.assertIsNone(ui_instance.read_instance(workdir))
                stopped, answer = self.stop(workdir)
                self.assertEqual((stopped.returncode, answer["data"]), (0, {"state": "stopped"}), stopped.stdout)
            finally:
                connection.close()
                self.reap_servers(workdir, (data["pid"], saved))
            self.assertTrue(wait_until(lambda: not process_alive(data["pid"]), message="o servidor continua vivo"))
            self.assertEqual(ffmpeg_pids_using(marker), [], "sobrou FFmpeg filho do servidor encerrado")
            self.assertEqual(server_count(marker), 0)
            self.assertFalse(registry.exists())
            self.assertFalse(ui_instance.server_presence_held(workdir), "a posse do servidor encerrado continua existindo")
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", data["port"]), timeout=2).close()
            again, answer = self.stop(workdir)
            self.assertEqual((again.returncode, answer["data"]), (0, {"state": "not_running"}))

    def test_a12_start_without_the_registry_retires_the_orphan_after_proving_it_and_boots_exactly_one_server(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            started, envelope = self.start(workdir)
            self.assertEqual(started.returncode, 0, started.stderr)
            old = envelope["data"]
            registry = workdir / ".tmp" / "ui-instance.json"
            saved_old = registry.read_bytes()
            registry.unlink()
            known: list[tuple[int, bytes]] = [(old["pid"], saved_old)]
            try:
                self.assertEqual(server_count(workdir.name), 1)
                second, answer = self.start(workdir)
                self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                new = answer["data"]
                known.append((new["pid"], registry.read_bytes()))
                self.assertEqual(new["state"], "started")
                self.assertRegex(new["url"], rf"^http://127\.0\.0\.1:{new['port']}/\?token=[A-Za-z0-9_-]{{43}}$")
                self.assertNotEqual(new["pid"], old["pid"])
                self.assertTrue(wait_until(lambda: not process_alive(old["pid"]), message="o servidor órfão continua vivo"))
                self.assertTrue(process_alive(new["pid"]))
                self.assertTrue(wait_until(lambda: server_count(workdir.name) == 1, message="não sobrou um servidor só"))
                # O servidor novo é o registrado, tem a posse (o antigo já a tinha liberado) e atende com o token novo.
                registered = ui_instance.read_instance(workdir)
                self.assertEqual((registered.pid, registered.port), (new["pid"], new["port"]))
                self.assertEqual(ui_instance.read_presence(workdir),
                                 ui_instance.Presence(new["pid"], new["port"], registered.instance_id))
                client = Client(new["port"])
                self.assertEqual(client.login(new["url"].split("token=", 1)[1]).status, 302)
                if old["port"] != new["port"]:
                    with self.assertRaises(OSError):
                        socket.create_connection(("127.0.0.1", old["port"]), timeout=2).close()
                stopped, answer = self.stop(workdir)
                self.assertEqual((stopped.returncode, answer["data"]), (0, {"state": "stopped"}))
                self.assertTrue(wait_until(lambda: not process_alive(new["pid"]), message="o servidor novo continua vivo"))
                self.assertEqual(server_count(workdir.name), 0)
            finally:
                self.reap_servers(workdir, *known)

    def test_a13_a_process_that_took_the_pid_of_a_dead_server_is_never_terminated(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdout=subprocess.DEVNULL)
            self.addCleanup(self.reap_process, victim)
            registry = workdir / ".tmp" / "ui-instance.json"
            # Registro apagado e nenhum servidor do trabalho: não há o que encerrar.
            result, answer = self.stop(workdir)
            self.assertEqual((result.returncode, answer["data"]), (0, {"state": "not_running"}))
            self.assertIsNone(victim.poll())
            # O pid do servidor morto agora é de outro programa, na porta onde ninguém responde: `stop` o deixa em paz.
            stale = {"pid": victim.pid, "port": free_port(), "token": "x" * 43, "instance_id": "0" * 32}
            registry.write_text(json.dumps(stale), encoding="utf-8")
            result, answer = self.stop(workdir)
            self.assertEqual((result.returncode, answer["data"]), (0, {"state": "not_running"}))
            self.assertIsNone(victim.poll(), "o stop encerrou um processo alheio que ocupava o pid do registro")
            self.assertFalse(registry.exists())
            # `start` por cima do mesmo registro velho sobe um servidor novo sem tocar no pid alheio.
            registry.write_text(json.dumps(stale), encoding="utf-8")
            result, answer = self.start(workdir)
            self.assertEqual((result.returncode, answer["data"]["state"]), (0, "started"), result.stdout)
            self.assertNotEqual(answer["data"]["pid"], victim.pid)
            self.assertIsNone(victim.poll(), "o start encerrou um processo alheio que ocupava o pid do registro")
            result, answer = self.stop(workdir)
            self.assertEqual((result.returncode, answer["data"]), (0, {"state": "stopped"}))
            self.assertIsNone(victim.poll())

    def test_a_held_presence_that_the_port_does_not_confirm_is_refused_and_nothing_is_ended_or_started(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            dead_port = free_port()
            holder = subprocess.Popen([sys.executable, "-c", self.FAKE_SERVER_SCRIPT, str(workdir), str(dead_port)],
                                      cwd=PROJECT_ROOT, stdout=subprocess.PIPE, text=True)
            self.addCleanup(self.reap_process, holder)
            self.addCleanup(holder.stdout.close)
            label, real_pid = holder.stdout.readline().split()
            self.assertEqual(label, "held")
            real_pid = int(real_pid)  # o `Popen` é o lançador do venv; quem toma a posse é o interpretador real
            registry = workdir / ".tmp" / "ui-instance.json"
            before = registry.read_bytes()
            presence = ui_instance.read_presence(workdir)
            self.assertEqual((presence.pid, presence.port), (real_pid, dead_port))
            self.assertFalse(ui_instance.probe(presence), "a porta sem servidor não pode provar a identidade")
            for command, code in ((self.stop, "UI_STOP_FAILED"), (self.start, "UI_START_FAILED")):
                with self.subTest(code):
                    result, answer = command(workdir)
                    self.assertEqual((result.returncode, answer["error"]["code"], answer["error"]["exit_code"]),
                                     (6, code, 6), result.stdout)
                    self.assertNotIn(workdir.name, result.stdout + result.stderr)
                    self.assertNotIn(str(PROJECT_ROOT), result.stdout + result.stderr)
                    self.assertTrue(process_alive(real_pid), "o pid do mapeamento foi encerrado sem a identidade provada")
                    self.assertEqual(registry.read_bytes(), before, "a recusa mexeu no registro")
                    self.assertEqual(server_count(workdir.name), 0, "a recusa subiu um servidor ao lado da posse")
            refused, answer = self.clean(workdir)
            self.assertEqual((refused.returncode, answer["error"]["code"]), (5, "UI_CLEAN_RUNNING"), refused.stdout)
            holder.kill()  # sem rodar nenhum `finally`, como o `taskkill /F`
            holder.wait(timeout=10)
            self.assertTrue(wait_until(lambda: not ui_instance.server_presence_held(workdir), message="a posse não acabou"))
            stopped, answer = self.stop(workdir)
            self.assertEqual((stopped.returncode, answer["data"]), (0, {"state": "not_running"}))
            started, answer = self.start(workdir)
            self.assertEqual((started.returncode, answer["data"]["state"]), (0, "started"), started.stdout)
            self.assertEqual(self.stop(workdir)[1]["data"], {"state": "stopped"})

    def test_a_presence_mapping_that_cannot_be_read_counts_as_held_so_stop_start_and_clean_refuse(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            pack = ui_instance._PRESENCE_RECORD.pack
            valid_id = bytes(range(16))
            planted = (
                ("marca errada", b"XXXX" + pack(b"", 7, 80, valid_id)[4:]),
                ("só zeros", bytes(ui_instance._PRESENCE_RECORD.size)),
                ("pid zero", pack(ui_instance._PRESENCE_MAGIC, 0, 80, valid_id)),
                ("porta zero", pack(ui_instance._PRESENCE_MAGIC, 7, 0, valid_id)),
                ("porta acima de 65535", pack(ui_instance._PRESENCE_MAGIC, 7, 65536, valid_id)),
                ("mais curto que o layout", b"EUI1"),
            )
            for label, record in planted:
                with self.subTest(label):
                    release = plant_presence(workdir, record)
                    try:
                        self.assertIsNone(ui_instance.read_presence(workdir))
                        self.assertTrue(ui_instance.server_presence_held(workdir))
                        for refused, code in (
                            (ui_instance.stop_ui, "UI_STOP_FAILED"),
                            (lambda path: ui_instance.start_ui(path, open_browser=False), "UI_START_FAILED"),
                            (ui_instance.clean_ui, "UI_CLEAN_RUNNING"),
                        ):
                            with self.assertRaises(CliError) as caught:
                                refused(workdir)
                            self.assertEqual(caught.exception.code, code)
                            self.assertNotIn(workdir.name, caught.exception.message)
                        self.assertFalse((workdir / ".tmp" / "ui-instance.json").exists(), "a recusa subiu um servidor")
                    finally:
                        release()
                    self.assertFalse(ui_instance.server_presence_held(workdir))
            self.assertEqual(ui_instance.stop_ui(workdir), {"state": "not_running"})

    def test_the_presence_mapping_carries_pid_port_and_identity_but_never_the_token_and_ends_with_the_server(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            self.assertIsNone(ui_instance.read_presence(workdir))
            started, envelope = self.start(workdir)
            self.assertEqual(started.returncode, 0, started.stderr)
            data = envelope["data"]
            registered = ui_instance.read_instance(workdir)
            presence = ui_instance.read_presence(workdir)
            self.assertEqual(presence, ui_instance.Presence(registered.pid, registered.port, registered.instance_id))
            self.assertEqual((presence.pid, presence.port), (data["pid"], data["port"]))
            self.assertTrue(ui_instance.probe(presence), "o mapeamento deve levar a um servidor que responde com a identidade dele")
            self.assertEqual(ui_instance.presence_data_name(workdir), ui_instance.presence_name(workdir) + "-data")
            # O conteúdo bruto do objeto (a página inteira, ou o arquivo) tem a marca e a identidade, e nada do token.
            raw = raw_presence(workdir)
            self.assertEqual(raw[:4], b"EUI1")
            self.assertIn(bytes.fromhex(registered.instance_id), raw)
            self.assertNotIn(registered.token.encode(), raw)
            self.assertTrue(ui_instance.server_presence_held(workdir))
            stopped, answer = self.stop(workdir)
            self.assertEqual((stopped.returncode, answer["data"]), (0, {"state": "stopped"}))
            self.assertIsNone(ui_instance.read_presence(workdir), "o dado de um servidor morto não pode sobrar")
            self.assertFalse(ui_instance.server_presence_held(workdir))

    def test_a15_the_normal_sequence_with_a_registry_keeps_the_states_it_always_had(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            first, answer = self.start(workdir)
            self.assertEqual((first.returncode, answer["data"]["state"]), (0, "started"), first.stdout)
            again, repeated = self.start(workdir)
            self.assertEqual(again.returncode, 0, again.stdout)
            self.assertEqual(repeated["data"], {**answer["data"], "state": "running"})
            refused, answer_clean = self.clean(workdir)
            self.assertEqual((refused.returncode, answer_clean["error"]["code"]), (5, "UI_CLEAN_RUNNING"), refused.stdout)
            stopped, answer_stop = self.stop(workdir)
            self.assertEqual((stopped.returncode, answer_stop["data"]), (0, {"state": "stopped"}))
            self.assertTrue(wait_until(lambda: not process_alive(answer["data"]["pid"]), message="o servidor continua vivo"))
            idle, answer_idle = self.stop(workdir)
            self.assertEqual((idle.returncode, answer_idle["data"]), (0, {"state": "not_running"}))
            cleaned, answer_clean = self.clean(workdir)
            self.assertEqual((cleaned.returncode, answer_clean["data"]["state"]), (0, "empty"), cleaned.stdout)

    def test_a_stale_leftover_of_an_interrupted_lock_recovery_is_swept_on_the_next_lock_by_its_exact_name_only(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            tmp = workdir / ".tmp"
            leftover = tmp / ".ui-lifecycle.lock.0123abcd.stale"
            leftover.write_bytes(b"123")
            external = workdir / "preservado.txt"
            external.write_bytes(b"preservar")
            alias = tmp / ".ui-lifecycle.lock.fedcba98.stale"
            os.link(external, alias)  # alias físico: não é só nosso, não se mexe
            folder = tmp / ".ui-lifecycle.lock.89abcdef.stale"
            folder.mkdir()
            decoys = [tmp / ".ui-lifecycle.lock.0123abcd.stale.bak", tmp / ".ui-lifecycle.lock.ZZZZZZZZ.stale",
                      tmp / "ui-lifecycle.lock.0123abcd.stale", tmp / ".ui-lifecycle.lock.0123abc.stale"]
            for decoy in decoys:
                decoy.write_bytes(b"outro arquivo")
            self.assertEqual(ui_instance.clean_ui(workdir)["state"], "empty")
            self.assertFalse(leftover.exists(), "a sobra da recuperação interrompida não foi removida")
            self.assertTrue(all(decoy.exists() for decoy in decoys), "um nome fora do padrão exato foi apagado")
            self.assertTrue(folder.is_dir())
            self.assertEqual(alias.read_bytes(), b"preservar")
            self.assertEqual(external.read_bytes(), b"preservar")
            self.assertFalse((tmp / self.LOCK_NAME).exists())

    def test_an_access_denied_while_the_previous_owner_deletes_the_lock_is_retried_and_only_a_lasting_one_is_refused(self) -> None:
        """Windows nega o acesso (e o arquivo já não aparece) enquanto o dono anterior ainda apaga a trava: é passageiro.

        Visto na prova ampla: dois `ui start` seguidos sob carga, o segundo chegou nesse instante e saiu com `WORKDIR_INVALID`
        em vez de esperar o dono liberar. A negação aqui dura 0,3 s de tempo real (várias tentativas, não só a primeira) e a
        trava tem de ser tomada ao fim; só uma negação que dura além do prazo curto (`.tmp` sem permissão) é recusa.
        Com a tolerância em zero (`_LOCK_TRANSIENT_S = 0`) este teste falha: a primeira negação já viraria `WORKDIR_INVALID`.
        """

        with ui_workdir() as workdir:
            lock = workdir / ".tmp" / self.LOCK_NAME
            busy = CliError(code="UI_CLEAN_BUSY", message="ocupada", exit_code=6)
            real_open = os.open
            denial_s = 0.3
            began = time.monotonic()
            attempts: list[float] = []

            def flaky(path: Any, flags: int, mode: int = 0o777, **options: Any) -> int:
                """Nega o acesso a toda tentativa de criar a trava nos primeiros 0,3 s, como o Windows com exclusão pendente."""

                if str(path).endswith(self.LOCK_NAME) and time.monotonic() - began < denial_s:
                    attempts.append(time.monotonic() - began)
                    raise PermissionError(13, "acesso negado: exclusão pendente")
                return real_open(path, flags, mode, **options)

            with patch.object(ui_instance.os, "open", flaky):
                with ui_instance.lifecycle_lock(workdir, wait_s=0.0, busy=busy):
                    self.assertTrue(lock.exists(), "a trava devia ter sido tomada depois da negação passageira")
            self.assertGreaterEqual(time.monotonic() - began, denial_s, "a trava foi tomada antes de a negação acabar")
            self.assertGreater(len(attempts), 2, "a operação desistiu cedo em vez de repetir durante a negação")
            self.assertFalse(lock.exists())

            def always(path: Any, flags: int, mode: int = 0o777, **options: Any) -> int:
                """Nega sempre: `.tmp` que o processo não consegue gravar."""

                if str(path).endswith(self.LOCK_NAME):
                    raise PermissionError(13, "acesso negado")
                return real_open(path, flags, mode, **options)

            with patch.object(ui_instance.os, "open", always), patch.object(ui_instance, "_LOCK_TRANSIENT_S", 0.3):
                with self.assertRaises(CliError) as refused:
                    with ui_instance.lifecycle_lock(workdir, wait_s=0.0, busy=busy):
                        self.fail("a trava não podia ser tomada")
            self.assertEqual(refused.exception.code, "WORKDIR_INVALID")

    def test_a_lock_still_being_written_is_not_taken_but_an_old_unreadable_one_is(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            lock = workdir / ".tmp" / self.LOCK_NAME
            lock.write_bytes(b"")  # criada agora e ainda sem o pid: o dono está escrevendo
            busy, envelope = self.clean(workdir)
            self.assertEqual((busy.returncode, envelope["error"]["code"]), (6, "UI_CLEAN_BUSY"), busy.stdout)
            self.assertTrue(lock.exists())
            old = time.time() - 600
            os.utime(lock, (old, old))  # sem pid e velha: ninguém a escreve mais
            cleaned, envelope = self.clean(workdir)
            self.assertEqual((cleaned.returncode, envelope["data"]["state"]), (0, "empty"), cleaned.stdout)
            self.assertFalse(lock.exists())

    def test_two_simultaneous_starts_boot_a_single_server_and_both_report_it(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            processes = [self.spawn_start(workdir) for _ in range(2)]
            outputs = [process.communicate(timeout=180) for process in processes]
            for process, (stdout, stderr) in zip(processes, outputs):
                self.assertEqual(process.returncode, 0, stdout + stderr)
            answers = [json.loads(stdout)["data"] for stdout, _ in outputs]
            self.assertEqual(sorted(item["state"] for item in answers), ["running", "started"])
            self.assertEqual({(item["pid"], item["port"]) for item in answers}, {(answers[0]["pid"], answers[0]["port"])})
            self.assertEqual(ui_instance.read_instance(workdir).pid, answers[0]["pid"])
            self.assertFalse((workdir / ".tmp" / self.LOCK_NAME).exists())
            self.assertEqual(self.stop(workdir)[1]["data"], {"state": "stopped"})

    def test_the_lock_is_released_when_start_fails_and_when_clean_ends(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            lock = workdir / ".tmp" / self.LOCK_NAME

            def never_ready(root: Path) -> subprocess.Popen[bytes]:
                """Servidor que nunca responde."""

                return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            with patch.object(ui_instance, "_spawn_server", never_ready), patch.object(ui_instance, "START_TIMEOUT_S", 1.0):
                with self.assertRaises(CliError) as caught:
                    ui_instance.start_ui(workdir, open_browser=False)
            self.assertEqual(caught.exception.code, "UI_START_FAILED")
            self.assertFalse(lock.exists(), "a falha do start deixou a trava ocupada")
            self.assertEqual(ui_instance.clean_ui(workdir)["state"], "empty")
            self.assertFalse(lock.exists(), "o clean deixou a trava ocupada")

    def test_clean_refusals_have_stable_codes_and_messages_without_the_work_path(self) -> None:
        with ui_workdir() as workdir, ui_workdir() as elsewhere:
            self.install(workdir, simple_plan())
            guarded = elsewhere / ".tmp" / "preservar.txt"
            guarded.write_bytes(b"preservar")

            def refused(label: str, code: str, exit_code: int) -> None:
                """Roda `clean_ui` e confere o erro público: código estável, saída e mensagem sem caminho nem `PLAYBACK_FAILED`."""

                with self.subTest(label):
                    with self.assertRaises(CliError) as caught:
                        ui_instance.clean_ui(workdir)
                    error = caught.exception
                    self.assertEqual((error.code, error.exit_code), (code, exit_code))
                    self.assertNotIn(str(workdir), error.message)
                    self.assertNotIn(workdir.name, error.message)
                    self.assertNotEqual(error.code, "PLAYBACK_FAILED")
                    self.assertNotIn("reproduzir", error.message)

            # Cache sem marcador de propriedade: não se prova próprio.
            directory = workdir / ".tmp" / ui_review.CACHE_DIRECTORY
            directory.mkdir()
            (directory / "notas.txt").write_bytes(b"preservar")
            refused("sem marcador", "UI_CLEAN_NOT_OWNED", 5)
            self.assertEqual((directory / "notas.txt").read_bytes(), b"preservar")
            shutil.rmtree(directory)
            # Alias físico de arquivo do operador dentro do cache.
            directory = ui_review._cache_directory(workdir)
            external = workdir / "preservado.txt"
            external.write_bytes(b"preservar")
            alias = directory / ("a" * 32 + ".part")
            os.link(external, alias)
            refused("alias físico", "UI_CLEAN_UNSAFE", 5)
            alias.unlink()
            self.assertEqual(external.read_bytes(), b"preservar")
            owned = directory / ("b" * 32 + ".part")
            owned.write_bytes(b"derivado")
            ui_review._record_owned(owned, None)
            if WINDOWS:
                # Falha real de E/S: no Windows o arquivo aberto sem compartilhar a exclusão não pode ser apagado.
                with open(owned, "rb"):
                    refused("falha ao apagar", "UI_CLEAN_FAILED", 6)
                self.assertTrue(owned.exists())
            self.assertEqual(ui_instance.clean_ui(workdir),
                             {"state": "cleaned", "files": 1, "bytes": len(b"derivado"), "preserved": 0})
            if WINDOWS:
                # Junction no lugar do cache: nunca é seguida.
                make_directory_link(directory, elsewhere / ".tmp")
                try:
                    refused("junction", "UI_CLEAN_UNSAFE", 5)
                    self.assertEqual(guarded.read_bytes(), b"preservar")
                finally:
                    remove_directory_link(directory)

    # --- Phase 11, passo 4: `ui clean` e os planos de `plans/` (A14, A19) ---

    @staticmethod
    def write_extra_plan(workdir: Path, name: str, text: str) -> None:
        """Grava `plans/<nome>/plan.json` com o texto dado (JSON ou lixo)."""

        directory = workdir / "plans" / name
        directory.mkdir(parents=True)
        (directory / "plan.json").write_text(text, encoding="utf-8")

    def test_clean_reports_the_unreadable_plans_only_when_there_are_some(self) -> None:
        """A14: `unreadable_plans` (caminhos relativos) entra no envelope da CLI real só com plano ilegível; o provado sai."""

        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            survivor = self.plant_owned_derivative(workdir)
            self.write_extra_plan(workdir, "y", "{não é json")
            result, envelope = self.clean(workdir)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                envelope["data"],
                {"state": "cleaned", "files": 1, "bytes": len(b"deve sobreviver"), "preserved": 0,
                 "unreadable_plans": ["plans/y/plan.json"]},
            )
            self.assertNotIn(str(workdir), result.stdout)
            self.assertFalse(survivor.exists())
            self.write_extra_plan(workdir, "z", json.dumps(simple_plan()))
            (workdir / "plans" / "y" / "plan.json").write_text(json.dumps(simple_plan()), encoding="utf-8")
            self.plant_owned_derivative(workdir)
            result, envelope = self.clean(workdir)
            self.assertEqual(envelope["data"],
                             {"state": "cleaned", "files": 1, "bytes": len(b"deve sobreviver"), "preserved": 0})

    def test_clean_refuses_an_unsafe_plans_folder_with_and_without_a_cache_or_tmp(self) -> None:
        """A19: 101 planos (e junction no Windows) recusam com `UI_CLEAN_UNSAFE`, exit 5, até sem cache e sem `.tmp`, sem apagar nada."""

        def make_many(workdir: Path) -> None:
            for number in range(101):
                self.write_extra_plan(workdir, f"p{number:03d}", "{}")

        for label in ("with_cache", "without_cache", "without_tmp"):
            with self.subTest(label), ui_workdir() as workdir:
                self.install(workdir, simple_plan())
                survivor = self.plant_owned_derivative(workdir) if label == "with_cache" else None
                if label == "without_tmp":
                    shutil.rmtree(workdir / ".tmp")
                make_many(workdir)
                result, envelope = self.clean(workdir)
                self.assertEqual(result.returncode, 5, result.stdout)
                self.assertEqual(envelope["error"]["code"], "UI_CLEAN_UNSAFE")
                self.assertNotIn(str(workdir), result.stdout)
                # A causa é `plans/`, não o cache: a mensagem diz isso, sem link, alias nem fonte do plano.
                self.assertIn("pasta de planos", envelope["error"]["message"])
                self.assertNotIn("alias", envelope["error"]["message"])
                if survivor is not None:
                    self.assertEqual(survivor.read_bytes(), b"deve sobreviver")
                if label == "without_tmp":
                    self.assertFalse((workdir / ".tmp").exists(), "o ui clean criou .tmp ao recusar")
        if WINDOWS:
            for label in ("with_cache", "without_tmp"):
                with self.subTest(f"junction {label}"), ui_workdir() as workdir, ui_workdir() as elsewhere:
                    self.install(workdir, simple_plan())
                    survivor = self.plant_owned_derivative(workdir) if label == "with_cache" else None
                    if label == "without_tmp":
                        shutil.rmtree(workdir / ".tmp")
                    self.write_extra_plan(elsewhere, "a", "{}")
                    make_directory_link(workdir / "plans", elsewhere / "plans")
                    try:
                        with self.assertRaises(CliError) as caught:
                            ui_instance.clean_ui(workdir)
                        self.assertEqual((caught.exception.code, caught.exception.exit_code), ("UI_CLEAN_UNSAFE", 5))
                        self.assertNotIn(str(workdir), caught.exception.message)
                        self.assertIn("pasta de planos", caught.exception.message)
                        self.assertTrue((elsewhere / "plans" / "a" / "plan.json").is_file())
                        if survivor is not None:
                            self.assertEqual(survivor.read_bytes(), b"deve sobreviver")
                        if label == "without_tmp":
                            self.assertFalse((workdir / ".tmp").exists())
                    finally:
                        remove_directory_link(workdir / "plans")

    def test_clean_errors_exist_in_the_code_and_the_arguments_are_checked_at_the_border(self) -> None:
        with ui_workdir() as workdir:
            for arguments, code in (
                (("ui", "clean", "--workdir", "relativo", "--json"), "WORKDIR_INVALID"),
                (("ui", "clean", "--workdir", str(workdir / "nao-existe"), "--json"), "WORKDIR_INVALID"),
                (("ui", "clean", "--limpar-tudo", "--json"), "ARGUMENT_INVALID"),
            ):
                with self.subTest(arguments=arguments):
                    result, envelope = run_cli(*arguments)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(envelope["error"]["code"], code)
            self.assertFalse((workdir / ".tmp" / self.LOCK_NAME).exists())
            self.assertFalse((workdir / ".tmp" / ui_review.CACHE_DIRECTORY).exists())
            self.assertEqual(
                ui_instance.CLEAN_ERROR_CODES,
                ("UI_CLEAN_RUNNING", "UI_CLEAN_BUSY", "UI_CLEAN_UNSAFE", "UI_CLEAN_NOT_OWNED", "UI_CLEAN_FAILED"),
            )

    def clean(self, workdir: Path) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
        """`ui clean` pela CLI real."""

        return run_cli("ui", "clean", "--workdir", str(workdir), "--json")

    def test_the_server_stops_by_itself_after_the_idle_timeout_and_cleans_its_state(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            process = subprocess.Popen(
                [sys.executable, "-m", "editor.ui.server", "--workdir", str(workdir), "--idle-timeout-s", "1.5"],
                cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.addCleanup(lambda: process.kill() if process.poll() is None else None)
            registry = workdir / ".tmp" / "ui-instance.json"
            instance = wait_until(lambda: ui_instance.read_instance(workdir), message="o servidor não se registrou")
            self.assertTrue(ui_instance.probe(instance))
            client = Client(instance.port)
            self.assertEqual(client.login(instance.token).status, 302)
            # Sondagem sem sessão não é atividade: o prazo corre desde o último pedido autenticado.
            self.assertEqual(process.wait(timeout=30), 0)
            self.assertFalse(registry.exists())
            _, stderr = process.communicate()
            self.assertIn(b"inatividade", stderr)

    def test_the_idle_timeout_argument_can_only_be_shortened(self) -> None:
        with ui_workdir() as workdir:
            for value in ("0", "-1", "7201", "nan"):
                with self.subTest(value=value), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        ui_server.main(["--workdir", str(workdir), "--idle-timeout-s", value])


# --- Log de diagnóstico do servidor (phase 15, decisão 6) ------------------------------------------


class DiagnosticLogTests(BigSourceTestCase):
    """`.tmp/ui-server.log`: gravação, teto com rotação (A16) e recusa de link, junction e reparse point (A17)."""

    @staticmethod
    def junction(link: Path, target: Path) -> None:
        """Junction de verdade (`mklink /J`, sem privilégio) de `link` para o diretório `target`."""

        make_directory_link(link, target)

    def test_a14_a_real_ui_start_server_writes_its_lines_to_the_log_file_without_token_or_path(self) -> None:
        """A14 (servidor real por `ui start`/`ui stop`): o stderr é descartado, e a linha do servidor chega ao arquivo."""

        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            started, envelope = run_cli("ui", "start", "--workdir", str(workdir), "--no-open", "--json")
            self.assertEqual(started.returncode, 0, started.stderr)
            data = envelope["data"]
            token = data["url"].split("token=", 1)[1]
            client = Client(data["port"])
            self.assertEqual(client.login(token).status, 302)
            self.assertEqual(client.get("/api/state").status, 200)
            log = workdir / ".tmp" / ui_limits.SERVER_LOG_NAME
            content = wait_until(lambda: log.read_text(encoding="utf-8") if log.is_file() else "",
                                 message="o servidor real não gravou o log")
            stopped, _ = run_cli("ui", "stop", "--workdir", str(workdir), "--json")
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            self.assertIn(f"ui: escutando em 127.0.0.1:{data['port']}", content)
            for private in (token, str(workdir), workdir.name, client.cookie):
                self.assertNotIn(private, log.read_text(encoding="utf-8"))

    def test_a14_a_real_server_logs_a_window_interrupted_by_a_plan_change_without_private_data(self) -> None:
        """A14 (servidor real por `ui start`/`ui stop`): o plano muda no meio da janela e a linha com etapa, saída e motivo chega ao arquivo.

        O cliente lê só o começo da resposta com o soquete de recepção minúsculo, então o servidor fica preso escrevendo
        o stream e o FFmpeg seguro na janela; nenhum processo é encerrado pelo teste, a interrupção vem do próprio produto.
        """

        with ui_workdir() as workdir:
            self.install(workdir, self.big_plan(), names=("big.mp4",))
            started, envelope = run_cli("ui", "start", "--workdir", str(workdir), "--no-open", "--json")
            self.assertEqual(started.returncode, 0, started.stderr)
            data = envelope["data"]
            token = data["url"].split("token=", 1)[1]
            client = Client(data["port"])
            self.assertEqual(client.login(token).status, 302)
            # O servidor real valida o plano na vigia; o estado só traz o plano depois da primeira validação.
            plan = wait_until(lambda: client.get("/api/state").json["data"]["plan"], message="o plano não foi carregado")
            body = json.dumps({"plan_sha256": plan["plan_sha256"], "sources_fingerprint": plan["sources_fingerprint"],
                               "res": "full", "t": "0"}).encode()
            origin = {"Origin": f"http://127.0.0.1:{data['port']}"}
            lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
            connection = socket.socket()
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            connection.settimeout(60)
            try:
                connection.connect(("127.0.0.1", data["port"]))
                connection.sendall(f"GET /api/review/video?lease={lease}&frame=0 HTTP/1.1\r\nHost: 127.0.0.1:{data['port']}\r\n"
                                   f"Cookie: {client.cookie}\r\n\r\n".encode())
                self.assertIn(b"200", connection.recv(1024).split(b"\r\n", 1)[0])
                # A resposta já começou; troca o plano e só então deixa o servidor terminar de escrever.
                self.write_plan(workdir, {**self.big_plan(), "segments": [segment(0, 19)]})
                wait_until(lambda: client.get("/api/state").json["data"]["plan"]["plan_sha256"] != plan["plan_sha256"],
                           message="o servidor não viu o plano novo")
                while connection.recv(65536):
                    pass
            finally:
                connection.close()
            log = workdir / ".tmp" / ui_limits.SERVER_LOG_NAME
            content = wait_until(lambda: log.read_text(encoding="utf-8") if log.is_file() and "janela da revisão" in log.read_text(encoding="utf-8") else "",
                                 message="o servidor real não gravou a linha da janela interrompida")
            stopped, _ = run_cli("ui", "stop", "--workdir", str(workdir), "--json")
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            lines = [line for line in content.splitlines() if "janela da revisão" in line]
            self.assertEqual(len(lines), 1, content)
            self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ui: janela da revisão interrompida na etapa \w+ "
                                       r"\(saida=(nenhum|-?\d+), motivo=validacao_publicacao, \w+\)$")
            for private in (token, lease, str(workdir), workdir.name, client.cookie):
                self.assertNotIn(private, content)

    def test_a16_the_log_rotates_at_the_ceiling_and_never_exceeds_twice_the_ceiling(self) -> None:
        """A16: com o teto reduzido por patch, o total em disco (log e geração anterior) nunca passa de 2x o teto."""

        ceiling = 2048
        with ui_workdir() as workdir:
            log = ui_server.DiagnosticLog(workdir, ceiling=ceiling)
            path = workdir / ".tmp" / ui_limits.SERVER_LOG_NAME
            previous = workdir / ".tmp" / f"{ui_limits.SERVER_LOG_NAME}.1"
            rotations = 0
            last_previous = b""
            for number in range(200):
                log.write(f"ui: linha {number:04d} " + "x" * 90)
                total = sum(item.stat().st_size for item in (path, previous) if item.exists())
                self.assertLessEqual(total, 2 * ceiling, f"o log passou de 2x o teto na linha {number}")
                self.assertLessEqual(path.stat().st_size, ceiling)
                if previous.exists() and previous.read_bytes() != last_previous:
                    last_previous = previous.read_bytes()
                    rotations += 1
            self.assertGreaterEqual(rotations, 3, "a geração anterior deveria ter sido substituída várias vezes")
            self.assertIn(b"linha 0199", path.read_bytes(), "a última linha está na geração atual")
            self.assertNotIn(b"linha 0000", path.read_bytes() + previous.read_bytes(), "a mais antiga saiu na rotação")
            # Só os dois arquivos do log existem em `.tmp`: a rotação não deixa temporário nem outro nome.
            self.assertEqual(sorted(item.name for item in (workdir / ".tmp").iterdir()),
                             sorted([path.name, previous.name]))

    def test_a16_a_line_larger_than_the_ceiling_is_cut_and_the_server_default_ceiling_is_one_mebibyte(self) -> None:
        """A16: a linha nunca passa do corte, então uma só não estoura o teto; o teto do produto é de 1 MiB (spec, D6)."""

        self.assertEqual(ui_limits.SERVER_LOG_CEILING_BYTES, 1024 * 1024)
        with ui_workdir() as workdir:
            log = ui_server.DiagnosticLog(workdir, ceiling=ui_limits.SERVER_LOG_LINE_MAX_BYTES * 2)
            log.write("y" * 100_000)
            size = (workdir / ".tmp" / ui_limits.SERVER_LOG_NAME).stat().st_size
            self.assertLessEqual(size, ui_limits.SERVER_LOG_LINE_MAX_BYTES)

    def test_a16_concurrent_writers_keep_every_generation_within_the_ceiling(self) -> None:
        """A16: várias threads gravando e rotacionando ao mesmo tempo não passam do teto nem perdem a integridade."""

        ceiling = 4096
        with ui_workdir() as workdir:
            log = ui_server.DiagnosticLog(workdir, ceiling=ceiling)
            threads = [threading.Thread(target=lambda n=n: [log.write(f"ui: t{n} {i} " + "z" * 60) for i in range(150)])
                       for n in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            for name in (ui_limits.SERVER_LOG_NAME, f"{ui_limits.SERVER_LOG_NAME}.1"):
                item = workdir / ".tmp" / name
                self.assertLessEqual(item.stat().st_size, ceiling, name)
                for line in item.read_text(encoding="utf-8").splitlines():
                    self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ui: t\d \d+ z{60}$")

    @unittest.skipUnless(WINDOWS, "junction é um recurso do Windows")
    def test_a17_a_log_replaced_by_a_junction_is_never_followed_or_deleted(self) -> None:
        """A17: `.tmp/ui-server.log` e a geração anterior trocados por junction; nada é gravado nem apagado fora do trabalho."""

        for replaced in (ui_limits.SERVER_LOG_NAME, f"{ui_limits.SERVER_LOG_NAME}.1"):
            with self.subTest(replaced=replaced), ui_workdir() as workdir, ui_workdir() as elsewhere:
                tmp = workdir / ".tmp"
                sentinel = elsewhere / "sentinela.txt"
                sentinel.write_text("não tocar", encoding="utf-8")
                before = sorted(item.name for item in elsewhere.iterdir())
                link = tmp / replaced
                self.junction(link, elsewhere)
                other = tmp / (ui_limits.SERVER_LOG_NAME if replaced.endswith(".1") else f"{ui_limits.SERVER_LOG_NAME}.1")
                # Com o outro nome já no teto, a próxima linha pediria a rotação que passaria sobre o junction.
                other.write_bytes(b"a" * 64)
                try:
                    log = ui_server.DiagnosticLog(workdir, ceiling=64)
                    for number in range(5):
                        log.write(f"ui: linha {number}")
                    self.assertTrue(os.lstat(link).st_file_attributes & 0x400, "o junction foi trocado ou apagado")
                    self.assertEqual(sorted(item.name for item in elsewhere.iterdir()), before)
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "não tocar")
                    self.assertEqual(other.read_bytes(), b"a" * 64, "o outro arquivo do log foi alterado")
                finally:
                    remove_directory_link(link)

    @unittest.skipUnless(WINDOWS, "junction é um recurso do Windows")
    def test_a17_a_tmp_folder_replaced_by_a_junction_receives_no_log(self) -> None:
        """A17: `.tmp` trocada por junction não recebe linha nenhuma, e o conteúdo de fora segue intacto."""

        with ui_workdir() as workdir, ui_workdir() as elsewhere:
            shutil.rmtree(workdir / ".tmp")
            self.junction(workdir / ".tmp", elsewhere / ".tmp")
            try:
                ui_server.DiagnosticLog(workdir).write("ui: linha")
                self.assertEqual(list((elsewhere / ".tmp").iterdir()), [])
            finally:
                remove_directory_link(workdir / ".tmp")

    def symlink(self, link: Path, target: Path) -> None:
        """Symlink de arquivo; sem o privilégio do Windows (Modo Desenvolvedor ou administrador) o teste falha, nunca pula."""

        try:
            os.symlink(target, link)
        except OSError as error:
            self.fail(f"não foi possível criar symlink (falta o privilégio de symlink do usuário): {error}")

    def test_a17_a_hardlinked_log_is_never_written_or_rotated(self) -> None:
        """A17: hardlink para fora recusa a gravação e a rotação, e não é apagado."""

        with ui_workdir() as workdir, ui_workdir() as elsewhere:
            outside = elsewhere / "fora.txt"
            outside.write_text("fora", encoding="utf-8")
            log_path = workdir / ".tmp" / ui_limits.SERVER_LOG_NAME
            os.link(outside, log_path)
            log = ui_server.DiagnosticLog(workdir, ceiling=16)
            for number in range(4):
                log.write(f"ui: linha {number}")
            self.assertEqual(outside.read_text(encoding="utf-8"), "fora")
            self.assertTrue(log_path.exists(), "o hardlink foi apagado")

    def test_a17_a_symlinked_log_is_never_written_or_rotated(self) -> None:
        """A17: symlink no lugar do log recusa a gravação e a rotação, e não é apagado (falha explícita sem privilégio)."""

        with ui_workdir() as workdir, ui_workdir() as elsewhere:
            outside = elsewhere / "fora.txt"
            outside.write_text("fora", encoding="utf-8")
            log_path = workdir / ".tmp" / ui_limits.SERVER_LOG_NAME
            self.symlink(log_path, outside)
            log = ui_server.DiagnosticLog(workdir, ceiling=16)
            for number in range(4):
                log.write(f"ui: linha {number}")
            self.assertEqual(outside.read_text(encoding="utf-8"), "fora")
            self.assertTrue(log_path.is_symlink())

    @staticmethod
    def final_path(handle: int) -> str:
        """Caminho final (`GetFinalPathNameByHandleW`) do alvo que o handle abriu de fato, sem o prefixo de caminho estendido."""

        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        buffer = ctypes.create_unicode_buffer(4096)
        if not kernel32.GetFinalPathNameByHandleW(handle, buffer, 4096, 0):
            raise OSError(ctypes.get_last_error(), "GetFinalPathNameByHandleW falhou")
        return os.path.normcase(buffer.value.removeprefix("\\\\?\\"))

    @contextmanager
    def race_open(self, log_path: Path, swap: Callable[[], None]) -> Iterator[list[str]]:
        """Patch da abertura do log (`_create_file`) que troca o nome por `swap()` logo antes da primeira abertura.

        Entrega a lista dos alvos finais dos handles que a abertura do log de fato obteve, para provar o que foi aberto
        e não só o que foi gravado.
        """

        done: list[bool] = []
        opened: list[str] = []
        if not WINDOWS:
            # Fora do Windows a abertura é `os.open` pelo nome com `O_NOFOLLOW`: o que se registra é o nome aberto, sempre o
            # de dentro do trabalho; link no nome nem abre (`ELOOP`) e o hardlink abre e é recusado pelo `st_nlink`.
            real_open = os.open

            def racing_open(path, flags, *args, **kwargs):
                is_log = Path(path) == log_path and flags & os.O_APPEND
                if is_log and not done:
                    done.append(True)
                    swap()
                descriptor = real_open(path, flags, *args, **kwargs)
                if is_log:
                    opened.append(os.path.normcase(str(Path(os.path.abspath(path)).parent.resolve() / Path(path).name)))
                return descriptor

            with patch.object(ui_server.os, "open", racing_open):
                yield opened
            return
        real = ui_server._create_file

        def racing(path: Path, access: int, flags: int) -> int | None:
            is_log = Path(path) == log_path
            if is_log and not done:
                done.append(True)
                swap()
            handle = real(path, access, flags)
            if is_log and handle is not None:
                opened.append(self.final_path(handle))
            return handle

        with patch.object(ui_server, "_create_file", racing):
            yield opened

    def test_a17_a_log_swapped_between_the_check_and_the_open_never_opens_a_handle_outside_the_work(self) -> None:
        """A17 (corrida): o nome vira symlink, junction, hardlink ou symlink pendente depois da prova; nenhum handle sai do trabalho.

        A prova é pelo nome final: o alvo final de cada handle obtido (inclusive no hardlink) fica dentro do trabalho.
        Prova a abertura de fato (alvo final de cada handle obtido), o arquivo de fora intacto, e que o handle foi
        fechado (a entrada trocada ainda pode ser apagada, o que o handle aberto sem `FILE_SHARE_DELETE` impediria).
        """

        for kind in ("symlink", "junction", "hardlink", "dangling"):
            with self.subTest(kind=kind), ui_workdir() as workdir, ui_workdir() as elsewhere:
                log_path = workdir / ".tmp" / ui_limits.SERVER_LOG_NAME
                outside = elsewhere / "fora.txt"
                if kind not in ("dangling", "junction"):
                    outside.write_text("fora", encoding="utf-8")
                    log_path.write_text("antes" + chr(10), encoding="utf-8")
                else:
                    outside.write_text("fora", encoding="utf-8")

                def swap() -> None:
                    if os.path.lexists(log_path):
                        log_path.unlink()
                    if kind == "hardlink":
                        os.link(outside, log_path)
                    elif kind == "junction":
                        self.junction(log_path, elsewhere)
                    else:
                        self.symlink(log_path, outside if kind == "symlink" else elsewhere / "nao-existe.txt")

                before = sorted(item.name for item in elsewhere.iterdir())
                with self.race_open(log_path, swap) as opened:
                    ui_server.DiagnosticLog(workdir).write("ui: linha da corrida")
                inside = os.path.normcase(str(workdir.resolve()))
                if kind != "junction" and (WINDOWS or kind == "hardlink"):
                    # Pasta sem `BACKUP_SEMANTICS` nem abre no Windows; fora dele, link no nome também não (`O_NOFOLLOW`).
                    self.assertTrue(opened, "a abertura do log não aconteceu")
                for target in opened:
                    self.assertTrue(target.startswith(inside), f"um handle apontou para fora do trabalho: {target}")
                if kind == "dangling":
                    self.assertFalse((elsewhere / "nao-existe.txt").exists(), "o symlink pendente criou o alvo fora do trabalho")
                self.assertEqual(outside.read_text(encoding="utf-8"), "fora")
                self.assertEqual(sorted(item.name for item in elsewhere.iterdir()), before)
                if kind == "junction" and WINDOWS:
                    os.rmdir(log_path)
                else:
                    log_path.unlink()  # fora do Windows a "junction" é symlink de pasta, que sai por unlink

    def test_a17_the_log_descriptor_is_closed_even_when_the_write_fails_and_when_the_entry_is_refused(self) -> None:
        """A17: falha na escrita ou entrada recusada não deixam handle aberto (o log segue apagável e gravável depois)."""

        with ui_workdir() as workdir, ui_workdir() as elsewhere:
            log_path = workdir / ".tmp" / ui_limits.SERVER_LOG_NAME
            log = ui_server.DiagnosticLog(workdir)
            log.write("ui: primeira")
            with patch.object(ui_server.os, "write", side_effect=OSError("disco cheio")):
                log.write("ui: perdida")
            os.rename(log_path, log_path.with_name("movido.log"))  # recusado se um handle do log seguisse aberto
            outside = elsewhere / "fora.txt"
            outside.write_text("fora", encoding="utf-8")
            os.link(outside, log_path)
            log.write("ui: recusada")
            log_path.unlink()  # o handle da entrada recusada foi fechado
            self.assertEqual(outside.read_text(encoding="utf-8"), "fora")
            log.write("ui: depois")
            self.assertIn(b"ui: depois", log_path.read_bytes())

    def test_a17_a_previous_generation_swapped_for_a_symlink_before_the_rotation_only_loses_the_link_entry(self) -> None:
        """A17 (rotação): `.1` vira symlink depois da prova; o `os.replace` troca a entrada do link e o alvo de fora segue intacto."""

        with ui_workdir() as workdir, ui_workdir() as elsewhere:
            tmp = workdir / ".tmp"
            log_path = tmp / ui_limits.SERVER_LOG_NAME
            previous = tmp / f"{ui_limits.SERVER_LOG_NAME}.1"
            outside = elsewhere / "fora.txt"
            outside.write_text("fora", encoding="utf-8")
            log_path.write_bytes(b"a" * 64)
            real = os.replace

            def racing(source: Any, destination: Any) -> None:
                self.symlink(previous, outside)
                real(source, destination)

            with patch.object(ui_server.os, "replace", racing):
                ui_server.DiagnosticLog(workdir, ceiling=64).write("ui: linha")
            self.assertEqual(outside.read_text(encoding="utf-8"), "fora")
            self.assertEqual(sorted(item.name for item in elsewhere.iterdir()), [".tmp", "fora.txt", "sources"])
            self.assertFalse(previous.is_symlink(), "a entrada do link deveria ter sido trocada pelo log antigo")
            self.assertEqual(previous.read_bytes(), b"a" * 64)
            self.assertIn(b"ui: linha", log_path.read_bytes())

    @unittest.skipUnless(WINDOWS, "o handle de pasta e a junction são recursos do Windows")
    def test_a17_race_tmp_swapped_for_a_junction_after_the_check_is_refused_for_write_and_rotation(self) -> None:
        """A17 (corrida no diretório): a troca de `.tmp` por junction logo depois da prova é recusada pelo handle que o prende.

        O patch do ponto de checagem tenta renomear e apagar `.tmp` depois de `has_reparse_ancestor`; o Windows deve
        recusar as duas, a linha (e a rotação) cai na `.tmp` real e o conteúdo de fora não muda nem ganha arquivo.
        """

        for rotate in (False, True):
            with self.subTest(rotate=rotate), ui_workdir() as workdir, ui_workdir() as elsewhere:
                tmp = workdir / ".tmp"
                outside = elsewhere / ".tmp"
                sentinel = outside / ui_limits.SERVER_LOG_NAME
                sentinel.write_bytes(b"fora")
                before = sorted(item.name for item in outside.iterdir())
                if rotate:
                    (tmp / ui_limits.SERVER_LOG_NAME).write_bytes(b"a" * 64)
                refusals: list[OSError] = []
                real = ui_server.has_reparse_ancestor

                def checked(path: Path) -> bool:
                    result = real(path)
                    for attempt in (lambda: os.rename(tmp, workdir / ".tmp-trocada"), lambda: os.rmdir(tmp)):
                        try:
                            attempt()
                        except OSError as error:
                            refusals.append(error)
                        else:
                            self.fail("o Windows permitiu trocar `.tmp` com o handle aberto")
                    return result

                with patch.object(ui_server, "has_reparse_ancestor", checked):
                    ui_server.DiagnosticLog(workdir, ceiling=64).write("ui: linha da corrida")
                self.assertEqual(len(refusals), 2)
                self.assertFalse(os.lstat(tmp).st_file_attributes & 0x400, ".tmp virou junction")
                self.assertEqual(sorted(item.name for item in outside.iterdir()), before)
                self.assertEqual(sentinel.read_bytes(), b"fora")
                self.assertIn(b"ui: linha da corrida", (tmp / ui_limits.SERVER_LOG_NAME).read_bytes())
                if rotate:
                    self.assertEqual((tmp / f"{ui_limits.SERVER_LOG_NAME}.1").read_bytes(), b"a" * 64)

    @unittest.skipUnless(WINDOWS, "o handle de pasta e a junction são recursos do Windows")
    def test_a17_race_tmp_swapped_for_a_junction_just_before_the_pin_receives_nothing(self) -> None:
        """A17 (corrida no diretório): `.tmp` vira junction no instante antes do handle; o atributo do handle a recusa e nada sai do trabalho."""

        for rotate in (False, True):
            with self.subTest(rotate=rotate), ui_workdir() as workdir, ui_workdir() as elsewhere:
                tmp = workdir / ".tmp"
                outside = elsewhere / ".tmp"
                sentinel = outside / ui_limits.SERVER_LOG_NAME
                sentinel.write_bytes(b"a" * 64 if rotate else b"fora")
                before = sorted(item.name for item in outside.iterdir())
                if rotate:
                    (tmp / ui_limits.SERVER_LOG_NAME).write_bytes(b"a" * 64)
                real = ui_server._pin_directory
                swapped: list[bool] = []

                def racing(path: Path) -> Any:
                    if not swapped:
                        swapped.append(True)
                        shutil.rmtree(tmp)
                        self.junction(tmp, outside)
                    return real(path)

                try:
                    with patch.object(ui_server, "_pin_directory", racing):
                        ui_server.DiagnosticLog(workdir, ceiling=64).write("ui: linha da corrida")
                    self.assertEqual(sorted(item.name for item in outside.iterdir()), before, "algo nasceu ou sumiu fora do trabalho")
                    self.assertEqual(sentinel.read_bytes(), b"a" * 64 if rotate else b"fora")
                finally:
                    os.rmdir(tmp)

    @unittest.skipUnless(WINDOWS, "o handle de pasta é um recurso do Windows")
    def test_a17_the_pinned_tmp_cannot_be_renamed_or_removed_and_is_released_after_the_write(self) -> None:
        """A17: dentro do bloco `_pin_directory` a pasta e o ancestral não são renomeados nem apagados; depois dele, voltam a poder."""

        with ui_workdir() as workdir:
            tmp = workdir / ".tmp"
            with ui_server._pin_directory(tmp) as pinned:
                self.assertTrue(pinned)
                for attempt in (lambda: os.rename(tmp, workdir / ".tmp-x"), lambda: os.rmdir(tmp),
                                lambda: os.rename(workdir, workdir.with_name(workdir.name + "-x"))):
                    with self.assertRaises(OSError):
                        attempt()
            os.rename(tmp, workdir / ".tmp-x")
            os.rename(workdir / ".tmp-x", tmp)

    def test_a17_the_new_log_is_born_by_rename_without_hardlink_and_a_failed_unlink_leaves_no_second_link(self) -> None:
        """A17: o log nasce por `os.rename` (sem `os.link`, então volume sem hardlink funciona) e fica com `nlink == 1`.

        Com o nome ocupado na hora do rename e o `unlink` do `.new` também falhando, só sobra o próprio `.new` e o log
        continua gravável depois: nada de `nlink=2` que o trave para sempre.
        """

        with ui_workdir() as workdir:
            tmp = workdir / ".tmp"
            log_path = tmp / ui_limits.SERVER_LOG_NAME
            with patch.object(ui_server.os, "link", side_effect=OSError(1, "sem hardlink neste volume")):
                ui_server.DiagnosticLog(workdir).write("ui: primeira")
            self.assertEqual(os.lstat(log_path).st_nlink, 1)
            self.assertIn(b"ui: primeira", log_path.read_bytes())
            self.assertEqual([item.name for item in tmp.glob("*.new")], [])
        with ui_workdir() as workdir:
            tmp = workdir / ".tmp"
            log_path = tmp / ui_limits.SERVER_LOG_NAME
            log = ui_server.DiagnosticLog(workdir)
            with patch.object(ui_server.os, "rename", side_effect=FileExistsError()), \
                    patch.object(ui_server.os, "unlink", side_effect=PermissionError()):
                log.write("ui: perdida")
            self.assertFalse(log_path.exists())
            self.assertEqual(len(list(tmp.glob(f"{ui_limits.SERVER_LOG_NAME}.*.new"))), 1)
            log.write("ui: depois")
            self.assertEqual(os.lstat(log_path).st_nlink, 1)
            self.assertIn(b"ui: depois", log_path.read_bytes())

    def test_a17_a_line_cut_inside_a_multibyte_character_stays_valid_utf8(self) -> None:
        """A17: o corte de 1 KiB cai no meio de um `é`; o arquivo lido em UTF-8 estrito não falha e o caractere partido sai."""

        with ui_workdir() as workdir:
            stamp_size = len(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()))
            limit = ui_limits.SERVER_LOG_LINE_MAX_BYTES - 1
            # O `é` ocupa os bytes (limite - 1) e limite: o corte por bytes deixaria só o primeiro.
            ui_server.DiagnosticLog(workdir).write("a" * (limit - stamp_size - 1) + "é" + "b" * 10)
            raw = (workdir / ".tmp" / ui_limits.SERVER_LOG_NAME).read_bytes()
            text = raw.decode("utf-8")  # estrito: UTF-8 partido levantaria aqui
            self.assertNotIn("é", text)
            self.assertTrue(text.endswith("a\n"))
            self.assertLessEqual(len(raw), ui_limits.SERVER_LOG_LINE_MAX_BYTES)

    def test_a17_an_arbitrary_http_method_never_reaches_the_log_line(self) -> None:
        """A17: o método vem do cliente; fora da allowlist a linha traz `?`, sem os caracteres de controle que ele mandou."""

        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            with serving(workdir) as harness:
                for method in ("BAD\x01METHOD", "OPTIONS"):
                    raw_request(harness.port, f"{method} /api/state HTTP/1.0\r\nHost: 127.0.0.1:{harness.port}\r\n\r\n".encode())
                wait_until(lambda: len([line for line in harness.logs if line.startswith(("ui: ? ", "ui: OPTIONS "))]) >= 2,
                           message="faltou a linha de um dos pedidos")
                logged = "\n".join(harness.logs)
            self.assertNotIn("\x01", logged)
            self.assertNotIn("BAD", logged)
            self.assertIn("ui: ? ", logged)
            self.assertIn("ui: OPTIONS ", logged)


# --- Sessão e segurança ---------------------------------------------------------------------------


class SessionSecurityTests(UiTestCase):
    """Token, cookie, `Host`, `Origin`, teto de sessões, cabeçalhos e ausência do token no log."""

    def test_preference_identity_survives_restart_and_separates_same_named_workdirs(self) -> None:
        """A porta muda; a identidade opaca das preferências permanece e depende do caminho inteiro."""

        with serving(self.workdir) as first:
            client = first.client()
            identity = client.get("/api/state").json["data"]["preferences_id"]
            self.assertRegex(identity, r"^[a-f0-9]{64}$")
        with serving(self.workdir) as restarted:
            other = restarted.client()
            self.assertEqual(other.get("/api/state").json["data"]["preferences_id"], identity)
            self.assertEqual(other.get("/api/state", headers={"Cookie": f"editor-ui-pref-{identity}-res=1%2F2"}).code,
                             "UI_TOKEN_INVALID")
        with ui_workdir() as parent:
            different = parent / self.workdir.name
            different.mkdir()
            with serving(different) as server:
                alternate = server.client().get("/api/state").json["data"]["preferences_id"]
                self.assertNotEqual(alternate, identity)

    def setUp(self) -> None:
        self.workdir_context = ui_workdir()
        self.workdir = self.workdir_context.__enter__()
        self.addCleanup(self.workdir_context.__exit__, None, None, None)
        self.install(self.workdir, simple_plan())

    def test_the_token_becomes_a_session_cookie_and_leaves_the_url(self) -> None:
        with serving(self.workdir) as harness:
            client = Client(harness.port)
            response = client.login(harness.token)
            self.assertEqual(response.status, 302)
            self.assertEqual(response.headers["location"], "/")
            cookie = response.headers["set-cookie"]
            self.assertIn(f"editor_ui_session_{harness.port}=", cookie)
            for attribute in ("HttpOnly", "SameSite=Strict", "Path=/"):
                self.assertIn(attribute, cookie)
            # O cookie é um identificador de sessão, não o token da URL.
            self.assertNotIn(harness.token, cookie)
            page = client.get("/")
            self.assertEqual(page.status, 200)
            self.assertIn("text/html", page.headers["content-type"])
            self.assertNotIn(harness.token.encode(), page.body)
            # O mesmo navegador reabrindo a URL não gasta uma segunda vaga de sessão.
            again = client.login(harness.token)
            self.assertEqual(again.status, 302)
            self.assertNotIn("set-cookie", again.headers)

    def test_every_route_without_a_valid_session_answers_token_invalid_without_work_data(self) -> None:
        with serving(self.workdir) as harness:
            anonymous = Client(harness.port)
            stranger = Client(harness.port)
            stranger.cookie = f"editor_ui_session_{harness.port}={'a' * 43}"
            for client in (anonymous, stranger):
                for method, path in (
                    ("GET", "/"), ("GET", "/static/app.js"), ("GET", "/api/state"), ("GET", "/api/stream?t=0&res=full"),
                    ("GET", "/api/frame?t=0&res=full"), ("GET", "/api/selection?start=0&end=1"),
                    ("GET", "/rota-que-nao-existe"), ("POST", "/api/state"), ("GET", "/api/state?x=1"),
                    ("GET", "/api/state?plan=a"), ("GET", "/api/state?plan=.."),
                ):
                    with self.subTest(method=method, path=path):
                        extra = {"Origin": f"http://127.0.0.1:{harness.port}"} if method == "POST" else None
                        response = client.request(method, path, headers=extra)
                        self.assertEqual(response.status, 401)
                        if path.startswith("/api/"):
                            self.assertEqual(response.code, "UI_TOKEN_INVALID")
                            self.assertEqual(
                                response.json["error"]["message"], "Sessão inválida. Abra a interface de novo pela CLI."
                            )
                        else:
                            self.assertIn("text/html", response.headers["content-type"])
                            self.assertIn("Sessão inválida", response.body.decode("utf-8"))
                            self.assertEqual(response.headers["x-editor-error"], "UI_TOKEN_INVALID")
                        # Nada do trabalho (nome da pasta, plano, fonte) nem o token vaza na resposta.
                        for secret in (self.workdir.name, harness.token, "plan_sha256", "source_id", "duration_s"):
                            self.assertNotIn(secret.encode(), response.body)
            for bad in ("", "token", "abc", "a" * 43, "../x", "%00"):
                with self.subTest(token=bad):
                    response = Client(harness.port).get(f"/?token={bad}", cookie=False)
                    self.assertIn(response.status, (400, 401))
                    self.assertNotIn("set-cookie", response.headers)
            self.assertEqual(Client(harness.port).get(f"/?token={'a' * 129}").status, 400)

    def test_the_invalid_session_page_is_self_contained_under_a_restrictive_csp(self) -> None:
        with serving(self.workdir) as harness:
            response = Client(harness.port).get("/")
            page = response.body.decode("utf-8")
            style = re.search(r"<style>(.*?)</style>", page, re.DOTALL)
            self.assertIsNotNone(style)
            normalized = style.group(1).replace("\r\n", "\n").encode("utf-8")
            digest = base64.b64encode(hashlib.sha256(normalized).digest()).decode()
            policy = response.headers["content-security-policy"]
            self.assertTrue(policy.startswith(CONTENT_SECURITY_POLICY))
            self.assertIn(f"style-src 'sha256-{digest}'", policy)
            self.assertNotIn("unsafe-inline", policy)
            self.assertNotIn("<script", page)
            self.assertNotIn("href=", page)
            # T17 (Etapa 2): a frase e o comando ficam em linhas próprias, o comando em destaque; até a 2.18.0 era uma linha só,
            # "Abra a interface de novo pela CLI: editor ui start.". O limite de sessões troca exatamente este trecho.
            self.assertIn(ui_server._INVALID_HINT.decode("utf-8"), page)
            self.assertIn("Abra a interface de novo pela CLI:", page)
            self.assertIn("<code>editor ui start</code>", page)

    def test_host_must_be_exactly_the_loopback_address_and_port(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            for host in ("evil.test", f"localhost:{harness.port}", f"127.0.0.1:{harness.port + 1}", "127.0.0.1", ""):
                with self.subTest(host=host):
                    for path in ("/api/state", "/", f"/?token={harness.token}"):
                        response = client.get(path, headers={"Host": host}, cookie=path == "/api/state")
                        self.assertEqual(response.status, 403)
                        self.assertEqual(response.code, "UI_HOST_INVALID")
                        self.assertNotIn("set-cookie", response.headers)
            # Sem o cabeçalho `Host` (HTTP/1.0 permite) e com `Host` repetido.
            absent = raw_request(harness.port, b"GET /api/state HTTP/1.0\r\n\r\n")
            self.assertIn(b"403", absent.split(b"\r\n", 1)[0])
            self.assertIn(b"UI_HOST_INVALID", absent)
            twice = raw_request(
                harness.port,
                f"GET /api/state HTTP/1.0\r\nHost: 127.0.0.1:{harness.port}\r\nHost: evil.test\r\n\r\n".encode(),
            )
            self.assertIn(b"UI_HOST_INVALID", twice)
            self.assertEqual(client.get("/api/state").status, 200)

    def test_origin_is_checked_and_mandatory_on_post(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            own = f"http://127.0.0.1:{harness.port}"
            for origin in ("http://evil.test", "null", f"http://127.0.0.1:{harness.port + 1}", f"https://127.0.0.1:{harness.port}", own + "/"):
                with self.subTest(origin=origin):
                    for method in ("GET", "POST"):
                        response = client.request(method, "/api/state", headers={"Origin": origin})
                        self.assertEqual((response.status, response.code), (403, "UI_ORIGIN_INVALID"))
            response = client.request("POST", "/api/state")
            self.assertEqual((response.status, response.code), (403, "UI_ORIGIN_INVALID"))
            # Origem própria passa a checagem; o POST então esbarra na allowlist de método (a rota só aceita GET).
            posted = client.request("POST", "/api/state", headers={"Origin": own})
            self.assertEqual((posted.status, posted.code), (405, "ARGUMENT_INVALID"))
            self.assertEqual(posted.headers["allow"], "GET")
            self.assertEqual(client.get("/api/state", headers={"Origin": own}).status, 200)
            # O login por token também recusa uma origem estranha, sem entregar cookie.
            foreign = Client(harness.port).get(f"/?token={harness.token}", headers={"Origin": "http://evil.test"}, cookie=False)
            self.assertEqual((foreign.status, foreign.code), (403, "UI_ORIGIN_INVALID"))
            self.assertNotIn("set-cookie", foreign.headers)

    def test_session_limit_discards_the_oldest_idle_session_and_refuses_when_all_are_active(self) -> None:
        now = [1000.0]
        with serving(self.workdir, clock=lambda: now[0], session_active_s=120.0) as harness:
            first, second = harness.client(), harness.client()
            self.assertEqual(SESSION_LIMIT, 2)
            # As duas vagas estão ativas: a terceira recebe UI_SESSION_LIMIT, sem cookie.
            third = Client(harness.port).login(harness.token)
            self.assertEqual((third.status, third.headers["x-editor-error"]), (429, "UI_SESSION_LIMIT"))
            self.assertIn("text/html", third.headers["content-type"])
            self.assertIn("Limite de sessões", third.body.decode("utf-8"))
            self.assertIn("Duas sessões estão ativas.", third.body.decode("utf-8"))
            self.assertNotIn("editor ui start", third.body.decode("utf-8"))
            self.assertIn("style-src 'sha256-", third.headers["content-security-policy"])
            self.assertNotIn(harness.token, third.body.decode("utf-8"))
            self.assertNotIn("set-cookie", third.headers)
            self.assertEqual(first.get("/api/state").status, 200)
            self.assertEqual(second.get("/api/state").status, 200)
            # A primeira fica ociosa (mais de 120 s); a segunda continua ativa.
            now[0] += 100
            self.assertEqual(second.get("/api/state").status, 200)
            now[0] += 100
            self.assertEqual(second.get("/api/state").status, 200)
            newcomer = harness.client()
            self.assertEqual(newcomer.get("/api/state").status, 200)
            # A ociosa mais antiga (a primeira) perdeu a sessão; as outras duas seguem válidas.
            dropped = first.get("/api/state")
            self.assertEqual((dropped.status, dropped.code), (401, "UI_TOKEN_INVALID"))
            self.assertEqual(second.get("/api/state").status, 200)
            self.assertEqual(newcomer.get("/api/state").status, 200)
            # Com as duas ativas de novo, outra aba nova é recusada.
            again = Client(harness.port).login(harness.token)
            self.assertEqual(again.status, 429)

    def test_two_instances_in_one_cookie_jar_keep_both_sessions_and_each_applies_its_own_limit(self) -> None:
        now = [500.0]
        with ui_workdir() as other:
            self.install(other, simple_plan())
            with serving(self.workdir, clock=lambda: now[0]) as one, serving(other, clock=lambda: now[0]) as two:
                jar = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

                def fetch(harness: Harness, path: str) -> int:
                    """Pedido pelo cliente com cookies; devolve o status (o `urllib` levanta nos 4xx)."""

                    try:
                        with opener.open(f"http://127.0.0.1:{harness.port}{path}", timeout=60) as response:
                            return response.status
                    except urllib.error.HTTPError as error:
                        return error.code

                # O login segue o redirect para `/` sem o token; cada instância grava o cookie com a porta no nome.
                for harness in (one, two):
                    self.assertEqual(fetch(harness, f"/?token={harness.token}"), 200)
                self.assertEqual(
                    {cookie.name for cookie in jar},
                    {f"editor_ui_session_{one.port}", f"editor_ui_session_{two.port}"},
                )
                # O cliente envia os dois cookies a cada servidor, e cada um lê só o seu: as duas sessões valem.
                for harness in (one, two, one, two):
                    self.assertEqual(fetch(harness, "/api/state"), 200)
                # Uma terceira sessão na instância `one` (a do cliente com cookies é a primeira): duas ativas, vaga cheia.
                second_tab = one.client()
                self.assertEqual(second_tab.get("/api/state").status, 200)
                self.assertEqual(Client(one.port).login(one.token).status, 429)
                # A sessão do cliente com cookies fica ociosa em `one`; a de `two` segue ativa em `two`.
                now[0] += 200
                self.assertEqual(second_tab.get("/api/state").status, 200)
                self.assertEqual(fetch(two, "/api/state"), 200)
                third_tab = one.client()
                self.assertEqual(third_tab.get("/api/state").status, 200)
                # A ociosa mais antiga de `one` (a do cliente com cookies) perdeu a sessão; a de `two` não foi afetada.
                self.assertEqual(fetch(one, "/api/state"), 401)
                self.assertEqual(fetch(two, "/api/state"), 200)
                self.assertEqual(second_tab.get("/api/state").status, 200)
                self.assertEqual(third_tab.get("/api/state").status, 200)
                # E só com as duas ativas uma nova recebe UI_SESSION_LIMIT.
                self.assertEqual(Client(one.port).login(one.token).status, 429)

    def test_session_store_rules_without_http(self) -> None:
        now = [0.0]
        store = SessionStore(limit=2, active_s=10.0, clock=lambda: now[0])
        first, second = store.open(), store.open()
        self.assertNotEqual(first.identifier, second.identifier)
        self.assertGreaterEqual(len(first.identifier), 43)
        with self.assertRaises(CliError) as caught:
            store.open()
        self.assertEqual(caught.exception.code, "UI_SESSION_LIMIT")
        self.assertIs(store.authenticate(first.identifier), first)
        now[0] = 11.0  # `second` ficou ocioso; `first` acabou de pedir
        store.authenticate(first.identifier)
        third = store.open()
        for invalid in (None, "", second.identifier, "\u00e9" * 43):
            with self.assertRaises(CliError) as rejected:
                store.authenticate(invalid)
            self.assertEqual(rejected.exception.code, "UI_TOKEN_INVALID")
        self.assertIs(store.authenticate(third.identifier), third)

    @staticmethod
    def reap(processes: list[subprocess.Popen[bytes]]) -> None:
        """Mata o que sobrou e recolhe o status de todos, para o teste não deixar processo nem aviso para trás."""

        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
            if process.stdout is not None:
                process.stdout.close()

    def test_process_slots_keep_one_process_per_kind_and_discarding_a_session_kills_its_processes(self) -> None:
        def start(slots: ProcessSlots, kind: str, *, replace: bool = False) -> subprocess.Popen[bytes]:
            """FFmpeg real retido pelo pipe para observar substituição e descarte da sessão."""
            process = slots.start(kind, ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                                         "testsrc2=size=64x64:rate=25", "-f", "rawvideo", "pipe:1"],
                                  replace=replace)
            spawned.append(process)
            return process

        spawned: list[subprocess.Popen[bytes]] = []
        self.addCleanup(self.reap, spawned)
        self.assertEqual(MAX_PROCESSES_PER_SESSION, 3)
        self.assertEqual(PROCESS_KINDS, ("stream", "source", "frame"))
        slots = ProcessSlots()
        older = start(slots, "stream")
        other_kind = start(slots, "frame")
        newer = start(slots, "stream", replace=True)
        wait_until(lambda: older.poll() is not None, message="o stream anterior não foi encerrado")
        self.assertIsNone(newer.poll())
        self.assertIsNone(other_kind.poll())
        slots.release("stream", older)  # o antigo já foi substituído: não derruba o registro do novo
        slots.terminate_all()
        wait_until(lambda: newer.poll() is not None and other_kind.poll() is not None)
        with self.assertRaises(ValueError):
            start(ProcessSlots(), "desconhecido")

        # Sessão descartada pelo teto, e sessões encerradas com o servidor: os FFmpeg delas morrem junto.
        now = [0.0]
        store = SessionStore(limit=1, active_s=10.0, clock=lambda: now[0])
        discarded = store.open()
        in_discarded = start(discarded.slots, "stream")
        now[0] = 11.0
        survivor = store.open()
        wait_until(lambda: in_discarded.poll() is not None, message="o processo da sessão descartada sobrou")
        in_survivor = start(survivor.slots, "stream")
        store.close_all()
        wait_until(lambda: in_survivor.poll() is not None, message="o processo da sessão ativa sobrou")

    def test_security_headers_are_present_on_every_kind_of_response(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            anonymous = Client(harness.port)
            responses = {
                "index": client.get("/"),
                "static": client.get("/static/app.css"),
                "estado": client.get("/api/state"),
                "selecao": client.get("/api/selection?start=0&end=1"),
                "quadro": client.get("/api/frame?t=0&res=1/4"),
                "stream": client.get("/api/stream?t=6.5&res=1/4"),
                "login": Client(harness.port).login(harness.token),
                "erro 400": client.get("/api/state?x=1"),
                "erro 404": client.get("/api/nada"),
                "erro 405": client.request("PUT", "/api/state"),
                "erro 401": anonymous.get("/api/state"),
                "pagina 401": anonymous.get("/"),
                "erro 403": client.get("/api/state", headers={"Host": "x"}),
            }
            self.assertEqual(responses["erro 405"].status, 405)
            for name, response in responses.items():
                with self.subTest(name):
                    policy = response.headers["content-security-policy"]
                    self.assertTrue(policy.startswith(CONTENT_SECURITY_POLICY), policy)
                    self.assertIn("frame-ancestors 'none'", policy)
                    self.assertEqual(response.headers["x-content-type-options"], "nosniff")
                    self.assertEqual(response.headers["referrer-policy"], "no-referrer")
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertEqual(response.headers[INSTANCE_HEADER.lower()], harness.server.instance_id)
                    self.assertEqual(response.headers[PID_HEADER.lower()], str(os.getpid()))
                    # Nada de versão do Python nem de servidor genérico.
                    self.assertEqual(response.headers["server"], "editor-ui")
            for name in ("index", "static", "estado", "selecao", "quadro", "stream", "login", "erro 400", "erro 404", "erro 405", "erro 401", "erro 403"):
                self.assertEqual(responses[name].headers["content-security-policy"], CONTENT_SECURITY_POLICY, name)
            self.assertEqual(
                CONTENT_SECURITY_POLICY,
                "default-src 'self'; media-src 'self' blob:; img-src 'self' blob: data:; frame-ancestors 'none'",
            )

    def test_routes_methods_query_and_body_outside_the_allowlist_are_refused(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.assertEqual(client.get("/").status, 200)
            refused = {
                "rota inexistente": ("GET", "/api/nada", None, 404),
                "barra final": ("GET", "/api/state/", None, 404),
                "caminho com ..": ("GET", "/static/../../plan.json", None, 404),
                "estático fora da pasta": ("GET", "/static/%2e%2e%2fplan.json", None, 404),
                "estático inexistente": ("GET", "/static/segredo.js", None, 404),
                "estático com extensão fora": ("GET", "/static/app.py", None, 404),
                "arquivo do trabalho": ("GET", "/plan.json", None, 404),
                "forma absoluta": ("GET", "http://127.0.0.1/api/state", None, 400),
                "PUT": ("PUT", "/api/state", None, 405),
                "DELETE": ("DELETE", "/api/state", None, 405),
                "OPTIONS": ("OPTIONS", "/api/state", None, 405),
                "HEAD": ("HEAD", "/api/state", None, 405),
                "PATCH": ("PATCH", "/", None, 405),
                "POST em rota GET": ("POST", "/api/stream?t=0&res=full", None, 405),
                "query inesperada no estado": ("GET", "/api/state?debug=1", None, 400),
                "query inesperada no index": ("GET", "/?debug=1", None, 400),
                "query no estático": ("GET", "/static/app.js?v=1", None, 400),
                "token na API": ("GET", "/api/state?token=x", None, 400),
                "falta res": ("GET", "/api/stream?t=0", None, 400),
                "falta t": ("GET", "/api/frame?res=full", None, 400),
                "campo a mais": ("GET", "/api/stream?t=0&res=full&x=1", None, 400),
                "campo repetido": ("GET", "/api/stream?t=0&t=1&res=full", None, 400),
                "valor vazio": ("GET", "/api/stream?t=&res=full", None, 400),
                "campo sem valor": ("GET", "/api/stream?t&res=full", None, 400),
                "resolução inválida": ("GET", "/api/stream?t=0&res=1/5", None, 400),
                "resolução com caminho": ("GET", "/api/stream?t=0&res=../full", None, 400),
                "t negativo": ("GET", "/api/stream?t=-1&res=full", None, 400),
                "t com expoente": ("GET", "/api/stream?t=1e2&res=full", None, 400),
                "t NaN": ("GET", "/api/frame?t=nan&res=full", None, 400),
                "t infinito": ("GET", "/api/frame?t=inf&res=full", None, 400),
                "t com 33 caracteres": ("GET", f"/api/frame?t={'1' * 33}&res=full", None, 400),
                "t depois do fim": ("GET", "/api/stream?t=7.5&res=full", None, 400),
                "t decimal demais": ("GET", "/api/frame?t=1.1234567890123&res=full", None, 400),
                "percent inválido": ("GET", "/api/stream?t=%ff&res=full", None, 400),
                "seleção invertida": ("GET", "/api/selection?start=3&end=2", None, 400),
                "seleção vazia": ("GET", "/api/selection?start=2&end=2", None, 400),
                "seleção depois do fim": ("GET", "/api/selection?start=2&end=7.5", None, 400),
                "seleção sem fim": ("GET", "/api/selection?start=2", None, 400),
                "corpo em GET": ("GET", "/api/state", b'{"a":1}', 400),
                "corpo grande em GET": ("GET", "/api/state", b"x" * 4096, 400),
            }
            for name, (method, path, body, status) in refused.items():
                with self.subTest(name):
                    extra = {"Origin": f"http://127.0.0.1:{harness.port}"} if method == "POST" else None
                    response = client.request(method, path, body=body, headers=extra)
                    self.assertEqual(response.status, status, response.body)
                    if method != "HEAD":
                        self.assertEqual(response.code, "ARGUMENT_INVALID")
            long_query = "/api/stream?t=0&res=full&x=" + "a" * 2100
            self.assertEqual(client.get(long_query).status, 400)
            chunked = raw_request(
                harness.port,
                (
                    f"POST /api/state HTTP/1.0\r\nHost: 127.0.0.1:{harness.port}\r\nCookie: {client.cookie}\r\n"
                    f"Origin: http://127.0.0.1:{harness.port}\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
                ).encode(),
            )
            self.assertIn(b" 405 ", chunked.split(b"\r\n", 1)[0] + b" ")
            # Nenhuma das recusas derrubou a sessão nem o servidor.
            self.assertEqual(client.get("/api/state").status, 200)

    def test_a_json_body_is_accepted_only_with_the_exact_fields_hex_values_and_at_most_one_kib(self) -> None:
        digest_a, digest_b = "a" * 64, "0123456789abcdef" * 4
        route = ui_server.Route("/api/echo", ("POST",), "_serve_echo", body_fields=("plan_sha256", "sources_fingerprint"))

        def serve_echo(handler: ui_server.UiRequestHandler, route: ui_server.Route, raw_query: str) -> None:
            """Rota de teste que devolve o corpo já validado por `read_json_body`."""

            ui_server.parse_query(raw_query, route.query)
            handler._send_json(200, {"ok": True, "data": handler.read_json_body(route)})

        with patch.object(ui_server, "ROUTES", ui_server.ROUTES + (route,)), \
                patch.object(ui_server.UiRequestHandler, "_serve_echo", serve_echo, create=True), \
                serving(self.workdir) as harness:
            client = harness.client()
            origin = {"Origin": f"http://127.0.0.1:{harness.port}"}

            def post(payload: Any, headers: dict[str, str] | None = None) -> Response:
                """POST na rota de teste, com a origem própria e o corpo (bytes ou JSON) dado."""

                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                return client.request("POST", "/api/echo", body=body, headers={**origin, **(headers or {})})

            good = {"plan_sha256": digest_a, "sources_fingerprint": digest_b}
            accepted = post(good)
            self.assertEqual((accepted.status, accepted.json["data"]), (200, good))
            for name, payload in {
                "campo a mais": {**good, "extra": digest_a},
                "campo a menos": {"plan_sha256": digest_a},
                "outro campo": {"plan_sha256": digest_a, "outro": digest_b},
                "hash curto": {**good, "plan_sha256": "a" * 63},
                "hash com maiúscula": {**good, "plan_sha256": "A" * 64},
                "hash não hexadecimal": {**good, "plan_sha256": "g" * 64},
                "valor numérico": {**good, "plan_sha256": 7},
                "valor nulo": {**good, "sources_fingerprint": None},
                "lista": [good],
                "texto": "x",
                "JSON inválido": b"{nao e json",
                "chave duplicada": b'{"plan_sha256":"%s","plan_sha256":"%s","sources_fingerprint":"%s"}' % ((digest_a.encode(),) * 3),
                "acima de 1 KiB": {**good, "folga": "x" * 1100},
                "vazio": b"",
            }.items():
                with self.subTest(name):
                    response = post(payload)
                    self.assertEqual((response.status, response.code), (400, "ARGUMENT_INVALID"))
            without_origin = client.request("POST", "/api/echo", body=json.dumps(good).encode())
            self.assertEqual((without_origin.status, without_origin.code), (403, "UI_ORIGIN_INVALID"))
            self.assertEqual(client.get("/api/echo").status, 405)

    def test_the_log_and_stderr_never_contain_the_token_or_the_query(self) -> None:
        captured = io.StringIO()
        with redirect_stderr(captured), serving(self.workdir) as harness:
            client = harness.client()
            client.get("/api/frame?t=1.5&res=1/4")
            Client(harness.port).get(f"/?token={harness.token}x")
            Client(harness.port).get(f"/?token={harness.token}&token={harness.token}")
            Client(harness.port).get(f"/{harness.token}")
            client.get(f"/api/state?token={harness.token}")
            client.get(f"/static/{harness.token}.js")
            raw_request(harness.port, f"GET /?token={harness.token} HTTP/9.9\r\nHost: x\r\n\r\n".encode())
            raw_request(harness.port, f"BREW /?token={harness.token} HTTP/1.0\r\n\r\n".encode())
            raw_request(harness.port, b"\x16\x03\x01\x02\x00" + harness.token.encode() + b"\r\n\r\n")
            wait_until(lambda: len(harness.logs) >= 8)
            cookie_value = client.cookie.split("=", 1)[1]
            everything = "\n".join(harness.logs) + captured.getvalue()
        self.assertGreaterEqual(len(harness.logs), 8)
        for secret in (harness.token, cookie_value, "token=", "t=1.5", str(self.workdir)):
            self.assertNotIn(secret, everything)
        self.assertIn("GET /api/frame 200", everything)

    def test_the_real_server_process_does_not_write_the_token_to_stdout_or_stderr(self) -> None:
        process = subprocess.Popen(
            [sys.executable, "-m", "editor.ui.server", "--workdir", str(self.workdir)],
            cwd=PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        instance = wait_until(lambda: ui_instance.read_instance(self.workdir), message="o servidor não se registrou")
        client = Client(instance.port)
        self.assertEqual(client.login(instance.token).status, 302)
        wait_until(lambda: client.get("/api/state").json["data"]["state"] == "ready", message="o plano não foi carregado")
        self.assertEqual(client.get("/api/frame?t=2&res=1/4").status, 200)
        Client(instance.port).get(f"/?token={instance.token}x")
        raw_request(instance.port, f"GET /?token={instance.token} HTTP/9.9\r\n\r\n".encode())
        client.get("/api/state?x=" + instance.token)
        ui_instance.terminate_tree(instance.pid)
        process.wait(timeout=30)
        stdout, stderr = process.communicate()
        for output in (stdout, stderr):
            self.assertNotIn(instance.token.encode(), output)
        self.assertIn(b"ui: escutando em 127.0.0.1", stderr)
        self.assertIn(b"GET /api/frame 200", stderr)

    def test_static_files_are_packaged_and_served_only_from_the_static_folder(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            types = {"app.css": "text/css", "app.js": "text/javascript", "index.html": "text/html",
                     "space-grotesk-variable.ttf": "font/ttf", "jetbrains-mono-variable.woff2": "font/woff2"}
            for name, kind in types.items():
                with self.subTest(name):
                    response = client.get(f"/static/{name}")
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.headers["content-type"].startswith(kind))
                    self.assertEqual(response.body, (PROJECT_ROOT / "src" / "editor" / "ui" / "static" / name).read_bytes())
            # A página da interface referencia só estáticos do próprio servidor, sem script em linha.
            page = client.get("/").body.decode("utf-8")
            self.assertIn('src="/static/app.js"', page)
            self.assertIn('href="/static/app.css"', page)
            self.assertNotRegex(page, r"<script(?![^>]*\bsrc=)")
            self.assertNotRegex(page, r"https?://(?!127\.0\.0\.1)")
            # As licenças OFL vão no pacote junto das fontes, mas não são servidas (extensão fora da allowlist).
            self.assertEqual(client.get("/static/ofl-space-grotesk.txt").status, 404)
            # A folha de estilo só carrega fontes do próprio servidor.
            css = client.get("/static/app.css").body.decode("utf-8")
            self.assertEqual(
                set(re.findall(r'url\("([^"]+)"\)', css)),
                {"/static/space-grotesk-variable.ttf", "/static/jetbrains-mono-variable.woff2"},
            )

    def test_the_package_declares_the_static_files_as_package_data(self) -> None:
        pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["tool"]["setuptools"]["package-data"]["editor.ui"], ["static/*"])
        static = PROJECT_ROOT / "src" / "editor" / "ui" / "static"
        self.assertLessEqual(
            {"app.css", "app.js", "index.html", "invalid.html", "space-grotesk-variable.ttf", "jetbrains-mono-variable.woff2",
             "ofl-space-grotesk.txt", "ofl-jetbrains-mono.txt"},
            {entry.name for entry in static.iterdir()},
        )


# --- Estado do plano ------------------------------------------------------------------------------


class PlanStateTests(UiTestCase):
    """Revalidação por arquivo alterado, plano inválido com a última versão válida e impressão das fontes."""

    def state(self, client: Client) -> dict[str, Any]:
        """`data` de `GET /api/state` da sessão dada."""

        response = client.get("/api/state")
        self.assertEqual(response.status, 200, response.body)
        return response.json["data"]

    def test_state_answers_304_with_the_same_etag_and_a_new_body_after_the_plan_changes(self) -> None:
        """2.18.0: `ETag` no estado; com `If-None-Match` igual, 304 sem corpo e com os cabeçalhos de segurança; o plano
        alterado (ou um `ETag` velho) devolve 200 com a visão nova e outro `ETag`."""
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            with serving(workdir) as harness:
                client = harness.client()
                wait_until(lambda: self.state(client)["state"] == "ready", message="o plano não ficou pronto")
                first = client.get("/api/state")
                etag = first.headers["etag"]
                self.assertRegex(etag, r'^"[0-9a-f]{32}"$')
                self.assertEqual(client.get("/api/state").headers["etag"], etag, "sem mudança o ETag é o mesmo")
                cached = client.get("/api/state", headers={"If-None-Match": etag})
                self.assertEqual((cached.status, cached.body), (304, b""))
                self.assertEqual(cached.headers["etag"], etag)
                for name in ("content-security-policy", "x-content-type-options", "cache-control"):
                    self.assertIn(name, cached.headers)
                stale = client.get("/api/state", headers={"If-None-Match": '"' + "0" * 32 + '"'})
                self.assertEqual(stale.status, 200)
                plan = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
                plan["segments"][0]["video"]["out_s"] = float(plan["segments"][0]["video"]["out_s"]) - 0.5
                plan["segments"][0]["audio"]["tracks"][0]["out_s"] = plan["segments"][0]["video"]["out_s"]
                (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
                wait_until(lambda: client.get("/api/state", headers={"If-None-Match": etag}).status == 200,
                           message="o plano alterado não mudou o ETag")
                changed = client.get("/api/state", headers={"If-None-Match": etag})
                self.assertNotEqual(changed.headers["etag"], etag)
                # Sessão sem cookie continua recusada: o 304 nunca escapa da autenticação.
                self.assertEqual(client.get("/api/state", headers={"If-None-Match": etag}, cookie=False).status, 401)

    def test_state_exposes_the_validated_plan_without_paths_or_secrets(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, rich_plan())
            validation = validate_plan(workdir)
            with serving(workdir) as harness:
                data = self.state(harness.client())
                raw = harness.client().get("/api/state").body.decode("utf-8")
            self.assertEqual(data["state"], "ready")
            self.assertIsNone(data["error"])
            self.assertEqual(data["workdir_name"], workdir.name)
            self.assertEqual(data["resolutions"], ["full", "1/2", "1/3", "1/4"])
            plan = data["plan"]
            self.assertEqual(plan["plan_sha256"], validation["plan_sha256"])
            self.assertRegex(plan["sources_fingerprint"], r"^[0-9a-f]{64}$")
            # Plano sem LUT nem look: o estado não ganha o campo do aviso de cor (phase 21).
            self.assertNotIn("uses_lut", plan)
            self.assertEqual(plan["duration_s"], validation["timeline"]["duration_seconds"])
            self.assertEqual(plan["frame_rate"], 25.0)
            self.assertEqual(
                plan["profile"],
                {key: validation["profile"][key] for key in ("aspect_ratio", "full_width", "full_height")},
            )
            # Segmentos: timeline de `plan validate` mais a fonte lida do plano.
            self.assertEqual(len(plan["segments"]), validation["segment_count"])
            for shown, expected in zip(plan["segments"], validation["timeline"]["segments"], strict=True):
                for key in ("index", "start_s", "end_s", "duration_s", "audio_start_s", "audio_end_s", "fit", "audio_mode"):
                    self.assertEqual(shown[key], expected[key], key)
                self.assertEqual(shown["source_id"], expected["video_source_id"])
            self.assertEqual(
                [(item["source_in_s"], item["source_out_s"]) for item in plan["segments"]],
                [(2, 6), (12, 14), (22, 24)],
            )
            self.assertEqual(plan["segments"][1]["tracks"], [{"source_id": "main", "in_s": 11.7, "out_s": 14.5, "gain_db": 0, "loop": False}])
            self.assertEqual([(item["index"], item["type"]) for item in plan["layers"]], [(1, "text"), (2, "image"), (3, "video")])
            self.assertEqual(plan["layers"][2]["source_in_s"], 24)
            self.assertEqual(
                plan["captions"],
                {
                    "items": 2, "unplaced": [],
                    "occurrences": [
                        {"item": 1, "start_s": 0.5, "end_s": 1.5, "text": "Primeira fala"},
                        {"item": 2, "start_s": 4.2, "end_s": 4.9, "text": "Segunda\nfala com \"aspas\""},
                    ],
                },
            )
            by_id = {source["id"]: source for source in plan["sources"]}
            self.assertEqual(set(by_id), {"main", "logo"})
            for source_id, name in (("main", "main.mp4"), ("logo", "logo.png")):
                metadata = os.stat(workdir / "sources" / name)
                self.assertEqual((by_id[source_id]["size_bytes"], by_id[source_id]["mtime_ns"]), (metadata.st_size, metadata.st_mtime_ns))
                self.assertFalse(by_id[source_id]["proxy"])
            self.assertEqual(by_id["main"]["kind"], "video")
            self.assertEqual(by_id["logo"]["kind"], "image")
            # Nada de caminho absoluto, do caminho do plano nem do token no que sai pela API.
            for secret in (str(workdir), str(PROJECT_ROOT), "plan_path", "canonical_json", "\\\\", "sources/main.mp4"):
                self.assertNotIn(secret, raw)

    def test_the_hash_changes_within_two_seconds_of_editing_plan_json(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            with serving(workdir) as harness:
                client = harness.client()
                before = self.state(client)["plan"]
                edited = simple_plan()
                edited["segments"][0]["video"]["out_s"] = 4
                edited["segments"][0]["audio"]["tracks"][0]["out_s"] = 4
                started = time.monotonic()
                self.write_plan(workdir, edited)
                after = wait_until(
                    lambda: (lambda plan: plan if plan["plan_sha256"] != before["plan_sha256"] else None)(self.state(client)["plan"]),
                    timeout_s=10, message="o hash não mudou",
                )
                self.assertLessEqual(time.monotonic() - started, 2.0)
                self.assertEqual(after["duration_s"], 6.0)
                self.assertEqual(after["sources_fingerprint"], before["sources_fingerprint"])
                self.assertEqual(self.state(client)["state"], "ready")

    @staticmethod
    def try_replace(origin: Path, destination: Path) -> bool:
        """Troca o arquivo; no Windows falha por instantes se o FFprobe da vigia o estiver lendo."""

        try:
            os.replace(origin, destination)
        except PermissionError:
            return False
        return True

    def test_the_fingerprint_changes_when_a_source_changes(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan(), names=("main.mp4",))
            source = workdir / "sources" / "main.mp4"
            with serving(workdir) as harness:
                client = harness.client()
                first = self.state(client)["plan"]
                # Mesmo conteúdo e outro `mtime_ns`: a impressão muda e o plano (mesmo hash) é revalidado.
                stat = source.stat()
                os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
                touched = wait_until(
                    lambda: (lambda plan: plan if plan["sources_fingerprint"] != first["sources_fingerprint"] else None)(self.state(client)["plan"]),
                    timeout_s=10, message="a impressão não mudou com o mtime",
                )
                self.assertEqual(touched["plan_sha256"], first["plan_sha256"])
                self.assertEqual(touched["sources"][0]["mtime_ns"], stat.st_mtime_ns + 5_000_000_000)
                # Outro tamanho (a fonte é trocada por outra válida).
                run_ffmpeg(
                    ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=25:duration=12",
                     "-f", "lavfi", "-i", "sine=frequency=330:duration=12", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-y", str(workdir / "replacement.mp4")]
                )
                wait_until(lambda: self.try_replace(workdir / "replacement.mp4", source), message="não foi possível trocar a fonte")
                replaced = wait_until(
                    lambda: (lambda plan: plan if plan["sources_fingerprint"] != touched["sources_fingerprint"] else None)(self.state(client)["plan"]),
                    timeout_s=10, message="a impressão não mudou com a troca da fonte",
                )
                self.assertEqual(replaced["sources"][0]["size_bytes"], source.stat().st_size)

    def test_phase_21_a14_state_tells_that_the_plan_uses_a_lut_without_any_path(self) -> None:
        """A14 (servidor): `uses_lut` só existe com `input_lut` ou `look`, é booleano e o caminho do `.cube` não sai."""

        for where in ("input_lut", "look"):
            with self.subTest(where=where), ui_workdir() as workdir:
                document = simple_plan()
                if where == "input_lut":
                    document["sources"][0]["input_lut"] = "luts/segredo-conv.cube"
                else:
                    document["segments"][0]["video"]["look"] = {"path": "luts/segredo-conv.cube", "intensity": 0.5}
                self.install(workdir, document, names=("main.mp4",))
                cube = workdir / "luts" / "segredo-conv.cube"
                cube.parent.mkdir()
                cube.write_text("LUT_3D_SIZE 2\n" + "0.5 0.5 0.5\n" * 8, encoding="ascii")
                with serving(workdir) as harness:
                    client = harness.client()
                    raw = client.get("/api/state").body.decode("utf-8")
                    plan = self.state(client)["plan"]
                self.assertIs(plan["uses_lut"], True)
                for private in ("segredo-conv", "luts", str(workdir)):
                    self.assertNotIn(private, raw)

    def test_the_fingerprint_of_a_plan_without_bound_files_is_the_one_of_the_sources_only(self) -> None:
        """Sem texto nem `.cube` a impressão é a de antes (fontes de mídia, tamanho e `mtime_ns`), byte a byte."""

        with ui_workdir() as workdir:
            self.install(workdir, simple_plan(), names=("main.mp4",))
            status = (workdir / "sources" / "main.mp4").stat()
            expected = canonical_sha256([{"source_id": "main", "size_bytes": status.st_size, "mtime_ns": status.st_mtime_ns}])
            with serving(workdir) as harness:
                self.assertEqual(self.state(harness.client())["plan"]["sources_fingerprint"], expected)

    def test_the_fingerprint_changes_when_a_bound_cube_changes(self) -> None:
        """Trocar o `.cube` vinculado muda a impressão (o selo e a página percebem), sem mudar o hash do plano."""

        with ui_workdir() as workdir:
            document = simple_plan()
            document["sources"][0]["input_lut"] = "luts/conv.cube"
            self.install(workdir, document, names=("main.mp4",))
            cube = workdir / "luts" / "conv.cube"
            cube.parent.mkdir()
            cube.write_text("LUT_3D_SIZE 2\n" + "0.5 0.5 0.5\n" * 8, encoding="ascii")
            with serving(workdir) as harness:
                client = harness.client()
                first = self.state(client)["plan"]
                cube.write_text("LUT_3D_SIZE 2\n" + "0.25 0.25 0.25\n" * 8, encoding="ascii")
                changed = wait_until(
                    lambda: (lambda plan: plan if plan["sources_fingerprint"] != first["sources_fingerprint"] else None)(self.state(client)["plan"]),
                    timeout_s=10, message="a impressão não mudou com o conteúdo do .cube",
                )
                self.assertEqual(changed["plan_sha256"], first["plan_sha256"])
                # Nenhum caminho do `.cube` nem do trabalho sai pelo estado.
                raw = client.get("/api/state").body.decode("utf-8")
                for private in ("conv.cube", str(workdir)):
                    self.assertNotIn(private, raw)

    def test_an_invalid_plan_reports_a_safe_error_and_keeps_the_last_valid_version(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            with serving(workdir) as harness:
                client = harness.client()
                good = self.state(client)["plan"]
                for corruption, message in (
                    ("{ não é json", "O plan.json não contém JSON válido."),
                    (json.dumps({**simple_plan(), "segmentos": []}), "O plano contém campo não permitido em raiz."),
                ):
                    with self.subTest(corruption=corruption[:20]):
                        (workdir / "plan.json").write_text(corruption, encoding="utf-8")
                        data = wait_until(
                            lambda: (lambda data: data if data["error"] and data["error"]["message"] == message else None)(self.state(client)),
                            timeout_s=10, message="o erro não apareceu",
                        )
                        self.assertEqual(data["state"], "outdated")
                        self.assertEqual(data["error"], {"code": "PLAN_INVALID", "message": message})
                        self.assertEqual(data["plan"]["plan_sha256"], good["plan_sha256"])
                        for secret in (str(workdir), "segmentos", "Traceback"):
                            self.assertNotIn(secret, json.dumps(data["error"]))
                        # O player segue na última versão válida: o stream sai do plano antigo.
                        self.assertEqual(client.get("/api/selection?start=0&end=1").status, 200)
                self.write_plan(workdir, simple_plan())
                recovered = wait_until(
                    lambda: (lambda data: data if data["state"] == "ready" else None)(self.state(client)),
                    timeout_s=10, message="o plano não voltou a ser válido",
                )
                self.assertIsNone(recovered["error"])
                self.assertEqual(recovered["plan"]["plan_sha256"], good["plan_sha256"])

    def test_a_missing_source_is_an_error_and_a_missing_plan_is_plan_required(self) -> None:
        with ui_workdir() as workdir:
            with serving(workdir) as harness:
                client = harness.client()
                data = self.state(client)
                self.assertEqual((data["state"], data["plan"]), ("missing", None))
                self.assertEqual(data["error"]["code"], "PLAN_REQUIRED")
                for path in ("/api/stream?t=0&res=full", "/api/frame?t=0&res=full", "/api/selection?start=0&end=1"):
                    response = client.get(path)
                    self.assertEqual((response.status, response.code), (409, "PLAN_REQUIRED"), path)
                self.install(workdir, simple_plan())
                ready = wait_until(lambda: (lambda d: d if d["state"] == "ready" else None)(self.state(client)), timeout_s=10)
                (workdir / "sources" / "main.mp4").unlink()
                broken = wait_until(lambda: (lambda d: d if d["error"] else None)(self.state(client)), timeout_s=10)
                self.assertEqual(broken["state"], "outdated")
                self.assertEqual(broken["error"]["code"], "SOURCE_INVALID")
                self.assertEqual(broken["plan"]["plan_sha256"], ready["plan"]["plan_sha256"])

    def test_invalid_json_keeps_its_error_when_a_source_disappears_and_then_recovers(self) -> None:
        """Uma fonte ausente não mascara JSON inválido; só o plano da última carga válida recebe SOURCE_INVALID."""

        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            state = PlanState(workdir)
            state.refresh()
            good = state.read().snapshot
            self.assertEqual(state.read().status, "ready")
            (workdir / "plan.json").write_text("{ JSON inválido", encoding="utf-8")
            state.refresh()
            state.refresh()
            original_error = state.read().error
            self.assertEqual(original_error["code"], "PLAN_INVALID")
            source = workdir / "sources" / "main.mp4"
            moved = workdir / "main-backup.mp4"
            source.rename(moved)
            state.refresh()
            state.refresh()
            self.assertEqual(state.read().error, original_error)
            self.assertIs(state.read().snapshot, good)
            moved.rename(source)
            state.refresh()
            state.refresh()
            self.assertEqual(state.read().error, original_error)
            self.write_plan(workdir, simple_plan())
            state.refresh()
            state.refresh()
            self.assertEqual((state.read().status, state.read().error), ("ready", None))
            source.rename(moved)
            state.refresh()
            state.refresh()
            self.assertEqual((state.read().status, state.read().error["code"]), ("outdated", "SOURCE_INVALID"))
            moved.rename(source)
            state.refresh()
            state.refresh()
            self.assertEqual((state.read().status, state.read().error), ("ready", None))

    def test_a_plan_that_is_invalid_from_the_start_is_reported_as_invalid(self) -> None:
        with ui_workdir() as workdir:
            (workdir / "plan.json").write_text("[]", encoding="utf-8")
            with serving(workdir) as harness:
                data = self.state(harness.client())
                self.assertEqual((data["state"], data["plan"]), ("invalid", None))
                self.assertEqual(data["error"]["code"], "PLAN_INVALID")
                self.assertEqual(harness.client().get("/api/selection?start=0&end=1").code, "PLAN_INVALID")

    def test_the_state_is_loading_until_the_first_validation_finishes(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            state = PlanState(workdir, poll_interval_s=0.05)
            reading = state.read()
            self.assertEqual((reading.status, reading.snapshot, reading.error), ("loading", None, None))
            with self.assertRaises(CliError) as caught:
                state.require_snapshot()
            self.assertEqual(caught.exception.code, "PLAN_REQUIRED")
            state.start()
            self.addCleanup(state.stop)
            wait_until(lambda: state.read().status == "ready")
            self.assertEqual(state.require_snapshot().plan_sha256, validate_plan(workdir)["plan_sha256"])

    def test_the_watcher_waits_for_a_plan_being_written_to_settle(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            state = PlanState(workdir, poll_interval_s=0.05)
            state.refresh()
            self.assertEqual(state.read().status, "ready")
            (workdir / "plan.json").write_text('{"schema_version": 2,', encoding="utf-8")
            state.refresh()  # primeiro ciclo com a mudança: espera estabilizar, não revalida
            self.assertEqual(state.read().status, "ready")
            (workdir / "plan.json").write_text(json.dumps(simple_plan()), encoding="utf-8")
            state.refresh()  # mudou de novo: outra espera
            self.assertEqual(state.read().status, "ready")
            state.refresh()  # estável: revalida (plano válido) e não passa pelo erro
            self.assertEqual(state.read().status, "ready")
            (workdir / "plan.json").write_text("{}", encoding="utf-8")
            state.refresh()
            state.refresh()
            self.assertEqual(state.read().status, "outdated")


# --- Texto da seleção e mapeamento ----------------------------------------------------------------


class SelectionTests(UiTestCase):
    """O mapeamento do trecho e o texto "Copiar para IA" conferem com `plan validate`."""

    def selection(self, client: Client, start: float, end: float) -> dict[str, Any]:
        """`data` de `GET /api/selection` para o trecho dado."""

        response = client.get(f"/api/selection?start={start}&end={end}")
        self.assertEqual(response.status, 200, response.body)
        return response.json["data"]

    def test_the_selection_matches_plan_validate_field_by_field(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, rich_plan())
            validation = validate_plan(workdir)
            segments = {item["index"]: item for item in validation["timeline"]["segments"]}
            # Oráculo à mão (a timeline do plano está no docstring de `rich_plan`).
            self.assertEqual((segments[2]["audio_start_s"], segments[2]["audio_end_s"]), (3.7, 6.5))
            self.assertEqual([(segments[i]["start_s"], segments[i]["end_s"]) for i in (1, 2, 3)], [(0, 4), (4, 6), (6, 8)])
            with serving(workdir) as harness:
                client = harness.client()
                # Atravessa um corte: S1 até 4 s e S2 a partir de 4 s (com J), as três camadas e a fala 2.
                cut = self.selection(client, 3.5, 5.0)
                self.assertEqual(
                    [(item["index"], item["source_id"], item["video"], item["audio_cut"]) for item in cut["segments"]],
                    [
                        (1, "main", {"start_s": 3.5, "end_s": 4.0, "source_in_s": 5.5, "source_out_s": 6.0}, None),
                        (2, "main", {"start_s": 4.0, "end_s": 5.0, "source_in_s": 12.0, "source_out_s": 13.0}, None),
                    ],
                )
                self.assertEqual(cut["segments"][1]["audio"], {"start_s": 3.7, "end_s": 5.0})
                self.assertEqual(
                    cut["layers"],
                    [
                        {"index": 1, "type": "text", "start_s": 3.5, "end_s": 5.0, "text": TEXT_LAYER["text"][:60]},
                        {"index": 2, "type": "image", "start_s": 3.5, "end_s": 5.0, "source_id": "logo"},
                    ],
                )
                self.assertEqual(
                    cut["captions"],
                    [{"item": 2, "text": "Segunda\nfala com \"aspas\"", "source_id": "main", "source_in_s": 12.2,
                      "source_out_s": 12.9, "start_s": 4.2, "end_s": 4.9}],
                )
                self.assertEqual(cut["plan_sha256"], validation["plan_sha256"])
                self.assertEqual((cut["start_s"], cut["end_s"], cut["duration_s"]), (3.5, 5.0, 1.5))
                self.assertEqual(
                    (cut["start_timecode"], cut["end_timecode"], cut["duration_timecode"]),
                    ("00:00:03:12", "00:00:05:00", "00:00:01:12"),
                )
                self.assertEqual(
                    cut["text"],
                    "\n".join(
                        [
                            "Trecho da montagem",
                            f"Trabalho: {workdir.name}",
                            "Plano: raiz do trabalho (plan.json), sem --plan",
                            f"Plano (SHA-256): {validation['plan_sha256']}",
                            "Intervalo: 00:00:03:12 a 00:00:05:00 (3.500 s a 5.000 s), duração 1.500 s (00:00:01:12)",
                            "Segmentos:",
                            '- Segmento 1: fonte "main", 5.500 s a 6.000 s da fonte',
                            '- Segmento 2: fonte "main", 12.000 s a 13.000 s da fonte',
                            "Camadas:",
                            '- Camada 1 (texto): "' + TEXT_LAYER["text"][:60] + '"',
                            '- Camada 2 (imagem): fonte "logo"',
                            "Legendas:",
                            '- Legenda 2: "Segunda\\nfala com \\"aspas\\""',
                            "Pedido:",
                        ]
                    ),
                )
                # Só o áudio J de S2 entra (3,7 a 3,8 s); o vídeo é o de S1.
                joint = self.selection(client, 3.6, 3.8)
                self.assertEqual([(item["index"], item["audio_cut"]) for item in joint["segments"]], [(1, None), (2, "j")])
                self.assertIsNone(joint["segments"][1]["video"])
                self.assertEqual(joint["segments"][1]["audio"], {"start_s": 3.7, "end_s": 3.8})
                self.assertIn('- Segmento 2: fonte "main", só o áudio do corte J entra no trecho', joint["text"])
                # Só o áudio L de S2 entra (6,1 a 6,4 s); o vídeo é o de S3.
                tail = self.selection(client, 6.1, 6.4)
                self.assertEqual([(item["index"], item["audio_cut"]) for item in tail["segments"]], [(2, "l"), (3, None)])
                self.assertEqual(tail["segments"][1]["video"], {"start_s": 6.1, "end_s": 6.4, "source_in_s": 22.1, "source_out_s": 22.4})
                self.assertIn('- Segmento 2: fonte "main", só o áudio do corte L entra no trecho', tail["text"])
                self.assertEqual([item["index"] for item in tail["layers"]], [2, 3])
                video_layer = tail["layers"][1]
                self.assertEqual(
                    (video_layer["source_id"], video_layer["source_in_s"], video_layer["source_out_s"]),
                    ("main", 25.1, 25.4),
                )
                self.assertIn('- Camada 3 (vídeo): fonte "main", 25.100 s a 25.400 s da fonte', tail["text"])
                # Blocos que só se tocam não entram: a seleção exata de S2 (Alt+clique) traz S2 e o que a cobre.
                exact = self.selection(client, 4.0, 6.0)
                self.assertEqual([item["index"] for item in exact["segments"]], [2])
                self.assertEqual(exact["segments"][0]["video"]["source_in_s"], 12.0)
                self.assertEqual(exact["segments"][0]["video"]["source_out_s"], 14.0)
                # Sem camada nem legenda no trecho: seções presentes com `- nenhum`.
                quiet = self.selection(client, 7.0, 7.9)
                self.assertEqual((quiet["layers"], quiet["captions"]), ([], []))
                self.assertIn("Legendas:\n- nenhum\nPedido:", quiet["text"])
                self.assertTrue(quiet["text"].endswith("Pedido:"))

    def test_the_text_has_no_absolute_path_and_no_token(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, rich_plan())
            with serving(workdir) as harness:
                data = self.selection(harness.client(), 0.0, 8.0)
                raw = harness.client().get("/api/selection?start=0&end=8").body.decode("utf-8")
            for text in (data["text"], raw):
                for secret in (
                    str(workdir), json.dumps(str(workdir))[1:-1], str(PROJECT_ROOT), harness.token, "sources/"
                ):
                    self.assertNotIn(secret, text)
            # Unidade de disco seguida de barra (caminho absoluto do Windows) no texto copiado, que tem quebras reais.
            self.assertIsNone(re.search(r"[A-Za-z]:[\\/]", data["text"]))
            self.assertEqual([item["index"] for item in data["segments"]], [1, 2, 3])
            self.assertEqual([item["index"] for item in data["layers"]], [1, 2, 3])
            self.assertEqual([item["item"] for item in data["captions"]], [1, 2])
            self.assertEqual(data["text"].splitlines()[4].split(" (")[0], "Intervalo: 00:00:00:00 a 00:00:08:00")

    def test_the_copied_text_names_the_plan_and_how_the_cli_chooses_it(self) -> None:
        """A13: a raiz diz que é o `plan.json` (sem `--plan`); um plano extra traz o nome e o `--plan <nome>` da CLI."""

        with ui_workdir() as workdir:
            self.install(workdir, rich_plan())
            extra = workdir / "plans" / "ajuste-2"
            extra.mkdir(parents=True)
            (extra / "plan.json").write_text(json.dumps(simple_plan()), encoding="utf-8")
            extra_hash = validate_plan(resolve_plan(workdir, "ajuste-2"))["plan_sha256"]
            with serving(workdir) as harness:
                client = harness.client()
                wait_until(lambda: client.get("/api/state?plan=ajuste-2").json["data"]["state"] == "ready",
                           message="o plano extra não carregou")
                root = client.get("/api/selection?start=0&end=1").json["data"]
                shown = client.get("/api/selection?start=0&end=1&plan=ajuste-2").json["data"]
        self.assertIsNone(root["plan_name"])
        self.assertEqual(root["text"].splitlines()[2], "Plano: raiz do trabalho (plan.json), sem --plan")
        self.assertEqual(shown["plan_name"], "ajuste-2")
        self.assertEqual(shown["plan_sha256"], extra_hash)
        self.assertEqual(
            shown["text"].splitlines()[2],
            "Plano: ajuste-2 (plans/ajuste-2/plan.json), use --plan ajuste-2 nos comandos da CLI",
        )
        self.assertEqual(shown["text"].splitlines()[3], f"Plano (SHA-256): {extra_hash}")
        self.assertIsNone(re.search(r"[A-Za-z]:[\\/]", shown["text"]))

    def test_timecode_counts_frames_in_the_output_rate(self) -> None:
        self.assertEqual(format_timecode(0, 25), "00:00:00:00")
        self.assertEqual(format_timecode(0.04, 25), "00:00:00:01")
        self.assertEqual(format_timecode(0.96, 25), "00:00:00:24")
        self.assertEqual(format_timecode(1.0, 25), "00:00:01:00")
        self.assertEqual(format_timecode(3661.5, 25), "01:01:01:12")
        # 29,97 quadros: base 30 e contagem de quadros (sem descarte), a mesma que a tela repete.
        self.assertEqual(format_timecode(1.0, 30000 / 1001), "00:00:00:29")
        self.assertEqual(format_timecode(10.0, 30000 / 1001), "00:00:09:29")
        self.assertEqual(format_timecode(1.0334, 30000 / 1001), "00:00:01:00")
        self.assertEqual(format_timecode(2.0, 60), "00:00:02:00")


# --- Stream e quadro de scrub ---------------------------------------------------------------------


def open_slow_stream(harness: Harness, client: Client, path: str) -> socket.socket:
    """Abre um stream com buffer de recepção de 1 KiB e não o lê: a pressão do pipe prende o servidor na escrita."""

    connection = socket.socket()
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    connection.settimeout(30)
    connection.connect(("127.0.0.1", harness.port))
    connection.sendall(
        f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1:{harness.port}\r\nCookie: {client.cookie}\r\n\r\n".encode()
    )
    return connection


class RecordedProcesses:
    """Registra os FFmpeg que o servidor cria (e só eles), sem alterar o que `subprocess.Popen` faz."""

    def __init__(self) -> None:
        self.processes: list[subprocess.Popen[bytes]] = []
        self.arguments: list[list[str]] = []
        self._real = subprocess.Popen

    def __call__(self, args: Any, *positional: Any, **keywords: Any) -> subprocess.Popen[bytes]:
        """Cria o processo de verdade e, se for FFmpeg, guarda o processo e os argumentos."""

        process = self._real(args, *positional, **keywords)
        if isinstance(args, list) and args and Path(str(args[0])).stem.lower() == "ffmpeg":
            self.processes.append(process)
            self.arguments.append([str(item) for item in args])
        return process

    def kill_all(self) -> None:
        """Mata o que o teste deixou vivo."""

        for process in self.processes:
            if process.poll() is None:
                process.kill()


class MediaApiTests(BigSourceTestCase):
    """O stream é o comando da T1 e termina com o cliente; o scrub devolve JPEG; falhas são seguras."""

    def setUp(self) -> None:
        self.recorder = RecordedProcesses()
        self.addCleanup(self.recorder.kill_all)

    def expected_arguments(self, workdir: Path, start_s: float, resolution: str) -> list[str]:
        """Argumentos do núcleo da T1 para o mesmo pedido, com o caminho do script de filtro neutralizado."""

        document, validation = load_validated_plan(workdir)
        state = live.prepare_live(workdir, document, validation, start_s, resolution)
        with live.filter_script(workdir, state) as script:
            arguments = live.stream_arguments(state, script)
        index = arguments.index("-/filter_complex")
        return [*arguments[: index + 1], "<script>", *arguments[index + 2:]]

    def test_the_stream_is_the_core_command_of_t1_and_a_valid_fragmented_mp4(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                for resolution, canvas in (("1/2", (80, 44)), ("full", (160, 90))):
                    with self.subTest(resolution=resolution):
                        before = len(self.recorder.arguments)
                        response = client.get(f"/api/stream?t=2.04&res={resolution}")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers["content-type"], "video/mp4")
                        self.assertEqual(response.headers["x-editor-start-s"], "2.040000")
                        self.assertNotIn("content-length", response.headers)
                        self.assertEqual(len(self.recorder.arguments) - before, 1)
                        used = self.recorder.arguments[-1]
                        self.assertEqual(Path(used[0]).stem.lower(), "ffmpeg")
                        index = used.index("-/filter_complex")
                        self.assertEqual([*used[1: index + 1], "<script>", *used[index + 2:]],
                                         self.expected_arguments(workdir, 2.04, resolution))
                        self.assertTrue(Path(used[index + 1]).parent.name == ".tmp")
                        boxes = [kind for kind, _ in top_level_boxes(response.body)]
                        self.assertEqual(boxes[:2], ["ftyp", "moov"])
                        self.assertGreater(boxes.count("moof"), 1)
                        path = workdir / f"stream-{resolution.replace('/', '-')}.mp4"
                        path.write_bytes(response.body)
                        streams = {item["codec_type"]: item for item in probe(path)["streams"]}
                        self.assertEqual((streams["video"]["codec_name"], streams["audio"]["codec_name"]), ("h264", "aac"))
                        self.assertEqual((streams["video"]["width"], streams["video"]["height"]), canvas)
                # O script de filtro de cada pedido some ao fim (nada fica em `.tmp`).
                wait_until(lambda: not list((workdir / ".tmp").glob(f"{LIVE_FILTER_PREFIX}*")))
            # O servidor encerrou: nenhum FFmpeg sobra.
            wait_until(lambda: all(p.poll() is not None for p in self.recorder.processes))

    def test_closing_the_connection_ends_the_ffmpeg_process(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, self.big_plan(), names=("big.mp4",))
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                connection = self.open_stream(harness, client, "/api/stream?t=0&res=full")
                try:
                    self.assertIn(b"200", connection.recv(128))
                    process = wait_until(lambda: self.recorder.processes[-1:] and self.recorder.processes[-1])
                    # O cliente não consome: a pressão do pipe segura o FFmpeg (ele não roda à frente sem limite).
                    time.sleep(1.0)
                    self.assertIsNone(process.poll(), "o FFmpeg terminou sem o cliente consumir o stream")
                finally:
                    connection.close()
                wait_until(lambda: process.poll() is not None, timeout_s=15, message="o FFmpeg não terminou com a conexão")
                # A sessão segue utilizável.
                self.assertEqual(client.get("/api/state").status, 200)

    def test_a_client_that_stops_consuming_for_the_stall_timeout_ends_the_stream(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, self.big_plan(), names=("big.mp4",))
            with patch.object(subprocess, "Popen", self.recorder), \
                    patch.object(ui_server.UiRequestHandler, "timeout", 1.0), serving(workdir) as harness:
                client = harness.client()
                connection = self.open_stream(harness, client, "/api/stream?t=0&res=full")
                try:
                    self.assertIn(b"200", connection.recv(128))
                    process = wait_until(lambda: self.recorder.processes[-1:] and self.recorder.processes[-1])
                    # Pausa: o cliente fica conectado e não lê. Passado o prazo o servidor encerra o FFmpeg.
                    wait_until(lambda: process.poll() is not None, timeout_s=20, message="o FFmpeg não foi encerrado com o cliente parado")
                finally:
                    connection.close()

    def test_a_new_stream_request_of_the_session_ends_the_previous_one(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, self.big_plan(), names=("big.mp4",))
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                first = self.open_stream(harness, client, "/api/stream?t=0&res=full")
                second = None
                try:
                    self.assertIn(b"200", first.recv(128))
                    older = wait_until(lambda: self.recorder.processes[-1:] and self.recorder.processes[-1])
                    second = self.open_stream(harness, client, "/api/stream?t=5&res=full")
                    self.assertIn(b"200", second.recv(128))
                    newer = wait_until(lambda: len(self.recorder.processes) >= 2 and self.recorder.processes[-1])
                    self.assertIsNot(older, newer)
                    wait_until(lambda: older.poll() is not None, timeout_s=15, message="o stream anterior não foi encerrado")
                    self.assertIsNone(newer.poll())
                finally:
                    first.close()
                    if second is not None:
                        second.close()
                wait_until(lambda: newer.poll() is not None, timeout_s=15)

    def open_stream(self, harness: Harness, client: Client, path: str) -> socket.socket:
        """Abre um stream com um buffer de recepção minúsculo e o deixa sem ler, para o servidor ficar preso na escrita."""

        return open_slow_stream(harness, client, path)

    def test_the_scrub_frame_is_a_jpeg_of_the_requested_resolution(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            # O scrub monta o grafo só do quadro pedido (`frames=1`), não de T ao fim do plano (S04E53, 2026-11-29).
            with patch.object(live, "prepare_live", wraps=live.prepare_live) as prepared, serving(workdir) as harness:
                client = harness.client()
                for resolution, canvas in (("full", (160, 90)), ("1/2", (80, 44)), ("1/4", (40, 22))):
                    with self.subTest(resolution=resolution):
                        response = client.get(f"/api/frame?t=4.5&res={resolution}")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers["content-type"], "image/jpeg")
                        self.assertEqual(response.headers["content-length"], str(len(response.body)))
                        self.assertEqual(response.headers["x-editor-start-s"], "4.480000")
                        self.assertTrue(response.body.startswith(b"\xff\xd8"))
                        path = workdir / f"frame-{resolution.replace('/', '-')}.jpg"
                        path.write_bytes(response.body)
                        video = probe(path)["streams"][0]
                        self.assertEqual((video["codec_name"], video["width"], video["height"]), ("mjpeg", *canvas))
                frame_calls = [call for call in prepared.call_args_list if call.kwargs.get("audio") is False]
                self.assertEqual(len(frame_calls), 3)
                self.assertTrue(all(call.kwargs.get("frames") == 1 for call in frame_calls), frame_calls)
            # O quadro é o do núcleo da T1 (a prova bit a bit contra o stream está em `test_live_stream`).
            document, validation = load_validated_plan(workdir)
            self.assertEqual(live.extract_frame(workdir, document, validation, 4.5, "full")[:2], b"\xff\xd8")

    def test_a_failure_before_the_first_byte_is_a_safe_500_without_paths(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan(), names=("main.mp4",))
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                # A fonte some depois de o plano ter sido carregado: o FFmpeg não abre a entrada.
                with patch.object(PlanState, "refresh", lambda self: None):
                    source = workdir / "sources" / "main.mp4"
                    source.rename(workdir / "sources" / "movida.mp4")
                    stream = client.get("/api/stream?t=0&res=full")
                    frame = client.get("/api/frame?t=0&res=full")
                for response, code in ((stream, "PLAYBACK_FAILED"), (frame, "FRAME_FAILED")):
                    self.assertEqual((response.status, response.code), (500, code))
                    self.assertEqual(response.headers["content-type"], "application/json; charset=utf-8")
                    for secret in (str(workdir), "main.mp4", "Error", "ffmpeg", "No such file"):
                        self.assertNotIn(secret, response.body.decode("utf-8"))
                self.assertEqual(stream.json["error"]["message"], "Não foi possível reproduzir este trecho.")
                self.assertEqual(frame.json["error"]["message"], "Não foi possível extrair este quadro.")
                wait_until(lambda: all(p.poll() is not None for p in self.recorder.processes))

    def test_a_missing_ffmpeg_is_a_safe_dependency_error(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            with serving(workdir) as harness:
                client = harness.client()
                with patch("editor.ui.playback.dependencies.resolve_executable", return_value=None):
                    response = client.get("/api/stream?t=0&res=full")
                self.assertEqual((response.status, response.code), (503, "DEPENDENCY_MISSING"))
                self.assertNotIn(str(workdir), response.body.decode("utf-8"))


# --- Modo Fonte (T5): uso, seleção na fonte, stream e quadro --------------------------------------


class SourceUsageTests(UiTestCase):
    """O uso de cada fonte que o estado entrega confere com o plano, com `plan validate` e com `source_intervals`."""

    def sources(self, client: Client) -> dict[str, dict[str, Any]]:
        """Fontes de `GET /api/state` por id."""

        response = client.get("/api/state")
        self.assertEqual(response.status, 200, response.body)
        return {item["id"]: item for item in response.json["data"]["plan"]["sources"]}

    @staticmethod
    def as_tuples(uses: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        """Usos na forma `(tipo, índice, fonte de, fonte até, montagem de, montagem até, loop)`."""

        return [
            (u["kind"], u["index"], u["source_in_s"], u["source_out_s"], u["start_s"], u["end_s"], u["loop"])
            for u in uses
        ]

    def test_the_usage_bar_data_matches_the_plan_and_plan_validate(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            document, validation = load_validated_plan(workdir)
            with serving(workdir) as harness:
                client = harness.client()
                sources = self.sources(client)
                raw = client.get("/api/state").body.decode("utf-8")
            self.assertEqual(self.as_tuples(sources["main"]["uses"]), EXPECTED_MAIN_USES)
            self.assertEqual(self.as_tuples(sources["voice"]["uses"]), [("audio", 3, 0.0, 2.0, 6.0, 8.0, False)])
            self.assertEqual((sources["logo"]["uses"], sources["logo"]["used_count"]), ([], 0))
            # Segmentos e camadas de cada uso saem da timeline de `plan validate`, não de conta própria.
            timeline = {item["index"]: item for item in validation["timeline"]["segments"]}
            for use in sources["main"]["uses"] + sources["voice"]["uses"]:
                if use["kind"] == "segment":
                    self.assertEqual((use["start_s"], use["end_s"]), (timeline[use["index"]]["start_s"], timeline[use["index"]]["end_s"]))
                elif use["kind"] == "audio" and not use["loop"]:
                    self.assertEqual(use["start_s"], timeline[use["index"]]["audio_start_s"])
                    self.assertLessEqual(use["end_s"], timeline[use["index"]]["audio_end_s"] + 1e-9)
                elif use["kind"] == "audio":
                    self.assertEqual((use["start_s"], use["end_s"]), (timeline[use["index"]]["audio_start_s"], timeline[use["index"]]["audio_end_s"]))
                else:
                    layer = document["layers"][use["index"] - 1]
                    self.assertEqual((use["start_s"], use["end_s"]), (layer["start_s"], layer["end_s"]))
            # Os intervalos da fonte são os de `source_intervals`, com um refinamento: a trilha `voice` declara 0 a
            # 10 s sob uma janela de 2 s e a barra mostra só o que se ouve (a música inteira não é "usada").
            planned = source_intervals(document)
            self.assertEqual(
                sorted((u["source_in_s"], u["source_out_s"]) for u in sources["main"]["uses"]), sorted(planned["main"])
            )
            self.assertEqual(planned["voice"], [(0.0, 10.0)])
            self.assertEqual([(u["source_in_s"], u["source_out_s"]) for u in sources["voice"]["uses"]], [(0.0, 2.0)])
            # Fontes: tipo, duração, taxa própria (25 sem vídeo) e quantas vezes cada uma é usada.
            self.assertEqual(
                {key: (item["kind"], item["duration_s"], item["frame_rate"], item["used_count"]) for key, item in sources.items()},
                {
                    "main": ("video", 30.0, 25.0, 5),   # S1, S2, S3, S4 e a camada 3 (vídeo e áudio do mesmo segmento contam uma vez)
                    "logo": ("image", None, None, 0),
                    "voice": ("audio", 10.0, 25.0, 1),
                },
            )
            for forbidden in (str(workdir), "sources/", "voice.wav"):
                self.assertNotIn(forbidden, raw)

    def test_a_track_longer_than_the_audible_window_uses_only_what_is_heard(self) -> None:
        with ui_workdir() as workdir:
            # Música declarada com 0 a 8 s sob um segmento de 3 s, e a mesma música em loop de 1 s.
            document = base_plan(
                [segment(2, 5, [track(0, 8, source_id="voice")], mode="replace"), segment(6, 8, [track(2, 3, loop=True, source_id="voice")], mode="replace")],
                sources=[
                    {"id": "main", "kind": "video", "path": "sources/main.mp4"},
                    {"id": "voice", "kind": "audio", "path": "sources/voice.wav"},
                ],
            )
            self.install(workdir, document, names=("main.mp4", "voice.wav"))
            with serving(workdir) as harness:
                voice = self.sources(harness.client())["voice"]
            # Primeira trilha: heard = min(8, 3) = 3 s, de 0 a 3 na fonte, na montagem de 0 a 3. A segunda repete
            # 2 a 3 em loop numa janela de 2 s: a fonte usada é 2 a 3 e a montagem aponta a janela inteira.
            self.assertEqual(
                self.as_tuples(voice["uses"]),
                [("audio", 1, 0.0, 3.0, 0.0, 3.0, False), ("audio", 2, 2.0, 3.0, 3.0, 5.0, True)],
            )
            self.assertEqual(voice["used_count"], 2)

    def test_a_source_that_vanished_is_marked_unavailable_with_the_public_error(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            with serving(workdir) as harness:
                client = harness.client()
                before = self.sources(client)
                self.assertTrue(all(item["available"] and item["error"] is None for item in before.values()))
                with patch.object(PlanState, "refresh", lambda self: None):
                    (workdir / "sources" / "voice.wav").rename(workdir / "sources" / "movida.wav")
                    after = self.sources(client)
                self.assertEqual((after["voice"]["available"], after["main"]["available"]), (False, True))
                self.assertEqual(
                    after["voice"]["error"], {"code": "SOURCE_INVALID", "message": "Não foi possível ler uma fonte do plano."}
                )
                self.assertNotIn(str(workdir), json.dumps(after["voice"]))
                # A vigia revalida e a faixa de estado traz o erro do plano; a última versão válida segue na tela.
                broken = wait_until(
                    lambda: (lambda data: data if data["error"] else None)(client.get("/api/state").json["data"]), timeout_s=10
                )
                self.assertEqual((broken["state"], broken["plan"] is not None), ("outdated", True))
                self.assertEqual(broken["error"]["code"], "SOURCE_INVALID")


def audio_tracks_plan() -> dict[str, Any]:
    """Plano de 6 s (S1 em [0, 4] com main 2 a 6 e S2 em [4, 6] com main 12 a 14) com duas trilhas de `voice` (wav de 10 s).

    `voice` só é usada pelas trilhas, nunca por um segmento: a trilha 1 (música) vai de 1 a 3 s na montagem, lendo
    `voice` de 2 a 4 s; a trilha 2 (efeito, `loop`) cobre 2 a 6 s e repete `voice` de 8 a 10 s.
    """

    document = base_plan(
        [segment(2, 6), segment(12, 14)],
        sources=[
            {"id": "main", "kind": "video", "path": "sources/main.mp4"},
            {"id": "voice", "kind": "audio", "path": "sources/voice.wav"},
        ],
    )
    document["audio_tracks"] = [
        {"source_id": "voice", "role": "music", "start_s": 1, "end_s": 3, "in_s": 2},
        {"source_id": "voice", "role": "effect", "start_s": 2, "end_s": 6, "in_s": 8, "loop": True},
    ]
    return document


class AudioTracksSelectionTests(UiTestCase):
    """A15: o uso das fontes e o "Copiar para IA" listam as trilhas de `audio_tracks`, mesmo fora de segmento."""

    NAMES = ("main.mp4", "voice.wav")

    def test_a15_a_source_used_only_by_tracks_shows_the_track_intervals_in_usage_and_in_the_source_selection(self) -> None:
        """A15: `voice` só aparece nas trilhas e tem `kind` `track`, índice da trilha e o intervalo (loop como nos usos)."""

        with ui_workdir() as workdir:
            self.install(workdir, audio_tracks_plan(), names=self.NAMES)
            with serving(workdir) as harness:
                client = harness.client()
                sources = {item["id"]: item for item in client.get("/api/state").json["data"]["plan"]["sources"]}
                selection = client.get("/api/source/selection?source_id=voice&start=2&end=9").json["data"]

        uses = [(u["kind"], u["index"], u["role"], u["source_in_s"], u["source_out_s"], u["start_s"], u["end_s"], u["loop"])
                for u in sources["voice"]["uses"]]
        self.assertEqual(uses, [("track", 1, "music", 2.0, 4.0, 1.0, 3.0, False), ("track", 2, "effect", 8.0, 10.0, 2.0, 6.0, True)])
        self.assertEqual(sources["voice"]["used_count"], 2)
        self.assertEqual([(u["kind"], u["index"]) for u in sources["main"]["uses"]][:1], [("segment", 1)])
        self.assertEqual(sources["main"]["used_count"], 2, "as trilhas não entram na contagem de usos de `main`")
        self.assertEqual(
            [(part["kind"], part["index"], part["role"], part["source_in_s"], part["source_out_s"], part["start_s"], part["end_s"], part["loop"])
             for part in selection["parts"]],
            [("track", 1, "music", 2.0, 4.0, 1.0, 3.0, False), ("track", 2, "effect", 8.0, 9.0, 2.0, 6.0, True)],
        )
        self.assertIn(
            '- Trilha 1 (music): 2.000 s a 4.000 s da fonte, na montagem de 00:00:01:00 a 00:00:03:00 (1.000 s a 3.000 s)',
            selection["text"],
        )
        self.assertIn("na montagem, em loop, de 00:00:02:00 a 00:00:06:00 (2.000 s a 6.000 s)", selection["text"])

    def test_a15_the_montage_selection_lists_the_tracks_that_cross_it_before_the_request(self) -> None:
        """A15: com `audio_tracks`, `tracks` e a seção "Trilhas:" (fonte, role, intervalos na fonte e na montagem) vêm antes de "Pedido:"."""

        with ui_workdir() as workdir:
            self.install(workdir, audio_tracks_plan(), names=self.NAMES)
            with serving(workdir) as harness:
                client = harness.client()
                crossing = client.get("/api/selection?start=2.5&end=5").json["data"]
                before = client.get("/api/selection?start=0&end=0.5").json["data"]

        self.assertEqual(
            crossing["tracks"],
            [
                {"index": 1, "source_id": "voice", "role": "music", "loop": False, "source_in_s": 3.5, "source_out_s": 4.0,
                 "start_s": 2.5, "end_s": 3.0},
                {"index": 2, "source_id": "voice", "role": "effect", "loop": True, "source_in_s": 8.0, "source_out_s": 10.0,
                 "start_s": 2.5, "end_s": 5.0},
            ],
        )
        lines = crossing["text"].split("\n")
        self.assertEqual(lines[-4:], [
            "Trilhas:",
            '- Trilha 1 (music): fonte "voice", 3.500 s a 4.000 s da fonte, na montagem de 00:00:02:12 a 00:00:03:00 (2.500 s a 3.000 s)',
            '- Trilha 2 (effect): fonte "voice", 8.000 s a 10.000 s da fonte, na montagem, em loop, de 00:00:02:12 a 00:00:05:00 (2.500 s a 5.000 s)',
            "Pedido:",
        ])
        self.assertEqual(lines[lines.index("Legendas:") + 1], "- nenhum")
        self.assertEqual(before["tracks"], [])
        self.assertTrue(before["text"].endswith("Trilhas:\n- nenhum\nPedido:"))

    def test_a15_a_plan_without_audio_tracks_keeps_the_2_8_0_keys_and_text(self) -> None:
        """A15 (preservação): sem `audio_tracks` a seleção na montagem não ganha `tracks` nem "Trilhas:", e os usos não ganham `role`."""

        with ui_workdir() as workdir:
            self.install(workdir, simple_plan())
            with serving(workdir) as harness:
                client = harness.client()
                data = client.get("/api/selection?start=0&end=2").json["data"]
                uses = client.get("/api/state").json["data"]["plan"]["sources"][0]["uses"]

        self.assertNotIn("tracks", data)
        self.assertNotIn("Trilhas:", data["text"])
        self.assertTrue(data["text"].endswith("Legendas:\n- nenhum\nPedido:"))
        self.assertTrue(all("role" not in use for use in uses))


VIEW_KEYS_2_9_0 = {
    "plan_sha256", "sources_fingerprint", "duration_s", "frame_rate", "profile", "sources", "segments", "layers", "captions",
}
"""Chaves de `data.plan` de `GET /api/state` na 2.9.0 (plano sem `audio_tracks` e sem `crossfade`)."""

SEGMENT_KEYS_2_9_0 = {
    "index", "start_s", "end_s", "duration_s", "audio_start_s", "audio_end_s", "source_id", "source_in_s", "source_out_s", "fit",
    "audio_mode", "tracks",
}
"""Chaves de cada segmento de `data.plan.segments` na 2.9.0."""


class PlanViewPhase18Tests(UiTestCase):
    """A11 (phase 18): `/api/state` traz as trilhas validadas e o crossfade dos cortes só quando o plano os declara."""

    NAMES = ("main.mp4", "voice.wav")

    def plan_view(self, document: dict[str, Any]) -> dict[str, Any]:
        """`data.plan` de `GET /api/state` para o plano dado."""

        with ui_workdir() as workdir:
            self.install(workdir, document, names=self.NAMES)
            with serving(workdir) as harness:
                response = harness.client().get("/api/state")
        self.assertEqual(response.status, 200, response.body)
        return response.json["data"]["plan"]

    def test_a11_com_trilhas_o_estado_traz_as_trilhas_validadas_com_os_padroes(self) -> None:
        """A11: com `audio_tracks`, `plan.audio_tracks` lista cada trilha com os campos públicos e os padrões aplicados."""

        document = audio_tracks_plan()
        document["audio_tracks"][0].update({"fade_in_s": 0.5, "gain_points": [{"t_s": 0.5, "gain_db": -6}]})
        plan = self.plan_view(document)
        music, effect = plan["audio_tracks"]
        self.assertEqual(
            music,
            {"source_id": "voice", "role": "music", "start_s": 1.0, "end_s": 3.0, "in_s": 2.0, "gain_db": 0.0, "loop": False,
             "fade_in_s": 0.5, "fade_out_s": 0.0, "gain_points": [{"t_s": 0.5, "gain_db": -6.0}], "source_out_s": 4.0},
        )
        self.assertEqual((effect["role"], effect["loop"], effect["gain_points"]), ("effect", True, []))
        # Com `loop` o fim do intervalo na fonte é o fim da fonte (10 s), não `in_s` + duração (8 + 4 = 12 s): a dica da timeline o usa.
        self.assertEqual((effect["in_s"], effect["source_out_s"]), (8.0, 10.0))
        self.assertEqual(set(plan) - VIEW_KEYS_2_9_0, {"audio_tracks"})
        self.assertEqual({key for segment in plan["segments"] for key in segment} - SEGMENT_KEYS_2_9_0, set())

    def test_a11_sem_trilhas_nem_crossfade_o_estado_tem_as_chaves_da_2_9_0(self) -> None:
        """A11 (preservação): sem `audio_tracks` e sem `crossfade` o conjunto de chaves da visão e de cada segmento é o da 2.9.0."""

        for name, document in (("simples", simple_plan()), ("rico", rich_plan())):
            with self.subTest(name):
                with ui_workdir() as workdir:
                    self.install(workdir, document)
                    with serving(workdir) as harness:
                        plan = harness.client().get("/api/state").json["data"]["plan"]
                self.assertEqual(set(plan), VIEW_KEYS_2_9_0)
                for segment in plan["segments"]:
                    self.assertEqual(set(segment), SEGMENT_KEYS_2_9_0)

    def test_a11_crossfade_aparece_so_nos_segmentos_vizinhos_do_corte_declarado(self) -> None:
        """A11: corte com `crossfade: true` põe `crossfade_out_s` no anterior e `crossfade_in_s` no seguinte; `false` não põe nada."""

        def cut_plan(crossfade: bool) -> dict[str, Any]:
            document = base_plan(
                [segment(2, 6), segment(12, 14, [track(11.7, 14.0)]), segment(22, 24)],
                cuts=[{"after_segment": 1, "type": "j", "duration_s": 0.3, "crossfade": crossfade}],
                sources=[{"id": "main", "kind": "video", "path": "sources/main.mp4"}],
            )
            return document

        crossed = self.plan_view(cut_plan(True))["segments"]
        self.assertEqual(crossed[0]["crossfade_out_s"], 0.3)
        self.assertNotIn("crossfade_in_s", crossed[0])
        self.assertEqual(crossed[1]["crossfade_in_s"], 0.3)
        self.assertNotIn("crossfade_out_s", crossed[1])
        self.assertEqual(set(crossed[2]), SEGMENT_KEYS_2_9_0)
        plain = self.plan_view(cut_plan(False))["segments"]
        self.assertTrue(all(set(segment) == SEGMENT_KEYS_2_9_0 for segment in plain))


class SourceSelectionTests(UiTestCase):
    """O texto e a situação da seleção na fonte conferem com `plan validate` e com o plano."""

    def selection(self, client: Client, source_id: str, start: float, end: float) -> dict[str, Any]:
        """`data` de `GET /api/source/selection` para o trecho dado."""

        response = client.get(f"/api/source/selection?source_id={source_id}&start={start}&end={end}")
        self.assertEqual(response.status, 200, response.body)
        return response.json["data"]

    @staticmethod
    def parts(data: dict[str, Any]) -> list[tuple[Any, ...]]:
        """Partes na forma `(tipo, índice, fonte de, fonte até, montagem de, montagem até, loop)`."""

        return [
            (p["kind"], p["index"], p["source_in_s"], p["source_out_s"], p["start_s"], p["end_s"], p["loop"])
            for p in data["parts"]
        ]

    def test_used_discarded_and_partial_selections_with_their_places_in_the_assembly(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            validation = validate_plan(workdir)
            segments = {item["index"]: item for item in validation["timeline"]["segments"]}
            with serving(workdir) as harness:
                client = harness.client()
                # Usado: 3 a 5 s de main cabem em S1 (e, em 3 a 4 s, também em S4), vídeo e áudio de S1.
                used = self.selection(client, "main", 3, 5)
                self.assertEqual(used["status"], "used")
                self.assertEqual(
                    self.parts(used),
                    [
                        ("segment", 4, 3.0, 4.0, 9.0, 10.0, False),
                        ("segment", 1, 3.0, 5.0, 1.0, 3.0, False),
                        ("audio", 1, 3.0, 5.0, 1.0, 3.0, False),
                    ],
                )
                # A posição na montagem sai da timeline do plano: início do segmento mais o deslocamento na fonte.
                self.assertEqual(used["parts"][1]["start_s"], segments[1]["start_s"] + (3 - 2))
                self.assertEqual(used["parts"][0]["start_s"], segments[4]["start_s"] + (3 - 2))
                # Parcial: 5 a 8 s só cobre 5 a 6 s (S1 e a trilha em loop de S4); o resto não é usado.
                partial = self.selection(client, "main", 5, 8)
                self.assertEqual(partial["status"], "partial")
                self.assertEqual(
                    self.parts(partial),
                    [
                        ("segment", 1, 5.0, 6.0, 3.0, 4.0, False),
                        ("audio", 1, 5.0, 6.0, 3.0, 4.0, False),
                        ("audio", 4, 5.0, 6.0, 8.0, 10.0, True),
                    ],
                )
                self.assertEqual(
                    partial["text"],
                    "\n".join(
                        [
                            "Trecho da fonte",
                            f"Trabalho: {workdir.name}",
                            "Plano: raiz do trabalho (plan.json), sem --plan",
                            f"Plano (SHA-256): {validation['plan_sha256']}",
                            'Fonte: "main" (vídeo)',
                            "Intervalo: 00:00:05:00 a 00:00:08:00 (5.000 s a 8.000 s), duração 3.000 s (00:00:03:00)",
                            "Situação: parcialmente usado",
                            "Partes usadas:",
                            "- Segmento 1: 5.000 s a 6.000 s da fonte, na montagem de 00:00:03:00 a 00:00:04:00 (3.000 s a 4.000 s)",
                            "- Áudio do segmento 1: 5.000 s a 6.000 s da fonte, na montagem de 00:00:03:00 a 00:00:04:00 (3.000 s a 4.000 s)",
                            "- Áudio do segmento 4: 5.000 s a 6.000 s da fonte, na montagem, em loop, de 00:00:08:00 a 00:00:10:00 (8.000 s a 10.000 s)",
                            "Pedido:",
                        ]
                    ),
                )
                self.assertEqual((partial["start_timecode"], partial["end_timecode"], partial["duration_timecode"]),
                                 ("00:00:05:00", "00:00:08:00", "00:00:03:00"))
                # Descartado: 7 a 10 s de main não aparece na montagem.
                discarded = self.selection(client, "main", 7, 10)
                self.assertEqual((discarded["status"], discarded["parts"]), ("discarded", []))
                self.assertIn("Situação: descartado\nPartes usadas:\n- nenhum\nPedido:", discarded["text"])
                self.assertTrue(discarded["text"].endswith("Pedido:"))
                # O áudio J de S2 vem da fonte antes do vídeo dela e aparece na montagem antes de S2 começar.
                joint = self.selection(client, "main", 11.7, 12.0)
                self.assertEqual(joint["status"], "used")
                self.assertEqual(self.parts(joint), [("audio", 2, 11.7, 12.0, 3.7, 4.0, False)])
                self.assertEqual(
                    (joint["parts"][0]["start_timecode"], joint["parts"][0]["end_timecode"]), ("00:00:03:17", "00:00:04:00")
                )
                # A camada de vídeo e o segmento 3 usam trechos vizinhos da mesma fonte: tocar-se não é usar mais.
                tail = self.selection(client, "main", 22, 26)
                self.assertEqual((tail["status"], [p[:2] for p in self.parts(tail)]), ("used", [("segment", 3), ("audio", 3)][:1] + [("layer", 3)]))
                # Fonte só de áudio: situação e tipo no texto; a parte de `voice` usada é a janela ouvida.
                voice = self.selection(client, "voice", 0, 5)
                self.assertEqual((voice["status"], self.parts(voice)), ("partial", [("audio", 3, 0.0, 2.0, 6.0, 8.0, False)]))
                self.assertIn('Fonte: "voice" (áudio)', voice["text"])
                self.assertEqual(self.selection(client, "voice", 3, 5)["status"], "discarded")
                self.assertEqual(self.selection(client, "voice", 0, 2)["status"], "used")

    def test_the_copied_text_names_the_plan_and_how_the_cli_chooses_it(self) -> None:
        """A13 no modo Fonte: a raiz é o `plan.json` (sem `--plan`); um plano extra traz o nome e o `--plan <nome>`."""

        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            extra = workdir / "plans" / "b"
            extra.mkdir(parents=True)
            (extra / "plan.json").write_text(json.dumps(simple_plan()), encoding="utf-8")
            with serving(workdir) as harness:
                client = harness.client()
                wait_until(lambda: client.get("/api/state?plan=b").json["data"]["state"] == "ready",
                           message="o plano extra não carregou")
                root = client.get("/api/source/selection?source_id=main&start=3&end=5").json["data"]
                shown = client.get("/api/source/selection?source_id=main&start=3&end=5&plan=b").json["data"]
        self.assertEqual(root["text"].splitlines()[2], "Plano: raiz do trabalho (plan.json), sem --plan")
        self.assertEqual((shown["plan_name"], shown["text"].splitlines()[2]),
                         ("b", "Plano: b (plans/b/plan.json), use --plan b nos comandos da CLI"))
        self.assertNotEqual(shown["plan_sha256"], root["plan_sha256"])

    def test_the_text_has_no_absolute_path_and_no_token(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            with serving(workdir) as harness:
                client = harness.client()
                data = self.selection(client, "main", 0, 30)
            blob = json.dumps(data)
            for forbidden in (str(workdir), str(PROJECT_ROOT), "sources/", ".mp4", harness.token, "\\\\"):
                self.assertNotIn(forbidden, blob)

    def test_requests_outside_the_allowlist_are_refused(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            with serving(workdir) as harness:
                client = harness.client()
                refused = {
                    "fonte fora do plano": "source_id=outra&start=0&end=1",
                    "fonte de imagem": "source_id=logo&start=0&end=1",
                    "maiúsculas": "source_id=Main&start=0&end=1",
                    "caminho": "source_id=..%2Fmain&start=0&end=1",
                    "barra invertida": "source_id=sources%5Cmain&start=0&end=1",
                    "id com 65 caracteres": f"source_id={'a' * 65}&start=0&end=1",
                    "sem source_id": "start=0&end=1",
                    "source_id repetido": "source_id=main&source_id=voice&start=0&end=1",
                    "campo a mais": "source_id=main&start=0&end=1&res=full",
                    "invertida": "source_id=main&start=3&end=2",
                    "vazia": "source_id=main&start=2&end=2",
                    "depois do fim da fonte": "source_id=main&start=2&end=30.5",
                    "voice depois do fim": "source_id=voice&start=0&end=10.5",
                    "expoente": "source_id=main&start=1e0&end=2",
                    "negativa": "source_id=main&start=-1&end=2",
                }
                for name, query in refused.items():
                    with self.subTest(name):
                        response = client.get(f"/api/source/selection?{query}")
                        self.assertEqual((response.status, response.code), (400, "ARGUMENT_INVALID"), response.body)
                        for secret in (str(workdir), "outra", "Main"):
                            self.assertNotIn(secret, response.body.decode("utf-8"))
                # O limite exato da fonte é aceito.
                self.assertEqual(self.selection(client, "main", 0, 30)["status"], "partial")
                self.assertEqual(client.request("POST", "/api/source/selection?source_id=main&start=0&end=1",
                                                headers={"Origin": f"http://127.0.0.1:{harness.port}"}).status, 405)


class SourceMediaApiTests(BigSourceTestCase):
    """Stream e quadro da fonte inteira pela API: comando do núcleo, proxy, áudio, término e `SOURCE_INVALID`."""

    def setUp(self) -> None:
        self.recorder = RecordedProcesses()
        self.addCleanup(self.recorder.kill_all)

    def expected_arguments(self, workdir: Path, source_id: str, start_s: float, resolution: str) -> list[str]:
        """Argumentos do núcleo para o mesmo pedido de stream."""

        _, validation = load_validated_plan(workdir)
        return live.source_stream_arguments(live.prepare_source_live(workdir, validation, source_id, start_s, resolution))

    def test_the_source_stream_is_the_core_command_and_a_valid_fragmented_mp4(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                for resolution, canvas in (("1/2", (80, 44)), ("full", (160, 90))):
                    with self.subTest(resolution=resolution):
                        before = len(self.recorder.arguments)
                        response = client.get(f"/api/source/stream?source_id=main&t=10.04&res={resolution}")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers["content-type"], "video/mp4")
                        self.assertEqual(response.headers["x-editor-start-s"], "10.040000")
                        self.assertNotIn("content-length", response.headers)
                        self.assertEqual(len(self.recorder.arguments) - before, 1)
                        self.assertEqual(self.recorder.arguments[-1][1:], self.expected_arguments(workdir, "main", 10.04, resolution))
                        boxes = [kind for kind, _ in top_level_boxes(response.body)]
                        self.assertEqual(boxes[:2], ["ftyp", "moov"])
                        self.assertGreater(boxes.count("moof"), 1)
                        path = workdir / f"source-{resolution.replace('/', '-')}.mp4"
                        path.write_bytes(response.body)
                        info = probe(path)
                        streams = {item["codec_type"]: item for item in info["streams"]}
                        self.assertEqual((streams["video"]["codec_name"], streams["audio"]["codec_name"]), ("h264", "aac"))
                        self.assertEqual((streams["video"]["width"], streams["video"]["height"]), canvas)
                        # A fonte vai inteira (30 s) a partir de T, não só o que a montagem usa.
                        self.assertAlmostEqual(float(info["format"]["duration"]), 30.0 - 10.04, delta=0.2)
                # Não há script de filtro nem outro arquivo temporário: a fonte é uma transcodificação simples.
                self.assertEqual(list((workdir / ".tmp").glob(f"{LIVE_FILTER_PREFIX}*")), [])
            wait_until(lambda: all(p.poll() is not None for p in self.recorder.processes))

    def test_an_audio_only_source_is_served_without_image_and_has_no_frame(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            with serving(workdir) as harness:
                client = harness.client()
                response = client.get("/api/source/stream?source_id=voice&t=2&res=full")
                self.assertEqual((response.status, response.headers["content-type"]), (200, "video/mp4"))
                path = workdir / "voice.mp4"
                path.write_bytes(response.body)
                info = probe(path)
                self.assertEqual([(item["codec_type"], item["codec_name"]) for item in info["streams"]], [("audio", "aac")])
                self.assertAlmostEqual(float(info["format"]["duration"]), 8.0, delta=0.2)
                frame = client.get("/api/source/frame?source_id=voice&t=2&res=full")
                self.assertEqual((frame.status, frame.code), (400, "ARGUMENT_INVALID"))

    def test_the_source_frame_is_a_jpeg_of_the_source_at_t(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            with serving(workdir) as harness:
                client = harness.client()
                for resolution, canvas in (("full", (160, 90)), ("1/2", (80, 44)), ("1/4", (40, 22))):
                    with self.subTest(resolution=resolution):
                        response = client.get(f"/api/source/frame?source_id=main&t=20.5&res={resolution}")
                        self.assertEqual((response.status, response.headers["content-type"]), (200, "image/jpeg"))
                        self.assertEqual(response.headers["x-editor-start-s"], "20.480000")
                        self.assertTrue(response.body.startswith(b"\xff\xd8"))
                        path = workdir / f"source-frame-{resolution.replace('/', '-')}.jpg"
                        path.write_bytes(response.body)
                        video = probe(path)["streams"][0]
                        self.assertEqual((video["codec_name"], video["width"], video["height"]), ("mjpeg", *canvas))

    def test_fractions_read_the_proxy_and_full_reads_the_original_through_the_api(self) -> None:
        with ui_workdir() as workdir:
            make_source(workdir / "sources" / "main.mp4", "1920x1080")
            self.write_plan(workdir, {**simple_plan(), "segments": [segment(0, 1), segment(1, 2)]})
            self.assertEqual([item["status"] for item in build_proxies(workdir)["proxies"]], ["created"])
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                state = client.get("/api/state").json["data"]["plan"]["sources"][0]
                self.assertTrue(state["proxy"])
                for resolution in ("full", "1/2"):
                    with self.subTest(resolution=resolution):
                        response = client.get(f"/api/source/stream?source_id=main&t=0.5&res={resolution}")
                        self.assertEqual(response.status, 200)
                        used = self.recorder.arguments[-1]
                        read = Path(used[used.index("-i") + 1])
                        if resolution == "full":
                            self.assertEqual(read.name, "main.mp4")
                            self.assertEqual(read.parent.name, "sources")
                        else:
                            self.assertEqual(read.parent.name, "proxy")

    def test_closing_the_connection_ends_the_ffmpeg_process(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, self.big_plan(), names=("big.mp4",))
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                connection = open_slow_stream(harness, client, "/api/source/stream?source_id=main&t=0&res=full")
                try:
                    self.assertIn(b"200", connection.recv(128))
                    process = wait_until(lambda: self.recorder.processes[-1:] and self.recorder.processes[-1])
                    time.sleep(1.0)
                    self.assertIsNone(process.poll(), "o FFmpeg terminou sem o cliente consumir o stream")
                finally:
                    connection.close()
                wait_until(lambda: process.poll() is not None, timeout_s=15, message="o FFmpeg não terminou com a conexão")
                self.assertEqual(client.get("/api/state").status, 200)

    def test_one_source_stream_per_session_and_it_lives_beside_the_assembly_stream(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, self.big_plan(), names=("big.mp4",))
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                assembly = open_slow_stream(harness, client, "/api/stream?t=0&res=full")
                first = second = None
                try:
                    self.assertIn(b"200", assembly.recv(128))
                    montage = wait_until(lambda: self.recorder.processes[-1:] and self.recorder.processes[-1])
                    first = open_slow_stream(harness, client, "/api/source/stream?source_id=main&t=0&res=full")
                    self.assertIn(b"200", first.recv(128))
                    older = wait_until(lambda: len(self.recorder.processes) >= 2 and self.recorder.processes[-1])
                    second = open_slow_stream(harness, client, "/api/source/stream?source_id=main&t=5&res=full")
                    self.assertIn(b"200", second.recv(128))
                    newer = wait_until(lambda: len(self.recorder.processes) >= 3 and self.recorder.processes[-1])
                    # O segundo pedido de fonte encerra o primeiro; o stream da montagem é de outro tipo e segue vivo.
                    wait_until(lambda: older.poll() is not None, timeout_s=15, message="o stream anterior da fonte não foi encerrado")
                    self.assertIsNone(newer.poll())
                    self.assertIsNone(montage.poll())
                finally:
                    for connection in (assembly, first, second):
                        if connection is not None:
                            connection.close()
                wait_until(lambda: newer.poll() is not None and montage.poll() is not None, timeout_s=15)

    def test_a_missing_source_file_is_source_invalid_without_starting_ffmpeg(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                with patch.object(PlanState, "refresh", lambda self: None):
                    (workdir / "sources" / "main.mp4").rename(workdir / "sources" / "movida.mp4")
                    stream = client.get("/api/source/stream?source_id=main&t=1&res=full")
                    frame = client.get("/api/source/frame?source_id=main&t=1&res=full")
                    selection = client.get("/api/source/selection?source_id=main&start=0&end=1")
                for response in (stream, frame):
                    self.assertEqual((response.status, response.code), (409, "SOURCE_INVALID"))
                    self.assertEqual(response.json["error"]["message"], "Não foi possível ler uma fonte do plano.")
                    for secret in (str(workdir), "main.mp4", "movida"):
                        self.assertNotIn(secret, response.body.decode("utf-8"))
                self.assertEqual(self.recorder.arguments, [])
                # O texto da seleção só lê o plano: segue disponível para a fonte indisponível.
                self.assertEqual(selection.status, 200)

    def test_stream_and_frame_requests_outside_the_allowlist_never_start_ffmpeg(self) -> None:
        with ui_workdir() as workdir:
            self.install(workdir, source_plan(), names=SOURCE_NAMES)
            with patch.object(subprocess, "Popen", self.recorder), serving(workdir) as harness:
                client = harness.client()
                refused = {
                    "fonte fora do plano": "source_id=outra&t=1&res=full",
                    "fonte de imagem": "source_id=logo&t=0&res=full",
                    "maiúsculas": "source_id=MAIN&t=1&res=full",
                    "caminho": "source_id=..%2F..%2Fplan.json&t=1&res=full",
                    "caminho absoluto": "source_id=C%3A%5Cx&t=1&res=full",
                    "sem source_id": "t=1&res=full",
                    "sem t": "source_id=main&res=full",
                    "sem res": "source_id=main&t=1",
                    "campo a mais": "source_id=main&t=1&res=full&x=1",
                    "resolução inválida": "source_id=main&t=1&res=1/5",
                    "t negativo": "source_id=main&t=-1&res=full",
                    "t depois do fim": "source_id=main&t=30.5&res=full",
                    "t de voice depois do fim": "source_id=voice&t=10.5&res=full",
                    "t com expoente": "source_id=main&t=1e1&res=full",
                    "t NaN": "source_id=main&t=nan&res=full",
                    "t com 33 caracteres": f"source_id=main&t={'1' * 33}&res=full",
                }
                for route in ("stream", "frame"):
                    for name, query in refused.items():
                        with self.subTest(route=route, caso=name):
                            response = client.get(f"/api/source/{route}?{query}")
                            self.assertEqual((response.status, response.code), (400, "ARGUMENT_INVALID"), response.body)
                            for secret in (str(workdir), "outra", "MAIN", "plan.json"):
                                self.assertNotIn(secret, response.body.decode("utf-8"))
                self.assertEqual(client.request("POST", "/api/source/stream?source_id=main&t=1&res=full",
                                                headers={"Origin": f"http://127.0.0.1:{harness.port}"}).status, 405)
                self.assertEqual(self.recorder.arguments, [])
                # O limite exato da fonte é aceito, no último quadro.
                response = client.get("/api/source/frame?source_id=main&t=30&res=full")
                self.assertEqual((response.status, response.headers["x-editor-start-s"]), (200, "29.960000"))


# --- Lista de pedidos da revisão (P3, P5 e P6) ------------------------------------------------------


class RequestsTextApiTests(UiTestCase):
    """`POST /api/requests/text`: o texto "Copiar pedidos para IA" e a recusa de tudo fora da allowlist do corpo.

    Rota real, servidor real e plano real (`rich_plan`); nada é gravado e a nota escrita pelo humano nunca vai ao log.
    """

    def setUp(self) -> None:
        self.workdir_context = ui_workdir()
        self.workdir = self.workdir_context.__enter__()
        self.addCleanup(self.workdir_context.__exit__, None, None, None)
        self.install(self.workdir, rich_plan())

    def post(self, harness: Harness, client: Client, body: Any, *, headers: dict[str, str] | None = None,
             cookie: bool = True) -> Response:
        """`POST /api/requests/text` com a origem própria (a menos que `headers` a troque) e o corpo (bytes ou JSON)."""

        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        merged = {"Origin": f"http://127.0.0.1:{harness.port}", **(headers or {})}
        return client.request("POST", "/api/requests/text", body=payload, headers=merged, cookie=cookie)

    def test_the_text_lists_each_request_with_target_times_and_note_in_the_copy_conventions(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            plan = client.get("/api/state").json["data"]["plan"]
            rate, sha = plan["frame_rate"], plan["plan_sha256"]
            tc = lambda seconds: format_timecode(seconds, rate)  # noqa: E731
            requests = [
                {"action": "delete", "target": "item", "kind": "caption", "index": 2},
                {"action": "change", "target": "frame", "t": 5.0, "note": "tirar o logo do canto"},
                {"action": "change", "target": "range", "start": 3.5, "end": 6.5, "note": "cortar a respiração"},
                {"action": "delete", "target": "item", "kind": "segment", "index": 1},
                {"action": "change", "target": "item", "kind": "layer", "index": 2, "note": "logo menor"},
                {"action": "delete", "target": "source_frame", "source_id": "main", "t": 12.5},
            ]
            response = self.post(harness, client, {"plan_sha256": sha, "requests": requests})
            self.assertEqual(response.status, 200, response.body)
            data = response.json["data"]
            self.assertEqual(data["count"], 6)
            lines = data["text"].split("\n")
            self.assertEqual(lines[:4], [
                "Pedidos da revisão",
                f"Trabalho: {self.workdir.name}",
                "Plano: raiz do trabalho (plan.json), sem --plan",
                f"Plano (SHA-256): {sha}",
            ])
            self.assertEqual(lines[4], f'1. Excluir item: legenda 2 "Segunda\\nfala com \\"aspas\\"", montagem {tc(4.2)} a {tc(4.9)} (4.200 s a 4.900 s)')
            self.assertEqual(lines[5], f'2. Alterar quadro: montagem {tc(5.0)} (5.000 s), segmento 2 (fonte "main", 13.000 s). Pedido: "tirar o logo do canto"')
            self.assertEqual(lines[6], f'3. Alterar trecho: montagem {tc(3.5)} a {tc(6.5)} (3.500 s a 6.500 s); segmentos 1, 2 e 3. Pedido: "cortar a respiração"')
            self.assertEqual(lines[7], f'4. Excluir item: segmento 1 (fonte "main", 2.000 s a 6.000 s), montagem {tc(0)} a {tc(4)} (0.000 s a 4.000 s)')
            self.assertEqual(lines[8], f'5. Alterar item: camada 2 (imagem) fonte "logo", montagem {tc(3)} a {tc(7)} (3.000 s a 7.000 s). Pedido: "logo menor"')
            self.assertTrue(lines[9].startswith('6. Excluir quadro da fonte: fonte "main" '), lines[9])
            self.assertIn("aparece na montagem em", lines[9])
            self.assertIn("(segmento 2)", lines[9])
            self.assertEqual(len(lines), 10)
            # Só leitura: nada novo no trabalho, e a nota do humano não vai ao log.
            self.assertFalse((self.workdir / "approval.json").exists())
            self.assertFalse(any("tirar o logo" in line or "respiração" in line for line in harness.logs))

    def test_a_list_larger_than_the_one_kib_approval_body_is_accepted_up_to_its_own_ceiling(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = client.get("/api/state").json["data"]["plan"]["plan_sha256"]
            note = "é" * ui_limits.REQUEST_NOTE_MAX_CHARS
            requests = [{"action": "change", "target": "frame", "t": 1.0, "note": note}] * ui_limits.REQUESTS_MAX_ITEMS
            body = json.dumps({"plan_sha256": sha, "requests": requests}).encode()
            self.assertGreater(len(body), ui_limits.BODY_MAX_BYTES)
            self.assertLessEqual(len(body), ui_limits.REQUESTS_BODY_MAX_BYTES)
            response = self.post(harness, client, body)
            self.assertEqual((response.status, response.json["data"]["count"]), (200, ui_limits.REQUESTS_MAX_ITEMS))
            too_big = b'{"plan_sha256": "' + sha.encode() + b'", "requests": [], "x": "' + b"a" * ui_limits.REQUESTS_BODY_MAX_BYTES + b'"}'
            self.assertEqual(self.post(harness, client, too_big).status, 400)

    def test_another_plan_version_is_plan_changed_and_nothing_is_described(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            response = self.post(harness, client, {"plan_sha256": "0" * 64, "requests": [
                {"action": "delete", "target": "frame", "t": 1.0}]})
            self.assertEqual((response.status, response.code), (409, "PLAN_CHANGED"))
            self.assertNotIn("Pedidos da revisão", response.body.decode("utf-8"))

    def test_every_malformed_body_or_request_is_argument_invalid_without_echoing_it(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = client.get("/api/state").json["data"]["plan"]["plan_sha256"]
            ok = {"action": "delete", "target": "frame", "t": 1.0}
            bad_requests = {
                "lista vazia": [],
                "lista acima do teto": [ok] * (ui_limits.REQUESTS_MAX_ITEMS + 1),
                "pedido não objeto": ["x"],
                "ação desconhecida": [{**ok, "action": "move"}],
                "alvo desconhecido": [{**ok, "target": "layer"}],
                "campo a mais": [{**ok, "x": 1}],
                "alterar sem nota": [{"action": "change", "target": "frame", "t": 1.0}],
                "excluir com nota": [{**ok, "note": "x"}],
                "nota vazia": [{"action": "change", "target": "frame", "t": 1.0, "note": "   "}],
                "nota longa": [{"action": "change", "target": "frame", "t": 1.0, "note": "a" * (ui_limits.REQUEST_NOTE_MAX_CHARS + 1)}],
                "nota com controle": [{"action": "change", "target": "frame", "t": 1.0, "note": "a\x07b"}],
                "nota não texto": [{"action": "change", "target": "frame", "t": 1.0, "note": 3}],
                "tempo negativo": [{**ok, "t": -0.1}],
                "tempo depois do fim": [{**ok, "t": 8.5}],
                "tempo texto": [{**ok, "t": "1"}],
                "tempo booleano": [{**ok, "t": True}],
                "trecho invertido": [{"action": "delete", "target": "range", "start": 3, "end": 2}],
                "trecho vazio": [{"action": "delete", "target": "range", "start": 2, "end": 2}],
                "índice zero": [{"action": "delete", "target": "item", "kind": "segment", "index": 0}],
                "índice fora": [{"action": "delete", "target": "item", "kind": "segment", "index": 4}],
                "índice fracionário": [{"action": "delete", "target": "item", "kind": "segment", "index": 1.5}],
                "índice booleano": [{"action": "delete", "target": "item", "kind": "segment", "index": True}],
                "tipo de item desconhecido": [{"action": "delete", "target": "item", "kind": "plan", "index": 1}],
                "trilha sem audio_tracks": [{"action": "delete", "target": "item", "kind": "track", "index": 1}],
                "fonte de imagem": [{"action": "delete", "target": "source_frame", "source_id": "logo", "t": 0}],
                "fonte fora do plano": [{"action": "delete", "target": "source_frame", "source_id": "outra", "t": 0}],
                "fonte caminho": [{"action": "delete", "target": "source_frame", "source_id": "../plan.json", "t": 0}],
                "tempo da fonte depois do fim": [{"action": "delete", "target": "source_frame", "source_id": "main", "t": 31}],
            }
            for name, requests in bad_requests.items():
                with self.subTest(name):
                    response = self.post(harness, client, {"plan_sha256": sha, "requests": requests})
                    self.assertEqual((response.status, response.code), (400, "ARGUMENT_INVALID"), response.body)
                    self.assertNotIn("plan.json", response.body.decode("utf-8"))
            bad_bodies = {
                "sem requests": json.dumps({"plan_sha256": sha}).encode(),
                "hash fora do formato": json.dumps({"plan_sha256": "ABC", "requests": [ok]}).encode(),
                "campo a mais": json.dumps({"plan_sha256": sha, "requests": [ok], "x": 1}).encode(),
                "plano vazio": json.dumps({"plan_sha256": sha, "requests": [ok], "plan": ""}).encode(),
                "não JSON": b"nada",
                "não objeto": b"[]",
                "chave repetida": ('{"plan_sha256": "%s", "requests": [], "requests": []}' % sha).encode(),
            }
            for name, body in bad_bodies.items():
                with self.subTest(name):
                    self.assertEqual(self.post(harness, client, body).status, 400)
            self.assertEqual(self.post(harness, client, {"plan_sha256": sha, "requests": [ok], "plan": "nao-existe"}).status, 404)

    def test_the_route_requires_the_session_and_its_own_origin_and_only_accepts_post(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = client.get("/api/state").json["data"]["plan"]["plan_sha256"]
            body = {"plan_sha256": sha, "requests": [{"action": "delete", "target": "frame", "t": 1.0}]}
            self.assertEqual(self.post(harness, client, body, cookie=False).status, 401)
            self.assertEqual(self.post(harness, client, body, headers={"Origin": "http://evil.example"}).status, 403)
            payload = json.dumps(body).encode()
            self.assertEqual(client.request("POST", "/api/requests/text", body=payload).status, 403, "sem Origin")
            self.assertEqual(client.get("/api/requests/text").status, 405)
            self.assertEqual(self.post(harness, client, body).status, 200)


# --- Edição do texto da legenda pela revisão (P7) -------------------------------------------------


class CaptionTextApiTests(UiTestCase):
    """`POST /api/captions/text`: a única escrita da interface no plano, com o servidor, o plano e o disco reais.

    Cobre o caminho feliz (só o texto muda, o plano segue válido, o hash muda e a aprovação fica desatualizada), o plano de
    `plans/<nome>/`, o conflito com o agente, a repetição, duas gravações simultâneas, os limites do texto e do corpo e o
    acesso indevido, sempre conferindo que a recusa não tocou no arquivo e que o texto não vai ao log.
    """

    def setUp(self) -> None:
        self.workdir_context = ui_workdir()
        self.workdir = self.workdir_context.__enter__()
        self.addCleanup(self.workdir_context.__exit__, None, None, None)
        self.install(self.workdir, rich_plan())
        self.plan_path = self.workdir / "plan.json"

    def post(self, harness: Harness, client: Client, body: Any, *, headers: dict[str, str] | None = None,
             cookie: bool = True) -> Response:
        """`POST /api/captions/text` com a origem própria (a menos que `headers` a troque) e o corpo (bytes ou JSON)."""

        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        merged = {"Origin": f"http://127.0.0.1:{harness.port}", **(headers or {})}
        return client.request("POST", "/api/captions/text", body=payload, headers=merged, cookie=cookie)

    def shown_sha(self, client: Client, plan: str | None = None) -> str:
        """SHA-256 que a tela exibe para o plano (a raiz sem nome); o de `plans/` é carregado sob demanda, então espera."""

        query = "" if plan is None else f"?plan={plan}"
        loaded = wait_until(lambda: client.get(f"/api/state{query}").json["data"]["plan"], message="o plano não carregou")
        return loaded["plan_sha256"]

    def test_saving_changes_only_the_caption_text_keeps_the_plan_valid_and_makes_the_approval_stale(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = self.shown_sha(client)
            plan = client.get("/api/state").json["data"]["plan"]
            approved = client.request("POST", "/api/approve", body=json.dumps(
                {"plan_sha256": sha, "sources_fingerprint": plan["sources_fingerprint"]}).encode(),
                headers={"Origin": f"http://127.0.0.1:{harness.port}"})
            self.assertEqual(approved.status, 200, approved.body)
            before = json.loads(self.plan_path.read_text(encoding="utf-8"))
            response = self.post(harness, client, {"plan_sha256": sha, "index": 1, "text": "Fala corrigida, com acento"})
            self.assertEqual(response.status, 200, response.body)
            data = response.json["data"]
            self.assertEqual((data["index"], data["occurrences"]), (1, 1))
            self.assertNotEqual(data["plan_sha256"], sha)
            raw = self.plan_path.read_text(encoding="utf-8")
            after = json.loads(raw)
            expected = copy.deepcopy(before)
            expected["captions"]["items"][0]["text"] = "Fala corrigida, com acento"
            self.assertEqual(after, expected, "só o texto da legenda 1 mudou")
            self.assertEqual(list(after), list(before), "a ordem das chaves é a lida")
            self.assertIn("Fala corrigida, com acento", raw, "UTF-8 sem escape")
            self.assertTrue(raw.startswith('{\n  "'), "indentação de 2")
            self.assertEqual(validate_plan(self.workdir)["plan_sha256"], data["plan_sha256"], "o plano gravado é válido e é o do hash")
            wait_until(lambda: self.shown_sha(client) == data["plan_sha256"], message="a vigia não recarregou o plano")
            wait_until(lambda: client.get("/api/state").json["data"]["approval"]["state"] == "stale",
                       message="a aprovação não ficou desatualizada")
            self.assertIn("ui: legenda gravada", "\n".join(harness.logs))
            self.assertFalse(any("Fala corrigida" in line for line in harness.logs), "o texto não vai ao log")
            self.assertEqual([entry.name for entry in (self.workdir / ".tmp").glob(".plan-*")], [], "sem temporário sobrando")

    def test_a_plan_of_plans_folder_is_edited_alone_and_a_line_break_is_kept(self) -> None:
        other = self.workdir / "plans" / "curto"
        other.mkdir(parents=True)
        (other / "plan.json").write_text(json.dumps(rich_plan()), encoding="utf-8")
        root_before = self.plan_path.read_bytes()
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = self.shown_sha(client, "curto")
            response = self.post(harness, client, {"plan_sha256": sha, "index": 2, "text": "Linha um\nlinha dois", "plan": "curto"})
            self.assertEqual(response.status, 200, response.body)
            edited = json.loads((other / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(edited["captions"]["items"][1]["text"], "Linha um\nlinha dois")
            self.assertEqual(self.plan_path.read_bytes(), root_before, "a raiz não muda")

    def test_a_plan_changed_by_the_agent_is_refused_without_writing_and_a_repeat_is_refused_too(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = self.shown_sha(client)
            # O agente muda o plano (outro texto na legenda 2) depois que a tela carregou a versão `sha`.
            agent = json.loads(self.plan_path.read_text(encoding="utf-8"))
            agent["captions"]["items"][1]["text"] = "Mudado pelo agente"
            self.write_plan(self.workdir, agent)
            agent_bytes = self.plan_path.read_bytes()
            response = self.post(harness, client, {"plan_sha256": sha, "index": 1, "text": "Da revisão"})
            self.assertEqual((response.status, response.code), (409, "PLAN_CHANGED"))
            self.assertEqual(self.plan_path.read_bytes(), agent_bytes, "nada gravado")
            self.assertIn("ui: legenda não gravada (PLAN_CHANGED)", "\n".join(harness.logs))
            # Repetição: a primeira gravação muda o hash, então o mesmo pedido de novo é recusado.
            current = validate_plan(self.workdir)["plan_sha256"]
            body = {"plan_sha256": current, "index": 1, "text": "Primeira vez"}
            self.assertEqual(self.post(harness, client, body).status, 200)
            saved = self.plan_path.read_bytes()
            again = self.post(harness, client, body)
            self.assertEqual((again.status, again.code), (409, "PLAN_CHANGED"))
            self.assertEqual(self.plan_path.read_bytes(), saved)

    def test_two_simultaneous_saves_of_the_same_version_write_exactly_one(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = self.shown_sha(client)
            results: list[int] = []
            barrier = threading.Barrier(2)

            def save(text: str) -> None:
                barrier.wait()
                results.append(self.post(harness, client, {"plan_sha256": sha, "index": 1, "text": text}).status)

            threads = [threading.Thread(target=save, args=(text,)) for text in ("Versão A", "Versão B")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
            self.assertEqual(sorted(results), [200, 409])
            text = json.loads(self.plan_path.read_text(encoding="utf-8"))["captions"]["items"][0]["text"]
            self.assertIn(text, ("Versão A", "Versão B"))

    def test_text_index_and_body_outside_the_allowlist_are_refused_without_touching_the_file(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = self.shown_sha(client)
            original = self.plan_path.read_bytes()
            cases = {
                "texto vazio": {"plan_sha256": sha, "index": 1, "text": ""},
                "só espaços": {"plan_sha256": sha, "index": 1, "text": "   "},
                "201 caracteres": {"plan_sha256": sha, "index": 1, "text": "a" * (MAX_CAPTION_TEXT_CHARS + 1)},
                "texto número": {"plan_sha256": sha, "index": 1, "text": 7},
                "texto nulo": {"plan_sha256": sha, "index": 1, "text": None},
                "caractere de controle": {"plan_sha256": sha, "index": 1, "text": "a\x07b"},
                "tabulação": {"plan_sha256": sha, "index": 1, "text": "a\tb"},
                "índice zero": {"plan_sha256": sha, "index": 0, "text": "ok"},
                "índice negativo": {"plan_sha256": sha, "index": -1, "text": "ok"},
                "índice fora": {"plan_sha256": sha, "index": 3, "text": "ok"},
                "índice fracionário": {"plan_sha256": sha, "index": 1.5, "text": "ok"},
                "índice booleano": {"plan_sha256": sha, "index": True, "text": "ok"},
                "índice texto": {"plan_sha256": sha, "index": "1", "text": "ok"},
                "campo a mais": {"plan_sha256": sha, "index": 1, "text": "ok", "style": {}},
                "sem texto": {"plan_sha256": sha, "index": 1},
                "hash fora do formato": {"plan_sha256": sha.upper(), "index": 1, "text": "ok"},
                "plano vazio": {"plan_sha256": sha, "index": 1, "text": "ok", "plan": ""},
            }
            for name, body in cases.items():
                with self.subTest(name):
                    response = self.post(harness, client, body)
                    self.assertEqual((response.status, response.code), (400, "ARGUMENT_INVALID"), response.body)
                    self.assertEqual(self.plan_path.read_bytes(), original)
            self.assertEqual(self.post(harness, client, b"x" * (ui_limits.CAPTION_BODY_MAX_BYTES + 1)).status, 400)
            self.assertEqual(self.post(harness, client, b"nada").status, 400)
            self.assertEqual(self.post(harness, client, {"plan_sha256": sha, "index": 1, "text": "ok", "plan": "nao-existe"}).status, 404)
            # O teto do corpo cabe o texto mais longo aceito, escapado em JSON.
            longest = "\U0001F600" * (MAX_CAPTION_TEXT_CHARS // 2)
            self.assertLessEqual(len(json.dumps({"plan_sha256": sha, "index": 1, "text": longest}).encode()), ui_limits.CAPTION_BODY_MAX_BYTES)
            self.assertEqual(self.plan_path.read_bytes(), original)

    def test_the_route_requires_session_origin_and_post_and_an_invalid_plan_is_not_written(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = self.shown_sha(client)
            original = self.plan_path.read_bytes()
            body = {"plan_sha256": sha, "index": 1, "text": "ok"}
            self.assertEqual(self.post(harness, client, body, cookie=False).status, 401)
            self.assertEqual(self.post(harness, client, body, headers={"Origin": "http://evil.example"}).status, 403)
            self.assertEqual(client.request("POST", "/api/captions/text", body=json.dumps(body).encode()).status, 403)
            wrong_host = client.request("POST", "/api/captions/text", body=json.dumps(body).encode(),
                                        headers={"Origin": f"http://127.0.0.1:{harness.port}", "Host": "localhost"})
            self.assertEqual(wrong_host.code, "UI_HOST_INVALID")
            self.assertEqual(client.get("/api/captions/text").status, 405)
            self.assertEqual(self.plan_path.read_bytes(), original)
            # Plano inválido no disco (o agente quebrou o arquivo): a gravação é recusada e o arquivo fica como está.
            self.plan_path.write_text("{ quebrado", encoding="utf-8")
            broken = self.plan_path.read_bytes()
            response = self.post(harness, client, body)
            self.assertEqual((response.status, response.code), (409, "PLAN_INVALID"))
            self.assertEqual(self.plan_path.read_bytes(), broken)

    def test_a_plan_without_captions_has_no_item_to_edit(self) -> None:
        self.install(self.workdir, simple_plan())
        with serving(self.workdir) as harness:
            client = harness.client()
            response = self.post(harness, client, {"plan_sha256": self.shown_sha(client), "index": 1, "text": "ok"})
            self.assertEqual((response.status, response.code), (400, "ARGUMENT_INVALID"))


# --- Fonte inteira: tira, picos, aproveitamento e ajuste de trecho usado (P2, S1 a S3) -------------


class SourceOverviewApiTests(UiTestCase):
    """`GET /api/source/strip`, `GET /api/source/peaks`, os campos `used_parts`/`used_fraction` e o pedido `adjust`.

    FFmpeg real sobre as fontes sintéticas da classe (`main` de 30 s com áudio, `voice` WAV de 10 s, `logo` PNG).
    """

    def setUp(self) -> None:
        self.workdir_context = ui_workdir()
        self.workdir = self.workdir_context.__enter__()
        self.addCleanup(self.workdir_context.__exit__, None, None, None)
        self.install(self.workdir, source_plan(), names=SOURCE_NAMES)

    def test_the_strip_is_a_jpeg_mosaic_of_the_whole_source_and_is_reused(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            response = client.get("/api/source/strip?source_id=main")
            self.assertEqual((response.status, response.headers["content-type"]), (200, "image/jpeg"), response.body)
            self.assertTrue(response.body.startswith(b"\xff\xd8"))
            tiles, width, height = (int(response.headers[f"x-editor-{name}"]) for name in ("tiles", "tile-width", "tile-height"))
            self.assertEqual((tiles, height), (ui_limits.STRIP_TILES, ui_limits.STRIP_TILE_HEIGHT))
            self.assertEqual(width % 2, 0)
            probe = subprocess.run(
                [str(dependencies.resolve_executable("ffprobe")), "-v", "error", "-show_entries", "stream=width,height", "-of", "json", "-"],
                input=response.body, capture_output=True, check=True,
            )
            stream = json.loads(probe.stdout)["streams"][0]
            self.assertEqual((stream["width"], stream["height"]), (tiles * width, height), "um mosaico de uma linha")
            again = client.get("/api/source/strip?source_id=main")
            self.assertEqual(again.body, response.body, "a segunda leitura vem do cache")

    def test_the_strip_reads_the_source_proxy_and_holds_it_while_the_ffmpeg_reads(self) -> None:
        """Com proxy, a tira lê o proxy (e não o original) e o mantém marcado em uso até o FFmpeg terminar (2026-11-29)."""
        from editor.ui import overview

        proxy_path = self.workdir / ".tmp" / "proxy-da-tira.mp4"
        proxy_path.parent.mkdir(exist_ok=True)
        shutil.copy2(self.workdir / "sources" / "main.mp4", proxy_path)
        original = overview._run_bytes
        seen: list[tuple[list[str], bool]] = []
        with serving(self.workdir) as harness:
            manager = harness.server.review

            def recording(arguments, timeout_s):
                with manager._lock:
                    seen.append((arguments, bool(manager._active_paths.get(proxy_path))))
                return original(arguments, timeout_s)

            with patch.object(manager, "_proxy_for", return_value=proxy_path), \
                    patch.object(overview, "_run_bytes", recording):
                response = harness.client().get("/api/source/strip?source_id=main")
            self.assertEqual(response.status, 200, response.body)
            self.assertTrue(response.body.startswith(b"\xff\xd8"))
            (arguments, held), = seen
            self.assertEqual(arguments[arguments.index("-i") + 1], str(proxy_path))
            self.assertNotIn("-hwaccel", arguments, "lendo o proxy a tira não tenta a GPU")
            self.assertTrue(held, "o proxy não estava marcado em uso enquanto o FFmpeg o lia")
            with manager._lock:
                self.assertNotIn(proxy_path, manager._active_paths)

    def test_without_proxy_the_strip_tries_the_gpu_and_falls_back_to_the_cpu(self) -> None:
        """Sem proxy e com GPU utilizável, a tira tenta o NVDEC; se ele falha, avisa a pausa da GPU e sai pela CPU."""
        from editor.ui import overview

        original = overview._run_bytes
        attempts: list[bool] = []

        def gpu_breaks(arguments, timeout_s):
            attempts.append("-hwaccel" in arguments)
            if "-hwaccel" in arguments:
                raise overview.overview_failed()
            return original(arguments, timeout_s)

        with serving(self.workdir) as harness:
            manager = harness.server.review
            with patch.object(manager, "_proxy_for", return_value=None), \
                    patch.object(manager, "_gpu_usable", return_value=True), \
                    patch.object(manager, "gpu_failed") as failed, \
                    patch.object(overview, "_run_bytes", gpu_breaks):
                response = harness.client().get("/api/source/strip?source_id=main")
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(attempts, [True, False], "uma tentativa pela GPU e o retorno à CPU")
            failed.assert_called_once()

    def test_a_500_logs_the_route_the_code_and_the_cause_type_without_message_or_path(self) -> None:
        """Toda resposta 500 de API deixa no log a rota, o código e o tipo da causa (o áudio 500 do S04E53 não deixava nada).

        A mensagem da causa leva o caminho da fonte e não pode chegar ao log; a query (com `source_id`) também não.
        """
        from editor.ui import overview

        def failing(record, *arguments, **options):
            try:
                raise ValueError(f"leitura falhou em {self.workdir}")
            except ValueError as error:
                raise overview.overview_failed() from error

        with patch.object(overview, "build_strip", failing), serving(self.workdir) as harness:
            client = harness.client()
            self.assertEqual(client.get("/api/source/strip?source_id=main").status, 500)
            self.assertIn("ui: falha em /api/source/strip: OVERVIEW_FAILED (ValueError)", harness.logs)
            joined = "\n".join(harness.logs)
            self.assertNotIn(str(self.workdir), joined)
            self.assertNotIn("source_id", joined)
            # Erro do cliente (400) não é falha do servidor e não ganha linha de causa.
            client.get("/api/source/strip?source_id=outra")
            self.assertFalse([line for line in harness.logs if "falha em" in line and "OVERVIEW" not in line])

    def test_peaks_cover_the_whole_audio_and_sources_without_image_or_audio_are_handled(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            voice = client.get("/api/source/peaks?source_id=voice").json["data"]
            self.assertEqual((voice["has_audio"], voice["buckets"], len(voice["peaks"])), (True, ui_limits.PEAK_BUCKETS, ui_limits.PEAK_BUCKETS))
            self.assertTrue(all(0 <= peak <= 255 for peak in voice["peaks"]))
            # O `sine` do lavfi tem amplitude 1/8 (4096 de 32768): perto de 32 na escala de 0 a 255, em toda a duração.
            self.assertTrue(15 <= max(voice["peaks"]) <= 40, max(voice["peaks"]))
            self.assertGreater(min(voice["peaks"][:-2]), 10, "o seno ocupa a fonte inteira")
            self.assertEqual(client.get("/api/source/strip?source_id=voice").code, "ARGUMENT_INVALID", "fonte de áudio não tem tira")
            for query in ("source_id=logo", "source_id=outra", "source_id=..%2Fplan.json", "source_id=main&x=1", ""):
                with self.subTest(query):
                    self.assertEqual(client.get(f"/api/source/peaks?{query}").status, 400)
                    self.assertEqual(client.get(f"/api/source/strip?{query}").status, 400)

    def test_a_short_source_with_a_single_keyframe_still_fills_the_whole_strip(self) -> None:
        # Regressão: a fonte de 2 s do exemplo `workflow` tem um quadro-chave só; sem o `tpad` o `tile` nunca completava os
        # quadros e o FFmpeg saía com código 0 e nenhum byte.
        from editor.ui.overview import build_strip

        _, validation = load_validated_plan(PROJECT_ROOT / "tests" / "fixtures" / "workflow")
        record = next(item for item in validation["sources"] if item["kind"] == "video")
        strip = build_strip(record)
        self.assertTrue(strip["jpeg"].startswith(bytes([0xFF, 0xD8])), "JPEG")
        self.assertEqual(strip["tiles"], ui_limits.STRIP_TILES)

    def test_reduce_peaks_takes_the_largest_absolute_value_of_each_equal_band(self) -> None:
        from array import array
        from editor.ui.overview import reduce_peaks

        self.assertEqual(reduce_peaks(array("h", [0, 100, -32768, 5, 0, 0]), 3), [1, 255, 0])
        self.assertEqual(reduce_peaks(array("h"), 4), [0, 0, 0, 0])
        self.assertEqual(len(reduce_peaks(array("h", [1, 2, 3]), 10)), 10, "mais faixas que amostras")

    def test_the_state_reports_the_used_parts_and_the_used_fraction_of_each_source(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sources = {item["id"]: item for item in client.get("/api/state").json["data"]["plan"]["sources"]}
            # `main` (30 s): usos unidos em 2 a 6, 11,7 a 14,5 e 22 a 26 (EXPECTED_MAIN_USES) = 4 + 2,8 + 4 = 10,8 s.
            self.assertEqual(sources["main"]["used_parts"], 3)
            self.assertAlmostEqual(sources["main"]["used_fraction"], 0.36, places=4)
            self.assertEqual((sources["main"]["width"], sources["main"]["height"]), (160, 90))
            self.assertEqual(sources["voice"]["used_parts"], 1)
            self.assertNotIn("width", sources["voice"])

    def test_an_adjusted_box_is_described_as_expand_shorten_or_move_with_the_overlap(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            sha = client.get("/api/state").json["data"]["plan"]["plan_sha256"]
            base = {"action": "adjust", "target": "source_use", "source_id": "main", "kind": "segment", "index": 2,
                    "from_in": 12.0, "from_out": 14.0}

            def text(*requests: dict[str, Any]) -> Response:
                return client.request("POST", "/api/requests/text", body=json.dumps({"plan_sha256": sha, "requests": list(requests)}).encode(),
                                      headers={"Origin": f"http://127.0.0.1:{harness.port}"})

            response = text({**base, "to_in": 10.75, "to_out": 14.0}, {**base, "to_in": 12.0, "to_out": 13.0},
                            {**base, "to_in": 21.0, "to_out": 23.0})
            self.assertEqual(response.status, 200, response.body)
            lines = response.json["data"]["text"].split("\n")[4:]
            self.assertEqual(lines[0], '1. Expandir: segmento 2, fonte "main", entrada de 12.000 s para 10.750 s (+1.250 s)')
            self.assertEqual(lines[1], '2. Encurtar: segmento 2, fonte "main", saída de 14.000 s para 13.000 s (-1.000 s)')
            self.assertEqual(lines[2], '3. Mover: segmento 2, fonte "main", de 12.000 s a 14.000 s para 21.000 s a 23.000 s (+9.000 s); sobrepõe o segmento 3')
            for name, request in {
                "sem mudança": {**base, "to_in": 12.0, "to_out": 14.0},
                "mover mudando a duração": {**base, "to_in": 13.0, "to_out": 16.0},
                "janela de outra versão": {**base, "from_in": 11.0, "to_in": 10.0, "to_out": 14.0},
                "fora da fonte": {**base, "to_in": 12.0, "to_out": 31.0},
                "invertida": {**base, "to_in": 13.0, "to_out": 12.5},
                "ajuste em outro alvo": {"action": "adjust", "target": "frame", "t": 1.0},
                "alvo de ajuste com excluir": {**base, "action": "delete", "to_in": 10.0, "to_out": 14.0},
                "uso inexistente": {**base, "index": 9, "to_in": 10.0, "to_out": 14.0},
                "tipo de uso desconhecido": {**base, "kind": "caption", "to_in": 10.0, "to_out": 14.0},
                "fonte de imagem": {**base, "source_id": "logo", "to_in": 10.0, "to_out": 14.0},
            }.items():
                with self.subTest(name):
                    self.assertEqual(text(request).status, 400)


# --- Aprovação pela interface (T6) ------------------------------------------------------------------


APPROVE_FIELDS = ("plan_sha256", "sources_fingerprint")
STALE_MESSAGE = "O plano mudou desde que foi carregado. Revise a versão atual antes de aprovar."


class ApprovalApiTests(UiTestCase):
    """`POST /api/approve`, a situação da aprovação no estado e a recusa de tudo que não é a versão exibida."""

    def setUp(self) -> None:
        self.workdir_context = ui_workdir()
        self.workdir = self.workdir_context.__enter__()
        self.addCleanup(self.workdir_context.__exit__, None, None, None)
        self.install(self.workdir, simple_plan())
        self.approval_path = self.workdir / "approval.json"

    # --- Auxiliares ---

    def state(self, client: Client) -> dict[str, Any]:
        """`data` de `GET /api/state`."""

        response = client.get("/api/state")
        self.assertEqual(response.status, 200, response.body)
        return response.json["data"]

    def shown(self, client: Client) -> dict[str, str]:
        """Os dois valores que a tela devolve ao aprovar: `plan_sha256` e `sources_fingerprint` da versão exibida."""

        plan = self.state(client)["plan"]
        return {name: plan[name] for name in APPROVE_FIELDS}

    def approval(self, client: Client) -> dict[str, Any]:
        """Situação da aprovação que o estado informa."""

        return self.state(client)["approval"]

    def post(self, harness: Harness, client: Client, body: Any, *, headers: dict[str, str] | None = None) -> Response:
        """`POST /api/approve` com a origem própria (a menos que `headers` a troque) e o corpo (bytes ou JSON)."""

        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        merged = {"Origin": f"http://127.0.0.1:{harness.port}", **(headers or {})}
        return client.request("POST", "/api/approve", body=payload, headers=merged)

    def assert_nothing_written(self) -> None:
        """Não há `approval.json` nem sobra de publicação em `.tmp`."""

        self.assertFalse(self.approval_path.exists())
        self.assertEqual([entry.name for entry in (self.workdir / ".tmp").glob(".approval-*")], [])

    def edit_plan(self) -> None:
        """Muda o plano em disco (o primeiro corte fica 2 s mais curto), o que muda o hash canônico."""

        edited = simple_plan()
        edited["segments"][0]["video"]["out_s"] = 3
        edited["segments"][0]["audio"]["tracks"][0]["out_s"] = 3
        self.write_plan(self.workdir, edited)

    def await_approval(self, client: Client, state: str) -> dict[str, Any]:
        """Espera o estado informar a situação `state` da aprovação (a vigia e a conferência das fontes são assíncronas)."""

        return wait_until(
            lambda: (lambda value: value if value["state"] == state else None)(self.approval(client)),
            timeout_s=15, message=f"a aprovação não ficou {state}",
        )

    # --- A rota ---

    def test_approving_publishes_the_v2_record_and_the_real_render_full_accepts_it(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            shown = self.shown(client)
            self.assertEqual(self.approval(client), {"state": "none", "approved_at": None})
            response = self.post(harness, client, shown)
            self.assertEqual(response.status, 200, response.body)
            data = response.json["data"]
            self.assertEqual(response.json["command"], "ui approve")
            self.assertEqual(set(data), {"approved_at", "plan_sha256"})
            self.assertEqual(data["plan_sha256"], shown["plan_sha256"])
            # O registro é o v2 exato, com o SHA-256 completo de cada fonte, e não cita a preview.
            record = json.loads(self.approval_path.read_text(encoding="utf-8"))
            self.assertEqual(set(record), {"schema_version", "approved_at", "plan_sha256", "sources"})
            self.assertEqual(record["schema_version"], 2)
            self.assertEqual((record["approved_at"], record["plan_sha256"]), (data["approved_at"], shown["plan_sha256"]))
            self.assertEqual(
                record["sources"],
                [{"source_id": "main", "sha256": hashlib.sha256((self.workdir / "sources" / "main.mp4").read_bytes()).hexdigest()}],
            )
            # O caminho do arquivo e o do trabalho nunca saem pela API.
            for secret in (str(self.workdir), self.workdir.name, "approval.json", "artifact_path", "\\\\"):
                self.assertNotIn(secret, response.body.decode("utf-8"))
            # O estado fica em dia na hora, sem calcular o SHA-256 das fontes (a própria rota já o conferiu).
            with patch.object(ui_approval, "verify_approval", side_effect=AssertionError("não deve hashear as fontes")):
                self.assertEqual(self.approval(client), {"state": "current", "approved_at": data["approved_at"]})
            # A barreira da full aceita o registro, e a CLI real renderiza a full com ele (sem preview).
            _, validation = load_validated_plan(self.workdir)
            self.assertEqual(verify_approval(self.workdir, validation)["approved_at"], data["approved_at"])
        self.assertFalse((self.workdir / "preview.mp4").exists())
        result, envelope = run_cli("render", "full", "--workdir", str(self.workdir), "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(envelope["ok"])
        self.assertTrue((self.workdir / "full.mp4").is_file())

    def test_the_root_seal_and_approval_use_only_the_root_approval_with_a_plan_folder_present(self) -> None:
        """Substitui o A10 da phase-11 (phase 12, A5): o `approval.json` de `plans/a` não vira o selo da raiz nem é tocado ao
        aprovar a raiz, e o plano `a` tem o próprio selo (o dele, nunca o da raiz)."""

        extra = self.workdir / "plans" / "a"
        extra.mkdir(parents=True)
        shutil.copy2(self.workdir / "plan.json", extra / "plan.json")
        # Conteúdo inválido de propósito: se o selo da raiz o lesse, sairia `stale` em vez de `none`.
        extra_approval = extra / "approval.json"
        extra_approval.write_bytes(b'{"de":"outro plano"}')
        before = (extra_approval.read_bytes(), extra_approval.stat().st_mtime_ns)
        with serving(self.workdir) as harness:
            client = harness.client()
            shown = self.shown(client)
            self.assertEqual(self.approval(client), {"state": "none", "approved_at": None})
            response = self.post(harness, client, shown)
            self.assertEqual(response.status, 200, response.body)
            self.assertTrue(self.approval_path.is_file())
            record = json.loads(self.approval_path.read_text(encoding="utf-8"))
            self.assertEqual(record["plan_sha256"], shown["plan_sha256"])
            self.assertEqual(self.approval(client), {"state": "current", "approved_at": response.json["data"]["approved_at"]})
            # O selo do plano `a` é o do registro dele (aqui corrompido), não o da raiz recém-aprovada.
            wait_until(lambda: client.get("/api/state?plan=a").json["data"]["state"] == "ready", message="a não carregou")
            self.assertEqual(client.get("/api/state?plan=a").json["data"]["approval"], {"state": "stale", "approved_at": None})
        self.assertEqual((extra_approval.read_bytes(), extra_approval.stat().st_mtime_ns), before)
        self.assertEqual(sorted(entry.name for entry in extra.iterdir()), ["approval.json", "plan.json"])

    def test_a_plan_edited_after_loading_is_refused_without_touching_the_current_approval(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            shown = self.shown(client)
            self.assertEqual(self.post(harness, client, shown).status, 200)
            before = (self.approval_path.read_bytes(), self.approval_path.stat().st_mtime_ns)
            self.edit_plan()
            # O servidor compara com o plano em disco na hora do clique, sem esperar a vigia perceber a edição.
            refused = self.post(harness, client, shown)
            self.assertEqual((refused.status, refused.code), (409, "APPROVAL_PLAN_CHANGED"), refused.body)
            self.assertEqual(refused.json["error"]["message"], STALE_MESSAGE)
            self.assertEqual((self.approval_path.read_bytes(), self.approval_path.stat().st_mtime_ns), before)
            self.assertEqual([entry.name for entry in (self.workdir / ".tmp").glob(".approval-*")], [])

    def test_a_plan_edited_after_loading_creates_no_file_when_nothing_was_approved(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            shown = self.shown(client)
            self.edit_plan()
            refused = self.post(harness, client, shown)
            self.assertEqual((refused.status, refused.code), (409, "APPROVAL_PLAN_CHANGED"), refused.body)
            self.assert_nothing_written()
            # A versão recarregada, essa sim, é aprovada.
            reloaded = wait_until(
                lambda: (lambda value: value if value != shown else None)(self.shown(client)),
                timeout_s=10, message="o hash não mudou",
            )
            self.assertEqual(self.post(harness, client, reloaded).status, 200)

    def test_a_source_changed_after_loading_is_refused_and_the_reloaded_version_is_approved(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            shown = self.shown(client)
            source = self.workdir / "sources" / "main.mp4"
            metadata = source.stat()
            # Mesmo plano, mesmo conteúdo, outro `mtime_ns`: a impressão leve diverge e a aprovação é recusada.
            os.utime(source, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 5_000_000_000))
            refused = self.post(harness, client, shown)
            self.assertEqual((refused.status, refused.code), (409, "APPROVAL_PLAN_CHANGED"), refused.body)
            self.assertEqual(refused.json["error"]["message"], STALE_MESSAGE)
            self.assert_nothing_written()
            # Depois da recarga a tela devolve a impressão nova e a aprovação passa.
            reloaded = wait_until(
                lambda: (lambda value: value if value != shown else None)(self.shown(client)),
                timeout_s=10, message="a impressão não mudou",
            )
            self.assertEqual(reloaded["plan_sha256"], shown["plan_sha256"])
            self.assertEqual(self.post(harness, client, reloaded).status, 200)

    def test_an_invalid_plan_or_a_missing_source_at_the_click_is_refused_with_a_public_code(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            shown = self.shown(client)
            (self.workdir / "plan.json").write_text("{ nada", encoding="utf-8")
            invalid = self.post(harness, client, shown)
            self.assertEqual((invalid.status, invalid.code), (409, "PLAN_INVALID"), invalid.body)
            self.write_plan(self.workdir, simple_plan())
            (self.workdir / "sources" / "main.mp4").unlink()
            missing = self.post(harness, client, shown)
            self.assertEqual(missing.status, 409, missing.body)
            self.assertIn(missing.code, {"PLAN_INVALID", "SOURCE_INVALID"})
            for response in (invalid, missing):
                for secret in (str(self.workdir), "main.mp4", "Traceback"):
                    self.assertNotIn(secret, response.body.decode("utf-8"))
            self.assert_nothing_written()

    def test_a_post_without_session_origin_or_with_a_body_outside_the_allowlist_is_refused(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            good = self.shown(client)
            digest_a = "a" * 64
            origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
            body = json.dumps(good).encode()
            # Sessão e origem: o cookie é conferido antes de tudo; a origem própria é obrigatória no POST.
            no_cookie = client.request("POST", "/api/approve", body=body, headers=origin, cookie=False)
            self.assertEqual((no_cookie.status, no_cookie.code), (401, "UI_TOKEN_INVALID"))
            wrong_cookie = client.request(
                "POST", "/api/approve", body=body, headers={**origin, "Cookie": f"{harness.server.cookie}={'0' * 43}"}, cookie=False
            )
            self.assertEqual((wrong_cookie.status, wrong_cookie.code), (401, "UI_TOKEN_INVALID"))
            no_origin = client.request("POST", "/api/approve", body=body)
            self.assertEqual((no_origin.status, no_origin.code), (403, "UI_ORIGIN_INVALID"))
            for foreign in ("http://evil.test", "null", f"http://127.0.0.1:{harness.port + 1}", f"https://127.0.0.1:{harness.port}"):
                with self.subTest(origin=foreign):
                    response = self.post(harness, client, good, headers={"Origin": foreign})
                    self.assertEqual((response.status, response.code), (403, "UI_ORIGIN_INVALID"))
            wrong_host = client.request("POST", "/api/approve", body=body, headers={**origin, "Host": "evil.test"})
            self.assertEqual((wrong_host.status, wrong_host.code), (403, "UI_HOST_INVALID"))
            # Corpo fora da allowlist: campo a mais ou a menos, formato, tipo, JSON, tamanho e ausência de corpo.
            for name, payload in {
                "campo a mais": {**good, "extra": digest_a},
                "caminho no lugar": {**good, "path": "approval.json"},
                "sem a impressão": {"plan_sha256": good["plan_sha256"]},
                "sem o hash": {"sources_fingerprint": good["sources_fingerprint"]},
                "hash curto": {**good, "plan_sha256": "a" * 63},
                "hash com maiúscula": {**good, "plan_sha256": "A" * 64},
                "hash não hexadecimal": {**good, "sources_fingerprint": "z" * 64},
                "valor numérico": {**good, "plan_sha256": 7},
                "valor nulo": {**good, "sources_fingerprint": None},
                "lista": [good],
                "JSON inválido": b"{nao e json",
                "chave duplicada": b'{"plan_sha256":"%s","plan_sha256":"%s","sources_fingerprint":"%s"}' % ((digest_a.encode(),) * 3),
                "acima de 1 KiB": {**good, "folga": "x" * 1100},
                "vazio": b"",
            }.items():
                with self.subTest(name):
                    response = self.post(harness, client, payload)
                    self.assertEqual((response.status, response.code), (400, "ARGUMENT_INVALID"), response.body)
            query = client.request("POST", "/api/approve?x=1", body=body, headers=origin)
            self.assertEqual((query.status, query.code), (400, "ARGUMENT_INVALID"))
            no_length = raw_request(
                harness.port,
                (
                    f"POST /api/approve HTTP/1.0\r\nHost: 127.0.0.1:{harness.port}\r\nCookie: {client.cookie}\r\n"
                    f"Origin: http://127.0.0.1:{harness.port}\r\n\r\n"
                ).encode(),
            )
            self.assertIn(b" 400 ", no_length.split(b"\r\n", 1)[0] + b" ")
            chunked = raw_request(
                harness.port,
                (
                    f"POST /api/approve HTTP/1.0\r\nHost: 127.0.0.1:{harness.port}\r\nCookie: {client.cookie}\r\n"
                    f"Origin: http://127.0.0.1:{harness.port}\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
                ).encode(),
            )
            self.assertIn(b" 400 ", chunked.split(b"\r\n", 1)[0] + b" ")
            # Só POST: as outras formas da rota são recusadas, e nada disso gravou a aprovação.
            refused_get = client.request("GET", "/api/approve", headers=origin)
            self.assertEqual((refused_get.status, refused_get.code), (405, "ARGUMENT_INVALID"))
            self.assertEqual(refused_get.headers["allow"], "POST")
            for method in ("PUT", "DELETE"):
                response = client.request(method, "/api/approve", headers=origin)
                self.assertEqual((response.status, response.code), (405, "ARGUMENT_INVALID"), method)
            self.assert_nothing_written()
            # A sessão e o servidor seguem de pé, e o clique legítimo ainda passa.
            self.assertEqual(self.post(harness, client, good).status, 200)

    # --- Situação da aprovação no estado ---

    def test_the_state_reports_none_current_and_stale_and_hashes_only_when_the_version_changes(self) -> None:
        with patch.object(ui_approval, "verify_approval", wraps=ui_approval.verify_approval) as verify, \
                serving(self.workdir) as harness:
            client = harness.client()
            self.assertEqual(self.approval(client), {"state": "none", "approved_at": None})
            # Aprovação de fora da interface (como `editor approve` pela CLI): confere as fontes uma vez.
            published = approve_workdir(self.workdir)
            current = self.await_approval(client, "current")
            self.assertEqual(current["approved_at"], published["approved_at"])
            for _ in range(5):
                self.assertEqual(self.approval(client), current)
            self.assertEqual(verify.call_count, 1)
            # Plano editado depois de aprovado: desatualizada, sem tocar nas fontes (o hash do plano já difere).
            self.edit_plan()
            stale = self.await_approval(client, "stale")
            self.assertEqual(stale["approved_at"], None)
            self.assertEqual(verify.call_count, 1)
            # Plano de volta ao aprovado: em dia de novo (a conferência das fontes é refeita para esta versão).
            self.write_plan(self.workdir, simple_plan())
            self.assertEqual(self.await_approval(client, "current")["approved_at"], published["approved_at"])
            self.assertEqual(verify.call_count, 2)
            # Plano inválido em disco: nenhuma aprovação vale para ele, e ao corrigi-lo o registro volta a valer.
            (self.workdir / "plan.json").write_text("{ nada", encoding="utf-8")
            wait_until(lambda: self.state(client)["state"] == "outdated", timeout_s=10, message="o plano não ficou inválido")
            self.assertEqual(self.approval(client), {"state": "stale", "approved_at": None})
            self.write_plan(self.workdir, simple_plan())
            self.assertEqual(self.await_approval(client, "current")["approved_at"], published["approved_at"])

    def test_a_source_with_other_content_makes_the_approval_stale(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            published = approve_workdir(self.workdir)
            self.assertEqual(self.await_approval(client, "current")["approved_at"], published["approved_at"])
            before = self.state(client)["plan"]["sources_fingerprint"]
            create_gop_source(self.workdir / "replacement.mp4", gop=25)
            source = self.workdir / "sources" / "main.mp4"
            wait_until(lambda: PlanStateTests.try_replace(self.workdir / "replacement.mp4", source), message="não foi possível trocar a fonte")
            wait_until(lambda: self.state(client)["plan"]["sources_fingerprint"] != before, timeout_s=10, message="a impressão não mudou")
            # O plano é o mesmo e a fonte é outra: só o SHA-256 do conteúdo percebe.
            self.assertEqual(self.await_approval(client, "stale")["approved_at"], None)

    def test_a_cube_with_other_content_makes_the_approval_stale_until_reapproved_by_the_button(self) -> None:
        """Trocar o `.cube` vinculado tira o "em dia" do selo; aprovar de novo a versão exibida o devolve."""

        document = simple_plan()
        document["sources"][0]["input_lut"] = "luts/conv.cube"
        self.write_plan(self.workdir, document)
        cube = self.workdir / "luts" / "conv.cube"
        cube.parent.mkdir()
        cube.write_text("LUT_3D_SIZE 2\n" + "0.5 0.5 0.5\n" * 8, encoding="ascii")
        with serving(self.workdir) as harness:
            client = harness.client()
            published = approve_workdir(self.workdir)
            self.assertEqual(self.await_approval(client, "current")["approved_at"], published["approved_at"])
            before = self.state(client)["plan"]["sources_fingerprint"]
            cube.write_text("LUT_3D_SIZE 2\n" + "0.25 0.25 0.25\n" * 8, encoding="ascii")
            wait_until(lambda: self.state(client)["plan"]["sources_fingerprint"] != before, timeout_s=10, message="a impressão não mudou")
            self.assertEqual(self.await_approval(client, "stale")["approved_at"], None)
            # O botão aprova a versão que a página já mostra (a nova impressão), e o registro vale de novo.
            response = self.post(harness, client, self.shown(client))
            self.assertEqual(response.status, 200, response.body)
            self.await_approval(client, "current")

    def test_an_obsolete_or_corrupted_record_is_stale(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            version_one = {
                "schema_version": 1, "approved_at": "2026-10-01T10:00:00Z", "plan_sha256": "a" * 64,
                "preview_sha256": "b" * 64, "sources": [],
            }
            nested = "[" * 30000 + "]" * 30000  # estoura a recursão do decodificador de JSON
            for name, content in (
                ("v1", json.dumps(version_one)), ("JSON inválido", "{ nada"), ("lista", "[1, 2, 3, 4, 5, 6, 7, 8]"),
                ("aninhado", nested),
            ):
                with self.subTest(name):
                    self.approval_path.write_text(content, encoding="utf-8")
                    self.assertEqual(self.approval(client), {"state": "stale", "approved_at": None})
            self.approval_path.unlink()
            self.assertEqual(self.approval(client), {"state": "none", "approved_at": None})

    def test_the_state_stays_responsive_while_the_sources_are_being_checked(self) -> None:
        entered, release = threading.Event(), threading.Event()
        real = ui_approval.verify_approval

        def slow(*arguments: Any, **options: Any) -> dict[str, Any]:
            """A conferência real, retida até o teste liberar."""

            entered.set()
            release.wait(timeout=20)
            return real(*arguments, **options)

        with patch.object(ui_approval, "verify_approval", slow), serving(self.workdir) as harness:
            client = harness.client()
            published = approve_workdir(self.workdir)
            started = time.monotonic()
            self.assertEqual(self.approval(client), {"state": "checking", "approved_at": None})
            self.assertTrue(entered.wait(timeout=10))
            # Com a conferência em andamento o estado continua respondendo e só uma conferência roda.
            for _ in range(3):
                self.assertEqual(self.approval(client)["state"], "checking")
            self.assertLess(time.monotonic() - started, 10)
            release.set()
            self.assertEqual(self.await_approval(client, "current")["approved_at"], published["approved_at"])

    def test_changed_keys_queue_only_the_latest_check_without_parallel_hashes(self) -> None:
        """Retém o primeiro hash e troca a chave duas vezes: a leitura antiga acaba antes da nova começar."""

        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        active = 0
        maximum = 0
        seen = []

        def slow(root: Path, validation: dict[str, Any]) -> dict[str, str]:
            """Marca leituras simultâneas e retém a primeira até a fila ser substituída."""
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            seen.append(validation["version"])
            if len(seen) == 1:
                entered.set()
                release.wait(10)
            active -= 1
            if validation["version"] == 3:
                finished.set()
            return {"approved_at": "2026-10-10T00:00:00Z"}

        tracker = ui_approval.ApprovalTracker(self.workdir)
        with patch.object(ui_approval, "verify_approval", slow):
            try:
                tracker._start_check((None, "1", "1"), SimpleNamespace(validation={"version": 1}))
                self.assertTrue(entered.wait(10))
                tracker._start_check((None, "2", "2"), SimpleNamespace(validation={"version": 2}))
                tracker._start_check((None, "3", "3"), SimpleNamespace(validation={"version": 3}))
                self.assertEqual(seen, [1])
            finally:
                release.set()
            self.assertTrue(finished.wait(10))
            wait_until(lambda: not tracker._running)
        self.assertEqual((maximum, seen), (1, [1, 3]))

    def test_the_page_declares_the_accessible_approval_dialog_and_its_module(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            page = client.get("/").body.decode("utf-8")
            self.assertRegex(
                page,
                r'<dialog id="approve-dialog"[^>]*role="dialog"[^>]*aria-modal="true"[^>]*aria-labelledby="approve-title"',
            )
            for marker in ('id="btn-approve"', 'id="approve-title"', 'id="approve-cancel"', 'id="approve-confirm"', 'id="approval-seal"'):
                self.assertIn(marker, page)
            module = client.get("/static/approval.js")
            self.assertEqual((module.status, module.headers["content-type"].split(";")[0]), (200, "text/javascript"))
            self.assertIn('import "./approval.js"', client.get("/static/app.js").body.decode("utf-8"))


# --- Vigia do plano com o cache da revisão inconsistente (F1 do checkpoint do passo 3, phase 9) ----------------


class PlanPublicationWithInconsistentCacheTests(UiTestCase):
    """A entrada duvidosa do cache nunca impede a vigia de publicar a versão do plano.

    A cessão do cache (`protect_validated_sources`) roda antes da publicação do snapshot. Uma entrada do manifesto
    cuja identidade divergiu ou que deixou de ser arquivo regular levantava `PLAYBACK_FAILED`, que a vigia tomava
    por plano inválido: a tela ficava na versão anterior com um erro que não cita o cache. Agora a entrada vai para
    quarentena (sai do manifesto, o arquivo fica no disco) e o plano é publicado.
    """

    NAME = "a" * 32 + ".mp4"

    def plant(self, workdir: Path, kind: str) -> Path:
        """Cria `.tmp/.review-cache` com uma entrada inconsistente do tipo pedido e devolve o diretório."""
        directory = workdir / ".tmp" / ui_review.CACHE_DIRECTORY
        directory.mkdir()
        (directory / ".owner").write_bytes(ui_review._MARKER)
        manifest = json.dumps({self.NAME: {"device": 1, "inode": 2, "sha256": None}})
        if kind == "divergent":
            (directory / self.NAME).write_bytes(b"arquivo do operador")
        elif kind == "not_regular":
            (directory / self.NAME).mkdir()
        elif kind == "invalid_manifest":
            manifest = "{"
        (directory / ".manifest.json").write_text(manifest, encoding="utf-8")
        return directory

    def test_a_plan_is_published_and_edits_keep_appearing_with_a_doubtful_cache_entry(self) -> None:
        for kind in ("divergent", "not_regular", "invalid_manifest"):
            with self.subTest(kind=kind), ui_workdir() as workdir:
                self.install(workdir, simple_plan())
                directory = self.plant(workdir, kind)
                with serving(workdir) as harness:
                    client = harness.client()
                    first = client.get("/api/state").json["data"]
                    self.assertEqual((first["state"], first["error"]), ("ready", None))
                    document = simple_plan()
                    document["segments"] = document["segments"][:1]
                    self.write_plan(workdir, document)
                    edited = wait_until(
                        lambda: (lambda data: data if data["plan"]["plan_sha256"] != first["plan"]["plan_sha256"] else None)(
                            client.get("/api/state").json["data"]),
                        message="a edição do plano não foi publicada")
                    self.assertEqual((edited["state"], edited["error"]), ("ready", None))
                if kind == "divergent":
                    self.assertEqual((directory / self.NAME).read_bytes(), b"arquivo do operador")
                    self.assertEqual(json.loads((directory / ".manifest.json").read_text(encoding="utf-8")), {})
                elif kind == "not_regular":
                    self.assertTrue((directory / self.NAME).is_dir())
                    self.assertEqual(json.loads((directory / ".manifest.json").read_text(encoding="utf-8")), {})
                else:
                    self.assertEqual((directory / ".manifest.json").read_text(encoding="utf-8"), "{")

    @unittest.skipUnless(WINDOWS, "junction é um recurso do Windows")
    def test_a_plan_is_published_when_the_cache_directory_is_a_junction_and_nothing_behind_it_is_touched(self) -> None:
        with ui_workdir() as workdir, ui_workdir() as elsewhere:
            self.install(workdir, simple_plan())
            preserved = elsewhere / ".tmp" / "preservar.txt"
            preserved.write_bytes(b"preservar")
            junction = workdir / ".tmp" / ui_review.CACHE_DIRECTORY
            make_directory_link(junction, elsewhere / ".tmp")
            try:
                with serving(workdir) as harness:
                    data = harness.client().get("/api/state").json["data"]
                    self.assertEqual((data["state"], data["error"]), ("ready", None))
                self.assertEqual(preserved.read_bytes(), b"preservar")
            finally:
                remove_directory_link(junction)


class ReviewStatusApiTests(UiTestCase):
    """A18 e A2 (phase 9, passo 5): `GET /api/review/status` passa por todas as checagens e nunca cria derivado.

    A rota entrega as regiões já prontas e é por onde o navegador informa o cursor; recusa sessão, `Host`, `Origin`,
    método, parâmetros e vínculo inválidos como as demais, sem servir nada nem preparar nada.
    """

    @contextmanager
    def opened(self):
        """Trabalho com o plano curto (175 quadros: duas janelas), servidor sem pré-carga e um vínculo aberto em 1/4."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                body = json.dumps({"plan_sha256": plan["plan_sha256"], "sources_fingerprint": plan["sources_fingerprint"],
                                   "res": "1/4", "t": "0"}).encode()
                token = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                yield root, harness, client, token, origin

    def test_the_route_is_a_get_with_exactly_the_lease_and_the_frame(self) -> None:
        route = next(item for item in ui_server.ROUTES if item.path == "/api/review/status")
        self.assertEqual((route.methods, route.query, route.body_fields), (("GET",), ("lease", "frame"), None))

    def test_status_reports_the_ready_regions_merging_neighbours_and_carries_the_security_headers(self) -> None:
        with self.opened() as (root, harness, client, token, origin):
            first = client.get(f"/api/review/status?lease={token}&frame=0")
            self.assertEqual(first.status, 200, first.body)
            data = first.json["data"]
            # Phase 15 (D14, assertiva alterada de propósito): a resposta ganhou `measuring`, que diz se o servidor ainda mede o
            # ganho de normalização do áudio (a revisão serve o áudio mudo até acabar). A rota, o método e a query seguem
            # exatamente os mesmos (teste acima) e `simple_plan` não normaliza, então aqui ele é falso.
            # 2.22.0 (S4): `measuring_progress` entra ao lado de `measuring`. 2.23.0 (UI-04): `gain_provisional` e
            # `audio_gain_db`, falso e nulo num plano que não normaliza.
            self.assertEqual(set(data), {"resolution", "total", "ready", "ranges", "preparing", "measuring", "measuring_progress",
                                         "gain_provisional", "audio_gain_db"})
            self.assertEqual((data["resolution"], data["total"], data["ready"], data["ranges"], data["preparing"],
                              data["measuring"], data["gain_provisional"], data["audio_gain_db"]),
                             ("1/4", 2, 0, [], False, False, False, None))
            self.assertEqual(first.json["command"], "ui review status")
            self.assertEqual(client.get(f"/api/review/video?lease={token}&frame=0").status, 200)
            self.assertEqual(client.get(f"/api/review/status?lease={token}&frame=10").json["data"]["ranges"], [[0, 125]])
            self.assertEqual(client.get(f"/api/review/video?lease={token}&frame=130").status, 200)
            merged = client.get(f"/api/review/status?lease={token}&frame=174").json["data"]
            self.assertEqual((merged["ready"], merged["ranges"]), (2, [[0, 175]]), "janelas vizinhas viram um intervalo só")
            self.assertEqual(first.headers["content-security-policy"], CONTENT_SECURITY_POLICY)
            self.assertEqual(first.headers["x-content-type-options"], "nosniff")
            self.assertEqual(first.headers["referrer-policy"], "no-referrer")
            text = first.body.decode()
            self.assertNotIn(str(root), text)
            self.assertNotIn(harness.token, text)

    def test_status_moves_the_cursor_of_the_page_that_asked(self) -> None:
        with self.opened() as (root, harness, client, token, origin):
            lease = harness.server.review._leases[token]
            self.assertEqual(lease.cursor, 0)
            self.assertEqual(client.get(f"/api/review/status?lease={token}&frame=150").status, 200)
            self.assertEqual(lease.cursor, 150)

    def test_invalid_requests_are_refused_without_serving_or_creating_derivatives(self) -> None:
        real = ui_playback.spawn_ffmpeg
        spawned: list[Any] = []

        def spawn(arguments: Any, **keywords: Any) -> Any:
            spawned.append(arguments)
            return real(arguments, **keywords)

        with patch.object(ui_playback, "spawn_ffmpeg", spawn), self.opened() as (root, harness, client, token, origin):
            url = f"/api/review/status?lease={token}&frame=0"
            stranger = harness.client()
            cases = [
                ("sem cookie", dict(path=url, cookie=False), 401, "UI_TOKEN_INVALID"),
                ("Host de outro endereço", dict(path=url, headers={"Host": "evil.test"}), 403, "UI_HOST_INVALID"),
                ("Origin de outro site", dict(path=url, headers={"Origin": "http://evil.test"}), 403, "UI_ORIGIN_INVALID"),
                ("método POST", dict(path=url, method="POST", headers=origin, body=b"{}"), 405, "ARGUMENT_INVALID"),
                ("corpo no GET", dict(path=url, body=b"x"), 400, "ARGUMENT_INVALID"),
                ("sem o quadro", dict(path=f"/api/review/status?lease={token}"), 400, "ARGUMENT_INVALID"),
                ("sem o vínculo", dict(path="/api/review/status?frame=0"), 400, "ARGUMENT_INVALID"),
                ("parâmetro extra", dict(path=url + "&path=../../full.mp4"), 400, "ARGUMENT_INVALID"),
                ("quadro repetido", dict(path=url + "&frame=1"), 400, "ARGUMENT_INVALID"),
                ("vínculo com caminho", dict(path="/api/review/status?lease=../../plan.json&frame=0"), 400, "ARGUMENT_INVALID"),
                ("vínculo longo demais", dict(path=f"/api/review/status?lease={'a' * 129}&frame=0"), 400, "ARGUMENT_INVALID"),
                ("quadro vazio", dict(path=f"/api/review/status?lease={token}&frame="), 400, "ARGUMENT_INVALID"),
                ("quadro negativo", dict(path=f"/api/review/status?lease={token}&frame=-1"), 400, "ARGUMENT_INVALID"),
                ("quadro decimal", dict(path=f"/api/review/status?lease={token}&frame=1.5"), 400, "ARGUMENT_INVALID"),
                ("quadro com letras", dict(path=f"/api/review/status?lease={token}&frame=abc"), 400, "ARGUMENT_INVALID"),
                ("quadro de 17 dígitos", dict(path=f"/api/review/status?lease={token}&frame={'1' * 17}"), 400, "ARGUMENT_INVALID"),
                ("quadro depois do fim", dict(path=f"/api/review/status?lease={token}&frame=175"), 400, "ARGUMENT_INVALID"),
                ("consulta acima de 2 KiB", dict(path=url + "&x=" + "a" * 2100), 400, "ARGUMENT_INVALID"),
                ("vínculo que não existe", dict(path=f"/api/review/status?lease={'a' * 43}&frame=0"), 401, "UI_TOKEN_INVALID"),
            ]
            for label, options, status, code in cases:
                with self.subTest(label):
                    response = client.request(options.get("method", "GET"), options["path"], headers=options.get("headers"),
                                              body=options.get("body"), cookie=options.get("cookie", True))
                    self.assertEqual(response.status, status, response.body)
                    self.assertEqual(response.code, code)
                    self.assertEqual(response.headers["content-security-policy"], CONTENT_SECURITY_POLICY)
                    self.assertNotIn(str(root), response.body.decode())
                    self.assertNotIn(token, response.body.decode())
            with self.subTest("vínculo de outra sessão"):
                response = stranger.get(url)
                self.assertEqual(response.status, 401, response.body)
                self.assertEqual(response.code, "UI_TOKEN_INVALID")
            self.assertFalse((root / ".tmp" / ui_review.CACHE_DIRECTORY).exists(), "nenhum derivado pode ser criado")
            self.assertEqual(spawned, [], "nenhum FFmpeg pode ser iniciado por uma consulta recusada")
            self.assertEqual(harness.server.review._leases[token].cursor, 0, "consulta recusada não move o cursor")
            self.assertEqual(client.get(url).status, 200, "o vínculo continua válido depois das recusas")

    def test_a_lease_of_an_old_version_is_refused_with_plan_invalid(self) -> None:
        with self.opened() as (root, harness, client, token, origin):
            old = client.get("/api/state").json["data"]["plan"]["plan_sha256"]
            self.write_plan(root, base_plan([segment(1, 5)]))
            wait_until(lambda: client.get("/api/state").json["data"]["plan"]["plan_sha256"] != old,
                       message="o plano novo não foi publicado")
            response = client.get(f"/api/review/status?lease={token}&frame=0")
            self.assertEqual(response.status, 409, response.body)
            self.assertEqual(response.code, "PLAN_INVALID")


class PreloadSwitchTests(UiTestCase):
    """A pré-carga do episódio vem ligada no servidor; só `EDITOR_UI_PRELOAD=0` (interna) ou o parâmetro a desligam."""

    def test_the_server_preloads_by_default_and_the_environment_can_turn_it_off(self) -> None:
        with ui_workdir() as root:
            for value, expected in ((None, True), ("1", True), ("", True), ("0", False)):
                with self.subTest(value=value):
                    environment = {key: item for key, item in os.environ.items() if key != PRELOAD_ENV}
                    if value is not None:
                        environment[PRELOAD_ENV] = value
                    with patch.dict(os.environ, environment, clear=True):
                        server = ui_server.UiServer(root)
                    try:
                        self.assertIs(server.review._preload, expected)
                    finally:
                        server.server_close()

    def test_an_explicit_parameter_wins_over_the_environment(self) -> None:
        with ui_workdir() as root:
            with patch.dict(os.environ, {PRELOAD_ENV: "0"}):
                server = ui_server.UiServer(root, preload=True)
            try:
                self.assertIs(server.review._preload, True)
            finally:
                server.server_close()


if __name__ == "__main__":
    unittest.main()
