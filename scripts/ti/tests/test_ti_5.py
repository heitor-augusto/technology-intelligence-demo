import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ti import catalog, imagens
from ti.services import Ollama
from ti.telegram import Telegram

from test_bot import bot, flush
from test_ti import GITHUB, local_repo, prevent_external_calls


PNG = b"\x89PNG\r\n\x1a\nprint"
JPEG = b"\xff\xd8\xffprint"
WEBP = b"RIFF\x00\x00\x00\x00WEBPprint"
OCR = "Ferramenta demonstrada organiza materiais de referência com etiquetas coloridas para pesquisar e revisar anotações de projetos."
DESCRIPTION = "A tela exibe a ferramenta demonstrada. Há uma lista de anotações do projeto."


def update(number, *, photo=None, document=None, group=None, caption="", chat=1234):
    message = {"chat": {"id": chat}, "message_id": number, "caption": caption}
    if photo:
        message["photo"] = [{"file_id": photo, "width": 800, "height": 600},
                            {"file_id": "miniatura", "width": 80, "height": 60}]
    if document:
        message["document"] = document
    if group:
        message["media_group_id"] = group
    return {"update_id": number, "message": message}


@pytest.fixture
def images(bot, monkeypatch):
    files = {"photo": JPEG, "document": PNG, "webp": WEBP, "duplicate": JPEG}
    bot.telegram.download_image = MagicMock(side_effect=files.__getitem__)
    bot.pipeline.ollama.ocr = MagicMock(return_value=OCR)
    bot.pipeline.ollama.describe_image = MagicMock(return_value=DESCRIPTION)
    clock = MagicMock(return_value=100)
    monkeypatch.setattr("ti.bot.time", clock)
    return bot, clock


def jobs(bot):
    with bot.connect() as db:
        return db.execute("SELECT * FROM telegram_fila ORDER BY id").fetchall()


def result(bot):
    records, _ = catalog.read_catalog(bot.pipeline.root)
    return next(record for record in records.values() if record["nome_canonico"] == "Ferramenta demonstrada")


@pytest.mark.parametrize(("fields", "file_id", "data"), [
    ({"photo": "photo"}, "photo", JPEG),
    ({"document": {"file_id": "document", "file_name": "print.PNG", "mime_type": "image/png"}}, "document", PNG),
    ({"document": {"file_id": "webp", "file_name": "print.webp", "mime_type": "application/octet-stream"}}, "webp", WEBP),
])
def test_imagem_sem_link_publica_ficha_e_evidencia(images, monkeypatch, fields, file_id, data):
    bot, _ = images
    search = MagicMock(return_value=[])
    monkeypatch.setattr("ti.pipeline.github_search", search)
    bot.handle_update(update(1, **fields, caption="Legenda do Telegram"))
    assert flush(bot) == ["Recebido (imagem, 1 na fila)"]
    assert bot.work_once()
    bot.telegram.download_image.assert_called_once_with(file_id)
    assert "novo TI-" in flush(bot)[-1]
    assert bot.telegram.markups[-1]["inline_keyboard"][0][0]["callback_data"].startswith("prioridade:")
    assert search.call_args.args == ("Ferramenta demonstrada",)
    record = result(bot)
    assert record["fontes"] == [{"tipo": "imagem", "url": None, "referencia": "Imagem do Telegram",
                                 "sha256": [hashlib.sha256(data).hexdigest()]}]
    evidence = record["evidencias"][0]
    assert Path(evidence["caminho"]).read_bytes() == data
    assert Path(evidence["caminho"]).is_relative_to(bot.pipeline.evidence_root)
    transcript = json.loads((Path(evidence["caminho"]).parent / "transcricao.json").read_text(encoding="utf-8"))
    assert [item["texto"] for item in transcript["segmentos"]] == [OCR, DESCRIPTION, "Legenda do Telegram"]


def test_album_em_atualizacoes_separadas_e_um_item(images):
    bot, clock = images
    bot.handle_update(update(1, photo="photo", group="album"))
    assert not bot.work_once()
    clock.return_value = 101
    bot.handle_update(update(2, document={"file_id": "document", "mime_type": "image/png"}, group="album"))
    clock.return_value = 102
    assert not bot.work_once()
    assert flush(bot) == ["Recebido (imagem, 1 na fila)"]
    clock.return_value = 104
    assert bot.work_once()
    assert not bot.work_once()
    assert len(jobs(bot)) == 1
    assert bot.pipeline.ollama.ocr.call_count == bot.pipeline.ollama.describe_image.call_count == 2
    assert [Path(path).read_bytes() for path in result(bot)["evidencias"][0]["imagens"]] == [JPEG, PNG]


def test_imagem_repetida_com_outro_file_id_apos_reinicio(images):
    bot, _ = images
    bot.handle_update(update(1, photo="photo"))
    assert bot.work_once()
    restarted = type(bot)(bot.pipeline, bot.telegram)
    restarted.handle_update(update(2, photo="duplicate"))
    assert restarted.work_once()
    assert flush(restarted)[-1] == "Imagem já recebida."
    assert bot.pipeline.ollama.ocr.call_count == 1
    assert len(result(bot)["evidencias"]) == 1


def test_links_enfileirados_com_evidencia_e_sem_ficha_propria(images):
    bot, _ = images
    bot.pipeline.ollama.ocr.return_value = "github.com/obra/superpowers\nVeja https://github.com/outro-dono/projeto."
    bot.handle_update(update(1, photo="photo", caption=GITHUB + "?utm_source=reel"))
    assert bot.work_once()
    assert [job["url"] for job in jobs(bot)[1:]] == [GITHUB, "https://github.com/outro-dono/projeto"]
    assert bot.pipeline.ollama.routes == []
    assert bot.work_once()
    assert any(source["url"] == GITHUB for source in result(bot)["fontes"])
    evidence = next(item for item in result(bot)["evidencias"] if item["tipo"] == "imagem")
    assert Path(evidence["caminho"]).read_bytes() == JPEG
    assert bot.telegram.markups == []
    assert "novo TI-" in flush(bot)[-1]
    assert bot.telegram.markups[-1]


def test_preco_no_ocr_e_na_legenda_nao_gera_link(images):
    bot, _ = images
    bot.pipeline.ollama.ocr.return_value = "Namecheap = domínio R$ 70/ano"
    bot.handle_update(update(1, photo="photo", caption="Preço R$ 70/ano; veja também 99/mês e dono/repo."))
    assert bot.work_once()
    [job] = jobs(bot)
    assert job["estado"] == "CONCLUIDO"
    assert not bot.work_once()


def test_repositorios_sem_dominio_no_ocr_sao_enfileirados(images):
    bot, _ = images
    bot.pipeline.ollama.ocr.return_value = "Veja obra/superpowers ou mattpocock/skills."
    bot.handle_update(update(1, photo="photo"))
    assert bot.work_once()
    assert [job["url"] for job in jobs(bot)[1:]] == [GITHUB, "https://github.com/mattpocock/skills"]


@pytest.mark.parametrize("text", [
    "R$ 70/ano", "2/3", "24/7", "km/h", "r/min", "mg/dL", "e/ou", "AND/OR",
    "dono/a.", "dono/123", "dono/12-", "exemplo.org/dono/repo",
])
def test_ocr_nao_infere_repositorio_de_outros_padroes(text):
    assert list(imagens.ocr_links(text)) == list(imagens.image_links(text))


def test_link_ja_catalogado_recebe_imagem_sem_baixar_link_novamente(images, monkeypatch):
    bot, _ = images
    bot.pipeline.process(GITHUB)
    download = MagicMock(side_effect=AssertionError("link já catalogado"))
    monkeypatch.setattr("ti.pipeline.github_metadata", download)
    bot.pipeline.ollama.ocr.return_value = GITHUB
    bot.handle_update(update(1, photo="photo"))
    assert bot.work_once() and bot.work_once()
    assert "ficha existente TI-" in flush(bot)[-1]
    download.assert_not_called()
    assert [item["tipo"] for item in result(bot)["evidencias"]] == ["api_github", "imagem"]


@pytest.mark.parametrize("names", [[], ["Nome inventado"]])
def test_ilegivel_nao_cria_ficha(images, monkeypatch, names):
    bot, _ = images
    bot.pipeline.ollama.ocr.return_value = "... ??"
    bot.pipeline.ollama.describe_image.return_value = "A imagem está borrada. Não há nomes visíveis."
    monkeypatch.setattr("ti.roteador.classify", lambda *_: {"tipo": "OUTRO", "motivo": "Imagem borrada", "nomes": names})
    bot.handle_update(update(1, photo="photo"))
    assert bot.work_once()
    assert flush(bot)[-1] == "Não consegui ler a imagem"
    assert not list((bot.pipeline.root / "tecnologias").glob("*.md"))
    assert not bot.inbox.exists()


def test_texto_curto_com_nome_identificado_passa(images, monkeypatch):
    bot, _ = images
    bot.pipeline.ollama.ocr.return_value = "Ferramenta demonstrada"
    monkeypatch.setattr("ti.roteador.classify", lambda *_: {
        "tipo": "TECNOLOGIA", "motivo": "Nome visível", "nomes": ["Ferramenta demonstrada"],
    })
    bot.handle_update(update(1, photo="photo"))
    assert bot.work_once()
    assert "novo TI-" in flush(bot)[-1]


def test_chat_estranho_nao_baixa_imagem(images):
    bot, _ = images
    bot.handle_update(update(1, photo="photo", chat=99))
    assert bot.offset() == 2
    assert not jobs(bot)
    assert not bot.work_once()
    assert not flush(bot)
    bot.telegram.download_image.assert_not_called()


def test_download_faz_getfile_e_busca_o_caminho_retornado(monkeypatch):
    telegram = Telegram("token-de-teste", 42)
    call = MagicMock(return_value={"file_path": "photos/foto 1.jpg", "file_size": len(JPEG)})
    monkeypatch.setattr(telegram, "call", call)
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = JPEG
    https = MagicMock(return_value=connection)
    monkeypatch.setattr("ti.telegram.http.client.HTTPSConnection", https)
    assert telegram.download_image("foto-id") == JPEG
    call.assert_called_once_with("getFile", {"file_id": "foto-id"}, 15)
    https.assert_called_once_with("api.telegram.org", timeout=60)
    connection.request.assert_called_once_with("GET", "/file/bottoken-de-teste/photos/foto%201.jpg")


def test_qwen_tenta_de_novo_quando_retorna_so_raciocinio(monkeypatch, tmp_path):
    image = tmp_path / "print.webp"
    image.write_bytes(WEBP)
    ollama = Ollama()
    post = MagicMock(side_effect=[{"response": "", "thinking": "..."}, {"response": DESCRIPTION}])
    monkeypatch.setattr(ollama, "post", post)
    assert ollama.describe_image(image) == DESCRIPTION
    assert [call.kwargs["options"]["num_predict"] for call in post.call_args_list] == [1536, 4096]
    assert all(call.kwargs["model"] == "qwen3-vl:4b" for call in post.call_args_list)
