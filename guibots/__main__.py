"""Command line operator interface."""

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .store import Store, load_profile
from .worker import serve, service_lock


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / ".guibots" / "state.sqlite3"
TIMESTAMPS = {"at", "next_at", "created_at", "queued_at", "updated_at", "sent_at", "ended_at",
              "error_since"}


def render(value):
    if isinstance(value, list):
        return [render(item) for item in value]
    if isinstance(value, dict):
        return {
            key: datetime.fromtimestamp(item).astimezone().isoformat(timespec="seconds")
            if key in TIMESTAMPS and item is not None else render(item)
            for key, item in value.items()
        }
    return value


def emit(value):
    print(json.dumps(render(value), ensure_ascii=False, indent=2))


def service_state(store, db_path):
    with service_lock(db_path) as available:
        if available:
            return {"state": "stopped", "pid": None}
        service = store.one("SELECT pid, stop_requested FROM service")
    if service["pid"] is None:
        return {"state": "starting", "pid": None}
    state = "stopping" if service["stop_requested"] else "running"
    return {"state": state, "pid": service["pid"]}


def start(store, db_path):
    log = db_path.with_name(db_path.name + ".log")
    child = None
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = service_state(store, db_path)
        if state["state"] in ("running", "stopping"):
            return {**state, "log": str(log)}
        if state["state"] == "stopped" and child is None:
            with os.fdopen(os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "ab") as output:
                child = subprocess.Popen(
                    [sys.executable, "-m", "guibots", "--db", str(db_path), "serve"],
                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                    start_new_session=True,
                )
        if child is not None:
            child.poll()
        time.sleep(0.05)
    raise ValueError(f"o serviço não confirmou a inicialização. Consulte {log}")


def stop(store, db_path):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        state = service_state(store, db_path)
        if state["state"] == "stopped":
            return state
        if state["state"] == "running":
            store.db.execute("UPDATE service SET stop_requested = 1 WHERE pid = ?", (state["pid"],))
        time.sleep(0.1)
    return service_state(store, db_path)


def parser():
    cli = argparse.ArgumentParser(description="GuiBots, bots persistentes com Codex.")
    cli.add_argument("--db", type=Path, default=Path(os.environ.get("GUIBOTS_DB", DEFAULT_DB)),
                     help="arquivo SQLite do perfil local")
    sub = cli.add_subparsers(dest="command", required=True)
    sub.add_parser("start", help="iniciar serviço em segundo plano")
    sub.add_parser("stop", help="parar serviço")
    sub.add_parser("serve", help="rodar serviço no terminal")
    sub.add_parser("status", help="ver serviço e totais da fila")
    bots = sub.add_parser("bot", help="gerenciar bots").add_subparsers(dest="action", required=True)
    bots.add_parser("list", help="listar bots")
    put = bots.add_parser("put", help="criar ou atualizar um bot a partir de JSON")
    put.add_argument("profile", type=Path)
    for action, help_text in (
        ("pause", "pausar novos despachos"),
        ("unpause", "reativar um bot"),
        ("wake", "adiantar a próxima ronda de um bot ativo"),
    ):
        bots.add_parser(action, help=help_text).add_argument("bot_id")
    task = sub.add_parser("task", help="gerenciar tarefas").add_subparsers(dest="action", required=True)
    enqueue = task.add_parser("enqueue", help="enfileirar trabalho ou gatilho para triagem")
    enqueue.add_argument("bot_id")
    enqueue.add_argument("project")
    enqueue.add_argument("message")
    enqueue.add_argument("--triage", action="store_true", help="pedir ao bot uma decisão")
    enqueue.add_argument("--key", help="chave de idempotência do gatilho")
    task.add_parser("show", help="ver tarefa, turnos e delegações").add_argument("task_id")
    resume = task.add_parser("resume", help="continuar uma tarefa com novo turno")
    resume.add_argument("task_id")
    resume.add_argument("message")
    for command, help_text in (
        ("rounds", "ver rondas do heartbeat"),
        ("tasks", "ver fila e tarefas"),
        ("runs", "ver execuções registradas"),
        ("decisions", "ver decisões pendentes e envios incertos"),
    ):
        show = sub.add_parser(command, help=help_text)
        show.add_argument("--bot", help="filtrar pelo identificador do bot")
        show.add_argument("--limit", type=int, default=20)
    return cli


def overview(store, args):
    prefix = ""
    condition = "WHERE 1=1"
    order = "created_at DESC"
    tables = args.command
    if tables == "rounds":
        order = "id DESC"
    if tables == "decisions":
        tables = "tasks t JOIN runs r ON t.id = r.task_id"
        condition += """ AND t.state IN ('needs_input', 'uncertain')
                         AND r.id = (SELECT id FROM runs WHERE task_id = t.id
                                     ORDER BY created_at DESC LIMIT 1)"""
        prefix = "t."
        order = "t.updated_at DESC"
        columns = """t.id AS task_id, t.bot_id, t.project, t.state, t.thread_id,
                     t.updated_at, r.id AS run_id, r.turn_id, r.summary, r.question"""
    else:
        columns = "*"
    params = []
    if args.bot:
        condition += f" AND {prefix}bot_id = ?"
        params.append(args.bot)
    if args.limit < 1:
        raise ValueError("--limit precisa ser positivo")
    return store.all(f"SELECT {columns} FROM {tables} {condition} ORDER BY {order} LIMIT ?",
                     (*params, args.limit))


def run_command(store, db_path, args):
    if args.command == "start":
        return start(store, db_path)
    if args.command == "stop":
        return stop(store, db_path)
    if args.command == "serve":
        asyncio.run(serve(store, db_path, os.environ.get("GUIBOTS_CODEX_BIN", "codex")))
        return None
    if args.command == "status":
        return {
            "service": service_state(store, db_path),
            "database": str(db_path),
            "bots": store.all("SELECT paused, COUNT(*) AS count FROM bots GROUP BY paused"),
            "tasks": store.all("SELECT state, COUNT(*) AS count FROM tasks GROUP BY state"),
        }
    if args.command == "bot":
        if args.action == "list":
            return [store.bot(row["id"]) for row in store.all("SELECT id FROM bots ORDER BY id")]
        if args.action == "put":
            profile = load_profile(args.profile)
            store.put_bot(profile)
            return store.bot(profile["id"])
        store.bot_action(args.bot_id, args.action)
        return store.bot(args.bot_id)
    if args.command == "task":
        if args.action == "enqueue":
            return {"task_id": store.enqueue(args.bot_id, args.project, args.message,
                                             "triage" if args.triage else "work", args.key)}
        if args.action == "resume":
            store.followup(args.task_id, args.message)
            return store.task(args.task_id)
        return {
            **store.task(args.task_id),
            "runs": store.all("SELECT * FROM runs WHERE task_id = ? ORDER BY created_at", (args.task_id,)),
            "delegated": store.all("SELECT id, state FROM tasks WHERE parent_id = ? ORDER BY created_at",
                                   (args.task_id,)),
        }
    return overview(store, args)


def main():
    args = parser().parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db_path = args.db.expanduser().resolve()
    try:
        store = Store(db_path)
        try:
            result = run_command(store, db_path, args)
            if result is not None:
                emit(result)
        finally:
            store.close()
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"GuiBots: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
