"""Regressão de desenvolvimento em paralelo: os módulos de `tests/` e `tests/e2e/` em vários processos (2.18.0).

Responsabilidade: encurtar a volta de desenvolvimento rodando um módulo de teste por processo
(`.venv\\Scripts\\python.exe -B -m unittest <módulo> -v`), vários ao mesmo tempo, com o mesmo interpretador e os mesmos
testes. NÃO substitui a regressão completa do `AGENTS.md` (o `discover` único e em série), que continua sendo a prova de
entrega; este script é só para iterar mais rápido.

Grupos que não podem se sobrepor (`EXCLUSIVE_GROUPS`): dentro de um grupo roda um módulo por vez, e um grupo `alone` não
roda junto com nenhum outro módulo.
- `gpu`: os módulos que renderizam ou fazem proxy pela GPU. Placas de consumo limitam as sessões simultâneas do NVENC, e
  dois desses módulos juntos podem cair no limite e falhar por motivo que não é do produto.
- `browser`: os E2E que dirigem o Chrome por CDP; um navegador por vez.
- `alone`: `test_installation`, que altera o PATH do usuário no registro e cria junções; roda sozinho, no fim.

Ordem: os módulos mais demorados primeiro (`KNOWN_SECONDS`, da tabela do `AGENTS.md`), para o último a terminar não ser um
dos longos. Cada módulo grava o próprio log em `--logs` e o resumo sai no fim, com o código 1 se algum falhar.

ponytail: carga paralela aumenta a chance dos flakes já registrados "sob carga" em `.erros-encontrados/`; falha que passa
ao rodar o módulo sozinho segue a regra de flake do `AGENTS.md`.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GPU_MODULES = frozenset({
    "tests.test_alpha_layer", "tests.test_color_probe", "tests.test_decode_windows", "tests.test_fullrange_proxy",
    "tests.test_gpu_accel", "tests.test_hevc_sources", "tests.test_render_quality", "tests.test_review_render",
    "tests.test_ui_review",
})
ALONE_MODULES = frozenset({"tests.test_installation"})
KNOWN_SECONDS = {
    "tests.test_ui_review": 557, "tests.test_ui_server": 195, "tests.test_review_render": 125,
    "tests.test_hevc_sources": 74, "tests.test_decode_windows": 54, "tests.e2e.test_phase_2_flow": 48,
    "tests.test_aspect_ratio": 44, "tests.test_full_render": 42, "tests.test_captions_render": 37,
    "tests.test_preview_render": 31,
}


def discover_modules() -> list[str]:
    """Nomes dos módulos de teste de `tests/` e `tests/e2e/`, como o `discover` os acharia."""

    modules = [f"tests.{path.stem}" for path in sorted((ROOT / "tests").glob("test_*.py"))]
    modules += [f"tests.e2e.{path.stem}" for path in sorted((ROOT / "tests" / "e2e").glob("test_*.py"))]
    return modules


def group_of(module: str) -> str | None:
    """Grupo exclusivo do módulo (`gpu`, `browser`, `alone`) ou `None` quando ele pode rodar com qualquer outro."""

    if module in ALONE_MODULES:
        return "alone"
    if module in GPU_MODULES:
        return "gpu"
    if module.startswith("tests.e2e."):
        return "browser"
    return None


def run_module(module: str, logs: Path) -> tuple[str, int, float, str]:
    """Roda um módulo no interpretador atual e devolve `(módulo, código, segundos, resumo do unittest)`."""

    started = time.perf_counter()
    log = logs / f"{module}.log"
    with log.open("wb") as stream:
        result = subprocess.run([sys.executable, "-B", "-m", "unittest", module, "-v"], cwd=ROOT,
                                stdout=stream, stderr=subprocess.STDOUT, check=False)
    text = log.read_text(encoding="utf-8", errors="replace").splitlines()
    summary = " ".join(line for line in text if line.startswith(("Ran ", "OK", "FAILED")))
    return module, result.returncode, time.perf_counter() - started, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workers", type=int, default=max(2, min(6, (os.cpu_count() or 4) // 4)),
                        help="processos simultâneos (padrão: um quarto das threads, de 2 a 6)")
    parser.add_argument("--logs", type=Path, default=None, help="pasta dos logs por módulo (padrão: temporária)")
    parser.add_argument("modules", nargs="*", help="módulos a rodar (padrão: todos)")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers deve ser ao menos 1")
    logs = args.logs or Path(tempfile.mkdtemp(prefix="movia-tests-"))
    logs.mkdir(parents=True, exist_ok=True)
    modules = args.modules or discover_modules()
    alone = [module for module in modules if group_of(module) == "alone"]
    queue = sorted((module for module in modules if group_of(module) != "alone"),
                   key=lambda module: -KNOWN_SECONDS.get(module, 10))
    busy_groups: set[str] = set()
    results: list[tuple[str, int, float, str]] = []
    lock = threading.Condition()
    started = time.perf_counter()

    def take() -> str | None:
        """Próximo módulo cuja restrição de grupo permite rodar agora; espera enquanto só sobram bloqueados."""

        with lock:
            while queue:
                for index, module in enumerate(queue):
                    group = group_of(module)
                    if group is None or group not in busy_groups:
                        if group is not None:
                            busy_groups.add(group)
                        return queue.pop(index)
                lock.wait()
            return None

    def worker() -> None:
        while (module := take()) is not None:
            outcome = run_module(module, logs)
            with lock:
                results.append(outcome)
                busy_groups.discard(group_of(module) or "")
                lock.notify_all()
                status = "ok" if outcome[1] == 0 else "FALHOU"
                print(f"[{time.perf_counter() - started:7.1f}s] {status:6} {module} ({outcome[2]:.1f}s) {outcome[3]}",
                      flush=True)

    threads = [threading.Thread(target=worker) for _ in range(args.workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for module in alone:
        outcome = run_module(module, logs)
        results.append(outcome)
        print(f"[{time.perf_counter() - started:7.1f}s] {'ok' if outcome[1] == 0 else 'FALHOU':6} {module} "
              f"({outcome[2]:.1f}s) {outcome[3]}", flush=True)
    failed = [module for module, code, _, _ in results if code != 0]
    print(f"\n{len(results)} módulos em {time.perf_counter() - started:.1f}s com {args.workers} processos; "
          f"{len(failed)} com falha. Logs em {logs}")
    for module in failed:
        print(f"  FALHOU {module}: {logs / (module + '.log')}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
