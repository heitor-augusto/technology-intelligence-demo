import json

import pytest

from ti import bot_ops, catalog, ficha
from ti.__main__ import main
from ti.nomes import Names
from ti.pipeline import ROOT, Pipeline
from ti.storage import read_json, write_json

from test_ti import SOURCE, StubOllama, local_repo, prevent_external_calls


@pytest.mark.parametrize("value", [
    "https://github.com/[repo]", "https://github.com/...", "https://github.com/owner/repo/issues",
    "https://example.org/site texto", "[site](https://example.org)", "https://example.org/…",
    "https://example.org:fora", "ftp://example.org/repo", "",
])
def test_url_invalida_vira_nula_e_dispara_busca(value, monkeypatch):
    found = []
    monkeypatch.setattr("ti.pipeline.github_search", lambda name: found.append(name) or [])
    record = ficha.validate(json.dumps({**SOURCE, "repositorio_oficial": value}))
    assert record["repositorio_oficial"] is None
    Pipeline.add_candidates(record)
    assert found == [SOURCE["nome_canonico"]]
    assert record["repositorios_candidatos"] == []


@pytest.mark.parametrize("url", ["https://github.com/dono/repo", "http://example.org/projeto"])
def test_url_valida_e_preservada(url):
    assert ficha.validate(json.dumps({**SOURCE, "repositorio_oficial": url}))["repositorio_oficial"] == url


def test_corrige_apelidos_do_lote():
    names = Names(ROOT / "config")
    assert names.normalize("LLM.cpp, Waze Music, Matt Polcock e QEM") == (
        "llama.cpp, ACE Music, Matt Pocock Skills e Qwen"
    )


def test_citadas_da_legenda_incluem_nome_ausente_da_fala_e_preferem_grafia(local_repo):
    def citation(name, recommended=False):
        return {"nome": name, "descricao": f"Descrição de {name}", "tipo": "FERRAMENTA",
                "comparada_ou_recomendada": recommended}

    metadata = {"tipo": "video", "description": "Ferramentas citadas: ACE Music e Impeccable."}
    evidence = ficha.source_evidence(metadata, None, [], [])
    assert evidence["legenda_post"] == metadata["description"]
    reply = {**SOURCE, "citadas": [citation("Impecable", True)],
             "citadas_da_legenda": [citation("ACE Music"), citation("Impeccable")]}
    draft, _ = ficha.generate(StubOllama([json.dumps(reply)]), metadata, evidence)
    entries = Pipeline(local_repo).cited_entries(draft)
    assert [entry["nome_canonico"] for entry in entries] == ["ACE Music", "Impeccable"]
    assert entries[-1]["comparada_ou_recomendada"]


def test_parecer_publica_indice_e_mesclados_ficam_de_fora(local_repo):
    snapshot_path = local_repo / (catalog.SNAPSHOT + ".json")
    snapshot = read_json(snapshot_path)
    original = snapshot["registros"][0]
    snapshot["registros"] += [
        {**original, "id": "TI-0100", "nome_canonico": "Já testado", "prioridade": "P0", "status": "TESTADO"},
        {**original, "id": "TI-0101", "nome_canonico": "Prioridade manual", "prioridade": "P2",
         "triagem": {"decisao": "EXPLORAR", "decidido_por": "Heitor"}},
        {**original, "id": "TI-0102", "nome_canonico": "Duplicado", "mesclado_em": original["id"]},
    ]
    write_json(snapshot_path, snapshot)
    assert main(["parecer", original["id"], "--veredito", "ALTA", "--texto", "Revisar | CLI\nno Windows"],
                Pipeline(local_repo)) == 0
    records, active = catalog.read_catalog(local_repo)
    opinion = records[original["id"]]["parecer"]
    assert opinion == {"data": catalog.now()[:10], "autor": "Claude", "texto": "Revisar | CLI\nno Windows",
                       "veredito": "ALTA"}
    assert active["technologies"][0]["parecer"] == opinion
    index = (local_repo / "catalogo/INDEX.md").read_text(encoding="utf-8")
    first = index.split("## Testar primeiro", 1)[1].split("\n## ", 1)[0]
    assert f"[{original['id']}](../tecnologias/{original['id']}.md)" in first
    assert "Prioridade manual | Alta (você)" in first
    assert r"ALTA — Revisar \| CLI no Windows" in first
    assert "TI-0100" not in first and "TI-0100" in index
    assert "TI-0102" not in index and "**Total** 3" in index


def test_backup_gera_indice_antes_do_git(local_repo, monkeypatch):
    index = local_repo / "catalogo/INDEX.md"

    def git(root, *args, **kwargs):
        assert "Superpowers" in index.read_text(encoding="utf-8")
        return b""

    monkeypatch.setattr(bot_ops, "git", git)
    assert not bot_ops.backup_catalog(local_repo, local_repo / "data", "2026-12-19")
