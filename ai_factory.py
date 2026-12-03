"""AI Factory · prueba local del flujo de Invoice."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid
from threading import Thread
from collections import deque

import model_flow
import projects
from urllib.parse import parse_qs, urlsplit

STAGES = ("Spec Writer", "Builder", "Revisión", "Aprobación")
BASE = Path(__file__).resolve().parent
PAGE = BASE / "index.html"
ROOT = BASE / ".factory-demo"
RULE = "El webhook recibe invoice_id y total_cents. Los importes se expresan en centavos enteros."
SPEC = "Añadir currency=USD al evento de una factura demo. Conservar invoice_id y total_cents."
ORIGINAL = 'def payload(invoice_id, total_cents):\n    return {"invoice_id": invoice_id, "total_cents": total_cents}\n'
UPDATED = ORIGINAL.replace('"total_cents": total_cents}', '"total_cents": total_cents, "currency": "USD"}')
TEST = '''import unittest
from invoice import payload

class InvoiceContract(unittest.TestCase):
    def test_demo_invoice(self):
        self.assertEqual(
            payload("DEMO-001", 1250),
            {"invoice_id": "DEMO-001", "total_cents": 1250, "currency": "USD"},
        )
'''


def database():
    connection = sqlite3.connect(ROOT / "runs.sqlite3")
    connection.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS project_context (repo TEXT PRIMARY KEY, data TEXT NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, repo TEXT NOT NULL, data TEXT NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return connection


def get_settings():
    with closing(database()) as db:
        row = db.execute("SELECT value FROM settings WHERE key = 'auto_push'").fetchone()
    return {"auto_push": bool(row and row[0] == "true")}


def project_data(repo):
    with closing(database()) as db:
        row = db.execute("SELECT data FROM project_context WHERE repo = ?", (repo,)).fetchone()
        tasks = db.execute("SELECT data FROM tasks WHERE repo = ? ORDER BY rowid DESC", (repo,))
        return {"context": json.loads(row[0]) if row else {}, "tasks": [json.loads(task[0]) for task in tasks]}


def limited_text(body, key, limit, required=False):
    value = body.get(key, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f"Revisa el campo {key}. Máximo {limit} caracteres.")
    return value.strip()



def save(run):
    with closing(database()) as db, db:
        db.execute("INSERT INTO runs VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data = excluded.data", (run["id"], json.dumps(run)))


def load(run_id=None, *, repo=None):
    with closing(database()) as db:
        if run_id is None:
            if repo is None:
                rows = db.execute("SELECT data FROM runs ORDER BY rowid DESC")
            else:
                rows = db.execute("SELECT data FROM runs WHERE COALESCE(json_extract(data, '$.repo'), '') = ? ORDER BY rowid DESC", (repo,))
            return [json.loads(row[0]) for row in rows]
        row = db.execute("SELECT data FROM runs WHERE id = ?", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None


def command(folder, *args, check=True, env=None):
    result = subprocess.run(args, cwd=folder, capture_output=True, text=True, timeout=30, env=env)
    if check and result.returncode:
        raise RuntimeError(result.stderr or result.stdout)
    return result


def git(folder, *args):
    return command(folder, "git", "-c", "core.hooksPath=/dev/null", *args).stdout.strip()


def pipeline(run, config=None):
    def step(index, detail):
        run.update(stage=index, status="running")
        run["events"].append({"stage": STAGES[index], "detail": detail})
        save(run)

    try:
        if config is not None:
            return model_flow.execute(run, config, step, git, command, save, ROOT)
        step(0, RULE)
        project = ROOT / run["id"]
        project.mkdir()
        git(project, "init", "-q", "-b", "main")
        git(project, "config", "user.name", "AI Factory Demo")
        git(project, "config", "user.email", "demo@example.invalid")
        (project / "AGENTS.md").write_text(RULE + "\n")
        (project / "invoice.py").write_text(ORIGINAL)
        git(project, "add", "AGENTS.md", "invoice.py")
        git(project, "commit", "-qm", "Contrato inicial de Invoice")
        run["spec"] = SPEC
        step(1, "Especificación lista. Preparando la rama de prueba.")
        worktree = ROOT / (run["id"] + "-work")
        branch = "factory/" + run["id"][:8]
        git(project, "worktree", "add", "-b", branch, str(worktree))
        (worktree / "test_invoice.py").write_text(TEST)
        red = command(worktree, sys.executable, "-B", "-m", "unittest", "-v", check=False)
        run["red"] = red.stderr
        if red.returncode != 1 or "AssertionError" not in red.stderr:
            raise RuntimeError("La prueba inicial no falló por el contrato esperado.")
        (worktree / "invoice.py").write_text(UPDATED)
        green = command(worktree, sys.executable, "-B", "-m", "unittest", "-v")
        run["green"] = green.stderr
        git(worktree, "add", "invoice.py", "test_invoice.py")
        run["diff"] = git(worktree, "diff", "--cached", "--no-color")
        step(2, "Verificando el alcance del diff y el contrato.")
        git(worktree, "diff", "--cached", "--check")
        files = git(worktree, "diff", "--cached", "--name-only").splitlines()
        if files != ["invoice.py", "test_invoice.py"]:
            raise RuntimeError("El cambio incluye archivos fuera del alcance.")
        run.update(branch=branch, status="review", stage=3)
        run["events"].extend([
            {"stage": "Revisión", "detail": "Contrato aprobado. Dos archivos dentro del alcance."},
            {"stage": "Aprobación", "detail": "Pendiente de tu decisión."},
        ])
    except Exception as error:
        run.update(status="failed", error=str(error))
    save(run)


ACTIVE_STATES = {"queued", "running", "review"}


class ProjectQueue:
    def __init__(self, worker, lock):
        self.worker = worker
        self.lock = lock
        self.pending = {}

    def submit(self, run, config):
        if config is None:
            self.worker.submit(pipeline, run, config)
            return
        repo = config["repo"]
        if repo in self.pending:
            self.pending[repo].append((run, config))
            return
        self.pending[repo] = deque()
        self.worker.submit(self.execute, repo, run, config)

    def execute(self, repo, run, config):
        try:
            while True:
                pipeline(run, config)
                with self.lock:
                    if not self.pending[repo]:
                        self.pending.pop(repo)
                        return
                    run, config = self.pending[repo].popleft()
        except BaseException:
            with self.lock:
                for pending, _ in self.pending.pop(repo, ()):
                    pending.update(status="failed", error="Se interrumpió la cola del proyecto.")
                    save(pending)
            raise


class Handler(BaseHTTPRequestHandler):
    def respond(self, value, code=200):
        data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
        kind = "text/html" if isinstance(value, bytes) else "application/json"
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("Host") != self.server.expected_host:
            return self.respond({"error": "Usa la dirección local del servidor."}, 403)
        url = urlsplit(self.path)
        root = self.server.project_root
        try:
            if url.path == "/settings":
                return self.respond(get_settings())
            if url.path == "/project-data":
                relative = parse_qs(url.query).get("repo", [""])[0]
                repo = projects.local_project(root, {"path": relative}, git)["path"]
                return self.respond({**project_data(repo), "git": projects.metadata(repo, git),
                                     "readme": projects.readme(repo, git)})
            if url.path == "/project-release":
                relative = parse_qs(url.query).get("repo", [""])[0]
                repo = projects.local_project(root, {"path": relative}, git)["path"]
                return self.respond(projects.latest_release(repo, git, command))
            if url.path == "/runs":
                scope = parse_qs(url.query, keep_blank_values=True).get("repo", [None])[0]
                if scope:
                    scope = projects.local_project(root, {"path": scope}, git)["path"]
                return self.respond(load(repo=scope))
            if url.path == "/folders":
                relative = parse_qs(url.query).get("path", [""])[0]
                return self.respond(projects.browse(root, relative, git))
            if url.path == "/github/status":
                return self.respond(projects.github_status(root, command))
            if url.path == "/github/repositories":
                return self.respond(projects.repositories(root, command))
            if url.path == "/github/login":
                return self.respond(self.server.github_login.copy())
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            return self.respond({"error": str(error)}, 400)
        if self.path == "/":
            return self.respond(PAGE.read_bytes())
        self.respond({"error": "Ruta inexistente"}, 404)

    def do_POST(self):
        # Browser requests from another origin cannot launch the local demo.
        if self.headers.get("Host") != self.server.expected_host or self.headers.get("Origin") != "http://" + self.server.expected_host:
            return self.respond({"error": "Usa la dirección local del servidor."}, 403)
        if self.path == "/settings":
            try:
                value = self.body().get("auto_push")
                if type(value) is not bool:
                    raise ValueError("El ajuste de push automático debe ser verdadero o falso.")
                with closing(database()) as db, db:
                    db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", ("auto_push", json.dumps(value)))
                return self.respond({"auto_push": value})
            except (ValueError, TypeError) as error:
                return self.respond({"error": str(error)}, 400)
        if self.path == "/github/login":
            with self.server.decision_lock:
                state = self.server.github_login
                if state.get("pending"):
                    return self.respond(state.copy())
                try:
                    process = projects.start_login(self.server.project_root)
                except (ValueError, OSError) as error:
                    return self.respond({"error": str(error)}, 400)
                state.update(pending=True, code=None, error=None)
                Thread(target=self.collect_login, args=(process,), daemon=True).start()
                return self.respond(state.copy(), 202)
        if self.path == "/tasks/state":
            try:
                body = self.body()
                repo = projects.local_project(self.server.project_root, {"path": body["repo"]}, git)["path"]
                if type(body.get("closed")) is not bool:
                    raise ValueError("Estado de issue inválido.")
                with self.server.decision_lock, closing(database()) as db, db:
                    row = db.execute("SELECT data FROM tasks WHERE id = ? AND repo = ?", (body["id"], repo)).fetchone()
                    if not row:
                        return self.respond({"error": "Issue inexistente en este proyecto."}, 404)
                    task = json.loads(row[0])
                    if body["closed"] and any(run.get("task_id") == task["id"] and run["status"] in ACTIVE_STATES for run in load(repo=repo)):
                        return self.respond({"error": "Finaliza la ejecución activa antes de cerrar el issue."}, 409)
                    task["closed"] = body["closed"]
                    db.execute("UPDATE tasks SET data = ? WHERE id = ?", (json.dumps(task), task["id"]))
                return self.respond(task)
            except (KeyError, TypeError, ValueError, OSError, RuntimeError) as error:
                return self.respond({"error": str(error)}, 400)
        if self.path in {"/project-data", "/tasks"}:
            try:
                body = self.body()
                repo = projects.local_project(self.server.project_root, {"path": body["repo"]}, git)["path"]
                with closing(database()) as db, db:
                    if self.path == "/project-data":
                        data = {"description": limited_text(body, "description", 2000),
                                "test": limited_text(body, "test", 2000)}
                        if "brief" in body:
                            data["brief"] = limited_text(body, "brief", 8000)
                        else:
                            for key in ("stack", "database", "goal"):
                                data[key] = limited_text(body, key, 2000)
                        db.execute("INSERT OR REPLACE INTO project_context VALUES (?, ?)", (repo, json.dumps(data)))
                    else:
                        data = {"id": uuid.uuid4().hex, "title": limited_text(body, "title", 120, True),
                                "instructions": limited_text(body, "instructions", 6000, True), "closed": False}
                        db.execute("INSERT INTO tasks VALUES (?, ?, ?)", (data["id"], repo, json.dumps(data)))
                return self.respond(data, 201 if self.path == "/tasks" else 200)
            except (KeyError, TypeError, OSError, RuntimeError, ValueError) as error:
                return self.respond({"error": str(error)}, 400)
        if self.path in {"/projects/new", "/projects/open", "/github/clone"}:
            try:
                body = self.body()
                root = self.server.project_root
                if self.path == "/projects/new":
                    return self.respond(projects.create(root, body, git), 201)
                if self.path == "/projects/open":
                    return self.respond(projects.local_project(root, body, git))
                return self.respond(projects.clone(root, body, command), 201)
            except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                return self.respond({"error": str(error)}, 400)
        if self.path in {"/runs", "/models/test"}:
            try:
                body = self.body()
                if self.path == "/models/test":
                    result = model_flow.completion(model_flow.profile(body), "Responde únicamente OK.", {})
                    return self.respond({"connected": bool(result)})
                task_id = body.get("task_id")
                context = {}
                task = None
                if task_id:
                    repo = projects.local_project(self.server.project_root, {"path": body["repo"]}, git)["path"]
                    project = project_data(repo)
                    task = next((item for item in project["tasks"] if item["id"] == task_id), None)
                    if not task:
                        raise ValueError("La tarea no pertenece al proyecto.")
                    context = project["context"]
                    body.update(task=task["title"] + "\n\n" + task["instructions"], test=context.get("test", ""))
                config = model_flow.prepare(body) if body else None
                if config:
                    config["project_context"] = {key: context[key] for key in ("description", "brief", "stack", "database", "goal") if context.get(key)}
            except (KeyError, TypeError, ValueError, AttributeError, OSError, RuntimeError) as error:
                return self.respond({"error": str(error) or "Configuración inválida."}, 400)
            run = {"id": uuid.uuid4().hex, "status": "queued", "stage": -1, "events": []}
            if config:
                run.update(task=config["task"], repo=config["repo"], task_id=task_id,
                           models={role: item["model"] for role, item in config["profiles"].items()})
            with self.server.decision_lock:
                if task_id:
                    current = next((item for item in project_data(config["repo"])["tasks"] if item["id"] == task_id), None)
                    if not current or current.get("closed"):
                        return self.respond({"error": "Reabre el issue antes de ejecutarlo."}, 409)
                    if any(item.get("task_id") == task_id and item["status"] in ACTIVE_STATES for item in load(repo=config["repo"])):
                        return self.respond({"error": "Este issue ya tiene una ejecución activa."}, 409)
                save(run)
                response = {**run, "events": []}
                self.server.queue.submit(run, config)
            return self.respond(response, 201)
        parts = self.path.split("/")
        if len(parts) != 4 or parts[1] != "runs" or parts[3] not in {"approve", "reject", "push"}:
            return self.respond({"error": "Ruta inexistente"}, 404)
        with self.server.decision_lock:
            run = load(parts[2])
            if parts[3] == "push":
                if not run or run["status"] != "approved" or not run.get("repo"):
                    return self.respond({"error": "Aprueba el cambio antes de subirlo."}, 409)
                if not run.get("published"):
                    try:
                        run["published"] = projects.push(run, git, command, self.body())
                    except (TypeError, AttributeError, ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                        return self.respond({"error": str(error)}, 400)
                    run.pop("push_error", None)
                    run["events"].append({"stage": "GitHub", "detail": "Rama publicada."})
                    save(run)
                return self.respond(run)
            if not run or run["status"] != "review":
                return self.respond({"error": "La ejecución ya no está pendiente."}, 409)
            if parts[3] == "approve":
                try:
                    worktree = Path(run["worktree"]) if run.get("worktree") else ROOT / (run["id"] + "-work")
                    if git(worktree, "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv") != run["diff"]:
                        return self.respond({"error": "El diff cambió después de la revisión."}, 409)
                    git(worktree, "commit", "-qm", "Cambio aprobado en AI Factory" if run.get("task") else "Añade moneda al webhook demo")
                    run["commit"] = git(worktree, "rev-parse", "HEAD")
                except RuntimeError as error:
                    return self.respond({"error": str(error)}, 409)
                run["status"] = "approved"
            else:
                run["status"] = "rejected"
            run["events"].append({"stage": "Aprobación", "detail": "Commit local creado." if run["status"] == "approved" else "Cambio rechazado."})
            save(run)
            if run["status"] == "approved" and run.get("repo") and get_settings()["auto_push"]:
                self.auto_push(run)
            self.respond(run)

    def auto_push(self, run):
        try:
            repo = projects.metadata(run["repo"], git)
            if not repo["github"]:
                run["events"].append({"stage": "GitHub", "detail": "Push automático omitido. El proyecto no tiene remoto de GitHub."})
            else:
                run["published"] = projects.push(run, git, command, {})
                run["events"].append({"stage": "GitHub", "detail": "Rama publicada automáticamente."})
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            run["push_error"] = str(error)
            run["events"].append({"stage": "GitHub", "detail": "Falló el push automático. El commit local sigue aprobado."})
        save(run)

    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 <= size <= 128_000:
            raise ValueError("Solicitud demasiado grande.")
        body = json.loads(self.rfile.read(size)) if size else {}
        if not isinstance(body, dict):
            raise ValueError("Se esperaba un objeto JSON.")
        return body

    def collect_login(self, process):
        import re

        state = self.server.github_login
        try:
            with process.stdout:
                for line in process.stdout:
                    code = re.search(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b", line)
                    if code:
                        state["code"] = code[0]
            if process.wait():
                state["error"] = "GitHub CLI no pudo completar la autorización."
        finally:
            state.update(pending=False, code=None)


if __name__ == "__main__":
    from threading import Lock

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--projects-root", type=Path, default=Path.home())
    args = parser.parse_args()
    project_root = args.projects_root.expanduser().resolve(strict=True)
    ROOT.mkdir(exist_ok=True)
    for previous in load():
        if previous["status"] in {"queued", "running"}:
            previous.update(status="failed", error="El servidor se detuvo durante la ejecución.")
            save(previous)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server, ThreadPoolExecutor(max_workers=2) as worker:
        server.expected_host = f"127.0.0.1:{server.server_port}"
        server.worker = worker
        server.project_root = project_root
        server.github_login = {"pending": False, "code": None, "error": None}
        server.decision_lock = Lock()
        server.queue = ProjectQueue(worker, server.decision_lock)
        print("http://" + server.expected_host, flush=True)
        server.serve_forever()
