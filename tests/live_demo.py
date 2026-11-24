"""Opt-in end-to-end demonstration using the authenticated local Codex."""

import json
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def wait_for(check, label, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.5)
    raise AssertionError(f"Tempo esgotado: {label}")


def demo(db):
    catalog = ROOT / "examples/projeto-demo/catalogo.csv"
    original_csv = catalog.read_bytes()

    def cli(*args):
        result = subprocess.run(
            [sys.executable, "-m", "guibots", "--db", str(db), *args],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        if result.returncode:
            raise RuntimeError(result.stderr)
        return json.loads(result.stdout)

    def task_at(task_id, expected):
        task = cli("task", "show", task_id)
        if task["state"] in {"failed", "uncertain"}:
            raise AssertionError(task)
        return task if task["state"] == expected else None

    cli("bot", "put", str(ROOT / "examples/bot-demo.json"))
    try:
        with ThreadPoolExecutor(2) as pool:
            starts = list(pool.map(lambda _: cli("start"), range(2)))
        assert starts[0]["pid"] == starts[1]["pid"] is not None, starts
        assert not cli("rounds"), "O bot foi cadastrado em pausa"
        cli("bot", "unpause", "demo")
        empty = wait_for(lambda: next((r for r in cli("rounds") if r["action"] == "empty"), None),
                         "ronda vazia", 15)
        assert empty["run_id"] is None and cli("runs") == []
        log = Path(starts[0]["log"])
        initial_log = log.read_text()
        assert "Execução" not in initial_log and "App Server" not in initial_log, initial_log
        print(f"Ronda {empty['id']} vazia, sem execução no Codex.", flush=True)

        trigger = (
            "Triagem: leia catalogo.csv. Se houver categoria vazia, delegue uma tarefa separada "
            "para confirmar o ID e o nome da linha, registrar o achado e perguntar ao usuário se "
            "prefere 'ornamental' ou 'árvore'. Na tarefa delegada deixe claro que ela deve usar "
            "needs_input e que não deve editar o arquivo. Se não houver categoria vazia, "
            "conclua a triagem."
        )

        def enqueue(_):
            return cli("task", "enqueue", "demo", "catalogo", trigger,
                       "--key", "demo-catalogo-1", "--triage")["task_id"]

        with ThreadPoolExecutor(4) as pool:
            submitted = set(pool.map(enqueue, range(4)))
        assert len(submitted) == 1, submitted
        triage_id = submitted.pop()
        triage = wait_for(lambda: task_at(triage_id, "completed"), "triagem concluída")
        assert len(triage["delegated"]) == 1 and len(triage["runs"]) == 1, triage
        work_id = triage["delegated"][0]["id"]
        work = wait_for(lambda: task_at(work_id, "needs_input"), "decisão humana disponível")
        assert len(work["runs"]) == 1 and work["cwd"] == triage["cwd"], work
        assert work["thread_id"] and triage["thread_id"] != work["thread_id"], work
        assert work["runs"][0]["turn_id"], work
        assert "102" in work["runs"][0]["summary"], work
        assert any(d["task_id"] == work_id for d in cli("decisions")), work
        print(f"Triagem em {triage['thread_id']} e trabalho em {work['thread_id']}.", flush=True)
        print(f"Decisão registrada: {work['runs'][0]['question']}", flush=True)

        assert cli("stop")["state"] == "stopped"
        stopped_rounds = cli("rounds", "--limit", "1000")
        cli("start")
        wait_for(lambda: len(cli("rounds", "--limit", "1000")) > len(stopped_rounds),
                 "ronda após reinício", 15)
        assert enqueue(None) == triage_id
        assert len(cli("tasks")) == len(cli("runs")) == 2
        print("Quatro gatilhos concorrentes e o reinício deixaram uma execução por tarefa.", flush=True)

        cli("task", "resume", work_id,
            "Escolho ornamental. Registre a categoria escolhida no resultado como proposta. Preserve o CSV.")
        resumed = wait_for(lambda: task_at(work_id, "completed"), "retomada concluída")
        assert resumed["thread_id"] == work["thread_id"] and len(resumed["runs"]) == 2, resumed
        assert resumed["runs"][0]["turn_id"] != resumed["runs"][1]["turn_id"]
        assert "ornamental" in resumed["runs"][-1]["summary"].lower(), resumed
        assert cli("decisions") == []
        assert catalog.read_bytes() == original_csv
        print(f"Resposta processada na mesma thread, novo turno {resumed['runs'][-1]['turn_id']}.")
    finally:
        cli("bot", "pause", "demo")
        cli("stop")


if __name__ == "__main__":
    base = ROOT / ".guibots"
    base.mkdir(mode=0o700, exist_ok=True)
    db_path = Path(tempfile.mkdtemp(prefix="teste-live-", dir=base)) / "demo.sqlite3"
    print(f"Banco do teste: {db_path}", flush=True)
    demo(db_path)
