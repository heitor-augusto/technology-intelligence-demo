from datetime import datetime

import pytest

from ti import bot_ops, catalog
from ti.bot import Bot, keyboard
from ti.bot_ops import GitError, backup_catalog, git
from ti.nomes import Names
from ti.pipeline import ROOT, Pipeline
from ti.storage import read_json, write_json

from test_bot import FakeTelegram, RoutingOllama, choose_link, flush, update
from test_ti import GITHUB, local_repo, prevent_external_calls


def test_mescla_codex_preserva_fonte_e_evidencia(local_repo):
    names = Names(ROOT / "config")
    assert [names.canonical(name) for name in ("Codex (OpenAI)", "Codex", "OpenAI Codex")] == ["OpenAI Codex"] * 3
    destination = next(row for row in read_json(ROOT / "catalogo/snapshots/v0.3.0/catalogo.json")["registros"]
                       if row["id"] == "TI-0032")
    write_json(local_repo / "catalogo/snapshots/v0.3.0/catalogo.json", {"registros": [destination]})
    source = {"url": GITHUB, "papel": "citada"}
    evidence = {"tipo": "api_github", "caminho": "metadados.json"}
    duplicate = {"id": "TI-0270", "nome_canonico": "Codex (OpenAI)", "fontes": [source], "evidencias": [evidence]}
    write_json(local_repo / "tecnologias/TI-0270.json", duplicate)

    catalog.merge_duplicate(local_repo, "TI-0270", "TI-0032")
    catalog.merge_duplicate(local_repo, "TI-0270", "TI-0032")
    records, active = catalog.read_catalog(local_repo)
    assert records["TI-0032"]["fontes"] == destination["fontes"] + [source]
    assert records["TI-0032"]["evidencias"] == [evidence]
    assert records["TI-0270"]["mesclado_em"] == "TI-0032"
    assert "TI-0032.md" in (local_repo / "tecnologias/TI-0270.md").read_text(encoding="utf-8")
    assert {row["id"] for row in active["technologies"]} == {"TI-0032", "TI-0270"}
    store = Pipeline(local_repo).store
    result = catalog.decide(store, None, records, duplicate, identity=names.identity, cited=True)
    assert result["id"] == "TI-0032"
    result = catalog.decide(store, None, records, duplicate, exclude=["TI-0032"], identity=names.identity, cited=True)
    assert result["novo"] and result["id"] == "TI-0271"


@pytest.mark.parametrize("already_running", [True, False])
def test_ollama_espera_e_so_dispara_serve_se_preciso(monkeypatch, already_running):
    clock = [0]
    launched = []
    monkeypatch.setattr(bot_ops, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bot_ops, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(bot_ops, "ollama_ready", lambda timeout: clock[0] >= (1 if already_running else 3))
    monkeypatch.setattr(bot_ops.subprocess, "Popen", lambda args, **options: launched.append((clock[0], args)))
    bot_ops.wait_for_ollama(timeout=2)
    assert launched == ([] if already_running else [(2, ["ollama", "serve"])])


def test_backup_restringe_commit_e_repete_push_sem_novo_commit(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    git(repo, "config", "user.name", "Teste TI")
    git(repo, "config", "user.email", "ti@example.test")
    for name in ("catalogo/base.json", "tecnologias/TI-0032.json", "README.md"):
        write_json(repo / name, {"base": True})
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    tracking = "refs/remotes/origin/main"
    git(repo, "update-ref", tracking, "HEAD")
    pushes = []

    def git_with_local_push(root, *args, **kwargs):
        if args[0] != "push":
            return git(root, *args, **kwargs)
        pushes.append(args)
        if len(pushes) == 1:
            raise GitError("git push (código 1)")
        return git(root, "update-ref", tracking, "refs/heads/main")

    monkeypatch.setattr(bot_ops, "git", git_with_local_push)

    write_json(repo / "README.md", {"base": False})
    git(repo, "add", "README.md")
    assert not backup_catalog(repo, tmp_path / "data", "2026-12-19")

    write_json(repo / "catalogo/base.json", {"backup": True})
    write_json(repo / "tecnologias/TI-0270.json", {"mesclado_em": "TI-0032"})
    write_json(repo / "privado.json", {"fora": True})
    with pytest.raises(GitError, match="git push"):
        backup_catalog(repo, tmp_path / "data", "2026-12-19")
    head = git(repo, "rev-parse", "HEAD")
    assert git(repo, "log", "-1", "--format=%s").decode() == "catalog: atualização 2026-12-19"
    assert git(repo, "diff-tree", "--no-commit-id", "-r", "--name-only", "HEAD").splitlines() == [
        b"catalogo/base.json", b"tecnologias/TI-0270.json",
    ]
    assert git(repo, "diff", "--cached", "--name-only") == b"README.md"
    assert git(repo, "ls-files", "privado.json") == b""

    assert backup_catalog(repo, tmp_path / "data", "2026-12-20")
    assert git(repo, "rev-parse", tracking) == head
    assert git(repo, "rev-parse", "HEAD") == head
    assert not backup_catalog(repo, tmp_path / "data", "2026-12-21")
    assert pushes == [("push", "origin", "refs/heads/main:refs/heads/main")] * 2


def test_backup_horario_recupera_dia_perdido_e_aguarda_dia_seguinte(local_repo, monkeypatch):
    bot = Bot(Pipeline(local_repo, RoutingOllama()), FakeTelegram())
    attempts = []

    def backup(root, data, day):
        attempts.append(day)
        if len(attempts) == 1:
            raise GitError("git push (código 1)")
        return True

    monkeypatch.setattr("ti.bot.backup_catalog", backup)
    for current in ("2026-12-19T23:29:00", "2026-12-20T08:00:00", "2026-12-20T23:30:00",
                    "2026-12-21T08:00:00", "2026-12-21T08:30:00"):
        bot.backup_if_due(datetime.fromisoformat(current))
    assert attempts == ["2026-12-20", "2026-12-21"]


def test_status_e_log_protegido(local_repo, monkeypatch):
    bot = Bot(Pipeline(local_repo, RoutingOllama()), FakeTelegram())
    bot.version = "7061f91"
    bot.started_at = 0
    monkeypatch.setattr("ti.bot.monotonic", lambda: 3661)
    bot.handle_update(update(1, GITHUB))
    choose_link(bot, 2)
    bot.record_error("teste", ValueError("segredo token-de-teste"))
    bot.handle_update(update(3, "/status"))
    assert flush(bot)[-1].splitlines()[:3] == ["Versão: 7061f91", "Tempo ligado: 1:01:01", "Itens na fila: 1"]
    assert "teste (ValueError)" in bot.telegram.sent[-1]
    assert keyboard("GUARDAR")["inline_keyboard"][0][1]["text"] == "⭐ Média"
    log = (bot.pipeline.data / "bot.log").read_text(encoding="utf-8")
    assert "recebido mensagem" in log and "erro teste (ValueError)" in log
    assert all(value not in log for value in (GITHUB, "/status", "segredo", "token-de-teste"))


def test_aviso_de_volta_diz_desde_quando_ficou_fora(local_repo, monkeypatch):
    bot = Bot(Pipeline(local_repo, RoutingOllama()), FakeTelegram())
    clock = [datetime(2026, 12, 22, 2, 0).timestamp()]
    monkeypatch.setattr("ti.bot.time", lambda: clock[0])
    bot.heartbeat(startup=True)
    clock[0] += 300
    bot.heartbeat(startup=True)
    assert flush(bot) == []
    clock[0] += 3600
    bot.heartbeat(startup=True)
    assert flush(bot) == ["Bot voltou às 03:05 (estava fora desde 02:05)"]
    clock[0] += 86400
    bot.heartbeat(startup=True)
    assert flush(bot)[-1] == "Bot voltou às 03:05 (estava fora desde 03:05 de 22/12)"


def test_envio_do_hub_que_deu_certo_nao_avisa(local_repo, monkeypatch):
    bot = Bot(Pipeline(local_repo, RoutingOllama()), FakeTelegram())
    with bot.connect() as db:
        db.execute("CREATE TABLE hub_envios (pedido TEXT, fila INTEGER)")
    resultados = iter([
        {"item": "a", "classificacao": {"tipo": "FILME", "nomes": ["Filme A"]}},
        RuntimeError("quebrou"),
        {"item": "b", "classificacao": {"tipo": "FILME", "nomes": ["Filme B"]}},
    ])

    def process(*args, **kwargs):
        resultado = next(resultados)
        if isinstance(resultado, Exception):
            raise resultado
        return resultado

    monkeypatch.setattr(bot.pipeline, "process", process)
    for numero, do_hub in enumerate((True, True, False), 1):
        with bot.connect() as db:
            fila = db.execute("INSERT INTO telegram_fila (chave, url) VALUES (?, ?)",
                              (f"chave{numero}", f"https://www.instagram.com/reel/teste{numero}/")).lastrowid
            if do_hub:
                db.execute("INSERT INTO hub_envios VALUES (?, ?)", (str(numero), fila))
        assert bot.work_once()
    enviados = flush(bot)
    assert len(enviados) == 2 and "Falha" in enviados[0] and "Filme B" in enviados[1]
    bot.handle_update(update(1, "/ultimos"))
    assert "Filme A" in flush(bot)[-1]
    bot.handle_update(update(2, "/ultimos"))
    assert flush(bot)[-1] == "Nenhum envio novo do Hub."
