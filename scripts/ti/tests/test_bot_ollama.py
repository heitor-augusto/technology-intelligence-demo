import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from unittest.mock import Mock

import pytest
import requests

from ti import media, resumo
from ti.bot import Bot
from ti.pipeline import Pipeline
from ti.services import Ollama

from test_bot import bot, choose_link, flush, update
from test_bot_resumo import edits, video
from test_resumo import SUMMARY, URL
from test_ti import GITHUB, local_repo, prevent_external_calls
from test_ti_5 import JPEG, OCR, update as image_update


@pytest.fixture
def clock(monkeypatch):
    timestamp = datetime(2026, 12, 20, 2, 50, tzinfo=timezone.utc).timestamp()
    clock = Mock(return_value=timestamp)
    monkeypatch.setattr("ti.bot.time", clock)
    return clock


@pytest.fixture
def post(bot, video, monkeypatch):
    bot.pipeline.ollama = Ollama()
    monkeypatch.setattr(resumo, "Ollama", Ollama)
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    return post


def response(body=None, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps({"response": body}).encode()
    return result


def dispatch(bot, job):
    return bot.summary_once if job == "resumo" else bot.work_once


def enqueue(bot, job, url=None):
    if job == "resumo":
        bot.handle_update(update(1, f"/resumo {url or URL}"))
    elif job == "imagem":
        bot.telegram.download_image = Mock(return_value=JPEG)
        bot.handle_update(image_update(1, photo="photo"))
    else:
        bot.handle_update(update(1, url or GITHUB))
        choose_link(bot, 2)
    flush(bot)


def test_filas_esperam_a_mesma_trava_do_ollama(bot, post):
    summary_started = Event()
    catalog_waiting = Event()
    release = Event()
    lock = bot.ollama_lock

    class ObservedLock:
        def __enter__(self):
            if lock.locked():
                catalog_waiting.set()
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    bot.ollama_lock = ObservedLock()

    def respond(*args, **kwargs):
        if kwargs["json"]["prompt"].startswith(resumo.SUMMARY_PROMPT):
            summary_started.set()
            assert release.wait(10)
            return response(json.dumps(SUMMARY))
        return response('{"tipo":"FILME","motivo":"Assunto principal.","nomes":["O Filme"]}')

    post.side_effect = respond
    bot.handle_update(update(1, f"/resumo {URL}"))
    bot.handle_update(update(2, GITHUB))
    choose_link(bot, 3, message_id=2)
    flush(bot)
    with ThreadPoolExecutor(max_workers=2) as workers:
        summary = workers.submit(bot.summary_once)
        try:
            assert summary_started.wait(5)
            catalog = workers.submit(bot.work_once)
            assert catalog_waiting.wait(5)
            assert post.call_count == 1
            assert not catalog.done()
        finally:
            release.set()
        assert summary.result(timeout=10)
        assert catalog.result(timeout=10)
    assert post.call_count == 2
    assert "Classificado como FILME" in flush(bot)[-1]
    assert SUMMARY["assunto"] in edits(bot)[0]["text"]


@pytest.mark.parametrize("job", ["catalogar", "imagem", "resumo"])
def test_http_500_agenda_tres_retentativas_e_encerra(bot, post, clock, job):
    if job == "catalogar":
        # A classificação passa e o HTTP 500 ocorre ao gerar a ficha.
        post.side_effect = [
            response('{"tipo":"TECNOLOGIA","motivo":"Assunto principal.","nomes":["Ferramenta"]}'),
            *(response(status=500) for _ in range(4)),
        ]
    else:
        post.return_value = response(status=500)
    enqueue(bot, job)
    run = dispatch(bot, job)

    for delay, hour in [(300, "23:55"), (900, "00:10"), (1800, "00:40")]:
        assert run()
        assert flush(bot)[-1] == f"Ollama ocupado, tento de novo às {hour}"
        calls = post.call_count
        clock.return_value += delay - 1
        assert not run()
        assert post.call_count == calls
        clock.return_value += 1
    assert run()
    flush(bot)
    if job == "resumo":
        assert [edit["text"] for edit in edits(bot)] == ["Não consegui resumir o vídeo."]
    else:
        assert bot.telegram.sent[-1] == f"Falha em {'ficha' if job == 'catalogar' else 'imagem'}: Ollama retornou HTTP 500."
    assert post.call_count == (5 if job == "catalogar" else 4)
    clock.return_value += 3600
    assert not run()


@pytest.mark.parametrize("job", ["catalogar", "imagem", "resumo"])
def test_reinicio_preserva_horario_e_contagem_quando_ollama_inacessivel(bot, post, clock, job):
    post.side_effect = requests.ConnectionError("conexão recusada")
    enqueue(bot, job)
    assert dispatch(bot, job)()
    restarted = Bot(Pipeline(bot.pipeline.root), bot.telegram)
    restarted.resume()
    run = dispatch(restarted, job)
    assert flush(restarted)[-1] == "Ollama ocupado, tento de novo às 23:55"
    clock.return_value += 299
    assert not run()
    post.assert_called_once()
    clock.return_value += 1
    post.side_effect = requests.Timeout("sem resposta")
    assert run()
    assert flush(restarted)[-1] == "Ollama ocupado, tento de novo às 00:10"
    clock.return_value += 899
    assert not run()
    assert post.call_count == 2

    classification = response('{"tipo":"FILME","motivo":"Assunto principal.","nomes":["O Filme"]}')
    post.side_effect = {
        "catalogar": [classification],
        "imagem": [response(OCR), response("Descrição da imagem"), classification],
        "resumo": [response(json.dumps(SUMMARY))],
    }[job]
    clock.return_value += 1
    assert run()
    flush(restarted)
    if job == "resumo":
        assert SUMMARY["assunto"] in edits(restarted)[0]["text"]
    else:
        assert "Classificado como FILME" in restarted.telegram.sent[-1]
    assert not run()


@pytest.mark.parametrize("failure", ["link", "sem vídeo", "ficha", "HTTP 400", "GitHub 503"])
def test_erro_de_conteudo_ou_http_de_outra_origem_nao_repete(bot, post, clock, failure, monkeypatch):
    job = "catalogar"
    url = None
    expected_calls = 0
    if failure == "link":
        url = "https://github.com/obra"
    elif failure == "sem vídeo":
        job = "resumo"
        media.download.side_effect = RuntimeError("O link precisa produzir um único vídeo.")
    elif failure == "ficha":
        classification = response('{"tipo":"TECNOLOGIA","motivo":"Assunto principal.","nomes":["Ferramenta"]}')
        post.side_effect = [classification, *(response("{}") for _ in range(3))]
        expected_calls = 4
    elif failure == "HTTP 400":
        post.return_value = response(status=400)
        expected_calls = 1
    else:
        monkeypatch.setattr("ti.pipeline.github_metadata", Mock(side_effect=requests.HTTPError(
            response=response(status=503),
        )))
    enqueue(bot, job, url)
    run = dispatch(bot, job)
    assert run()
    if job == "resumo":
        flush(bot)
        assert edits(bot)[0]["text"] == "Não consegui resumir o vídeo."
    else:
        assert flush(bot)[-1].startswith("Falha em ")
    assert all("Ollama ocupado" not in text for text in bot.telegram.sent)
    clock.return_value += 3600
    assert not run()
    assert post.call_count == expected_calls
