"""Testes da infraestrutura compartilhada de `tests/support.py`: `remove_tree` e as exigências de ambiente.

Prova que a pasta `tmp-*` de um teste não fica para trás: remoção direta, repetição enquanto um processo
externo (simulado com um handle de diretório do Windows) a mantém aberta, e aviso visível, sem exceção,
quando ela nunca sai. Prova também (A21) que `require_tools`, `require_fixtures` e `require_dependency` falham
nomeando o que falta, em vez de pular o teste.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr
import ctypes
import io
import os
from pathlib import Path
import shutil
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.support import (
    REMOVE_TREE_ATTEMPTS,
    remove_tree,
    require_dependency,
    require_fixtures,
    require_tools,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def directory_held_open(path: Path, release_after_s: float) -> Iterator[None]:
    """Mantém a pasta aberta por um processo externo simulado (Windows) e a solta depois de `release_after_s`.

    O handle é aberto sem `FILE_SHARE_DELETE`, como faz um indexador, antivírus ou observador de arquivos:
    o conteúdo da pasta ainda pode ser apagado, mas o `rmdir` dela falha com violação de compartilhamento
    até o handle ser fechado. É exatamente o sintoma das pastas `tmp-*` vazias que sobravam na raiz.
    """

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    file_list_directory, share_read_write, open_existing, backup_semantics = 0x1, 0x3, 3, 0x02000000
    handle = kernel32.CreateFileW(
        str(path), file_list_directory, share_read_write, None, open_existing, backup_semantics, None
    )
    if handle in (None, ctypes.c_void_p(-1).value):
        raise OSError(ctypes.get_last_error(), "não foi possível abrir a pasta para a simulação")

    released = threading.Event()

    def release() -> None:
        """Fecha o handle uma única vez, seja pelo temporizador ou ao sair do contexto."""

        if not released.is_set():
            released.set()
            kernel32.CloseHandle(handle)

    timer = threading.Timer(release_after_s, release)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        release()


class RemoveTreeTests(unittest.TestCase):
    """`remove_tree` não deixa a pasta de teste para trás e não esconde nem promove a falha quando ela persiste."""

    def new_tree(self) -> Path:
        """Cria `tmp-remove-tree-*` com um arquivo aninhado e garante a remoção ao fim do teste."""

        path = PROJECT_ROOT / f"tmp-remove-tree-{uuid4().hex}"
        (path / "sub").mkdir(parents=True)
        (path / "sub" / "preview.mp4").write_bytes(b"x" * 1024)
        # Rede de segurança: se uma asserção falhar antes da remoção, a pasta não fica no repositório.
        self.addCleanup(remove_tree, path)
        return path

    def test_removes_the_folder_on_the_first_attempt_without_waiting(self) -> None:
        """Caminho normal: uma tentativa basta e nenhuma espera é gasta."""

        path = self.new_tree()

        with patch.object(time, "sleep") as sleep:
            remove_tree(path)

        self.assertFalse(path.exists())
        sleep.assert_not_called()

    def test_removing_a_folder_that_is_already_gone_is_not_an_error(self) -> None:
        """A limpeza é idempotente: uma segunda chamada sobre a pasta já removida não falha."""

        path = self.new_tree()
        remove_tree(path)

        remove_tree(path)

        self.assertFalse(path.exists())

    @unittest.skipUnless(os.name == "nt", "a violação de compartilhamento da pasta é comportamento do Windows")
    def test_waits_for_an_external_process_to_release_the_folder(self) -> None:
        """Reproduz o defeito (pasta vazia sobrando com `ignore_errors=True`) e prova que `remove_tree` o resolve."""

        path = self.new_tree()

        with directory_held_open(path, release_after_s=1.0):
            shutil.rmtree(path, ignore_errors=True)
            # O padrão antigo: o conteúdo some, a pasta fica, e nenhum erro é reportado.
            self.assertTrue(path.is_dir(), "a simulação deveria impedir o rmdir da pasta")
            self.assertEqual(list(path.iterdir()), [])

            remove_tree(path)

        self.assertFalse(path.exists())

    def test_warns_instead_of_failing_when_the_folder_never_goes_away(self) -> None:
        """Pasta que resiste a todas as tentativas vira aviso visível com o nome dela, nunca exceção nem silêncio."""

        path = self.new_tree()
        stderr = io.StringIO()

        # `rmtree` que não remove nada simula a pasta que resiste a todas as tentativas.
        with patch.object(shutil, "rmtree"), patch.object(time, "sleep") as sleep, redirect_stderr(stderr):
            with self.assertWarns(ResourceWarning) as warned:
                remove_tree(path)  # não levanta: o desfecho é só o aviso

        self.assertIn(path.name, str(warned.warning))
        self.assertNotIn(str(PROJECT_ROOT), str(warned.warning))
        # A linha em stderr sobrevive a um filtro de avisos e também cita a pasta pelo nome.
        self.assertIn(path.name, stderr.getvalue())
        self.assertEqual(sleep.call_count, REMOVE_TREE_ATTEMPTS)
        self.assertTrue(path.exists())


class RequireDependencyTests(unittest.TestCase):
    """A21: dependência ou fixture ausente falha o teste nomeando o que falta, sem pular."""

    def test_missing_tools_fail_naming_each_missing_executable(self) -> None:
        """Só os ausentes entram na mensagem, e o tipo é falha de teste (`AssertionError`), nunca `SkipTest`."""

        def resolve(name: str) -> Path | None:
            return None if name in {"ffmpeg", "ffprobe"} else Path(name)

        with patch("editor.dependencies.resolve_executable", side_effect=resolve):
            with self.assertRaises(AssertionError) as raised:
                require_tools("ffmpeg", "ffprobe", "node")

        self.assertNotIsInstance(raised.exception, unittest.SkipTest)
        self.assertIn("dependência ausente: ffmpeg, ffprobe", str(raised.exception))
        self.assertNotIn("node", str(raised.exception))

    def test_present_tools_pass_silently(self) -> None:
        """Todas resolvidas: nenhuma falha, nenhuma saída."""

        with patch("editor.dependencies.resolve_executable", return_value=Path("ffmpeg.exe")):
            require_tools("ffmpeg", "ffprobe")

    def test_missing_fixture_fails_naming_the_path(self) -> None:
        """Arquivo ou pasta ausente falha com o caminho; o que existe passa."""

        absent = PROJECT_ROOT / "tests" / "fixtures" / "nao-existe-a21.mp4"

        with self.assertRaises(AssertionError) as raised:
            require_fixtures(Path(__file__), absent)

        self.assertIn("fixture ausente", str(raised.exception))
        self.assertIn(absent.name, str(raised.exception))
        self.assertNotIn(Path(__file__).name, str(raised.exception))
        require_fixtures(Path(__file__), Path(__file__).parent)

    def test_dependency_probed_by_the_caller_fails_when_empty_and_passes_when_found(self) -> None:
        """`None` e vazio são ausência e citam o nome; um achado qualquer passa."""

        for found in (None, "", False):
            with self.subTest(found=found), self.assertRaises(AssertionError) as raised:
                require_dependency(found, "pwsh")
            self.assertIn("dependência ausente: pwsh", str(raised.exception))
        require_dependency("C:/pwsh.exe", "pwsh")


if __name__ == "__main__":
    unittest.main()
