"""Durable bot profiles, task queue and execution history."""

import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS bots (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, responsibility TEXT NOT NULL,
    goal TEXT NOT NULL, instructions TEXT NOT NULL, projects TEXT NOT NULL,
    heartbeat INTEGER NOT NULL, paused INTEGER NOT NULL, next_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
    project TEXT NOT NULL, cwd TEXT NOT NULL, kind TEXT NOT NULL,
    message TEXT NOT NULL, pending_input TEXT NOT NULL, state TEXT NOT NULL,
    thread_id TEXT UNIQUE, trigger_key TEXT, parent_id TEXT REFERENCES tasks(id),
    created_at REAL NOT NULL, queued_at REAL NOT NULL, updated_at REAL NOT NULL,
    UNIQUE(bot_id, trigger_key)
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    bot_id TEXT NOT NULL REFERENCES bots(id), cwd TEXT NOT NULL, state TEXT NOT NULL,
    input TEXT NOT NULL, access TEXT NOT NULL, turn_id TEXT UNIQUE,
    created_at REAL NOT NULL, sent_at REAL, ended_at REAL, summary TEXT, question TEXT,
    raw_result TEXT, last_error TEXT, error_since REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_run_by_bot ON runs(bot_id)
    WHERE state IN ('reserved', 'sending', 'running');
CREATE INDEX IF NOT EXISTS task_queue ON tasks(bot_id, state, queued_at);
CREATE INDEX IF NOT EXISTS task_runs ON runs(task_id, created_at);
CREATE TABLE IF NOT EXISTS rounds (
    id INTEGER PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
    at REAL NOT NULL, action TEXT NOT NULL, run_id TEXT REFERENCES runs(id)
);
CREATE TABLE IF NOT EXISTS service (
    id INTEGER PRIMARY KEY CHECK(id = 1), pid INTEGER, stop_requested INTEGER NOT NULL
);
INSERT OR IGNORE INTO service VALUES (1, NULL, 0);
"""


def required_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} precisa ser um texto não vazio")
    return value.strip()


def identifier(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value):
        raise ValueError(f"{label} precisa usar letras minúsculas, números, hífen ou sublinhado")
    return value


def checked_directory(path):
    expected = Path(path)
    actual = expected.resolve(strict=True)
    if actual != expected or not actual.is_dir():
        raise ValueError(f"diretório autorizado mudou ou não é uma pasta: {expected}")
    return str(actual)


def load_profile(path):
    path = Path(path).resolve(strict=True)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("a configuração do bot precisa ser um objeto JSON")
    profile = {"id": identifier(data.get("id"), "id")}
    for key in ("name", "responsibility", "goal", "instructions"):
        profile[key] = required_text(data.get(key), key)
    heartbeat = data.get("heartbeat_seconds")
    if type(heartbeat) is not int or heartbeat < 1:
        raise ValueError("heartbeat_seconds precisa ser um inteiro positivo")
    profile["heartbeat"] = heartbeat
    state = data.get("state", "paused")
    if state not in ("active", "paused"):
        raise ValueError("state precisa ser active ou paused")
    profile["paused"] = int(state == "paused")
    projects = data.get("projects")
    if not isinstance(projects, dict) or not projects:
        raise ValueError("projects precisa ter pelo menos um projeto")
    profile["projects"] = {}
    for name, project in projects.items():
        identifier(name, "nome do projeto")
        if not isinstance(project, dict):
            raise ValueError(f"projeto {name} precisa ser um objeto")
        access = project.get("access", "read-only")
        if access not in ("read-only", "workspace-write"):
            raise ValueError(f"access inválido no projeto {name}")
        cwd = (path.parent / Path(required_text(project.get("path"), "path")).expanduser()).resolve(strict=True)
        profile["projects"][name] = {"cwd": checked_directory(cwd), "access": access}
    return profile


class Store:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Create the file privately even if the operator's umask permits group reads.
        os.close(os.open(path, os.O_CREAT | os.O_RDONLY, 0o600))
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = FULL")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def one(self, sql, args=()):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row is not None else None

    def all(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args)]

    def put_bot(self, profile):
        data = {**profile, "projects": json.dumps(profile["projects"]), "next_at": time.time()}
        self.db.execute("""
            INSERT INTO bots VALUES (:id, :name, :responsibility, :goal, :instructions,
                :projects, :heartbeat, :paused, :next_at)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name, responsibility=excluded.responsibility,
                goal=excluded.goal, instructions=excluded.instructions, projects=excluded.projects,
                heartbeat=excluded.heartbeat, paused=excluded.paused, next_at=excluded.next_at
        """, data)

    def bot(self, bot_id):
        bot = self.one("SELECT * FROM bots WHERE id = ?", (bot_id,))
        if bot is None:
            raise ValueError(f"bot desconhecido: {bot_id}")
        bot["projects"] = json.loads(bot["projects"])
        return bot

    def bot_action(self, bot_id, action):
        with self.transaction():
            bot = self.bot(bot_id)
            paused = {"pause": 1, "unpause": 0, "wake": bot["paused"]}[action]
            self.db.execute("UPDATE bots SET paused = ?, next_at = ? WHERE id = ?",
                            (paused, time.time(), bot_id))

    def task(self, task_id):
        task = self.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if task is None:
            raise ValueError(f"tarefa desconhecida: {task_id}")
        return task

    def enqueue(self, bot_id, project, message, kind="work", trigger_key=None):
        message = required_text(message, "mensagem")
        if trigger_key is not None:
            trigger_key = required_text(trigger_key, "chave de idempotência")
        with self.transaction():
            bot = self.bot(bot_id)
            target = bot["projects"].get(project)
            if target is None:
                raise ValueError(f"projeto {project} não cadastrado no bot {bot_id}")
            if trigger_key:
                existing = self.one("SELECT * FROM tasks WHERE bot_id = ? AND trigger_key = ?",
                                    (bot_id, trigger_key))
                if existing:
                    payload = (existing["project"], existing["cwd"], existing["message"], existing["kind"])
                    if payload != (project, target["cwd"], message, kind):
                        raise ValueError("a chave de idempotência já identifica outra tarefa")
                    return existing["id"]
            return self._insert_task(bot_id, project, target["cwd"], kind, message,
                                     trigger_key=trigger_key)

    def _insert_task(self, bot_id, project, cwd, kind, message, trigger_key=None, parent_id=None):
        now = time.time()
        task_id = str(uuid.uuid4())
        self.db.execute("""
            INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', NULL, ?, ?, ?, ?, ?)
        """, (task_id, bot_id, project, cwd, kind, message, message, trigger_key,
              parent_id, now, now, now))
        return task_id

    def followup(self, task_id, message):
        message = required_text(message, "mensagem")
        with self.transaction():
            task = self.task(task_id)
            if task["state"] in ("queued", "running"):
                raise ValueError("a tarefa já está na fila ou em execução")
            now = time.time()
            self.db.execute("""
                UPDATE tasks SET state = 'queued', pending_input = ?, queued_at = ?, updated_at = ?
                WHERE id = ?
            """, (message, now, now, task_id))

    def due_bots(self, now):
        return self.all("""
            SELECT id FROM bots WHERE next_at <= ? AND (paused = 0 OR EXISTS (
                SELECT 1 FROM runs WHERE bot_id = bots.id AND state IN ('reserved', 'sending', 'running')
            )) ORDER BY next_at, id
        """, (now,))

    def _start_round(self, bot_id, now, action, run_id=None):
        self.db.execute("INSERT INTO rounds(bot_id, at, action, run_id) VALUES (?, ?, ?, ?)",
                        (bot_id, now, action, run_id))

    def round(self, bot_id, now):
        with self.transaction():
            bot = self.bot(bot_id)
            if bot["next_at"] > now:
                return None
            self.db.execute("UPDATE bots SET next_at = ? WHERE id = ?",
                            (now + bot["heartbeat"], bot_id))
            active = self.all("SELECT * FROM runs WHERE state IN ('reserved', 'sending', 'running')")
            for run in active:
                if run["bot_id"] == bot_id:
                    self._start_round(bot_id, now, "check_active", run["id"])
                    return run
            if bot["paused"]:
                return None
            task = self.one("""
                SELECT * FROM tasks WHERE bot_id = ? AND state = 'queued' ORDER BY queued_at, id LIMIT 1
            """, (bot_id,))
            if task is None:
                self._start_round(bot_id, now, "empty")
                return None
            cwd = Path(task["cwd"])
            for run in active:
                other = Path(run["cwd"])
                if cwd.is_relative_to(other) or other.is_relative_to(cwd):
                    self._start_round(bot_id, now, "project_busy", run["id"])
                    return None
            target = bot["projects"].get(task["project"])
            run_id = str(uuid.uuid4())
            access = target["access"] if target and target["cwd"] == task["cwd"] else "unavailable"
            if task["kind"] == "triage" and access != "unavailable":
                access = "read-only"
            self.db.execute("""
                INSERT INTO runs (id, task_id, bot_id, cwd, state, input, access, created_at)
                VALUES (?, ?, ?, ?, 'reserved', ?, ?, ?)
            """, (run_id, task["id"], bot_id, str(cwd), task["pending_input"], access, now))
            self.db.execute("UPDATE tasks SET state = 'running', updated_at = ? WHERE id = ?",
                            (now, task["id"]))
            self._start_round(bot_id, now, "reserved", run_id)
            return self.one("SELECT * FROM runs WHERE id = ?", (run_id,))

    def record_thread(self, task_id, thread_id):
        self.db.execute("UPDATE tasks SET thread_id = ? WHERE id = ?", (thread_id, task_id))

    def sending(self, run_id):
        self.db.execute("UPDATE runs SET state = 'sending', sent_at = ? WHERE id = ?",
                        (time.time(), run_id))

    def running(self, run_id, turn_id):
        self.db.execute("""
            UPDATE runs SET state = 'running', turn_id = ?, last_error = NULL, error_since = NULL
            WHERE id = ?
        """, (turn_id, run_id))

    def observe_error(self, run_id, message):
        self.db.execute("""
            UPDATE runs SET last_error = ?, error_since = COALESCE(error_since, ?) WHERE id = ?
        """, (message, time.time(), run_id))

    def finish(self, run, state, summary, question=None, raw=None, delegate=None):
        with self.transaction():
            now = time.time()
            task = self.task(run["task_id"])
            if delegate:
                self._insert_task(task["bot_id"], task["project"], task["cwd"], "work",
                                  delegate, parent_id=task["id"])
            self.db.execute("""
                UPDATE runs SET state = ?, ended_at = ?, summary = ?, question = ?, raw_result = ?
                WHERE id = ?
            """, (state, now, summary, question, raw, run["id"]))
            self.db.execute("UPDATE tasks SET state = ?, updated_at = ? WHERE id = ?",
                            (state, now, task["id"]))

    def context(self, task):
        rows = self.all("""
            SELECT r.summary FROM runs r JOIN tasks t ON t.id = r.task_id
            WHERE t.bot_id = ? AND t.project = ? AND t.cwd = ? AND t.id != ?
              AND r.state = 'completed' AND r.summary IS NOT NULL
            ORDER BY r.created_at DESC LIMIT 5
        """, (task["bot_id"], task["project"], task["cwd"], task["id"]))
        return [row["summary"][:2000] for row in reversed(rows)]
