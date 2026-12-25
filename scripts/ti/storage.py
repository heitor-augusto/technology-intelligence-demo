import json
import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def now():
    return datetime.now(ZoneInfo("America/Sao_Paulo")).isoformat(timespec="seconds")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
    ) as temporary:
        temp_path = Path(temporary.name)
        try:
            temporary.write(text)
            temporary.close()
            os.replace(temp_path, path)
        finally:
            temporary.close()
            temp_path.unlink(missing_ok=True)


def write_json(path, data):
    write_text(path, json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


@contextmanager
def exclusive(path, *, wait=True):
    """Trava local liberada pelo sistema operacional se o processo cair."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            import errno

            def acquire():
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)

            while True:
                try:
                    acquire()
                    break
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    if not wait:
                        raise BlockingIOError(f"Já existe um processo usando {path.name}.") from None
                    time.sleep(0.2)
        else:
            import fcntl

            flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(lock, flags)
        yield


class Store:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS fila (
                    url TEXT PRIMARY KEY, trabalho TEXT NOT NULL,
                    estado TEXT NOT NULL, etapa TEXT NOT NULL, tentativas INTEGER NOT NULL,
                    erro TEXT, criado_em TEXT NOT NULL, atualizado_em TEXT NOT NULL,
                    finalizado_em TEXT
                );
                CREATE TABLE IF NOT EXISTS vetores (
                    chave TEXT PRIMARY KEY, vetor TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publicacoes (
                    url TEXT PRIMARY KEY, id TEXT NOT NULL, novo INTEGER NOT NULL,
                    data TEXT NOT NULL, similaridade REAL
                );
                CREATE TABLE IF NOT EXISTS publicacao_secos (
                    url TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS resumos_concluidos (
                    id INTEGER PRIMARY KEY, chave TEXT NOT NULL, url TEXT NOT NULL,
                    trabalho TEXT NOT NULL, data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS resumos_concluidos_chave ON resumos_concluidos (chave, id);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def start(self, url, work):
        timestamp = now()
        with self.connect() as db:
            db.execute("""
                INSERT INTO fila (url, trabalho, estado, etapa, tentativas, criado_em, atualizado_em)
                VALUES (?, ?, 'PROCESSANDO', 'tipo', 1, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                  estado='PROCESSANDO', tentativas=tentativas+1, erro=NULL,
                  atualizado_em=excluded.atualizado_em, finalizado_em=NULL
            """, (url, str(work), timestamp, timestamp))

    def progress(self, url, stage, status="PROCESSANDO", error=None):
        timestamp = now()
        completed = timestamp if status in {"CONCLUIDO", "SECO"} else None
        with self.connect() as db:
            db.execute("""
                UPDATE fila SET etapa=?, estado=?, erro=?, atualizado_em=?, finalizado_em=?
                WHERE url=?
            """, (stage, status, error, timestamp, completed, url))

    def cached_vectors(self, keys):
        unique = list(dict.fromkeys(keys))
        found = {}
        with self.connect() as db:
            for start in range(0, len(unique), 500):
                placeholders = ",".join("?" for _ in unique[start:start + 500])
                rows = db.execute(
                    f"SELECT chave, vetor FROM vetores WHERE chave IN ({placeholders})",
                    unique[start:start + 500],
                )
                found.update((row["chave"], json.loads(row["vetor"])) for row in rows)
        return found

    def cache_vectors(self, pairs):
        with self.connect() as db:
            db.executemany("INSERT OR IGNORE INTO vetores VALUES (?, ?)", (
                (key, json.dumps(vector, allow_nan=False)) for key, vector in pairs
            ))

    def publication(self, url):
        with self.connect() as db:
            row = db.execute("SELECT * FROM publicacoes WHERE url=?", (url,)).fetchone()
        return dict(row) if row else None

    def reserved_ids(self):
        with self.connect() as db:
            return {row["id"] for row in db.execute("SELECT id FROM publicacoes")}

    def reserve(self, url, decision):
        with self.connect() as db:
            db.execute("INSERT INTO publicacoes VALUES (?, ?, ?, ?, ?)", (
                url, decision["id"], decision["novo"], decision["data"], decision["similaridade"]
            ))

    def pending_dry(self):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO publicacao_secos SELECT url FROM fila WHERE estado='SECO'")
            return [row["url"] for row in db.execute("""
                SELECT f.url FROM fila f JOIN publicacao_secos p ON p.url=f.url ORDER BY f.criado_em, f.rowid
            """)]

    def published_dry(self, url):
        with self.connect() as db:
            db.execute("DELETE FROM publicacao_secos WHERE url=?", (url,))
