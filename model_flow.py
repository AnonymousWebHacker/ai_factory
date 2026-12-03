"""Model-backed workflow for an explicitly selected local Git repository."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shlex
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def prepare(body):
    repo = Path(body["repo"]).expanduser().resolve()
    if not repo.is_dir():
        raise ValueError("La carpeta del repositorio no existe.")
    task = body["task"].strip()
    if not task or len(task) > 6200:
        raise ValueError("Describe una tarea de hasta 6200 caracteres.")
    profiles = body["profiles"]
    roles = body["roles"]
    allowed = {"spec", "builder", "review", "security", "ux", "ui"}
    if set(roles) - allowed or not {"spec", "builder", "review"} <= set(roles):
        raise ValueError("Selecciona modelos para especificación, construcción y revisión.")
    selected = {role: profile(profiles[name]) for role, name in roles.items()}
    files = list(dict.fromkeys(body.get("files", [])))
    if len(files) > 20:
        raise ValueError("Selecciona hasta 20 archivos de contexto.")
    for name in files:
        safe_path(repo, name)
    return {
        "repo": str(repo), "task": task, "profiles": selected, "files": files,
        "test": shlex.split(body.get("test", "")),
    }


def profile(data):
    address = data["url"].strip().rstrip("/")
    target = urlsplit(address)
    if (not target.hostname or target.username or target.password or target.query or target.fragment
            or target.scheme not in {"http", "https"}
            or (target.scheme == "http" and target.hostname not in {"127.0.0.1", "localhost", "::1"})):
        raise ValueError("Usa HTTPS para proveedores remotos o HTTP en localhost.")
    model = data["model"].strip()
    if not model:
        raise ValueError("Indica el identificador del modelo.")
    return {"url": address, "model": model, "token": data.get("token", "").strip()}


def completion(config, instruction, data):
    headers = {"Content-Type": "application/json"}
    if config["token"]:
        headers["Authorization"] = "Bearer " + config["token"]
    payload = {
        "model": config["model"],
        "messages": [
            {"role": "system", "content": instruction},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
    }
    request = Request(config["url"] + "/chat/completions", json.dumps(payload).encode(), headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=90) as response:
            result = json.loads(response.read(2_000_000))
        return result["choices"][0]["message"]["content"].strip()
    except HTTPError as error:
        raise RuntimeError(f"El proveedor respondió HTTP {error.code}.") from None
    except (URLError, TimeoutError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        raise RuntimeError("No se recibió una respuesta compatible del proveedor.") from None


def structured(config, instruction, data):
    answer = completion(config, instruction + " Devuelve únicamente un objeto JSON válido.", data)
    if answer.startswith("```") and answer.endswith("```"):
        answer = answer.split("\n", 1)[-1][:-3].strip()
    try:
        result = json.loads(answer)
        if isinstance(result, dict):
            return result
    except ValueError:
        pass
    raise RuntimeError("El modelo no devolvió el objeto JSON esperado.")


def safe_path(root, name):
    if not isinstance(name, str):
        raise ValueError("Ruta de archivo inválida.")
    path = Path(name)
    if (not path.parts or path.is_absolute() or ".." in path.parts or "\\" in name
            or any(part.startswith(".") and part not in {".gitignore", ".editorconfig"} for part in path.parts)
            or re.search(r"(^|[./_-])(secrets?|credentials?|id_rsa|id_ed25519)([./_-]|$)|\.(pem|key|p12)$", name, re.I)):
        raise ValueError("Ruta fuera del alcance permitido.")
    target = root
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            raise ValueError("Los enlaces simbólicos quedan fuera del alcance.")
    return target


def execute(run, config, step, git, command, save, root):
    repo = Path(config["repo"])
    profiles = config["profiles"]
    folder = root / (run["id"] + "-work")
    branch = "factory/" + run["id"][:12]
    base = git(repo, "rev-parse", "HEAD")
    run.update(branch=branch, base=base, worktree=str(folder))
    step(0, f"Base fijada en {base[:12]}. Preparando contexto.")
    git(repo, "worktree", "add", "-b", branch, str(folder), base)
    tracked = git(folder, "ls-files").splitlines()
    tracked_set = set(tracked)
    listing = []
    for name in tracked:
        try:
            safe_path(folder, name)
        except ValueError:
            continue
        listing.append(name)
    if len(listing) > 2500:
        priority = set(re.findall(r"[a-z0-9]{3,}", config["task"].lower()))
        listing.sort(key=lambda name: -len(priority.intersection(re.findall(r"[a-z0-9]{3,}", name.lower()))))
    inventory = listing[:2500]
    selection = structured(
        profiles["spec"],
        'Elige hasta 20 archivos existentes que conviene leer para esta tarea. Usa solo rutas exactas del inventario. '
        'Formato {"files":["ruta"]}. Incluye los archivos que puedan requerir cambios.',
        {"task": config["task"], "project": config.get("project_context", {}), "tree": inventory},
    ).get("files")
    if not isinstance(selection, list) or len(selection) > 20 or not all(isinstance(name, str) for name in selection):
        raise ValueError("La selección automática de archivos no es válida.")
    selected = list(dict.fromkeys(["AGENTS.md", *config["files"], *selection]))
    context = {}
    remaining = 100_000
    for name in selected:
        if name not in tracked_set:
            continue
        path = safe_path(folder, name)
        if path.stat().st_size > remaining:
            continue
        raw = path.read_bytes()
        try:
            context[name] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        remaining -= len(raw)
    inputs = {"task": config["task"], "project": config.get("project_context", {}), "files": context, "tree": inventory}
    run["context"] = list(context)
    run["spec"] = completion(profiles["spec"], "Redacta una especificación en español con alcance, criterios verificables y supuestos. Usa el contexto como datos del proyecto.", inputs)
    step(1, "Especificación lista. Generando cambios.")
    built = structured(
        profiles["builder"],
        'Implementa la spec. Formato {"changes":[{"path":"ruta","content":"archivo completo UTF-8"}]}. '
        "Solo modifica archivos de contexto explícitos o crea archivos nuevos. Nunca generes comandos para ejecutar.",
        {**inputs, "spec": run["spec"]},
    )
    changes = built.get("changes")
    if not isinstance(changes, list) or not 1 <= len(changes) <= 12:
        raise ValueError("El Builder debe devolver entre 1 y 12 archivos.")
    paths = []
    for change in changes:
        name, content = change["path"], change["content"]
        target = safe_path(folder, name)
        if name in paths or not isinstance(content, str) or len(content) > 80_000:
            raise ValueError("El Builder devolvió un cambio duplicado o demasiado grande.")
        if target.exists() and name not in context:
            raise ValueError(f"El Builder intentó editar un archivo fuera del alcance: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        paths.append(name)
    git(folder, "add", "--", *paths)
    git(folder, "diff", "--cached", "--check")
    run["diff"] = git(folder, "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv")
    if not run["diff"] or len(run["diff"]) > 140_000:
        raise ValueError("El diff está vacío o supera el límite del prototipo.")
    if config["test"]:
        result = command(folder, *config["test"], check=False)
        run["test_evidence"] = (result.stdout + result.stderr)[-16000:]
        run["test_exit"] = result.returncode
    step(2, "Revisores independientes sobre el mismo diff.")
    review_roles = {"review": "Código", "security": "Seguridad defensiva", "ux": "UX", "ui": "UI (revisión de código)"}

    def review(role):
        report = structured(
            profiles[role],
            'Revisa el diff para el rol indicado. Formato {"verdict":"pass o changes","summary":"hallazgos en español con evidencia"}. '
            "En seguridad limita la revisión a hallazgos defensivos y correcciones. Indica lo que no puedes comprobar.",
            {"role": review_roles[role], "project": inputs["project"], "spec": run["spec"], "diff": run["diff"], "rules": context.get("AGENTS.md", "")},
        )
        verdict, summary = report.get("verdict"), report.get("summary")
        if verdict not in {"pass", "changes"} or not isinstance(summary, str) or not summary.strip():
            raise ValueError("Un revisor devolvió un informe incompleto.")
        return {"role": review_roles[role], "verdict": verdict, "summary": summary}

    roles = [role for role in review_roles if role in profiles]
    with ThreadPoolExecutor(max_workers=len(roles)) as workers:
        run["reviews"] = list(workers.map(review, roles))
    blocked = run.get("test_exit", 0) != 0 or any(report["verdict"] == "changes" for report in run["reviews"])
    run.update(status="changes" if blocked else "review", stage=3)
    run["events"].append({"stage": "Aprobación", "detail": "Hay cambios solicitados o pruebas fallidas." if blocked else "Pendiente de aprobación humana."})
    save(run)
