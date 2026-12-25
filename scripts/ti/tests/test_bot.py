import json

import pytest
import requests

from ti import roteador, services
from ti.bot import CLOSED_POST, Bot, links, record_text
from ti.pipeline import Pipeline
from ti.storage import read_json
from ti.telegram import Telegram, TelegramError

from test_ti import ASSESSMENT, GITHUB, StubOllama, local_repo, prevent_external_calls


class FakeTelegram:
    chat_id = 1234

    def __init__(self):
        self.sent = []
        self.markups = []
        self.calls = []

    def redact(self, text):
        return text.replace("token-de-teste", "[credencial removida]")

    def send(self, text, markup=None):
        self.sent.append(text)
        self.markups.append(markup)
        return len(self.sent)

    def call(self, method, payload, timeout):
        self.calls.append((method, payload))


class RoutingOllama(StubOllama):
    def __init__(self, kind="TECNOLOGIA"):
        super().__init__()
        self.kind = kind
        self.routes = []

    def ficha(self, model, prompt):
        if prompt.startswith("Classifique o assunto"):
            self.routes.append(model)
            return json.dumps({"tipo": self.kind, "motivo": "Assunto principal.", "nomes": ["O Filme"]})
        return super().ficha(model, prompt)


def update(update_id, text, chat=1234, reply=None):
    return {"update_id": update_id, "message": {
        "chat": {"id": chat}, "text": text, "reply_to_message": {"message_id": reply},
    }}


def flush(bot):
    while bot.deliver_once():
        pass
    return bot.telegram.sent


@pytest.fixture
def bot(local_repo):
    return Bot(Pipeline(local_repo, RoutingOllama()), FakeTelegram())


def test_chat_estranho_ignorado_offset_persiste_e_replay_nao_enfileira(bot):
    bot.handle_update(update(41, GITHUB, chat=-888))
    restarted = Bot(bot.pipeline, bot.telegram)
    assert restarted.offset() == 42
    restarted.handle_update(update(41, GITHUB))
    assert not restarted.work_once()
    assert flush(restarted) == []


def test_offset_usa_long_poll_e_envio_texto_puro(monkeypatch):
    client = Telegram("token-de-teste", 42)
    calls = []

    def call(method, payload, timeout):
        calls.append((method, payload, timeout))
        return {"message_id": 7} if method == "sendMessage" else []

    monkeypatch.setattr(client, "call", call)
    assert client.updates(19) == []
    assert client.send("*texto*") == 7
    assert calls == [
        ("getUpdates", {"offset": 19, "timeout": 50, "allowed_updates": ["message", "callback_query"]}, 60),
        ("sendMessage", {"chat_id": 42, "text": "*texto*", "link_preview_options": {"is_disabled": True}}, 15),
    ]


def test_links_de_texto_e_legendas_respeitam_offsets_utf16():
    assert list(links({
        "caption": "🎬 https://example.test/filme ou aqui",
        "caption_entities": [
            {"type": "url", "offset": 3, "length": 26},
            {"type": "text_link", "offset": 33, "length": 4, "url": GITHUB},
        ],
    })) == ["https://example.test/filme", GITHUB]


def test_texto_solto_oferece_urls_completas_e_ignora_precos(bot):
    bot.handle_update(update(1, "Domínio R$ 70/ano, 99/mês e dono/repo. Veja github.com/obra/superpowers."))
    assert flush(bot) == [GITHUB]


def test_fila_fifo_retomada_e_duplicata_depois_da_publicacao(bot, monkeypatch):
    called = []
    second_link = "https://github.com/obra/segundo-projeto"
    original_process = bot.pipeline.process

    def process(url, *args, **kwargs):
        called.append(url)
        return original_process(url, *args, **kwargs)

    monkeypatch.setattr(bot.pipeline, "process", process)
    bot.handle_update(update(10, f"({GITHUB}). {second_link}"))
    assert flush(bot) == [GITHUB, second_link]
    choose_link(bot, 11, message_id=1)
    choose_link(bot, 12, message_id=2)
    assert flush(bot)[-2:] == ["Recebido (1 na fila)", "Recebido (2 na fila)"]
    with bot.connect() as db:
        db.execute("UPDATE telegram_fila SET estado='PROCESSANDO' WHERE id=1")
    restarted = Bot(bot.pipeline, bot.telegram)
    restarted.handle_update(update(13, "/fila"))
    assert flush(restarted)[-1] == f"PROCESSANDO: {GITHUB}\nPENDENTE: {second_link}"
    restarted.resume()
    assert restarted.work_once()
    assert called == [GITHUB]
    result = flush(restarted)[-1]
    assert "novo TI-" in result
    restarted.handle_update(update(14, f"{GITHUB}/?utm_source=teste"))
    existing = flush(restarted)[-1]
    assert "⚠️ Já catalogado: tecnologia " + result.splitlines()[-1].removeprefix("novo ") in existing
    assert restarted.telegram.markups[-1] is None
    assert called == [GITHUB]
    assert restarted.work_once()
    assert called == [GITHUB, second_link]


def test_erro_de_etapa_e_tentar(bot, monkeypatch):
    def fail_once(*args):
        raise RuntimeError("indisponível")

    with monkeypatch.context() as patched:
        patched.setattr("ti.pipeline.github_metadata", fail_once)
        bot.handle_update(update(1, GITHUB))
        choose_link(bot, 2)
        assert bot.work_once()
    assert flush(bot)[-1] == "Falha em metadados: indisponível"
    assert not bot.work_once()
    bot.handle_update(update(3, "/tentar"))
    assert bot.work_once()
    result = flush(bot)
    assert result[-2] == "1 link(s) recolocado(s) na fila."
    assert result[-1].splitlines()[-1].startswith("novo TI-")
    assert bot.pipeline.ollama.routes == [roteador.MODEL]
    context = read_json(bot.pipeline.root / "config/contexto.json")
    assert context["forma_de_trabalho"] in bot.pipeline.ollama.assessment_prompts[0]


def test_repositorio_inexistente_conclui_sem_retentativa(bot, monkeypatch):
    url = "https://github.com/obra/inexistente"
    api_url = "https://api.github.com/repos/obra/inexistente"
    response = requests.Response()
    response.status_code = 404
    response.url = api_url

    def request(session, method, endpoint, **kwargs):
        assert (method, endpoint) == ("GET", api_url)
        return response

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr("ti.pipeline.github_metadata", services.github_metadata)
    bot.handle_update(update(1, url))
    choose_link(bot, 2)
    assert bot.work_once()
    answer = f"Repositório não encontrado no GitHub: {url}"
    assert flush(bot)[-1] == answer
    with bot.connect() as db:
        job = db.execute("SELECT estado, resposta, retentativas FROM telegram_fila").fetchone()
        pipeline_job = db.execute("SELECT estado, erro FROM fila WHERE url=?", (url,)).fetchone()
    assert tuple(job) == ("CONCLUIDO", answer, 0)
    assert tuple(pipeline_job) == ("CONCLUIDO", None)
    bot.handle_update(update(3, "/tentar"))
    assert flush(bot)[-1] == "0 link(s) recolocado(s) na fila."
    assert not bot.work_once()


def test_classificacao_cria_caixa_sem_ficha_e_correcao_move_arquivo(bot):
    bot.pipeline.ollama.kind = "FILME"
    bot.handle_update(update(1, GITHUB))
    choose_link(bot, 2)
    assert bot.work_once()
    assert flush(bot)[-1] == "Classificado como FILME: O Filme"
    [path] = bot.inbox.glob("FILME/*.json")
    expected_classification = {"tipo": "FILME", "motivo": "Assunto principal.", "nomes": ["O Filme"]}
    item = read_json(path)
    assert item["texto_extraido"]["readme"] == "# README"
    assert item["classificacao"] == expected_classification
    assert bot.pipeline.ollama.routes == [roteador.MODEL]
    assert bot.pipeline.ollama.models == []
    assert list((bot.pipeline.root / "tecnologias").iterdir()) == []
    assert read_json(bot.pipeline.root / "catalogo/tecnologias.json")["technologies"] == []
    restarted = Bot(bot.pipeline, bot.telegram)
    restarted.handle_update(update(3, "/tipo musica", reply=3))
    assert flush(restarted)[-1] == "Classificação na fila."
    assert restarted.classification_once()
    assert flush(restarted)[-1] == "Classificado como MUSICA: O Filme"
    assert not path.exists()
    moved = read_json(bot.inbox / "MUSICA" / path.name)
    assert moved["texto_extraido"] == item["texto_extraido"]
    assert moved["classificacao_original"] == expected_classification
    restarted.handle_update(update(4, GITHUB))
    aviso = flush(restarted)[-1]
    assert aviso.startswith(GITHUB) and "⚠️ Já recebido: Música, na caixa de entrada" in aviso
    assert restarted.telegram.markups[-1] is None
    restarted.handle_update(press(5, "link:catalogar", message_id=1))
    flush(restarted)
    assert restarted.telegram.calls[-1][1]["text"] == "Já recebido."
    assert not restarted.work_once()
    restarted.handle_update(update(6, "/ultimo"))
    assert flush(restarted)[-1] == "Classificado como MUSICA: O Filme"


def test_roteador_repete_no_mesmo_modelo_se_lista_de_nomes_estiver_ausente():
    model = StubOllama([
        '{"tipo":"FILME","motivo":"Resenha."}',
        '{"tipo":"FILME","motivo":"Resenha.","nomes":["Central do Brasil"]}',
    ])
    evidence = {"metadados": "", "readme": "", "transcricao": "Central do Brasil", "ocr": ""}
    assert roteador.classify(model, evidence)["nomes"] == ["Central do Brasil"]
    assert model.models == [roteador.MODEL, roteador.MODEL]


def test_texto_exato_da_ficha():
    record = {
        "id": "TI-0042", "nome_canonico": "Ferramenta demonstrada",
        "descricao": "Organiza material de referência.", "finalidade": "Agrupa as fontes por projeto.",
        "triagem": {"criterios": ASSESSMENT["criterios"], "decisao": "EXPLORAR", "motivo": "Ajuda no catálogo."},
    }
    assert record_text(record, False) == (
        "Ferramenta demonstrada\nOrganiza material de referência.\nAgrupa as fontes por projeto.\n"
        "Prioridade: Alta — Ajuda no catálogo.\nE=2 V=2 C=3 N=1 R=0\ncomplementou TI-0042"
    )


def test_resposta_retida_ate_envio_e_limitada_a_4000(bot, monkeypatch):
    def offline(text):
        raise TelegramError("sendMessage")

    with bot.connect() as db:
        bot.reply(db, "token-de-teste " + "a" * 4000)
    with monkeypatch.context() as patched:
        patched.setattr(bot.telegram, "send", offline)
        with pytest.raises(TelegramError):
            bot.deliver_once()
    [text] = flush(Bot(bot.pipeline, bot.telegram))
    assert len(text) == 4000
    assert text.startswith("[credencial removida]")
    assert text.endswith("…")


def test_erro_http_nao_expoe_token(monkeypatch):
    from http.client import HTTPSConnection

    def fail(connection, method, path, *args):
        raise OSError(f"Falha em {path}")

    monkeypatch.setattr(HTTPSConnection, "request", fail)
    client = Telegram("token-de-teste", 1234)
    with pytest.raises(TelegramError, match="falha de rede") as caught:
        client.send("texto")
    assert "token-de-teste" not in str(caught.value)
    assert caught.value.__suppress_context__


@pytest.mark.parametrize("ipv4_available", [True, False])
def test_telegram_prefere_ipv4_e_mantem_ipv6_e_tls(monkeypatch, ipv4_available):
    import socket
    from http.client import HTTPSConnection
    from ssl import SSLContext
    from unittest.mock import MagicMock

    ipv4 = ("192.0.2.1", 443)
    ipv6 = ("2001:db8::1", 443, 0, 0)
    addresses = [
        (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ipv6),
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ipv4),
    ]
    connected = []

    def connect(peer):
        connected.append(peer)
        if peer == ipv4 and not ipv4_available:
            raise TimeoutError("IPv4 unavailable")

    def wrap(context, sock, *, server_hostname):
        assert server_hostname == "api.telegram.org"
        return sock

    sock = MagicMock()
    sock.connect.side_effect = connect
    response = MagicMock(status=200)
    response.__enter__.return_value = response
    response.read.return_value = b'{"ok": true, "result": {"message_id": 7}}'
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: addresses)
    monkeypatch.setattr(socket, "socket", lambda *args: sock)
    monkeypatch.setattr(SSLContext, "wrap_socket", wrap)
    monkeypatch.setattr(HTTPSConnection, "request", lambda connection, *args: connection.connect())
    monkeypatch.setattr(HTTPSConnection, "getresponse", lambda connection: response)

    assert Telegram("token-de-teste", 42).send("teste") == 7
    assert connected == ([ipv4] if ipv4_available else [ipv4, ipv6])


def press(update_id, data, chat=1234, message_id=3):
    return {"update_id": update_id, "callback_query": {
        "id": f"callback-{update_id}", "message": {"message_id": message_id, "chat": {"id": chat}}, "data": data,
    }}


def choose_link(bot, update_id, label="Catalogar", message_id=None):
    flush(bot)
    message_id = message_id if message_id is not None else len(bot.telegram.sent)
    [buttons] = bot.telegram.markups[message_id - 1]["inline_keyboard"]
    data = next(button["callback_data"] for button in buttons if button["text"] == label)
    bot.handle_update(press(update_id, data, message_id=message_id))


def send_test_record(bot):
    bot.handle_update(update(1, GITHUB))
    choose_link(bot, 2)
    assert bot.work_once()
    flush(bot)
    [path] = (bot.pipeline.root / "tecnologias").glob("*.json")
    return path


def test_botoes_prioridade_e_callback_idempotente(bot):
    path = send_test_record(bot)
    assert "Prioridade: Alta (recomendado) —" in bot.telegram.sent[-1]
    rows = bot.telegram.markups[-1]["inline_keyboard"]
    assert [button["text"] for button in rows[0]] == ["⭐ Alta", "Média", "Baixa"]
    assert rows[1][0]["text"] == "Não é tecnologia"
    bot.telegram.calls.clear()
    bot.handle_update(press(3, "prioridade:GUARDAR", chat=-10))
    flush(bot)
    assert not bot.telegram.calls
    assert "decidido_por" not in read_json(path)["triagem"]
    bot.handle_update(press(4, "prioridade:GUARDAR"))
    bot.handle_update(press(5, "prioridade:BAIXA_PRIORIDADE"))
    flush(bot)
    assert bot.telegram.calls[0][1]["text"] == "Classificação na fila."
    assert bot.telegram.calls[1][1]["text"] == "Classificação já na fila."
    assert "decidido_por" not in read_json(path)["triagem"]
    assert bot.classification_once()
    assert not bot.classification_once()
    flush(bot)
    triage = read_json(path)["triagem"]
    assert (triage["decidido_por"], triage["decisao"]) == ("Heitor", "GUARDAR")
    assert [method for method, _ in bot.telegram.calls] == [
        "answerCallbackQuery", "answerCallbackQuery", "editMessageReplyMarkup", "editMessageText",
    ]
    assert bot.telegram.calls[2][1]["reply_markup"] == {"inline_keyboard": []}
    assert "Prioridade: Média (você)" in bot.telegram.calls[3][1]["text"]


def test_receita_vai_para_a_caixa_e_guarda_a_decisao_do_roteador(bot):
    bot.pipeline.ollama.kind = "RECEITA"
    bot.handle_update(update(1, GITHUB))
    choose_link(bot, 2)
    assert bot.work_once()
    [path] = bot.inbox.glob("RECEITA/*.json")
    decision = "SELECT tipo_roteador, motivo_roteador FROM telegram_fila"
    with bot.connect() as db:
        assert tuple(db.execute(decision).fetchone()) == ("RECEITA", "Assunto principal.")
    roteador.correct(bot.inbox, path.stem, "FILME")
    with bot.connect() as db:
        assert db.execute(decision).fetchone()[0] == "RECEITA"


def test_nao_e_tecnologia_encaminha_texto_para_caixa(bot):
    send_test_record(bot)
    bot.handle_update(press(3, "tipos"))
    flush(bot)
    menu = bot.telegram.calls[-1][1]["reply_markup"]["inline_keyboard"]
    assert [[button["text"] for button in row] for row in menu] == [
        ["Filme", "Música", "Adestramento"], ["Receita", "Outro"]]
    bot.handle_update(press(4, "tipo:FILME"))
    assert bot.classification_once()
    flush(bot)
    [path] = bot.inbox.glob("FILME/*.json")
    assert read_json(path)["texto_extraido"]["readme"] == "# README"
    assert bot.telegram.calls[-1][1]["text"].startswith("Classificado como FILME:")
    bot.handle_update(update(5, GITHUB))
    assert "⚠️ Já recebido: Filme, na caixa de entrada" in flush(bot)[-1]
    assert bot.telegram.markups[-1] is None


@pytest.fixture
def closed_reel(bot, monkeypatch):
    url = "https://www.instagram.com/reel/AbCdEfGhIjK/"

    def refuse(*args):
        raise RuntimeError("ERROR: [Instagram] AbCdEfGhIjK: Instagram sent an empty media response. Check if ...")

    monkeypatch.setattr(bot.pipeline, "acquire", refuse)
    with bot.connect() as db:
        bot.enqueue(db, [url])
    assert bot.work_once()
    warning = next(n for n, text in enumerate(flush(bot), 1) if text.startswith(CLOSED_POST))
    return url, warning


def test_reel_fechado_avisa_em_vez_de_mostrar_erro_tecnico(bot, closed_reel):
    warning = bot.telegram.sent[closed_reel[1]-1]
    assert "responda a esta mensagem" in warning and "metadados" not in warning and "empty media" not in warning
    with bot.connect() as db:
        assert tuple(db.execute("SELECT estado, resposta FROM telegram_fila").fetchone()) == ("ERRO", CLOSED_POST)


def test_nome_respondido_ao_aviso_vira_filme_na_caixa_de_entrada(bot, closed_reel):
    url, warning = closed_reel
    bot.handle_update(update(50, "Em Guerra com o Vovô", reply=warning))
    assert flush(bot)[-1].startswith("Anotado: Em Guerra com o Vovô.")
    path, = (bot.pipeline.data / "caixa_entrada/FILME").glob("*.json")
    item = read_json(path)
    assert item["url"] == url and item["classificacao"]["nomes"] == ["Em Guerra com o Vovô"]
    with bot.connect() as db:
        assert tuple(db.execute("SELECT estado, item FROM telegram_fila").fetchone()) == ("CONCLUIDO", item["id"])
    bot.handle_update(update(51, "Outro nome", reply=warning))
    assert flush(bot)[-1] == "Esse link já foi resolvido."
    assert len(list(path.parent.glob("*.json"))) == 1


def test_texto_solto_ou_resposta_a_outra_mensagem_nao_cadastra_filme(bot, closed_reel):
    before = len(bot.telegram.sent)
    bot.handle_update(update(60, "Em Guerra com o Vovô"))
    bot.handle_update(update(61, "Em Guerra com o Vovô", reply=999))
    assert len(flush(bot)) == before
    assert not (bot.pipeline.data / "caixa_entrada/FILME").exists()


@pytest.mark.parametrize("caption, title", [
    ("Link na bio\n\n🎬 Nome da série: American Horror Story\nGênero: Terror | Drama", "American Horror Story"),
    ("‧ Nome: Em Guerra com o Vovô \n‧ Gênero: Infantil/Comédia", "Em Guerra com o Vovô"),
    ("🎬 **Nome do filme/série:** *Na Avtomate* (2024)", "Na Avtomate"),
    ("Filme: Ruídos", "Ruídos"),
    ("Nome: Whisper\nLicença: MIT", None),
    ("Nome: Billie Jean\nGênero: Pop", None),
    ("Que filme bom!", None),
    (None, None),
])
def test_titulo_de_filme_escrito_na_legenda(caption, title):
    assert roteador.labeled_title(caption) == title


@pytest.mark.parametrize("kind, expected, names", [
    ("OUTRO", "FILME", ["American Horror Story"]),
    ("FILME", "FILME", ["American Horror Story"]),
    ("TECNOLOGIA", "TECNOLOGIA", ["O Filme"]),
])
def test_legenda_com_nome_da_serie_corrige_o_roteador(kind, expected, names):
    evidence = {"metadados": "", "readme": "", "transcricao": "Trabalho no necrotério.", "ocr": ""}
    result = roteador.classify(RoutingOllama(kind), evidence, "Nome da série: American Horror Story")
    assert (result["tipo"], result["nomes"]) == (expected, names)
