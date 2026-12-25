import hashlib
import json
from unittest.mock import Mock

import pytest
import requests

from ti import catalog, ficha, media, resumo
from ti.__main__ import main
from ti.services import Ollama
from ti.storage import Store, read_json


URL = "https://www.youtube.com/watch?v=horta"
METADATA = {
    "title": "Uma horta na varanda",
    "channel": "Cultivo urbano",
    "extractor_key": "Youtube",
    "duration": 83,
    "arquivo_video": "video.mp4",
}
SPEECH = [{"texto": "Use um vaso com boa drenagem para plantar manjericão."}]
SUMMARY = {
    "assunto": "O vídeo explica como plantar manjericão na varanda.",
    "pontos_principais": [
        "Use um vaso com boa drenagem.",
        "Coloque o vaso em um local ensolarado.",
        "Regue quando a superfície do solo secar.",
    ],
}


@pytest.fixture
def source(tmp_path, monkeypatch):
    ollama = Mock(spec=Ollama)
    ollama.ficha.return_value = json.dumps(SUMMARY)
    monkeypatch.setattr(resumo, "ROOT", tmp_path)
    monkeypatch.setattr(resumo, "Ollama", lambda: ollama)

    def download(url, work, cookies):
        (work / "video.mp4").touch()
        return METADATA.copy(), {"metodo": "legenda", "idioma": "pt", "segmentos": SPEECH}

    monkeypatch.setattr(media, "download", Mock(side_effect=download))
    monkeypatch.setattr(media, "transcribe", Mock(return_value=[]))
    monkeypatch.setattr(media, "ocr_frames", Mock(return_value=[]))
    monkeypatch.setattr(media, "save_audio", Mock())
    work = tmp_path / "data" / "trabalho" / hashlib.sha256(URL.encode()).hexdigest()
    return ollama, work


def test_resumo_normal_imprime_markdown_e_encaminha_cookies(source, capsys, tmp_path):
    ollama, work = source
    cookies = tmp_path / "cookies.txt"
    assert main(["processar", URL, "--resumo", "--cookies", str(cookies)]) == 0
    media.download.assert_called_once_with(URL, work, cookies)
    media.transcribe.assert_not_called()
    result = read_json(work / "resumo.json")
    assert result == {
        **SUMMARY, "titulo": METADATA["title"], "modelo": resumo.MODELS[0],
        "origem": {"url": URL, "canal": METADATA["channel"], "plataforma": METADATA["extractor_key"]},
        "duracao_s": 83, "sem_fala": False, "fonte_resumo": "transcrição da fala",
    }
    markdown = (work / "resumo.md").read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert captured.out == markdown
    assert all(value in markdown for value in (METADATA["title"], URL, "1:23", SUMMARY["assunto"]))
    model, prompt = ollama.ficha.call_args.args
    assert model == resumo.MODELS[0]
    assert SPEECH[0]["texto"] in prompt


def test_resumo_longo_cobre_toda_a_fala_e_reduz_notas(source):
    ollama, _ = source
    markers = ["PRIMEIRO_TRECHO", "TRECHO_CENTRAL", "ÚLTIMO_TRECHO"]
    text = ("manjericão 🌱\\ " * 10000).join(markers)
    media.download.side_effect = None
    media.download.return_value = METADATA.copy(), {"segmentos": [{"texto": text}]}
    partial_prompts = []
    final_prompts = []

    def respond(model, prompt):
        assert model == resumo.MODELS[0]
        assert len(prompt.encode("utf-8")) <= resumo.PROMPT_BYTES
        if '"notas"' in prompt:
            partial_prompts.append(prompt)
            return json.dumps({"notas": [f"Nota {len(partial_prompts)} " + ("detalhe " * 90).strip()]})
        final_prompts.append(prompt)
        return json.dumps(SUMMARY)

    ollama.ficha.side_effect = respond
    assert resumo.resumir(URL)["pontos_principais"] == SUMMARY["pontos_principais"]
    assert all(sum(marker in prompt for prompt in partial_prompts) == 1 for marker in markers)
    assert any("Nota 1 " in prompt for prompt in partial_prompts)
    assert len(final_prompts) == 1 and "Nota " in final_prompts[0]


def test_descricao_sobre_outro_assunto_nao_substitui_a_fala(source):
    ollama, _ = source
    unrelated = "Novidades do canal sobre astronomia."
    media.download.side_effect = None
    media.download.return_value = {**METADATA, "description": unrelated}, {"segmentos": SPEECH}
    media.ocr_frames.return_value = [{"texto": "INSCREVA-SE NO CANAL"}]

    resumo.resumir(URL)

    prompt = ollama.ficha.call_args.args[1]
    assert SPEECH[0]["texto"] in prompt
    assert unrelated not in prompt
    assert media.ocr_frames.return_value[0]["texto"] not in prompt


def test_legenda_do_mesmo_assunto_corrige_nome_e_vai_no_pedido(source):
    ollama, work = source
    speech = "Ela se chama DeceptiBot, um agente de código aberto que resolve desafios de invasão."
    caption = ("O Decepticon é um agente de código aberto para desafios de invasão, da BitterSecurity.\n"
               "https://example.org/decepticon\n\n#hacker #ia")
    media.download.side_effect = None
    media.download.return_value = {**METADATA, "description": caption}, {"segmentos": [{"texto": speech}]}

    resumo.resumir(URL)

    prompt = ollama.ficha.call_args.args[1]
    assert "DeceptiBot" not in prompt and "Ela se chama Decepticon," in prompt
    assert "BitterSecurity" in prompt
    assert "#hacker" not in prompt and "example.org" not in prompt
    assert read_json(work / "resumo.json")["fonte_resumo"] == "transcrição da fala e legenda publicada"


@pytest.mark.parametrize("caption", ["Comenta HORTA que eu te mando o link", "", None, "#horta #varanda"])
def test_legenda_so_de_divulgacao_fica_de_fora(source, caption):
    ollama, work = source
    media.download.side_effect = None
    media.download.return_value = {**METADATA, "description": caption}, {"segmentos": SPEECH}
    resumo.resumir(URL)
    assert "Legenda que o autor" not in ollama.ficha.call_args.args[1]
    assert read_json(work / "resumo.json")["fonte_resumo"] == "transcrição da fala"


def test_correcao_de_nomes_poupa_palavras_comuns_e_nomes_diferentes():
    caption = "Anthropic lançou o Claude. Veja o MarkItDown da Microsoft."
    text = "A Antropic citou o Marketdown, o Mercado Livre e o marketing."
    assert resumo.fix_names(text, caption) == "A Anthropic citou o MarkItDown, o Mercado Livre e o marketing."


def test_fala_longa_com_legenda_longa_cabe_no_limite(source):
    ollama, _ = source
    words = "manjericão varanda drenagem "
    media.download.side_effect = None
    media.download.return_value = ({**METADATA, "description": words * 300}, {"segmentos": [{"texto": words * 2000}]})
    prompts = []

    def respond(model, prompt):
        prompts.append(prompt)
        return json.dumps({"notas": ["Nota curta."]} if '"notas"' in prompt else SUMMARY)

    ollama.ficha.side_effect = respond
    resumo.resumir(URL)
    assert all(len(prompt.encode("utf-8")) <= resumo.PROMPT_BYTES for prompt in prompts)
    assert "Legenda que o autor" in prompts[-1]


def test_video_sem_fala_usa_texto_da_tela(source):
    ollama, work = source
    media.download.side_effect = None
    media.download.return_value = METADATA.copy(), {"segmentos": []}
    media.ocr_frames.return_value = [{"texto": "Drenagem, sol e rega."}]

    result = resumo.resumir(URL)
    assert result["sem_fala"] is True
    assert result["fonte_resumo"] == "texto da tela"
    assert result["pontos_principais"] == SUMMARY["pontos_principais"]
    media.transcribe.assert_called_once_with(work / "video.mp4", work)
    assert media.ocr_frames.return_value[0]["texto"] in ollama.ficha.call_args.args[1]


@pytest.mark.parametrize("noise", ["[Música] bueno [Música] pero", "Thanks for watching"])
def test_ruido_do_reconhecedor_nao_esconde_a_receita_da_descricao(source, noise):
    ollama, _ = source
    media.download.side_effect = None
    media.download.return_value = (
        {**METADATA, "description": "1 lata de leite condensado"}, {"segmentos": [{**SPEECH[0], "texto": noise}]})
    media.ocr_frames.return_value = [{"texto": "BRIGADEIRO"}]

    result = resumo.resumir(URL)

    prompt = ollama.ficha.call_args.args[1]
    assert "1 lata de leite condensado" in prompt and "BRIGADEIRO" in prompt
    assert noise not in prompt
    assert result["sem_fala"] is True
    assert result["fonte_resumo"] == "texto da tela e descrição publicada"


def test_video_sem_fala_nem_texto_informa_a_limitacao(source):
    ollama, work = source
    media.download.side_effect = None
    media.download.return_value = METADATA.copy(), {"segmentos": []}

    result = resumo.resumir(URL)
    assert result["sem_fala"] is True
    assert result["pontos_principais"] == []
    assert result["modelo"] is None
    assert "Sem fala transcrita" in (work / "resumo.md").read_text(encoding="utf-8")
    ollama.ficha.assert_not_called()


def test_resumo_grava_arquivos_na_pasta_de_trabalho_e_registra_conclusao(source, tmp_path, monkeypatch):
    _, work = source
    evidence = tmp_path / "evidencias-externas"
    monkeypatch.setenv("TI_EVIDENCIAS", str(evidence))
    protected = [tmp_path / path for path in ("tecnologias", "catalogo", "data/caixa_entrada", "evidencias")]
    protected.append(evidence)
    monkeypatch.setattr(resumo, "now", lambda: "2026-12-19T10:15:00-03:00")
    for directory in protected:
        directory.mkdir(parents=True)
        (directory / "existente.txt").write_bytes(b"preservar")

    resumo.resumir(URL)

    for directory in protected:
        assert set(directory.iterdir()) == {directory / "existente.txt"}
        assert (directory / "existente.txt").read_bytes() == b"preservar"
    assert {path for path in tmp_path.rglob("*") if path.is_file() and not path.is_relative_to(work)} == {
        tmp_path / "data/ti.db", *(directory / "existente.txt" for directory in protected)
    }
    assert {path.name for path in work.iterdir()} == {
        ".lock", "legenda.json", "metadados.json", "transcricao.json", "ocr.json", "resumo.json", "resumo.md",
    }
    with Store(tmp_path / "data/ti.db").connect() as db:
        [row] = db.execute("SELECT chave, url, trabalho, data FROM resumos_concluidos")
    assert tuple(row) == (catalog.video_key(URL), URL, str(work), "2026-12-19T10:15:00-03:00")


def test_resumo_reaproveita_midia_ao_repetir_a_url(source):
    _, work = source
    assert resumo.resumir(URL) == resumo.resumir(f" {URL} ")
    media.download.assert_called_once_with(URL, work, None)
    media.ocr_frames.assert_called_once()


def test_resumo_usa_modelo_alternativo_quando_o_principal_nao_esta_instalado(source):
    ollama, _ = source
    response = requests.Response()
    response.status_code = 404
    error = requests.HTTPError(response=response)

    def respond(model, prompt):
        if model == resumo.MODELS[0]:
            raise error
        return json.dumps(SUMMARY)

    ollama.ficha.side_effect = respond
    assert resumo.resumir(URL)["modelo"] == ficha.PRIMARY
