import json
from collections import deque
from pathlib import Path

import pytest
import requests

from ti import catalog, ficha, media, services, triagem
from ti.__main__ import main
from ti.bot import Bot, record_text
from ti.pipeline import Pipeline
from ti.storage import read_json, write_json

from test_bot import FakeTelegram, choose_link, flush, update
from test_ti import (ASSESSMENT, GITHUB, SOURCE, VIDEO, StubOllama, cache_video_text, local_repo,
                     prevent_external_calls, workdir)


def test_citadas_complementam_ou_geram_ficha_minima(local_repo, monkeypatch):
    searches = []

    def search(name):
        searches.append(name)
        return [{"url": "https://github.com/teste/zen", "estrelas": 7, "descricao": "Integra fontes"}]

    monkeypatch.setattr("ti.pipeline.github_search", search)
    response = {**SOURCE, "citadas": [
        {"nome": name, "descricao": description, "tipo": "FERRAMENTA"}
        for name, description in zip(
            ["Superpowers", "Zen", SOURCE["nome_canonico"], "zen"],
            ["Skills para agentes.", "Integra fontes.", "Principal.", "Repetida."],
        )
    ]}
    pipeline = Pipeline(local_repo, StubOllama(replies=[json.dumps(response)]))
    cache_video_text(pipeline, VIDEO, "Também usamos Superpowers e Zen.")
    result = pipeline.process(VIDEO, reuse_text=True)
    assert [(entry["nome"], entry["novo"]) for entry in result["citadas"]] == [
        ("Superpowers", False), ("Zen", True),
    ]
    known = read_json(local_repo / "tecnologias/TI-0001.json")
    assert any(source["url"] == VIDEO and source["papel"] == "citada" for source in known["fontes"])
    new = read_json(local_repo / "tecnologias" / f"{result['citadas'][1]['id']}.json")
    assert new["nome_canonico"] == "Zen" and new["descricao"] == "Integra fontes."
    assert new["status"] == "IDENTIFICADO" and new["triagem"] == {"decisao": "A_TRIAR"}
    assert new["repositorios_candidatos"][0]["estrelas"] == 7
    assert not new.get("repositorio_oficial")
    assert searches == [SOURCE["nome_canonico"], "Zen"]


@pytest.mark.parametrize("url", [GITHUB, VIDEO], ids=["readme", "descricao-do-post"])
def test_origem_da_citacao_define_se_repo_e_catalogado(local_repo, monkeypatch, url):
    dependency = "https://github.com/obra/zen"
    monkeypatch.setattr("ti.pipeline.github_metadata", lambda *_: (
        {"repositorio": "obra/superpowers", "url": GITHUB, "licenca": "MIT"},
        f"# Superpowers\nRecomendamos testar [Zen]({dependency}).",
    ))
    field = "citadas_da_legenda" if url == VIDEO else "citadas"
    response = {**SOURCE, field: [
        {"nome": "Zen", "descricao": "Integra fontes.", "tipo": "FERRAMENTA",
         "repositorio_oficial": dependency, "comparada_ou_recomendada": True},
    ]}
    pipeline = Pipeline(local_repo, StubOllama(replies=[json.dumps(response)]))
    before = catalog.read_catalog(local_repo)[0]
    if url == VIDEO:
        cache_video_text(pipeline, url, f"Recomendamos testar Zen: {dependency}")

    result = pipeline.process(url, reuse_text=url == VIDEO)
    after = catalog.read_catalog(local_repo)[0]
    extra = (set(after) - set(before)) - {result["ficha"]["id"]}
    if url == VIDEO:
        [cited] = extra
        assert after[cited]["repositorio_oficial"] == dependency
        assert result["citadas"] == [{"id": cited, "nome": "Zen", "novo": True}]
    else:
        assert extra == set()
        assert result["ficha"]["repositorio_oficial"] == GITHUB
        assert result["citadas"] == []


@pytest.mark.parametrize("status", [200, 429, 503])
def test_busca_github_publica_e_tolera_limite_e_falha(monkeypatch, status):
    monkeypatch.setattr(services, "_search_times", deque())
    monkeypatch.setattr(services, "_search_resume", 0)
    calls = []

    def fake_get(session, url, **kwargs):
        assert not session.trust_env
        calls.append(kwargs["params"])
        response = requests.Response()
        response.status_code = status
        response.headers["Retry-After"] = "90"
        response._content = json.dumps({"items": [
            {"html_url": f"https://github.com/teste/{i}", "stargazers_count": 20-i, "description": "Descrição"}
            for i in range(5)
        ]}).encode()
        return response

    monkeypatch.setattr(requests.Session, "get", fake_get)
    result = services.github_search("Zen")
    assert len(result) == (3 if status == 200 else 0)
    assert calls[0] == {"q": '"Zen" in:name', "sort": "stars", "order": "desc", "per_page": 3}
    if status == 429:
        assert services.github_search("Outro nome") == []
        assert len(calls) == 1


def test_compila_triagem_com_registro_mesclado_e_preserva_prioridade(local_repo, monkeypatch):
    pipeline = Pipeline(local_repo, StubOllama(similarity=1))
    result = pipeline.process(GITHUB)
    record_id = result["ficha"]["id"]
    fake = FakeTelegram()
    bot = Bot(pipeline, fake)
    with bot.connect() as db:
        bot.reply(db, record_text(result["ficha"], result["novo"]), record_id=record_id, url=GITHUB)
    flush(bot)
    bot.handle_update(update(1, "/prioridade BAIXA_PRIORIDADE", reply=1))
    assert bot.classification_once()
    assert flush(bot)[-1] == f"{record_id} — Prioridade: Baixa (você)"
    path = local_repo / "tecnologias" / f"{record_id}.json"
    original = read_json(path)
    original.update(repositorio_oficial="https://github.com/teste/repositorio-persistente",
                    repositorios_candidatos=[{"url": "https://github.com/teste/candidato-persistente", "descricao": "Uma pista"}])
    write_json(path, original)
    another = "https://github.com/obra/outro"
    monkeypatch.setattr("ti.pipeline.github_metadata", lambda *args: ({"url": another, "licenca": "MIT"}, None))
    result = pipeline.process(another)
    assert result["ficha"]["id"] == record_id
    assert result["ficha"]["triagem"]["decidido_por"] == "Heitor"
    assert result["ficha"]["triagem"]["decisao"] == "BAIXA_PRIORIDADE"
    assert result["ficha"]["triagem"]["decisao_automatica"] == "EXPLORAR"
    prompt = pipeline.ollama.assessment_prompts[-1]
    assert "repositorio-persistente" in prompt and "candidato-persistente" in prompt
    assert original["descricao"] in prompt


@pytest.mark.parametrize(("text", "risk", "decision"), [
    ("Assina o app com seu próprio Apple ID em uma ferramenta de código aberto.", 1, "EXPLORAR"),
    ("A fonte descreve um jailbreak com remoção de travas.", 3, "BAIXA_PRIORIDADE"),
])
def test_regua_risco_e_decisao(local_repo, text, risk, decision):
    assessment = {**ASSESSMENT, "criterios": {**ASSESSMENT["criterios"], "risco": {"nota": risk, "frase": text}}}
    model = StubOllama(assessments=[json.dumps(assessment)], replies=[
        json.dumps({"nota": risk, "frase": text, "trecho": text if risk >= 2 else None}),
    ])
    context = read_json(local_repo / "config/contexto.json")
    evidence = dict(metadados="", readme="", transcricao=text, ocr="")
    result = triagem.evaluate(model, context, SOURCE, evidence, {"parecidos": []})
    assert result["triagem"]["decisao"] == decision
    prompt = model.assessment_prompts[0]
    assert "próprio Apple ID" in prompt and "recebe 0–1" in prompt
    assert "Reserve risco 3 exclusivamente" in prompt and "jailbreak ou remoção de travas" in prompt


def test_risco_alto_sem_acao_confirmada_passa_pela_revisao(local_repo):
    text = "O xTool compila o app e assina com seu Apple ID no próprio celular."
    initial = {**ASSESSMENT, "criterios": {
        **ASSESSMENT["criterios"], "risco": {"nota": 3, "frase": "Possível violação de termos."},
    }}
    model = StubOllama(assessments=[json.dumps(initial)], replies=[
        '{"nota":3,"frase":"Jailbreak.","trecho":"Remove as travas do sistema."}',
        '{"nota":1,"frase":"Assinatura com a própria conta.","trecho":null}',
    ])
    context = read_json(local_repo / "config/contexto.json")
    evidence = dict(metadados="", readme="", transcricao=text, ocr="")
    result = triagem.evaluate(model, context, SOURCE, evidence, {"parecidos": []})
    assert result["triagem"]["criterios"]["risco"]["nota"] == 1
    assert result["triagem"]["decisao"] == "EXPLORAR"


def test_publicar_secos_reutiliza_texto_e_refaz_ficha_antiga(local_repo, monkeypatch, capsys):
    model = StubOllama()
    pipeline = Pipeline(local_repo, model)
    def download(url, work, cookies):
        return {"arquivo_video": "video.mp4", "sha256_video": "hash"}, {
            "segmentos": [{"inicio_s": 0, "texto": " ".join(["palavra"] * 60)}]
        }
    monkeypatch.setattr(media, "download", download)
    pipeline.process(VIDEO, dry=True)
    work, _ = workdir(pipeline, VIDEO)
    old = read_json(work / "ficha.json")
    old["formato"] -= 1
    write_json(work / "ficha.json", old)
    def blocked(*args):
        pytest.fail("Publicar-secos não pode reprocessar o vídeo.")
    monkeypatch.setattr(media, "download", blocked)
    monkeypatch.setattr(media, "extract_text", blocked)
    assert main(["publicar-secos"], pipeline) == 0
    assert model.models == [ficha.PRIMARY, ficha.PRIMARY]
    assert "TI-" in capsys.readouterr().out
    assert pipeline.store.pending_dry() == []


def test_audio_opus_fica_na_evidencia(local_repo, monkeypatch):
    pipeline = Pipeline(local_repo, StubOllama())
    work = local_repo / "audio-demo"
    work.mkdir()
    output = work / "audio.opus"
    def run(args):
        if args[0] == "ffprobe":
            return '{"streams":[{"index":1}]}'
        assert "libopus" in args and "32k" in args
        Path(args[-1]).write_bytes(b"opus")
        return ""

    monkeypatch.setattr(media, "run", run)
    media.save_audio(work / "video.mp4", output)
    evidence = pipeline.write_evidence(work, work / "evidencia", {"tipo": "video", "sha256_video": "hash"}, "modelo")
    assert Path(evidence["audio"]).read_bytes() == b"opus"
