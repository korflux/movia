"""Testes da trava entre processos do manifesto do cache da revisão (phase 15, correção R2 da review).

Responsabilidade: provar que o servidor da interface e a CLI (`render full`/`render preview`), processos separados, não perdem
entradas do manifesto de `.tmp/.review-cache` nem recebem `PermissionError` ao gravá-lo ao mesmo tempo; que a espera vencida
nada grava; que a troca atômica do manifesto repete com limite; e que um `.gain` órfão (sem entrada no manifesto) é refeito.
Os dois processos são reais (`sys.executable`), sem mock da trava. O mutex nomeado só existe no Windows (suporte declarado).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import editor
from editor.contracts import CliError
from editor.render import loudness
from editor.ui import instance, review
from tests.support import remove_tree

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = Path(editor.__file__).resolve().parent.parent

WRITER = textwrap.dedent(
    """
    import hashlib, json, sys
    from pathlib import Path
    sys.path.insert(0, {source!r})
    from editor.render import loudness
    from editor.ui import review

    root, prefix, count = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
    payload = loudness.encode_gain(loudness.LoudnessGain(1.5, -14.0, -3.0, -14.0, True, 2))
    errors = {{}}
    for index in range(count):
        key = hashlib.sha256(f"{{prefix}}-{{index}}".encode()).hexdigest()
        try:
            review.gain_cache_store(root, key, payload)
        except Exception as error:
            errors[type(error).__name__] = errors.get(type(error).__name__, 0) + 1
    print(json.dumps(errors))
    """
).format(source=str(SOURCE_ROOT))

LOOP_WRITER = textwrap.dedent(
    """
    import hashlib, sys, time
    from pathlib import Path
    sys.path.insert(0, {source!r})
    from editor.render import loudness
    from editor.ui import review

    root, seconds = Path(sys.argv[1]), float(sys.argv[2])
    payload = loudness.encode_gain(loudness.LoudnessGain(1.5, -14.0, -3.0, -14.0, True, 2))
    print("ready", flush=True)
    deadline, index = time.monotonic() + seconds, 0
    while time.monotonic() < deadline:
        index += 1
        try:
            review.gain_cache_store(root, hashlib.sha256(f"loop-{{index}}".encode()).hexdigest(), payload)
        except Exception:
            pass
    """
).format(source=str(SOURCE_ROOT))

HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    sys.path.insert(0, {source!r})
    from editor.ui import review

    with review._manifest_lock(Path(sys.argv[1])):
        print("held", flush=True)
        time.sleep(float(sys.argv[2]))
    """
).format(source=str(SOURCE_ROOT))


def key_of(prefix: str, index: int) -> str:
    """Chave de áudio (64 hexadecimais) determinística por escritor e posição."""
    return hashlib.sha256(f"{prefix}-{index}".encode()).hexdigest()


def gain_payload() -> bytes:
    """Registro de ganho válido, igual ao que a CLI e o servidor gravam."""
    return loudness.encode_gain(loudness.LoudnessGain(1.5, -14.0, -3.0, -14.0, True, 2))


class ManifestLockTests(unittest.TestCase):
    """Cada teste usa um trabalho próprio dentro do projeto (removido ao fim)."""

    def setUp(self) -> None:
        self.root = PROJECT_ROOT / f"tmp-manifest-lock-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(remove_tree, self.root)
        review._cache_directory(self.root)

    def test_a_two_real_processes_writing_the_manifest_at_once_lose_no_entry_and_get_no_permission_error(self) -> None:
        """R2: a CLI e o servidor gravam o mesmo manifesto; nenhuma entrada se perde e nenhuma gravação falha."""
        count = 60
        processes = [
            subprocess.Popen([sys.executable, "-B", "-c", WRITER, str(self.root), prefix, str(count)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for prefix in ("cli", "srv")
        ]
        outputs = [process.communicate(timeout=240) for process in processes]
        for process, (stdout, stderr) in zip(processes, outputs):
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout.strip().splitlines()[-1]), {}, stderr)
        cache = review._cache_directory(self.root)
        entries = review._owned_manifest(cache)
        for prefix in ("cli", "srv"):
            for index in range(count):
                key = key_of(prefix, index)
                self.assertIn(review._gain_name(key), entries, (prefix, index))
                self.assertIsNotNone(review.gain_cache_load(self.root, key), (prefix, index))
        self.assertEqual(sum(1 for name in entries if name.endswith(".gain")), 2 * count)
        self.assertEqual(sorted(item.name for item in cache.glob("*.part")), [])

    def test_a_held_lock_past_the_deadline_writes_nothing_and_fails_with_the_safe_error(self) -> None:
        """R2: outro processo segura a trava; vencida a espera a gravação levanta `PLAYBACK_FAILED` e nada é gravado."""
        key = key_of("late", 0)
        before = (review._cache_directory(self.root) / ".manifest.json").exists()
        holder = subprocess.Popen([sys.executable, "-B", "-c", HOLDER, str(self.root), "6"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            with patch.object(review, "MANIFEST_LOCK_WAIT_S", 0.3):
                started = time.monotonic()
                with self.assertRaises(CliError) as caught:
                    review.gain_cache_store(self.root, key, gain_payload())
                self.assertLess(time.monotonic() - started, 5.0)
            self.assertEqual(caught.exception.code, "PLAYBACK_FAILED")
        finally:
            holder.communicate(timeout=60)
        cache = review._cache_directory(self.root)
        self.assertEqual((cache / ".manifest.json").exists(), before)
        self.assertEqual(sorted(item.name for item in cache.iterdir() if item.name != ".owner"), [])
        self.assertIsNone(review.gain_cache_load(self.root, key))
        # Liberada a trava, a mesma gravação passa.
        review.gain_cache_store(self.root, key, gain_payload())
        self.assertEqual(review.gain_cache_load(self.root, key), gain_payload())

    def test_the_lock_is_reentrant_in_the_thread_and_does_not_collide_with_the_server_presence(self) -> None:
        """O reingresso não espera de novo e o nome do mutex é distinto do da posse da UI-02 e do mapeamento `-data`."""
        from editor.ui import instance

        with review._manifest_lock(self.root):
            with review._manifest_lock(self.root):
                review.gain_cache_store(self.root, key_of("reentrant", 0), gain_payload())
        names = {instance.presence_name(self.root), instance.presence_data_name(self.root),
                 instance.presence_name(self.root) + review.MANIFEST_LOCK_SUFFIX}
        self.assertEqual(len(names), 3)
        self.assertFalse(instance.server_presence_held(self.root))

    def test_the_manifest_replace_retries_a_transient_permission_error_without_losing_an_entry(self) -> None:
        """R2: o `PermissionError` momentâneo do `os.replace` é repetido dentro da trava e a entrada nova chega ao disco."""
        real_replace = os.replace
        failures = {"left": 3}

        def flaky(source, destination):
            if str(destination).endswith(review._MANIFEST) and failures["left"] > 0:
                failures["left"] -= 1
                raise PermissionError(13, "em uso")
            return real_replace(source, destination)

        with patch.object(review, "MANIFEST_REPLACE_DELAY_S", 0.001), patch.object(review.os, "replace", flaky):
            review.gain_cache_store(self.root, key_of("flaky", 0), gain_payload())
        self.assertEqual(failures["left"], 0)
        self.assertEqual(review.gain_cache_load(self.root, key_of("flaky", 0)), gain_payload())

    def test_a_permission_error_that_never_clears_fails_the_write_and_keeps_the_old_manifest(self) -> None:
        """R2: esgotadas as tentativas a gravação falha inteira; o manifesto anterior e os arquivos próprios seguem intactos."""
        first = key_of("keep", 0)
        review.gain_cache_store(self.root, first, gain_payload())
        manifest = review._cache_directory(self.root) / review._MANIFEST
        before = manifest.read_bytes()

        def blocked(source, destination):
            raise PermissionError(13, "em uso")

        with patch.object(review, "MANIFEST_REPLACE_DELAY_S", 0.001), patch.object(review.os, "replace", blocked):
            with self.assertRaises(PermissionError):
                review._record_owned(review._cache_directory(self.root) / review._gain_name(first), None)
        self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual(review.gain_cache_load(self.root, first), gain_payload())

    def test_an_orphan_gain_without_a_manifest_entry_is_rebuilt_and_served(self) -> None:
        """R2: `.gain` sem entrada (gravação perdida) não trava mais a medição: a gravação o substitui e o ganho passa a valer."""
        key = key_of("orphan", 0)
        review.gain_cache_store(self.root, key, gain_payload())
        cache = review._cache_directory(self.root)
        data = review._owned_manifest(cache)
        del data[review._gain_name(key)]
        review._write_owned_manifest(cache, data)
        self.assertIsNone(review.gain_cache_load(self.root, key))
        self.assertTrue((cache / review._gain_name(key)).exists())

        review.gain_cache_store(self.root, key, gain_payload())

        self.assertEqual(review.gain_cache_load(self.root, key), gain_payload())
        self.assertEqual(sorted(item.name for item in cache.glob("*.part")), [])

    def test_an_orphan_with_a_second_hard_link_or_a_source_of_the_plan_is_not_replaced(self) -> None:
        """R2: sem prova de propriedade (outro link físico, ou arquivo que o plano usa como fonte) o órfão fica onde está."""
        cache = review._cache_directory(self.root)
        linked = key_of("orphan", 1)
        path = cache / review._gain_name(linked)
        path.write_bytes(b"x")
        alias = self.root / "alias.bin"
        os.link(path, alias)
        with self.assertRaises(CliError):
            review.gain_cache_store(self.root, linked, gain_payload())
        self.assertEqual(path.read_bytes(), b"x")

        guarded = key_of("orphan", 2)
        protected = cache / review._gain_name(guarded)
        protected.write_bytes(b"y")

        def refuse(candidate: Path) -> None:
            raise CliError(code="PLAYBACK_FAILED", message="fonte", exit_code=1)

        with self.assertRaises(CliError):
            review.gain_cache_store(self.root, guarded, gain_payload(), guard=refuse)
        self.assertEqual(protected.read_bytes(), b"y")

    def test_an_entry_with_a_swapped_identity_is_still_refused(self) -> None:
        """R2: o órfão só vale sem entrada; entrada com identidade trocada (arquivo substituído de fora) continua recusando."""
        key = key_of("swapped", 0)
        review.gain_cache_store(self.root, key, gain_payload())
        cache = review._cache_directory(self.root)
        path = cache / review._gain_name(key)
        replacement = cache / "swap.tmp-test"
        replacement.write_bytes(b"z")
        os.replace(replacement, path)
        with self.assertRaises(CliError):
            review.gain_cache_store(self.root, key, gain_payload())
        self.assertEqual(path.read_bytes(), b"z")


class CleanVersusWritersTests(unittest.TestCase):
    """`ui clean` (`clean_review_cache`) contra gravadores concorrentes e contra arquivo alheio na pasta (R5 da review)."""

    def setUp(self) -> None:
        self.root = PROJECT_ROOT / f"tmp-manifest-lock-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(remove_tree, self.root)

    def test_a_clean_while_a_real_process_writes_gain_files_ends_whole_and_leaves_a_reusable_tree(self) -> None:
        """R5: a limpeza segura a trava até o `rmdir`; a árvore some inteira ou fica intacta e nenhuma limpeza seguinte recusa."""
        cache = review._cache_directory(self.root)
        manifest = {}
        for index in range(2500):
            path = cache / (hashlib.sha256(f"derived-{index}".encode()).hexdigest()[:32] + ".mp4")
            path.write_bytes(b"x" * 16)
            info = path.stat()
            manifest[path.name] = {"device": info.st_dev, "inode": info.st_ino, "sha256": None}
        review._write_owned_manifest(cache, manifest)
        writer = subprocess.Popen([sys.executable, "-B", "-c", LOOP_WRITER, str(self.root), "12"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(writer.stdout.readline().strip(), "ready")
            time.sleep(0.3)
            report = review.clean_review_cache(self.root)
        finally:
            _, stderr = writer.communicate(timeout=120)
        self.assertEqual(writer.returncode, 0, stderr)
        self.assertEqual(report["preserved"], 0)
        self.assertGreaterEqual(report["files"], 2500)
        directory = self.root / ".tmp" / review.CACHE_DIRECTORY
        if directory.exists():
            self.assertTrue((directory / ".owner").is_file())
        review._cache_directory(self.root)
        self.assertIsNotNone(review.clean_review_cache(self.root))
        self.assertIsNone(review.clean_review_cache(self.root))

    def test_a_stranger_file_that_appears_during_the_clean_keeps_the_marker_and_is_never_deleted(self) -> None:
        """R5: o `rmdir` falha por arquivo alheio; o marcador volta, a pasta segue reutilizável e o alheio nunca é apagado."""
        cache = review._cache_directory(self.root)
        key = key_of("clean", 0)
        review.gain_cache_store(self.root, key, gain_payload())
        stranger = cache / "7091589F179F0CEC41E9F943BE3ADE18.MP4.tmp"
        real_rmdir = os.rmdir

        def rmdir_with_a_visitor(path, *args, **kwargs):
            stranger.write_bytes(b"antivirus")  # aparece depois dos derivados e antes do rmdir
            return real_rmdir(path, *args, **kwargs)

        with patch.object(review.os, "rmdir", rmdir_with_a_visitor):
            with self.assertRaises(OSError):
                review.clean_review_cache(self.root)
        self.assertEqual((cache / ".owner").read_bytes(), review._MARKER)
        self.assertEqual(stranger.read_bytes(), b"antivirus")
        self.assertEqual(review._cache_directory(self.root), cache)
        review.gain_cache_store(self.root, key_of("clean", 1), gain_payload())
        with self.assertRaises(review.CacheCleanRefused) as refused:
            review.clean_review_cache(self.root)
        self.assertEqual(refused.exception.reason, "not_owned")
        self.assertEqual(stranger.read_bytes(), b"antivirus")
        stranger.unlink()
        self.assertEqual(review.clean_review_cache(self.root)["preserved"], 0)
        self.assertFalse(cache.exists())

    def test_a_clean_with_the_manifest_lock_held_past_the_deadline_answers_ui_clean_busy_and_deletes_nothing(self) -> None:
        """R7: outro processo segura a trava do manifesto; `ui clean` responde `UI_CLEAN_BUSY` (e não `PLAYBACK_FAILED`) sem apagar."""
        cache = review._cache_directory(self.root)
        review.gain_cache_store(self.root, key_of("busy", 0), gain_payload())
        before = sorted(item.name for item in cache.iterdir())
        holder = subprocess.Popen([sys.executable, "-B", "-c", HOLDER, str(self.root), "6"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            with patch.object(review, "MANIFEST_LOCK_WAIT_S", 0.3):
                with self.assertRaises(review.CacheCleanRefused) as refused:
                    review.clean_review_cache(self.root)
                self.assertEqual(refused.exception.reason, "busy")
                with self.assertRaises(CliError) as caught:
                    instance.clean_ui(self.root)
        finally:
            holder.communicate(timeout=60)
        self.assertEqual(caught.exception.code, "UI_CLEAN_BUSY")
        self.assertEqual(sorted(item.name for item in cache.iterdir()), before)
        self.assertEqual(review.clean_review_cache(self.root)["preserved"], 0)

    def test_a_hard_link_put_on_the_marker_name_during_the_clean_is_not_followed_and_the_rmdir_error_propagates(self) -> None:
        """R8: um hardlink no nome `.owner` entre o unlink e a restauração não sobrescreve o arquivo de fora."""
        cache = review._cache_directory(self.root)
        review.gain_cache_store(self.root, key_of("link", 0), gain_payload())
        victim = self.root / "fonte.mp4"
        victim.write_bytes(b"conteudo da fonte do usuario " * 100)
        original = victim.read_bytes()
        real_rmdir = os.rmdir

        def rmdir_with_a_link(path, *args, **kwargs):
            # O arquivo alheio e o link aparecem uma vez; o `rmdir` da limpeza repete a falha de pasta não vazia
            # (`_rmdir_settling`), e o invasor não refaz o que já está lá.
            stranger = cache / "7091589F179F0CEC41E9F943BE3ADE18.MP4.tmp"
            if not stranger.exists():
                stranger.write_bytes(b"x")  # faz o rmdir falhar
                os.link(victim, cache / ".owner")
            return real_rmdir(path, *args, **kwargs)

        with patch.object(review.os, "rmdir", rmdir_with_a_link):
            with self.assertRaises(OSError) as caught:
                review.clean_review_cache(self.root)
        self.assertNotIsInstance(caught.exception, FileExistsError)
        self.assertEqual(victim.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
