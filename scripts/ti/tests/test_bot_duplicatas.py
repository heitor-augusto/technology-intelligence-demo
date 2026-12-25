import json
from datetime import datetime
from os import utime

import pytest

from ti import catalog, media, resumo
from ti.bot import Bot
from ti.storage import write_json

from test_bot import bot, choose_link, flush, press, update
from test_bot_resumo import edits, video
from test_resumo import SUMMARY, URL
from test_ti import GITHUB, local_repo, prevent_external_calls


ALIAS = "http://youtu.be/horta?si=compartilhado"
TIMESTAMP = "2026-12-19T10:15:00-03:00"


@pytest.mark.parametrize("urls", [
    [URL, ALIAS, "https://youtube.com/shorts/horta", "https://youtube.com/embed/horta?start=20",
     "https://youtube.com/live/horta/", "https://m.youtube.com/watch?v=horta&list=playlist",
     "https://music.youtube.com/watch?v=horta", "https://youtube.com/watch?v=h%6Frta#compartilhado"],
    ["https://www.instagram.com/reel/Code_1/", "http://instagram.com/reels/Code_1?igsh=abc",
     "https://instagram.com/p/Code_1", "https://instagram.com/tv/Code_1"],
    ["https://www.tiktok.com/@autor/video/123?ttclid=abc", "http://m.tiktok.com/video/123/"],
    ["http://www.example.test/obra?utm_source=x&parte=1", "https://example.test/obra/?parte=1"],
], ids=["youtube", "instagram", "tiktok", "fallback"])
def test_variantes_geram_a_mesma_chave(urls):
    keys = {catalog.video_key(url) for url in urls}
    assert len(keys) == 1 and None not in keys


def test_links_diferentes_nao_colidem():
    urls = [URL, "https://youtube.com/watch?v=hortb", "https://instagram.com/reel/horta/",
            "https://instagram.com/reel/Horta/", "https://tiktok.com/@autor/video/123",
            "https://tiktok.com/@autor/video/124", "https://example.test/video/123",
            "https://youtube.com.exemplo.test/watch?v=horta", "https://youtu.be/horta/outra-rota"]
    assert len({catalog.video_key(url) for url in urls}) == len(urls)
    assert catalog.video_key("https://[url-inválida") is None


def add_record(bot):
    records, _ = catalog.read_catalog(bot.pipeline.root)
    record = {**next(iter(records.values())), "id": "TI-0282", "nome_canonico": "Strata",
              "fontes": [{"url": URL}], "data_identificacao": "2026-12-19"}
    write_json(bot.pipeline.root / "tecnologias/TI-0282.json", record)


def add_inbox_item(bot, state="CONCLUIDO", *, kind="FILME"):
    item = "2026-12-19_item"
    write_json(bot.inbox / kind / f"{item}.json", {"classificacao": {"tipo": kind}})
    with bot.connect() as db:
        db.execute("INSERT INTO telegram_fila (chave, url, estado, item, resposta) VALUES (?, ?, ?, ?, ?)",
                   (catalog.normalize_url(URL), URL, state, item, "Classificado como " + kind + ": O Filme"))


def test_oferta_mostra_todos_os_avisos_sem_botoes(bot, video, monkeypatch):
    monkeypatch.setattr(resumo, "now", lambda: TIMESTAMP)
    add_record(bot)
    add_inbox_item(bot)
    resumo.resumir(URL)

    bot.handle_update(update(1, f"{ALIAS} {URL}"))
    assert flush(bot) == [f"{ALIAS}\n⚠️ Já catalogado: tecnologia TI-0282 Strata (19/12)\n"
                          "⚠️ Já recebido: Filme, na caixa de entrada (19/12)\n"
                          "ℹ️ Resumo já feito em 19/12"]
    assert bot.telegram.markups == [None]
    with bot.connect() as db:
        [job] = db.execute("SELECT chave, url FROM telegram_fila")
    assert tuple(job) == (catalog.normalize_url(URL), URL)


def test_oferta_catalogada_tem_so_resumo_e_botao_antigo_avisa(bot):
    bot.handle_update(update(1, ALIAS))
    flush(bot)
    add_record(bot)
    bot.handle_update(update(2, ALIAS))
    assert flush(bot)[-1].startswith(f"{ALIAS}\n⚠️ Já catalogado")
    [buttons] = bot.telegram.markups[-1]["inline_keyboard"]
    assert [button["text"] for button in buttons] == ["Resumo", "Cancelar"]

    bot.handle_update(press(3, "link:catalogar", message_id=1))
    assert len(flush(bot)) == 2
    assert bot.telegram.calls[-2][1]["text"] == "Já catalogado."
    assert bot.telegram.calls[-1][1]["reply_markup"] == {"inline_keyboard": [buttons]}
    assert not bot.work_once()


def test_repo_oferece_so_catalogar_e_reenvio_so_avisa(bot):
    bot.handle_update(update(1, GITHUB))
    flush(bot)
    [buttons] = bot.telegram.markups[0]["inline_keyboard"]
    assert [button["text"] for button in buttons] == ["Catalogar"]
    choose_link(bot, 2)
    assert bot.work_once()
    flush(bot)

    alias = "https://www.github.com/Obra/Superpowers/blob/main/README.md?plain=1"
    bot.handle_update(update(3, alias))
    assert flush(bot)[-1].startswith(f"{alias}\n⚠️ Já catalogado:")
    assert bot.telegram.markups[-1] is None
    bot.handle_update(press(4, "link:catalogar", message_id=1))
    flush(bot)
    assert bot.telegram.calls[-1][1]["text"] == "Já catalogado."
    assert not bot.work_once()


def test_aviso_da_caixa_so_considera_itens_concluidos(bot):
    add_inbox_item(bot, "PENDENTE", kind="MUSICA")
    bot.handle_update(update(1, ALIAS))
    assert flush(bot) == [ALIAS]
    with bot.connect() as db:
        db.execute("UPDATE telegram_fila SET estado='CONCLUIDO'")
    bot.handle_update(update(2, ALIAS))
    assert flush(bot)[-1] == f"{ALIAS}\n⚠️ Já recebido: Música, na caixa de entrada (19/12)"
    [buttons] = bot.telegram.markups[-1]["inline_keyboard"]
    assert [button["text"] for button in buttons] == ["Resumo", "Cancelar"]
    bot.handle_update(press(3, "link:catalogar", message_id=2))
    flush(bot)
    assert bot.telegram.calls[-1][1]["text"] == "Já recebido."
    assert not bot.work_once()

    bot.handle_update(press(4, "link:cancelar", message_id=2))
    flush(bot)
    assert bot.telegram.calls[-2][1]["text"] == "Cancelado. Nada foi gravado."
    assert bot.telegram.calls[-1][1]["reply_markup"] == {"inline_keyboard": []}
    bot.handle_update(press(5, "link:resumo", message_id=2))
    flush(bot)
    assert not bot.summary_once() and not bot.work_once()


def test_resumo_antigo_avisa_sem_refazer_apos_reinicio(bot, video):
    bot.handle_update(update(1, ALIAS))
    flush(bot)
    bot.handle_update(update(2, f"/resumo {URL}"))
    flush(bot)
    assert bot.summary_once()
    flush(bot)
    [original] = edits(bot)
    bot = Bot(bot.pipeline, bot.telegram)
    bot.handle_update(press(3, "link:resumo", message_id=1))
    assert flush(bot)[-1] == "Resumindo…"
    assert bot.telegram.calls[-2][1]["text"] == "Resumo já feito."
    assert bot.telegram.calls[-1][1]["reply_markup"]["inline_keyboard"] == [
        [{"text": "Catalogar", "callback_data": "link:catalogar"},
         {"text": "Cancelar", "callback_data": "link:cancelar"}]
    ]
    bot.handle_update(update(4, f"/resumo {ALIAS}"))
    assert flush(bot)[-1] == original["text"]
    assert bot.telegram.markups[-1] == original["reply_markup"]
    assert not bot.summary_once()
    media.download.assert_called_once()
    media.transcribe.assert_not_called()
    video.ficha.assert_called_once()


def test_refazer_forca_novo_resumo_e_reaproveita_midia(bot, video):
    resumo.resumir(URL)
    bot.handle_update(update(1, f"/resumo {ALIAS}"))
    assert SUMMARY["assunto"] in flush(bot)[-1]
    [buttons] = bot.telegram.markups[-1]["inline_keyboard"]
    [button] = buttons
    assert button["text"] == "Refazer resumo"
    bot.handle_update(press(2, button["callback_data"], message_id=1))
    bot.handle_update(press(3, button["callback_data"], message_id=1))
    assert flush(bot)[-1] == "Resumindo…"

    bot = Bot(bot.pipeline, bot.telegram)
    bot.resume()
    video.ficha.return_value = json.dumps({**SUMMARY, "assunto": "O novo resumo enfatiza a rega."})
    assert bot.summary_once()
    flush(bot)
    assert "O novo resumo enfatiza a rega." in edits(bot)[-1]["text"]
    assert not bot.summary_once()
    bot.handle_update(update(4, f"/resumo {ALIAS}"))
    assert flush(bot)[-1] == edits(bot)[-1]["text"]
    assert video.ficha.call_count == 2
    media.download.assert_called_once()
    with bot.connect() as db:
        rows = db.execute("SELECT chave, trabalho FROM resumos_concluidos ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [(catalog.video_key(ALIAS), str(bot.pipeline.work_dir(URL)))] * 2


def test_resumo_legado_e_encontrado_sem_registrar_de_novo(bot, video):
    resumo.resumir(URL)
    work = bot.pipeline.work_dir(URL)
    timestamp = datetime.fromisoformat(TIMESTAMP).timestamp()
    utime(work / "resumo.json", (timestamp, timestamp))
    with bot.connect() as db:
        db.execute("DELETE FROM resumos_concluidos")

    bot.handle_update(update(1, ALIAS))
    assert flush(bot) == [f"{ALIAS}\nℹ️ Resumo já feito em 19/12"]
    [buttons] = bot.telegram.markups[0]["inline_keyboard"]
    assert [button["text"] for button in buttons] == ["Catalogar", "Cancelar"]
    assert not bot.summary_once()
    media.download.assert_called_once()
    video.ficha.assert_called_once()
    with bot.connect() as db:
        assert db.execute("SELECT count(*) FROM resumos_concluidos").fetchone()[0] == 0


def test_resumos_enfileirados_antes_da_conclusao_reaproveitam_primeiro(bot, video):
    bot.handle_update(update(1, f"/resumo {URL}"))
    bot.handle_update(update(2, f"/resumo {ALIAS}"))
    assert flush(bot) == ["Resumindo…", "Resumindo…"]
    assert bot.summary_once() and bot.summary_once()
    flush(bot)
    first, second = edits(bot)
    assert first["text"] == second["text"]
    video.ficha.assert_called_once()
    media.download.assert_called_once()
