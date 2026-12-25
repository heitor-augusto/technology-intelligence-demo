import json

from ti import catalog, media
from ti.nomes import Names
from ti.pipeline import ROOT, Pipeline
from ti.storage import read_json

from test_ti import GITHUB, SOURCE, VIDEO, StubOllama, cache_video_text, local_repo, prevent_external_calls, workdir


def install_names(repo):
    for filename in ("apelidos.json", "ignorar.txt"):
        (repo / "config" / filename).write_bytes((ROOT / "config" / filename).read_bytes())
    return Names(repo / "config")


def citation(name, kind="FERRAMENTA", compared=False):
    return {"nome": name, "descricao": f"Contexto de uso de {name}.",
            "tipo": kind, "comparada_ou_recomendada": compared}


def test_apelidos_na_transcricao_salva_e_na_ficha(local_repo, monkeypatch):
    names = install_names(local_repo)
    text = "Cloud Code, Chat EPT, OLAMA e Claude (modelo de IA). Cloud não muda Cloudflare."
    normalized = "Claude Code, ChatGPT, Ollama e Claude. Claude não muda Cloudflare."
    assert names.normalize(text) == normalized
    assert names.identity("Cláude (assistente)") == names.identity("Cloud")
    assert names.canonical("Cloud (criador de aplicativos)") == "Claude"

    def download(*args):
        return {"arquivo_video": "video.mp4", "sha256_video": "hash"}, {
            "segmentos": [{"inicio_s": 0, "texto": (text + " ") * 8}],
        }

    monkeypatch.setattr(media, "download", download)
    model = StubOllama(replies=[json.dumps({**SOURCE, "nome_canonico": "Cloud"})])
    pipeline = Pipeline(local_repo, model)
    result = pipeline.process(VIDEO, dry=True)
    work, _ = workdir(pipeline, VIDEO)
    assert result["ficha"]["nome_canonico"] == "Claude"
    assert text in read_json(work / "transcricao.json")["segmentos"][0]["texto"]
    assert normalized in read_json(work / "transcricao-normalizada.json")["segmentos"][0]["texto"]
    assert normalized in model.assessment_prompts[-1]


def test_nome_e_nome_alternativo_precedem_embedding(local_repo):
    names = install_names(local_repo)
    model = StubOllama()
    store = Pipeline(local_repo, model).store
    records = {"TI-0040": {"nome_canonico": "Ferramenta", "nomes_alternativos": ["Cláude (assistente)"]},
               "TI-0041": {"nome_canonico": "Ollama"}}
    for draft, record_id in [("Cloud", "TI-0040"), ("OLAMA", "TI-0041")]:
        result = catalog.decide(store, model, records, {"nome_canonico": draft}, identity=names.identity)
        assert (result["id"], result["motivo"], result["novo"]) == (record_id, "mesmo nome", False)
    assert not model.embed_calls


def test_filtro_de_citadas_e_complemento_apenas_com_fonte(local_repo, monkeypatch):
    install_names(local_repo)
    searched = []

    def search(name):
        searched.append(name)
        slug = "zen-kit" if name == "Zen Kit" else "outra-tecnologia"
        return [{"url": f"https://github.com/owner/{slug}", "estrelas": 4, "descricao": "Projeto"}]

    monkeypatch.setattr("ti.pipeline.github_search", search)
    output = {**SOURCE, "citadas": [
        citation("Superpowers"), citation("Rust", compared=True), citation("Cache semântico", "CONCEITO"),
        citation("Zen Kit"), citation("Sem candidato"), citation("Alternativa recomendada", compared=True),
    ]}
    pipeline = Pipeline(local_repo, StubOllama(replies=[json.dumps(output)]))
    original = catalog.read_catalog(local_repo)[0]["TI-0001"]
    cache_video_text(pipeline, VIDEO)
    result = pipeline.process(VIDEO, reuse_text=True)
    assert [(item["nome"], item["novo"]) for item in result["citadas"]] == [
        ("Superpowers", False), ("Zen Kit", True), ("Alternativa recomendada", True),
    ]
    assert result["ficha"]["citadas_nao_catalogadas"] == ["Rust", "Cache semântico", "Sem candidato"]
    assert result["ficha"]["citadas"] == ["Superpowers", "Zen Kit", "Alternativa recomendada"]
    existing = read_json(local_repo / "tecnologias/TI-0001.json")
    assert existing["fontes"][-1]["papel"] == "citada"
    assert {**existing, "fontes": original["fontes"]} == original
    assert searched == [SOURCE["nome_canonico"], "Zen Kit", "Sem candidato", "Alternativa recomendada"]


def test_prompt_de_encaixe_usa_necessidades(local_repo):
    model = StubOllama()
    Pipeline(local_repo, model).process(GITHUB, dry=True)
    prompt = model.assessment_prompts[-1]
    assert "cite a necessidade atendida" in prompt
    assert "Personal Hub" in prompt and "instalar app iOS nativo no iPhone sem Mac" in prompt
    assert all(project["necessidades"] for project in read_json(local_repo / "config/contexto.json")["projetos"])


def test_republicacao_nao_reusa_id_de_lote_anterior_reocupado(local_repo):
    pipeline = Pipeline(local_repo, StubOllama())
    records = {"TI-0041": {"nome_canonico": "Outra ferramenta"}}
    pipeline.store.reserve(GITHUB, {"id": "TI-0042", "novo": True, "data": "2026-12-19", "similaridade": None})
    _, decision = pipeline.duplicate(
        GITHUB, records, SOURCE, False, GITHUB, previous={"ficha": {"id": "TI-0041"}},
    )
    assert (decision["id"], decision["novo"]) == ("TI-0042", 1)
