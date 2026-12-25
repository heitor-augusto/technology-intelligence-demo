import json
from contextlib import nullcontext
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest
from yt_dlp.extractor.instagram import InstagramIE
from yt_dlp.utils import DownloadError

from ti import media, resumo
from ti.services import Ollama
from ti.storage import read_json

from test_bot import bot, choose_link, flush, update
from test_bot_resumo import edits
from test_resumo import SUMMARY
from test_ti import local_repo


POST = "https://www.instagram.com/p/De2bXaaOj0k/"
CAPTION = "Sugestões para começar uma horta."
SLIDES = ("Escolha vasos com drenagem.", "Regue de manhã.")


@pytest.fixture
def photo_sources(bot, monkeypatch):
    ollama = Mock(spec=Ollama)
    ollama.ocr.side_effect = lambda path: path.read_text(encoding="utf-8")
    ollama.ficha.return_value = json.dumps(SUMMARY)
    monkeypatch.setattr(resumo, "Ollama", lambda: ollama)

    def gallery(command, **kwargs):
        assert command[1:3] == ["-m", "gallery_dl"]
        if bot.cookies is None:
            assert "--cookies" not in command
        else:
            assert command[command.index("--cookies") + 1] == str(bot.cookies)
        assert command[-1] == POST
        folder = Path(command[command.index("-D") + 1])
        for index, slide in reversed(list(enumerate(SLIDES, 1))):
            filename = folder / f"{index:04}.jpg"
            filename.write_text(slide, encoding="utf-8")
            filename.with_suffix(".jpg.json").write_text(
                json.dumps({"description": CAPTION, "username": "horta", "num": index}),
                encoding="utf-8",
            )
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media.subprocess, "run", gallery)
    return ollama


@pytest.fixture
def instagram(bot, monkeypatch, tmp_path, photo_sources):
    bot.cookies = tmp_path / "cookies.txt"
    yt = Mock()
    yt.extract_info.side_effect = DownloadError(
        "ERROR: [Instagram] De2bXaaOj0k: There is no video in this post"
    )

    def downloader(options):
        assert options.get("cookiefile") == (str(bot.cookies) if bot.cookies else None)
        return nullcontext(yt)

    monkeypatch.setattr(media, "InstagramPostYoutubeDL", downloader)
    return photo_sources


def test_post_sem_video_gera_resumo_no_telegram(bot, instagram):
    bot.handle_update(update(1, f"/resumo {POST}"))
    flush(bot)
    assert bot.summary_once()
    flush(bot)
    assert SUMMARY["assunto"] in edits(bot)[0]["text"]


def test_carrossel_identificado_pelo_ytdlp_como_playlist_de_fotos(bot, photo_sources, monkeypatch):
    def carousel(extractor, url):
        return {
            "_type": "playlist", "id": "De2bXaaOj0k", "title": "Horta",
            "entries": [
                {"id": f"foto{i}", "title": "Horta", "formats": [],
                 "thumbnails": [{"url": f"https://cdn.example.test/{i}.jpg"}]}
                for i in (1, 2)
            ],
        }

    monkeypatch.setattr(InstagramIE, "_real_initialize", lambda extractor: None)
    monkeypatch.setattr(InstagramIE, "_real_extract", carousel)
    monkeypatch.setattr(media.YoutubeDL, "urlopen", lambda *args: pytest.fail("Acesso à rede no teste"))
    result = resumo.process_video(POST, bot.cookies, bot.pipeline.root, photo_sources)

    assert result["pontos_principais"] == SUMMARY["pontos_principais"]


def test_legenda_e_ocr_das_duas_fotos_chegam_ao_resumo(bot, instagram):
    result = resumo.process_video(POST, bot.cookies, bot.pipeline.root, instagram)

    prompt = instagram.ficha.call_args.args[1]
    assert f"{CAPTION}\n{SLIDES[0]}\n{SLIDES[1]}" in prompt
    assert result["pontos_principais"] == SUMMARY["pontos_principais"]
    for call in instagram.ocr.call_args_list:
        assert not call.args[0].parent.exists()


def test_classificacao_recebe_legenda_e_ocr(bot, instagram):
    bot.pipeline.ollama = instagram
    instagram.ficha.return_value = json.dumps({
        "tipo": "OUTRO", "motivo": "O post ensina jardinagem.", "nomes": [],
    })

    result = bot.pipeline.process(POST, bot.cookies, route=True)

    prompt = instagram.ficha.call_args.args[1]
    assert all(text in prompt for text in (CAPTION, *SLIDES))
    assert result["classificacao"]["tipo"] == "OUTRO"
    assert read_json(bot.pipeline.work_dir(POST) / "metadados.json")["description"] == CAPTION


def test_post_publico_usa_instaloader_quando_gallery_dl_falha(bot, instagram, monkeypatch):
    bot.cookies = None

    def download(command, **kwargs):
        if command[2] == "gallery_dl":
            return CompletedProcess(command, 1, "", "401 Unauthorized")
        assert command[2] == "instaloader"
        assert command[-2:] == ["--", "-De2bXaaOj0k"]
        folder = Path(command[command.index("--dirname-pattern") + 1])
        (folder / "post.txt").write_text(f"horta\n{CAPTION}\n", encoding="utf-8")
        (folder / "post_2.jpg").write_text(SLIDES[0], encoding="utf-8")
        (folder / "post_10.jpg").write_text(SLIDES[1], encoding="utf-8")
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media.subprocess, "run", download)
    result = resumo.process_video(POST, bot.cookies, bot.pipeline.root, instagram)

    assert result["origem"]["canal"] == "horta"
    assert f"{CAPTION}\n{SLIDES[0]}\n{SLIDES[1]}" in instagram.ficha.call_args.args[1]


@pytest.mark.parametrize("action", ["Resumo", "Catalogar"])
def test_falha_no_gallery_dl_informa_o_telegram_e_encerra(bot, instagram, monkeypatch, action):
    def fail(command, **kwargs):
        return CompletedProcess(command, 1, "", "detalhe interno do downloader")

    monkeypatch.setattr(media.subprocess, "run", fail)
    bot.handle_update(update(1, POST))
    flush(bot)
    choose_link(bot, 2, action)
    flush(bot)

    process = bot.summary_once if action == "Resumo" else bot.work_once
    assert process()
    flush(bot)
    text = edits(bot)[0]["text"] if action == "Resumo" else bot.telegram.sent[-1]
    assert "Não consegui baixar as fotos do Instagram" in text
    assert "detalhe interno" not in text
    assert not process()
