"""Posse do servidor da interface fora do Windows: `flock` em arquivo da pasta privada do usuário (2.26.0+).

Responsabilidade: provar, com processos reais, o contrato que no Windows é do mutex e do mapeamento nomeados
(`instance.server_presence_held` e `instance.read_presence`): a posse existe enquanto o processo dono vive, o registro
só é lido com ela tomada, e qualquer morte do dono (inclusive `SIGKILL`) a desfaz sem deixar dado de servidor morto.
"""

from __future__ import annotations

import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import textwrap
import unittest
from uuid import uuid4

import editor
from editor.ui import instance
from tests.support import remove_tree

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = Path(editor.__file__).resolve().parent.parent

HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    sys.path.insert(0, {source!r})
    from editor.ui import instance

    root = Path(sys.argv[1])
    instance._hold_presence(root)
    instance._hold_presence_data(root, instance.Instance(pid=4242, port=5151, token="x" * 43, instance_id="ab" * 16))
    print("held", flush=True)
    time.sleep(60)
    """
).format(source=str(SOURCE_ROOT))


@unittest.skipIf(os.name == "nt", "a posse do Windows é o mutex nomeado, coberto por test_ui_server")
class PosixPresenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = PROJECT_ROOT / f"tmp-posix-presence-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(remove_tree, self.root)

    def start_holder(self) -> subprocess.Popen[str]:
        process = subprocess.Popen([sys.executable, "-B", "-c", HOLDER, str(self.root)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop() -> None:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=30)

        self.addCleanup(stop)
        self.assertEqual(process.stdout.readline().strip(), "held")
        return process

    def test_presence_lives_with_the_holder_and_vanishes_on_sigkill(self) -> None:
        """Sem dono não há posse; com dono vivo há posse e registro; depois do `SIGKILL`, nenhum dos dois."""

        self.assertFalse(instance.server_presence_held(self.root))
        self.assertIsNone(instance.read_presence(self.root))
        holder = self.start_holder()
        self.assertTrue(instance.server_presence_held(self.root))
        self.assertEqual(instance.read_presence(self.root),
                         instance.Presence(pid=4242, port=5151, instance_id="ab" * 16))
        os.kill(holder.pid, signal.SIGKILL)
        holder.wait(timeout=30)
        self.assertFalse(instance.server_presence_held(self.root))
        self.assertIsNone(instance.read_presence(self.root))

    def test_a_second_holder_does_not_take_over_the_first(self) -> None:
        """Como no Windows, um segundo servidor do mesmo trabalho segue sem posse e não sobrescreve o registro do primeiro."""

        self.start_holder()
        instance._hold_presence(self.root)
        try:
            self.assertNotIn(instance.presence_name(self.root), instance._presence_handles)
        finally:
            instance._release_presence(self.root)
        self.assertEqual(instance.read_presence(self.root).pid, 4242)

    def test_the_lock_directory_is_private_and_outside_the_workdir(self) -> None:
        """A pasta das travas é do usuário, 0700, e nada é criado dentro do trabalho."""

        directory = instance.posix_lock_directory()
        info = os.lstat(directory)
        self.assertTrue(stat.S_ISDIR(info.st_mode))
        self.assertEqual(info.st_uid, os.getuid())
        self.assertEqual(info.st_mode & 0o777, 0o700)
        self.start_holder()
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
