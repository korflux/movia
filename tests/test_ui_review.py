"""Contrato HTTP real da revisão temporária e reutilização do vídeo composto."""

from __future__ import annotations

import contextlib
from contextlib import contextmanager
import hashlib
import http.client
import json
import io
import errno
from fractions import Fraction
import os
from pathlib import Path
import re
import subprocess
import shutil
import signal
import socket
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import importlib.util

from editor import dependencies
from editor.ui.review import CACHE_DIRECTORY, audio_codec, cleanup_review, read_audio_initialization
from editor.contracts import EXIT_CODES, CliError
from editor.render import live, loudness
from editor.render.proxy import build_proxies
from editor.ui import playback
from editor.ui.playback import ProcessSlots, finalize_process
from editor.ui import instance as ui_instance
from editor.ui import review as review_module
from editor.ui import server as ui_server
from editor.ui.limits import PRELOAD_BACKGROUND_SLOTS, PRELOAD_ENV, PRELOAD_TICK_S
from editor.ui.review import (ReviewManager, _Episode, _EpisodeWindow, _job_kind, preload_order, protect_validated_sources,
                              window_frames, window_of_frame)
from editor.ui.sessions import SessionStore
from editor.ui.state import PlanState

from tests.support import make_directory_link, remove_directory_link, require_dependency
from tests.test_decode_windows import segment
from tests.test_live_stream import create_ntsc_source, probe, top_level_boxes
from tests.test_proxy_build import make_source, probe_video, write_plan
from tests.test_ui_server import (TEXT_LAYER, BigSourceTestCase, Client, UiTestCase, ffmpeg_pids_using,
                                  open_slow_stream, process_alive, rich_plan, run_cli, serving, simple_plan,
                                  ui_workdir, wait_until)


def actual_codec(path, stream):
    """Confere o codec HTTP com os bytes de configuração que o FFprobe leu do MP4 real."""
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries",
                             "stream=extradata", "-show_data", "-of", "json", str(path)],
                            check=True, capture_output=True, timeout=30)
    dump = json.loads(result.stdout)["streams"][0]["extradata"]
    match = re.search(r"00000000:\s+([0-9a-f]{4})(?:\s+([0-9a-f]{4}))?", dump)
    assert match is not None
    data = bytes.fromhex(match.group(1) + (match.group(2) or ""))
    if stream == "v:0":
        return "avc1." + data[1:4].hex()
    object_type = data[0] >> 3
    if object_type == 31:
        object_type = 32 + ((data[0] & 7) << 3) + (data[1] >> 5)
    return f"mp4a.40.{object_type}"


def install_preserved_artifacts(root):
    """Copia artefatos reais para conferir sua preservação byte a byte na limpeza."""
    fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
    contents = {}
    for name in ("approval.json", "preview.mp4"):
        contents[name] = (fixture / name).read_bytes()
        (root / name).write_bytes(contents[name])
    return contents


def plan_using_as_source(path):
    """Plano de um trecho de 1 s que usa `path` (um derivado do cache) como a única fonte, a cessão de que a revisão se protege."""
    document = simple_plan()
    document["sources"] = [{"id": "main", "kind": "video", "path": str(path)}]
    document["segments"] = document["segments"][:1]
    document["segments"][0]["video"].update(in_s=0, out_s=1, fit="contain")
    document["segments"][0]["audio"] = {"mode": "mute", "tracks": []}
    return document


CACHE_SKIP = ((".tmp", CACHE_DIRECTORY),)
"""Parte do trabalho que `work_digest` ignora quando o teste confere só o que fica fora do cache da revisão."""


def work_digest(root, *, skip=()):
    """SHA-256 de cada arquivo regular do trabalho (caminho relativo com `/` -> hash), exceto o que está sob `skip`.

    Prova independente do produto de que a limpeza só tocou o cache: fontes, plano, aprovação, preview, full, `proxy/` e o
    resto de `.tmp` têm o mesmo conteúdo antes e depois. Não segue links (nenhum teste que a usa cria um).
    """
    result = {}
    for directory, _, files in os.walk(root, followlinks=False):
        for name in sorted(files):
            path = Path(directory) / name
            relative = path.relative_to(root).parts
            if any(relative[:len(prefix)] == prefix for prefix in skip):
                continue
            result["/".join(relative)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


@contextmanager
def published_windows(root, *, frames=(0, 130), resolution="1/4"):
    """Gerenciador real sobre o trabalho com as janelas dos quadros dados publicadas; devolve `(gerenciador, caminhos)`.

    O plano curto (175 quadros em 1/4) tem duas janelas, uma em 0 e outra em 125. Ao sair a sessão é descartada e nada
    do disco é apagado, como depois de um `ui stop`: é o estado em que `ui clean` age.
    """
    snapshot = PlanState(root)._validate()
    manager = ReviewManager(root, current=lambda: snapshot)
    store = SessionStore()
    try:
        session = store.open()
        lease = manager.get(session, manager.open(session, snapshot, resolution, 0)["lease"])
        yield manager, [manager.video(lease, frame)[0] for frame in frames]
    finally:
        manager.shutdown()
        store.close_all()


def cache_snapshot(root):
    """Nome e bytes de cada arquivo direto de `.tmp/.review-cache`, para provar que uma recusa não apagou nada."""
    directory = root / ".tmp" / CACHE_DIRECTORY
    return {item.name: item.read_bytes() for item in sorted(directory.iterdir()) if item.is_file()}


# FFmpeg real que enche o pipe e fica vivo sem ninguém ler: ocupa uma vaga da sessão sob controle do teste.
BLOCKER_ARGUMENTS = ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                     "testsrc2=size=64x64:rate=25", "-f", "rawvideo", "pipe:1"]


def occupy_slots(slots, kinds):
    """Ocupa uma vaga por tipo com um FFmpeg vivo e devolve `{tipo: processo}`; nunca é vaga secundária."""
    return {kind: slots.start(kind, BLOCKER_ARGUMENTS) for kind in kinds}


def free_slot(slots, kind, process):
    """Encerra o processo que prendia a vaga e a libera, como o dono do pedido faz ao terminar."""
    playback.kill_process(process)
    finalize_process(process)
    slots.release(kind, process)


def free_all(slots, blockers):
    """Libera o que sobrou dos processos que o teste prendeu."""
    for kind, process in list(blockers.items()):
        free_slot(slots, kind, process)
    blockers.clear()


@contextmanager
def throttled_ffmpeg(rate="1"):
    """Faz o FFmpeg criado pelas vagas ler a primeira entrada à razão `rate` do tempo real.

    Só no momento da criação do processo: assim um render de 5 s dura ao menos 5 s e o teste pode agir
    com o processo comprovadamente vivo, sem depender da velocidade da máquina. O processo continua o real.
    """
    real = playback.spawn_ffmpeg

    def spawn(arguments, **keywords):
        items = list(arguments)
        position = items.index("-i")
        items[position:position] = ["-readrate", rate]
        return real(items, **keywords)

    with patch.object(playback, "spawn_ffmpeg", spawn):
        yield


def open_review(harness, client, resolution="full", start="0"):
    """Abre um vínculo pela API real e devolve `(token, sessão, cabeçalhos do POST)`."""
    plan = client.get("/api/state").json["data"]["plan"]
    body = json.dumps({"plan_sha256": plan["plan_sha256"], "sources_fingerprint": plan["sources_fingerprint"],
                       "res": resolution, "t": start}).encode()
    origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
    token = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
    return token, harness.server.review._leases[token].session, origin


def review_children(session):
    """FFmpeg de janela da revisão ainda vivos na sessão, lidos sob a trava das vagas."""
    with session.slots._lock:
        return [child for kind, child in session.slots._by_kind.items()
                if kind.startswith("review-video-") and child.poll() is None]


def slot_kinds_of(slots):
    """Tipos que ocupam vaga neste `ProcessSlots` agora, lidos sob a trava das vagas."""
    with slots._lock:
        return list(slots._by_kind)


def slot_kinds(session):
    """Tipos que ocupam vaga na sessão agora."""
    return slot_kinds_of(session.slots)


def new_review_child(session, known):
    """Primeiro FFmpeg de janela vivo que ainda não está em `known`, ou None."""
    return next((child for child in review_children(session) if all(child is not old for old in known)), None)


class ReviewBenchmarkContractTests(UiTestCase):
    """O benchmark nunca escreve no trabalho de origem nem segue aliases de destino.

    Herda `UiTestCase` só pelas fontes sintéticas compartilhadas dos casos que sobem a interface real;
    os demais casos não as usam.
    """

    @staticmethod
    def bench():
        """Carrega `scripts/bench_review.py` como módulo, do mesmo modo que o operador o executa."""
        spec = importlib.util.spec_from_file_location("bench_review", Path(__file__).resolve().parents[1] / "scripts" / "bench_review.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_window_bounds_reproduce_the_product_grid_for_ntsc_and_integer_rates(self):
        """A bench calcula as janelas pela mesma grade racional do produto, sem arredondar a taxa."""
        from fractions import Fraction
        bench = self.bench()
        ntsc = Fraction(30000, 1001)
        self.assertEqual(bench.window_bounds(ntsc, 441.0, 0), (0, 0, 149))
        self.assertEqual(bench.window_bounds(ntsc, 441.0, 4.95), (0, 0, 149))
        # O quadro 149 começa em 4,9717 s: já é a primeira imagem da janela seguinte, e a janela 0 termina exclusiva nele.
        self.assertEqual(bench.window_bounds(ntsc, 441.0, 4.99), (1, 149, 299))
        self.assertEqual(bench.window_bounds(ntsc, 441.0, 5.0), (1, 149, 299))
        # A última janela termina no último quadro da montagem, não no múltiplo nominal de cinco segundos.
        index, first, end = bench.window_bounds(ntsc, 12.0, 11.9)
        self.assertEqual(index, 2)
        self.assertEqual(end, 360)
        self.assertEqual(bench.window_bounds(Fraction(25), 10.0, 5.0), (1, 125, 250))

    def test_alteration_edits_only_one_text_layer_and_names_the_windows_it_reaches(self):
        """Alteração determinística e mínima: o texto de uma camada; o resto do plano fica igual."""
        from fractions import Fraction
        bench = self.bench()
        document = {"segments": [], "layers": [
            {"type": "image", "start_s": 1.0, "end_s": 3.0},
            {"type": "text", "start_s": 7.0, "end_s": 12.0, "text": "Primeiro"},
            {"type": "text", "start_s": 20.0, "end_s": 21.0, "text": "Segundo"}]}
        original = json.dumps(document, sort_keys=True)
        plan = bench.choose_alteration(document, Fraction(25), 60.0, windows=4, lead=1)
        self.assertEqual(json.dumps(document, sort_keys=True), original)  # a entrada nunca é alterada
        self.assertEqual(plan["layer"], 1)
        self.assertEqual(plan["windows"], [0, 1, 2, 3])
        self.assertEqual(plan["changed"], [1, 2])  # a camada cobre de 7 s a 12 s: janelas 1 e 2
        altered = plan["altered"]
        self.assertNotEqual(altered["layers"][1]["text"], "Primeiro")
        self.assertEqual(altered["layers"][0], document["layers"][0])
        self.assertEqual(altered["layers"][2], document["layers"][2])
        self.assertEqual(bench.choose_alteration(document, Fraction(25), 60.0, windows=4, lead=1)["altered"], altered)
        with self.assertRaises(ValueError):
            bench.choose_alteration({"segments": [], "layers": []}, Fraction(25), 60.0)

    def test_stage_clock_attributes_nested_time_exclusively_and_ignores_other_threads(self):
        """O custo de um estágio interno sai do externo, e processos de fundo não contam no estágio medido."""
        bench = self.bench()
        now = [0.0]
        clock = bench.StageClock(clock=lambda: now[0])
        with clock.stage("prepare"):
            now[0] += 1.0
            with clock.stage("ffprobe"):
                now[0] += 0.25
            now[0] += 0.5
        clock.open("encode")
        now[0] += 3.0
        clock.close("encode")
        results = []
        worker = threading.Thread(target=lambda: results.append(clock.stage("fundo").__enter__()))
        worker.start()
        worker.join()
        self.assertEqual(clock.totals["prepare"], 1.5)
        self.assertEqual(clock.totals["ffprobe"], 0.25)
        self.assertEqual(clock.totals["encode"], 3.0)
        self.assertEqual(clock.calls["ffprobe"], 1)
        self.assertNotIn("fundo", clock.totals)
        with self.assertRaises(RuntimeError):
            clock.close("encode")  # fechar um estágio que não está aberto é erro de medição

    def test_first_fragment_marks_the_end_of_the_first_mdat_and_its_arrival_time(self):
        """O primeiro fragmento é o primeiro `mdat` completo; o relógio dele é o da primeira chegada que o cobre."""
        import struct
        bench = self.bench()

        def box(kind: bytes, size: int) -> bytes:
            return struct.pack(">I4s", size, kind) + b"\0" * (size - 8)

        payload = box(b"ftyp", 24) + box(b"moov", 100) + box(b"moof", 40) + box(b"mdat", 500) + box(b"moof", 40) + box(b"mdat", 300)
        end = bench.first_fragment_end(payload)
        self.assertEqual(end, 24 + 100 + 40 + 500)
        self.assertEqual(bench.first_fragment_end(payload[:200]), 200)  # sem mdat completo, vale o que chegou
        self.assertEqual(bench.first_fragment_end(b""), 0)
        arrivals = [(0.5, 100), (0.75, 600), (2.0, len(payload))]
        self.assertEqual(bench.arrival_at(arrivals, 1), 0.5)
        self.assertEqual(bench.arrival_at(arrivals, end), 2.0)  # 664 bytes só estão completos na última chegada
        self.assertEqual(bench.arrival_at(arrivals, len(payload)), 2.0)
        with self.assertRaises(ValueError):
            bench.arrival_at(arrivals, len(payload) + 1)

    def test_cache_listing_separates_published_files_from_parts_without_following_links(self):
        """A listagem do cache distingue o publicado (`.mp4`) do em preparo (`.part`), que é o que marca o proxy."""
        bench = self.bench()
        with ui_workdir() as root:
            self.assertEqual(bench.cache_listing(root), {"published": {}, "parts": {}})
            cache = root / ".tmp" / ".review-cache"
            cache.mkdir()
            (cache / ".owner").write_bytes(b"dono")
            (cache / ("a" * 32 + ".mp4")).write_bytes(b"12345")
            (cache / ("b" * 32 + ".part")).write_bytes(b"123")
            listing = bench.cache_listing(root)
            self.assertEqual(listing["published"], {"a" * 32 + ".mp4": 5})
            self.assertEqual(listing["parts"], {"b" * 32 + ".part": 3})

    def test_proxy_detection_follows_the_manifest_kind_and_never_a_window_mp4(self):
        """P19: só o `kind` do manifesto distingue o proxy automático da janela; um `.mp4` novo qualquer não basta.

        Com a pré-carga ligada a janela também publica `.mp4`, então a bench lê o tipo no manifesto do cache (sem
        manifesto, ilegível ou com entrada fora da forma conhecida o tipo é desconhecido e nada vale como proxy).
        """
        bench = self.bench()
        with ui_workdir() as root:
            self.assertEqual(bench.cache_kinds(root), {})  # sem cache
            cache = root / ".tmp" / ".review-cache"
            cache.mkdir(parents=True)
            window, proxy = "a" * 32 + ".mp4", "b" * 32 + ".mp4"
            (cache / window).write_bytes(b"12345")
            (cache / proxy).write_bytes(b"1234567")
            manifest = cache / ".manifest.json"
            manifest.write_text("{ não é json", encoding="utf-8")
            self.assertEqual(bench.cache_kinds(root), {})  # manifesto ilegível vale como vazio
            manifest.write_text(json.dumps({window: {"kind": "window"}, "c" * 32 + ".part": {"device": 1},
                                            "d" * 32 + ".mp4": {"kind": "outro"}, "e" * 32 + ".mp4": "texto"}),
                                encoding="utf-8")
            self.assertEqual(bench.cache_kinds(root), {window: "window"})
            with patch.object(bench, "PROXY_WAIT_S", 0.6):
                waiting = bench.wait_for_proxy(root, time.perf_counter(), 0.0, preload=True)
            self.assertTrue(waiting["timed_out"])  # a janela publicada não é proxy: espera até o teto
            self.assertIsNone(waiting["ready_s"])
            self.assertFalse(waiting["scheduled"])
            with patch.object(bench, "PROXY_START_GRACE_S", 0.3):
                skipped = bench.wait_for_proxy(root, time.perf_counter(), 0.0, preload=False)
            self.assertFalse(skipped["scheduled"])  # sem pré-carga e sem proxy depois da carência: fonte não elegível
            self.assertFalse(skipped["timed_out"])
            manifest.write_text(json.dumps({window: {"kind": "window"}, proxy: {"kind": "proxy"}}), encoding="utf-8")
            for preload in (True, False):
                ready = bench.wait_for_proxy(root, time.perf_counter(), 0.0, preload=preload)
                self.assertTrue(ready["scheduled"])
                self.assertEqual(ready["proxies_published"], 1)
                self.assertEqual(ready["proxy_bytes"], 7)  # só o proxy, não a janela de 5 bytes
                self.assertEqual(ready["windows_at_ready"], 1)
                self.assertEqual(ready["detection"], "manifest-kind")
                self.assertIs(ready["preload"], preload)

    def test_delivery_profile_maps_arrival_times_to_media_time_by_packet_position(self):
        """Taxa de entrega em múltiplos do tempo real, a partir de posições reais dos pacotes e das chegadas."""
        bench = self.bench()
        packets = [{"pos": str(100 + index * 10), "size": "10", "pts_time": f"{index * 2.0:.3f}", "duration_time": "2.000"}
                   for index in range(10)]  # 20 s de mídia, um pacote de 2 s a cada 10 bytes
        arrivals = [(0.5, 120), (1.0, 150), (2.0, 200)]  # bytes acumulados recebidos até cada instante
        profile = bench.delivery_profile(packets, arrivals, window_s=8.0)
        self.assertEqual(profile["first_packet_wall_s"], 0.5)
        self.assertEqual(profile["media_s"], 20.0)
        self.assertEqual(profile["wall_s"], 2.0)
        self.assertEqual(profile["overall_x_realtime"], 10.0)
        # 8 s de mídia (4 pacotes) chegam entre 0,5 s e 1,0 s: a janela mais lenta é a final.
        self.assertGreater(profile["min_window_x_realtime"], 0)
        self.assertEqual(len(profile["windows"]), 2)
        with self.assertRaises(ValueError):
            bench.delivery_profile(packets, [(1.0, 10)])  # chegada que não cobre nenhum pacote

    @unittest.skipUnless(os.name == "nt", "o bench de revisão mede processos e CPU pela API do Windows (kernel32 e psapi)")
    def test_resource_summary_and_background_load_report_real_numbers(self):
        """A carga de fundo vem do sistema operacional e o resumo de recursos dos processos amostrados."""
        bench = self.bench()
        load = bench.system_cpu_load(0.3)
        self.assertGreaterEqual(load["busy_percent"], 0)
        self.assertLessEqual(load["busy_percent"], 100)
        self.assertEqual(load["logical_cpus"], os.cpu_count())
        samples = [{"clock_s": 0, "processes": [{"pid": 1, "cpu_s": 1.0, "working_set_bytes": 10, "peak_working_set_bytes": 12}]},
                   {"clock_s": 1, "processes": [{"pid": 1, "cpu_s": 3.0, "working_set_bytes": 20, "peak_working_set_bytes": 25},
                                                {"pid": 2, "cpu_s": 0.5, "working_set_bytes": 5, "peak_working_set_bytes": 6}]}]
        summary = bench.resource_summary(samples)
        self.assertEqual(summary["cpu_s_observed"], 3.5)
        self.assertEqual(summary["processes_seen"], 2)
        self.assertEqual(summary["peak_working_set_bytes"], 25)
        self.assertEqual(bench.resource_summary([])["processes_seen"], 0)

    def test_original_identity_detects_any_write_in_the_original_work(self):
        """Plano, aprovação, pastas e `.tmp` do trabalho de origem são conferidos antes e depois da medição."""
        bench = self.bench()
        with ui_workdir() as root:
            original = root / "original"
            (original / ".tmp").mkdir(parents=True)
            (original / "plan.json").write_text("{}", encoding="utf-8")
            (original / "approval.json").write_text("{\"ok\": true}", encoding="utf-8")
            (original / ".tmp" / "analise.log").write_text("existente", encoding="utf-8")
            before = bench.original_identity(original)
            self.assertEqual(bench.original_identity(original), before)
            (original / "proxy").mkdir()
            self.assertNotEqual(bench.original_identity(original), before)
            (original / "proxy").rmdir()
            (original / ".tmp" / ".review-cache").mkdir()
            self.assertNotEqual(bench.original_identity(original), before)
            (original / ".tmp" / ".review-cache").rmdir()
            (original / "approval.json").write_text("{\"ok\": false}", encoding="utf-8")
            self.assertNotEqual(bench.original_identity(original), before)

    @unittest.skipUnless(os.name == "nt", "o bench de revisão mede processos e CPU pela API do Windows (kernel32 e psapi)")
    def test_cold_case_uses_a_new_isolated_work_each_time_and_every_case_reports(self):
        """Frio é trabalho isolado novo, válido antes e depois da persistência; cada caso devolve seus campos.

        Roda `--mode final` real sobre o plano curto `rich_plan`: interface real, FFmpeg real, sem alterar a origem.
        """
        bench = self.bench()
        with ui_workdir() as root:
            original = root / "original"
            (original / "sources").mkdir(parents=True)
            self.install(original, rich_plan())
            before = bench.original_identity(original)
            bench.BACKGROUND_SAMPLE_S = 0.2  # a amostra de carga de fundo não precisa de 3 s num teste
            bench.PROXY_START_GRACE_S = 0.5  # as fontes do plano curto não são elegíveis a proxy: não há o que esperar
            result = bench.measure(original, root / "work", "final", 2, targets=(0,), label="contrato", pcm_seconds=1)
            self.assertEqual(bench.original_identity(original), before)
            self.assertEqual(result["label"], "contrato")
            self.assertEqual(result["preload"], {"enabled": False, "env_value": "0"})  # a classe roda sem pré-carga
            self.assertTrue(result["integrity"]["original_unchanged"])
            self.assertTrue(result["integrity"]["sources_unchanged"])
            cold = [sample for sample in result["samples"] if sample["phase"] == "primeiro_pedido"]
            self.assertEqual(len(cold), 2)  # duas repetições, um alvo
            self.assertEqual(len({sample["workdir"] for sample in cold}), 2)  # um trabalho novo por caso frio
            for sample in cold:
                self.assertEqual(sample["derived_files_before"], 0)
                self.assertEqual(sample["headers"]["X-Editor-Cache"], "miss")
                # A21: cabeçalho, primeiro byte, primeiro fragmento e resposta completa, em ordem de relógio.
                self.assertLessEqual(sample["headers_s"], sample["first_byte_s"])
                self.assertLessEqual(sample["first_byte_s"], sample["first_fragment_s"])
                self.assertLessEqual(sample["first_fragment_s"], sample["elapsed_s"])
                self.assertGreater(sample["first_fragment_bytes"], 0)
                self.assertLessEqual(sample["first_fragment_bytes"], sample["bytes"])
                self.assertIs(sample["proxy"]["scheduled"], False)  # fonte pequena demais para proxy
                self.assertIn("window_complete_s", sample["proxy"])
            self.assertTrue(all("proxy" not in sample for sample in result["samples"] if sample["phase"] == "revisita"))
            phases = {(sample["repetition"], sample["phase"]) for sample in result["samples"]}
            for repetition in (0, 1):
                for phase in ("primeiro_pedido", "revisita", "audio_continuo", "audio_throughput"):
                    self.assertIn((repetition, phase), phases)
            for repetition in result["repetitions"]:
                alteration, reopen, cost = repetition["a5"], repetition["a6"], repetition["window_cost"]
                for case in (alteration, reopen):
                    self.assertEqual(case["failed"], 0)
                    self.assertEqual(case["recomposed"] + case["from_cache"], len(case["requests"]))
                # Servir janela alterada do cache seria servir conteúdo velho: nunca menos que as alteradas.
                self.assertGreaterEqual(alteration["recomposed"], len(alteration["expected_changed"]))
                self.assertIn("cache_files_after_stop", reopen)
                self.assertTrue(cost["windows"])
                for window in cost["windows"]:
                    for stage in ("prepare", "ffprobe_prepare", "encode", "validate", "sha256", "publish", "serve"):
                        self.assertIn(stage, window["stages_s"])
                    self.assertGreater(window["total_s"], window["stages_s"]["encode"])
                    self.assertAlmostEqual(window["fixed_s"], window["total_s"] - window["stages_s"]["encode"], places=6)
                self.assertIn("fixed_share_median", cost)
                self.assertIn("busy_percent", repetition["background_cpu"])
            for workdir in sorted((root / "work").iterdir()):
                stopped, envelope = run_cli("ui", "stop", "--workdir", str(workdir), "--json")
                self.assertEqual(envelope["data"]["state"], "not_running", workdir.name)  # nenhuma interface ficou viva

    @unittest.skipUnless(os.name == "nt", "o bench de revisão mede processos e CPU pela API do Windows (kernel32 e psapi)")
    def test_forced_cpu_runs_the_server_in_this_process_without_gpu_and_leaves_nothing_alive(self):
        """Passo 4: a CPU forçada é só da bench, em processo; o produto não ganha opção nem processo registrado.

        O servidor sobe numa thread da bench com `detect_gpu` falso (a mesma interface HTTP real, FFmpeg real) e o
        trabalho isolado não ganha `ui-instance.json`, pois não há `ui start`. Nenhum comando do FFmpeg leva NVDEC
        ou NVENC, o JSON diz que a GPU foi forçada para fora e traz o estado da GPU no momento da medição.
        """
        bench = self.bench()
        with ui_workdir() as root:
            original = root / "original"
            (original / "sources").mkdir(parents=True)
            self.install(original, rich_plan())
            bench.BACKGROUND_SAMPLE_S = 0.2
            bench.PROXY_START_GRACE_S = 0.5
            with counted_spawns() as spawns:
                result = bench.measure(original, root / "work", "final", 1, targets=(0,), cases=("first",),
                                       force_cpu=True)
            self.assertTrue(spawns)
            self.assertFalse(any("-hwaccel" in call or "h264_nvenc" in call for call in spawns))
            self.assertIs(result["gpu"]["forced_cpu"], True)
            self.assertIn("before", result["gpu"])
            self.assertIn("after", result["gpu"])
            self.assertTrue(any(sample["phase"] == "primeiro_pedido" and "error" not in sample for sample in result["samples"]))
            for workdir in sorted((root / "work").iterdir()):
                self.assertFalse((workdir / ".tmp" / "ui-instance.json").exists(), workdir.name)
            self.assertTrue(result["integrity"]["original_unchanged"])

    @unittest.skipUnless(os.name == "nt", "o bench de revisão mede processos e CPU pela API do Windows (kernel32 e psapi)")
    def test_case_selection_runs_only_the_requested_cases(self):
        """Complementar uma medição só com o caso frio não roda reabertura, alteração, custo nem referência PCM."""
        bench = self.bench()
        with ui_workdir() as root:
            original = root / "original"
            (original / "sources").mkdir(parents=True)
            self.install(original, rich_plan())
            bench.BACKGROUND_SAMPLE_S = 0.2
            bench.PROXY_START_GRACE_S = 0.5
            result = bench.measure(original, root / "work", "final", 1, targets=(0,), cases=("first",), first_repetition=3)
            self.assertEqual(result["cases"], ["first"])
            self.assertEqual(result["pcm_reference"], [])
            record = result["repetitions"][0]
            self.assertEqual(record["repetition"], 3)  # a numeração da repetição é a pedida, para somar execuções
            for absent in ("a5", "a6", "window_cost", "warm"):
                self.assertNotIn(absent, record)
            self.assertEqual({sample["repetition"] for sample in result["samples"]}, {3})
            self.assertTrue(any(sample["phase"] == "primeiro_pedido" and "proxy" in sample for sample in result["samples"]))

    @unittest.skipUnless(os.name == "nt", "o bench de revisão mede processos e CPU pela API do Windows (kernel32 e psapi)")
    def test_browser_mode_brackets_each_phase_with_ui_start_and_ui_stop(self):
        """Cada fase do navegador roda com a interface do trabalho isolado viva, e nenhuma sobra depois."""
        node = shutil.which("node")
        require_dependency(node, "node")
        bench = self.bench()
        with ui_workdir() as root:
            original = root / "original"
            (original / "sources").mkdir(parents=True)
            self.install(original, rich_plan())
            driver = root / "driver.cjs"
            driver.write_text(
                "const fs=require('node:fs');const a=process.argv.slice(2);const get=n=>a[a.indexOf('--'+n)+1];\n"
                "const reg=JSON.parse(fs.readFileSync(get('workdir')+'/.tmp/ui-instance.json','utf8'));\n"
                "fs.writeFileSync(get('out'),JSON.stringify({phase:get('phase'),speed:Number(get('speed')),"
                "alive:Number.isInteger(reg.port),argc:a.length}));\n", encoding="utf-8")
            result = bench.measure_browser(original, root / "work", 1, (1.0, 2.0), driver, node=node)
            self.assertTrue(result["integrity"]["original_unchanged"])
            chains = result["repetitions"][0]["chains"]
            self.assertEqual([chain["speed"] for chain in chains], [1.0, 2.0])
            self.assertEqual(len({chain["workdir"] for chain in chains}), 2)  # um trabalho novo por cadeia
            for chain in chains:
                self.assertEqual([phase["phase"] for phase in chain["phases"]], ["chain", "reopen"])
                for phase in chain["phases"]:
                    self.assertEqual(phase["returncode"], 0)
                    self.assertTrue(phase["raw"]["alive"])
                    self.assertEqual(phase["raw"]["speed"], chain["speed"])
                    self.assertTrue(Path(phase["raw_path"]).is_file())
                    for field in ("cache_files_at_start", "cache_files_before_stop", "cache_files_after_stop"):
                        self.assertIn(field, phase)
            self.assertEqual(result["sources_before"], result["sources_after"])
            for workdir in sorted((root / "work").iterdir()):
                if workdir.name == "raw":
                    continue
                stopped, envelope = run_cli("ui", "stop", "--workdir", str(workdir), "--json")
                self.assertEqual(envelope["data"]["state"], "not_running", workdir.name)  # nenhuma interface ficou viva

    def test_rejects_output_inside_original_before_creating_anything(self):
        spec = importlib.util.spec_from_file_location("bench_review", Path(__file__).resolve().parents[1] / "scripts" / "bench_review.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with ui_workdir() as root:
            original = root / "original"
            original.mkdir()
            output = original / "results.json"
            with self.assertRaises(ValueError):
                module.validate_paths(original, output)
            self.assertFalse(output.exists())
            self.assertEqual(list(original.iterdir()), [])

    def test_copied_plan_resolves_original_sources_without_copying_media(self):
        spec = importlib.util.spec_from_file_location("bench_review", Path(__file__).resolve().parents[1] / "scripts" / "bench_review.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with ui_workdir() as root:
            original = root / "original"
            original.mkdir()
            (original / "source.mp4").write_bytes(b"original")
            plan = {"sources": [{"id": "source", "kind": "video", "path": "source.mp4"}]}
            (original / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            clone = module.isolated_plan(original)
            self.assertEqual(clone["sources"][0]["path"], str((original / "source.mp4").resolve()))
            self.assertEqual((original / "source.mp4").read_bytes(), b"original")
            self.assertEqual(json.loads((original / "plan.json").read_text(encoding="utf-8")), plan)

    def test_existing_output_hardlink_to_source_is_refused(self):
        spec = importlib.util.spec_from_file_location("bench_review", Path(__file__).resolve().parents[1] / "scripts" / "bench_review.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with ui_workdir() as root:
            original = root / "original"
            original.mkdir()
            source = original / "source.mp4"
            source.write_bytes(b"preservar")
            output = root / "alias.json"
            os.link(source, output)
            with self.assertRaises(ValueError):
                module.validate_paths(original, output)
            self.assertEqual(source.read_bytes(), b"preservar")

    @unittest.skipUnless(os.name == "nt", "o bench de revisão mede processos e CPU pela API do Windows (kernel32 e psapi)")
    def test_resource_sampler_reads_own_real_process(self):
        spec = importlib.util.spec_from_file_location("bench_review", Path(__file__).resolve().parents[1] / "scripts" / "bench_review.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        processes = module._process_tree(os.getpid())
        own = next(item for item in processes if item["pid"] == os.getpid())
        self.assertGreater(own["working_set_bytes"], 0)
        self.assertGreaterEqual(own["cpu_s"], 0)

    def test_benchmark_reads_real_packet_timestamps(self):
        spec = importlib.util.spec_from_file_location("bench_review", Path(__file__).resolve().parents[1] / "scripts" / "bench_review.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fixture = Path(__file__).resolve().parent / "fixtures" / "media" / "main.mp4"
        metadata = module.packet_times(fixture)
        self.assertTrue(metadata["packets"])
        self.assertTrue(any("pts" in packet and "dts" in packet for packet in metadata["packets"]))

    def test_benchmark_reference_reads_real_continuous_pcm_without_changing_source(self):
        spec = importlib.util.spec_from_file_location("bench_review", Path(__file__).resolve().parents[1] / "scripts" / "bench_review.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        with ui_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            shutil.copyfile(fixture / "plan.json", root / "plan.json")
            source = root / "sources" / "main.mp4"
            before = source.stat().st_size, source.stat().st_mtime_ns
            record = module.pcm_reference(root, 0, seconds=1)
            self.assertEqual(record["bytes"], 48000 * 2 * 4)
            self.assertEqual(len(Path(record["path"]).read_bytes()), record["bytes"])
            self.assertEqual((source.stat().st_size, source.stat().st_mtime_ns), before)


class ReviewApiTests(UiTestCase):
    """Uma página autenticada reutiliza a janela sem publicar caminhos locais."""

    def test_cache_redeclared_as_source_survives_every_discard_path(self):
        """Fonte validada não pode ser apagada por invalidação, pressão, fechamento ou stop."""
        for action in ("invalidate", "evict", "close", "stop"):
            with self.subTest(action=action), ui_workdir() as root:
                original = simple_plan()
                self.install(root, original)
                artifacts = install_preserved_artifacts(root)
                (root / "proxy").mkdir()
                (root / "proxy" / "operador.mp4").write_bytes(b"proxy CLI preservado")
                (root / "full.mp4").write_bytes(b"export preservado")
                source_before = (root / "sources" / "main.mp4").read_bytes()
                state = PlanState(root)
                current = [state._validate()]
                manager = ReviewManager(root, current=lambda: current[0])
                store = SessionStore()
                session = store.open()
                opened = manager.open(session, current[0], "full", 0)
                lease = manager.get(session, opened["lease"])
                path, *_ = manager.video(lease, 0)
                expected = path.read_bytes()
                replacement = simple_plan()
                replacement["sources"] = [{"id": "main", "kind": "video", "path": str(path)}]
                replacement["segments"] = replacement["segments"][:1]
                replacement["segments"][0]["video"].update(in_s=0, out_s=1, fit="contain")
                replacement["segments"][0]["audio"] = {"mode": "mute", "tracks": []}
                self.write_plan(root, replacement)
                current[0] = state._validate()
                try:
                    try:
                        if action == "invalidate":
                            manager.invalidate_stale()
                        elif action == "evict":
                            manager._evict_inactive()
                        elif action == "close":
                            manager.close(session, opened["lease"])
                        else:
                            run_cli("ui", "stop", "--workdir", str(root), "--json")
                    except (CliError, OSError):
                        pass  # Recusa segura também satisfaz a preservação.
                    self.assertTrue(path.is_file(), f"{action} removeu a fonte")
                    self.assertEqual(path.read_bytes(), expected)
                    self.assertEqual(json.loads((root / "plan.json").read_text(encoding="utf-8")), replacement)
                    self.assertEqual((root / "sources" / "main.mp4").read_bytes(), source_before)
                    self.assertEqual((root / "proxy" / "operador.mp4").read_bytes(), b"proxy CLI preservado")
                    self.assertEqual((root / "full.mp4").read_bytes(), b"export preservado")
                    for name, content in artifacts.items():
                        self.assertEqual((root / name).read_bytes(), content, name)
                finally:
                    self.write_plan(root, original)
                    current[0] = state._validate()
                    store.close_all()

    def test_validated_cache_source_survives_invalid_plan_and_forced_cli_stop(self):
        """A cessão sobrevive à perda do plano e ao encerramento forçado de outro processo."""
        with ui_workdir() as root:
            original = simple_plan()
            self.install(root, original)
            started, envelope = run_cli("ui", "start", "--workdir", str(root), "--no-open", "--json")
            self.assertEqual(started.returncode, 0, started.stderr)
            info = envelope["data"]
            parsed = urlsplit(info["url"])
            client = Client(parsed.port)
            self.assertEqual(client.login(parse_qs(parsed.query)["token"][0]).status, 302)
            try:
                wait_until(lambda: client.get("/api/state").json["data"]["state"] == "ready")
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "full", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{parsed.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                self.assertEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
                path = next((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))
                expected = path.read_bytes()
                replacement = simple_plan()
                replacement["sources"] = [{"id": "main", "kind": "video", "path": str(path)}]
                replacement["segments"] = replacement["segments"][:1]
                replacement["segments"][0]["video"].update(in_s=0, out_s=1, fit="contain")
                replacement["segments"][0]["audio"] = {"mode": "mute", "tracks": []}
                self.write_plan(root, replacement)
                wait_until(lambda: client.get("/api/state").json["data"]["plan"]["plan_sha256"] != plan["plan_sha256"],
                           message="novo plano não foi validado")
                (root / "plan.json").write_text("{", encoding="utf-8")
                wait_until(lambda: client.get("/api/state").json["data"]["error"] is not None)
                # Decisão 4 (phase 9): o stop encerra o servidor e não toca no cache (antes tentava apagá-lo e a
                # recusa por ownership incerto virava erro do stop); a fonte cedida segue preservada.
                stopped, result = run_cli("ui", "stop", "--workdir", str(root), "--json")
                self.assertEqual((stopped.returncode, result["data"]["state"]), (0, "stopped"))
                self.assertFalse(process_alive(info["pid"]))
                self.assertEqual(path.read_bytes(), expected)
                self.assertEqual((root / "plan.json").read_text(encoding="utf-8"), "{")
            finally:
                self.write_plan(root, original)
                if process_alive(info["pid"]):
                    run_cli("ui", "stop", "--workdir", str(root), "--json")

    def test_cache_source_alias_is_preserved_during_discard(self):
        """Um hardlink fora do cache continua sendo a mesma fonte física do derivado."""
        with ui_workdir() as root:
            original = simple_plan()
            self.install(root, original)
            state = PlanState(root)
            current = [state._validate()]
            manager = ReviewManager(root, current=lambda: current[0])
            store = SessionStore()
            session = store.open()
            opened = manager.open(session, current[0], "full", 0)
            lease = manager.get(session, opened["lease"])
            path, *_ = manager.video(lease, 0)
            alias = root / "sources" / "alias.mp4"
            os.link(path, alias)
            expected = alias.read_bytes()
            replacement = simple_plan()
            replacement["sources"] = [{"id": "main", "kind": "video", "path": str(alias)}]
            replacement["segments"] = replacement["segments"][:1]
            replacement["segments"][0]["video"].update(in_s=0, out_s=1, fit="contain")
            replacement["segments"][0]["audio"] = {"mode": "mute", "tracks": []}
            self.write_plan(root, replacement)
            current[0] = state._validate()
            try:
                # Decisão 4 (phase 9): invalidar a versão não apaga janela válida por conteúdo, então só o descarte
                # que sobra (pressão de disco) e a limpeza podem tentar apagar o derivado, e ambos recusam o alias.
                manager.invalidate_stale()
                self.assertTrue(path.is_file())
                # Passo 6 (registro da cessão que nunca expira, A9): o candidato recusado (alias físico) não interrompe o
                # descarte, que tenta o próximo; sem outro candidato ele devolve falso em vez de levantar, e a escrita sem
                # espaço então para com o erro seguro de falta de espaço. O que este teste protege segue valendo: o derivado
                # e o alias ficam intactos (abaixo) e a limpeza continua recusando.
                # O falso abaixo também sairia de "nenhum candidato": o espião prova que o derivado foi tentado e recusado
                # (`_evict_one` devolveu falso), e ele continua no índice.
                real_evict_one = ReviewManager._evict_one
                attempts = []

                def spying_evict_one(self, kind, key, candidate):
                    outcome = real_evict_one(self, kind, key, candidate)
                    attempts.append((candidate, outcome))
                    return outcome

                with patch.object(ReviewManager, "_evict_one", spying_evict_one):
                    self.assertFalse(manager._evict_inactive())
                self.assertEqual(attempts, [(path, False)], "o derivado devia ter sido tentado e recusado, não ignorado")
                self.assertIn(path, {value[0] for value in manager._paths.values()}, "o candidato recusado saiu do índice")
                self.assertEqual(alias.read_bytes(), expected)
                self.assertEqual(path.read_bytes(), expected)
                with self.assertRaises(CliError):
                    cleanup_review(root)
            finally:
                alias.unlink()
                self.write_plan(root, original)
                store.close_all()

    def test_invalid_plan_does_not_serve_old_review(self):
        """Um plano inválido mantém a visão legada, mas invalida mídia da revisão."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"],
                                   "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                url = f"/api/review/video?lease={lease}&frame=0"
                self.assertEqual(client.get(url).status, 200)
                (root / "plan.json").write_text("{", encoding="utf-8")
                try:
                    wait_until(lambda: client.get("/api/state").json["data"]["error"] is not None)
                    self.assertNotEqual(client.get(url).status, 200)
                    closed = client.request("POST", "/api/review/close", body=json.dumps({"lease": lease}).encode(), headers=origin)
                    self.assertEqual(closed.status, 200, closed.body)
                    # Decisão 4 (phase 9): fechar a última página não apaga a janela, que segue válida por conteúdo.
                    self.assertEqual(len(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))), 1)
                finally:
                    self.write_plan(root, simple_plan())

    def test_source_change_and_removal_invalidate_cached_review(self):
        """A assinatura é checada no pedido, sem esperar o próximo ciclo da vigia."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                token = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                url = f"/api/review/video?lease={token}&frame=0"
                self.assertEqual(client.get(url).status, 200)
                source = root / "sources" / "main.mp4"
                info = source.stat()
                os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
                self.assertNotEqual(client.get(url).status, 200)
                backup = root / "sources" / "backup.mp4"
                source.rename(backup)
                try:
                    self.assertNotEqual(client.get(url).status, 200)
                finally:
                    backup.rename(source)

    def test_each_resolution_keeps_its_own_window_after_its_pages_close(self):
        """Decisão 4 (phase 9): resolução é parte do conteúdo; fechar as páginas não descarta nenhuma janela."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                common = {"plan_sha256": plan["plan_sha256"], "sources_fingerprint": plan["sources_fingerprint"], "t": "0"}
                first = client.request("POST", "/api/review/open", body=json.dumps({**common, "res": "1/4"}).encode(), headers=origin).json["data"]["lease"]
                second = client.request("POST", "/api/review/open", body=json.dumps({**common, "res": "1/2"}).encode(), headers=origin).json["data"]["lease"]
                self.assertEqual(client.get(f"/api/review/video?lease={first}&frame=0").status, 200)
                self.assertEqual(client.get(f"/api/review/video?lease={second}&frame=0").status, 200)
                paths = sorted(value[0] for value in harness.server.review._paths.values())
                self.assertEqual(len(paths), 2, "cada resolução tem a própria chave de conteúdo")
                self.assertEqual(client.request("POST", "/api/review/close", body=json.dumps({"lease": first}).encode(), headers=origin).status, 200)
                self.assertTrue(all(path.exists() for path in paths))
                self.assertEqual(client.request("POST", "/api/review/close", body=json.dumps({"lease": second}).encode(), headers=origin).status, 200)
                self.assertTrue(all(path.exists() for path in paths))
                reopened = client.request("POST", "/api/review/open", body=json.dumps({**common, "res": "1/4"}).encode(), headers=origin).json["data"]["lease"]
                self.assertEqual(client.get(f"/api/review/video?lease={reopened}&frame=0").headers["x-editor-cache"], "hit")

    def test_invalid_plan_cleanup_refuses_replaced_owned_file(self):
        """Com ownership incerto, a limpeza preserva o arquivo e devolve erro seguro."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                self.assertEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
                path = next((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))
                replacement = root / ".tmp" / "arquivo-operador"
                replacement.write_bytes(b"preservar")
                os.replace(replacement, path)
                (root / "plan.json").write_text("{", encoding="utf-8")
                try:
                    # Decisão 4 (phase 9): fechar a página não apaga nada (antes a limpeza recusava o arquivo trocado);
                    # quem ainda tenta apagar a árvore, a limpeza, segue recusando por ownership incerto.
                    closed = client.request("POST", "/api/review/close", body=json.dumps({"lease": lease}).encode(), headers=origin)
                    self.assertEqual(closed.status, 200, closed.body)
                    self.assertEqual(path.read_bytes(), b"preservar")
                    with self.assertRaises(CliError):
                        cleanup_review(root)
                    self.assertEqual(path.read_bytes(), b"preservar")
                finally:
                    self.write_plan(root, simple_plan())
                    path.unlink()

    def test_valid_plan_cleanup_refuses_replaced_owned_file(self):
        """A validade do plano não autoriza excluir arquivo substituído por terceiro."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                self.assertEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
                path = next((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))
                replacement = root / ".tmp" / "arquivo-operador"
                replacement.write_bytes(b"preservar")
                os.replace(replacement, path)
                try:
                    with self.assertRaises(CliError):
                        cleanup_review(root)
                    self.assertEqual(path.read_bytes(), b"preservar")
                finally:
                    if path.exists():
                        path.unlink()

    def test_heartbeat_renews_only_one_page_and_close_is_idempotent(self):
        """Duas páginas com o mesmo cookie expiram independentemente, mesmo pausadas."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            now = [0.0]
            with serving(root, clock=lambda: now[0]) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                request = json.dumps({"plan_sha256": plan["plan_sha256"],
                                      "sources_fingerprint": plan["sources_fingerprint"],
                                      "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                first = client.request("POST", "/api/review/open", body=request, headers=origin).json["data"]["lease"]
                second = client.request("POST", "/api/review/open", body=request, headers=origin).json["data"]["lease"]
                now[0] = 60
                beat = json.dumps({"lease": second}).encode()
                self.assertEqual(client.request("POST", "/api/review/heartbeat", body=beat, headers=origin).status, 200)
                now[0] = 121
                harness.server.review.expire()
                self.assertEqual(client.get(f"/api/review/video?lease={first}&frame=0").status, 401)
                self.assertEqual(client.request("POST", "/api/review/heartbeat", body=beat, headers=origin).status, 200)
                self.assertEqual(client.request("POST", "/api/review/close", body=beat, headers=origin).status, 200)
                self.assertEqual(client.request("POST", "/api/review/close", body=beat, headers=origin).status, 200)

    def test_automatic_proxy_is_separate_and_corruption_falls_back_to_source(self):
        """O primeiro quadro usa original e o proxy opcional nunca ocupa o diretório da CLI."""
        with ui_workdir() as root:
            make_source(root / "sources" / "big.mp4", "1920x1080")
            write_plan(root, ["big"])
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                url = f"/api/review/video?lease={lease}&frame=0"
                first = client.get(url)
                self.assertEqual(first.status, 200, first.body)
                self.assertFalse((root / "proxy").exists())
                automatic = wait_until(lambda: next(iter(harness.server.review._auto.values()), None),
                                       message="proxy automático não ficou pronto")
                auto_path = automatic[0]
                self.assertTrue(auto_path.is_file())
                data = bytearray(auto_path.read_bytes())
                data[-1] ^= 1
                auto_path.write_bytes(data)
                video = next(item[0] for item in harness.server.review._paths.values())
                video.unlink()
                second = client.get(url)
                self.assertEqual(second.status, 200, second.body)
                self.assertIn(b"ftyp", second.body[:32])
                self.assertFalse((root / "proxy").exists())

    def test_explicit_proxy_requires_recorded_checksum_and_is_never_deleted(self):
        """Proxy antigo ou alterado não é confiável para a revisão; arquivo da CLI é preservado."""
        with ui_workdir() as root:
            source = root / "sources" / "big.mp4"
            make_source(source, "1920x1080")
            write_plan(root, ["big"])
            build_proxies(root)
            path = root / "proxy" / "big.mp4"
            metadata = root / "proxy" / "big.json"
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                token = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                lease = harness.server.review._leases[token]
                self.assertEqual(harness.server.review._read_paths(lease, {"big"})["big"], path)
                document = json.loads(metadata.read_text(encoding="utf-8"))
                metadata.write_text(json.dumps({k: v for k, v in document.items() if k != "proxy_sha256"}), encoding="utf-8")
                self.assertEqual(harness.server.review._read_paths(lease, {"big"}), {})
                metadata.write_text(json.dumps(document), encoding="utf-8")
                content = bytearray(path.read_bytes())
                content[-1] ^= 1
                path.write_bytes(content)
                self.assertEqual(harness.server.review._read_paths(lease, {"big"}), {})
                self.assertEqual(path.read_bytes(), content)

    def test_full_disk_during_atomic_publication_returns_safe_error(self):
        """Sem derivado inativo para liberar, ENOSPC não publica uma janela parcial.

        Phase 9, passo 4: a antecipação (`priority=ahead`) segue respondendo o erro seguro em JSON, porque nada foi
        enviado antes da publicação. A janela do cursor já começou a sair quando a renomeação da publicação falha, então a resposta
        é interrompida (sem terminador `chunked`) em vez de trazer JSON: o navegador a lê como incompleta e pede de
        novo; o que não pode mudar é que nada fica publicado nem servido do cache.
        """
        for priority, interrupted in (("ahead", False), ("foreground", True)):
            with self.subTest(priority=priority), ui_workdir() as root:
                self.install(root, simple_plan())
                with serving(root) as harness:
                    client = harness.client()
                    plan = client.get("/api/state").json["data"]["plan"]
                    body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                       "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                    origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                    lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                    with patch("editor.ui.review.os.rename", side_effect=OSError(errno.ENOSPC, "sem espaço")):
                        if interrupted:
                            with self.assertRaises(INTERRUPTED):
                                client.get(f"/api/review/video?lease={lease}&frame=0&priority={priority}")
                        else:
                            response = client.get(f"/api/review/video?lease={lease}&frame=0&priority={priority}")
                            self.assertEqual((response.status, response.code), (500, "PLAYBACK_FAILED"))
                    self.assertFalse(harness.server.review._paths)
                    self.assertFalse(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4")))
                    wait_until(lambda: not list((root / ".tmp" / CACHE_DIRECTORY).glob("*.part")),
                               message="o .part do job que falhou ficou no disco")

    def test_manifest_failure_after_link_rolls_back_video_and_proxy(self):
        """ENOSPC no manifesto não pode abandonar o destino recém-publicado sem ownership."""
        for kind in ("video", "proxy"):
            with self.subTest(kind=kind), ui_workdir() as root:
                if kind == "video":
                    self.install(root, simple_plan())
                else:
                    make_source(root / "sources" / "big.mp4", "1920x1080")
                    write_plan(root, ["big"])
                state = PlanState(root)
                current = state._validate()
                manager = ReviewManager(root, current=lambda: current)
                store = SessionStore()
                session = store.open()
                opened = manager.open(session, current, "full" if kind == "video" else "1/4", 0)
                lease = manager.get(session, opened["lease"])
                source = Path(current.validation["sources"][0]["path"])
                source_before = source.read_bytes()
                actual_replace = os.replace
                writes = []

                def fail_second_manifest(src, dst, *args, **kwargs):
                    """Falha somente no registro do destino, depois da renomeação real."""
                    if Path(dst).name == ".manifest.json":
                        writes.append(1)
                        if len(writes) == 2:
                            raise OSError(errno.ENOSPC, "sem espaço")
                    return actual_replace(src, dst, *args, **kwargs)

                with patch("editor.ui.review.os.replace", side_effect=fail_second_manifest):
                    if kind == "video":
                        with self.assertRaises(CliError):
                            manager.video(lease, 0)
                    else:
                        record = current.validation["sources"][0]
                        key = manager._source_key(record)
                        manager._build_proxy(lease, record, key, "review-proxy-" + "a" * 64, threading.Event())
                self.assertEqual(len(writes), 2)
                self.assertFalse(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4")))
                self.assertFalse(manager._paths)
                self.assertFalse(manager._auto)
                manager.close(session, opened["lease"])
                # Decisão 4 (phase 9): a árvore persiste ao fechar a página, mas sem derivado nem `.part` do job que falhou.
                self.assertEqual(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4")), [])
                self.assertEqual(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.part")), [])
                self.assertEqual(source.read_bytes(), source_before)
                store.close_all()

    def test_manifest_failure_does_not_delete_a_replaced_destination(self):
        """Rollback não remove arquivo que outro operador colocou no destino após a renomeação."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            current = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: current)
            store = SessionStore()
            session = store.open()
            opened = manager.open(session, current, "full", 0)
            lease = manager.get(session, opened["lease"])
            actual_replace = os.replace
            writes = []
            replaced = []
            payload = b"arquivo do operador"

            def replace_destination_before_error(src, dst, *args, **kwargs):
                """Troca o arquivo exclusivo antes de falhar a gravação do manifesto."""
                if Path(dst).name == ".manifest.json":
                    writes.append(1)
                    if len(writes) == 2:
                        destination = next((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))
                        outside = root / ".tmp" / "arquivo-operador"
                        outside.write_bytes(payload)
                        actual_replace(outside, destination)
                        replaced.append(destination)
                        raise OSError(errno.ENOSPC, "sem espaço")
                return actual_replace(src, dst, *args, **kwargs)

            with patch("editor.ui.review.os.replace", side_effect=replace_destination_before_error):
                with self.assertRaises(CliError):
                    manager.video(lease, 0)
            self.assertEqual(len(replaced), 1)
            self.assertEqual(replaced[0].read_bytes(), payload)
            # Decisão 4 (phase 9): fechar não apaga (antes `close` recusava o destino trocado); a limpeza recusa.
            manager.close(session, opened["lease"])
            self.assertEqual(replaced[0].read_bytes(), payload)
            with self.assertRaises(CliError):
                cleanup_review(root)
            self.assertEqual(replaced[0].read_bytes(), payload)
            store.close_all()

    def test_publication_does_not_adopt_a_replaced_temporary_file(self):
        """A identidade original do .part permanece obrigatória após o cálculo do hash."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            current = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: current)
            store = SessionStore()
            session = store.open()
            opened = manager.open(session, current, "full", 0)
            lease = manager.get(session, opened["lease"])
            actual_replace = os.replace
            from editor.integrity.hashes import sha256_file as actual_hash_file
            changed = []
            payload = b"arquivo substituto do operador"

            def replace_after_hash(path):
                """Troca apenas o .part depois de ler seus bytes e antes da publicação."""
                digest = actual_hash_file(path)
                outside = root / ".tmp" / "substituto"
                outside.write_bytes(payload)
                actual_replace(outside, path)
                changed.append(Path(path))
                return digest

            with patch("editor.ui.review.sha256_file", side_effect=replace_after_hash):
                with self.assertRaises(CliError):
                    manager.video(lease, 0)
            self.assertEqual(len(changed), 1)
            for path in changed:
                self.assertEqual(path.read_bytes(), payload)
            # Decisão 4 (phase 9): fechar não apaga (antes `close` recusava o arquivo trocado); a limpeza recusa.
            manager.close(session, opened["lease"])
            for path in changed:
                self.assertEqual(path.read_bytes(), payload)
            with self.assertRaises(CliError):
                cleanup_review(root)
            for path in changed:
                self.assertEqual(path.read_bytes(), payload)
            store.close_all()

    def test_manifest_failure_never_rolls_back_a_newly_declared_source(self):
        """O destino vira fonte enquanto ocorre ENOSPC; nem rollback nem stop o removem."""
        with ui_workdir() as root:
            original = simple_plan()
            self.install(root, original)
            current = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: current)
            store = SessionStore()
            session = store.open()
            opened = manager.open(session, current, "full", 0)
            lease = manager.get(session, opened["lease"])
            actual_replace = os.replace
            writes = []
            sources = []

            def declare_source_before_error(src, dst, *args, **kwargs):
                """Aponta plano real ao destino já criado e só então falha o manifesto."""
                if Path(dst).name == ".manifest.json":
                    writes.append(1)
                    if len(writes) == 2:
                        destination = next((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))
                        replacement = simple_plan()
                        replacement["sources"] = [{"id": "main", "kind": "video", "path": str(destination)}]
                        replacement["segments"] = replacement["segments"][:1]
                        replacement["segments"][0]["video"].update(in_s=0, out_s=1, fit="contain")
                        replacement["segments"][0]["audio"] = {"mode": "mute", "tracks": []}
                        self.write_plan(root, replacement)
                        sources.append((destination, destination.read_bytes()))
                        raise OSError(errno.ENOSPC, "sem espaço")
                return actual_replace(src, dst, *args, **kwargs)

            with patch("editor.ui.review.os.replace", side_effect=declare_source_before_error):
                with self.assertRaises(CliError):
                    manager.video(lease, 0)
            self.assertEqual(len(sources), 1)
            path, expected = sources[0]
            self.assertEqual(path.read_bytes(), expected)
            # Decisão 4 (phase 9): nem `close` nem `ui stop` mexem no cache (antes recusavam com PLAYBACK_FAILED por
            # tentarem apagá-lo); a fonte declarada fica intacta e a limpeza segue recusando a árvore que a contém.
            manager.close(session, opened["lease"])
            stopped, result = run_cli("ui", "stop", "--workdir", str(root), "--json")
            self.assertEqual((stopped.returncode, result["data"]["state"]), (0, "not_running"))
            self.assertEqual(path.read_bytes(), expected)
            with self.assertRaises(CliError):
                cleanup_review(root)
            self.assertEqual(path.read_bytes(), expected)
            store.close_all()

    def test_disk_pressure_evicts_only_inactive_lru_before_retry(self):
        """Uma falha ENOSPC na publicação libera a janela inativa e repete a operação."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                self.assertEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
                old = next(item[0] for item in harness.server.review._paths.values())
                real_rename = os.rename
                attempts = []
                def rename_with_full_disk(*args):
                    """Injeta uma falha apenas na fronteira do sistema de arquivos."""
                    attempts.append(1)
                    if len(attempts) == 1:
                        raise OSError(errno.ENOSPC, "sem espaço")
                    return real_rename(*args)
                with patch("editor.ui.review.os.rename", side_effect=rename_with_full_disk):
                    response = client.get(f"/api/review/video?lease={lease}&frame=125")
                self.assertEqual(response.status, 200, response.body)
                self.assertEqual(len(attempts), 2)
                self.assertFalse(old.exists())
                self.assertTrue((root / "sources" / "main.mp4").exists())

    # --- Phase 9, passo 6: descarte que tenta o próximo candidato, cessão de fonte que termina, A9 e janela de corrida ---

    @contextmanager
    def two_windows_with_the_older_one_ceded(self):
        """Duas janelas publicadas (a do quadro 0, mais antiga, e a do 125) e o plano mudado para usar a mais antiga
        como fonte, o que a protege no manifesto. Devolve `(root, manager, state, current, ceded, other, original)`;
        `current[0]` é o snapshot vigente, que o teste troca como a vigia do servidor faria."""
        with ui_workdir() as root:
            original = simple_plan()
            self.install(root, original)
            state = PlanState(root)
            current = [state._validate()]
            manager = ReviewManager(root, current=lambda: current[0])
            store = SessionStore()
            session = store.open()
            try:
                lease = manager.get(session, manager.open(session, current[0], "full", 0)["lease"])
                ceded, *_ = manager.video(lease, 0)
                other, *_ = manager.video(lease, 125)
                self.write_plan(root, plan_using_as_source(ceded))
                current[0] = state._validate()
                protect_validated_sources(root, current[0].validation["sources"])
                self.assertTrue(read_manifest(root)[ceded.name].get("protected"), "a cessão não foi registrada")
                yield root, manager, state, current, ceded, other, original
            finally:
                self.write_plan(root, original)
                store.close_all()

    def test_discard_skips_a_ceded_candidate_and_tries_the_next_one_instead_of_failing(self):
        """Registro da cessão que nunca expira: o derivado cedido como fonte não impede o descarte dos outros."""
        with self.two_windows_with_the_older_one_ceded() as (root, manager, state, current, ceded, other, original):
            content = ceded.read_bytes()
            self.assertTrue(manager._evict_inactive(), "o descarte desistiu no primeiro candidato recusado")
            self.assertFalse(other.exists(), "o candidato seguinte não foi descartado")
            self.assertEqual(ceded.read_bytes(), content, "o derivado cedido como fonte foi apagado")
            self.assertTrue(read_manifest(root)[ceded.name].get("protected"))
            self.assertFalse(manager._evict_inactive(), "sem mais candidato o descarte devolve falso, sem levantar")
            self.assertEqual(ceded.read_bytes(), content)

    def test_a_cession_ends_when_the_plan_stops_using_the_file_and_discard_and_cleanup_work_again(self):
        """Registro da cessão que nunca expira: a vigia, ao publicar o plano que não usa mais o arquivo, solta a proteção."""
        with self.two_windows_with_the_older_one_ceded() as (root, manager, state, current, ceded, other, original):
            self.write_plan(root, original)
            current[0] = state._validate()
            protect_validated_sources(root, current[0].validation["sources"])  # o que a vigia faz a cada versão
            self.assertNotIn("protected", read_manifest(root)[ceded.name], "a cessão continuou valendo")
            self.assertTrue(manager._evict_inactive())
            self.assertFalse(ceded.exists(), "o derivado que deixou de ser fonte não pôde ser descartado")
            cleanup_review(root)
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists(), "a limpeza continuou recusando a árvore")

    def test_cleanup_ignores_a_stale_cession_when_the_readable_plan_does_not_use_the_file(self):
        """`ui clean` com o servidor parado: a marca de cessão que ficou no manifesto não vale com o plano legível sem o arquivo."""
        with self.two_windows_with_the_older_one_ceded() as (root, manager, state, current, ceded, other, original):
            self.write_plan(root, original)  # offline: ninguém chamou a vigia, o manifesto ainda tem a marca
            self.assertTrue(read_manifest(root)[ceded.name].get("protected"))
            cleanup_review(root)
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())

    def test_a_cession_does_not_end_while_the_plan_cannot_be_read_or_still_uses_the_file(self):
        """Preservação: com o plano ilegível, ou que volta a usar o arquivo, a proteção fica e nada o apaga."""
        with self.two_windows_with_the_older_one_ceded() as (root, manager, state, current, ceded, other, original):
            content = ceded.read_bytes()
            # Fontes de uma versão validada que não usa o arquivo (a original), como a vigia as entregaria.
            unrelated = [{"path": str(root / "sources" / "main.mp4")}]
            (root / "plan.json").write_text("{", encoding="utf-8")
            protect_validated_sources(root, unrelated)
            self.assertTrue(read_manifest(root)[ceded.name].get("protected"), "a cessão terminou com o plano ilegível")
            with self.assertRaises(CliError):
                manager._retire_path(ceded)
            with self.assertRaises(CliError):
                cleanup_review(root)
            self.write_plan(root, plan_using_as_source(ceded))  # o plano legível volta a usar o arquivo
            protect_validated_sources(root, unrelated)
            self.assertTrue(read_manifest(root)[ceded.name].get("protected"), "o plano em disco ainda usa o arquivo")
            self.assertEqual(ceded.read_bytes(), content)

    def test_the_protected_mark_alone_blocks_the_deletion_when_the_plan_is_unreadable_and_the_version_does_not_use_the_file(self):
        """A última guarda de `_guard_unlink`: a marca no manifesto, quando nada mais prova que o arquivo é fonte.

        Plano ilegível (a conferência pelo plano em disco não vê fonte nenhuma), versão validada vigente que não usa o
        arquivo (nem ela nem o último snapshot o citam) e a marca ainda no manifesto: só a marca o protege.
        """
        with self.two_windows_with_the_older_one_ceded() as (root, manager, state, current, ceded, other, original):
            self.write_plan(root, original)
            current[0] = state._validate()  # versão validada que não usa o arquivo cedido
            (root / "plan.json").write_text("{", encoding="utf-8")
            content = ceded.read_bytes()
            self.assertTrue(read_manifest(root)[ceded.name].get("protected"))
            with self.assertRaises(CliError):
                manager._retire_path(ceded)
            manager._retired_paths.discard(ceded)
            self.assertEqual(ceded.read_bytes(), content, "a marca de cessão não protegeu o arquivo")
            self.assertTrue(read_manifest(root)[ceded.name].get("protected"), "a cessão terminou com o plano ilegível")
            self.assertTrue(manager._evict_inactive(), "o descarte devia seguir para o próximo candidato")
            self.assertFalse(other.exists())
            self.assertEqual(ceded.read_bytes(), content)

    def test_disk_full_after_the_allowed_discard_stops_with_the_safe_message_and_publishes_nothing(self):
        """A9: ENOSPC persistente depois de todo o descarte permitido: erro seguro, sem derivado parcial nem fonte alterada.

        Com `refused_first` o candidato mais antigo é recusado (alias físico fora do cache): o descarte tenta o próximo
        em vez de levantar, e o que não pode ser apagado fica intacto.
        """
        for refused_first in (False, True):
            with self.subTest(refused_first=refused_first), ui_workdir() as root:
                self.install(root, simple_plan())
                current = PlanState(root)._validate()
                manager = ReviewManager(root, current=lambda: current)
                store = SessionStore()
                session = store.open()
                source = root / "sources" / "main.mp4"
                source_before = source.read_bytes()
                alias = root / "sources" / "alias.mp4"
                try:
                    full = manager.get(session, manager.open(session, current, "full", 0)["lease"])
                    older, *_ = manager.video(full, 0)
                    newer, *_ = manager.video(full, 125)
                    older_bytes = older.read_bytes()
                    if refused_first:
                        os.link(older, alias)  # alias físico: nenhuma exclusão o alcança
                    lease = manager.get(session, manager.open(session, current, "1/4", 0)["lease"])
                    with patch("editor.ui.review.os.rename", side_effect=OSError(errno.ENOSPC, "sem espaço")):
                        with self.assertRaises(CliError) as caught:
                            manager.video(lease, 0)
                    self.assertEqual((caught.exception.code, caught.exception.message),
                                     ("PLAYBACK_FAILED", "Não há espaço suficiente para preparar a revisão."))
                    self.assertFalse(newer.exists(), "o descarte permitido não foi feito até o fim")
                    if refused_first:
                        self.assertEqual(older.read_bytes(), older_bytes, "o derivado com alias foi apagado")
                    else:
                        self.assertFalse(older.exists())
                    self.assertEqual([path for path in cache_files(root, ".mp4") if path != older], [],
                                     "um derivado parcial foi publicado")
                    wait_until(lambda: not cache_files(root, ".part"), message="o .part do job que falhou ficou no disco")
                    self.assertEqual(source.read_bytes(), source_before)
                finally:
                    if alias.exists():
                        alias.unlink()
                    store.close_all()

    def test_a_window_is_already_finishing_when_its_ffmpeg_slot_is_released(self):
        """Janela de corrida do checkpoint do passo 5: entre soltar a vaga e marcar `finishing` a fase seguia `encoding`
        com o FFmpeg já encerrado, e a pré-carga podia escolher esse job como vítima e jogar fora a janela pronta."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            current = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: current)
            store = SessionStore()
            session = store.open()
            phases = []
            real_release = ProcessSlots.release

            def watching_release(slots, kind, child):
                """Registra a fase do job no instante em que a vaga é devolvida (sem a trava do manager, como no produto)."""
                if kind.startswith("review-video-"):
                    phases.append(list(manager._phase.values()))
                return real_release(slots, kind, child)

            try:
                lease = manager.get(session, manager.open(session, current, "full", 0)["lease"])
                with patch.object(ProcessSlots, "release", watching_release):
                    manager.video(lease, 0)
            finally:
                store.close_all()
            self.assertEqual(phases, [["finishing"]], "a vaga foi devolvida com o job ainda marcado como encoding")

    def test_full_disk_during_preparation_does_not_publish_partial(self):
        """Erro de escrita no arquivo temporário é seguro e preserva a fonte."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                real_open = Path.open
                class FullDiskFile:
                    """Falha apenas na escrita do destino temporário, mantendo o arquivo real."""
                    def __init__(self, stream): self.stream = stream
                    def __enter__(self): return self
                    def __exit__(self, *args): self.stream.close()
                    def fileno(self): return self.stream.fileno()
                    def write(self, data): raise OSError(errno.ENOSPC, "sem espaço")
                def open_with_full_disk(path, mode="r", *args, **kwargs):
                    stream = real_open(path, mode, *args, **kwargs)
                    return FullDiskFile(stream) if path.suffix == ".part" and mode == "xb" and kwargs.get("buffering") == 0 else stream
                with patch.object(Path, "open", open_with_full_disk):
                    response = client.get(f"/api/review/video?lease={lease}&frame=0")
                self.assertEqual((response.status, response.code), (500, "PLAYBACK_FAILED"))
                self.assertFalse(harness.server.review._paths)
                self.assertTrue((root / "sources" / "main.mp4").exists())

    def test_altered_cached_bytes_are_not_served_as_valid(self):
        """Corrupção de mesmo tamanho não pode ser retornada como um cache válido."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"],
                                   "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                url = f"/api/review/video?lease={lease}&frame=0"
                original = client.get(url)
                self.assertEqual(original.status, 200)
                path = next((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))
                data = bytearray(path.read_bytes())
                original_stat = path.stat()
                data[-1] ^= 1
                path.write_bytes(data)
                os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
                result = client.get(url)
                self.assertTrue(result.status != 200 or result.body == original.body)

    def test_retained_video_is_reused_and_unauthorized_requests_are_refused(self):
        with ui_workdir() as root:
            self.install(root, simple_plan())
            artifacts = install_preserved_artifacts(root)
            with serving(root) as harness:
                client = harness.client()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"],
                                   "res": "1/4", "t": "0"}).encode()
                self.assertEqual(client.request("POST", "/api/review/open", body=body).status, 403)
                self.assertEqual(client.request("POST", "/api/review/open", body=body,
                                                headers=origin, cookie=False).status, 401)
                self.assertEqual(client.request("POST", "/api/review/open", body=body,
                                                headers={"Host": "evil.test", **origin}).status, 403)
                self.assertEqual(client.request("POST", "/api/review/open", body=body,
                                                headers={"Origin": "http://evil.test"}).status, 403)
                self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())
                opened = client.request("POST", "/api/review/open", body=body, headers=origin)
                self.assertEqual(opened.status, 200, opened.body)
                data = opened.json["data"]
                self.assertNotIn(str(root), opened.body.decode())
                url = f"/api/review/video?lease={data['lease']}&frame={data['first_frame']}"
                first = client.get(url)
                self.assertEqual(first.status, 200, first.body)
                self.assertIn(b"ftyp", first.body[:32])
                self.assertRegex(first.headers.get("x-editor-codec", ""), r"^avc1\.[0-9a-f]{6}$")
                second = client.get(url)
                self.assertEqual(second.body, first.body)
                self.assertEqual(second.headers["x-editor-cache"], "hit")
                stranger = harness.client()
                self.assertEqual(stranger.get(url).status, 401)
                self.assertEqual(client.get(url + "&path=../../full.mp4").status, 400)

                # Um MP4 com menos quadros, embora válido, não pode virar janela pronta.
                path = next((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))
                self.assertEqual(first.headers["x-editor-codec"], actual_codec(path, "v:0"))
                self.assertEqual(second.headers["x-editor-codec"], first.headers["x-editor-codec"])
                short = root / ".tmp" / "curto.mp4"
                subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1", "-c:v", "copy",
                                "-movflags", "+empty_moov+frag_keyframe+default_base_moof", "-y", str(short)],
                               check=True, capture_output=True, timeout=30)
                snapshot = harness.server.plan_state.require_snapshot()
                render = live.prepare_review_video(root, snapshot.document, snapshot.validation, 0,
                                                   int(first.headers["x-editor-end-frame"]), "1/4")
                with self.assertRaises(CliError):
                    ReviewManager._validate_video(short, render)
                short.unlink()

                # Duas páginas no mesmo cookie mantêm vínculos distintos e compartilham o mesmo arquivo.
                other = Client(harness.port)
                other.cookie = client.cookie
                other_open = other.request("POST", "/api/review/open", body=body, headers=origin).json["data"]
                self.assertNotEqual(data["lease"], other_open["lease"])
                closed = client.request("POST", "/api/review/close", headers=origin,
                                        body=json.dumps({"lease": data["lease"]}).encode())
                self.assertEqual(closed.status, 200)
                retained = other.get(f"/api/review/video?lease={other_open['lease']}&frame=0")
                self.assertEqual((retained.body, retained.headers["x-editor-cache"]), (first.body, "hit"))
                audio = other.get(f"/api/review/audio?lease={other_open['lease']}&t=0")
                self.assertEqual(audio.status, 200, audio.body)
                self.assertIn(b"ftyp", audio.body[:32])
                self.assertRegex(audio.headers.get("x-editor-codec", ""), r"^mp4a\.40\.[0-9]+$")
                self.assertIn("moof", [name for name, _ in top_level_boxes(audio.body)])
                self.assertGreater(int(audio.headers["x-editor-priming-samples"]), 0)
                self.assertEqual(audio.headers["x-editor-first-frame"], str(data["first_frame"]))
                audio_path = root / ".tmp" / "audio-verificado.mp4"
                audio_path.write_bytes(audio.body)
                self.assertEqual(probe(audio_path)["streams"][0]["codec_name"], "aac")
                self.assertEqual(audio.headers["x-editor-codec"], actual_codec(audio_path, "a:0"))
                stream = io.BytesIO(audio.body)
                initialization, received = read_audio_initialization(stream)
                self.assertEqual(received + stream.read(), audio.body)
                self.assertEqual(audio_codec(initialization), audio.headers["x-editor-codec"])
                audio_path.unlink()
                closed = other.request("POST", "/api/review/close", headers=origin,
                                       body=json.dumps({"lease": other_open["lease"]}).encode())
                self.assertEqual(closed.status, 200, closed.body)
                # Decisão 4 (phase 9): a última página fechou e a janela continua no cache persistente.
                self.assertEqual(len(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))), 1)
                for name, content in artifacts.items():
                    self.assertEqual((root / name).read_bytes(), content, name)

    def test_cleanup_refuses_a_hardlink_to_an_unrelated_file(self):
        """A árvore própria não pode apagar um alias físico de arquivo do operador."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                self.assertEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
                external = root / "preservado.txt"
                external.write_bytes(b"preservar")
                alias = root / ".tmp" / CACHE_DIRECTORY / ("a" * 32 + ".part")
                os.link(external, alias)
                with self.assertRaises(CliError):
                    cleanup_review(root)
                self.assertEqual(external.read_bytes(), b"preservar")
                alias.unlink()

    @unittest.skipUnless(os.name == "nt", "junction é um recurso do Windows")
    def test_cleanup_refuses_a_junction_in_the_review_tree(self):
        """Uma junção da área própria não pode redirecionar o descarte para outro trabalho."""
        with ui_workdir() as root, ui_workdir() as elsewhere:
            self.install(root, simple_plan())
            marker = elsewhere / ".tmp" / "preservar.txt"
            marker.write_bytes(b"preservar")
            junction = root / ".tmp" / CACHE_DIRECTORY
            make_directory_link(junction, elsewhere / ".tmp")
            try:
                with self.assertRaises(CliError):
                    cleanup_review(root)
                self.assertEqual(marker.read_bytes(), b"preservar")
            finally:
                remove_directory_link(junction)

    # --- Phase 9, passo 7: `ui clean` (A10 e A11) sobre o núcleo `clean_review_cache` ----------------------------------

    def test_clean_removes_only_the_own_cache_and_leaves_the_rest_of_the_work_untouched(self):
        """A10: com a interface parada só o conteúdo próprio de `.tmp/.review-cache` sai, e o relatório conta o que saiu."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            install_preserved_artifacts(root)
            (root / "proxy").mkdir()
            (root / "proxy" / "operador.mp4").write_bytes(b"proxy CLI preservado")
            (root / "full.mp4").write_bytes(b"export preservado")
            (root / ".tmp" / "preview-em-uso.tmp").write_bytes(b"outro arquivo de .tmp")
            with published_windows(root) as (manager, paths):
                published_bytes = sum(path.stat().st_size for path in paths)
            before = work_digest(root, skip=CACHE_SKIP)
            for expected in ("plan.json", "sources/main.mp4", "approval.json", "preview.mp4", "proxy/operador.mp4",
                             "full.mp4", ".tmp/preview-em-uso.tmp"):
                self.assertIn(expected, before)
            report = review_module.clean_review_cache(root)
            self.assertEqual(report, {"files": 2, "bytes": published_bytes, "preserved": 0})
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())
            self.assertEqual(work_digest(root, skip=CACHE_SKIP), before)

    def test_clean_without_a_cache_returns_nothing_and_creates_nothing(self):
        """A limpeza é idempotente: sem cache não há o que apagar, nada é criado e o trabalho fica igual."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            before = work_digest(root)
            self.assertIsNone(review_module.clean_review_cache(root))
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())
            self.assertEqual(work_digest(root), before)
            self.assertEqual(list((root / ".tmp").iterdir()), [])

    def test_clean_refuses_an_alias_a_subfolder_and_a_plan_source_without_deleting_anything(self):
        """A11: alias físico, subpasta e arquivo do cache usado como fonte do plano recusam a árvore inteira, como `unsafe`."""
        for case in ("alias_of_a_window", "unowned_alias", "subfolder", "plan_source"):
            with self.subTest(case), ui_workdir() as root:
                self.install(root, simple_plan())
                external = root / "preservado.txt"
                external.write_bytes(b"preservar")
                with published_windows(root) as (manager, paths):
                    cache = root / ".tmp" / CACHE_DIRECTORY
                    alias = None
                    if case == "alias_of_a_window":
                        alias = root / "sources" / "alias.mp4"
                        os.link(paths[0], alias)
                    elif case == "unowned_alias":
                        alias = cache / ("a" * 32 + ".part")
                        os.link(external, alias)
                    elif case == "subfolder":
                        (cache / "subpasta").mkdir()
                    else:
                        self.write_plan(root, plan_using_as_source(paths[0]))
                before = cache_snapshot(root)
                outside = work_digest(root, skip=CACHE_SKIP)
                try:
                    with self.assertRaises(review_module.CacheCleanRefused) as caught:
                        review_module.clean_review_cache(root)
                    self.assertEqual(caught.exception.reason, "unsafe")
                    self.assertEqual(cache_snapshot(root), before, "a recusa apagou algo do cache")
                    self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)
                    self.assertEqual(external.read_bytes(), b"preservar")
                finally:
                    if alias is not None:
                        alias.unlink()

    @unittest.skipUnless(os.name == "nt", "junction é um recurso do Windows")
    def test_clean_refuses_a_junction_at_the_cache_inside_it_or_above_it_and_touches_nothing_behind_it(self):
        """A11: junction no cache, dentro dele ou no `.tmp` acima nunca é seguida: recusa `unsafe` e o alvo fica intacto.

        O alvo é o cache VÁLIDO de outro trabalho (marcador, inventário e um derivado próprio com checksum e identidade
        registrados): é o que um atacante apontaria, porque tudo o que a limpeza confere por conteúdo passaria. Sem a recusa
        de reparse point a limpeza apagaria o derivado alheio; por isso o teste confere os bytes dele, o inventário e o resto.
        """
        for where in ("cache", "inside", "tmp"):
            with self.subTest(where), ui_workdir() as root, ui_workdir() as elsewhere:
                self.install(root, simple_plan())
                guarded = elsewhere / ".tmp" / "preservar.txt"
                guarded.write_bytes(b"preservar")
                foreign_cache = review_module._cache_directory(elsewhere)
                payload = b"derivado valido de outro trabalho"
                foreign = foreign_cache / ("c" * 32 + ".mp4")
                foreign.write_bytes(payload)
                review_module._record_owned(foreign, hashlib.sha256(payload).hexdigest(), {
                    "kind": "window", "key": "d" * 64, "codec": "avc1.64001f", "first": 0, "end": 125})
                foreign_before = cache_snapshot(elsewhere)
                self.assertEqual(set(foreign_before), {".owner", ".manifest.json", foreign.name})
                self.assertIn(foreign.name, json.loads(foreign_before[".manifest.json"]), "o inventário alheio devia ser válido")
                if where == "inside":
                    with published_windows(root):
                        pass
                    link = root / ".tmp" / CACHE_DIRECTORY / "alias"
                    target = foreign_cache
                elif where == "cache":
                    link = root / ".tmp" / CACHE_DIRECTORY
                    target = foreign_cache
                else:
                    shutil.rmtree(root / ".tmp")
                    link = root / ".tmp"
                    target = elsewhere / ".tmp"
                make_directory_link(link, target)
                try:
                    with self.assertRaises(review_module.CacheCleanRefused) as caught:
                        review_module.clean_review_cache(root)
                    self.assertEqual(caught.exception.reason, "unsafe")
                    self.assertEqual(foreign.read_bytes(), payload, "a limpeza apagou ou alterou o derivado do outro trabalho")
                    self.assertEqual(cache_snapshot(elsewhere), foreign_before)
                    self.assertEqual(guarded.read_bytes(), b"preservar")
                finally:
                    remove_directory_link(link)

    def test_clean_refuses_entries_without_a_proof_of_ownership_and_deletes_nothing(self):
        """A11: sem marcador próprio, com marcador alheio, arquivo fora do formato ou inventário inválido: `not_owned`."""
        for case in ("no_marker", "foreign_marker", "unknown_file", "invalid_manifest"):
            with self.subTest(case), ui_workdir() as root:
                self.install(root, simple_plan())
                with published_windows(root):
                    pass
                cache = root / ".tmp" / CACHE_DIRECTORY
                if case == "no_marker":
                    (cache / ".owner").unlink()
                elif case == "foreign_marker":
                    (cache / ".owner").write_bytes(b"outro programa\n")
                elif case == "unknown_file":
                    (cache / "notas-do-operador.txt").write_bytes(b"preservar")
                else:
                    (cache / ".manifest.json").write_text("{", encoding="utf-8")
                before = cache_snapshot(root)
                with self.assertRaises(review_module.CacheCleanRefused) as caught:
                    review_module.clean_review_cache(root)
                self.assertEqual(caught.exception.reason, "not_owned")
                self.assertEqual(cache_snapshot(root), before, "a recusa apagou algo do cache")

    def test_clean_preserves_quarantined_files_and_removes_the_rest_without_refusing_the_tree(self):
        """P17: arquivo em quarentena (identidade trocada ou sem entrada no manifesto) fica, conta como preservado e o resto sai.

        `cleanup_review` (estrito, da phase 8) segue recusando a árvore com esses arquivos: só o `ui clean` os tolera,
        porque sem isso um único arquivo em quarentena impediria a limpeza para sempre.
        """
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with published_windows(root) as (manager, (doubtful, other)):
                copy = root / ".tmp" / "copia-do-operador"
                copy.write_bytes(doubtful.read_bytes())
                os.replace(copy, doubtful)  # mesmos bytes, outra identidade: deixou de ser o arquivo que o job criou
                stranger = doubtful.parent / ("b" * 32 + ".mp4")
                stranger.write_bytes(b"sem entrada no manifesto")
                removable = other.stat().st_size
            kept = {doubtful.name: doubtful.read_bytes(), stranger.name: stranger.read_bytes()}
            outside = work_digest(root, skip=CACHE_SKIP)
            with self.assertRaises(CliError):
                cleanup_review(root)
            self.assertTrue(other.exists(), "o `cleanup_review` estrito apagou algo ao recusar")
            report = review_module.clean_review_cache(root)
            self.assertEqual(report, {"files": 1, "bytes": removable, "preserved": 2})
            self.assertFalse(other.exists())
            self.assertEqual({item.name: item.read_bytes() for item in doubtful.parent.iterdir() if item.is_file()},
                             {**kept, ".owner": review_module._MARKER})
            self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)
            # O cache que sobrou segue aceito: o próximo servidor publica uma janela nova sem recusa nem erro.
            with published_windows(root, frames=(0,)) as (manager, (fresh,)):
                self.assertTrue(fresh.is_file())
                self.assertNotIn(fresh.name, kept)
            self.assertEqual(doubtful.read_bytes(), kept[doubtful.name])
            self.assertEqual(stranger.read_bytes(), kept[stranger.name])

    def test_clean_removes_the_manifest_temporary_a_killed_server_left_behind(self):
        """O temporário `.manifest-*.tmp` do encerramento forçado é nosso pelo nome e não impede a limpeza (o estrito o recusa)."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with published_windows(root) as (manager, paths):
                leftover = paths[0].parent / ".manifest-abc123.tmp"
                leftover.write_bytes(b"{}")
            with self.assertRaises(CliError):
                cleanup_review(root)
            self.assertTrue(leftover.exists())
            report = review_module.clean_review_cache(root)
            self.assertEqual(report["files"], 3)
            self.assertEqual(report["preserved"], 0)
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())

    # --- Phase 11, passo 4: `ui clean` guarda as fontes de todo plano (A13, A14, A19) ---------------------------------

    @staticmethod
    def write_extra_plan(root, name, content):
        """Grava `plans/<nome>/plan.json` (documento JSON ou texto cru) e devolve a pasta do plano."""
        directory = root / "plans" / name
        directory.mkdir(parents=True)
        text = content if isinstance(content, str) else json.dumps(content)
        (directory / "plan.json").write_text(text, encoding="utf-8")
        return directory

    def test_clean_protects_a_cache_file_that_only_an_extra_plan_uses_as_source(self):
        """A13: arquivo do cache usado como fonte só por `plans/x/plan.json` (por caminho ou por alias físico) não é apagado."""
        for case in ("by_path", "by_alias"):
            with self.subTest(case), ui_workdir() as root:
                self.install(root, simple_plan())
                alias = None
                with published_windows(root) as (manager, paths):
                    cache = root / ".tmp" / CACHE_DIRECTORY
                    if case == "by_path":
                        self.write_extra_plan(root, "x", plan_using_as_source(paths[0]))
                    else:
                        alias = root / "sources" / "alias.mp4"
                        os.link(paths[0], alias)
                        self.write_extra_plan(root, "x", plan_using_as_source(alias))
                before = cache_snapshot(root)
                outside = work_digest(root, skip=CACHE_SKIP)
                try:
                    with self.assertRaises(review_module.CacheCleanRefused) as caught:
                        review_module.clean_review_cache(root)
                    self.assertEqual(caught.exception.reason, "unsafe")
                    self.assertEqual(cache_snapshot(root), before, "a recusa apagou algo do cache")
                    self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)
                finally:
                    if alias is not None:
                        alias.unlink()

    @staticmethod
    def plan_with_a_broken_source(path):
        """Plano que usa `path` (arquivo do cache) como fonte e declara outra fonte que não existe: fica ilegível."""
        document = plan_using_as_source(path)
        document["sources"].append({"id": "gone", "kind": "video", "path": "sources/nao-existe.mp4"})
        return document

    def test_clean_protects_a_cache_file_used_by_an_unreadable_extra_plan_with_a_broken_source(self):
        """S1: `plans/y` com uma fonte no cache e outra inexistente é ilegível, mas a fonte do cache continua protegida."""
        for where in ("plans_extra", "root"):
            with self.subTest(where), ui_workdir() as root:
                self.install(root, simple_plan())
                with published_windows(root) as (manager, paths):
                    if where == "plans_extra":
                        self.write_extra_plan(root, "y", self.plan_with_a_broken_source(paths[0]))
                    else:
                        self.write_plan(root, self.plan_with_a_broken_source(paths[0]))
                before = cache_snapshot(root)
                outside = work_digest(root, skip=CACHE_SKIP)
                with self.assertRaises(review_module.CacheCleanRefused) as caught:
                    review_module.clean_review_cache(root)
                self.assertEqual(caught.exception.reason, "unsafe")
                with self.assertRaises(CliError) as public:
                    ui_instance.clean_ui(root)
                self.assertEqual((public.exception.code, public.exception.exit_code), ("UI_CLEAN_UNSAFE", 5))
                self.assertNotIn(str(root), public.exception.message)
                self.assertEqual(cache_snapshot(root), before, "o ui clean apagou a fonte do cache")
                self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)

    def test_the_live_server_guard_keeps_a_cache_file_used_by_an_unreadable_extra_plan(self):
        """S1 no servidor vivo: `_retire_path` (descarte por teto e invalidação) recusa o arquivo que só o plano ilegível usa."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with published_windows(root) as (manager, (used, spare)):
                content = used.read_bytes()
                self.write_extra_plan(root, "y", self.plan_with_a_broken_source(used))
                with self.assertRaises(CliError):
                    manager._retire_path(used)
                manager._retired_paths.discard(used)
                self.assertEqual(used.read_bytes(), content, "o descarte apagou a fonte do plano ilegível")

    def test_the_live_server_guard_keeps_the_root_plan_sources_when_plans_is_unsafe(self):
        """R3: com `plans/` em junction ou com 101 planos a guarda ainda protege as fontes do `plan.json` da raiz (como na 2.2.1)."""
        for case in ("junction", "too_many"):
            if case == "junction" and os.name != "nt":
                continue
            with self.subTest(case), ui_workdir() as root:
                self.install(root, simple_plan())
                link = None
                with published_windows(root) as (manager, (used, spare)):
                    content = used.read_bytes()
                    self.write_plan(root, plan_using_as_source(used))  # a raiz, ainda não validada, usa o arquivo do cache
                    if case == "junction":
                        elsewhere = root / "elsewhere"
                        self.write_extra_plan(elsewhere, "a", simple_plan())
                        link = root / "plans"
                        make_directory_link(link, elsewhere / "plans")
                    else:
                        for number in range(101):
                            self.write_extra_plan(root, f"p{number:03d}", "{}")
                    try:
                        # A leitura de `plans/` recusa: nada é "conhecido" (a cessão não termina), mas a raiz é protegida.
                        self.assertIsNone(review_module._plan_sources_known(root))
                        self.assertEqual(review_module._plan_sources(root), (used,))
                        with self.assertRaises(CliError):
                            manager._retire_path(used)
                        manager._retired_paths.discard(used)
                        self.assertEqual(used.read_bytes(), content, "o descarte apagou a fonte da raiz")
                    finally:
                        if link is not None:
                            remove_directory_link(link)

    def test_clean_with_an_unreadable_extra_plan_keeps_the_unproven_deletes_the_proven_and_warns(self):
        """A14: `plans/y/plan.json` ilegível: o sem identidade provada fica, o provado sai e o envelope avisa o plano."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with published_windows(root) as (manager, (doubtful, other)):
                copy = root / ".tmp" / "copia-do-operador"
                copy.write_bytes(doubtful.read_bytes())
                os.replace(copy, doubtful)  # mesmos bytes, outra identidade: não se prova mais próprio
                removable = other.stat().st_size
            self.write_extra_plan(root, "y", "{não é json")
            kept = doubtful.read_bytes()
            outside = work_digest(root, skip=CACHE_SKIP)
            report = review_module.clean_review_cache(root)
            self.assertEqual(report, {"files": 1, "bytes": removable, "preserved": 1,
                                      "unreadable_plans": ["plans/y/plan.json"]})
            self.assertFalse(other.exists())
            self.assertEqual(doubtful.read_bytes(), kept)
            self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)

    def test_clean_names_an_unreadable_root_plan_and_omits_the_field_when_every_plan_reads(self):
        """O `plan.json` da raiz ilegível também entra em `unreadable_plans`; com todos legíveis o campo não existe."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            self.write_extra_plan(root, "x", simple_plan())
            with published_windows(root):
                pass
            self.assertNotIn("unreadable_plans", review_module.clean_review_cache(root))
            with published_windows(root):
                pass
            (root / "plan.json").write_text("[]", encoding="utf-8")
            report = review_module.clean_review_cache(root)
            self.assertEqual(report["unreadable_plans"], ["plan.json"])
            self.assertEqual(report["preserved"], 0)

    def refuse_unsafe_plans_folder(self, root, *, with_cache):
        """`clean_review_cache` recusa `unsafe` com `plans/` inseguro, com ou sem cache, sem apagar nada do trabalho."""
        before_cache = cache_snapshot(root) if with_cache else None
        outside = work_digest(root, skip=CACHE_SKIP)
        with self.assertRaises(review_module.CacheCleanRefused) as caught:
            review_module.clean_review_cache(root)
        self.assertEqual(caught.exception.reason, "plans_unsafe")
        if with_cache:
            self.assertEqual(cache_snapshot(root), before_cache, "a recusa apagou algo do cache")
        else:
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())
        self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)

    @unittest.skipUnless(os.name == "nt", "junction é um recurso do Windows")
    def test_clean_refuses_a_linked_plans_folder_or_plan_with_and_without_a_cache(self):
        """A19: `plans/` ou `plans/<nome>` como junction recusa `unsafe`, com e sem cache, sem apagar nem seguir o link."""
        for where in ("plans", "plan"):
            for with_cache in (True, False):
                with self.subTest(where=where, with_cache=with_cache), ui_workdir() as root:
                    self.install(root, simple_plan())
                    if with_cache:
                        with published_windows(root):
                            pass
                    real = root / "real"
                    self.write_extra_plan(real, "a", simple_plan())
                    if where == "plans":
                        link, target = root / "plans", real / "plans"
                    else:
                        (root / "plans").mkdir()
                        link, target = root / "plans" / "a", real / "plans" / "a"
                    make_directory_link(link, target)
                    try:
                        self.refuse_unsafe_plans_folder(root, with_cache=with_cache)
                        self.assertTrue((real / "plans" / "a" / "plan.json").is_file(), "o alvo do link foi tocado")
                    finally:
                        remove_directory_link(link)

    def test_clean_refuses_more_than_the_limit_of_plans_with_and_without_a_cache(self):
        """A19: 101 planos em `plans/` recusa `unsafe`, com e sem cache, sem apagar nada."""
        for with_cache in (True, False):
            with self.subTest(with_cache=with_cache), ui_workdir() as root:
                self.install(root, simple_plan())
                if with_cache:
                    with published_windows(root):
                        pass
                for number in range(101):
                    self.write_extra_plan(root, f"p{number:03d}", "{}")
                self.refuse_unsafe_plans_folder(root, with_cache=with_cache)

    def test_audio_initialization_rejects_truncated_and_oversized_boxes(self):
        """Entrada truncada ou inválida nunca produz um codec presumido."""
        for payload in (b"", b"\x00\x00\x00\x10ftyp", b"\x00\x20\x00\x00ftyp", b"\x00\x00\x00\x08moov"):
            with self.subTest(payload=payload), self.assertRaises(CliError):
                read_audio_initialization(io.BytesIO(payload))
        empty_init = b"\x00\x00\x00\x08ftyp\x00\x00\x00\x08moov"
        with self.assertRaises(CliError):
            audio_codec(empty_init)

    def test_rational_boundaries_and_silent_plan_are_exposed_without_rounding(self):
        """A janela usa 30000/1001 e o cliente não espera uma trilha de áudio ausente."""
        with ui_workdir() as root:
            create_ntsc_source(root / "sources" / "main.mp4")
            document = simple_plan()
            for segment in document["segments"]:
                segment["audio"] = {"mode": "mute", "tracks": []}
            self.write_plan(root, document)
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "5"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                data = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]
                self.assertEqual((data["rate_num"], data["rate_den"], data["first_frame"], data["audio"]),
                                 (30000, 1001, 149, False))
                video = client.get(f"/api/review/video?lease={data['lease']}&frame=149")
                self.assertEqual(video.status, 200, video.body)
                self.assertEqual((video.headers["x-editor-first-frame"], video.headers["x-editor-rate"]),
                                 ("149", "30000/1001"))
                self.assertEqual(client.get(f"/api/review/audio?lease={data['lease']}&t=5").status, 204)

    def test_last_single_frame_window_of_ntsc_timeline_is_playable(self):
        """Uma montagem de 15 s a 30000/1001 termina com uma janela real de um quadro."""
        with ui_workdir() as root:
            create_ntsc_source(root / "sources" / "main.mp4")
            document = simple_plan()
            template = document["segments"][0]
            document["segments"] = []
            for start in (0, 10, 20):
                item = json.loads(json.dumps(template))
                item["video"].update(in_s=start, out_s=start + 5)
                item["audio"]["tracks"][0].update(in_s=start, out_s=start + 5)
                document["segments"].append(item)
            self.write_plan(root, document)
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"],
                                   "res": "1/4", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                url = f"/api/review/video?lease={lease}&frame=449"
                video = client.get(url)
                self.assertEqual(video.status, 200, video.body)
                self.assertEqual((video.headers["x-editor-first-frame"], video.headers["x-editor-end-frame"],
                                  video.headers["x-editor-rate"]), ("449", "450", "30000/1001"))
                self.assertIn(b"ftyp", video.body[:32])
                reused = client.get(url)
                self.assertEqual((reused.status, reused.headers["x-editor-cache"], reused.body),
                                 (200, "hit", video.body))
                # Outro MP4 real, também de um quadro, não pode passar com duração/taxa de 25 fps.
                snapshot = harness.server.plan_state.require_snapshot()
                render = live.prepare_review_video(root, snapshot.document, snapshot.validation, 449, 1, "1/4")
                valid = root / ".tmp" / "singleton-valido.mp4"
                valid.write_bytes(video.body)
                probe = live.process.run_tool

                def probe_with_inconsistent_duration(tool, arguments, *, timeout_seconds):
                    """Corrompe só a duração informada pelo FFprobe real, mantendo a taxa média."""
                    result = probe(tool, arguments, timeout_seconds=timeout_seconds)
                    payload = json.loads(result.stdout)
                    frame = payload["frames"][0]
                    duration = frame.get("duration", frame.get("pkt_duration"))
                    frame["duration"] = int(duration) + 10
                    result.stdout = json.dumps(payload)
                    return result

                with patch("editor.ui.review.process.run_tool", side_effect=probe_with_inconsistent_duration):
                    with self.assertRaises(CliError):
                        ReviewManager._validate_video(valid, render)
                wrong = root / ".tmp" / "singleton-taxa-errada.mp4"
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                                f"color=size={render.width}x{render.height}:rate=25", "-frames:v", "1",
                                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags",
                                "+empty_moov+frag_keyframe+default_base_moof", "-y", str(wrong)],
                               check=True, capture_output=True, timeout=30)
                with self.assertRaises(CliError):
                    ReviewManager._validate_video(wrong, render)


class CachePublicationTests(UiTestCase):
    """Phase 14, passo 1a (A7 a A10): publicar um derivado do cache nunca dá dois nomes ao mesmo arquivo.

    A queda no meio da publicação (o `taskkill /F` do `ui stop` não roda os `finally`) deixava `.part` e destino com 2 links:
    a reabertura os pulava e o `ui clean` os recusava como alias. Hoje a publicação renomeia o `.part`.
    """

    def test_a7_publication_leaves_one_link_and_no_part(self):
        """A7: publicação concluída; o derivado tem 1 link e não resta `.part` (e nenhum `os.link` é chamado)."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            with patch("editor.ui.review.os.link", side_effect=AssertionError("a publicação criou um segundo link")):
                with published_windows(root) as (manager, paths):
                    self.assertEqual(len(paths), 2)
                    for path in paths:
                        self.assertEqual(path.stat().st_nlink, 1, path.name)
            self.assertEqual(cache_files(root, ".part"), [])
            self.assertEqual(sorted(cache_files(root, ".mp4")), sorted(paths))

    def test_a8_a_crash_inside_the_publication_leaves_a_cache_that_reopens_and_cleans(self):
        """A8: queda na publicação; a reabertura descarta o que sobrou e o `ui clean` seguinte apaga o cache sem `UI_CLEAN_UNSAFE`.

        A queda é simulada como o encerramento forçado a faz: o registro do destino falha e nenhuma limpeza de `finally` ou
        de rollback roda (`_unlink_created` vira no-op), deixando no disco o estado exato do instante da queda.
        """
        with ui_workdir() as root:
            self.install(root, simple_plan())
            snapshot = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: snapshot)
            store = SessionStore()
            real_record = review_module._record_owned

            def crash_when_recording_the_destination(path, digest, meta=None, **options):
                """O `.part` é registrado normalmente; o registro do destino publicado é o ponto da queda."""
                if meta:
                    raise OSError(errno.EIO, "queda simulada")
                return real_record(path, digest, meta, **options)

            try:
                session = store.open()
                lease = manager.get(session, manager.open(session, snapshot, "1/4", 0)["lease"])
                with patch("editor.ui.review._record_owned", side_effect=crash_when_recording_the_destination), \
                        patch.object(ReviewManager, "_unlink_created", lambda *args, **options: None):
                    with self.assertRaises((CliError, OSError)):
                        manager.video(lease, 0)
            finally:
                manager.shutdown()
                store.close_all()
            leftover = [item.name for item in (root / ".tmp" / CACHE_DIRECTORY).iterdir()
                        if item.suffix in (".part", ".mp4")]
            self.assertTrue(leftover, "a queda simulada não deixou o estado da publicação interrompida")
            reopened = ReviewManager(root, current=lambda: snapshot)
            try:
                self.assertEqual(cache_files(root, ".part"), [], "a reabertura não descartou o .part solto")
                self.assertEqual(cache_files(root, ".mp4"), [], "a reabertura deixou o derivado sem registro")
                self.assertFalse(reopened._paths)
            finally:
                reopened.shutdown()
            report = review_module.clean_review_cache(root)
            self.assertEqual(report["preserved"], 0)
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())

    def test_a9_an_existing_or_read_destination_is_never_replaced(self):
        """A9: com o destino já publicado, ou aberto por um leitor, outra publicação falha e o destino segue como estava."""
        for reading in (False, True):
            with self.subTest(reading=reading), ui_workdir() as root:
                self.install(root, simple_plan())
                manager = ReviewManager(root, current=lambda: PlanState(root)._validate())
                try:
                    cache = review_module._cache_directory(root)
                    temporary = cache / ("c" * 32 + ".part")
                    temporary.write_bytes(b"novo")
                    identity = temporary.stat()
                    destination = temporary.with_suffix(".mp4")
                    destination.write_bytes(b"ja publicado")
                    handle = open(destination, "rb") if reading else contextlib.nullcontext()
                    with handle:
                        with self.assertRaises(OSError):
                            manager._publish_owned(temporary, "0" * 64, identity, {"kind": "window"})
                    self.assertEqual(destination.read_bytes(), b"ja publicado")
                    self.assertEqual(temporary.read_bytes(), b"novo")
                finally:
                    manager.shutdown()

    def test_a10_clean_refuses_a_hardlink_between_the_cache_and_an_external_file(self):
        """A10: hardlink entre o cache e arquivo externo (nos dois sentidos); `ui clean` responde `UI_CLEAN_UNSAFE` e nada é apagado."""
        for case in ("cache_file_linked_outside", "external_linked_inside"):
            with self.subTest(case), ui_workdir() as root:
                self.install(root, simple_plan())
                external = root / "preservado.txt"
                external.write_bytes(b"preservar")
                with published_windows(root) as (manager, paths):
                    if case == "cache_file_linked_outside":
                        alias = root / "preservado.mp4"
                        os.link(paths[0], alias)
                    else:
                        alias = review_module._cache_directory(root) / ("a" * 32 + ".part")
                        os.link(external, alias)
                before = cache_snapshot(root)
                outside = work_digest(root, skip=CACHE_SKIP)
                try:
                    with self.assertRaises(CliError) as public:
                        ui_instance.clean_ui(root)
                    self.assertEqual((public.exception.code, public.exception.exit_code), ("UI_CLEAN_UNSAFE", 5))
                    self.assertEqual(cache_snapshot(root), before, "a recusa apagou algo do cache")
                    self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)
                    self.assertEqual(external.read_bytes(), b"preservar")
                finally:
                    alias.unlink()


class ProcessReservationTests(UiTestCase):
    """O teto protege processos reais até quando pedidos chegam simultaneamente."""

    def test_three_processes_are_reserved_before_spawn_and_a_fourth_is_refused(self):
        slots = ProcessSlots()
        arguments = ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                     "testsrc2=size=64x64:rate=25", "-f", "rawvideo", "pipe:1"]
        children = []
        barrier = threading.Barrier(5)
        failures = []

        def start(index):
            """Disputa uma vaga com os outros pedidos sem criar processo antes da reserva."""
            barrier.wait()
            try:
                children.append(slots.start("review-video-" + f"{index:064x}", arguments))
            except CliError:
                failures.append(index)

        threads = [threading.Thread(target=start, args=(index,)) for index in range(4)]
        try:
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(timeout=10)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertEqual((len(children), len(failures)), (3, 1))
            self.assertTrue(all(child.poll() is None for child in children))
        finally:
            slots.terminate_all()
            for child in children:
                finalize_process(child)

    def test_foreground_reaps_secondary_before_starting_fourth(self):
        """O cursor toma a vaga do secundário sem ultrapassar três processos reais."""
        slots = ProcessSlots()
        arguments = ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                     "testsrc2=size=64x64:rate=25", "-f", "rawvideo", "pipe:1"]
        children = []
        try:
            children.append(slots.start("stream", arguments))
            children.append(slots.start("source", arguments))
            secondary = slots.start("review-proxy-" + "a" * 64, arguments, secondary=True)
            children.append(secondary)
            self.assertTrue(all(child.poll() is None for child in children))
            foreground = slots.start("frame", arguments)
            children.append(foreground)
            self.assertIsNotNone(secondary.poll())
            self.assertEqual(sum(child.poll() is None for child in children), 3)
        finally:
            slots.terminate_all()
            for child in children:
                finalize_process(child)

    def test_refusal_without_a_slot_is_busy_with_the_public_error_and_any_release_wakes_the_waiter(self):
        """A falta de vaga mantém o erro público dos tipos legados, mas quem sabe esperar a distingue e é acordado."""
        slots = ProcessSlots()
        blockers = occupy_slots(slots, ("stream", "source", "frame"))
        try:
            with self.assertRaises(playback.SlotsBusy) as refused:
                slots.start("review-video-" + "b" * 64, BLOCKER_ARGUMENTS, secondary=True)
            error = refused.exception
            self.assertIsInstance(error, CliError)
            self.assertEqual((error.code, error.message), ("PLAYBACK_FAILED", "Não foi possível reproduzir este trecho."))
            # Sem mudança de estado a espera só termina pelo prazo.
            began = time.monotonic()
            slots.wait_change(error.version, 0.2)
            self.assertGreaterEqual(time.monotonic() - began, 0.15)
            woke = threading.Event()
            waiter = threading.Thread(target=lambda: (slots.wait_change(error.version, 20), woke.set()))
            waiter.start()
            self.assertFalse(woke.wait(0.3), "o waiter acordou sem nenhuma mudança de vaga")
            free_slot(slots, "frame", blockers.pop("frame"))
            self.assertTrue(woke.wait(5), "liberar uma vaga não acordou quem espera")
            waiter.join(timeout=5)
            # Cancelar e rebaixar também são mudanças que quem espera precisa reconferir.
            for change in (lambda: slots.cancel("review-video-" + "c" * 64),
                           lambda: slots.demote("stream")):
                version = slots.version
                change()
                self.assertNotEqual(slots.version, version)
            # A recusa por duplicidade de tipo segue sendo erro comum, não fila.
            with self.assertRaises(CliError) as duplicate:
                slots.start("stream", BLOCKER_ARGUMENTS)
            self.assertNotIsInstance(duplicate.exception, playback.SlotsBusy)
        finally:
            slots.terminate_all()
            free_all(slots, blockers)

    def test_the_cursor_prefers_a_secondary_that_already_ended_over_a_live_one(self):
        """Abandonado e encerrado sai antes de um preparo de fundo vivo; o fundo vivo não paga pelo abandono."""
        for round_ in range(6):
            with self.subTest(round=round_):
                slots = ProcessSlots()
                names = {"stream": "stream", "dead": f"review-video-{round_:064x}", "live": f"review-proxy-{round_:064x}"}
                processes = {}
                try:
                    processes["stream"] = slots.start(names["stream"], BLOCKER_ARGUMENTS)
                    processes["dead"] = slots.start(names["dead"], BLOCKER_ARGUMENTS, secondary=True)
                    processes["live"] = slots.start(names["live"], BLOCKER_ARGUMENTS, secondary=True)
                    playback.kill_process(processes["dead"])
                    wait_until(lambda: processes["dead"].poll() is not None, message="o secundário não encerrou")
                    processes["frame"] = slots.start("frame", BLOCKER_ARGUMENTS)
                    self.assertIsNone(processes["live"].poll(), "o cursor recolheu o preparo vivo e deixou a vaga morta")
                    self.assertEqual(sorted(slot_kinds_of(slots)), sorted([names["stream"], names["live"], "frame"]))
                finally:
                    slots.terminate_all()
                    for process in processes.values():
                        finalize_process(process)

    def test_the_cursor_reaps_a_demoted_job_and_flags_it_as_preempted(self):
        """O recolhido pelo cursor é marcado, para o dono voltar à fila em vez de falhar; substituição não é preempção."""
        slots = ProcessSlots()
        blockers = {}
        try:
            blockers["stream"] = slots.start("stream", BLOCKER_ARGUMENTS)
            blockers["source"] = slots.start("source", BLOCKER_ARGUMENTS)
            abandoned = "review-video-" + "d" * 64
            blockers[abandoned] = slots.start(abandoned, BLOCKER_ARGUMENTS)
            with self.assertRaises(playback.SlotsBusy):
                slots.start("frame", BLOCKER_ARGUMENTS)
            slots.demote(abandoned)
            blockers["frame"] = slots.start("frame", BLOCKER_ARGUMENTS)
            self.assertIsNotNone(blockers[abandoned].poll())
            self.assertTrue(slots.was_preempted(blockers[abandoned]))
            self.assertFalse(slots.was_preempted(blockers["stream"]))
            self.assertFalse(slots.was_preempted(blockers["frame"]))
            replaced = slots.start("stream", BLOCKER_ARGUMENTS, replace=True)
            blockers["stream-novo"] = replaced
            self.assertFalse(slots.was_preempted(blockers["stream"]))
        finally:
            slots.terminate_all()
            for process in blockers.values():
                finalize_process(process)


class ReviewStopTests(BigSourceTestCase):
    """O stop real encerra a árvore de processos e remove somente os derivados próprios."""

    def test_http_cursor_preempts_ahead_at_three_real_process_limit(self):
        """Dois streams e antecipação ocupam as vagas; o cursor recolhe o secundário antes do spawn."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                request = json.dumps({"plan_sha256": plan["plan_sha256"],
                                      "sources_fingerprint": plan["sources_fingerprint"], "res": "full", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                token = client.request("POST", "/api/review/open", body=request, headers=origin).json["data"]["lease"]
                session = harness.server.review._leases[token].session
                sockets = [open_slow_stream(harness, client, "/api/stream?t=0&res=full"),
                           open_slow_stream(harness, client, "/api/source/stream?source_id=main&t=0&res=full")]
                responses = []
                thread = None
                try:
                    def running(kinds):
                        """Lê processos reais sob a mesma trava que protege as vagas."""
                        with session.slots._lock:
                            return all(kind in session.slots._by_kind and
                                       session.slots._by_kind[kind].poll() is None for kind in kinds)
                    wait_until(lambda: running(("stream", "source")), message="streams não ocuparam duas vagas")
                    thread = threading.Thread(target=lambda: responses.append(client.get(
                        f"/api/review/video?lease={token}&frame=125&priority=ahead")))
                    thread.start()
                    def secondary():
                        """Obtém o FFmpeg da antecipação apenas enquanto as três vagas estão ocupadas."""
                        with session.slots._lock:
                            if len(session.slots._by_kind) != 3:
                                return None
                            return next((child for kind, child in session.slots._by_kind.items()
                                         if kind.startswith("review-video-") and child.poll() is None), None)
                    old = wait_until(secondary, message="antecipação não ocupou a terceira vaga")
                    original_popen = subprocess.Popen
                    observations = []
                    def observe_popen(command, *args, **kwargs):
                        """Instrumenta a fronteira do SO, sem substituir o processo nem o controle do projeto."""
                        if Path(str(command[0])).name.lower() in ("ffmpeg", "ffmpeg.exe"):
                            observations.append((old.poll(), sum(child.poll() is None for child in session.slots._by_kind.values())))
                        return original_popen(command, *args, **kwargs)
                    with patch("editor.ui.playback.subprocess.Popen", side_effect=observe_popen):
                        frame = client.get("/api/frame?t=1&res=1/4")
                    self.assertEqual(frame.status, 200, frame.body)
                    self.assertTrue(observations, "o quarto pedido não iniciou FFmpeg")
                    self.assertTrue(all(status is not None and count <= 2 for status, count in observations))
                    self.assertTrue(running(("stream", "source")))
                    thread.join(timeout=30)
                    self.assertFalse(thread.is_alive())
                    # Phase 9, decisão 7 e A4: a antecipação recolhida pelo cursor volta à fila e é entregue
                    # quando o quadro devolve a vaga, em vez de virar o erro de preparo da fase 8.
                    self.assertEqual(responses[0].status, 200, responses[0].body)
                finally:
                    for connection in sockets:
                        connection.close()
                    if thread is not None:
                        thread.join(timeout=30)

    def test_last_page_cancels_inflight_video_before_publication(self):
        """Fechar o único vínculo mata o encoder em andamento e não publica a saída parcial."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "full", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                session = harness.server.review._leases[lease].session
                responses = []
                thread = threading.Thread(target=lambda: responses.append(
                    client.get(f"/api/review/video?lease={lease}&frame=0")))
                thread.start()

                def active_process():
                    """Encontra o processo real ainda ocupado com esta janela."""
                    with session.slots._lock:
                        return next((child for kind, child in session.slots._by_kind.items()
                                     if kind.startswith("review-video-") and child.poll() is None), None)

                child = wait_until(active_process, message="render não iniciou")
                closed = client.request("POST", "/api/review/close", headers=origin,
                                        body=json.dumps({"lease": lease}).encode())
                self.assertEqual(closed.status, 200, closed.body)
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive())
                self.assertIsNotNone(child.poll())
                # Decisão 4 (phase 9): a árvore persiste, mas a janela cancelada não deixa derivado nem `.part`.
                self.assertEqual(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4")), [])
                self.assertEqual(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.part")), [])
                self.assertFalse(harness.server.review._paths)
                self.assertNotEqual(responses[0].status, 200)

    def test_changed_plan_cannot_publish_an_inflight_window(self):
        """O resultado que terminou depois da edição não volta ao cache da revisão."""
        with ui_workdir() as root:
            document = self.big_plan()
            self.install(root, document, names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                request = json.dumps({"plan_sha256": plan["plan_sha256"],
                                      "sources_fingerprint": plan["sources_fingerprint"], "res": "full", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                token = client.request("POST", "/api/review/open", body=request, headers=origin).json["data"]["lease"]
                session = harness.server.review._leases[token].session
                responses = []

                def fetch():
                    """Guarda a resposta ou, com a entrega progressiva, a interrupção dela (o cursor já recebeu o início)."""
                    try:
                        responses.append(client.get(f"/api/review/video?lease={token}&frame=0"))
                    except INTERRUPTED as error:
                        responses.append(error)

                thread = threading.Thread(target=fetch)
                thread.start()
                def running():
                    """Observa o FFmpeg real enquanto a janela ainda é composta."""
                    with session.slots._lock:
                        return any(kind.startswith("review-video-") and child.poll() is None
                                   for kind, child in session.slots._by_kind.items())
                wait_until(running, message="render não iniciou")
                (root / "plan.json").write_text("{", encoding="utf-8")
                try:
                    thread.join(timeout=30)
                    self.assertFalse(thread.is_alive())
                    # Phase 9, passo 4: a janela do cursor sai enquanto é codificada, então o resultado que não pode
                    # ser publicado chega como resposta interrompida (sem terminador) em vez de um erro em JSON.
                    self.assertTrue(isinstance(responses[0], INTERRUPTED) or responses[0].status != 200, responses[0])
                    self.assertFalse(harness.server.review._paths)
                    # Nem índice, nem arquivo: nada de `.mp4` fica no cache (um vazamento sem índice serviria depois).
                    self.assertEqual(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4")), [])
                finally:
                    self.write_plan(root, document)

    def test_cancel_ahead_preserves_job_adopted_by_another_page(self):
        """O pedido do cursor promove a antecipação compartilhada antes do cancelamento."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                first_client = harness.client()
                second_client = Client(harness.port)
                second_client.cookie = first_client.cookie
                plan = first_client.get("/api/state").json["data"]["plan"]
                request = json.dumps({"plan_sha256": plan["plan_sha256"],
                                      "sources_fingerprint": plan["sources_fingerprint"], "res": "full", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                a = first_client.request("POST", "/api/review/open", body=request, headers=origin).json["data"]["lease"]
                b = second_client.request("POST", "/api/review/open", body=request, headers=origin).json["data"]["lease"]
                responses = []
                ahead = threading.Thread(target=lambda: first_client.get(
                    f"/api/review/video?lease={a}&frame=125&priority=ahead"))
                ahead.start()
                def has_user(token, priority):
                    """Observa adoção do job real sob a trava do manager."""
                    with harness.server.review._lock:
                        return any(users.get(token) == priority for users in harness.server.review._job_users.values())
                wait_until(lambda: has_user(a, "ahead"))
                foreground = threading.Thread(target=lambda: responses.append(second_client.get(
                    f"/api/review/video?lease={b}&frame=125&priority=foreground")))
                foreground.start()
                wait_until(lambda: has_user(b, "foreground"))
                cancel = json.dumps({"lease": a, "frame": "125"}).encode()
                self.assertEqual(first_client.request("POST", "/api/review/cancel", body=cancel, headers=origin).status, 200)
                foreground.join(timeout=30)
                ahead.join(timeout=30)
                self.assertFalse(foreground.is_alive() or ahead.is_alive())
                self.assertEqual(responses[0].status, 200, responses[0].body)

    def test_cancel_ahead_without_adopter_stops_the_encoder(self):
        """Uma busca abandona a janela secundária que nenhuma página adotou."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                plan = client.get("/api/state").json["data"]["plan"]
                request = json.dumps({"plan_sha256": plan["plan_sha256"],
                                      "sources_fingerprint": plan["sources_fingerprint"], "res": "full", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                token = client.request("POST", "/api/review/open", body=request, headers=origin).json["data"]["lease"]
                session = harness.server.review._leases[token].session
                responses = []
                thread = threading.Thread(target=lambda: responses.append(client.get(
                    f"/api/review/video?lease={token}&frame=125&priority=ahead")))
                thread.start()
                def active_process():
                    """Observa o encoder real enquanto há preparação secundária."""
                    with session.slots._lock:
                        return next((child for kind, child in session.slots._by_kind.items()
                                     if kind.startswith("review-video-") and child.poll() is None), None)
                child = wait_until(active_process, message="antecipação não iniciou")
                cancel = json.dumps({"lease": token, "frame": "125"}).encode()
                self.assertEqual(client.request("POST", "/api/review/cancel", body=cancel, headers=origin).status, 200)
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive())
                self.assertIsNotNone(child.poll())
                self.assertNotEqual(responses[0].status, 200)
                self.assertFalse(harness.server.review._paths)

    def test_closing_one_page_does_not_cancel_a_shared_render(self):
        """As duas páginas recebem a mesma janela enquanto estado e seleção continuam acessíveis."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                other = Client(harness.port)
                other.cookie = client.cookie
                plan = client.get("/api/state").json["data"]["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"],
                                   "sources_fingerprint": plan["sources_fingerprint"], "res": "full", "t": "0"}).encode()
                origin = {"Origin": f"http://127.0.0.1:{harness.port}"}
                first = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                second = other.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                responses = []
                thread = threading.Thread(target=lambda: responses.append(
                    client.get(f"/api/review/video?lease={first}&frame=0")))
                thread.start()
                session = harness.server.review._leases[first].session

                def rendering():
                    """Observa o processo real reservado, sem substituir o manager ou o encoder."""
                    with session.slots._lock:
                        return any(kind.startswith("review-video-") and child.poll() is None
                                   for kind, child in session.slots._by_kind.items())

                wait_until(rendering, message="render compartilhado não iniciou")
                self.assertEqual(client.get("/api/state").status, 200)
                self.assertEqual(client.get("/api/selection?start=0&end=1").status, 200)
                self.assertTrue(rendering(), "o render terminou antes de verificar a aprovação")
                approval = json.dumps({"plan_sha256": plan["plan_sha256"],
                                       "sources_fingerprint": plan["sources_fingerprint"]}).encode()
                self.assertEqual(client.request("POST", "/api/approve", body=approval, headers=origin).status, 200)
                closed = client.request("POST", "/api/review/close", headers=origin,
                                        body=json.dumps({"lease": first}).encode())
                self.assertEqual(closed.status, 200)
                retained = other.get(f"/api/review/video?lease={second}&frame=0")
                self.assertEqual(retained.status, 200, retained.body)
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive())
                self.assertEqual(other.get(f"/api/review/video?lease={second}&frame=0").headers["x-editor-cache"], "hit")

    # --- A4: falta de vaga, pedido abandonado e prioridade do cursor (HTTP e FFmpeg reais) ---

    def test_ahead_window_without_a_free_slot_waits_in_the_queue_instead_of_failing(self):
        """Sem vaga, a janela adiantada espera na fila sem erro e é atendida quando uma vaga é liberada."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, _ = open_review(harness, client)
                blockers = occupy_slots(session.slots, ("stream", "source", "frame"))
                responses = []
                thread = threading.Thread(target=lambda: responses.append(
                    client.get(f"/api/review/video?lease={token}&frame=125&priority=ahead")))
                thread.start()
                try:
                    thread.join(timeout=1.5)
                    self.assertTrue(thread.is_alive(),
                                    f"a janela sem vaga terminou em vez de esperar: {responses and responses[0].status}")
                    self.assertTrue(harness.server.review._jobs, "a janela não ficou registrada na fila")
                    self.assertEqual(review_children(session), [])
                    free_slot(session.slots, "frame", blockers.pop("frame"))
                    thread.join(timeout=30)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(responses[0].status, 200, responses[0].body)
                    self.assertEqual(responses[0].headers["x-editor-cache"], "miss")
                finally:
                    free_all(session.slots, blockers)
                    thread.join(timeout=30)

    def test_queued_ahead_window_is_dropped_when_the_page_cancels_it(self):
        """A janela que ainda espera vaga sai da fila com o cancelamento da página e nunca inicia FFmpeg."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client)
                blockers = occupy_slots(session.slots, ("stream", "source", "frame"))
                responses = []
                thread = threading.Thread(target=lambda: responses.append(
                    client.get(f"/api/review/video?lease={token}&frame=125&priority=ahead")))
                thread.start()
                try:
                    thread.join(timeout=1.5)
                    self.assertTrue(thread.is_alive(), "a janela sem vaga não esperou na fila")
                    cancel = json.dumps({"lease": token, "frame": "125"}).encode()
                    self.assertEqual(client.request("POST", "/api/review/cancel", body=cancel, headers=origin).status, 200)
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive(), "a janela cancelada continuou esperando vaga")
                    free_slot(session.slots, "frame", blockers.pop("frame"))
                    time.sleep(1.0)
                    self.assertEqual(review_children(session), [])
                    self.assertFalse(harness.server.review._jobs)
                    self.assertFalse(harness.server.review._paths)
                finally:
                    free_all(session.slots, blockers)
                    thread.join(timeout=30)

    def test_the_cursor_window_waits_for_the_slot_before_any_queued_background_window(self):
        """Com uma só vaga livre e fundo e cursor esperando, o cursor a recebe; o fundo só entra depois."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, _ = open_review(harness, client)
                blockers = occupy_slots(session.slots, ("stream", "source", "frame"))
                responses = {}
                def request(name, frame, priority):
                    responses[name] = client.get(f"/api/review/video?lease={token}&frame={frame}&priority={priority}")
                ahead = threading.Thread(target=request, args=("ahead", 125, "ahead"))
                cursor = threading.Thread(target=request, args=("cursor", 250, "foreground"))
                try:
                    ahead.start()
                    wait_until(lambda: harness.server.review._jobs, message="o fundo não entrou na fila")
                    cursor.start()
                    wait_until(lambda: harness.server.review._foreground, message="o cursor não entrou na fila")
                    cursor_kind = _job_kind(next(iter(harness.server.review._foreground)))
                    # O cursor só passa à frente do fundo depois de entrar na espera de vaga, o que vem depois de preparar o
                    # render (o ffprobe leva de décimos de segundo, e a duração varia com a máquina: o `sleep` fixo que havia
                    # aqui apostava num tempo e era instável, então a espera é pela condição).
                    wait_until(lambda: harness.server.review._cursor_waiters, message="o cursor não entrou na espera de vaga")
                    self.assertEqual(review_children(session), [])
                    free_slot(session.slots, "frame", blockers.pop("frame"))
                    started = wait_until(lambda: next((kind for kind in slot_kinds(session)
                                                       if kind.startswith("review-video-")), None),
                                         message="nenhuma janela recebeu a vaga liberada")
                    self.assertEqual(started, cursor_kind, "o fundo tomou a vaga do cursor")
                    cursor.join(timeout=30)
                    ahead.join(timeout=30)
                    self.assertEqual((responses["cursor"].status, responses["ahead"].status), (200, 200))
                finally:
                    free_all(session.slots, blockers)
                    cursor.join(timeout=30)
                    ahead.join(timeout=30)

    def test_cursor_window_abandoned_by_the_browser_releases_the_ffmpeg_slot(self):
        """Fechar a conexão do pedido do cursor encerra o FFmpeg da janela e libera a vaga, sem publicar nada."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, _ = open_review(harness, client)
                with throttled_ffmpeg():
                    connection = open_slow_stream(harness, client, f"/api/review/video?lease={token}&frame=0")
                    try:
                        child = wait_until(lambda: new_review_child(session, ()), message="a janela do cursor não iniciou")
                    except BaseException:
                        connection.close()
                        raise
                connection.close()
                wait_until(lambda: child.poll() is not None, timeout_s=10,
                           message="o FFmpeg da janela abandonada continuou ocupando a vaga")
                self.assertNotEqual(child.returncode, 0, "o FFmpeg terminou o render em vez de ser encerrado")
                wait_until(lambda: not session.slots._by_kind, timeout_s=10, message="a vaga não foi liberada")
                wait_until(lambda: not harness.server.review._jobs, timeout_s=10, message="o job abandonado ficou registrado")
                self.assertFalse(harness.server.review._paths)
                self.assertEqual(list((root / ".tmp" / CACHE_DIRECTORY).glob("*.part")), [])
                self.assertEqual(client.get("/api/state").status, 200)

    def test_repeated_abandoned_cursor_requests_never_exhaust_the_slots(self):
        """Buscas repetidas com o áudio vivo: cada janela abandonada devolve a vaga e a próxima sempre inicia."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, _ = open_review(harness, client)
                audio = open_slow_stream(harness, client, f"/api/review/audio?lease={token}&t=0")
                connections = []
                try:
                    wait_until(lambda: any(kind.startswith("review-audio-") for kind in slot_kinds(session)),
                               message="o áudio não ocupou a vaga")
                    known = []
                    with throttled_ffmpeg():
                        for frame in (0, 125, 250, 375, 0, 125):
                            connection = open_slow_stream(harness, client, f"/api/review/video?lease={token}&frame={frame}")
                            connections.append(connection)
                            child = wait_until(lambda: new_review_child(session, known),
                                               message=f"a janela do quadro {frame} não iniciou: faltou vaga para o cursor")
                            known.append(child)
                            connection.close()
                    status = client.get(f"/api/review/video?lease={token}&frame=250")
                    self.assertEqual(status.status, 200, status.body)
                    self.assertTrue(all(child.poll() is not None for child in known))
                finally:
                    audio.close()
                    for connection in connections:
                        connection.close()

    def test_returning_to_a_window_that_was_just_abandoned_is_served(self):
        """Voltar à janela cujo FFmpeg acabou de ser encerrado refaz a janela em vez de herdar a falha."""
        slow = threading.Event()
        real_finalize = playback.finalize_process

        def delayed_finalize(process):
            """Segura a limpeza do dono do render abandonado, para o segundo pedido chegar com o job ainda registrado."""
            if slow.is_set():
                time.sleep(1.0)
            real_finalize(process)

        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness, patch.object(playback, "finalize_process", delayed_finalize):
                client = harness.client()
                token, session, _ = open_review(harness, client)
                with throttled_ffmpeg():
                    connection = open_slow_stream(harness, client, f"/api/review/video?lease={token}&frame=0")
                    try:
                        child = wait_until(lambda: new_review_child(session, ()), message="a janela do cursor não iniciou")
                        slow.set()
                    finally:
                        connection.close()
                wait_until(lambda: child.poll() is not None, timeout_s=10, message="a janela abandonada não foi encerrada")
                self.assertTrue(harness.server.review._jobs, "o job já tinha saído: o teste não cobre a corrida")
                slow.clear()
                again = client.get(f"/api/review/video?lease={token}&frame=0")
                self.assertEqual(again.status, 200, again.body)
                self.assertEqual(again.headers["x-editor-first-frame"], "0")

    def test_background_window_preempted_by_the_cursor_returns_to_the_queue(self):
        """O fundo recolhido pelo cursor não vira erro: espera outra vaga e entrega a janela depois."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, _ = open_review(harness, client)
                blockers = occupy_slots(session.slots, ("stream", "source"))
                responses = []
                thread = threading.Thread(target=lambda: responses.append(
                    client.get(f"/api/review/video?lease={token}&frame=125&priority=ahead")))
                try:
                    with throttled_ffmpeg():
                        thread.start()
                        wait_until(lambda: new_review_child(session, ()), message="a janela adiantada não iniciou")
                    # O cursor toma a vaga do secundário: a terceira vaga passa a ser dele.
                    blockers["frame"] = session.slots.start("frame", BLOCKER_ARGUMENTS)
                    thread.join(timeout=1.5)
                    self.assertTrue(thread.is_alive(),
                                    f"a janela recolhida falhou em vez de voltar à fila: {responses and responses[0].status}")
                    self.assertEqual(review_children(session), [])
                    free_slot(session.slots, "frame", blockers.pop("frame"))
                    thread.join(timeout=30)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(responses[0].status, 200, responses[0].body)
                    self.assertEqual(responses[0].headers["x-editor-first-frame"], "125")
                finally:
                    free_all(session.slots, blockers)
                    thread.join(timeout=30)

    def test_audio_waits_for_a_slot_and_an_abandoned_request_never_replaces_the_newer_one(self):
        """O áudio sem vaga espera; o pedido que o navegador largou sai da espera e não mata o que o sucedeu."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, _ = open_review(harness, client)
                blockers = occupy_slots(session.slots, ("stream", "source", "frame"))
                path = f"/api/review/audio?lease={token}&t=0"
                older = open_slow_stream(harness, client, path)
                newer = None
                try:
                    time.sleep(1.0)
                    self.assertFalse([kind for kind in slot_kinds(session) if kind.startswith("review-audio-")],
                                     "o áudio tomou uma vaga que não existia")
                    older.settimeout(0.2)
                    with self.assertRaises(TimeoutError):
                        older.recv(16)  # nenhuma resposta ainda: o áudio espera a vaga, não falhou com 500
                    older.close()
                    newer = open_slow_stream(harness, client, path)
                    free_slot(session.slots, "frame", blockers.pop("frame"))
                    wait_until(lambda: any(kind.startswith("review-audio-") for kind in slot_kinds(session)),
                               message="o áudio do pedido novo não recebeu a vaga liberada")
                    newer.settimeout(20)
                    self.assertIn(b" 200 ", newer.recv(64), "o áudio do pedido novo não respondeu")
                    time.sleep(0.5)
                    with session.slots._lock:
                        audio = [child for kind, child in session.slots._by_kind.items() if kind.startswith("review-audio-")]
                    self.assertEqual(len(audio), 1)
                    self.assertIsNone(audio[0].poll(), "o pedido velho matou o áudio do pedido novo")
                finally:
                    older.close()
                    if newer is not None:
                        newer.close()
                    free_all(session.slots, blockers)

    def test_audio_of_an_abandoned_request_never_starts_a_process_even_with_free_slots(self):
        """O áudio é substituído por tipo: um pedido já largado não pode iniciar processo e matar o do sucessor."""
        with ui_workdir() as root:
            self.install(root, simple_plan())
            state = PlanState(root)
            current = state._validate()
            manager = ReviewManager(root, current=lambda: current)
            store = SessionStore()
            session = store.open()
            opened = manager.open(session, current, "full", 0)
            lease = manager.get(session, opened["lease"])
            try:
                with self.assertRaises(CliError) as refused:
                    manager.start_audio(lease, BLOCKER_ARGUMENTS, abandoned=lambda: True)
                self.assertEqual(refused.exception.code, "PLAYBACK_FAILED")
                self.assertEqual(slot_kinds(session), [])
                process = manager.start_audio(lease, BLOCKER_ARGUMENTS, abandoned=lambda: False)
                self.assertEqual(slot_kinds(session), ["review-audio-" + lease.token])
                free_slot(session.slots, "review-audio-" + lease.token, process)
                process.stderr.close()  # O áudio abre stderr em pipe, que a rota real drena e fecha.
            finally:
                manager.close(session, opened["lease"])
                store.close_all()

    def test_automatic_proxy_waits_for_a_slot_and_resumes_after_being_preempted(self):
        """O proxy de fundo não desiste sem vaga nem quando o cursor o recolhe: volta à fila e termina."""
        with ui_workdir() as root:
            make_source(root / "sources" / "big.mp4", "1920x1080")
            write_plan(root, ["big"])
            state = PlanState(root)
            current = state._validate()
            manager = ReviewManager(root, current=lambda: current)
            store = SessionStore()
            session = store.open()
            opened = manager.open(session, current, "1/4", 0)
            lease = manager.get(session, opened["lease"])
            record = current.validation["sources"][0]
            key = manager._source_key(record)
            kind = "review-proxy-" + hashlib.sha256(repr(key).encode("utf-8")).hexdigest()
            blockers = occupy_slots(session.slots, ("stream", "source", "frame"))
            worker = threading.Thread(target=manager._build_proxy, args=(lease, record, key, kind, threading.Event()))
            try:
                worker.start()
                worker.join(timeout=1.0)
                self.assertTrue(worker.is_alive(), "o proxy sem vaga desistiu em vez de esperar na fila")
                self.assertFalse(manager._auto)
                # Com a vaga, o proxy começa devagar; o cursor o recolhe no meio e ele volta à fila.
                with throttled_ffmpeg("0.5"):
                    free_slot(session.slots, "frame", blockers.pop("frame"))
                    wait_until(lambda: kind in slot_kinds(session), message="o proxy não recebeu a vaga liberada")
                blockers["frame"] = session.slots.start("frame", BLOCKER_ARGUMENTS)
                worker.join(timeout=1.0)
                self.assertTrue(worker.is_alive(), "o proxy recolhido desistiu em vez de voltar à fila")
                self.assertFalse(manager._auto)
                free_slot(session.slots, "frame", blockers.pop("frame"))
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive())
                self.assertIn(key, manager._auto, "o proxy não foi publicado depois de voltar à fila")
                self.assertTrue(manager._auto[key][0].is_file())
            finally:
                free_all(session.slots, blockers)
                worker.join(timeout=60)
                manager.close(session, opened["lease"])
                store.close_all()

    def test_cli_stop_keeps_cache_and_ends_live_children_preserving_other_artifacts(self):
        """Decisão 4 (phase 9): o stop encerra servidor e FFmpeg, mantém o cache e preserva o resto do trabalho."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            artifacts = install_preserved_artifacts(root)
            (root / "proxy").mkdir()
            sentinel = root / "proxy" / "preservado.txt"
            sentinel.write_bytes(b"proxy")
            exported = root / "full.mp4"
            exported.write_bytes(b"full")
            started, envelope = run_cli("ui", "start", "--workdir", str(root), "--no-open", "--json")
            self.assertEqual(started.returncode, 0, started.stderr)
            data = envelope["data"]
            parsed = urlsplit(data["url"])
            client = Client(parsed.port)
            self.assertEqual(client.login(parse_qs(parsed.query)["token"][0]).status, 302)
            wait_until(lambda: client.get("/api/state").json["data"]["state"] == "ready")
            plan = client.get("/api/state").json["data"]["plan"]
            body = json.dumps({"plan_sha256": plan["plan_sha256"],
                               "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
            origin = {"Origin": f"http://127.0.0.1:{parsed.port}"}
            lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
            self.assertEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
            kept = sorted((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4"))
            self.assertEqual(len(kept), 1)
            expected = kept[0].read_bytes()
            # Segura a conexão de um stream grande para deixar um FFmpeg vivo durante o stop.
            harness = type("Endpoint", (), {"port": parsed.port})()
            connection = open_slow_stream(harness, client, "/api/stream?t=0&res=full")
            try:
                wait_until(lambda: ffmpeg_pids_using(root.name), message="FFmpeg não iniciou")
                (root / "plan.json").write_text("{", encoding="utf-8")
                stopped, result = run_cli("ui", "stop", "--workdir", str(root), "--json")
                self.assertEqual((stopped.returncode, result["data"]["state"]), (0, "stopped"))
                self.assertFalse(process_alive(data["pid"]))
                self.assertFalse(ffmpeg_pids_using(root.name))
                self.assertEqual(sorted((root / ".tmp" / CACHE_DIRECTORY).glob("*.mp4")), kept)
                self.assertEqual(kept[0].read_bytes(), expected)
                self.assertEqual(sentinel.read_bytes(), b"proxy")
                self.assertEqual(exported.read_bytes(), b"full")
                for name, content in artifacts.items():
                    self.assertEqual((root / name).read_bytes(), content, name)
            finally:
                connection.close()
                self.write_plan(root, self.big_plan())

    def test_clean_is_refused_while_the_interface_runs_and_after_the_stop_removes_only_the_review_cache(self):
        """A12 e A10 pela CLI real: com o servidor vivo `ui clean` recusa sem apagar; parado, apaga só o cache da revisão."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            artifacts = install_preserved_artifacts(root)
            (root / "proxy").mkdir()
            (root / "proxy" / "operador.mp4").write_bytes(b"proxy CLI preservado")
            (root / "full.mp4").write_bytes(b"export preservado")
            started, envelope = run_cli("ui", "start", "--workdir", str(root), "--no-open", "--json")
            self.assertEqual(started.returncode, 0, started.stderr)
            data = envelope["data"]
            parsed = urlsplit(data["url"])
            client = Client(parsed.port)
            self.assertEqual(client.login(parse_qs(parsed.query)["token"][0]).status, 302)
            wait_until(lambda: client.get("/api/state").json["data"]["state"] == "ready")
            plan = client.get("/api/state").json["data"]["plan"]
            body = json.dumps({"plan_sha256": plan["plan_sha256"],
                               "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
            origin = {"Origin": f"http://127.0.0.1:{parsed.port}"}
            lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
            self.assertEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
            kept = cache_snapshot(root)
            self.assertTrue(any(name.endswith(".mp4") for name in kept))
            try:
                refused, answer = run_cli("ui", "clean", "--workdir", str(root), "--json")
                self.assertEqual(refused.returncode, 5, refused.stdout)
                self.assertEqual(answer["error"]["code"], "UI_CLEAN_RUNNING")
                self.assertEqual(answer["error"]["exit_code"], 5)
                self.assertIn("ui stop", answer["error"]["message"])
                self.assertNotIn(str(root), refused.stdout + refused.stderr)
                self.assertNotIn(root.name, refused.stdout + refused.stderr)
                self.assertEqual(cache_snapshot(root), kept, "a recusa apagou algo do cache")
                self.assertTrue(process_alive(data["pid"]), "a recusa encerrou a interface")
            finally:
                stopped, result = run_cli("ui", "stop", "--workdir", str(root), "--json")
            self.assertEqual((stopped.returncode, result["data"]["state"]), (0, "stopped"))
            self.assertEqual(cache_snapshot(root), kept)
            outside = work_digest(root, skip=CACHE_SKIP)
            for name in ("plan.json", "sources/big.mp4", "approval.json", "preview.mp4", "proxy/operador.mp4", "full.mp4"):
                self.assertIn(name, outside)
            cleaned, answer = run_cli("ui", "clean", "--workdir", str(root), "--json")
            self.assertEqual(cleaned.returncode, 0, cleaned.stdout)
            self.assertEqual(answer["command"], "ui clean")
            released = sum(len(content) for name, content in kept.items() if name.endswith(".mp4"))
            self.assertEqual(answer["data"], {"state": "cleaned", "files": 1, "bytes": released, "preserved": 0})
            self.assertNotIn(str(root), cleaned.stdout)
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())
            self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)
            for name, content in artifacts.items():
                self.assertEqual((root / name).read_bytes(), content, name)
            again, answer = run_cli("ui", "clean", "--workdir", str(root), "--json")
            self.assertEqual((again.returncode, answer["data"]),
                             (0, {"state": "empty", "files": 0, "bytes": 0, "preserved": 0}))
            self.assertEqual(work_digest(root, skip=CACHE_SKIP), outside)

    def test_with_the_registry_deleted_clean_still_refuses_and_stop_still_ends_the_server_keeping_the_cache(self):
        """A14 e A11 (phase 10, passo 5b) pela CLI real, com cache de revisão de verdade: o registro some, o servidor segue vivo.

        `ui clean` recusa com `UI_CLEAN_RUNNING` sem apagar nada do cache (a posse do servidor, e não o registro, prova que ele
        vive); `ui stop` acha o servidor pela mesma posse e o encerra com a identidade provada; o cache persiste e só o
        `ui clean` seguinte, com a interface parada, o apaga.
        """
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            started, envelope = run_cli("ui", "start", "--workdir", str(root), "--no-open", "--json")
            self.assertEqual(started.returncode, 0, started.stderr)
            data = envelope["data"]
            registry = root / ".tmp" / "ui-instance.json"
            saved = registry.read_bytes()
            parsed = urlsplit(data["url"])
            client = Client(parsed.port)
            self.assertEqual(client.login(parse_qs(parsed.query)["token"][0]).status, 302)
            wait_until(lambda: client.get("/api/state").json["data"]["state"] == "ready")
            plan = client.get("/api/state").json["data"]["plan"]
            body = json.dumps({"plan_sha256": plan["plan_sha256"],
                               "sources_fingerprint": plan["sources_fingerprint"], "res": "1/4", "t": "0"}).encode()
            origin = {"Origin": f"http://127.0.0.1:{parsed.port}"}
            lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
            self.assertEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
            kept = cache_snapshot(root)
            self.assertTrue(any(name.endswith(".mp4") for name in kept))
            registry.unlink()
            try:
                refused, answer = run_cli("ui", "clean", "--workdir", str(root), "--json")
                self.assertEqual((refused.returncode, answer["error"]["code"]), (5, "UI_CLEAN_RUNNING"), refused.stdout)
                self.assertNotIn(root.name, refused.stdout + refused.stderr)
                self.assertEqual(cache_snapshot(root), kept, "a recusa apagou algo do cache")
                self.assertTrue(process_alive(data["pid"]), "a recusa encerrou a interface")
                stopped, result = run_cli("ui", "stop", "--workdir", str(root), "--json")
                self.assertEqual((stopped.returncode, result["data"]), (0, {"state": "stopped"}), stopped.stdout)
            finally:
                if process_alive(data["pid"]):  # rede de segurança: o servidor sem registro só se alcança por ele
                    registry.write_bytes(saved)
                    run_cli("ui", "stop", "--workdir", str(root), "--json")
            wait_until(lambda: not process_alive(data["pid"]), message="o servidor continua vivo")
            self.assertEqual(cache_snapshot(root), kept, "o stop apagou o cache da revisão")
            cleaned, answer = run_cli("ui", "clean", "--workdir", str(root), "--json")
            self.assertEqual((cleaned.returncode, answer["data"]["state"]), (0, "cleaned"), cleaned.stdout)
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())


# --- Passo 3 da phase 9: cache chaveado pelo conteúdo da janela e persistente entre aberturas ---------------

WINDOW_FRAMES = (0, 125, 250, 375)
"""Início das quatro janelas de 5 s da fonte grande (20 s a 25 quadros por segundo)."""

ORPHAN_SCRIPT = r'''
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
root = Path(sys.argv[2])
from editor.ui import playback
from editor.ui.review import ReviewManager
from editor.ui.sessions import SessionStore
from editor.ui.state import PlanState

real = playback.spawn_ffmpeg


def slow(arguments, **keywords):
    """FFmpeg lento o bastante para o pai o encerrar com a janela ainda em `.part`."""
    items = list(arguments)
    position = items.index("-i")
    items[position:position] = ["-readrate", "0.2"]
    return real(items, **keywords)


playback.spawn_ffmpeg = slow
current = PlanState(root)._validate()
manager = ReviewManager(root, current=lambda: current)
session = SessionStore().open()
lease = manager.get(session, manager.open(session, current, "1/4", 0)["lease"])
manager.video(lease, 0)
'''
"""Processo que começa uma janela e é morto no meio, como o `taskkill /F` do `ui stop` faz com o servidor."""


def text_plan(document, text, *, start=4.0, end=6.0):
    """Cópia do plano com uma camada de texto entre `start` e `end`; só o texto muda entre as versões."""
    copy = json.loads(json.dumps(document))
    copy["layers"] = [{**TEXT_LAYER, "start_s": start, "end_s": end, "text": text}]
    return copy


def two_segment_plan(first_end, second_end):
    """Dois segmentos mudos da fonte grande: `[0, first_end]` e `[10, second_end]`."""
    return {**simple_plan(), "sources": [{"id": "main", "kind": "video", "path": "sources/big.mp4"}],
            "segments": [segment(0, first_end, mode="mute", tracks=[]), segment(10, second_end, mode="mute", tracks=[])]}


class RestartableReview:
    """Um gerenciador da revisão sobre um trabalho real que o teste reinicia, como `ui stop` e `ui start`.

    `stop` descarta gerenciador e sessões (e os FFmpeg delas) sem apagar nada do disco; `start` cria um
    gerenciador novo, que só conhece o que está em `.tmp/.review-cache`. `refresh` faz o papel da vigia do
    servidor: valida o plano gravado e passa a servir a versão nova.
    """

    def __init__(self, root):
        self.root = root
        self.state = PlanState(root)
        self.start()

    def start(self):
        """Valida o plano e cria o gerenciador e a sessão, como um servidor novo."""
        self.snapshot = self.state._validate()
        self.manager = ReviewManager(self.root, current=lambda: self.snapshot)
        self.store = SessionStore()
        self.session = self.store.open()

    def stop(self):
        """Encerra o gerenciador como `ui stop` e `close()` do servidor: sem vínculo, FFmpeg nem sessão."""
        self.manager.shutdown()
        self.store.close_all()

    def refresh(self):
        """Passa a servir a versão do plano que está no disco."""
        self.snapshot = self.state._validate()

    def lease(self, resolution="1/4", start=0):
        """Abre um vínculo na versão vigente."""
        opened = self.manager.open(self.session, self.snapshot, resolution, start)
        return self.manager.get(self.session, opened["lease"])

    def serve(self, lease, frames=WINDOW_FRAMES):
        """Pede as janelas e devolve `[(caminho, primeiro, fim, taxa, hit, codec)]`."""
        return [self.manager.video(lease, frame) for frame in frames]


@contextmanager
def counted_spawns():
    """Conta os FFmpeg que as vagas criam, sem alterar o que fazem; `calls` lista os argumentos."""
    real = playback.spawn_ffmpeg
    calls = []

    def spawn(arguments, **keywords):
        calls.append(list(arguments))
        return real(arguments, **keywords)

    with patch.object(playback, "spawn_ffmpeg", spawn):
        yield calls


def read_manifest(root):
    """Manifesto de propriedade do cache, como está no disco."""
    return json.loads((root / ".tmp" / CACHE_DIRECTORY / ".manifest.json").read_text(encoding="utf-8"))


def published_window_entries(root):
    """Nomes das janelas já registradas no manifesto, ou `[]` enquanto ele não existe ou está sendo substituído.

    É o que uma espera por condição precisa: o `.mp4` aparece na renomeação e a entrada só é gravada depois (`_record_owned`),
    então ler o manifesto logo que o arquivo existe pode vê-lo ainda sem a janela, ou nem existir.
    """
    try:
        return [name for name, entry in read_manifest(root).items() if entry.get("kind") == "window"]
    except (OSError, ValueError):
        return []


def cache_files(root, suffix):
    """Arquivos do cache com a extensão dada, sem seguir links."""
    return sorted((root / ".tmp" / CACHE_DIRECTORY).glob(f"*{suffix}"))


class PersistentCacheTests(BigSourceTestCase):
    """A5, A6, A7 e A19: o cache da revisão é chaveado pelo conteúdo da janela e sobrevive a parar e reabrir."""

    def test_changing_one_text_layer_recomposes_only_the_windows_it_touches(self):
        """A5: o texto de 4 a 6 s toca as janelas de 0 a 5 e de 5 a 10 s; as outras saem do cache sem FFmpeg."""
        with ui_workdir() as root:
            self.install(root, text_plan(self.big_plan(), "Primeiro texto"), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                first = review.serve(review.lease())
                self.assertEqual([window[4] for window in first], [False] * 4)
                self.write_plan(root, text_plan(self.big_plan(), "Segundo texto"))
                review.refresh()
                with counted_spawns() as spawned:
                    second = review.serve(review.lease())
                self.assertEqual([window[4] for window in second], [False, False, True, True])
                self.assertEqual(len(spawned), 2, "só as duas janelas alteradas podem ser recompostas")
                self.assertEqual((second[2][0], second[3][0]), (first[2][0], first[3][0]))
                self.assertNotEqual((second[0][0], second[1][0]), (first[0][0], first[1][0]))
            finally:
                review.stop()

    def test_shortening_a_segment_recomposes_its_windows_and_the_ones_it_shifts_but_not_the_ones_before(self):
        """A5 e decisão 3: encurtar um segmento refaz as janelas dele e as que ele desloca, e só elas."""
        with ui_workdir() as root:
            self.install(root, two_segment_plan(10, 20), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                first = review.serve(review.lease())
                self.assertEqual([window[4] for window in first], [False] * 4)
                # `None`: a janela não muda de pixel, então reaproveitar ou refazer é indiferente para o critério.
                for label, document, expected in (
                    ("segundo segmento encurtado", two_segment_plan(10, 18), [True, True, None, False]),
                    ("primeiro segmento encurtado", two_segment_plan(8, 20), [None, False, False, False]),
                ):
                    with self.subTest(label):
                        self.write_plan(root, document)
                        review.refresh()
                        hits = [window[4] for window in review.serve(review.lease())]
                        self.assertEqual([hit for hit, want in zip(hits, expected) if want is not None],
                                         [want for want in expected if want is not None], hits)
            finally:
                review.stop()

    def test_reopening_the_interface_reuses_windows_without_recomposition(self):
        """A6: depois de parar e subir de novo, as janelas válidas saem do disco, sem FFmpeg e byte a byte."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                first = review.serve(review.lease(), WINDOW_FRAMES[:3])
                payloads = [path.read_bytes() for path, *_ in first]
                review.stop()
                self.assertTrue((root / ".tmp" / CACHE_DIRECTORY).is_dir(), "parar apagou o cache")
                self.assertEqual(len(cache_files(root, ".mp4")), 3)
                review.start()
                with counted_spawns() as spawned:
                    again = review.serve(review.lease(), WINDOW_FRAMES[:3])
                self.assertEqual(spawned, [], "reabrir recompôs janelas que estavam válidas")
                self.assertEqual([window[4] for window in again], [True] * 3)
                self.assertEqual([window[0] for window in again], [window[0] for window in first])
                self.assertEqual([path.read_bytes() for path, *_ in again], payloads)
                self.assertEqual([window[5] for window in again], [window[5] for window in first])
            finally:
                review.stop()

    def test_cached_windows_after_a_restart_keep_the_grid_and_join_at_the_seam(self):
        """A19: as janelas vindas do disco passam na validação da grade racional e emendam sem lacuna nem repetição."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                review.serve(review.lease(), WINDOW_FRAMES[:2])
                review.stop()
                review.start()
                served = review.serve(review.lease(), WINDOW_FRAMES[:2])
                self.assertEqual([window[4] for window in served], [True, True])
                self.assertEqual(served[0][2], served[1][1], "a emenda deixou lacuna ou sobreposição")
                self.assertEqual((served[0][1], served[1][2]), (0, 250))
                snapshot = review.snapshot
                for path, first, end, _, _, codec in served:
                    render = live.prepare_review_video(root, snapshot.document, snapshot.validation, first,
                                                       end - first, "1/4")
                    self.assertEqual(ReviewManager._validate_video(path, render), codec)
            finally:
                review.stop()

    def test_forced_ui_stop_keeps_the_cache_and_the_restart_serves_it(self):
        """A6 com processos reais: `ui stop` (kill) preserva a janela e `ui start` a serve do cache."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            artifacts = install_preserved_artifacts(root)
            started, envelope = run_cli("ui", "start", "--workdir", str(root), "--no-open", "--json")
            self.assertEqual(started.returncode, 0, started.stderr)
            pid = envelope["data"]["pid"]
            try:
                def request(data):
                    client = Client(urlsplit(data["url"]).port)
                    self.assertEqual(client.login(parse_qs(urlsplit(data["url"]).query)["token"][0]).status, 302)
                    wait_until(lambda: client.get("/api/state").json["data"]["state"] == "ready")
                    plan = client.get("/api/state").json["data"]["plan"]
                    body = json.dumps({"plan_sha256": plan["plan_sha256"], "res": "1/4", "t": "0",
                                       "sources_fingerprint": plan["sources_fingerprint"]}).encode()
                    origin = {"Origin": f"http://127.0.0.1:{client.port}"}
                    lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                    return client.get(f"/api/review/video?lease={lease}&frame=0")
                first = request(envelope["data"])
                self.assertEqual((first.status, first.headers["x-editor-cache"]), (200, "miss"))
                stopped, result = run_cli("ui", "stop", "--workdir", str(root), "--json")
                self.assertEqual((stopped.returncode, result["data"]["state"]), (0, "stopped"))
                self.assertFalse(process_alive(pid))
                self.assertEqual(len(cache_files(root, ".mp4")), 1, "o stop apagou o cache")
                restarted, again = run_cli("ui", "start", "--workdir", str(root), "--no-open", "--json")
                self.assertEqual(restarted.returncode, 0, restarted.stderr)
                pid = again["data"]["pid"]
                second = request(again["data"])
                self.assertEqual((second.status, second.headers["x-editor-cache"]), (200, "hit"))
                self.assertEqual(second.body, first.body)
                for name, content in artifacts.items():
                    self.assertEqual((root / name).read_bytes(), content, name)
            finally:
                run_cli("ui", "stop", "--workdir", str(root), "--json")

    def test_part_left_by_a_killed_server_is_discarded_on_reopening_and_never_served(self):
        """O `.part` do encerramento forçado sai na reabertura, junto do registro, e a janela é refeita."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            src = Path(__file__).resolve().parents[1] / "src"
            child = subprocess.Popen([sys.executable, "-B", "-c", ORPHAN_SCRIPT, str(src), str(root)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                def part_registered():
                    """O `.part` existe e está no manifesto: o estado que o encerramento forçado deixa."""
                    manifest = root / ".tmp" / CACHE_DIRECTORY / ".manifest.json"
                    return bool(cache_files(root, ".part")) and manifest.is_file() and any(
                        name.endswith(".part") for name in read_manifest(root))
                wait_until(part_registered, message="a janela não começou")
            finally:
                child.kill()
                child.wait(timeout=10)
                for pid in ffmpeg_pids_using(root.name):
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
                    else:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
            orphan = cache_files(root, ".part")
            self.assertEqual(len(orphan), 1, "o encerramento forçado não deixou o .part do teste")
            review = RestartableReview(root)
            try:
                self.assertEqual(cache_files(root, ".part"), [], "o .part órfão continuou no cache")
                self.assertFalse([name for name in read_manifest(root) if name.endswith(".part")])
                served = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                self.assertFalse(served[4])
                self.assertEqual(served[0].suffix, ".mp4")
            finally:
                review.stop()

    def test_manifest_temporary_left_by_a_killed_server_is_removed_on_reopening(self):
        """O temporário da gravação do manifesto, deixado pelo kill, sai na reabertura sem tocar no resto do cache."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                served = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                review.stop()
                leftover = root / ".tmp" / CACHE_DIRECTORY / ".manifest-abcd1234.tmp"
                leftover.write_text("{", encoding="utf-8")
                review.start()
                self.assertFalse(leftover.exists())
                again = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                self.assertEqual((again[4], again[0]), (True, served[0]))
            finally:
                review.stop()

    def test_manifest_temporary_declared_as_a_plan_source_survives_the_reopening(self):
        """Registro do temporário sem guarda de fonte: o que o plano usa como fonte nunca é apagado pela adoção."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                served = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                snapshot = review.snapshot
                review.stop()
                leftover = root / ".tmp" / CACHE_DIRECTORY / ".manifest-abcd1234.tmp"
                leftover.write_bytes(b"arquivo do operador")
                declared = self.big_plan()
                declared["sources"] = [*declared["sources"], {"id": "cedida", "kind": "video", "path": str(leftover)}]
                self.write_plan(root, declared)  # só o `_plan_sources` o lê: o plano não precisa ser mídia válida
                manager = ReviewManager(root, current=lambda: snapshot)
                try:
                    self.assertTrue(leftover.exists(), "a adoção apagou um temporário que o plano usa como fonte")
                    self.assertEqual(leftover.read_bytes(), b"arquivo do operador")
                    self.assertIn(served[0].name, read_manifest(root))
                    self.assertEqual({value[0] for value in manager._paths.values()}, {served[0]})
                finally:
                    manager.shutdown()
            finally:
                self.write_plan(root, self.big_plan())
                review.stop()

    def test_corrupted_derivative_is_not_served_and_is_redone_after_a_restart(self):
        """A7: bytes alterados com o mesmo tamanho e a mesma data não voltam como válidos; a janela é refeita."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                first = review.serve(review.lease(), WINDOW_FRAMES[:2])
                review.stop()
                damaged = first[0][0]
                info = damaged.stat()
                data = bytearray(damaged.read_bytes())
                data[-1] ^= 1
                damaged.write_bytes(data)
                os.utime(damaged, ns=(info.st_atime_ns, info.st_mtime_ns))
                review.start()
                with counted_spawns() as spawned:
                    again = review.serve(review.lease(), WINDOW_FRAMES[:2])
                self.assertEqual([window[4] for window in again], [False, True])
                self.assertEqual(len(spawned), 1)
                render = live.prepare_review_video(root, review.snapshot.document, review.snapshot.validation,
                                                   again[0][1], again[0][2] - again[0][1], "1/4")
                self.assertEqual(ReviewManager._validate_video(again[0][0], render), again[0][5])
                self.assertEqual(again[1][0], first[1][0])
            finally:
                review.stop()

    def test_changed_source_is_not_served_from_the_cache_even_after_a_restart(self):
        """A7: fonte com outra data de modificação é outra chave; a janela antiga não é servida e a nova é composta."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                old = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                review.stop()
                source = root / "sources" / "big.mp4"
                info = source.stat()
                os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
                review.start()
                new = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                self.assertFalse(new[4], "a janela da fonte antiga foi servida para a fonte alterada")
                self.assertNotEqual(new[0], old[0])
                os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
                review.stop()
                review.start()
                restored = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                self.assertEqual((restored[4], restored[0]), (True, old[0]))
            finally:
                review.stop()

    def test_automatic_proxy_persists_and_is_reused_only_for_the_unchanged_source(self):
        """A6 e A7 para os proxies: o automático volta depois de reabrir e fonte alterada não o usa."""
        with ui_workdir() as root:
            make_source(root / "sources" / "big.mp4", "1920x1080")
            write_plan(root, ["big"])
            review = RestartableReview(root)
            try:
                lease = review.lease()
                review.serve(lease, (0,))
                automatic = wait_until(lambda: next(iter(review.manager._auto.values()), None),
                                       message="proxy automático não ficou pronto")
                proxy_path = automatic[0]
                review.stop()
                self.assertTrue(proxy_path.is_file(), "parar apagou o proxy automático")
                review.start()
                lease = review.lease()
                self.assertEqual(review.manager._read_paths(lease, {"big"}), {"big": proxy_path})
                review.stop()
                source = root / "sources" / "big.mp4"
                info = source.stat()
                os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
                review.start()
                self.assertEqual(review.manager._read_paths(review.lease(), {"big"}), {})
            finally:
                review.stop()

    def test_manifest_identity_drift_between_restarts_keeps_intact_files_and_refuses_altered_ones(self):
        """O índice não depende de a numeração de arquivo do volume sobreviver ao reinício (Windows)."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                first = review.serve(review.lease(), WINDOW_FRAMES[:2])
                review.stop()
                manifest = read_manifest(root)
                for entry in manifest.values():
                    entry["inode"] += 1
                (root / ".tmp" / CACHE_DIRECTORY / ".manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                damaged = first[1][0]
                data = bytearray(damaged.read_bytes())
                data[-1] ^= 1
                damaged.write_bytes(data)
                review.start()
                with counted_spawns() as spawned:
                    again = review.serve(review.lease(), WINDOW_FRAMES[:2])
                self.assertEqual([window[4] for window in again], [True, False])
                self.assertEqual(len(spawned), 1)
                self.assertEqual(again[0][0], first[0][0])
                refreshed = read_manifest(root)[first[0][0].name]
                self.assertEqual(refreshed["inode"], first[0][0].stat().st_ino)
                self.assertEqual(damaged.read_bytes(), bytes(data), "o arquivo de identidade duvidosa foi apagado")
            finally:
                review.stop()

    def test_phase_8_cache_is_discarded_by_the_safe_path_and_never_adopted(self):
        """Marcador e manifesto da fase 8 não viram índice: a árvore segura é descartada e a janela é composta."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            directory = root / ".tmp" / CACHE_DIRECTORY
            directory.mkdir()
            (directory / ".owner").write_bytes(b"MovIA temporary review cache v1\n")
            legacy = directory / ("a" * 32 + ".mp4")
            legacy.write_bytes(b"janela da fase 8")
            info = legacy.stat()
            (directory / ".manifest.json").write_text(json.dumps({legacy.name: {
                "device": info.st_dev, "inode": info.st_ino, "sha256": hashlib.sha256(b"janela da fase 8").hexdigest()}}),
                encoding="utf-8")
            review = RestartableReview(root)
            try:
                self.assertFalse(review.manager._paths, "o cache da fase 8 foi adotado")
                served = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                self.assertFalse(served[4])
                self.assertFalse(legacy.exists(), "o cache da fase 8 seguro devia ser descartado")
                self.assertNotEqual(served[0].read_bytes(), b"janela da fase 8")
                self.assertEqual((directory / ".owner").read_bytes(), b"MovIA temporary review cache v2\n")
            finally:
                review.stop()

    def test_phase_8_cache_with_a_hardlink_is_refused_and_nothing_outside_is_touched(self):
        """Cache antigo com alias físico de arquivo do operador: recusa segura, sem adotar nem apagar."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            external = root / "operador.txt"
            external.write_bytes(b"preservar")
            directory = root / ".tmp" / CACHE_DIRECTORY
            directory.mkdir()
            (directory / ".owner").write_bytes(b"MovIA temporary review cache v1\n")
            alias = directory / ("b" * 32 + ".mp4")
            os.link(external, alias)
            info = alias.stat()
            (directory / ".manifest.json").write_text(json.dumps({alias.name: {
                "device": info.st_dev, "inode": info.st_ino, "sha256": hashlib.sha256(b"preservar").hexdigest()}}),
                encoding="utf-8")
            review = RestartableReview(root)
            try:
                self.assertFalse(review.manager._paths)
                with self.assertRaises(CliError):
                    review.serve(review.lease(), WINDOW_FRAMES[:1])
                self.assertEqual(external.read_bytes(), b"preservar")
                self.assertEqual(alias.read_bytes(), b"preservar")
                self.assertEqual((directory / ".owner").read_bytes(), b"MovIA temporary review cache v1\n")
            finally:
                review.stop()
                alias.unlink()

    def test_continuous_audio_is_not_part_of_the_window_cache(self):
        """P11: o áudio é gerado do cursor e nada dele é gravado ou indexado; só janelas de vídeo persistem."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4")
                audio = client.get(f"/api/review/audio?lease={token}&t=0")
                self.assertEqual(audio.status, 200, audio.body)
                self.assertEqual(cache_files(root, ".mp4"), [])
                self.assertEqual(client.get(f"/api/review/video?lease={token}&frame=0").status, 200)
                kinds = {entry.get("kind") for name, entry in read_manifest(root).items() if name.endswith(".mp4")}
                self.assertEqual(kinds, {"window"})
                self.assertEqual(len(cache_files(root, ".mp4")), 1)

    def test_a_replaced_cache_file_does_not_block_other_deletions_and_is_never_served_or_deleted(self):
        """P17: a identidade divergente de uma entrada vira quarentena; as outras exclusões seguem e a duvidosa fica."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                first = review.serve(review.lease(), WINDOW_FRAMES[:2])
                doubtful, other = first[0][0], first[1][0]
                copy = root / ".tmp" / "copia-do-operador"
                copy.write_bytes(doubtful.read_bytes())
                os.replace(copy, doubtful)  # mesmos bytes, outra identidade: o arquivo deixou de ser o que o job criou
                content = doubtful.read_bytes()
                # O que a vigia do plano faz a cada versão validada.
                protect_validated_sources(root, review.snapshot.validation["sources"])
                self.assertNotIn(doubtful.name, read_manifest(root))
                review.manager._retire_path(other)  # antes: PLAYBACK_FAILED por causa da entrada divergente
                self.assertFalse(other.exists())
                self.assertEqual(doubtful.read_bytes(), content, "a quarentena apagou ou alterou o arquivo")
                with counted_spawns() as spawned:
                    again = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                self.assertFalse(again[4], "o arquivo em quarentena foi servido")
                self.assertNotEqual(again[0], doubtful)
                self.assertEqual(len(spawned), 1)
                self.assertEqual(doubtful.read_bytes(), content)
            finally:
                review.stop()

    def test_a_replaced_cache_file_without_a_watcher_pass_is_still_not_served_and_not_deleted(self):
        """O arquivo trocado nunca é servido nem apagado, mesmo se a vigia ainda não o pôs em quarentena."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                first = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                copy = root / ".tmp" / "copia-do-operador"
                copy.write_bytes(first[0].read_bytes())
                os.replace(copy, first[0])
                content = first[0].read_bytes()
                again = review.serve(review.lease(), WINDOW_FRAMES[:1])[0]
                self.assertFalse(again[4])
                self.assertNotEqual(again[0], first[0])
                self.assertEqual(first[0].read_bytes(), content)
            finally:
                review.stop()

    def test_plan_edit_is_published_and_a_window_is_composed_after_a_cache_file_was_replaced(self):
        """F1 com servidor real: trocar um arquivo do cache não faz a tela perder as edições do plano."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4")
                self.assertEqual(client.get(f"/api/review/video?lease={token}&frame=0").status, 200)
                cached = cache_files(root, ".mp4")[0]
                os.replace(self._operator_file(root, cached), cached)
                content = cached.read_bytes()
                before = client.get("/api/state").json["data"]["plan"]["plan_sha256"]
                self.write_plan(root, text_plan(self.big_plan(), "Texto novo"))
                edited = wait_until(
                    lambda: (lambda data: data if data["plan"]["plan_sha256"] != before else None)(
                        client.get("/api/state").json["data"]),
                    message="a edição do plano não foi publicada")
                self.assertIsNone(edited["error"])
                plan = edited["plan"]
                body = json.dumps({"plan_sha256": plan["plan_sha256"], "sources_fingerprint": plan["sources_fingerprint"],
                                   "res": "1/4", "t": "0"}).encode()
                lease = client.request("POST", "/api/review/open", body=body, headers=origin).json["data"]["lease"]
                served = client.get(f"/api/review/video?lease={lease}&frame=0")
                self.assertEqual((served.status, served.headers["x-editor-cache"]), (200, "miss"))
                self.assertEqual(cached.read_bytes(), content)

    def test_a_source_ceded_from_the_cache_is_never_deleted_even_after_it_is_replaced_and_quarantined(self):
        """P17: a cessão de fonte continua valendo; trocado o arquivo, a entrada sai do manifesto e nada o apaga."""
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                served = review.serve(review.lease(), WINDOW_FRAMES[:2])
                ceded, other = served[0][0], served[1][0]
                replacement = self.big_plan()
                replacement["sources"] = [{"id": "main", "kind": "video", "path": str(ceded)}]
                replacement["segments"] = replacement["segments"][:1]
                replacement["segments"][0]["video"].update(in_s=0, out_s=1, fit="contain")
                replacement["segments"][0]["audio"] = {"mode": "mute", "tracks": []}
                self.write_plan(root, replacement)
                review.refresh()
                protect_validated_sources(root, review.snapshot.validation["sources"])
                self.assertTrue(read_manifest(root)[ceded.name].get("protected"))
                with self.assertRaises(CliError):
                    review.manager._retire_path(ceded)
                content = ceded.read_bytes()
                os.replace(self._operator_file(root, ceded), ceded)
                protect_validated_sources(root, review.snapshot.validation["sources"])
                self.assertNotIn(ceded.name, read_manifest(root))
                review.manager._retire_path(other)  # a entrada duvidosa não bloqueia a exclusão das outras
                self.assertFalse(other.exists())
                with self.assertRaises(CliError):
                    review.manager._retire_path(ceded)
                with self.assertRaises(CliError):
                    cleanup_review(root)
                self.assertEqual(ceded.read_bytes(), content)
            finally:
                self.write_plan(root, self.big_plan())
                review.stop()

    @staticmethod
    def _operator_file(root, original):
        """Cópia do arquivo em `.tmp` (fora do cache), para trocá-lo por `os.replace` e mudar só a identidade."""
        copy = root / ".tmp" / "copia-do-operador"
        copy.write_bytes(original.read_bytes())
        return copy


# --- Phase 9, passo 6: teto por trabalho do cache da revisão (A8) ------------------------------------------


def directory_bytes(root):
    """Soma independente do que `.tmp/.review-cache` ocupa: todo arquivo regular direto dele, sem seguir links."""
    return sum(item.stat().st_size for item in (root / ".tmp" / CACHE_DIRECTORY).iterdir()
               if item.is_file() and not item.is_symlink())


def stamp(manager, path, moment):
    """Fixa o último uso da janela publicada em `path`, que é o que ordena o descarte (das menos usadas recentemente)."""
    with manager._lock:
        key = next(key for key, value in manager._paths.items() if value[0] == path)
        manager._paths[key] = (*manager._paths[key][:3], moment)


GHOST_SOURCE_KEY = ("C:\\fantasma\\fonte.mp4", 1, 2)
"""Validade de uma fonte que nenhuma versão usa: o proxy dela é o que o teto descarta, depois das janelas."""


def add_fake_proxy(root, manager, source_key, moment):
    """Proxy automático de mentira (bytes quaisquer), registrado no manifesto e no índice com a validade de `source_key`.

    Serve ao teste da ordem do descarte sem pagar a codificação de um proxy real: o que importa ali é a posição do
    proxy na ordem e se a fonte dele é usada pela versão exibida, não o conteúdo do arquivo.
    """
    directory = review_module._cache_directory(root)  # cria a árvore própria (marcador) se ainda não existir
    path = directory / (hashlib.sha256(repr(source_key).encode()).hexdigest()[:32] + ".mp4")
    payload = b"proxy automatico de mentira " * 300
    path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    review_module._record_owned(path, digest, {"kind": "proxy", "key": review_module._proxy_entry_key(source_key),
                                               "source": {"path": source_key[0], "size": source_key[1],
                                                          "mtime_ns": source_key[2]}})
    with manager._lock:
        manager._auto[source_key] = (path, digest, moment)
    return path


def with_ceiling(value):
    """Troca o teto por trabalho (constante do produto, 30 GiB) por `value` bytes, só dentro do bloco."""
    return patch.object(review_module, "REVIEW_CACHE_CEILING_BYTES", value)


@contextmanager
def behind_a_junction(link, moved):
    """Move o diretório real `link` para `moved` e deixa em `link` uma junction para ele (Windows); devolve tudo ao sair.

    É o ataque realista contra o descarte: o conteúdo (arquivos, manifesto, numeração de arquivo) é o mesmo que o
    gerenciador conhece, então toda conferência de identidade passa, e só a recusa de reparse point impede que o descarte
    apague, por esse caminho, o que está fisicamente fora de `.tmp/.review-cache`.
    """
    os.rename(link, moved)
    make_directory_link(link, moved)
    try:
        yield
    finally:
        remove_directory_link(link)  # remove só a junction
        os.rename(moved, link)


def directory_files(directory):
    """Conteúdo (nome e bytes) de cada arquivo regular direto de `directory`, para provar que nada mudou."""
    return {item.name: item.read_bytes() for item in sorted(directory.iterdir()) if item.is_file()}


class CacheCeilingTests(BigSourceTestCase):
    """A8: acima do teto por trabalho o cache volta a caber descartando na ordem da decisão 5 da spec (janelas que nenhuma
    versão usa, das menos usadas recentemente para as mais, e por último proxies), sem apagar o que a versão exibida usa.

    Os testes não precisam de um disco de 30 GiB: o teto é injetado e os tamanhos vêm dos arquivos reais do cache.
    """

    def versions(self, root):
        """Versão 1 (texto "Primeiro texto") servida inteira e a versão 2 vigente, com um vínculo só nela (a página recarregou).

        Devolve `(revisão, janelas da versão 1, vínculo da versão 2)`. As janelas 0 e 1 da versão 1 já não são usadas por
        versão nenhuma; as 2 e 3 são as mesmas nas duas versões (o texto vai de 4 a 6 s), então a versão exibida as usa.
        """
        self.install(root, text_plan(self.big_plan(), "Primeiro texto"), names=("big.mp4",))
        review = RestartableReview(root)
        old = review.lease()
        v1 = review.serve(old)
        self.write_plan(root, text_plan(self.big_plan(), "Segundo texto"))
        review.refresh()
        review.manager.close(review.session, old.token)
        return review, v1, review.lease()

    def test_the_ceiling_counts_every_file_of_the_cache_tree_including_the_quarantine(self):
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                review.serve(review.lease(), WINDOW_FRAMES[:2])
                directory = root / ".tmp" / CACHE_DIRECTORY
                self.assertEqual(review_module._cache_bytes(directory), directory_bytes(root))
                quarantined = directory / ("c" * 32 + ".mp4")
                quarantined.write_bytes(os.urandom(4321))  # fora do manifesto: quarentena
                (directory / ("d" * 32 + ".part")).write_bytes(b"x" * 100)  # preparo em andamento
                self.assertEqual(review_module._cache_bytes(directory), directory_bytes(root))
                self.assertGreaterEqual(directory_bytes(root), 4321 + 100)
            finally:
                review.stop()

    def test_the_ceiling_discards_unused_windows_least_recently_used_first_and_only_as_much_as_needed(self):
        with ui_workdir() as root:
            review, v1, lease = self.versions(root)
            try:
                manager = review.manager
                w0a, w1a, w2, w3 = (window[0] for window in v1)
                v2 = review.serve(lease, WINDOW_FRAMES[:2])  # recompõe as janelas 0 e 1 da versão 2
                w0b, w1b = v2[0][0], v2[1][0]
                used = {w0b, w1b, w2, w3}
                stamp(manager, w0a, 20.0)
                stamp(manager, w1a, 10.0)  # a menos recente das duas que ninguém usa
                total = directory_bytes(root)
                with with_ceiling(total):  # cabe no limite exato: nada sai
                    manager._enforce_ceiling(w1b)
                self.assertTrue(all(path.exists() for path in (w0a, w1a, *used)))
                with with_ceiling(total - w1a.stat().st_size):  # basta tirar a menos usada recentemente
                    manager._enforce_ceiling(w1b)
                self.assertFalse(w1a.exists(), "a janela menos usada recentemente devia sair primeiro")
                self.assertTrue(w0a.exists(), "saiu mais do que o necessário para caber no teto")
                with with_ceiling(directory_bytes(root) - 1):
                    manager._enforce_ceiling(w1b)
                self.assertFalse(w0a.exists())
                with with_ceiling(1):  # impossível de cumprir: só o que a versão exibida usa sobra, e fica
                    manager._enforce_ceiling(w1b)
                self.assertTrue(all(path.exists() for path in used), "o descarte apagou o que a versão exibida usa")
                self.assertEqual({value[0] for value in manager._paths.values()}, used)
                self.assertEqual({name for name, entry in read_manifest(root).items() if entry.get("kind") == "window"},
                                 {path.name for path in used})
                again = review.serve(lease)
                self.assertEqual([window[4] for window in again], [True] * 4, "o que ficou continua sendo servido do cache")
            finally:
                review.stop()

    def test_publishing_above_the_ceiling_discards_what_no_version_uses_and_serves_the_new_window(self):
        with ui_workdir() as root:
            review, v1, lease = self.versions(root)
            try:
                w0a, w1a, w2, w3 = (window[0] for window in v1)
                with with_ceiling(1):
                    published = review.manager.video(lease, 0)  # a janela 0 da versão 2: publica e aplica o teto
                self.assertFalse(published[4])
                self.assertTrue(published[0].is_file())
                self.assertFalse(w0a.exists() or w1a.exists(), "publicar acima do teto não descartou o que ninguém usa")
                self.assertTrue(w2.exists() and w3.exists(), "o teto apagou janelas que a versão exibida usa")
                self.assertTrue(review.manager.video(lease, 0)[4], "a janela recém-publicada deveria ser servida do cache")
                self.assertEqual(cache_files(root, ".part"), [])
            finally:
                review.stop()

    def test_the_ceiling_never_discards_what_the_displayed_version_uses(self):
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            review = RestartableReview(root)
            try:
                lease = review.lease()
                with with_ceiling(1):
                    served = review.serve(lease)
                self.assertEqual([window[4] for window in served], [False] * 4, "o teto fez a publicação falhar")
                self.assertEqual(len(cache_files(root, ".mp4")), 4)
                self.assertTrue(all(window[0].exists() for window in served))
                self.assertEqual([window[4] for window in review.serve(lease)], [True] * 4)
            finally:
                review.stop()

    def test_the_window_just_published_and_a_window_being_sent_are_never_discarded(self):
        with ui_workdir() as root:
            review, v1, lease = self.versions(root)
            try:
                manager = review.manager
                w0a, w1a = v1[0][0], v1[1][0]
                stamp(manager, w0a, 20.0)
                stamp(manager, w1a, 10.0)
                with with_ceiling(1), manager.open_video(lease, w1a):  # w1a está sendo enviada ao navegador agora
                    manager._enforce_ceiling(w0a)  # w0a acabou de ser publicada
                self.assertTrue(w0a.exists() and w1a.exists())
                with with_ceiling(1):
                    manager._enforce_ceiling(w0a)  # terminado o envio, só a recém-publicada fica
                self.assertTrue(w0a.exists())
                self.assertFalse(w1a.exists())
            finally:
                review.stop()

    def test_quarantined_files_count_toward_the_ceiling_but_are_never_deleted_by_it(self):
        with ui_workdir() as root:
            review, v1, lease = self.versions(root)
            try:
                manager = review.manager
                w0a, w1a = v1[0][0], v1[1][0]
                keep = review.serve(lease, WINDOW_FRAMES[:1])[0][0]
                stamp(manager, w0a, 20.0)
                stamp(manager, w1a, 10.0)
                managed = directory_bytes(root)
                with with_ceiling(managed):
                    manager._enforce_ceiling(keep)
                self.assertTrue(w0a.exists() and w1a.exists(), "o cache cabia no teto sem a quarentena")
                # Um arquivo que não se prova próprio (fora do manifesto) ocupa o disco do trabalho: conta no teto, mas o
                # teto nunca o apaga. Com ele o cache passa do limite por mais do que a menos usada libera.
                quarantined = root / ".tmp" / CACHE_DIRECTORY / ("c" * 32 + ".mp4")
                payload = os.urandom(w1a.stat().st_size + 1)
                quarantined.write_bytes(payload)
                with with_ceiling(managed):
                    manager._enforce_ceiling(keep)
                self.assertFalse(w1a.exists() or w0a.exists(), "a quarentena não entrou na conta do teto")
                self.assertEqual(quarantined.read_bytes(), payload, "o teto apagou um arquivo que não prova ser próprio")
            finally:
                review.stop()

    def test_unused_proxies_go_after_every_unused_window_and_proxies_of_the_displayed_version_stay(self):
        with ui_workdir() as root:
            review, v1, lease = self.versions(root)
            try:
                manager = review.manager
                w0a, w1a, w2 = v1[0][0], v1[1][0], v1[2][0]
                stamp(manager, w0a, 50.0)
                stamp(manager, w1a, 60.0)
                shown = manager._source_key(review.snapshot.validation["sources"][0])
                unused_proxy = add_fake_proxy(root, manager, GHOST_SOURCE_KEY, 1.0)  # a mais antiga de todas
                shown_proxy = add_fake_proxy(root, manager, shown, 2.0)
                order = (w0a, w1a, unused_proxy)
                for position, expected in enumerate(order, start=1):
                    with with_ceiling(directory_bytes(root) - expected.stat().st_size):
                        manager._enforce_ceiling(w2)
                    self.assertEqual([path.exists() for path in order], [index >= position for index in range(len(order))],
                                     "saiu algo fora da ordem (as janelas antes dos proxies, mesmo o proxy sendo mais antigo)")
                with with_ceiling(1):
                    manager._enforce_ceiling(w2)
                self.assertTrue(shown_proxy.exists(), "o proxy da fonte da versão exibida foi apagado")
                self.assertEqual(set(manager._auto), {shown})
            finally:
                review.stop()

    def test_publishing_an_automatic_proxy_above_the_ceiling_discards_the_unused_proxy_and_keeps_the_new_one(self):
        """O teto também vale quando o derivado publicado é um proxy automático (a outra publicação do gerenciador)."""
        with ui_workdir() as root:
            make_source(root / "sources" / "big.mp4", "1920x1080")
            write_plan(root, ["big"])
            review = RestartableReview(root)
            try:
                manager = review.manager
                lease = review.lease()
                unused_proxy = add_fake_proxy(root, manager, GHOST_SOURCE_KEY, 1.0)
                shown = manager._source_key(review.snapshot.validation["sources"][0])
                with with_ceiling(1):
                    manager._schedule_proxy(lease, ("big",))  # sem janela publicada antes: só o proxy aplica o teto
                    wait_until(lambda: shown in manager._auto and not manager._auto_jobs, timeout_s=90,
                               message="o proxy automático não ficou pronto")
                self.assertFalse(unused_proxy.exists(), "publicar o proxy acima do teto não descartou o proxy que ninguém usa")
                self.assertNotIn(GHOST_SOURCE_KEY, manager._auto)
                self.assertTrue(manager._auto[shown][0].is_file(), "o teto apagou o proxy recém-publicado")
            finally:
                review.stop()

    @unittest.skipUnless(os.name == "nt", "junction é um recurso do Windows")
    def test_the_ceiling_and_disk_pressure_never_delete_through_a_junction_that_replaces_the_cache_or_an_ancestor(self):
        """Troca depois da adoção: `.tmp/.review-cache`, ou `.tmp`, vira junction para o diretório real, que fica fora do cache."""
        for where in ("cache", "ancestor"):
            with self.subTest(where=where), ui_workdir() as root, ui_workdir() as elsewhere:
                review, v1, lease = self.versions(root)
                try:
                    manager = review.manager
                    keep = v1[2][0]
                    if where == "cache":
                        link, moved = root / ".tmp" / CACHE_DIRECTORY, elsewhere / "cache-movido"
                        real = moved
                    else:
                        link, moved = root / ".tmp", elsewhere / "tmp-movido"
                        real = moved / CACHE_DIRECTORY
                    with behind_a_junction(link, moved):
                        before = directory_files(real)
                        self.assertGreaterEqual(len(before), 6, "a árvore movida devia ter as janelas e o manifesto")
                        with with_ceiling(1):
                            manager._enforce_ceiling(keep)  # as janelas da versão 1 são candidatas: o teto não chega a elas
                        self.assertFalse(manager._evict_inactive(), "a pressão de disco apagou algo através da junction")
                        self.assertEqual(directory_files(real), before, "algo foi apagado ou alterado através da junction")
                finally:
                    review.stop()

    @unittest.skipUnless(os.name == "nt", "junction é um recurso do Windows")
    def test_unlink_created_refuses_a_path_under_a_junction(self):
        """A guarda de reparse point de `_unlink_created` vale sozinha: ela também serve ao `.part` e ao rollback da publicação."""
        with ui_workdir() as root, ui_workdir() as elsewhere:
            review, v1, lease = self.versions(root)
            try:
                window = v1[0][0]
                identity = window.stat()
                with behind_a_junction(root / ".tmp" / CACHE_DIRECTORY, elsewhere / "cache-movido"):
                    with self.assertRaises(CliError):
                        review.manager._unlink_created(window, identity)
                    self.assertTrue(window.is_file())
            finally:
                review.stop()

    def test_the_window_video_just_returned_is_not_discarded_before_the_caller_opens_it(self):
        """Corrida: sob pressão `_evict_inactive` descartava a janela que `video()` acabou de devolver antes de `open_video()`
        marcá-la como lida (o servidor chama um depois do outro, sem a trava no meio).

        O servidor pede a marca com `hold=True`; `served` simula essa chamada. A marca vale por
        `SERVED_WINDOW_GRACE_S` e termina quando `open_video` assume a proteção.
        """
        grace = review_module.SERVED_WINDOW_GRACE_S
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            snapshot = PlanState(root)._validate()
            now = [100.0]
            manager = ReviewManager(root, current=lambda: snapshot, clock=lambda: now[0])
            store = SessionStore()
            session = store.open()
            try:
                lease = manager.get(session, manager.open(session, snapshot, "1/4", 0)["lease"])

                def served(frame=0):
                    """O que o servidor faz: `video()` pedindo a marca (`hold`), e só depois `open_video`."""
                    return manager.video(lease, frame, hold=True)

                published = served()  # publica a janela e a marca como servida
                self.assertFalse(published[4])
                self.assertFalse(manager._evict_inactive(), "descartou a janela que `video()` acabou de devolver")
                self.assertTrue(published[0].is_file())
                now[0] += grace + 1  # ninguém abriu a janela: a marca expira
                hit = served()  # o acerto de cache também a marca de novo
                self.assertTrue(hit[4])
                self.assertFalse(manager._evict_inactive(), "descartou a janela de um acerto de cache recém-devolvido")
                self.assertTrue(hit[0].is_file())
                with manager.open_video(lease, hit[0]):
                    with manager._lock:
                        self.assertNotIn(hit[0], manager._served_until, "a marca devia ceder à leitura de verdade")
                    self.assertFalse(manager._evict_inactive(), "descartou a janela que está sendo enviada")
                self.assertTrue(manager._evict_inactive(), "terminado o envio a janela volta a poder ser descartada")
                self.assertFalse(hit[0].exists())
                # Quem não pede a marca (pré-carga, chamador direto) não abre a janela depois: nada a protege do descarte.
                direct = manager.video(lease, 0)
                self.assertFalse(direct[4])
                self.assertTrue(manager._evict_inactive())
                self.assertFalse(direct[0].exists())
            finally:
                manager.shutdown()
                store.close_all()

    def test_the_server_asks_for_the_hold_so_pressure_before_open_video_cannot_discard_the_window_it_returns(self):
        """Caminho do servidor: a pressão de disco que chega entre `video()` e `open_video()` não leva a janela devolvida.

        Sem o `hold=True` que `server.py` passa a `video()` a janela cai nesse intervalo, `open_video` não a encontra e a
        resposta vira erro; o teste faz a pressão chegar exatamente ali, sem depender de tempo.
        """
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with serving(root) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4")
                first = client.get(f"/api/review/video?lease={token}&frame=0")
                self.assertEqual((first.status, first.headers["x-editor-cache"]), (200, "miss"))
                real_open = ReviewManager.open_video
                evicted = []

                def open_after_pressure(manager, lease, path):
                    """A pressão de disco do outro pedido, no intervalo entre `video()` e `open_video()`."""
                    with manager._lock:
                        evicted.append(manager._evict_inactive())
                    return real_open(manager, lease, path)

                with patch.object(ReviewManager, "open_video", open_after_pressure):
                    again = client.get(f"/api/review/video?lease={token}&frame=0")
                self.assertEqual(evicted, [False], "a pressão descartou a janela que o servidor acabara de receber")
                self.assertEqual((again.status, again.headers["x-editor-cache"]), (200, "hit"))
                self.assertEqual(again.body, first.body)

    def test_discarding_a_window_that_is_being_read_is_refused_and_it_stays_indexed(self):
        """O contrato de `_evict_one`: só devolve verdadeiro se o arquivo saiu; o que um envio está lendo fica."""
        with ui_workdir() as root:
            review, v1, lease = self.versions(root)
            try:
                manager = review.manager
                window = v1[1][0]
                key = next(key for key, value in manager._paths.items() if value[0] == window)
                with manager.open_video(lease, window):
                    with manager._lock:
                        self.assertIs(manager._evict_one("window", key, window), False)
                self.assertTrue(window.is_file())
                self.assertIn(key, manager._paths, "o que está sendo lido saiu do índice")
                self.assertNotIn(window, manager._retired_paths, "a leitura que terminar depois não deve apagá-lo")
            finally:
                review.stop()

    def test_an_unexpected_failure_while_applying_the_ceiling_never_reaches_who_published_and_is_logged_safely(self):
        secret = "segredo-do-teste"
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            snapshot = PlanState(root)._validate()
            lines = []
            manager = ReviewManager(root, current=lambda: snapshot, log=lines.append)
            store = SessionStore()
            session = store.open()
            try:
                lease = manager.get(session, manager.open(session, snapshot, "1/4", 0)["lease"])
                failing = patch.object(ReviewManager, "_displayed", side_effect=RuntimeError(f"{root} {secret}"))
                with with_ceiling(1), failing:
                    first = manager.video(lease, 0)
                    second = manager.video(lease, 125)
                self.assertTrue(first[0].is_file() and second[0].is_file(),
                                "o derivado publicado não pode falhar por causa do teto")
                self.assertTrue({first[0].name, second[0].name} <= set(read_manifest(root)))
                ceiling = [line for line in lines if "teto" in line]
                self.assertEqual(ceiling, ["ui: falha inesperada ao aplicar o teto do cache (RuntimeError)"],
                                 "uma linha segura, sem repetir a mesma falha a cada publicação")
                joined = "\n".join(lines)
                for private in (str(root), root.name, secret, lease.token):
                    self.assertNotIn(private, joined)
                self.assertTrue(manager.video(lease, 0)[4])
            finally:
                manager.shutdown()
                store.close_all()

    def test_the_ceiling_skips_a_candidate_it_cannot_delete_and_discards_the_next_one(self):
        with ui_workdir() as root:
            review, v1, lease = self.versions(root)
            alias = root / "sources" / "alias.mp4"
            try:
                manager = review.manager
                w0a, w1a = v1[0][0], v1[1][0]
                stamp(manager, w0a, 10.0)  # a primeira da fila, mas com alias físico: nenhuma exclusão a alcança
                stamp(manager, w1a, 20.0)
                os.link(w0a, alias)
                content = w0a.read_bytes()
                with with_ceiling(1):
                    manager._enforce_ceiling(v1[2][0])  # não levanta
                self.assertEqual(w0a.read_bytes(), content)
                self.assertFalse(w1a.exists(), "o teto desistiu no primeiro candidato recusado")
            finally:
                if alias.exists():
                    alias.unlink()
                review.stop()

    def test_the_discard_order_follows_the_spec_for_the_ceiling_and_for_disk_pressure(self):
        """Decisão 5: janelas que nenhuma versão usa, depois as da versão exibida (só sob pressão de disco, nunca pelo teto),
        e por último proxies, cada grupo das menos usadas recentemente para as mais."""
        with ui_workdir() as root:
            review, v1, lease = self.versions(root)
            try:
                manager = review.manager
                w0a, w1a, w2, w3 = (window[0] for window in v1)
                v2 = review.serve(lease, WINDOW_FRAMES[:2])
                w0b, w1b = v2[0][0], v2[1][0]
                for path, moment in ((w0a, 20.0), (w1a, 10.0), (w1b, 30.0), (w2, 35.0), (w3, 36.0), (w0b, 40.0)):
                    stamp(manager, path, moment)
                shown = manager._source_key(review.snapshot.validation["sources"][0])
                unused_proxy = add_fake_proxy(root, manager, GHOST_SOURCE_KEY, 1.0)
                shown_proxy = add_fake_proxy(root, manager, shown, 2.0)
                with manager._lock:
                    pressure = [path for _, _, path in manager._eviction_candidates(review_module.PRESSURE_DISCARD_ORDER)]
                    ceiling = [path for _, _, path in manager._eviction_candidates(review_module.CEILING_DISCARD_ORDER)]
                    skipping = [path for _, _, path in manager._eviction_candidates(
                        review_module.PRESSURE_DISCARD_ORDER, keep=w1a)]
                self.assertEqual(pressure, [w1a, w0a, w1b, w2, w3, w0b, unused_proxy, shown_proxy])
                self.assertEqual(ceiling, [w1a, w0a, unused_proxy])
                self.assertEqual(skipping, [w0a, w1b, w2, w3, w0b, unused_proxy, shown_proxy])
                # Passo 8b (assertivas alteradas de propósito): o áudio contínuo do episódio virou derivado do cache e ganhou grupos
                # próprios (`unused_audio` e `displayed_audio`), que entram entre as janelas e os proxies; a ordem relativa de
                # janelas e proxies, a que este teste prova com os candidatos reais acima, não mudou. Phase 15 (D5): o ganho de
                # normalização ganhou `unused_gains` e `displayed_gains`, os últimos de cada ordem (o teto só descarta o não
                # usado), e a ordem relativa de janelas, áudio e proxies também não mudou.
                self.assertEqual(review_module.CEILING_DISCARD_ORDER,
                                 ("unused_windows", "unused_audio", "unused_proxies", "unused_gains"))
                self.assertEqual(review_module.PRESSURE_DISCARD_ORDER,
                                 ("unused_windows", "unused_audio", "displayed_windows", "unused_proxies", "displayed_audio",
                                  "displayed_proxies", "unused_gains", "displayed_gains"))
            finally:
                review.stop()


class DiskPressureProxyTests(UiTestCase):
    """A9 no proxy automático: o FFmpeg sem espaço descarta o permitido e então para com o erro seguro, sem publicar nada."""

    def test_ffmpeg_out_of_space_in_an_automatic_proxy_discards_what_is_allowed_and_stops_with_the_safe_error(self):
        with ui_workdir() as root:
            make_source(root / "sources" / "big.mp4", "1920x1080")
            write_plan(root, ["big"])
            snapshot = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: snapshot)
            store = SessionStore()
            session = store.open()
            source = root / "sources" / "big.mp4"
            source_before = hashlib.sha256(source.read_bytes()).hexdigest()
            full_disk = [sys.executable, "-c", "import sys; sys.stderr.write('Error writing: No space left on device'); sys.exit(1)"]

            def spawn_without_space(arguments, **keywords):
                """O FFmpeg do proxy que acaba com a mensagem de disco cheio, sem tocar no disco do teste."""
                return subprocess.Popen(full_disk, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

            try:
                lease = manager.get(session, manager.open(session, snapshot, "1/4", 0)["lease"])
                discardable = add_fake_proxy(root, manager, GHOST_SOURCE_KEY, 1.0)
                with patch.object(playback, "spawn_ffmpeg", spawn_without_space):
                    manager._schedule_proxy(lease, ("big",))
                    wait_until(lambda: not manager._auto_jobs, message="o job do proxy não terminou")
                self.assertFalse(discardable.exists(), "o descarte permitido não foi feito antes de desistir")
                self.assertIsNotNone(manager._storage_error, "o proxy sem espaço não registrou o erro seguro")
                self.assertEqual(manager._storage_error.message, "Não há espaço suficiente para preparar a revisão.")
                self.assertEqual(manager._auto, {}, "um proxy parcial foi indexado")
                self.assertEqual(cache_files(root, ".mp4"), [])
                self.assertEqual(cache_files(root, ".part"), [])
                with self.assertRaises(CliError) as caught:
                    manager.video(lease, 0)
                self.assertEqual((caught.exception.code, caught.exception.message),
                                 ("PLAYBACK_FAILED", "Não há espaço suficiente para preparar a revisão."))
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), source_before)
            finally:
                manager.shutdown()
                store.close_all()


# --- Phase 9, passo 4: entrega progressiva da janela do cursor e GPU da revisão ----------------------------


def stream_window(harness, client, token, frame, *, priority=None):
    """Pede a janela como o navegador (HTTP/1.1) e devolve `(conexão, resposta)` com os cabeçalhos já lidos."""
    connection = http.client.HTTPConnection("127.0.0.1", harness.port, timeout=60)
    suffix = f"&priority={priority}" if priority else ""
    connection.request("GET", f"/api/review/video?lease={token}&frame={frame}{suffix}",
                       headers={"Cookie": client.cookie})
    return connection, connection.getresponse()


def raw_http10_window(harness, client, token, frame):
    """Pedido HTTP/1.0 por soquete (cliente que não entende `chunked`): `(cabeçalhos em minúsculas, corpo)`."""
    with socket.create_connection(("127.0.0.1", harness.port), timeout=60) as connection:
        connection.sendall(f"GET /api/review/video?lease={token}&frame={frame} HTTP/1.0\r\n"
                           f"Host: 127.0.0.1:{harness.port}\r\nCookie: {client.cookie}\r\n\r\n".encode())
        data = b""
        while chunk := connection.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    return lines[0], {line.split(":", 1)[0].lower(): line.split(":", 1)[1].strip() for line in lines[1:]}, body


def close_stream(connection, response):
    """Fecha o soquete do pedido: com `Connection: close` a resposta é dona dele (o `getresponse` já soltou a conexão)."""
    response.close()
    connection.close()


INTERRUPTED = (http.client.IncompleteRead, ConnectionError, http.client.RemoteDisconnected)
"""O que o navegador (e o `http.client`) vê quando a resposta `chunked` acaba sem o terminador."""


def ffmpeg_arguments_without_gpu(arguments):
    """O mesmo comando do FFmpeg lido pela CPU: tira o NVDEC da janela e troca o proxy NVENC pelo de `libx264`.

    Permite provar, em qualquer máquina, o caminho que o produto monta para a GPU sem depender de ela existir:
    o teste registra o comando pedido e executa o equivalente em software.
    """
    items = list(arguments)
    if "h264_nvenc" in items:
        converted = proxy_module_arguments(items)
        if "-readrate" in items:
            # O teste pode ter limitado a leitura (`throttled_ffmpeg`); o comando equivalente mantém o limite.
            position = converted.index("-i")
            converted[position:position] = ["-readrate", items[items.index("-readrate") + 1]]
        return converted
    while "-hwaccel" in items:
        position = items.index("-hwaccel")
        del items[position:position + 2]
    return items


def proxy_module_arguments(items):
    """Comando de CPU do proxy automático com a mesma fonte e o mesmo temporário do comando de GPU recebido."""
    from editor.render import proxy as proxy_module
    return proxy_module._ffmpeg_arguments(Path(items[items.index("-i") + 1]), Path(items[-1]))


@contextmanager
def gpu_detected(*, usable=True, failing=lambda arguments: False):
    """Declara a GPU detectada (ou não) e registra cada FFmpeg criado, com o modo de aceleração pedido.

    `failing(argumentos)` decide quais comandos de GPU o teste faz falhar na hora (FFmpeg que sai com erro, como um
    NVENC ou um NVDEC sem driver); os demais rodam de verdade, em software. Devolve `(contagem de detecções,
    comandos pedidos)`.
    """
    real = playback.spawn_ffmpeg
    detections = []
    requested = []

    def spawn(arguments, **keywords):
        items = [str(item) for item in arguments]
        requested.append(items)
        if ("-hwaccel" in items or "h264_nvenc" in items) and failing(items):
            return real(["-hide_banner", "-loglevel", "error", "-i", "arquivo-que-nao-existe.mp4", "-f", "null", "-"],
                        **keywords)
        return real(ffmpeg_arguments_without_gpu(items), **keywords)

    def detect():
        detections.append(True)
        return usable

    with patch.object(playback, "spawn_ffmpeg", spawn), patch("editor.ui.review.detect_gpu", detect):
        yield detections, requested


def window_commands(requested):
    """Comandos de janela de vídeo da revisão (os únicos com `-frames:v`) entre os FFmpeg registrados."""
    return [items for items in requested if "-frames:v" in items]


def proxy_commands(requested):
    """Comandos de proxy automático (os que escrevem `-f mp4` com cópia de áudio) entre os FFmpeg registrados."""
    return [items for items in requested if "-enc_time_base" in items]


class ProgressiveWindowTests(BigSourceTestCase):
    """A19 e A4 na entrega: a janela do cursor sai enquanto o FFmpeg codifica e só é publicada depois de validada.

    O pedido do cursor (`priority` padrão) de um cliente HTTP/1.1 recebe a janela em `chunked`, com os cabeçalhos
    depois do segmento de inicialização mais o primeiro fragmento (o codec MSE sai do `avcC` dele). Falha de
    validação ou do FFmpeg depois do primeiro fragmento interrompe a resposta sem o terminador, e nada é
    publicado nem servido do cache. Acerto de cache, antecipação e cliente HTTP/1.0 seguem com `Content-Length`.
    """

    def serve_one(self):
        """Contexto com o trabalho do vídeo grande, o servidor e um vínculo aberto na resolução cheia."""
        stack = contextlib.ExitStack()
        root = stack.enter_context(ui_workdir())
        self.install(root, self.big_plan(), names=("big.mp4",))
        harness = stack.enter_context(serving(root))
        client = harness.client()
        token, session, _ = open_review(harness, client)
        return stack, root, harness, client, token, session

    def test_the_cursor_window_reaches_the_browser_before_the_encoder_ends_and_is_published_after_validation(self):
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            with throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
                    self.assertIsNone(response.getheader("Content-Length"))
                    self.assertEqual(response.getheader("X-Editor-Cache"), "miss")
                    self.assertEqual(response.getheader("X-Editor-First-Frame"), "0")
                    self.assertEqual(response.getheader("X-Editor-End-Frame"), "125")
                    self.assertEqual(response.getheader("X-Editor-Rate"), "25")
                    head = response.read1(65536)
                    self.assertTrue(head.startswith(b"\x00\x00") and b"ftyp" in head[:16] and b"moov" in head[:512])
                    self.assertTrue(review_children(session), "o FFmpeg já tinha terminado quando o primeiro fragmento chegou")
                    self.assertEqual(cache_files(root, ".mp4"), [], "algo foi publicado antes da validação")
                    self.assertFalse(harness.server.review._paths)
                    body = head + response.read()
                finally:
                    close_stream(connection, response)
            published = cache_files(root, ".mp4")
            self.assertEqual(len(published), 1)
            self.assertEqual(published[0].read_bytes(), body)
            self.assertEqual(response.getheader("X-Editor-Codec"), actual_codec(published[0], "v:0"))
            self.assertEqual(cache_files(root, ".part"), [])
            hit = client.get(f"/api/review/video?lease={token}&frame=0")
            self.assertEqual(hit.headers["x-editor-cache"], "hit")
            self.assertEqual(hit.headers["content-length"], str(len(body)))
            self.assertEqual(hit.body, body)

    def test_validation_failure_after_the_first_fragment_interrupts_the_response_and_publishes_nothing(self):
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            def refuse(path, render):
                raise playback.playback_failed()

            with patch.object(ReviewManager, "_validate_video", staticmethod(refuse)):
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.read1(65536))
                    with self.assertRaises(INTERRUPTED):
                        response.read()
                finally:
                    close_stream(connection, response)
            wait_until(lambda: not harness.server.review._jobs, message="o job reprovado ficou registrado")
            self.assertEqual(cache_files(root, ".mp4"), [])
            self.assertEqual(cache_files(root, ".part"), [])
            self.assertFalse(harness.server.review._paths)
            wait_until(lambda: not session.slots._by_kind, message="a vaga do job reprovado não foi liberada")
            # Nunca servido do cache: o pedido seguinte refaz a janela e termina normalmente.
            again = client.get(f"/api/review/video?lease={token}&frame=0")
            self.assertEqual(again.status, 200)
            self.assertEqual(again.headers["x-editor-cache"], "miss")
            self.assertEqual(len(cache_files(root, ".mp4")), 1)

    def test_ffmpeg_failure_after_the_first_fragment_interrupts_the_response_and_publishes_nothing(self):
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            with throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    child = wait_until(lambda: new_review_child(session, ()), message="o FFmpeg da janela não estava vivo")
                    playback.kill_process(child)
                    with self.assertRaises(INTERRUPTED):
                        response.read()
                finally:
                    close_stream(connection, response)
            wait_until(lambda: not harness.server.review._jobs, message="o job com falha ficou registrado")
            wait_until(lambda: not session.slots._by_kind, message="a vaga não foi liberada depois da falha")
            self.assertEqual(cache_files(root, ".mp4"), [])
            self.assertEqual(cache_files(root, ".part"), [])
            self.assertFalse(harness.server.review._paths)

    def test_a18_an_interrupted_window_logs_the_stage_and_the_exception_types_once_without_private_data(self):
        """A18: a janela interrompida deixa uma linha com etapa e tipos; a repetição dentro de `FAILURE_LOG_REPEAT_S` não gera outra."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            secret = "segredo-do-teste"

            def refuse(path, render):
                raise playback.playback_failed() from ValueError(f"{root} {secret}")

            with patch.object(ReviewManager, "_validate_video", staticmethod(refuse)):
                for _ in range(2):
                    connection, response = stream_window(harness, client, token, 0)
                    try:
                        self.assertTrue(response.read1(65536))
                        with self.assertRaises(INTERRUPTED):
                            response.read()
                    finally:
                        close_stream(connection, response)
                    wait_until(lambda: not harness.server.review._jobs, message="o job reprovado ficou registrado")
            lines = [line for line in harness.logs if "janela da revisão" in line]
            # Phase 15 (A14, D7): a linha ganhou o código de saída do FFmpeg (0: ele terminou bem) e o motivo.
            self.assertEqual(
                lines, ["ui: janela da revisão interrompida na etapa validacao (saida=0, motivo=validacao_publicacao, "
                        "CliError causada por ValueError)"])
            joined = "\n".join(harness.logs)
            for private in (str(root), root.name, secret, token, harness.token, client.cookie):
                self.assertNotIn(private, joined)

    def test_a18_the_log_names_the_encoding_stage_when_the_ffmpeg_dies_after_the_first_fragment(self):
        """A18: a queda do FFmpeg depois do primeiro fragmento é registrada na etapa `codificacao`."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            with throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    child = wait_until(lambda: new_review_child(session, ()), message="o FFmpeg da janela não estava vivo")
                    playback.kill_process(child)
                    with self.assertRaises(INTERRUPTED):
                        response.read()
                finally:
                    close_stream(connection, response)
            wait_until(lambda: not harness.server.review._jobs, message="o job com falha ficou registrado")
            lines = [line for line in harness.logs if "janela da revisão" in line]
            # Phase 15 (D7): o código de saída é o do processo encerrado (nunca 0) e o motivo é a saída do FFmpeg.
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"^ui: janela da revisão interrompida na etapa codificacao \(saida=(?!0\b)-?\d+, "
                                       r"motivo=saida_ffmpeg, CliError\)$")

    def interrupted_lines(self, harness):
        """Linhas de janela interrompida que o servidor mandou ao log (a memória do harness)."""
        return [line for line in harness.logs if "janela da revisão" in line]

    def kill_window_encoder(self, harness, client, token, session):
        """Pede a janela do cursor, lê o primeiro fragmento e mata o FFmpeg dela; espera o job terminar."""
        with throttled_ffmpeg():
            connection, response = stream_window(harness, client, token, 0)
            try:
                self.assertTrue(response.read1(65536))
                child = wait_until(lambda: new_review_child(session, ()), message="o FFmpeg da janela não estava vivo")
                playback.kill_process(child)
                with self.assertRaises(INTERRUPTED):
                    response.read()
            finally:
                close_stream(connection, response)
        wait_until(lambda: not harness.server.review._jobs, message="o job com falha ficou registrado")

    def test_a14_the_interrupted_window_line_reaches_the_server_log_file_without_private_data(self):
        """A14 (servidor em processo do harness, com o log do harness trocado pelo `DiagnosticLog` real): etapa, código e motivo no arquivo."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            secret = "segredo-do-teste"
            diagnostic = ui_server.DiagnosticLog(root)
            harness.server._log = lambda line: (harness.logs.append(line), diagnostic.write(line))

            def refuse(path, render):
                raise playback.playback_failed() from ValueError(f"{root} {secret}")

            with patch.object(ReviewManager, "_validate_video", staticmethod(refuse)):
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    with self.assertRaises(INTERRUPTED):
                        response.read()
                finally:
                    close_stream(connection, response)
                wait_until(lambda: not harness.server.review._jobs, message="o job reprovado ficou registrado")
            content = (root / ".tmp" / "ui-server.log").read_text(encoding="utf-8")
            lines = [line for line in content.splitlines() if "janela da revisão" in line]
            self.assertEqual(len(lines), 1, content)
            self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ui: janela da revisão interrompida na etapa "
                                       r"validacao \(saida=0, motivo=validacao_publicacao, CliError causada por ValueError\)$")
            for private in (str(root), root.name, secret, token, harness.token, client.cookie):
                self.assertNotIn(private, content)

    def test_a15_the_ffmpeg_exit_is_logged_with_its_reason(self):
        """A15 (causa 1): o FFmpeg cai sozinho depois do primeiro fragmento, com código diferente de zero."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            self.kill_window_encoder(harness, client, token, session)
            lines = self.interrupted_lines(harness)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"na etapa codificacao \(saida=(?!0\b)-?\d+, motivo=saida_ffmpeg, ")

    def test_a15_a_plan_changed_before_publication_is_logged_as_validation_publication(self):
        """A15 (D7, plano trocado): `require_current` levanta `PLAN_INVALID` na publicação, depois do primeiro envio."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            changed = threading.Event()
            real = ReviewManager.require_current

            def require_current(manager, lease):
                if changed.is_set():
                    raise CliError(code="PLAN_INVALID", message="O plano mudou. Recarregue a revisão.", exit_code=EXIT_CODES["STATE"])
                return real(manager, lease)

            with patch.object(ReviewManager, "require_current", require_current), throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    changed.set()
                    with self.assertRaises(INTERRUPTED):
                        response.read()
                finally:
                    close_stream(connection, response)
                wait_until(lambda: not harness.server.review._jobs, message="o job com falha ficou registrado")
            lines = self.interrupted_lines(harness)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"na etapa publicacao \(saida=0, motivo=validacao_publicacao, CliError\)$")

    def test_a15_a_plan_change_that_stops_the_encoder_is_logged_as_validation_publication(self):
        """A15 (D7, plano trocado): a troca derruba o FFmpeg no meio da janela; o motivo é o da versão que deixou de valer, não `saida_ffmpeg`."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            changed = threading.Event()
            real = ReviewManager.require_current
            real_kill = playback.kill_process

            def require_current(manager, lease):
                if changed.is_set():
                    raise CliError(code="PLAN_INVALID", message="O plano mudou. Recarregue a revisão.", exit_code=EXIT_CODES["STATE"])
                return real(manager, lease)

            def kill(process):
                changed.set()
                return real_kill(process)

            with patch.object(ReviewManager, "require_current", require_current), patch.object(playback, "kill_process", kill):
                self.kill_window_encoder(harness, client, token, session)
            lines = self.interrupted_lines(harness)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"na etapa codificacao \(saida=(?!0\b)-?\d+, motivo=validacao_publicacao, ")

    def test_a15_a_failed_write_of_the_preparation_file_is_logged_as_validation_publication(self):
        """A15 (D7, falha de escrita): `_write_all` não consegue gravar depois do primeiro envio; o motivo é `validacao_publicacao` (disco, não cliente)."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            real = ReviewManager._write_all
            calls: list[int] = []

            def write_all(manager, output, data):
                calls.append(1)
                # A primeira escrita (cabeçalho da janela) passa e inicia o envio; a seguinte não grava nenhum byte.
                return real(manager, output if len(calls) == 1 else SimpleNamespace(write=lambda view: 0), data)

            with patch.object(ReviewManager, "_write_all", write_all), throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    with self.assertRaises(INTERRUPTED):
                        response.read()
                finally:
                    close_stream(connection, response)
                wait_until(lambda: not harness.server.review._jobs, message="o job com falha ficou registrado")
            lines = self.interrupted_lines(harness)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"na etapa codificacao \(saida=nenhum, motivo=validacao_publicacao, CliError\)$")

    def test_a15_a_preempted_slot_is_logged_with_its_reason(self):
        """A15 (causa 2): o cursor toma a vaga de uma janela já enviada; a preempção é simulada pelo registro das vagas."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            with patch.object(ProcessSlots, "was_preempted", lambda self, process: True):
                self.kill_window_encoder(harness, client, token, session)
            lines = self.interrupted_lines(harness)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"na etapa codificacao \(saida=(?!0\b)-?\d+, motivo=preempcao, ")

    def test_a15_an_abandoned_request_is_logged_with_its_reason(self):
        """A15 (causa 3): o navegador fecha a conexão no meio da janela e ninguém mais a quer."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            with throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    wait_until(lambda: new_review_child(session, ()), message="o FFmpeg da janela não estava vivo")
                finally:
                    close_stream(connection, response)
                wait_until(lambda: not harness.server.review._jobs, timeout_s=10,
                           message="o job abandonado ficou registrado")
            lines = self.interrupted_lines(harness)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"na etapa codificacao \(saida=-?\d+, motivo=abandono, ")

    def test_a15_an_abandon_followed_by_a_request_for_the_same_window_is_logged_as_abandon_and_keeps_the_gpu(self):
        """A15 (causa 3, scrub): o navegador aborta a janela e pede outra da MESMA janela antes de o dono conferir.

        A vigia mata o FFmpeg; o pedido novo vira interessado na mesma chave antes de o dono olhar `wanted()`. O motivo vem da
        marca posta na morte do processo (`cancel(abandoned=True)`), então sai `abandono`, nunca `saida_ffmpeg`, e o ramo
        de falha do FFmpeg (que pausaria a GPU, `_gpu_failed`) não roda. O atraso em `ProcessSlots.release` só abre a janela de
        tempo de forma determinística; a ordem dos eventos é a do uso real.
        """
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            real_release = ProcessSlots.release
            killed = threading.Event()
            second: dict[str, object] = {}
            gpu_failures: list[bool] = []

            def release(slots, kind, process):
                if kind.startswith("review-video-") and process.returncode not in (None, 0) and not killed.is_set():
                    killed.set()
                    time.sleep(1.0)  # o segundo pedido da mesma janela chega aqui
                return real_release(slots, kind, process)

            with patch.object(ProcessSlots, "release", release), throttled_ffmpeg(),                     patch.object(ReviewManager, "_gpu_failed", lambda self: gpu_failures.append(True)):
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    wait_until(lambda: new_review_child(session, ()), message="o FFmpeg da janela não estava vivo")
                finally:
                    close_stream(connection, response)  # o navegador abandona o pedido
                self.assertTrue(killed.wait(10), "a vigia não encerrou o FFmpeg do pedido abandonado")

                def again() -> None:
                    again_connection, again_response = stream_window(harness, client, token, 30)
                    second["status"] = again_response.status
                    try:
                        again_response.read()
                    except Exception as error:  # noqa: BLE001
                        second["error"] = type(error).__name__
                    close_stream(again_connection, again_response)

                thread = threading.Thread(target=again)
                thread.start()
                thread.join(120)
                self.assertFalse(thread.is_alive())
                wait_until(lambda: not harness.server.review._jobs, timeout_s=60, message="o job ficou registrado")
            lines = self.interrupted_lines(harness)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"na etapa codificacao \(saida=-?\d+, motivo=abandono, ")
            self.assertNotIn("saida_ffmpeg", lines[0])
            self.assertEqual(gpu_failures, [])
            self.assertEqual(second.get("status"), 200)

    def test_a15_only_a_cancel_marked_as_abandoned_makes_the_process_abandoned(self):
        """A marca de abandono vem de `cancel(abandoned=True)`; um cancelamento comum (plano trocado) não a põe."""
        slots = ProcessSlots()
        kind = "review-video-" + "0" * 64
        idle = ["-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "anullsrc=r=8000", "-t", "600",
                "-f", "null", "-"]
        plain = slots.start(kind, idle)
        try:
            slots.cancel(kind)
            plain.wait(timeout=10)
            self.assertFalse(slots.was_abandoned(plain))
            finalize_process(plain)
            slots.release(kind, plain)
            marked = slots.start(kind, idle)
            slots.cancel(kind, abandoned=True)
            marked.wait(timeout=10)
            self.assertTrue(slots.was_abandoned(marked))
            self.assertFalse(slots.was_preempted(marked))
            finalize_process(marked)
            slots.release(kind, marked)
        finally:
            slots.terminate_all()

    def test_a15_a_validation_failure_is_logged_with_its_reason(self):
        """A15 (causa 4): a validação recusa a janela já codificada (a publicação segue a mesma regra do motivo)."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            def refuse(path, render):
                raise playback.playback_failed()

            with patch.object(ReviewManager, "_validate_video", staticmethod(refuse)):
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    with self.assertRaises(INTERRUPTED):
                        response.read()
                finally:
                    close_stream(connection, response)
                wait_until(lambda: not harness.server.review._jobs, message="o job reprovado ficou registrado")
            lines = self.interrupted_lines(harness)
            self.assertEqual(len(lines), 1, lines)
            self.assertRegex(lines[0], r"na etapa validacao \(saida=0, motivo=validacao_publicacao, ")

    def test_a18_an_ahead_window_that_fails_is_an_error_response_not_an_interruption_line(self):
        """A18: a antecipação (`priority=ahead`, sem resposta em fragmentos) falha como erro em JSON e não gera a linha de interrupção."""
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            def refuse(path, render):
                raise playback.playback_failed()

            with patch.object(ReviewManager, "_validate_video", staticmethod(refuse)):
                response = client.get(f"/api/review/video?lease={token}&frame=0&priority=ahead")
            self.assertGreaterEqual(response.status, 400)
            self.assertEqual([line for line in harness.logs if "janela da revisão" in line], [])

    def test_a_request_abandoned_during_the_delivery_ends_the_encoder_and_releases_the_slot(self):
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            with throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    child = wait_until(lambda: new_review_child(session, ()), message="o FFmpeg da janela não estava vivo")
                finally:
                    close_stream(connection, response)
            wait_until(lambda: child.poll() is not None, timeout_s=10,
                       message="o FFmpeg da janela abandonada continuou ocupando a vaga")
            self.assertNotEqual(child.returncode, 0, "o render terminou em vez de ser encerrado")
            wait_until(lambda: not session.slots._by_kind, timeout_s=10, message="a vaga não foi liberada")
            wait_until(lambda: not harness.server.review._jobs, timeout_s=10, message="o job abandonado ficou registrado")
            self.assertEqual(cache_files(root, ".mp4"), [])
            self.assertEqual(cache_files(root, ".part"), [])
            self.assertEqual(client.get("/api/state").status, 200)

    def test_ahead_and_http_10_requests_get_the_whole_validated_window_with_content_length(self):
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            connection, response = stream_window(harness, client, token, 125, priority="ahead")
            try:
                body = response.read()
            finally:
                close_stream(connection, response)
            self.assertEqual(response.status, 200)
            self.assertIsNone(response.getheader("Transfer-Encoding"))
            self.assertEqual(response.getheader("Content-Length"), str(len(body)))
            self.assertEqual(response.getheader("X-Editor-Cache"), "miss")
            self.assertEqual(cache_files(root, ".mp4")[0].read_bytes(), body)
            status, headers, old = raw_http10_window(harness, client, token, 250)
            self.assertIn("200", status)
            self.assertNotIn("transfer-encoding", headers)
            self.assertEqual(headers["content-length"], str(len(old)))
            self.assertEqual(headers["x-editor-cache"], "miss")
            self.assertEqual(len(cache_files(root, ".mp4")), 2)

    def test_a_second_request_for_a_window_in_preparation_waits_and_is_served_from_the_cache(self):
        stack, root, harness, client, token, session = self.serve_one()
        with stack:
            # Outra página do mesmo cookie: o mesmo job, então o segundo pedido adota o do primeiro.
            other, _, _ = open_review(harness, client)
            with throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    head = response.read1(65536)
                    results = []
                    thread = threading.Thread(target=lambda: results.append(
                        client.get(f"/api/review/video?lease={other}&frame=0")))
                    thread.start()
                    body = head + response.read()
                finally:
                    close_stream(connection, response)
                thread.join(timeout=60)
            self.assertEqual(results[0].status, 200, results[0].body)
            self.assertEqual(results[0].headers["x-editor-cache"], "hit")
            self.assertEqual(results[0].body, body)
            self.assertEqual(len(cache_files(root, ".mp4")), 1)


class ReviewGpuTests(BigSourceTestCase):
    """GPU da revisão (phase 9, passo 4): NVDEC na leitura da janela, detecção uma vez e retorno à CPU sem erro.

    Em qualquer máquina: `gpu_detected` registra o comando que o produto monta para a GPU e executa o equivalente em
    software (ou o faz falhar, como um driver ausente). O caso com GPU de verdade fica em `ReviewRealGpuTests`.
    """

    def serve_one(self):
        """Mesmo ambiente de `ProgressiveWindowTests`: trabalho do vídeo grande, servidor e vínculo na resolução cheia."""
        stack = contextlib.ExitStack()
        root = stack.enter_context(ui_workdir())
        self.install(root, self.big_plan(), names=("big.mp4",))
        harness = stack.enter_context(serving(root))
        client = harness.client()
        token, session, _ = open_review(harness, client)
        return stack, root, harness, client, token, session

    def test_the_window_reads_the_original_with_nvdec_and_the_gpu_is_detected_once_per_server(self):
        with gpu_detected() as (detections, requested):
            stack, root, harness, client, token, session = self.serve_one()
            with stack:
                for frame in (0, 125, 250):
                    self.assertEqual(client.get(f"/api/review/video?lease={token}&frame={frame}").status, 200)
                commands = window_commands(requested)
                self.assertEqual(len(commands), 3)
                for command in commands:
                    self.assertEqual(command[command.index("-hwaccel") + 1], "cuda")
                    self.assertLess(command.index("-hwaccel"), command.index("-i"))
                    self.assertEqual(command[command.index("-c:v") + 1], "libx264")
                self.assertEqual(len(detections), 1, "a sondagem da GPU (dois FFmpeg) deve ocorrer uma vez por servidor")

    def test_without_a_detected_gpu_the_window_reads_on_the_cpu_directly_without_error(self):
        with gpu_detected(usable=False) as (detections, requested):
            stack, root, harness, client, token, session = self.serve_one()
            with stack:
                for frame in (0, 125):
                    response = client.get(f"/api/review/video?lease={token}&frame={frame}")
                    self.assertEqual(response.status, 200)
                self.assertEqual(len(window_commands(requested)), 2)
                self.assertFalse(any("-hwaccel" in command for command in requested))
                self.assertEqual(len(detections), 1)

    def test_a_gpu_failure_before_the_first_fragment_is_retried_on_the_cpu_without_any_error(self):
        with gpu_detected(failing=lambda arguments: "-hwaccel" in arguments) as (detections, requested):
            stack, root, harness, client, token, session = self.serve_one()
            with stack:
                first = client.get(f"/api/review/video?lease={token}&frame=0")
                self.assertEqual(first.status, 200, first.body)
                commands = window_commands(requested)
                self.assertEqual(len(commands), 2, "a janela deveria ter uma tentativa de GPU e uma de CPU")
                self.assertIn("-hwaccel", commands[0])
                self.assertEqual(commands[0][commands[0].index("-c:v") + 1], "libx264")
                self.assertEqual(len(cache_files(root, ".mp4")), 1)
                self.assertEqual(cache_files(root, ".mp4")[0].read_bytes(), first.body)
                # A GPU que acabou de falhar fica fora por um tempo: a janela seguinte nem a tenta.
                second = client.get(f"/api/review/video?lease={token}&frame=125")
                self.assertEqual(second.status, 200, second.body)
                self.assertEqual(len(window_commands(requested)), 3)
                self.assertNotIn("-hwaccel", window_commands(requested)[2])
                self.assertEqual(len(detections), 1)

    def test_a_gpu_failure_after_the_first_fragment_is_not_retried_and_interrupts_the_response(self):
        with gpu_detected() as (detections, requested):
            stack, root, harness, client, token, session = self.serve_one()
            with stack, throttled_ffmpeg():
                connection, response = stream_window(harness, client, token, 0)
                try:
                    self.assertTrue(response.read1(65536))
                    child = wait_until(lambda: new_review_child(session, ()), message="o FFmpeg da janela não estava vivo")
                    playback.kill_process(child)
                    with self.assertRaises(INTERRUPTED):
                        response.read()
                finally:
                    close_stream(connection, response)
                wait_until(lambda: not session.slots._by_kind, message="a vaga não foi liberada")
                self.assertEqual(len(window_commands(requested)), 1, "repetir na CPU depois do primeiro fragmento duplicaria quadros")
                self.assertEqual(cache_files(root, ".mp4"), [])


def eligible_workdir(root, source_ids):
    """Trabalho com uma fonte 1920x1080 por id (elegível a proxy), um segmento de 1 s cada, e o plano validado."""
    for source_id in source_ids:
        make_source(root / "sources" / f"{source_id}.mp4", "1920x1080")
    write_plan(root, list(source_ids))
    return PlanState(root)._validate()


class ReviewGpuProxyTests(UiTestCase):
    """Proxy automático na GPU (NVDEC, `scale_cuda` e NVENC) com retorno à CPU e mais de um por vez.

    `gpu_detected` troca o comando de GPU pelo de software quando o teste quer um proxy bem-sucedido sem GPU, ou o
    faz falhar. O proxy publicado precisa passar na mesma verificação do proxy de CPU (pacotes, `start_time`,
    duração, codec e formato de pixel), e o retorno à CPU vale também para o proxy reprovado nela.
    """

    @contextmanager
    def manager_for(self, source_ids):
        """Gerenciador sobre o trabalho elegível, com uma sessão e um vínculo em 1/4; devolve `(gerenciador, sessão, vínculo, snapshot)`."""
        with ui_workdir() as root:
            snapshot = eligible_workdir(root, source_ids)
            manager = ReviewManager(root, current=lambda: snapshot)
            store = SessionStore()
            session = store.open()
            lease = manager.get(session, manager.open(session, snapshot, "1/4", 0)["lease"])
            try:
                yield manager, session, lease, snapshot, root
            finally:
                manager.close(session, lease.token)
                store.close_all()

    @staticmethod
    def build(manager, lease, snapshot, index=0):
        """Roda `_build_proxy` da fonte `index` até o fim e devolve `(chave, evento)`."""
        record = snapshot.validation["sources"][index]
        key = manager._source_key(record)
        kind = "review-proxy-" + hashlib.sha256(repr(key).encode("utf-8")).hexdigest()
        manager._build_proxy(lease, record, key, kind, threading.Event())
        return key

    def test_the_automatic_proxy_uses_nvenc_when_the_gpu_is_detected(self):
        with gpu_detected() as (_, requested), self.manager_for(["a"]) as (manager, session, lease, snapshot, root):
            key = self.build(manager, lease, snapshot)
            self.assertIn(key, manager._auto)
            commands = proxy_commands(requested)
            self.assertEqual(len(commands), 1)
            command = commands[0]
            self.assertEqual(command[command.index("-c:v") + 1], "h264_nvenc")
            self.assertEqual(command[command.index("-hwaccel") + 1], "cuda")
            self.assertEqual(command[command.index("-hwaccel_output_format") + 1], "cuda")
            self.assertIn("scale_cuda=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2:format=nv12",
                          command)
            self.assertEqual(command[command.index("-cq") + 1], "24")
            self.assertEqual(command[command.index("-g") + 1], "15")
            self.assertEqual(command[command.index("-c:a") + 1], "copy")

    def test_a_failing_nvenc_proxy_is_redone_with_libx264_and_pauses_the_gpu(self):
        with gpu_detected(failing=lambda arguments: "h264_nvenc" in arguments) as (_, requested), \
                self.manager_for(["a"]) as (manager, session, lease, snapshot, root):
            key = self.build(manager, lease, snapshot)
            self.assertIn(key, manager._auto, "o proxy não foi refeito na CPU")
            commands = proxy_commands(requested)
            self.assertEqual([command[command.index("-c:v") + 1] for command in commands], ["h264_nvenc", "libx264"])
            self.assertFalse(manager._gpu_usable(), "a GPU que falhou deveria ficar fora por um tempo")
            self.assertEqual(cache_files(root, ".part"), [])

    def test_a_proxy_rejected_by_the_verification_is_redone_with_libx264(self):
        from editor.render import proxy as proxy_module
        real = proxy_module._verify_proxy
        calls = []

        def reject_first(original, produced, **options):
            """Reprova só a primeira verificação (a da saída de GPU); a da CPU segue a regra de sempre."""
            calls.append(True)
            if len(calls) == 1:
                raise proxy_module._ProxyFailure("STREAM_MISMATCH")
            return real(original, produced, **options)

        with gpu_detected() as (_, requested), patch.object(proxy_module, "_verify_proxy", reject_first), \
                self.manager_for(["a"]) as (manager, session, lease, snapshot, root):
            key = self.build(manager, lease, snapshot)
            self.assertIn(key, manager._auto)
            self.assertEqual([command[command.index("-c:v") + 1] for command in proxy_commands(requested)],
                             ["h264_nvenc", "libx264"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(cache_files(root, ".part"), [])

    def test_without_a_gpu_the_proxy_is_built_on_the_cpu_directly(self):
        with gpu_detected(usable=False) as (detections, requested), \
                self.manager_for(["a"]) as (manager, session, lease, snapshot, root):
            key = self.build(manager, lease, snapshot)
            self.assertIn(key, manager._auto)
            commands = proxy_commands(requested)
            self.assertEqual(len(commands), 1)
            self.assertEqual(commands[0][commands[0].index("-c:v") + 1], "libx264")
            self.assertNotIn("-hwaccel", commands[0])
            self.assertEqual(len(detections), 1)

    def test_an_alpha_layer_gets_a_prores_proxy_on_the_cpu_and_the_window_matches_the_original(self):
        """Camada com alfa (MEDIA-02, 2.24.0): proxy ProRes 4444 pela CPU mesmo com GPU, e janela igual à do original.

        A janela em 1/2 composta com a camada lida do proxy fica a menos de 3 níveis (de 255) por pixel, em média, da
        composta com o original: o alfa e a cor chegam ao `overlay` como no original.
        """
        from tests.test_alpha_layer import make_large_alpha_mov

        with gpu_detected() as (_, requested), ui_workdir() as root:
            make_source(root / "sources" / "a.mp4", "1920x1080")
            write_plan(root, ["a"])
            make_large_alpha_mov(root / "sources" / "camada.mov", seconds=1.0)
            document = json.loads((root / "plan.json").read_text(encoding="utf-8"))
            document["sources"].append({"id": "camada", "kind": "video", "path": "sources/camada.mov"})
            document["layers"].append({"type": "video", "start_s": 0, "end_s": 1, "x": 0, "y": 0, "width": 1, "height": 1,
                                       "source_id": "camada", "in_s": 0, "out_s": 1, "fit": "contain"})
            (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            snapshot = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: snapshot)
            store = SessionStore()
            session = store.open()
            lease = manager.get(session, manager.open(session, snapshot, "1/2", 0)["lease"])
            try:
                record = next(item for item in snapshot.validation["sources"] if item["id"] == "camada")
                self.assertIs(record.get("video_alpha"), True)
                key = manager._source_key(record)
                kind = "review-proxy-" + hashlib.sha256(repr(key).encode("utf-8")).hexdigest()
                manager._build_proxy(lease, record, key, kind, threading.Event())
                self.assertIn(key, manager._auto, "a camada com alfa não ganhou proxy")
                (command,) = proxy_commands(requested)
                self.assertEqual(command[command.index("-c:v") + 1], "prores_ks")
                self.assertNotIn("-hwaccel", command, "fonte com alfa nunca passa pelo NVDEC")

                def frames(read_paths):
                    """PCM de vídeo RGB da janela de 25 quadros em 1/2 (960x540), lendo a camada do caminho dado."""
                    render = live.prepare_review_video(root, snapshot.document, snapshot.validation, 0, 25, "1/2",
                                                       read_paths=read_paths)
                    with live.filter_script(root, render) as script:
                        arguments = live.live_arguments(render, script, [
                            "-map", f"[{render.graph.video_label}]", "-frames:v", "25", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
                        return subprocess.run(["ffmpeg", *arguments], check=True, capture_output=True).stdout

                original, reduced = frames({}), frames({"camada": manager._auto[key][0]})
                self.assertEqual(len(original), len(reduced))
                self.assertGreater(len(original), 0)
                difference = sum(abs(a - b) for a, b in zip(original[::97], reduced[::97])) / len(original[::97])
                self.assertLess(difference, 3.0, f"janela pelo proxy difere da do original: {difference:.2f}")
            finally:
                manager.close(session, lease.token)
                store.close_all()

    def test_proxies_run_two_at_a_time_with_the_gpu_and_one_without_never_beyond_the_slots(self):
        for usable, expected in ((True, 2), (False, 1)):
            with self.subTest(gpu=usable), gpu_detected(usable=usable) as (_, requested), \
                    self.manager_for(["a", "b", "c"]) as (manager, session, lease, snapshot, root):
                with throttled_ffmpeg("0.5"):
                    manager._schedule_proxy(lease, ("a", "b", "c"))
                    wait_until(lambda: len(proxy_commands(requested)) >= expected, message="os proxies não começaram")
                    self.assertEqual(len(manager._auto_jobs), expected)
                    self.assertLessEqual(len(slot_kinds(session)), 3)
                    self.assertEqual(sum(kind.startswith("review-proxy-") for kind in slot_kinds(session)), expected)

    def test_parallel_proxies_wait_for_a_free_slot_and_never_take_the_cursor_one(self):
        with gpu_detected() as (_, requested), self.manager_for(["a", "b"]) as (manager, session, lease, snapshot, root):
            blockers = occupy_slots(session.slots, ("stream", "source"))
            try:
                with throttled_ffmpeg("0.5"):
                    manager._schedule_proxy(lease, ("a", "b"))
                    wait_until(lambda: len(proxy_commands(requested)) == 1, message="o primeiro proxy não recebeu a vaga livre")
                    time.sleep(0.6)
                    self.assertEqual(len(proxy_commands(requested)), 1, "o segundo proxy tomou uma vaga que não era dele")
                    self.assertEqual(len(manager._auto_jobs), 2)
                    self.assertLessEqual(len(slot_kinds(session)), 3)
                    free_slot(session.slots, "source", blockers.pop("source"))
                    wait_until(lambda: len(proxy_commands(requested)) == 2, message="o segundo proxy não recebeu a vaga devolvida")
            finally:
                free_all(session.slots, blockers)


@unittest.skipUnless(shutil.which("nvidia-smi") and dependencies.gpu_acceleration_available(),
                     "requer GPU NVIDIA operante e FFmpeg com NVDEC, NVENC e CUDA")
class ReviewRealGpuTests(BigSourceTestCase):
    """NVDEC e NVENC de verdade pelo produto: janela publicada e proxy automático verificado como o de CPU."""

    def test_window_read_by_nvdec_and_proxy_encoded_by_nvenc_are_published_and_valid(self):
        with ui_workdir() as root:
            snapshot = eligible_workdir(root, ["a"])
            manager = ReviewManager(root, current=lambda: snapshot)
            store = SessionStore()
            session = store.open()
            lease = manager.get(session, manager.open(session, snapshot, "1/2", 0)["lease"])
            try:
                with counted_spawns() as spawns:
                    path, first, end, _, hit, codec = manager.video(lease, 0)
                    self.assertFalse(hit)
                    self.assertTrue(any("-hwaccel" in call and "-frames:v" in call for call in spawns),
                                    "a janela não foi lida pelo NVDEC")
                    self.assertEqual(codec, actual_codec(path, "v:0"))
                    self.assertEqual(end - first, 30)
                    record = snapshot.validation["sources"][0]
                    # O proxy sai sozinho depois da primeira janela publicada (fundo): espera o job terminar.
                    key = manager._source_key(record)
                    wait_until(lambda: not manager._auto_jobs, timeout_s=120, message="o proxy automático não terminou")
                    self.assertIn(key, manager._auto)
                    self.assertTrue(any("h264_nvenc" in call for call in spawns), "o proxy não foi codificado pelo NVENC")
                    produced = probe_video(manager._auto[key][0])
                    self.assertEqual((produced["codec_name"], produced["pix_fmt"], produced["width"], produced["height"]),
                                     ("h264", "yuv420p", 1280, 720))
                    self.assertEqual(record["video_width"], 1920)
            finally:
                manager.close(session, lease.token)
                store.close_all()


# --- Phase 9, passo 5: pré-carga do episódio inteiro, prioridade em volta do cursor e prioridade de processo ----------


@contextmanager
def recorded_windows(*, slow=lambda first: False, rate="1"):
    """Registra, na ordem de criação, o primeiro quadro de cada FFmpeg de janela da revisão (`None` nos demais).

    O primeiro quadro sai do `trim=start_pts=` do script de filtro, lido na hora da criação, quando ele ainda existe (o
    produto o apaga ao fim do job). `slow(primeiro)` escolhe as janelas cuja leitura o teste atrasa (`-readrate`), para
    ter o processo comprovadamente vivo enquanto age; o processo continua o real.
    """
    real = playback.spawn_ffmpeg
    spawned = []

    def spawn(arguments, **keywords):
        items = [str(item) for item in arguments]
        option = "-/filter_complex" if "-/filter_complex" in items else "-filter_complex"
        first = None
        if option in items and "-frames:v" in items:
            match = re.search(r"trim=start_pts=(\d+):end_pts=\d+",
                              Path(items[items.index(option) + 1]).read_text(encoding="utf-8"))
            first = int(match.group(1)) if match else None
        spawned.append(first)
        if first is not None and slow(first):
            position = items.index("-i")
            items[position:position] = ["-readrate", rate]
        return real(items, **keywords)

    with patch.object(playback, "spawn_ffmpeg", spawn):
        yield spawned


def prepared_windows(spawned):
    """Primeiros quadros das janelas criadas, na ordem em que o FFmpeg de cada uma nasceu."""
    return [first for first in spawned if first is not None]


def priority_class(process):
    """Classe de prioridade do processo no Windows (`GetPriorityClass`), lida pelo identificador do próprio `Popen`."""
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetPriorityClass.argtypes = [wintypes.HANDLE]
    kernel32.GetPriorityClass.restype = wintypes.DWORD
    return kernel32.GetPriorityClass(int(process._handle))


BELOW_NORMAL = 0x00004000
NORMAL = 0x00000020


def job_process(session, key):
    """FFmpeg do job de janela `key` na sessão (ainda registrado nas vagas), lido sob a trava delas."""
    with session.slots._lock:
        return session.slots._by_kind.get(_job_kind(key))


def first_preloading(manager):
    """Chave de um job de pré-carga em andamento, lida sob a trava do gerenciador, ou `None`."""
    with manager._lock:
        return next(iter(manager._preloading), None)


def episode_status(test, client, token, frame=0):
    """Consulta `GET /api/review/status` como o navegador e devolve `data`."""
    response = client.get(f"/api/review/status?lease={token}&frame={frame}")
    test.assertEqual(response.status, 200, response.body)
    return response.json["data"]


class PreloadOrderTests(unittest.TestCase):
    """A3: a ordem da fila em volta do cursor (função pura, sem FFmpeg)."""

    def test_the_queue_serves_the_cursor_then_the_following_then_the_previous_near_then_the_rest(self):
        self.assertEqual(preload_order(3, 20), [3, 4, 5, 6, 7, 8, 9, 2, 1, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 0])
        self.assertEqual(preload_order(2, 7, following=1, previous=1), [2, 3, 1, 4, 5, 6, 0])

    def test_every_window_appears_once_and_the_edges_and_empty_episodes_are_safe(self):
        for cursor, total in ((0, 5), (4, 5), (0, 1), (10, 25), (24, 25)):
            order = preload_order(cursor, total)
            self.assertEqual(sorted(order), list(range(total)), (cursor, total))
            self.assertEqual(order[0], cursor)
        self.assertEqual(preload_order(0, 5), [0, 1, 2, 3, 4])
        self.assertEqual(preload_order(4, 5), [4, 3, 2, 1, 0])
        self.assertEqual(preload_order(99, 5), [4, 3, 2, 1, 0], "cursor além do fim vale a última janela")
        self.assertEqual(preload_order(-3, 5), [0, 1, 2, 3, 4])
        self.assertEqual(preload_order(0, 0), [])

    def test_the_window_grid_helpers_match_the_ntsc_grid_the_server_serves(self):
        rate = Fraction(30000, 1001)
        total = 13223
        self.assertEqual(window_of_frame(rate, 0), 0)
        self.assertEqual(window_frames(rate, total, 0), (0, 149))
        self.assertEqual(window_of_frame(rate, 148), 0)
        self.assertEqual(window_of_frame(rate, 149), 1)
        self.assertEqual(window_frames(rate, total, 1), (149, 299))
        last = window_of_frame(rate, total - 1)
        self.assertEqual(window_frames(rate, total, last)[1], total)


class ReviewPreloadTests(BigSourceTestCase):
    """A2, A3 e decisão 8: o episódio é preparado em segundo plano, em volta do cursor e sem atrasar o play.

    O vídeo grande dura 20 s a 25 quadros por segundo: quatro janelas de 125 quadros. A pré-carga só liga onde o teste
    pede (`serving(..., preload=True)`), porque os demais testes conferem exatamente o que o pedido deles prepara.
    """

    @contextmanager
    def preloading(self, plan=None, *, resolution="1/4", start="0", names=("big.mp4",)):
        """Trabalho, servidor com a pré-carga ligada e um vínculo aberto; devolve `(root, harness, client, token, session, origin)`."""
        with ui_workdir() as root:
            self.install(root, plan or self.big_plan(), names=names)
            with serving(root, preload=True) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, resolution, start)
                yield root, harness, client, token, session, origin

    def test_the_whole_episode_is_prepared_in_the_background_and_the_ready_regions_are_reported(self):
        with recorded_windows(slow=lambda first: True, rate="2") as spawned, self.preloading() as (
                root, harness, client, token, session, origin):
            seen, flags, occupied = [], [], []

            def finished():
                data = episode_status(self, client, token)
                seen.append(data["ready"])
                flags.append((data["ready"], data["preparing"]))
                occupied.append(len(slot_kinds(session)))
                return data["ready"] == data["total"]

            wait_until(finished, timeout_s=90, message="a pré-carga não preparou o episódio inteiro")
            data = episode_status(self, client, token)
            self.assertEqual((data["resolution"], data["total"], data["ready"], data["ranges"]),
                             ("1/4", 4, 4, [[0, 500]]))
            self.assertEqual(sorted(entry["first"] for entry in read_manifest(root).values()
                                    if entry.get("kind") == "window"), [0, 125, 250, 375])
            self.assertEqual(sorted(prepared_windows(spawned)), [0, 125, 250, 375], "nenhuma janela foi feita duas vezes")
            self.assertTrue(any(0 < ready < 4 for ready in seen),
                            f"as regiões prontas deveriam crescer à medida que ficam prontas: {seen}")
            self.assertEqual(seen, sorted(seen))
            self.assertTrue(all(preparing for ready, preparing in flags if ready < 4),
                            "enquanto faltam janelas a consulta precisa dizer que ainda há preparo")
            self.assertLessEqual(max(occupied), PRELOAD_BACKGROUND_SLOTS,
                                 "a pré-carga nunca ocupa as três vagas: uma fica livre para o cursor")
            wait_until(lambda: not episode_status(self, client, token)["preparing"], message="a consulta seguiu preparando")
            self.assertEqual(cache_files(root, ".part"), [])
            # A6: reabrir a interface com o episódio pronto não recompõe nada.
            closed = client.request("POST", "/api/review/close", headers=origin, body=json.dumps({"lease": token}).encode())
            self.assertEqual(closed.status, 200)
            open_review(harness, client, "1/4", "0")
            time.sleep(PRELOAD_TICK_S * 4)
            self.assertEqual(len(prepared_windows(spawned)), 4, "reabrir não pode recompor o que já está pronto")

    def test_moving_the_cursor_reorders_the_queue_around_the_new_point_without_redoing_what_is_ready(self):
        """A3: janelas já prontas ficam; a agulha no fim cancela o que a ordem velha tinha e atende o novo ponto primeiro."""
        plan = {**simple_plan(), "segments": [segment(0, 30)]}
        # Sem carência: a pré-carga assume a janela do cursor já na abertura (sem navegador para pedi-la), como a fila descreve.
        with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0),                 recorded_windows(slow=lambda first: True, rate="2") as spawned, self.preloading(plan, names=("main.mp4",)) as (
                root, harness, client, token, session, origin):
            manager = harness.server.review
            lease = manager._leases[token]
            episode = manager._episode(lease)
            self.assertEqual(len(episode.windows), 6)
            firsts = [window.first for window in episode.windows]
            wait_until(lambda: len(cache_files(root, ".mp4")) >= 2, timeout_s=60, message="as duas primeiras janelas não ficaram prontas")
            ready_before = set(prepared_windows(spawned)[:2])
            self.assertEqual(ready_before, {firsts[0], firsts[1]})
            # As três vagas ficam com processos do cursor: o que a pré-carga tem em andamento volta à fila de espera.
            blockers = occupy_slots(session.slots, ("stream", "source", "frame"))
            try:
                wait_until(lambda: len(manager._preloading) >= 2 and not review_children(session),
                           message="a pré-carga não ficou esperando vaga")
                running = {key[4] for key in manager._preloading}
                self.assertEqual(running, {firsts[2], firsts[3]}, "com o cursor em 0 a ordem é 2 e 3 depois de 0 e 1")
                before = len(prepared_windows(spawned))
                last = episode.total - 1
                self.assertEqual(episode_status(self, client, token, last)["ready"], 2)

                def queued():
                    """Janelas de pré-carga em espera de vaga agora, lidas sob a trava do gerenciador."""
                    with manager._lock:
                        return {key[4] for key in manager._preloading}

                # Com as vagas presas, a fila converge para as duas melhores do novo cursor (a dele e a anterior mais próxima):
                # os jobs que esperavam vaga e ficaram mais longe saem sem custo de codificação (só se perde o preparo do render),
                # mesmo os que esperavam antes.
                try:
                    wait_until(lambda: queued() == {firsts[5], firsts[4]}, timeout_s=15)
                except AssertionError:
                    self.fail("a fila não convergiu para a janela do novo cursor e a mais próxima: "
                              f"{sorted(firsts.index(first) for first in queued())} (janelas pelo índice)")

                def waiting_kinds():
                    """Jobs de fundo que já esperam a vaga com posição na fila (os que ainda preparam o render não contam)."""
                    with manager._lock:
                        return set(manager._bg_waiting)

                # A posição decide entre quem já espera a vaga: solta as vagas só quando os dois estão esperando.
                snapshot = lease.snapshot
                wanted = {_job_kind((session.identifier, snapshot.plan_sha256, snapshot.sources_fingerprint, "1/4", firsts[index]))
                          for index in (4, 5)}
                wait_until(lambda: wanted <= waiting_kinds(), message="as duas melhores janelas não chegaram à espera de vaga")
            finally:
                free_all(session.slots, blockers)
            # A consulta informa o cursor: seguir consultando com o quadro 0 devolveria a agulha ao começo.
            wait_until(lambda: episode_status(self, client, token, last)["ready"] == 6, timeout_s=90,
                       message="o episódio não terminou depois da mudança do cursor")
            order = [firsts.index(first) for first in prepared_windows(spawned)[before:]]
            # A3: depois da mudança, cursor primeiro e então a mais próxima de cada vez, mesmo a que já esperava vaga antes.
            self.assertEqual(order, [5, 4, 3, 2], f"as janelas deveriam sair na ordem da fila do novo cursor: {order}")
            self.assertEqual([prepared_windows(spawned).count(firsts[0]), prepared_windows(spawned).count(firsts[1])], [1, 1],
                             "janela já pronta nunca é refeita por causa da nova ordem")
            self.assertEqual(sorted(entry["first"] for entry in read_manifest(root).values() if entry.get("kind") == "window"),
                             firsts)

    def test_the_cursor_is_served_before_any_pending_background_window_and_the_play_never_waits_for_the_preload(self):
        """A2 e decisão 7: com a pré-carga ocupando as vagas de fundo, o cursor é atendido sem esperar pelo episódio."""
        with recorded_windows(slow=lambda first: first != 375, rate="1") as spawned, self.preloading() as (
                root, harness, client, token, session, origin):
            wait_until(lambda: len(review_children(session)) == 2, message="a pré-carga não ocupou as vagas de fundo")
            blockers = occupy_slots(session.slots, ("frame",))
            try:
                started = time.monotonic()
                response = client.get(f"/api/review/video?lease={token}&frame=375")
                elapsed = time.monotonic() - started
                self.assertEqual(response.status, 200, response.body)
                self.assertEqual(response.headers["x-editor-first-frame"], "375")
                data = episode_status(self, client, token, 375)
                self.assertEqual(data["ranges"], [[375, 500]],
                                 "o cursor foi atendido enquanto nenhuma janela de fundo tinha ficado pronta")
                self.assertLess(data["ready"], data["total"])
                self.assertLess(elapsed, 4.5, "a janela do cursor esperou a pré-carga (que leva 5 s por janela)")
            finally:
                free_all(session.slots, blockers)
            # A pré-carga recolhida volta à fila e o episódio termina.
            wait_until(lambda: episode_status(self, client, token)["ready"] == 4, timeout_s=90,
                       message="a pré-carga recolhida pelo cursor não voltou à fila")

    def test_the_page_cancelling_its_own_ahead_window_never_stops_the_preload_of_that_window(self):
        """A busca da página cancela a antecipação dela (`/api/review/cancel`); a janela que a pré-carga também quer segue."""
        with recorded_windows(slow=lambda first: True, rate="1") as spawned, self.preloading() as (
                root, harness, client, token, session, origin):
            manager = harness.server.review
            key = wait_until(lambda: first_preloading(manager), message="a pré-carga não começou")
            child = wait_until(lambda: job_process(session, key), message="o job de pré-carga não ganhou um processo")
            cancelled = client.request("POST", "/api/review/cancel", headers=origin,
                                       body=json.dumps({"lease": token, "frame": str(key[4])}).encode())
            self.assertEqual(cancelled.status, 200, cancelled.body)
            time.sleep(0.8)
            self.assertIsNone(child.poll(), "o cancelamento da página derrubou o FFmpeg da pré-carga")
            self.assertIn(key, manager._preloading)
            wait_until(lambda: any(entry.get("kind") == "window" and entry["first"] == key[4]
                                   for entry in read_manifest(root).values()), timeout_s=60,
                       message="a janela da pré-carga não ficou pronta depois do cancelamento da página")
            self.assertEqual(prepared_windows(spawned).count(key[4]), 1, "a janela não foi refeita")

    def test_a_job_that_finished_encoding_is_never_dropped_while_it_is_validated_and_published(self):
        """Mudar a agulha não joga fora a janela cujo FFmpeg já terminou e que só falta validar e publicar."""
        real_validate = ReviewManager._validate_video

        def slow_validate(path, render):
            """Validação lenta: o job fica tempo bastante na fase final para a agulha mudar durante ela."""
            time.sleep(1.5)
            return real_validate(path, render)

        with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0),                 patch.object(ReviewManager, "_validate_video", staticmethod(slow_validate)),                 recorded_windows() as spawned, self.preloading() as (root, harness, client, token, session, origin):
            manager = harness.server.review
            episode = manager._episode(manager._leases[token])
            firsts = [window.first for window in episode.windows]

            def finishing():
                with manager._lock:
                    return [key[4] for key, phase in manager._phase.items() if phase == "finishing"]

            wait_until(lambda: len(finishing()) == 2, timeout_s=30, message="os dois jobs não chegaram à fase final")
            # Com as duas vagas de fundo ocupadas pelos jobs que só faltam publicar, a agulha vai ao fim do episódio.
            episode_status(self, client, token, episode.total - 1)
            time.sleep(PRELOAD_TICK_S * 3)
            wait_until(lambda: {entry["first"] for entry in read_manifest(root).values() if entry.get("kind") == "window"}
                       >= {firsts[0], firsts[1]}, timeout_s=30, message="as janelas que terminaram de codificar não foram publicadas")
            self.assertEqual([prepared_windows(spawned).count(firsts[0]), prepared_windows(spawned).count(firsts[1])], [1, 1],
                             "a janela já codificada foi cancelada e refeita por causa da nova ordem")

    def test_the_cursor_window_is_left_to_the_browser_request_and_keeps_the_progressive_delivery(self):
        """O pedido do cursor, que chega depois de a pré-carga já ter passado várias vezes, ainda é o dono da janela."""
        with self.preloading() as (root, harness, client, token, session, origin):
            time.sleep(PRELOAD_TICK_S * 1.5)
            connection, response = stream_window(harness, client, token, 0)
            try:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Transfer-Encoding"), "chunked",
                                 "a pré-carga pegou a janela do cursor e o pedido só esperou o job acabar")
                self.assertEqual(response.getheader("X-Editor-Cache"), "miss")
                response.read()
            finally:
                close_stream(connection, response)

    def test_preload_is_paused_without_an_open_page_and_resumes_when_one_opens(self):
        with recorded_windows(slow=lambda first: True, rate="1") as spawned, self.preloading() as (
                root, harness, client, token, session, origin):
            wait_until(lambda: review_children(session), message="a pré-carga não começou")
            closed = client.request("POST", "/api/review/close", headers=origin, body=json.dumps({"lease": token}).encode())
            self.assertEqual(closed.status, 200)
            wait_until(lambda: not review_children(session) and not harness.server.review._jobs,
                       message="o preparo de fundo continuou sem página aberta")
            manager = harness.server.review
            with manager._lock:
                self.assertIsNone(manager._preload_target(), "sem página aberta não há vínculo a atender")
            self.assertIs(manager._preload_pass(), False, "a passada sem página não tem o que preparar")
            count = len(prepared_windows(spawned))
            time.sleep(PRELOAD_TICK_S * 4)
            self.assertEqual(len(prepared_windows(spawned)), count, "sem página aberta nada é preparado")
            self.assertEqual(harness.server.review._preloading, set())
            open_review(harness, client, "1/4", "0")
            wait_until(lambda: len(prepared_windows(spawned)) > count, message="a pré-carga não voltou com a página")

    def test_preload_never_keeps_alive_a_page_that_vanished_without_closing(self):
        """A pré-carga age em nome da página sem renovar o vínculo: aba que sumiu expira e a pré-carga para junto."""
        now = [0.0]
        with ui_workdir() as root, recorded_windows(slow=lambda first: True, rate="1") as spawned:
            self.install(root, self.big_plan(), names=("big.mp4",))
            snapshot = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: snapshot, clock=lambda: now[0], preload=True)
            store = SessionStore()
            session = store.open()
            try:
                lease = manager.get(session, manager.open(session, snapshot, "1/4", 0)["lease"])
                now[0] = 50.0  # nenhuma página renova o vínculo daqui em diante
                wait_until(lambda: len(cache_files(root, ".mp4")) >= 2, timeout_s=60, message="a pré-carga não andou")
                self.assertEqual(lease.last_seen, 0.0, "a pré-carga não pode renovar o vínculo da página")
                now[0] = 130.0  # passou SESSION_ACTIVE_S desde a última atividade da página
                time.sleep(PRELOAD_TICK_S * 4)
                count = len(prepared_windows(spawned))
                time.sleep(PRELOAD_TICK_S * 4)
                self.assertEqual(len(prepared_windows(spawned)), count, "vínculo expirado: nada novo é preparado")
                self.assertLess(len(cache_files(root, ".mp4")), 4, "o episódio não deveria ter sido concluído sem página")
            finally:
                manager.shutdown()
                store.close_all()

    def test_the_default_server_prepares_a_window_nobody_asked_for(self):
        """Caminho padrão do produto: `UiServer` sem o parâmetro `preload` e sem `EDITOR_UI_PRELOAD` pré-carrega."""
        environment = {key: value for key, value in os.environ.items() if key != PRELOAD_ENV}
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with patch.dict(os.environ, environment, clear=True), serving(root, preload=None) as harness:
                self.assertIs(harness.server.review._preload, True)
                client = harness.client()
                open_review(harness, client, "1/4", "0")
                # O teste não pediu janela nenhuma: o que aparecer no cache veio da pré-carga. Espera-se a entrada `window` do
                # manifesto, que é o que o teste afirma e só é gravada depois de o `.mp4` aparecer pela renomeação: esperar
                # o arquivo e ler o manifesto em seguida lia o manifesto antes do registro e falhava de vez em quando.
                entries = wait_until(lambda: published_window_entries(root), timeout_s=60,
                                     message="o servidor padrão não pré-carregou")
                self.assertTrue(all((root / ".tmp" / CACHE_DIRECTORY / name).is_file() for name in entries),
                                "o manifesto registra uma janela cujo arquivo não existe")

    def test_an_unexpected_failure_of_a_preload_pass_is_logged_safely_and_the_loop_keeps_running(self):
        """Falha inesperada da passada vai ao log do servidor (só o tipo, uma vez por minuto) e a fila segue viva."""
        secret = "segredo-do-teste"
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            failing = patch.object(ReviewManager, "_preload_pass", side_effect=RuntimeError(f"{root} {secret}"))
            with failing as mocked, serving(root, preload=True) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                wait_until(lambda: mocked.call_count >= 3, timeout_s=15, message="o laço da pré-carga morreu na primeira falha")
                lines = [line for line in harness.logs if "pré-carga" in line]
                self.assertEqual(lines, ["ui: falha inesperada na pré-carga (RuntimeError)"],
                                 "uma linha segura, sem repetir a mesma falha a cada passada")
                joined = "\n".join(harness.logs)
                for private in (str(root), root.name, secret, token, harness.token):
                    self.assertNotIn(private, joined)

    def test_a_manager_used_directly_never_starts_the_preload_thread(self):
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            snapshot = PlanState(root)._validate()
            manager = ReviewManager(root, current=lambda: snapshot)
            store = SessionStore()
            session = store.open()
            try:
                lease = manager.get(session, manager.open(session, snapshot, "1/4", 0)["lease"])
                time.sleep(PRELOAD_TICK_S * 3)
                self.assertIsNone(manager._preload_thread)
                self.assertEqual(manager._preloading, set())
                self.assertEqual(manager.status(lease, 0)["preparing"], False)
            finally:
                manager.shutdown()
                store.close_all()

    @unittest.skipUnless(sys.platform == "win32", "a prioridade abaixo do normal é do Windows")
    def test_background_ffmpeg_runs_below_normal_and_a_job_adopted_by_the_cursor_returns_to_normal(self):
        with recorded_windows(slow=lambda first: True, rate="1") as spawned, self.preloading() as (
                root, harness, client, token, session, origin):
            manager = harness.server.review

            key = wait_until(lambda: first_preloading(manager), message="a pré-carga não começou")
            child = wait_until(lambda: job_process(session, key), message="o job de pré-carga não ganhou um processo")
            self.assertEqual(priority_class(child), BELOW_NORMAL, "a pré-carga deve rodar com prioridade abaixo do normal")
            result = []
            thread = threading.Thread(target=lambda: result.append(
                client.get(f"/api/review/video?lease={token}&frame={key[4]}")))
            thread.start()
            try:
                wait_until(lambda: child.poll() is not None or priority_class(child) == NORMAL, timeout_s=20,
                           message="o job adotado pelo cursor não voltou à prioridade normal")
                self.assertIsNone(child.poll(), "o job adotado deveria seguir vivo")
                self.assertEqual(priority_class(child), NORMAL)
            finally:
                thread.join(timeout=60)
            self.assertEqual(result[0].status, 200)


@unittest.skipUnless(sys.platform == "win32", "a prioridade abaixo do normal é do Windows")
class ProcessPriorityTests(UiTestCase):
    """Decisão 8: secundário abaixo do normal, cursor normal, promoção e rebaixamento seguem o processo vivo."""

    def test_secondary_is_below_normal_and_the_cursor_is_normal_and_promote_and_demote_follow(self):
        slots = ProcessSlots()
        secondary_kind, cursor_kind = "review-video-" + "a" * 64, "review-video-" + "b" * 64
        secondary = slots.start(secondary_kind, BLOCKER_ARGUMENTS, secondary=True)
        cursor = slots.start(cursor_kind, BLOCKER_ARGUMENTS)
        try:
            self.assertEqual(priority_class(secondary), BELOW_NORMAL)
            self.assertEqual(priority_class(cursor), NORMAL)
            slots.promote(secondary_kind)
            self.assertEqual(priority_class(secondary), NORMAL, "o job promovido ao cursor volta à prioridade normal")
            slots.demote(secondary_kind)
            self.assertEqual(priority_class(secondary), BELOW_NORMAL, "o job que perdeu o cursor volta à prioridade baixa")
            slots.promote(cursor_kind)
            self.assertEqual(priority_class(cursor), NORMAL, "promover o que já é do cursor não muda nada")
        finally:
            slots.terminate_all()
            for process in (secondary, cursor):
                finalize_process(process)

    def test_a_process_that_ended_or_has_no_handle_is_left_alone_without_error(self):
        slots = ProcessSlots()
        kind = "review-video-" + "c" * 64
        process = slots.start(kind, BLOCKER_ARGUMENTS, secondary=True)
        playback.kill_process(process)
        finalize_process(process)
        self.assertFalse(playback.set_background_priority(process, background=False))
        slots.release(kind, process)
        self.assertFalse(playback.set_background_priority(object(), background=True))


class PreloadProxyOrderTests(UiTestCase):
    """Decisão 2: proxies das fontes na ordem em que a montagem as usa a partir do cursor, dentro das vagas de fundo."""

    @staticmethod
    def episode_of(snapshot, uses):
        """Episódio com uma janela de 125 quadros por fonte de `uses` (a ordem do plano), sem renderizar nada."""
        windows = tuple(_EpisodeWindow(index * 125, (index + 1) * 125, f"{index:064x}", (source_id,))
                        for index, source_id in enumerate(uses))
        return _Episode(Fraction(25), 125 * len(uses), windows)

    @contextmanager
    def manager_for(self, source_ids):
        with ui_workdir() as root:
            snapshot = eligible_workdir(root, source_ids)
            manager = ReviewManager(root, current=lambda: snapshot)
            store = SessionStore()
            session = store.open()
            lease = manager.get(session, manager.open(session, snapshot, "1/4", 0)["lease"])
            try:
                yield manager, session, lease, snapshot
            finally:
                manager.close(session, lease.token)
                store.close_all()

    def test_candidates_follow_the_use_order_from_the_cursor_and_skip_sources_that_have_a_proxy(self):
        with self.manager_for(["a", "b", "c"]) as (manager, session, lease, snapshot):
            episode = self.episode_of(snapshot, ["a", "b", "c"])
            self.assertEqual(manager._proxy_candidates(lease, preload_order(0, 3), episode), ("a", "b", "c"))
            self.assertEqual(manager._proxy_candidates(lease, preload_order(2, 3), episode), ("c", "b", "a"))
            self.assertEqual(manager._proxy_candidates(lease, preload_order(1, 3), episode), ("b", "c", "a"))
            # Proxy já indexado (qualquer arquivo existente serve: a passada só confere que ele existe, sem checksum).
            key = manager._source_key(snapshot.validation["sources"][1])
            manager._auto[key] = (Path(snapshot.validation["sources"][1]["path"]), "0" * 64, 0.0)
            self.assertEqual(manager._proxy_candidates(lease, preload_order(0, 3), episode), ("a", "c"))

    def test_schedule_proxy_starts_sources_in_the_order_given_up_to_the_limit(self):
        with gpu_detected(usable=False) as (_, requested), self.manager_for(["a", "b", "c"]) as (manager, session, lease, snapshot):
            with throttled_ffmpeg("0.5"):
                manager._schedule_proxy(lease, ("c", "a", "b"), limit=1)
                wait_until(lambda: len(proxy_commands(requested)) == 1, message="o primeiro proxy não começou")
                used = [Path(command[command.index("-i") + 1]).stem for command in proxy_commands(requested)]
                self.assertEqual(used, ["c"], "o primeiro da ordem dada é o primeiro a começar")
                manager._schedule_proxy(lease, ("a", "b"), limit=1)
                time.sleep(0.4)
                self.assertEqual(len(proxy_commands(requested)), 1, "acima do limite nenhum proxy novo começa")
                self.assertEqual(len(manager._auto_jobs), 1)


class BackgroundQueueOrderTests(UiTestCase):
    """A3: com as vagas cheias, a vaga que se abre vai à janela de posição melhor, e não à que esperava há mais tempo."""

    def test_background_waiters_get_the_slot_by_queue_position_not_by_arrival_order(self):
        worse, better = "review-video-" + "1" * 64, "review-video-" + "2" * 64
        with ui_workdir() as root:
            manager = ReviewManager(root, current=lambda: None)
            store = SessionStore()
            session = store.open()
            lease = SimpleNamespace(session=session)
            try:
                for round_number in range(5):
                    started = []
                    blockers = occupy_slots(session.slots, ("stream", "source", "frame"))

                    def wait_for(kind, position):
                        """Job de fundo com a posição dada na fila; guarda a ordem em que recebe a vaga."""
                        process = manager._start_when_free(lease, kind, BLOCKER_ARGUMENTS, check=lambda: None,
                                                           background=lambda: True, rank=lambda: position)
                        started.append((kind, process))

                    threads = []
                    # O pior chega primeiro e já está esperando quando o melhor chega: a ordem de chegada é a contrária.
                    for kind, position in ((worse, 5), (better, 1)):
                        thread = threading.Thread(target=wait_for, args=(kind, position), daemon=True)
                        thread.start()
                        threads.append(thread)
                        wait_until(lambda: kind in manager._bg_waiting, message="o job não entrou na espera")
                    free_slot(session.slots, "frame", blockers.pop("frame"))
                    wait_until(lambda: len(started) == 1, message="nenhum job recebeu a vaga que abriu")
                    self.assertEqual(started[0][0], better, f"rodada {round_number}: a vaga foi para o job de posição pior")
                    free_slot(session.slots, "source", blockers.pop("source"))
                    wait_until(lambda: len(started) == 2, message="o job de posição pior não recebeu a vaga seguinte")
                    self.assertEqual([kind for kind, _ in started], [better, worse])
                    for thread in threads:
                        thread.join(timeout=10)
                    for kind, process in started:
                        free_slot(session.slots, kind, process)
                    free_all(session.slots, blockers)
                    self.assertEqual(manager._bg_waiting, {})
            finally:
                session.slots.terminate_all()
                store.close_all()

    def test_a_waiter_without_rank_never_blocks_nor_is_blocked_and_ties_and_sessions_are_resolved(self):
        with ui_workdir() as root:
            manager = ReviewManager(root, current=lambda: None)
            store = SessionStore()
            session, other = store.open(), store.open()
            try:
                held = "review-video-" + "3" * 64
                manager._bg_waiting[held] = (session, lambda: 1)
                self.assertFalse(manager._better_waiter("review-proxy-" + "4" * 64, session, None),
                                 "o proxy, sem posição, não é segurado pela fila de janelas")
                self.assertTrue(manager._better_waiter("review-video-" + "5" * 64, session, lambda: 2),
                                "posição pior espera a melhor")
                self.assertFalse(manager._better_waiter("review-video-" + "5" * 64, session, lambda: 0),
                                 "posição melhor não espera a pior")
                self.assertFalse(manager._better_waiter("review-video-" + "2" * 64, session, lambda: 1),
                                 "empate se desfaz pelo identificador, sempre do mesmo jeito")
                self.assertTrue(manager._better_waiter("review-video-" + "4" * 64, session, lambda: 1))
                self.assertFalse(manager._better_waiter("review-video-" + "5" * 64, other, lambda: 2),
                                 "a fila é por sessão: o job de outra sessão não disputa estas vagas")
            finally:
                store.close_all()


class PreloadBudgetTests(UiTestCase):
    """Mantém a concorrência dos proxies do passo 4 dentro das vagas de fundo, com a primeira vaga sempre de uma janela."""

    def test_a_window_takes_the_first_background_slot_and_proxies_fill_the_rest_without_filling_the_session(self):
        with ui_workdir() as root:
            eligible_workdir(root, ["a", "b", "c"])
            # Episódio de uma janela só (a do cursor) e sem navegador para pedi-la: sem carência a pré-carga a assume.
            # Passo 8b (ajuste só da montagem, as asserções são as de antes): este teste trata de janela e proxies. O áudio
            # contínuo do episódio é um terceiro job de fundo (a segunda vaga, `PersistedAudioTests`), e quando ele termina a vaga
            # dele pode ir legitimamente a um segundo proxy enquanto a janela, mais lenta, ainda segura a primeira; com o áudio
            # ligado a contagem de proxies deste teste dependia de qual dos dois acabava primeiro. Aqui a versão não tem áudio.
            with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0), gpu_detected(usable=True) as (_, requested), \
                    patch.object(ReviewManager, "_audio_key_of", lambda self, snapshot: None), \
                    throttled_ffmpeg("0.5"), serving(root, preload=True) as harness:
                client = harness.client()
                token, session, _ = open_review(harness, client, "1/4", "0")
                wait_until(lambda: len(proxy_commands(requested)) >= 1 and len(window_commands(requested)) >= 1,
                           message="a pré-carga não abriu a janela e o primeiro proxy")
                self.assertEqual(len(window_commands(requested)), 1)
                self.assertEqual(len(proxy_commands(requested)), 1, "com uma janela pendente o proxy só ocupa a vaga que sobra")
                self.assertLessEqual(len(slot_kinds(session)), 2, "uma vaga fica livre para o cursor")
                time.sleep(PRELOAD_TICK_S * 3)
                self.assertEqual(len(proxy_commands(requested)), 1, "o segundo proxy não pode tomar a vaga da janela")
                wait_until(lambda: len(proxy_commands(requested)) == 3, timeout_s=120,
                           message="os proxies não foram feitos depois da janela")
                used = [Path(command[command.index("-i") + 1]).stem for command in proxy_commands(requested)]
                self.assertEqual(used[0], "a", "o primeiro proxy é o da fonte que o cursor usa primeiro")
                self.assertEqual(sorted(used), ["a", "b", "c"])

    def test_windows_ahead_wait_for_the_proxy_of_the_source_they_read_and_start_after_it(self):
        """2.18.0: com o proxy de uma fonte em preparo, só a janela mais perto do cursor sai do original; as adiantadas
        que leem a mesma fonte esperam o proxy, e saem depois dele."""
        with ui_workdir() as root:
            make_source(root / "sources" / "a.mp4", "1920x1080")
            # 12 s da mesma fonte em trechos de 1 s: três janelas de 5 s (0-5, 5-10, 10-12), todas lendo `a`.
            plan = {
                "schema_version": 2, "profile": {"aspect_ratio": "16:9"},
                "sources": [{"id": "a", "kind": "video", "path": "sources/a.mp4"}],
                "segments": [{"video": {"source_id": "a", "in_s": index % 2, "out_s": index % 2 + 1, "fit": "preserve"},
                              "audio": {"mode": "mute", "tracks": []}} for index in range(12)],
                "cuts": [], "layers": [], "audio_processing": {"normalize_loudness": False},
            }
            (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0), \
                    patch.object(ReviewManager, "_audio_key_of", lambda self, snapshot: None), \
                    gpu_detected(usable=False) as (_, requested):
                recorded = playback.spawn_ffmpeg  # o de `gpu_detected`, que registra cada comando em `requested`

                def slow_proxy(arguments, **keywords):
                    """Só o proxy lê a 0,15x do tempo real (2 s de fonte, cerca de 13 s): fica vivo bem depois da janela."""
                    items = [str(item) for item in arguments]
                    if "-enc_time_base" in items:
                        position = items.index("-i")
                        items[position:position] = ["-readrate", "0.15"]
                    return recorded(items, **keywords)

                with patch.object(playback, "spawn_ffmpeg", slow_proxy), serving(root, preload=True) as harness:
                    self.check_windows_wait_for_the_proxy(harness, requested)

    def check_windows_wait_for_the_proxy(self, harness, requested):
        """Corpo do teste acima, com o servidor de pé: janela do cursor e proxy, espera, e as adiantadas depois dele."""
        client = harness.client()
        open_review(harness, client, "1/4", "0")
        manager = harness.server.review
        wait_until(lambda: len(proxy_commands(requested)) == 1 and len(window_commands(requested)) >= 1,
                   message="a pré-carga não abriu a janela do cursor e o proxy")
        # A janela do cursor termina rápido; com o proxy ainda vivo, nenhuma janela adiantada sai do original.
        time.sleep(PRELOAD_TICK_S * 6)
        self.assertTrue(manager._auto_jobs, "o proxy desacelerado ainda está em preparo")
        self.assertEqual(len(window_commands(requested)), 1, "as janelas adiantadas esperam o proxy da fonte")
        wait_until(lambda: not manager._auto_jobs, timeout_s=60, message="o proxy não terminou")
        wait_until(lambda: len(window_commands(requested)) == 3, timeout_s=60,
                   message="as janelas adiantadas não saíram depois do proxy")


# --- Phase 9, passo 8b (P21): o áudio contínuo do episódio, persistido e entregue do disco -------------------------------


def audio_entries(root):
    """Entradas `audio` do manifesto, `{nome: entrada}`, ou `{}` enquanto ele não existe ou está sendo substituído."""
    try:
        return {name: entry for name, entry in read_manifest(root).items() if entry.get("kind") == "audio"}
    except (OSError, ValueError):
        return {}


def audio_spawns(calls):
    """FFmpeg do áudio contínuo (saída `tee` com o framecrc do priming) entre os que `counted_spawns` registrou."""
    return [call for call in calls if "tee" in call]


@contextmanager
def slow_audio(rate="4"):
    """Atrasa só o FFmpeg do áudio contínuo (`-readrate` na primeira entrada), para o job ficar comprovadamente vivo."""
    real = playback.spawn_ffmpeg

    def spawn(arguments, **keywords):
        items = list(arguments)
        if "tee" in items:
            position = items.index("-i")
            items[position:position] = ["-readrate", rate]
        return real(items, **keywords)

    with patch.object(playback, "spawn_ffmpeg", spawn):
        yield


def audio_plan(document, *, gain_db=None):
    """Cópia do plano com o ganho da trilha de áudio do primeiro segmento trocado: muda o áudio e não o vídeo."""
    copy = json.loads(json.dumps(document))
    copy["segments"][0]["audio"]["tracks"][0]["gain_db"] = gain_db
    return copy


def processed_plan(document):
    """Cópia do plano com normalização (-16 LUFS) e limiter (-1 dBFS) ligados: a cadeia que a phase 10 trocou."""
    copy = json.loads(json.dumps(document))
    copy["audio_processing"] = {"normalize_loudness": True, "target_lufs": -16,
                                "limiter": {"enabled": True, "ceiling_dbfs": -1}, "ducking": False}
    return copy


class PersistedAudioTests(BigSourceTestCase):
    """P21: a pré-carga gera o áudio do episódio inteiro numa passada, persiste no cache e o servidor o entrega do disco.

    O vídeo vem do cache em ~50 ms, e o áudio, refeito pelo FFmpeg a partir do cursor a cada busca, levava 1,8 s para responder
    o cabeçalho (S04E41). Aqui o áudio contínuo é um derivado do cache como a janela: chave de conteúdo, manifesto, checksum,
    teto, descarte, `ui clean`; a rota o entrega a partir de qualquer ponto sem abrir FFmpeg, e enquanto ele não está
    pronto vale o fluxo antigo a partir do cursor (P11). O fixture é o vídeo grande de 20 s (quatro janelas de 125 quadros).
    """

    @contextmanager
    def preloading(self, plan=None, *, resolution="1/4", names=("big.mp4",), grace=0.0, preload=True):
        """Trabalho, servidor com a pré-carga ligada e um vínculo aberto, com os FFmpeg criados contados.

        Sem carência de cursor a pré-carga assume a janela do cursor (não há navegador para pedi-la).
        """
        with ui_workdir() as root:
            self.install(root, plan or self.big_plan(), names=names)
            with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", grace), counted_spawns() as spawned, \
                    serving(root, preload=preload) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, resolution, "0")
                yield root, harness, client, token, session, origin, spawned

    def ready_audio(self, root, harness, token):
        """Espera o áudio contínuo da versão do vínculo publicado e devolve `(caminho, entrada)`."""
        manager = harness.server.review
        key = manager._audio_key_of(manager._leases[token].snapshot)
        entries = wait_until(lambda: {name: entry for name, entry in audio_entries(root).items() if entry["key"] == key},
                             timeout_s=90, message="o áudio contínuo não foi publicado")
        (name, entry), = entries.items()
        return root / ".tmp" / CACHE_DIRECTORY / name, entry

    def test_the_preload_encodes_the_whole_audio_once_and_publishes_it_with_its_content_key(self):
        with self.preloading() as (root, harness, client, token, session, origin, spawned):
            manager = harness.server.review
            key = manager._audio_key_of(manager._leases[token].snapshot)
            self.assertRegex(key, r"^[0-9a-f]{64}$")
            path, entry = self.ready_audio(root, harness, token)
            self.assertTrue(path.name.endswith(".m4a"), "o áudio não é um `.mp4` de janela: o cache conta cada tipo à parte")
            self.assertEqual((entry["kind"], entry["key"], entry["codec"], entry["priming"]), ("audio", key, "mp4a.40.2", 1024))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])
            index = review_module.scan_audio_fragments(path)
            seconds = (index.ticks[-1] + 1024 - entry["priming"]) / 48000
            self.assertAlmostEqual(seconds, 20.0, delta=0.1, msg="o arquivo não cobre o episódio inteiro")
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90,
                       message="a consulta seguiu dizendo que há preparo")
            self.assertEqual(len(audio_spawns(spawned)), 1, "o áudio é uma passada só")
            self.assertEqual(cache_files(root, ".part"), [])
            self.assertEqual(manager._audio_jobs, {})

    def test_the_audio_is_prepared_right_after_the_first_window_and_before_the_rest_of_the_windows(self):
        """Prioridade da P21: a janela mais perto do cursor e o áudio ocupam as duas vagas de fundo, e só depois o resto.

        A ordem conferida é a das decisões da pré-carga (tomadas sob a trava, numa passada), e não a de nascimento dos
        FFmpeg: a janela e o áudio sobem em threads e vagas diferentes, e a ordem de spawn entre as duas variava com a
        carga da máquina sem defeito nenhum (registro de 2026-11-14).
        """
        decisions: list[str] = []
        start_window, schedule_audio = ReviewManager._start_preload_window, ReviewManager._schedule_audio

        def window(manager, lease, item):
            decisions.append("window")
            return start_window(manager, lease, item)

        def audio(manager, lease, key):
            decisions.append("audio")
            return schedule_audio(manager, lease, key)

        with patch.object(ReviewManager, "_start_preload_window", window), \
                patch.object(ReviewManager, "_schedule_audio", audio), \
                self.preloading() as (root, harness, client, token, session, origin, spawned):
            self.ready_audio(root, harness, token)
            wait_until(lambda: len(published_window_entries(root)) == 4, timeout_s=90, message="as janelas não ficaram prontas")
            kinds = ["audio" if "tee" in call else "window" if "-frames:v" in call else "other" for call in spawned]
            self.assertIn("audio", kinds)
            self.assertEqual(kinds.count("window"), 4)
            self.assertIn("audio", decisions)
            self.assertLessEqual(decisions.index("audio"), 1,
                                 f"o áudio devia ser decidido logo depois da primeira janela: {decisions}")

    def test_the_audio_job_never_takes_more_than_the_two_background_slots_with_the_windows(self):
        with slow_audio("2"), self.preloading() as (root, harness, client, token, session, origin, spawned):
            occupied, audio_seen = [], []

            def finished():
                kinds = slot_kinds(session)
                occupied.append(len(kinds))
                audio_seen.append(any(kind.startswith("review-audio-") for kind in kinds))
                return episode_status(self, client, token)["ready"] == 4 and not harness.server.review._audio_jobs

            wait_until(finished, timeout_s=90, message="o episódio não terminou")
            self.assertLessEqual(max(occupied), PRELOAD_BACKGROUND_SLOTS, "o fundo nunca ocupa as três vagas da sessão")
            self.assertTrue(any(audio_seen), "o job do áudio não ocupou uma vaga de FFmpeg da sessão")

    def test_the_status_keeps_saying_there_is_preparation_while_only_the_audio_is_missing(self):
        with slow_audio("1"), self.preloading() as (root, harness, client, token, session, origin, spawned):
            seen = wait_until(lambda: (lambda data: data if data["ready"] == data["total"] else None)(
                episode_status(self, client, token)), timeout_s=90, message="as janelas não ficaram prontas")
            self.assertIs(seen["preparing"], True, "só o áudio falta e a consulta já parou de avisar")
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90,
                       message="o áudio não terminou")
            self.assertEqual(len(audio_entries(root)), 1)

    def test_a_video_only_edit_keeps_the_audio_and_an_audio_edit_makes_a_new_one(self):
        with self.preloading() as (root, harness, client, token, session, origin, spawned):
            first_path, first = self.ready_audio(root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")

            def switch_to(document):
                """Grava o plano, espera a vigia o publicar e abre o vínculo da nova versão."""
                before = client.get("/api/state").json["data"]["plan"]["plan_sha256"]
                self.write_plan(root, document)
                wait_until(lambda: client.get("/api/state").json["data"]["plan"]["plan_sha256"] != before,
                           message="a vigia não publicou a nova versão")
                return open_review(harness, client, "1/4", "0")[0]

            token = switch_to(text_plan(self.big_plan(), "Texto novo"))
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            self.assertEqual(len(audio_spawns(spawned)), 1, "editar só o vídeo refez o áudio do episódio")
            self.assertEqual(list(audio_entries(root)), [first_path.name])
            token = switch_to(audio_plan(self.big_plan(), gain_db=4))
            second_path, second = self.ready_audio(root, harness, token)
            self.assertNotEqual(second["key"], first["key"])
            self.assertEqual(len(audio_spawns(spawned)), 2, "editar o áudio devia gerar o áudio novo")
            self.assertEqual(sorted(audio_entries(root)), sorted([first_path.name, second_path.name]))

    def test_a_seek_is_served_from_the_persisted_audio_without_opening_ffmpeg(self):
        with self.preloading() as (root, harness, client, token, session, origin, spawned):
            path, entry = self.ready_audio(root, harness, token)
            index = review_module.scan_audio_fragments(path)
            data = path.read_bytes()
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            known = len(spawned)
            for seconds, frame in (("0", 0), ("5.000000", 125), ("12.340000", 308), ("19.960000", 499)):
                with self.subTest(t=seconds):
                    response = client.get(f"/api/review/audio?lease={token}&t={seconds}")
                    self.assertEqual(response.status, 200, response.body[:200])
                    headers = response.headers
                    self.assertEqual(headers["x-editor-first-frame"], str(frame))
                    self.assertEqual(headers["x-editor-audio-origin-frame"], "0", "o arquivo parte da origem do episódio")
                    self.assertEqual(headers["x-editor-rate"], "25")
                    self.assertEqual((headers["x-editor-priming-samples"], headers["x-editor-priming-time-base"]),
                                     ("1024", "1/48000"))
                    self.assertEqual(headers["x-editor-codec"], "mp4a.40.2")
                    self.assertEqual(headers["x-editor-cache"], "hit")
                    start = index.start_for(Fraction(frame, 25), 1024)
                    expected = data[:index.init_end] + data[start:index.end]
                    self.assertEqual(response.body, expected, "o corpo não é a inicialização mais os fragmentos desde o pré-roll")
                    self.assertEqual(headers["content-length"], str(len(expected)))
            self.assertEqual(len(spawned), known, "servir do disco abriu um FFmpeg")
            self.assertFalse([kind for kind in slot_kinds(session) if kind.startswith("review-audio-")])

    def test_a_cursor_after_the_last_audible_packet_is_silence_and_the_video_only_tail_has_no_audio(self):
        document = {**self.big_plan(), "segments": [segment(0, 10), segment(10, 20, mode="mute", tracks=[])]}
        with self.preloading(document) as (root, harness, client, token, session, origin, spawned):
            self.ready_audio(root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            known = len(spawned)
            inside = client.get(f"/api/review/audio?lease={token}&t=9.5")
            self.assertEqual((inside.status, inside.headers["x-editor-audio-origin-frame"]), (200, "0"))
            self.assertEqual(client.get(f"/api/review/audio?lease={token}&t=15").status, 204)
            self.assertEqual(client.get(f"/api/review/audio?lease={token}&t=19.96").status, 204)
            self.assertEqual(len(spawned), known)

    def test_a_corrupt_persisted_audio_is_never_served_falls_back_to_the_cursor_stream_and_is_rebuilt(self):
        with self.preloading() as (root, harness, client, token, session, origin, spawned):
            path, entry = self.ready_audio(root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            manager = harness.server.review
            payload = bytearray(path.read_bytes())
            payload[len(payload) // 2] ^= 0xFF
            path.write_bytes(bytes(payload))
            response = client.get(f"/api/review/audio?lease={token}&t=5.000000")
            self.assertEqual(response.status, 200)
            self.assertNotIn("x-editor-audio-origin-frame", response.headers, "o arquivo corrompido foi servido como válido")
            self.assertGreaterEqual(len(audio_spawns(spawned)), 2, "o fluxo do cursor deveria ter assumido")
            self.assertNotIn(entry["key"], manager._audio)
            fresh = wait_until(lambda: {name: item for name, item in audio_entries(root).items()
                                        if item["key"] == entry["key"] and name != path.name}, timeout_s=90,
                               message="o áudio corrompido não foi refeito")
            (name, rebuilt), = fresh.items()
            self.assertEqual(hashlib.sha256((root / ".tmp" / CACHE_DIRECTORY / name).read_bytes()).hexdigest(), rebuilt["sha256"])

    def test_the_persisted_audio_survives_stop_and_start_and_is_served_without_a_new_encode(self):
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0), serving(root, preload=True) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                path, entry = self.ready_audio(root, harness, token)
                wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            content = path.read_bytes()
            with counted_spawns() as spawned, serving(root, preload=False) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                response = client.get(f"/api/review/audio?lease={token}&t=7.000000")
                self.assertEqual((response.status, response.headers["x-editor-audio-origin-frame"]), (200, "0"))
                index = review_module.scan_audio_fragments(path)
                self.assertEqual(response.body, content[:index.init_end] + content[index.start_for(Fraction(7), 1024):index.end])
                self.assertEqual(audio_spawns(spawned), [], "reabrir a interface recodificou o áudio")
            # `ui clean` (com a interface parada) apaga o áudio junto com o resto do cache (A10).
            result = review_module.clean_review_cache(root)
            self.assertEqual(result["preserved"], 0)
            self.assertFalse((root / ".tmp" / CACHE_DIRECTORY).exists())

    def test_a8_the_audio_persisted_before_the_chain_correction_is_not_served_and_the_new_one_is(self):
        """A8: o `.m4a` gerado pela cadeia anterior à phase 10 não é servido; o áudio novo tem outra chave e é o entregue.

        O primeiro servidor roda com a cadeia antiga (`legacy_audio_processing_filters`, o oráculo de
        `tests/test_review_render.py`) e persiste o áudio de um plano com `loudnorm` e limiter. O segundo, com o código
        de hoje sobre o mesmo cache e sem pré-carga, não serve o arquivo antigo (a chave é outra) e cai no fluxo do
        cursor. O terceiro, com pré-carga, publica um arquivo novo sob a chave nova e serve o corpo dele. O áudio novo ser
        o PCM da full corrigida é provado por `ReviewPersistedAudioTests`, que usa a cadeia de hoje nos dois lados.
        """
        from editor.render import ffmpeg_graph
        from tests.test_review_render import legacy_audio_processing_filters

        with ui_workdir() as root:
            self.install(root, processed_plan(self.big_plan()), names=("big.mp4",))
            with patch.object(ffmpeg_graph, "_audio_processing_filters", legacy_audio_processing_filters), \
                    patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0), serving(root, preload=True) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                old_path, old_entry = self.ready_audio(root, harness, token)
                wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            with counted_spawns() as spawned, serving(root, preload=False) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                manager = harness.server.review
                self.assertNotEqual(manager._audio_key_of(manager._leases[token].snapshot), old_entry["key"],
                                    "a chave não mudou com a cadeia de áudio")
                response = client.get(f"/api/review/audio?lease={token}&t=7.000000")
                # Phase 15 (D14, assertiva alterada de propósito): o plano normaliza e este servidor ainda não mediu o ganho da
                # versão (nenhum `.gain` para a chave nova, sem pré-carga), então o áudio sai mudo (204) em vez de 200 pelo
                # fluxo do cursor com outro volume que o da full. O que o teste prova, não servir o `.m4a` antigo, segue valendo
                # (`x-editor-audio-origin-frame` ausente) e nenhum FFmpeg de áudio é aberto; o áudio novo com o ganho é o do
                # terceiro servidor, abaixo.
                self.assertEqual(response.status, 204)
                self.assertNotIn("x-editor-audio-origin-frame", response.headers, "o áudio antigo foi servido")
                self.assertEqual(len(audio_spawns(spawned)), 0)
            with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0), serving(root, preload=True) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                new_path, new_entry = self.ready_audio(root, harness, token)
                wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
                self.assertNotEqual(new_entry["key"], old_entry["key"])
                self.assertNotEqual(new_path, old_path)
                self.assertTrue(old_path.exists(), "o áudio antigo continua no disco, só não é servido")
                index = review_module.scan_audio_fragments(new_path)
                data = new_path.read_bytes()
                response = client.get(f"/api/review/audio?lease={token}&t=7.000000")
                self.assertEqual((response.status, response.headers["x-editor-audio-origin-frame"]), (200, "0"))
                self.assertEqual(response.body, data[:index.init_end] + data[index.start_for(Fraction(7), 1024):index.end])

    def test_a_changed_audio_source_makes_the_old_audio_unservable(self):
        with ui_workdir() as root:
            self.install(root, self.big_plan(), names=("big.mp4",))
            with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0), serving(root, preload=True) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                path, entry = self.ready_audio(root, harness, token)
                wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            source = root / "sources" / "big.mp4"
            stat = source.stat()
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
            with counted_spawns() as spawned, serving(root, preload=False) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                response = client.get(f"/api/review/audio?lease={token}&t=7.000000")
                self.assertEqual(response.status, 200)
                self.assertNotIn("x-editor-audio-origin-frame", response.headers,
                                 "a fonte mudou de data e o áudio antigo foi servido")
                self.assertEqual(len(audio_spawns(spawned)), 1)

    def test_before_the_audio_is_ready_the_cursor_stream_keeps_serving_as_before(self):
        with self.preloading(preload=False) as (root, harness, client, token, session, origin, spawned):
            response = client.get(f"/api/review/audio?lease={token}&t=0")
            self.assertEqual(response.status, 200)
            self.assertNotIn("x-editor-audio-origin-frame", response.headers)
            self.assertEqual(len(audio_spawns(spawned)), 1)

    def test_a_stale_or_foreign_lease_never_gets_the_persisted_audio(self):
        with self.preloading() as (root, harness, client, token, session, origin, spawned):
            self.ready_audio(root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            stranger = harness.client()
            self.assertEqual(stranger.get(f"/api/review/audio?lease={token}&t=0").status, 401)
            self.assertEqual(client.get(f"/api/review/audio?lease={'x' * 43}&t=0").status, 401)
            self.write_plan(root, text_plan(self.big_plan(), "Outra versão"))
            wait_until(lambda: client.get(f"/api/review/audio?lease={token}&t=0").status == 409,
                       message="a lease da versão antiga continuou recebendo áudio")
            self.assertEqual(client.get(f"/api/review/audio?lease={token}&t=0").json["error"]["code"], "PLAN_INVALID")

    def test_audio_entries_have_an_exact_shape_and_only_audio_is_an_m4a(self):
        valid = review_module._valid_entry
        name = "a" * 32 + ".m4a"
        good = {"device": 1, "inode": 2, "sha256": "b" * 64, "kind": "audio", "key": "c" * 64, "codec": "mp4a.40.2",
                "priming": 1024}
        self.assertTrue(valid(name, good))
        for label, entry in (
            ("sem priming", {key: value for key, value in good.items() if key != "priming"}),
            ("priming zero", {**good, "priming": 0}),
            ("priming booleano", {**good, "priming": True}),
            ("priming texto", {**good, "priming": "1024"}),
            ("codec de vídeo", {**good, "codec": "avc1.64001f"}),
            ("chave curta", {**good, "key": "c" * 63}),
            ("campo a mais", {**good, "first": 0}),
            ("sem checksum", {**good, "sha256": None}),
        ):
            with self.subTest(case=label):
                self.assertFalse(valid(name, entry))
        self.assertFalse(valid("a" * 32 + ".mp4", good), "áudio publicado como `.mp4` de janela")
        window = {"device": 1, "inode": 2, "sha256": "b" * 64, "kind": "window", "key": "c" * 64, "codec": "avc1.64001f",
                  "first": 0, "end": 125}
        self.assertTrue(valid("a" * 32 + ".mp4", window))
        self.assertFalse(valid(name, window), "janela publicada como `.m4a`")

    def test_the_discard_orders_place_the_audio_after_the_windows_and_before_the_proxies_it_costs_less_than(self):
        # Phase 15 (D5): o ganho de normalização entra no fim das duas ordens (o mais caro de refazer por byte).
        self.assertEqual(review_module.CEILING_DISCARD_ORDER,
                         ("unused_windows", "unused_audio", "unused_proxies", "unused_gains"))
        self.assertEqual(review_module.PRESSURE_DISCARD_ORDER,
                         ("unused_windows", "unused_audio", "displayed_windows", "unused_proxies", "displayed_audio",
                          "displayed_proxies", "unused_gains", "displayed_gains"))

    def test_the_ceiling_discards_the_audio_of_an_old_version_and_keeps_the_one_the_displayed_version_uses(self):
        with self.preloading() as (root, harness, client, token, session, origin, spawned):
            manager = harness.server.review
            old_path, old = self.ready_audio(root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            before = client.get("/api/state").json["data"]["plan"]["plan_sha256"]
            self.write_plan(root, audio_plan(self.big_plan(), gain_db=4))
            wait_until(lambda: client.get("/api/state").json["data"]["plan"]["plan_sha256"] != before, message="sem versão nova")
            client.request("POST", "/api/review/close", headers=origin, body=json.dumps({"lease": token}).encode())
            token = open_review(harness, client, "1/4", "0")[0]
            new_path, new = self.ready_audio(root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            self.assertTrue(old_path.exists() and new_path.exists())
            with with_ceiling(1):
                manager._enforce_ceiling(new_path)
            self.assertFalse(old_path.exists(), "o áudio que nenhuma versão exibida usa devia sair pelo teto")
            self.assertNotIn(old["key"], manager._audio)
            self.assertTrue(new_path.exists(), "o áudio da versão exibida nunca sai pelo teto")
            self.assertIn(new["key"], manager._audio)
            self.assertNotIn(old_path.name, read_manifest(root))
            with with_ceiling(1):
                manager._enforce_ceiling(old_path)  # nada além do exibido sobra: o que a versão exibida usa fica
            self.assertTrue(new_path.exists())

    def test_the_audio_being_sent_is_never_discarded_and_the_send_holds_the_file_open_only_while_it_lasts(self):
        with self.preloading() as (root, harness, client, token, session, origin, spawned):
            path, entry = self.ready_audio(root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=90, message="não terminou")
            manager = harness.server.review
            lease = manager._leases[token]
            with manager.open_audio(lease, 0) as delivery:
                self.assertIsNotNone(delivery)
                self.assertFalse(delivery.silent)
                self.assertIs(manager._evict_one("audio", entry["key"], path), False, "o envio em andamento perdeu o arquivo")
                self.assertTrue(path.exists())
                self.assertEqual(b"".join(delivery.chunks())[4:8], b"ftyp")
            self.assertTrue(path.exists())
            self.assertIs(manager._evict_one("audio", entry["key"], path), True)
            self.assertFalse(path.exists())
            self.assertNotIn(entry["key"], manager._audio)

    def test_an_audio_job_taken_by_the_cursor_returns_to_the_queue_and_publishes_once(self):
        with slow_audio("4"), self.preloading() as (root, harness, client, token, session, origin, spawned):
            manager = harness.server.review
            wait_until(lambda: any(kind.startswith("review-audio-") for kind in slot_kinds(session)),
                       message="o job do áudio não começou")
            blockers = occupy_slots(session.slots, ("stream", "source", "frame"))
            try:
                wait_until(lambda: not any(kind.startswith("review-audio-") for kind in slot_kinds(session)),
                           message="o cursor não recolheu o áudio de fundo")
                self.assertEqual(audio_entries(root), {})
            finally:
                free_all(session.slots, blockers)
            path, entry = self.ready_audio(root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=120, message="não terminou")
            self.assertGreaterEqual(len(audio_spawns(spawned)), 2, "o áudio recolhido não recomeçou")
            self.assertEqual(len(audio_entries(root)), 1)
            self.assertEqual(len(cache_files(root, ".m4a")), 1, "sobrou um áudio de uma tentativa descartada")
            self.assertEqual(cache_files(root, ".part"), [])
            review_module.scan_audio_fragments(path)

    def test_closing_the_last_page_cancels_the_audio_job_without_publishing_anything_partial(self):
        with slow_audio("1"), self.preloading() as (root, harness, client, token, session, origin, spawned):
            manager = harness.server.review
            wait_until(lambda: any(kind.startswith("review-audio-") for kind in slot_kinds(session)),
                       message="o job do áudio não começou")
            closed = client.request("POST", "/api/review/close", headers=origin, body=json.dumps({"lease": token}).encode())
            self.assertEqual(closed.status, 200)
            wait_until(lambda: not manager._audio_jobs, message="o job do áudio seguiu depois da última página")
            self.assertEqual(cache_files(root, ".m4a"), [])
            self.assertEqual(cache_files(root, ".part"), [])
            self.assertEqual(audio_entries(root), {})


# --- Phase 15 (passo 2): o ganho estático de normalização no cache da revisão ---------------------------------------------


def gain_entries(root):
    """Entradas `gain` do manifesto, `{nome: entrada}`, ou `{}` enquanto ele não existe ou está sendo substituído."""
    try:
        return {name: entry for name, entry in read_manifest(root).items() if entry.get("kind") == "gain"}
    except (OSError, ValueError):
        return {}


def measurement_spawns(calls):
    """FFmpeg da medição do ganho (passada do AAC com `-vn` e passada do `ebur128`) entre os que `counted_spawns` registrou."""
    return [call for call in calls if "-vn" in call or any("ebur128" in item for item in call)]


class GainServingCase(BigSourceTestCase):
    """Base dos testes do ganho de normalização na revisão: o vídeo grande de 20 s com `processed_plan` (-16 LUFS, -1 dBFS)."""

    @contextmanager
    def serve_plan(self, *, preload=True, plan=None, root=None):
        """Trabalho com o plano que normaliza, servidor (com ou sem pré-carga) e um vínculo aberto, com os FFmpeg contados."""
        with contextlib.ExitStack() as stack:
            workdir = root
            if workdir is None:
                workdir = stack.enter_context(ui_workdir())
                self.install(workdir, plan or processed_plan(self.big_plan()), names=("big.mp4",))
            with patch.object(review_module, "PRELOAD_CURSOR_GRACE_S", 0.0), counted_spawns() as spawned,                     serving(workdir, preload=preload) as harness:
                client = harness.client()
                token, session, origin = open_review(harness, client, "1/4", "0")
                yield workdir, harness, client, token, session, origin, spawned

    def measured_gain(self, root):
        """Espera a entrada `gain` publicada e devolve `(caminho, entrada, ganho decodificado)`."""
        def valid():
            """A entrada do manifesto e o conteúdo dela decodificado, só quando o valor é válido (um adulterado não conta)."""
            entries = gain_entries(root)
            if len(entries) != 1:
                return None
            (name, entry), = entries.items()
            path = root / ".tmp" / CACHE_DIRECTORY / name
            try:
                gain = loudness.decode_gain(path.read_bytes())
            except OSError:
                return None
            return None if gain is None else (path, entry, gain)

        return wait_until(valid, timeout_s=120, message="o ganho válido não foi publicado")


class ReviewGainCacheTests(GainServingCase):
    """D2, D5 e D14: a revisão mede o ganho da full em vagas da sessão, o guarda no cache, o reaproveita e nunca serve áudio sem ele."""

    def test_a5_the_gain_is_measured_in_session_slots_before_the_audio_and_the_audio_carries_it(self):
        """A5: a pré-carga mede o ganho (FFmpeg da sessão) e só depois codifica o áudio persistido, com o mesmo ganho.

        O "só depois" é conferido na decisão: quando o áudio persistido é agendado, o ganho final já está publicado. A
        ordem de nascimento dos FFmpeg, conferida antes, variava sob carga sem defeito (registro de 2026-11-28).
        """
        scheduled_with_gain: list[bool] = []
        schedule_audio = ReviewManager._schedule_audio

        def audio(manager, lease, key):
            scheduled_with_gain.append(manager._gain_lookup(key) is not None)
            return schedule_audio(manager, lease, key)

        with patch.object(ReviewManager, "_schedule_audio", audio), \
                self.serve_plan() as (root, harness, client, token, session, origin, spawned):
            manager = harness.server.review
            key = manager._audio_key_of(manager._leases[token].snapshot)
            path, entry, gain = self.measured_gain(root)
            self.assertEqual((entry["kind"], entry["key"], path.name), ("gain", key, key[:32] + ".gain"))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])
            self.assertEqual(gain.target_lufs, -16.0)
            audio_path, audio_entry = PersistedAudioTests.ready_audio(self, root, harness, token)
            self.assertEqual(audio_entry["key"], key)
            measuring = measurement_spawns(spawned)
            self.assertGreaterEqual(len(measuring), 2, "a medição tem a passada do AAC e a do ebur128")
            self.assertTrue(scheduled_with_gain, "o áudio persistido não foi agendado pela pré-carga")
            self.assertTrue(all(scheduled_with_gain), "o áudio persistido foi agendado antes do ganho final")
            # O áudio persistido leva o ganho medido: a sonoridade dele é a que a medição viu (AAC 128k contra 192k).
            from tests.test_loudness import ebur128_metrics
            self.assertAlmostEqual(ebur128_metrics(audio_path)["integrated_lufs"], gain.integrated_lufs, delta=0.6)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=120, message="não terminou")
            self.assertEqual(manager._gain_jobs, {})
            self.assertEqual(cache_files(root, ".part"), [])
            self.assertEqual(manager.audio_gain(manager._leases[token].snapshot), (True, gain.gain_db))

    def test_a17_concurrent_audio_requests_with_a_cold_cache_never_answer_500_and_a_failure_logs_stage_and_reason(self):
        """A17: com cache frio e plano que normaliza, pedidos de áudio em rajada (a página insistindo, o cursor buscando) não
        dão 500: o último fica com o encoder (200) e os substituídos por ele respondem 409; o log registra etapa e motivo."""
        with self.serve_plan() as (root, harness, client, token, session, origin, spawned):
            manager = harness.server.review
            snapshot = manager._leases[token].snapshot
            wait_until(lambda: manager.audio_gain(snapshot)[0], timeout_s=120, message="o ganho não foi medido")
            statuses: list[int] = []
            guard = threading.Lock()

            def ask() -> None:
                """Um pedido de áudio do cursor em 1,6 s, como o player refaz a cada tentativa."""
                response = client.get(f"/api/review/audio?lease={token}&t=1.6")
                with guard:
                    statuses.append(response.status)

            threads = [threading.Thread(target=ask) for _ in range(9)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)

            self.assertEqual(len(statuses), 9)
            self.assertNotIn(500, statuses, statuses)
            self.assertIn(200, statuses, statuses)
            self.assertLessEqual(set(statuses), {200, 204, 409})
            failures = [line for line in harness.logs if line.startswith("ui: áudio da revisão falhou")]
            for line in failures:
                self.assertRegex(line, r"etapa=[^=]+ motivo=[^=]+$")
                self.assertNotIn(token, line)
                self.assertNotIn(str(root), line)

    def test_a6_a_gain_already_in_the_cache_is_reused_by_a_new_server_without_measuring(self):
        """A6: com o ganho no cache da versão, um servidor novo não mede e o áudio do cursor leva o mesmo ganho."""
        with ui_workdir() as root:
            self.install(root, processed_plan(self.big_plan()), names=("big.mp4",))
            with self.serve_plan(root=root) as (_, harness, client, token, session, origin, spawned):
                path, entry, gain = self.measured_gain(root)
            with self.serve_plan(root=root, preload=False) as (_, harness, client, token, session, origin, spawned):
                manager = harness.server.review
                self.assertEqual(manager.audio_gain(manager._leases[token].snapshot), (True, gain.gain_db))
                response = client.get(f"/api/review/audio?lease={token}&t=7.000000")
                self.assertEqual(response.status, 200)
                self.assertEqual(measurement_spawns(spawned), [], "o ganho do cache foi medido de novo")

    def test_a8_a_tampered_gain_is_not_used_by_the_review_and_is_measured_again(self):
        """A8: ganho adulterado no cache: a revisão não serve áudio com ele (204), recusa o valor e o mede de novo, igual."""
        with ui_workdir() as root:
            self.install(root, processed_plan(self.big_plan()), names=("big.mp4",))
            with self.serve_plan(root=root) as (_, harness, client, token, session, origin, spawned):
                path, entry, gain = self.measured_gain(root)
                PersistedAudioTests.ready_audio(self, root, harness, token)
                wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=120, message="não terminou")
            record = json.loads(path.read_bytes())
            for name, payload in (("fora da faixa", json.dumps({**record, "gain_db": 99}).encode()),
                                  ("texto", json.dumps({**record, "gain_db": "6"}).encode()),
                                  ("infinito", path.read_bytes().replace(b'"gain_db":' + json.dumps(record["gain_db"]).encode(),
                                                                         b'"gain_db":Infinity'))):
                with self.subTest(valor=name):
                    path.write_bytes(payload)
                    manifest = path.parent / ".manifest.json"
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                    data[path.name]["sha256"] = hashlib.sha256(payload).hexdigest()
                    manifest.write_text(json.dumps(data), encoding="utf-8")
                    with self.serve_plan(root=root, preload=False) as (_, harness, client, token, session, origin, spawned):
                        manager = harness.server.review
                        self.assertEqual(manager.audio_gain(manager._leases[token].snapshot), (False, None))
                        self.assertEqual(measurement_spawns(spawned), [], "sem pré-carga nada deveria medir")
                    with self.serve_plan(root=root) as (_, harness, client, token, session, origin, spawned):
                        _, _, again = self.measured_gain(root)
                        self.assertEqual(again.gain_db, gain.gain_db)
                        self.assertGreaterEqual(len(measurement_spawns(spawned)), 2, "o valor adulterado não foi remedido")

    def test_a9_a_discarded_gain_is_measured_again_to_the_same_value(self):
        """A9: o ganho descartado (teto e pressão usam `_evict_one`) sai do índice e do disco e a pré-carga o mede igual."""
        with self.serve_plan() as (root, harness, client, token, session, origin, spawned):
            manager = harness.server.review
            path, entry, gain = self.measured_gain(root)
            PersistedAudioTests.ready_audio(self, root, harness, token)
            wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=120, message="não terminou")
            with manager._lock:
                pressure = [(kind, item) for kind, item, _ in manager._eviction_candidates(review_module.PRESSURE_DISCARD_ORDER)]
                ceiling = [kind for kind, _, _ in manager._eviction_candidates(review_module.CEILING_DISCARD_ORDER)]
            self.assertEqual(pressure[-1][0], "gain", "o ganho é o último candidato sob pressão")
            self.assertNotIn("gain", ceiling, "o ganho da versão exibida nunca sai pelo teto")
            with manager._lock:
                self.assertTrue(manager._evict_one("gain", entry["key"], path))
            self.assertFalse(path.exists())
            self.assertNotIn(entry["key"], manager._gains)
            before = len(measurement_spawns(spawned))
            wait_until(lambda: gain_entries(root), timeout_s=120, message="o ganho não foi medido de novo")
            self.assertGreater(len(measurement_spawns(spawned)), before)
            _, _, again = self.measured_gain(root)
            self.assertEqual(again.gain_db, gain.gain_db)

    def evicted_then_full(self, evict):
        """Mede o ganho na revisão, solta o vínculo (o ganho deixa de ser da versão exibida), o descarta por `evict(manager,
        path, key)`, confere que o `.gain` saiu do disco e do índice, para o servidor e roda a full real no mesmo trabalho.

        Devolve `(ganho antes do descarte, envelope de `render full`)`; a full não encontra o `.gain` e mede de novo.
        """
        from editor.integrity.approval import approve_workdir
        from editor.render.full import render_full

        with ui_workdir() as root:
            self.install(root, processed_plan(self.big_plan()), names=("big.mp4",))
            with self.serve_plan(root=root) as (_, harness, client, token, session, origin, spawned):
                manager = harness.server.review
                path, entry, gain = self.measured_gain(root)
                PersistedAudioTests.ready_audio(self, root, harness, token)
                wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=120, message="não terminou")
                closed = client.request("POST", "/api/review/close", headers=origin, body=json.dumps({"lease": token}).encode())
                self.assertEqual(closed.status, 200)
                evict(manager, path, entry["key"])
                self.assertFalse(path.exists(), "o .gain seguiu no disco depois do descarte")
                self.assertNotIn(entry["key"], manager._gains)
                self.assertEqual(gain_entries(root), {})
            self.assertEqual(sorted((root / ".tmp" / CACHE_DIRECTORY).glob("*.gain")), [], "o .gain voltou antes da full")
            approve_workdir(root)
            return gain, render_full(root)

    def test_a9_a_gain_over_the_ceiling_leaves_by_enforce_ceiling_and_the_full_recomputes_the_same_value(self):
        """A9 (teto): cache acima do teto, o `.gain` de versão não exibida sai por `_enforce_ceiling` e a full o recalcula igual."""
        def over_ceiling(manager, path, key):
            """Teto zerado: tudo o que não é da versão exibida e não é `keep` precisa sair, o ganho por último."""
            keep = path.parent / "keep.bin"
            with manager._lock:
                order = [kind for kind, _, _ in manager._eviction_candidates(review_module.CEILING_DISCARD_ORDER, keep=keep)]
            self.assertEqual(order[-1:], ["gain"], "o ganho sem versão exibida é o último candidato do teto")
            with patch.object(review_module, "REVIEW_CACHE_CEILING_BYTES", 0):
                manager._enforce_ceiling(keep)

        gain, payload = self.evicted_then_full(over_ceiling)
        self.assertEqual(payload["audio"]["loudness"]["gain_db"], gain.gain_db)

    def test_a9_a_gain_discarded_under_disk_pressure_leaves_by_evict_inactive_and_the_full_recomputes_the_same_value(self):
        """A9 (pressão): ENOSPC repetido descarta derivados até o `.gain` sair por `_evict_inactive`, e a full o recalcula igual."""
        def under_pressure(manager, path, key):
            """A operação falta espaço enquanto o `.gain` existir: cada tentativa descarta um candidato na ordem da pressão."""
            attempts = []

            def operation():
                """Escrita simulada: sem espaço até o ganho ser descartado, depois sucesso."""
                attempts.append(path.exists())
                if path.exists():
                    raise OSError(errno.ENOSPC, "sem espaço")
                return "gravado"

            self.assertEqual(manager._storage_retry(operation), "gravado")
            self.assertGreaterEqual(len(attempts), 2, "nada foi descartado antes do ganho")

        gain, payload = self.evicted_then_full(under_pressure)
        self.assertEqual(payload["audio"]["loudness"]["gain_db"], gain.gain_db)

    def test_a26_a_review_without_space_keeps_the_safe_error_and_never_serves_unnormalized_audio(self):
        """A26 (revisão): sem espaço e sem nada descartável o erro seguro vale, nada fica gravado e o áudio segue mudo (204)."""
        with ui_workdir() as root:
            self.install(root, processed_plan(self.big_plan()), names=("big.mp4",))
            with patch.object(review_module, "_record_owned", side_effect=OSError(errno.ENOSPC, "sem espaço")):
                with self.serve_plan(root=root) as (_, harness, client, token, session, origin, spawned):
                    manager = harness.server.review
                    wait_until(lambda: manager._storage_error is not None, timeout_s=120,
                               message="o erro seguro de falta de espaço não apareceu")
                    self.assertEqual((manager._storage_error.code, manager._storage_error.message),
                                     ("PLAYBACK_FAILED", "Não há espaço suficiente para preparar a revisão."))
                    self.assertEqual(client.get(f"/api/review/audio?lease={token}&t=7.000000").status, 204)
                    # O cliente recebe o erro seguro da UI-CACHE-01 pela rota real da janela de vídeo, sem detalhe interno.
                    video = client.get(f"/api/review/video?lease={token}&frame=0")
                    self.assertEqual((video.status, video.code), (500, "PLAYBACK_FAILED"))
                    self.assertEqual(video.json["error"]["message"], "Não há espaço suficiente para preparar a revisão.")
                    self.assertNotIn("sem espaço", video.body.decode("utf-8"))
                    self.assertEqual(gain_entries(root), {})
            self.assertEqual(sorted(path.name for path in (root / ".tmp" / CACHE_DIRECTORY).glob("*.gain")), [])

    def test_a27_while_the_gain_is_pending_video_and_frames_are_served_and_audio_is_muted(self):
        """A27 (servidor): sem o ganho medido a revisão serve janela de vídeo, quadro e stream sem esperar, e nenhum áudio."""
        with self.serve_plan(preload=False) as (root, harness, client, token, session, origin, spawned):
            status = client.get(f"/api/review/status?lease={token}&frame=0").json["data"]
            self.assertIs(status["measuring"], True)
            self.assertEqual(client.get(f"/api/review/video?lease={token}&frame=0").status, 200)
            frame = client.get("/api/frame?t=0&res=1/4")
            self.assertEqual((frame.status, frame.headers["content-type"]), (200, "image/jpeg"))
            self.assertEqual(client.get(f"/api/review/audio?lease={token}&t=3.000000").status, 204)
            stream = client.get("/api/stream?t=0&res=1/4")
            self.assertEqual(stream.status, 200)
            (root / "stream.mp4").write_bytes(stream.body)
            kinds = [item["codec_type"] for item in probe(root / "stream.mp4")["streams"]]
            self.assertEqual(kinds, ["video"], "o stream legado saiu com áudio de volume diferente do da full")
            self.assertEqual(measurement_spawns(spawned), [], "sem pré-carga nada mede, e o vídeo não espera a medição")

    def test_a28_when_the_measurement_ends_the_flag_drops_and_the_audio_carries_the_gain_of_the_full(self):
        """A28 (servidor): terminada a medição o estado diz `measuring` falso e o áudio sai com o ganho (sonoridade da full)."""
        from tests.test_loudness import ebur128_metrics

        with self.serve_plan() as (root, harness, client, token, session, origin, spawned):
            path, entry, gain = self.measured_gain(root)
            wait_until(lambda: client.get(f"/api/review/status?lease={token}&frame=0").json["data"]["measuring"] is False,
                       timeout_s=30, message="o estado seguiu dizendo que mede")
            response = client.get(f"/api/review/audio?lease={token}&t=3.000000")
            self.assertEqual(response.status, 200)
            stream = client.get("/api/stream?t=0&res=1/4")
            self.assertEqual(stream.status, 200)
            (root / "stream.mp4").write_bytes(stream.body)
            kinds = sorted(item["codec_type"] for item in probe(root / "stream.mp4")["streams"])
            self.assertEqual(kinds, ["audio", "video"])
            # O áudio do stream leva o mesmo ganho que a medição viu (limiter frio no início e AAC 128k explicam a folga).
            self.assertAlmostEqual(ebur128_metrics(root / "stream.mp4")["integrated_lufs"], gain.integrated_lufs, delta=1.0)

    def test_s4_the_measurement_reports_a_progress_that_only_grows_and_disappears_when_it_ends(self):
        """S4 (2.22.0): enquanto mede, o estado traz `measuring_progress` de 0 a 0,99 que nunca recua; terminada, `None`.

        O andamento vem do `-progress` do FFmpeg só na passada que grava o mix (a primeira), sem mudar o ganho medido.
        """
        with self.serve_plan() as (root, harness, client, token, session, origin, spawned):
            seen: list[float] = []

            def finished() -> bool:
                status = client.get(f"/api/review/status?lease={token}&frame=0").json["data"]
                self.assertIn("measuring_progress", status)
                if status["measuring"] and status["measuring_progress"] is not None:
                    seen.append(status["measuring_progress"])
                return status["measuring"] is False and status["measuring_progress"] is None

            wait_until(finished, timeout_s=60, message="a medição não terminou")
            self.assertEqual(seen, sorted(seen), "o andamento nunca recua")
            self.assertTrue(all(0 <= value <= 0.99 for value in seen), seen)
            with_progress = [list(call) for call in spawned if "-progress" in call]
            self.assertEqual(len(with_progress), 1, "só a passada que grava o mix leva o -progress")
            self.assertEqual(with_progress[0][with_progress[0].index("-progress") + 1], "pipe:2")
            reports = [call for call in spawned if any("ebur128" in item for item in call)]
            self.assertTrue(reports, "a medição rodou passadas com relatório")
            self.assertTrue(all("-progress" not in call for call in reports), "os relatórios medidos ficam limpos")

    def test_a30_a_plan_that_does_not_normalize_has_no_measurement_flag_and_serves_audio_at_once(self):
        """A30 (servidor): sem `normalize_loudness` o estado não diz `measuring`, o áudio sai direto e nada mede."""
        with self.serve_plan(plan=self.big_plan(), preload=False) as (root, harness, client, token, session, origin, spawned):
            status = client.get(f"/api/review/status?lease={token}&frame=0").json["data"]
            self.assertIs(status["measuring"], False)
            self.assertEqual(client.get(f"/api/review/audio?lease={token}&t=3.000000").status, 200)
            self.assertEqual(measurement_spawns(spawned), [])
            self.assertEqual(gain_entries(root), {})


class ReviewGainResumeTests(GainServingCase):
    """Erro B (phase 19, A14 e A15): fechar a página não cancela a medição de sonoridade e a reabertura a retoma das passadas guardadas.

    A estimativa no PCM (`loudness.measure_mix`) acerta o plano de `serve_plan` na primeira passada do AAC; para haver duas
    passadas do AAC (cada uma com 2 FFmpeg) a estimativa real é deslocada 2 LU para cima (`offset_estimate`), e a malha
    precisa de uma correção. Para parar entre as duas sem depender de tempo, a segunda chamada de
    `loudness.measure_encoded_audio` passa por um portão: a medição é a real (chama a original), só a espera ou a falha da
    segunda passada é injetada.
    """

    def offset_estimate(self):
        """Contexto que mede a estimativa de verdade e a devolve 2 LU acima, para a malha do AAC precisar de uma correção."""
        original = loudness.measure_mix

        def shifted(validation, mix, gain_db, runner=None, *, true_peak=True):
            """A estimativa real, 2 LU mais alta: o ganho estimado sai 2 dB abaixo do que o alvo pede."""
            integrated, peak = original(validation, mix, gain_db, runner, true_peak=true_peak)
            return integrated + 2.0, peak

        return patch.object(loudness, "measure_mix", shifted)

    def gated_measurement(self, *, fail):
        """`(substituto, evento da 2ª passada, liberação)`: a 2ª chamada espera a liberação (`fail` falso) ou falha com `OSError`."""
        entered, release, calls = threading.Event(), threading.Event(), []
        original = loudness.measure_encoded_audio

        def gated(validation, layout, mix, gain_db, runner=None):
            """Mede de verdade; a partir da 2ª chamada espera ou falha, para a medição parar com a 1ª passada guardada."""
            calls.append(gain_db)
            if len(calls) >= 2:
                entered.set()
                if fail or not release.wait(60):
                    raise OSError("passada interrompida pelo teste")
            return original(validation, layout, mix, gain_db, runner)

        return gated, entered, release

    def saved_passes(self, root):
        """`(chave, passadas guardadas)` do `.gain` do trabalho: só o parcial é lido (`decode_gain` o recusa)."""
        (entry,) = gain_entries(root).values()
        payload = review_module.gain_cache_load(root, entry["key"])
        self.assertIsNotNone(payload, "o .gain não se prova próprio")
        self.assertIsNone(loudness.decode_gain(payload), "o parcial foi aceito como ganho final")
        return entry["key"], loudness.decode_partial(payload)

    def test_a14_closing_the_page_during_the_measurement_does_not_cancel_it(self):
        """A14: a página fecha com a 1ª passada guardada; a medição segue sem vínculo e o ganho final é publicado.

        Desde a 2.23.0 (UI-04) o áudio ao vivo dessa espera sai com a estimativa (o ganho da 1ª passada do AAC), e o áudio
        persistido só aceita o final.
        """
        gated, entered, release = self.gated_measurement(fail=False)
        try:
            with patch.object(loudness, "measure_encoded_audio", gated), self.offset_estimate(), self.serve_plan() as (
                    root, harness, client, token, session, origin, spawned):
                manager = harness.server.review
                snapshot = manager._leases[token].snapshot
                self.assertTrue(entered.wait(60), "a 2ª passada não começou")
                key, passes = self.saved_passes(root)
                self.assertEqual(len(passes), 1)
                closed = client.request("POST", "/api/review/close", headers=origin, body=json.dumps({"lease": token}).encode())
                self.assertEqual(closed.status, 200)
                with manager._lock:
                    self.assertEqual(manager._leases, {})
                    self.assertIn(key, manager._gain_jobs, "o fechamento cancelou a medição")
                (estimate,) = passes
                self.assertEqual(manager.audio_gain(snapshot), (True, estimate), "o áudio ao vivo sai com a estimativa")
                self.assertEqual(manager.audio_gain(snapshot, provisional=False), (False, None),
                                 "o áudio persistido não pode levar a estimativa")
                release.set()
                path, entry, gain = self.measured_gain(root)
                self.assertEqual(gain.measurements, 2)
                wait_until(lambda: not manager._gain_jobs, timeout_s=60, message="a medição não terminou")
                self.assertEqual(manager.audio_gain(snapshot), (True, gain.gain_db))
        finally:
            release.set()

    def test_ui04_during_the_aac_passes_the_live_audio_carries_the_estimate_and_the_final_replaces_it(self):
        """UI-04 (2.23.0): com a estimativa pronta e o AAC em curso, o estado diz `gain_provisional` com o ganho dela e o áudio
        ao vivo sai (200), sem áudio persistido; terminada a medição, o estado traz o ganho final e `gain_provisional` falso.
        """
        gated, entered, release = self.gated_measurement(fail=False)
        try:
            with patch.object(loudness, "measure_encoded_audio", gated), self.offset_estimate(), self.serve_plan() as (
                    root, harness, client, token, session, origin, spawned):
                manager = harness.server.review
                self.assertTrue(entered.wait(60), "a 2ª passada não começou")
                key, passes = self.saved_passes(root)
                (estimate,) = passes
                status = client.get(f"/api/review/status?lease={token}&frame=0").json["data"]
                self.assertEqual((status["measuring"], status["gain_provisional"], status["audio_gain_db"]),
                                 (True, True, estimate))
                self.assertEqual(client.get(f"/api/review/audio?lease={token}&t=3.000000").status, 200,
                                 "o áudio ao vivo seguiu mudo com a estimativa pronta")
                with manager._lock:
                    self.assertFalse(manager._audio_ready(key), "o áudio persistido foi gravado com a estimativa")
                release.set()
                _, _, gain = self.measured_gain(root)
                wait_until(lambda: not manager._gain_jobs, timeout_s=60, message="a medição não terminou")
                status = client.get(f"/api/review/status?lease={token}&frame=0").json["data"]
                self.assertEqual((status["measuring"], status["gain_provisional"], status["audio_gain_db"]),
                                 (False, False, gain.gain_db))
                self.assertNotEqual(gain.gain_db, estimate, "o cenário deveria corrigir a estimativa no AAC")
                with manager._lock:
                    self.assertNotIn(key, manager._gain_provisional)
        finally:
            release.set()

    def test_a15_the_reopened_review_resumes_from_the_saved_passes_and_measures_only_what_is_missing(self):
        """A15: medição interrompida na 2ª passada; a reabertura mede só ela e chega ao mesmo ganho e ao mesmo total de passadas."""
        with ui_workdir() as base:
            self.install(base, processed_plan(self.big_plan()), names=("big.mp4",))
            with self.offset_estimate(), self.serve_plan(root=base) as (_, harness, client, token, session, origin, spawned):
                _, _, baseline = self.measured_gain(base)
                wait_until(lambda: not harness.server.review._gain_jobs, timeout_s=60, message="a medição não terminou")
                baseline_spawns = len(measurement_spawns(spawned))
        # Mix gravado uma vez, ao menos uma estimativa no PCM e 2 passadas do AAC com 2 FFmpeg cada.
        self.assertEqual(baseline.measurements, 2)
        self.assertGreaterEqual(baseline_spawns, 1 + 1 + 4)

        with ui_workdir() as root:
            self.install(root, processed_plan(self.big_plan()), names=("big.mp4",))
            gated, entered, _ = self.gated_measurement(fail=True)
            with patch.object(loudness, "measure_encoded_audio", gated), self.offset_estimate(),                     self.serve_plan(root=root) as (_, harness, client, token, session, origin, spawned):
                self.assertTrue(entered.wait(60), "a 2ª passada não começou")
                wait_until(lambda: not harness.server.review._gain_jobs, timeout_s=60, message="a medição não parou")
            key, passes = self.saved_passes(root)
            self.assertEqual(len(passes), 1)
            with self.serve_plan(root=root, preload=False) as (_, harness, client, token, session, origin, spawned):
                manager = harness.server.review
                self.assertEqual(manager.audio_gain(manager._leases[token].snapshot), (False, None))
                self.assertEqual(measurement_spawns(spawned), [], "sem pré-carga nada deveria medir")
            with self.offset_estimate(), self.serve_plan(root=root) as (_, harness, client, token, session, origin, spawned):
                path, entry, gain = self.measured_gain(root)
                wait_until(lambda: not harness.server.review._gain_jobs, timeout_s=60, message="a medição não terminou")
                self.assertEqual(entry["key"], key)
                self.assertEqual((gain.gain_db, gain.measurements), (baseline.gain_db, baseline.measurements))
                # A retomada parte da passada guardada: grava o mix de novo e mede só a 2ª passada do AAC, sem estimativa.
                self.assertEqual(len(measurement_spawns(spawned)), 1 + 2, "a passada guardada ou a estimativa foi refeita")
                manager = harness.server.review
                self.assertEqual(manager.audio_gain(manager._leases[token].snapshot), (True, gain.gain_db))


class ReviewPreloadOrderTests(GainServingCase):
    """A29: a pré-carga lança a medição do ganho antes de qualquer janela ou do áudio persistido."""

    def test_a29_the_gain_measurement_is_the_first_task_the_preload_launches(self):
        order = []

        def recording(name, real):
            def wrapper(manager, *arguments, **keywords):
                order.append(name)
                return real(manager, *arguments, **keywords)
            return wrapper

        with patch.object(ReviewManager, "_schedule_gain", recording("gain", ReviewManager._schedule_gain)), \
                patch.object(ReviewManager, "_start_preload_window", recording("window", ReviewManager._start_preload_window)), \
                patch.object(ReviewManager, "_schedule_audio", recording("audio", ReviewManager._schedule_audio)):
            with self.serve_plan() as (root, harness, client, token, session, origin, spawned):
                self.measured_gain(root)
                PersistedAudioTests.ready_audio(self, root, harness, token)
                wait_until(lambda: not episode_status(self, client, token)["preparing"], timeout_s=120, message="não terminou")
        self.assertEqual(order[0], "gain", "a primeira tarefa da pré-carga não foi a medição do ganho")
        self.assertIn("audio", order)
        self.assertLess(order.index("gain"), order.index("audio"))
        if "window" in order:
            self.assertLess(order.index("gain"), order.index("window"))


class CleanupRmdirSettleTests(unittest.TestCase):
    """`_rmdir_settling`: o `rmdir` final da limpeza repete só a falha de pasta não vazia, por meio segundo (2026-11-29)."""

    def test_a_not_empty_folder_that_settles_is_removed_and_a_stranger_file_still_fails(self):
        import errno as errno_module

        not_empty = OSError(errno_module.ENOTEMPTY, "A pasta não está vazia")
        with patch.object(review_module.os, "rmdir", side_effect=[not_empty, not_empty, None]) as rmdir, \
                patch.object(review_module.time, "sleep") as sleep:
            review_module._rmdir_settling(Path("pasta"))
        self.assertEqual(rmdir.call_count, 3, "a exclusão pendente assentou e a pasta saiu")
        self.assertEqual(sleep.call_count, 2)

        with patch.object(review_module.os, "rmdir", side_effect=not_empty) as rmdir, \
                patch.object(review_module.time, "sleep"):
            with self.assertRaises(OSError):
                review_module._rmdir_settling(Path("pasta"))
        self.assertEqual(rmdir.call_count, review_module.RMDIR_SETTLE_ATTEMPTS, "arquivo alheio esgota as tentativas")

        with patch.object(review_module.os, "rmdir", side_effect=PermissionError(errno_module.EACCES, "negado")) as rmdir, \
                patch.object(review_module.time, "sleep") as sleep:
            with self.assertRaises(PermissionError):
                review_module._rmdir_settling(Path("pasta"))
        self.assertEqual((rmdir.call_count, sleep.call_count), (1, 0), "outra falha propaga na hora")
