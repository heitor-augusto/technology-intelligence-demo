import http.client
import logging
import os
import subprocess
from contextlib import closing
from logging.handlers import RotatingFileHandler
from time import monotonic, sleep

from . import catalog
from .storage import exclusive


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CATALOG_PATHS = ("catalogo/", "tecnologias/")
BACKUP_PREFIX = "catalog: atualização "


def event_log(data):
    logger = logging.Logger("ti.bot")
    handler = RotatingFileHandler(
        data / "bot.log", maxBytes=1024 * 1024, backupCount=4, encoding="utf-8", delay=True,
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


def ollama_ready(timeout):
    try:
        with closing(http.client.HTTPConnection("localhost", 11434, timeout=timeout)) as connection:
            connection.request("GET", "/api/version")
            with connection.getresponse() as response:
                return response.status == 200
    except (OSError, http.client.HTTPException):
        return False


def wait_for_ollama(timeout=120):
    def wait(seconds):
        deadline = monotonic() + seconds
        while (remaining := deadline - monotonic()) > 0:
            if ollama_ready(min(remaining, 2)):
                return True
            sleep(min(1, max(0, deadline - monotonic())))
        return False

    if not wait(timeout):
        subprocess.Popen(
            ["ollama", "serve"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
        )
        if not wait(30):
            raise TimeoutError("Ollama indisponível após ollama serve.")


class GitError(RuntimeError):
    pass


def git(root, *arguments, timeout=30):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        return subprocess.run(
            ["git", "-C", str(root), *arguments], stdin=subprocess.DEVNULL, capture_output=True,
            timeout=timeout, check=True, creationflags=NO_WINDOW, env=env,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        code = f"código {error.returncode}" if isinstance(error, subprocess.CalledProcessError) else type(error).__name__
        raise GitError(f"git {arguments[0]} ({code})") from None


def backup_catalog(root, data, day):
    with exclusive(data / "publicacao.lock"):
        if (root / (catalog.SNAPSHOT + ".json")).is_file():
            catalog.write_index(root)
        changed = git(root, "status", "--porcelain", "--untracked-files=all", "--", *CATALOG_PATHS)
        committed = False
        if changed:
            if git(root, "branch", "--show-current") != b"main":
                raise RuntimeError("O catálogo está fora da branch main.")
            git(root, "add", "-A", "--", *CATALOG_PATHS)
            if git(root, "diff", "--cached", "--name-only", "--", *CATALOG_PATHS):
                git(root, "commit", "--only", "-m", BACKUP_PREFIX + day, "--", *CATALOG_PATHS)
                committed = True
        if not committed:
            # Commits de backup ainda locais também precisam de push após uma falha.
            tracked = git(root, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/main")
            revision = "refs/heads/main"
            if tracked:
                revision = "refs/remotes/origin/main.." + revision
            outgoing = git(root, "log", "-1", "--format=%H", "--fixed-strings", "--grep=" + BACKUP_PREFIX,
                           revision, "--", *CATALOG_PATHS)
            if not outgoing:
                return False
    git(root, "push", "origin", "refs/heads/main:refs/heads/main", timeout=90)
    return True
