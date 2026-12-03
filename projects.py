"""Local project browser and GitHub CLI integration."""
import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def folder(root, relative=""):
    target = (root / relative).resolve()
    if not target.is_relative_to(root) or not target.is_dir():
        raise ValueError("Carpeta fuera del directorio de proyectos o inexistente.")
    return target


def browse(root, relative, git):
    target = folder(root, relative)
    children = sorted(target.iterdir(), key=lambda path: path.name.casefold())
    try:
        top = Path(git(target, "rev-parse", "--show-toplevel")).resolve()
    except RuntimeError:
        top = None
    return {
        "root": str(root), "name": target.name, "path": str(target.relative_to(root)),
        "isRepo": top == target,
        "directories": [
            {"name": child.name, "path": str(child.relative_to(root))}
            for child in children
            if not child.name.startswith(".") and not child.is_symlink() and child.is_dir()
        ],
    }


def create(root, data, git):
    parent = folder(root, data.get("parent", ""))
    name = data["name"].strip()
    if not PROJECT_NAME.fullmatch(name):
        raise ValueError("Usa letras, números, puntos, guiones o guion bajo.")
    target = parent / name
    target.mkdir()
    git(target, "init", "-q", "-b", "main")
    (target / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    git(target, "add", "README.md")
    git(target, "-c", "user.name=AI Factory", "-c", "user.email=local@ai-factory.invalid",
        "commit", "-qm", "Inicializa proyecto")
    return {"name": name, "path": str(target)}


def local_project(root, data, git):
    target = folder(root, data.get("path", ""))
    if Path(git(target, "rev-parse", "--show-toplevel")).resolve() != target:
        raise ValueError("Elige la carpeta raíz del repositorio Git.")
    return {"name": target.name, "path": str(target)}


def gh(root, command, *args, check=True):
    if not shutil.which("gh"):
        raise ValueError("Instala GitHub CLI (gh) para conectar GitHub.")
    return command(root, "gh", *args, check=check)


def github_status(root, command):
    if not shutil.which("gh"):
        return {"installed": False, "connected": False}
    result = gh(root, command, "api", "--hostname", "github.com", "user", "--jq", ".login", check=False)
    return {"installed": True, "connected": result.returncode == 0, "login": result.stdout.strip()}


def repositories(root, command):
    response = gh(root, command, "api", "--hostname", "github.com", "--paginate", "--slurp",
                  "user/repos?per_page=100&affiliation=owner,collaborator,organization_member&sort=updated")
    return [
        {"name": item["full_name"], "private": item["private"],
         "push": item.get("permissions", {}).get("push", False)}
        for page in json.loads(response.stdout) for item in page if not item.get("archived")
    ]


def clone(root, data, command):
    name = data["name"]
    if not REPOSITORY.fullmatch(name) or any(part in {".", ".."} for part in name.split("/")):
        raise ValueError("Repositorio de GitHub inválido.")
    target = folder(root, data.get("parent", "")) / name.split("/")[1]
    if target.exists() or target.is_symlink():
        raise ValueError("Ya existe una carpeta con ese nombre en el destino.")
    gh(root, command, "repo", "clone", "https://github.com/" + name, str(target))
    return {"name": target.name, "path": str(target)}


def start_login(root):
    if not shutil.which("gh"):
        raise ValueError("Instala GitHub CLI (gh) para conectar GitHub.")
    # The user authorizes the device in GitHub's own browser screen.
    return subprocess.Popen(
        ["gh", "auth", "login", "--hostname", "github.com", "--web", "--git-protocol", "https"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def push(run, git, command, credentials):
    folder = Path(run["worktree"])
    origin = git(folder, "remote", "get-url", "--push", "origin")
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+)", origin)
    if not match or not run["branch"].startswith("factory/"):
        raise ValueError("El remoto origin debe corresponder a un repositorio de GitHub.")
    token = credentials.get("token", "").strip()
    username = credentials.get("username", "").strip()
    remote = "https://github.com/" + match[1]
    args = ("push", remote, f'{run["commit"]}:refs/heads/{run["branch"]}')
    if token or username:
        if not token or not re.fullmatch(r"[A-Za-z0-9-]+", username):
            raise ValueError("Indica un usuario de GitHub y un token personal.")
        basic = base64.b64encode(f"{username}:{token}".encode()).decode()
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="2",
                   GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0="Authorization: Basic " + basic,
                   GIT_CONFIG_KEY_1="http.followRedirects", GIT_CONFIG_VALUE_1="false")
        result = command(folder, "git", "-c", "core.hooksPath=/dev/null",
                         "-c", "credential.helper=", *args, check=False, env=env)
        if result.returncode:
            raise ValueError("GitHub rechazó el push. Comprueba el token, sus permisos y las reglas de la rama.")
    else:
        if not shutil.which("gh"):
            raise ValueError("Conecta GitHub CLI o indica usuario y token personal.")
        command(folder, "git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
                "-c", "credential.helper=!gh auth git-credential", "-c", "http.followRedirects=false", *args,
                env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    return "https://github.com/" + match[1].removesuffix(".git") + "/tree/" + run["branch"]


def metadata(repo, git):
    target = Path(repo)
    commit = git(target, "rev-parse", "HEAD")
    try:
        branch = git(target, "symbolic-ref", "--short", "HEAD")
    except RuntimeError:
        branch = "HEAD separado"
    try:
        version = git(target, "describe", "--tags", "--always")
    except RuntimeError:
        version = commit[:12]
    try:
        remote = git(target, "remote", "get-url", "origin")
    except RuntimeError:
        remote = ""
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+)", remote)
    return {
        "branch": branch, "commit": commit, "version": version,
        "github": match[1].removesuffix(".git") if match else None,
        "has_origin": bool(remote),
    }


def latest_release(repo, git, command):
    remote = metadata(repo, git)["github"]
    if not remote:
        raise ValueError("El proyecto no tiene un origin de GitHub.")
    result = gh(Path(repo), command, "api", "--hostname", "github.com",
                f"repos/{remote}/releases/latest", check=False)
    if result.returncode:
        if "HTTP 404" in result.stderr:
            return {"tag": None}
        raise ValueError("No se pudo consultar el release. Comprueba el acceso de GitHub CLI.")
    release = json.loads(result.stdout)
    return {"tag": release["tag_name"], "published": release.get("published_at")}


def readme(repo, git):
    root = Path(repo)
    candidates = {"readme.md": 0, "readme.markdown": 1, "readme": 2, "readme.txt": 3, "readme.rst": 4}
    entries = []
    for entry in git(root, "ls-tree", "HEAD").splitlines():
        metadata_line, _, name = entry.partition("\t")
        if metadata_line.startswith(("100644 blob ", "100755 blob ")) and name.lower() in candidates:
            entries.append(name)
    if not entries:
        return None
    name = min(entries, key=lambda item: candidates[item.lower()])
    ref = "HEAD:" + name
    if int(git(root, "cat-file", "-s", ref)) > 256_000:
        return {"name": name, "content": None}
    return {"name": name, "content": git(root, "cat-file", "blob", ref)}
