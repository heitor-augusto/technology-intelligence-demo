import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from unittest.mock import Mock

import pytest

from ti import ficha, media, resumo, roteador, triagem
from ti.bot import Bot
from ti.services import Ollama, OllamaUnavailable
from ti.storage import read_json, write_json

from test_bot import bot, choose_link, flush, press, send_test_record, update
from test_resumo import METADATA, SPEECH, SUMMARY, URL
from test_ti import GITHUB, local_repo, prevent_external_calls


@pytest.fixture
def video(bot, monkeypatch):
    ollama = Mock(spec=Ollama)
    ollama.ficha.return_value = json.dumps(SUMMARY)
    monkeypatch.setattr(resumo, "ROOT", bot.pipeline.root)
    monkeypatch.setattr(resumo, "Ollama", lambda: ollama)

    def download(url, work, cookies):
        (work / "video.mp4").touch()
        return METADATA.copy(), {"segmentos": SPEECH}

    monkeypatch.setattr(media, "download", Mock(side_effect=download))
    monkeypatch.setattr(media, "transcribe", Mock(return_value=[]))
    monkeypatch.setattr(media, "ocr_frames", Mock(return_value=[]))
    monkeypatch.setattr(media, "save_audio", Mock())
    return ollama


def edits(bot):
    return [payload for method, payload in bot.telegram.calls if method == "editMessageText"]


def test_comando_resumo_edita_mensagem_de_progresso(bot, video):
    bot.cookies = bot.pipeline.root / "cookies.txt"
    bot.handle_update(update(1, f"/resumo@HubNotify {URL}"))
    assert not bot.summary_once()
    assert not bot.work_once()
    assert flush(bot) == ["Resumindo…"]

    assert bot.summary_once()
    assert flush(bot) == ["Resumindo…"]
    [result] = edits(bot)
    assert result["message_id"] == 1
    assert result["text"] == (
        f"{METADATA['title']}\n\nOrigem: Cultivo urbano · Youtube · {URL}\nDuração: 1:23\n\n"
        f"{SUMMARY['assunto']}\n\nPontos principais\n\n"
        + "\n".join(f"• {point}" for point in SUMMARY["pontos_principais"])
    )
    media.download.assert_called_once_with(URL, bot.pipeline.work_dir(URL), bot.cookies)
    assert SPEECH[0]["texto"] in video.ficha.call_args.args[1]


def test_botao_resumo_aguarda_clique_e_nao_grava_no_catalogo(bot, video):
    protected = [
        bot.pipeline.root / name for name in ("tecnologias", "catalogo", "caixa_entrada", "evidencias")
    ] + [bot.inbox, bot.pipeline.evidence_root]

    def snapshot():
        return {path: {entry.relative_to(path): entry.read_bytes()
                       for entry in path.rglob("*") if entry.is_file()} for path in protected}

    before = snapshot()
    bot.handle_update(update(1, URL))
    assert flush(bot) == [URL]
    [buttons] = bot.telegram.markups[0]["inline_keyboard"]
    assert [button["text"] for button in buttons] == ["Resumo", "Catalogar"]
    assert not bot.work_once() and not bot.summary_once()
    media.download.assert_not_called()
    video.ficha.assert_not_called()

    restarted = Bot(bot.pipeline, bot.telegram)
    choose_link(restarted, 2, "Resumo")
    restarted.handle_update(press(3, buttons[1]["callback_data"], message_id=1))
    assert flush(restarted) == [URL, "Resumindo…"]
    with restarted.connect() as db:
        db.execute("UPDATE telegram_resumos SET processando=1")
    restarted.resume()
    assert restarted.summary_once()
    flush(restarted)
    assert edits(restarted)[0]["message_id"] == 2
    assert not restarted.summary_once() and not restarted.work_once()
    video.ficha.assert_called_once()
    assert bot.pipeline.ollama.routes == []
    assert snapshot() == before
    assert not any(path.exists() for path in protected[2:])
    assert (bot.pipeline.work_dir(URL) / "resumo.json").is_file()


def test_botao_catalogar_executa_fluxo_anterior(bot, video):
    bot.handle_update(update(1, GITHUB))
    choose_link(bot, 2)
    assert flush(bot) == [GITHUB, "Recebido (1 na fila)"]
    assert bot.work_once()
    assert "novo TI-" in flush(bot)[-1]
    assert bot.pipeline.ollama.routes
    assert not bot.summary_once()
    video.ficha.assert_not_called()


def test_bot_responde_enquanto_resumo_esta_em_andamento(bot, video):
    started = Event()
    release = Event()
    stop = Event()

    def respond(*args):
        started.set()
        if not release.wait(10):
            raise TimeoutError("Teste não liberou a resposta do Ollama.")
        return json.dumps(SUMMARY)

    video.ficha.side_effect = respond
    bot.handle_update(update(1, f"/resumo {URL}"))
    flush(bot)
    worker = Thread(target=bot.work_summaries, args=(stop,))
    worker.start()
    try:
        assert started.wait(5)
        bot.handle_update(update(2, "/fila"))
        assert flush(bot)[-1] == "Fila vazia."
        assert edits(bot) == []
    finally:
        stop.set()
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    flush(bot)
    assert SUMMARY["assunto"] in edits(bot)[0]["text"]


@pytest.mark.parametrize(("label", "feedback"), [
    ("Resumo", "Resumindo…"),
    ("Catalogar", "Recebido (2 na fila)"),
])
def test_classificacao_pendente_nao_atrasa_escolha_de_outro_link(bot, video, monkeypatch, label, feedback):
    record = send_test_record(bot)
    card = len(bot.telegram.sent)
    first = "https://github.com/obra/segundo-projeto"
    bot.handle_update(update(3, f"{first} {URL}"))
    flush(bot)
    first_offer, second_offer = len(bot.telegram.sent) - 1, len(bot.telegram.sent)
    choose_link(bot, 4, message_id=first_offer)
    flush(bot)
    started = Event()
    release = Event()
    evaluate = triagem.evaluate

    def pause_triage(*args):
        started.set()
        if not release.wait(10):
            raise TimeoutError("Teste não liberou a triagem.")
        return evaluate(*args)

    def next_updates():
        bot.handle_update(press(5, "prioridade:GUARDAR", message_id=card))
        bot.handle_update(press(6, "prioridade:BAIXA_PRIORIDADE", message_id=card))
        choose_link(bot, 7, label, message_id=second_offer)
        bot.handle_update(update(8, "/fila"))
        flush(bot)

    monkeypatch.setattr(triagem, "evaluate", pause_triage)
    with ThreadPoolExecutor(max_workers=2) as threads:
        cataloging = threads.submit(bot.work_once)
        try:
            assert started.wait(5)
            threads.submit(next_updates).result(timeout=2)
            assert feedback in bot.telegram.sent
            assert bot.telegram.sent[-1].startswith(f"PROCESSANDO: {first}")
            answers = [payload for method, payload in bot.telegram.calls if method == "answerCallbackQuery"]
            assert any(answer["callback_query_id"] == "callback-7" for answer in answers)
            assert any(answer["callback_query_id"] == "callback-5" and "fila" in answer.get("text", "")
                       for answer in answers)
            assert read_json(record)["triagem"].get("decidido_por") != "Heitor"
            with bot.connect() as db:
                if label == "Resumo":
                    [job] = db.execute("SELECT url FROM telegram_resumos")
                else:
                    [job] = db.execute("SELECT url FROM telegram_fila WHERE estado='PENDENTE'")
                assert job["url"] == URL
        finally:
            release.set()
        assert cataloging.result(timeout=5)

    restarted = Bot(bot.pipeline, bot.telegram)
    assert restarted.classification_once()
    assert not restarted.classification_once()
    flush(restarted)
    assert read_json(record)["triagem"]["decisao"] == "GUARDAR"
    assert any(edit["message_id"] == card and "Média (você)" in edit["text"] for edit in edits(restarted))


def test_resumo_longo_e_dividido_sem_perder_texto(bot, video):
    long_point = "🌱" * 4600 + "Fim deste ponto."
    video.ficha.return_value = json.dumps({
        **SUMMARY, "pontos_principais": [long_point, *SUMMARY["pontos_principais"][1:]],
    })
    bot.handle_update(update(1, f"/resumo {URL}"))
    flush(bot)
    assert bot.summary_once()
    flush(bot)
    [result] = edits(bot)
    parts = [result["text"], *bot.telegram.sent[1:]]
    assert len(parts) >= 3 and result["message_id"] == 1
    assert all(0 < len(part.encode("utf-16-le")) // 2 <= 4096 for part in parts)
    assert (result["text"] + "".join(parts[1:])).count("🌱") == 4600
    assert "Fim deste ponto." in parts[-1]
    assert parts[-1].endswith(SUMMARY["pontos_principais"][-1])


@pytest.mark.parametrize("stage", ["download", "transcricao"])
def test_resumo_edita_progresso_com_erro_curto(bot, video, stage):
    error = RuntimeError("detalhe interno token-de-teste")
    if stage == "download":
        media.download.side_effect = error
    else:
        media.download.side_effect = None
        media.download.return_value = METADATA.copy(), {"segmentos": []}
        media.transcribe.side_effect = error

    bot.handle_update(update(1, f"/resumo {URL}"))
    assert flush(bot) == ["Resumindo…"]
    assert bot.summary_once()
    flush(bot)
    [result] = edits(bot)
    assert result["message_id"] == 1
    assert result["text"] == "Não consegui resumir o vídeo."
    assert not bot.summary_once()
    video.ficha.assert_not_called()


def test_comando_sem_url_orienta_sem_enfileirar(bot, video):
    bot.handle_update(update(1, "/resumo"))
    assert flush(bot) == ["Use /resumo URL com o link de um vídeo."]
    assert not bot.summary_once()
    media.download.assert_not_called()


def test_fila_respeita_filme_com_classificacao_e_ficha_antigas(bot, monkeypatch):
    def classify(*args):
        pytest.fail("A escolha de FILME dispensa classificação automática.")

    monkeypatch.setattr(roteador, "classify", classify)
    work = bot.pipeline.work_dir(GITHUB)
    write_json(work / "classificacao.json", {"tipo": "TECNOLOGIA", "motivo": "Anterior.", "nomes": []})
    write_json(work / "resultado.json", {"formato": ficha.FORMAT_VERSION, "ficha": {}})
    with bot.connect() as db:
        bot.enqueue(db, [GITHUB], kind="FILME")
        bot.enqueue(db, [GITHUB], kind="MUSICA")

    assert bot.work_once()
    [item] = (bot.inbox / "FILME").glob("*.json")
    expected = {"tipo": "FILME", "motivo": "Escolhido por quem enviou.", "nomes": []}
    assert read_json(item)["classificacao"] == read_json(work / "classificacao.json") == expected


def test_pipeline_sem_escolha_classifica(bot, monkeypatch):
    expected = {"tipo": "OUTRO", "motivo": "Classificação automática.", "nomes": []}
    monkeypatch.setattr(roteador, "classify", lambda *_: expected)
    assert bot.pipeline.process(GITHUB, route=True)["classificacao"] == expected


def test_pipeline_rejeita_tipo_desconhecido(bot):
    with pytest.raises(ValueError):
        bot.pipeline.process(URL, route=True, kind="RESUMO")


def test_resumo_hub_reaproveita_video_em_estados_ativos(bot):
    with bot.connect() as db:
        job = bot.enqueue_hub_summary(db, URL)
        for state in ("PENDENTE", "PROCESSANDO", "CONCLUIDO"):
            db.execute("UPDATE hub_resumos SET estado=? WHERE id=?", (state, job))
            assert bot.enqueue_hub_summary(db, "https://youtu.be/horta") == job
        db.execute("UPDATE hub_resumos SET estado='ERRO' WHERE id=?", (job,))
        assert bot.enqueue_hub_summary(db, URL) != job


def hub_job(bot):
    with bot.connect() as db:
        assert not db.execute("SELECT 1 FROM telegram_respostas").fetchone()
        assert not db.execute("SELECT 1 FROM telegram_acoes").fetchone()
        return db.execute("SELECT * FROM hub_resumos").fetchone()


def test_resumo_hub_conclui_apos_resume(bot, video):
    with bot.connect() as db:
        bot.enqueue_hub_summary(db, URL)
        db.execute("UPDATE hub_resumos SET estado='PROCESSANDO'")
    assert not bot.summary_once()
    bot.resume()
    assert hub_job(bot)["estado"] == "PENDENTE"
    assert bot.summary_once()
    assert hub_job(bot)["estado"] == "CONCLUIDO"
    assert (bot.pipeline.work_dir(URL) / "resumo.json").is_file()


@pytest.mark.parametrize(("error", "message"), [
    (RuntimeError("detalhe interno"), "Não consegui resumir o vídeo."),
    (media.InstagramPhotoError("Não consegui ler as fotos."), "Não consegui ler as fotos."),
])
def test_resumo_hub_registra_falha_segura(bot, video, error, message):
    media.download.side_effect = error
    with bot.connect() as db:
        bot.enqueue_hub_summary(db, URL)
    assert bot.summary_once()
    assert (hub_job(bot)["estado"], hub_job(bot)["erro"]) == ("ERRO", message)


def test_resumo_hub_repete_quando_ollama_indisponivel(bot, video, monkeypatch):
    monkeypatch.setattr("ti.bot.time", lambda: 1000)
    video.ficha.side_effect = OllamaUnavailable("Ollama indisponível.")
    with bot.connect() as db:
        bot.enqueue_hub_summary(db, URL)
    assert bot.summary_once()
    job = hub_job(bot)
    assert (job["estado"], job["retentativas"], job["disponivel_em"], job["erro"]) == ("PENDENTE", 1, 1300, None)
    assert not bot.summary_once()
    monkeypatch.setattr("ti.bot.time", lambda: 1300)
    video.ficha.side_effect = None
    assert bot.summary_once()
    assert hub_job(bot)["estado"] == "CONCLUIDO"


def test_resumo_telegram_tem_prioridade_e_hub_reaproveita_resultado(bot, video):
    with bot.connect() as db:
        job = bot.enqueue_hub_summary(db, URL)
    bot.handle_update(update(1, f"/resumo {URL}"))
    flush(bot)
    assert bot.summary_once()
    with bot.connect() as db:
        assert db.execute("SELECT estado FROM hub_resumos WHERE id=?", (job,)).fetchone()[0] == "PENDENTE"
    flush(bot)
    assert edits(bot)
    assert bot.summary_once()
    with bot.connect() as db:
        assert db.execute("SELECT estado FROM hub_resumos WHERE id=?", (job,)).fetchone()[0] == "CONCLUIDO"
    video.ficha.assert_called_once()
