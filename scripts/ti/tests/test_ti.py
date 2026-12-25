import json
import math
import os
from pathlib import Path

import pytest
import requests

from ti import catalog, ficha, media, triagem
from ti.__main__ import main
from ti.pipeline import ROOT, Pipeline, link_type
from ti.storage import Store, read_json, write_json


GITHUB = "https://github.com/obra/superpowers"
VIDEO = "https://www.instagram.com/reel/abc/?fqnt=example"
SECOND_VIDEO = "https://www.youtube.com/watch?v=other"
SOURCE = {"nome_canonico": "Ferramenta demonstrada", "descricao": "Organiza material de referência."}
ASSESSMENT = {
    "categoria": "Skills e plugins", "aplicabilidade_projetos": ["Technology-Intelligence"],
    "criterios": {key: {"nota": note, "frase": f"Frase de {key}."}
                  for key, note in zip(triagem.CRITERIA, (2, 2, 3, 1, 0))},
}


def cue(words):
    return [{"inicio_s": 0, "fim_s": 3.2, "texto": " ".join(f"texto{i}" for i in range(words))}]


def github(*args):
    return {"repositorio": "obra/superpowers", "url": GITHUB, "licenca": "MIT"}, "# README"


class StubOllama:
    def __init__(self, replies=(), similarity=0.0, assessments=()):
        self.replies = iter(replies)
        self.assessments = iter(assessments)
        self.similarity = similarity
        self.models = []
        self.assessment_prompts = []
        self.embed_calls = 0
        self.ocr_calls = []

    def ficha(self, model, prompt):
        if prompt.startswith("Atribua notas de triagem"):
            self.assessment_prompts.append(prompt)
            return next(self.assessments, json.dumps(ASSESSMENT))
        self.models.append(model)
        return next(self.replies, json.dumps(SOURCE))

    def embed(self, model, texts):
        assert model == ficha.EMBEDDING
        self.embed_calls += 1
        return [
            [self.similarity, math.sqrt(1 - self.similarity ** 2)] if "Nome canônico: Superpowers\n" in text else [1, 0]
            for text in texts
        ]

    def ocr(self, path):
        self.ocr_calls.append(path.name)
        return "TEXTO NA TELA\n" if len(self.ocr_calls) == 1 else "Texto na tela\nNova linha"


@pytest.fixture(autouse=True)
def prevent_external_calls(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("A suíte unitária deve simular os serviços externos.")

    monkeypatch.setattr(requests.Session, "request", blocked)
    monkeypatch.setattr(media, "download", blocked)
    monkeypatch.setattr(media, "run", blocked)
    monkeypatch.setattr("ti.pipeline.github_search", lambda name: [])
    monkeypatch.setattr("ti.pipeline.github_metadata", github)


@pytest.fixture
def local_repo(tmp_path):
    root = tmp_path / "repo"
    if os.name == "nt":
        root = Path("\\\\?\\" + str(root))
    snapshot = ROOT / "catalogo/snapshots/v0.3.0/catalogo.json"
    existing = read_json(snapshot)["registros"][0]
    existing["repositorio_oficial"] = "https://example.test/superpowers"
    write_json(root / "catalogo/snapshots/v0.3.0/catalogo.json", {"registros": [existing]})
    write_json(root / "catalogo/tecnologias.json", {"technologies": [], "updated_at": None})
    (root / "tecnologias").mkdir()
    (root / "templates").mkdir()
    template = ROOT / "templates/TECNOLOGIA.md"
    (root / "templates/TECNOLOGIA.md").write_bytes(template.read_bytes())
    write_json(root / "config/contexto.json", read_json(ROOT / "config/contexto.json"))
    return root


def workdir(pipeline, url):
    with pipeline.store.connect() as db:
        row = dict(db.execute("SELECT * FROM fila WHERE url=?", (url,)).fetchone())
    return Path(row["trabalho"]), row


def cache_video_text(pipeline, url, description=""):
    work = pipeline.work_dir(url)
    write_json(work / "metadados.json", {"tipo": "video", "title": "Demonstração",
                                        "description": description, "sha256_video": "a" * 64})
    write_json(work / "transcricao.json", {"segmentos": []})
    write_json(work / "ocr.json", [])


@pytest.mark.parametrize(("url", "expected"), [
    (GITHUB, {"tipo": "github", "dono": "obra", "repositorio": "superpowers"}),
    (GITHUB + ".git/", {"tipo": "github", "dono": "obra", "repositorio": "superpowers"}),
    (GITHUB + "/issues/12", {"tipo": "github", "dono": "obra", "repositorio": "superpowers"}),
    (VIDEO, {"tipo": "video"}), (SECOND_VIDEO, {"tipo": "video"}),
    ("https://github.com.example.org/x/y", {"tipo": "video"}),
])
def test_tipo(url, expected):
    assert link_type(url) == expected


@pytest.mark.parametrize("url", ["file:///test", "https://github.com/obra", "https://user@github.com/obra/superpowers"])
def test_tipo_invalido(url):
    with pytest.raises(ValueError):
        link_type(url)


def test_legendas_preservam_tempos_e_priorizam_trilha_manual():
    text = "WEBVTT\n\n00:01.100 --> 00:03.200 align:start\n<b>Olá</b>\n\n00:03.200 --> 00:05.000\nOlá\nmundo\n"
    assert media.timed_captions(text) == [
        {"inicio_s": 1.1, "fim_s": 3.2, "texto": "Olá"},
        {"inicio_s": 3.2, "fim_s": 5.0, "texto": "mundo"},
    ]
    file = {"url": "https://example.test/a.vtt", "ext": "vtt"}
    translated = {**file, "url": file["url"] + "?tlang=pt"}
    assert list(media.caption_tracks({
        "subtitles": {"es": [file]}, "automatic_captions": {"pt": [translated], "en-orig": [file]},
    })) == [("es", file), ("en-orig", file)]


@pytest.mark.parametrize(("captions", "words", "expected"), [(60, 80, []), (0, 60, ["whisper"]),
                                                             (0, 59, ["whisper", "ocr"]), (3, 85, ["ocr"])])
def test_escolhe_legenda_whisper_e_ocr(tmp_path, monkeypatch, captions, words, expected):
    calls = []
    video = tmp_path / "video.mp4"
    video.write_bytes(b"video")
    (tmp_path / "audio.wav").write_bytes(b"audio")
    write_json(tmp_path / "legenda.json", {"metodo": "legenda" if captions else None,
                                         "idioma": None, "segmentos": cue(captions) if captions else []})

    def transcribe(path, work):
        calls.append("whisper")
        return cue(words)

    def ocr(path, work, recognize):
        calls.append("ocr")
        return [{"tempo_aprox_s": 0, "texto": "Tela"}]

    monkeypatch.setattr(media, "transcribe", transcribe)
    monkeypatch.setattr(media, "ocr_frames", ocr)
    monkeypatch.setattr(media, "save_audio", lambda *args: None)
    media.extract_text(tmp_path, {"arquivo_video": video.name}, None)
    assert calls == expected
    assert read_json(tmp_path / "transcricao.json")["segmentos"] == cue(captions or words)
    assert bool(read_json(tmp_path / "ocr.json")) == ("ocr" in expected)
    assert not video.exists() and not (tmp_path / "audio.wav").exists()


def test_ocr_retoma_quadros_deduplica_linhas_e_limita_ffmpeg(tmp_path, monkeypatch):
    calls = []

    def ffmpeg(args):
        calls.append(args)
        assert args[args.index("-frames:v") + 1] == "40"
        for index in (1, 2):
            Path(args[-1].replace("%03d", f"{index:03d}")).touch()

    stub = StubOllama()

    def interrupted(path):
        if path.name == "quadro-002.png":
            raise RuntimeError("Ollama indisponível")
        return stub.ocr(path)

    monkeypatch.setattr(media, "run", ffmpeg)
    with pytest.raises(RuntimeError, match="indisponível"):
        media.ocr_frames(tmp_path / "video.mp4", tmp_path, interrupted)
    assert media.ocr_frames(tmp_path / "video.mp4", tmp_path, stub.ocr) == [
        {"tempo_aprox_s": 0, "texto": "TEXTO NA TELA"}, {"tempo_aprox_s": 3, "texto": "Nova linha"},
    ]
    assert len(calls) == 1 and stub.ocr_calls == ["quadro-001.png", "quadro-002.png"]


@pytest.mark.parametrize("response", [
    '```json\n{}\n```', '{"nome_canonico":"A","nome_canonico":"B"}', '{"a": NaN}',
    '{"a": 1e500}', '{"nome_canonico": "A"}', 'null',
    json.dumps({**SOURCE, "descricao": "\ud800"}),
    json.dumps({**SOURCE, "triagem": {"decisao": "P1", "motivo": "Teste"}}),
    json.dumps({**SOURCE, "compatibilidade": {"Windows": True}}),
])
def test_validacao_estrita(response):
    with pytest.raises(ValueError):
        ficha.validate(response)


@pytest.mark.parametrize(("responses", "models", "succeeds"), [
    (["{}", json.dumps(SOURCE)], [ficha.PRIMARY] * 2, True),
    (["{}", "[]", json.dumps(SOURCE)], [ficha.PRIMARY, ficha.PRIMARY, ficha.FALLBACK], True),
    (["{}", "[]", "null"], [ficha.PRIMARY, ficha.PRIMARY, ficha.FALLBACK], False),
])
def test_ficha_refaz_troca_modelo_e_registra_erro(local_repo, responses, models, succeeds):
    stub = StubOllama(responses)
    pipeline = Pipeline(local_repo, stub)
    if succeeds:
        result = pipeline.process(GITHUB, dry=True)
        assert result["ficha"]["licenca"] == "MIT" and result["ficha"]["custos"] is None
        work, row = workdir(pipeline, GITHUB)
        assert read_json(work / "ficha.json")["modelo"] == models[-1] and row["estado"] == "SECO"
    else:
        with pytest.raises(ficha.FichaInvalida):
            pipeline.process(GITHUB, dry=True)
        work, row = workdir(pipeline, GITHUB)
        assert row["estado"] == "ERRO_FICHA" and row["etapa"] == "ficha"
        assert not (work / "ficha.json").exists()
    assert stub.models == models


def test_ficha_refaz_com_versao_explicita_na_fonte():
    invented = {**SOURCE, "nome_canonico": "GPT-4"}
    grounded = {**SOURCE, "nome_canonico": "GPT-6.3"}
    stub = StubOllama([json.dumps(invented), json.dumps(grounded)])
    metadata = {"tipo": "video", "description": "Demonstração do GPT-6.3"}
    result, _ = ficha.generate(stub, metadata, ficha.source_evidence(metadata, None, [], []))
    assert result["nome_canonico"] == "GPT-6.3" and stub.models == [ficha.PRIMARY, ficha.PRIMARY]


@pytest.mark.parametrize(("score", "record_id", "new"), [(0.85, "TI-0001", False), (0.8499, "TI-0002", True)])
def test_duplicata_limiar_sequencial_e_cache(local_repo, score, record_id, new):
    model = StubOllama(similarity=score)
    pipeline = Pipeline(local_repo, model)
    record = pipeline.process(GITHUB, dry=True)
    assert record["ficha"]["id"] == record_id and record["novo"] == new
    assert model.embed_calls == 1
    pipeline.process(GITHUB, dry=True)
    assert model.embed_calls == 1


def test_seco_cli_nao_grava_catalogo_e_reaproveita_trabalho(local_repo, capsys):
    active = local_repo / "catalogo/tecnologias.json"
    snapshot = local_repo / "catalogo/snapshots/v0.3.0/catalogo.json"
    original_active, original_snapshot = active.read_bytes(), snapshot.read_bytes()
    stub = StubOllama(similarity=1)
    pipeline = Pipeline(local_repo, stub)
    assert main(["processar", GITHUB, "--seco"], pipeline) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3
    assert list((local_repo / "tecnologias").iterdir()) == []
    assert active.read_bytes() == original_active and snapshot.read_bytes() == original_snapshot
    assert not pipeline.evidence_root.exists()
    work, row = workdir(pipeline, GITHUB)
    assert (work / "ficha-final.md").is_file() and row["finalizado_em"]
    assert main(["processar", GITHUB], pipeline) == 0
    record = read_json(local_repo / "tecnologias/TI-0001.json")
    assert record["nome_canonico"] == "Superpowers"
    assert record["status"] == "IDENTIFICADO"
    assert len(record["fontes"]) == 2 and len(record["evidencias"]) == 2
    assert Path(record["evidencias"][-1]["caminho"]).exists()
    assert snapshot.read_bytes() == original_snapshot
    assert read_json(active)["technologies"] == [record]
    assert stub.models == [ficha.PRIMARY]


def test_retoma_ocr_sem_baixar_nem_transcrever_de_novo(local_repo, monkeypatch):
    calls = []

    def download(url, work, cookies):
        calls.append(("download", cookies))
        video = work / "video.mp4"
        video.write_bytes(b"video")
        return {"arquivo_video": video.name, "sha256_video": media.file_sha256(video)}, {"segmentos": []}

    def transcribe(video, work):
        calls.append(("whisper",))
        return cue(4)

    def ocr(*args):
        calls.append(("ocr",))
        if calls.count(("ocr",)) == 1:
            raise RuntimeError("Falha temporária")
        return []

    monkeypatch.setattr(media, "download", download)
    monkeypatch.setattr(media, "transcribe", transcribe)
    monkeypatch.setattr(media, "ocr_frames", ocr)
    monkeypatch.setattr(media, "save_audio", lambda *args: None)
    cookies = local_repo / "cookies.txt"
    pipeline = Pipeline(local_repo, StubOllama())
    with pytest.raises(RuntimeError, match="temporária"):
        pipeline.process(VIDEO, cookies, dry=True)
    work, row = workdir(pipeline, VIDEO)
    assert row["estado"] == "ERRO" and row["etapa"] == "texto" and row["erro"]
    assert (work / "video.mp4").is_file()
    pipeline.process(VIDEO, dry=True)
    _, row = workdir(pipeline, VIDEO)
    assert row["estado"] == "SECO" and row["erro"] is None and row["tentativas"] == 2
    assert calls == [("download", cookies), ("whisper",), ("ocr",), ("ocr",)]
    assert not (work / "video.mp4").exists()


def test_retoma_publicacao_sem_duplicar_fontes_ou_evidencias(local_repo, monkeypatch):
    original = catalog.write_json

    def interrupted(path, data):
        if path.name == "tecnologias.json":
            raise OSError("Catálogo temporariamente indisponível")
        original(path, data)

    pipeline = Pipeline(local_repo, StubOllama())
    monkeypatch.setattr(catalog, "write_json", interrupted)
    with pytest.raises(OSError):
        pipeline.process(GITHUB)
    assert (local_repo / "tecnologias/TI-0002.json").is_file()
    monkeypatch.setattr(catalog, "write_json", original)
    result = pipeline.process(GITHUB)
    assert result["novo"] and result["ficha"]["id"] == "TI-0002"
    assert len(result["ficha"]["fontes"]) == len(result["ficha"]["evidencias"]) == 1
    assert read_json(local_repo / "catalogo/tecnologias.json")["technologies"] == [result["ficha"]]


@pytest.mark.parametrize(("source_url", "draft_link", "existing_links"), [
    ("https://WWW.GITHUB.COM/obra/superpowers.git/?UTM_SOURCE=test", None, {"repositorio_oficial": GITHUB}),
    ("https://example.test/video", "https://github.com/obra/superpowers/",
     {"fontes": [{"url": "https://www.github.com/obra/superpowers.git?fbclid=abc"}]}),
    ("https://www.instagram.com/reel/EXEMPLO0001/?avpt=abc", None,
     {"fontes": [{"url": "https://instagram.com/reel/EXEMPLO0001"}]}),
])
def test_mesmo_link_precede_embedding(tmp_path, source_url, draft_link, existing_links):
    store = Store(tmp_path / "ti.db")
    stub = StubOllama()
    records = {"TI-0010": {"nome_canonico": "Registro", **existing_links}}
    draft = {**SOURCE, "repositorio_oficial": draft_link}
    result = catalog.decide(store, stub, records, draft, source_url)
    assert (result["id"], result["novo"], result["similaridade"], result["motivo"]) == (
        "TI-0010", False, 1.0, "mesmo link",
    )
    assert stub.embed_calls == 0


def test_links_de_videos_diferentes_preservam_parametro_v(tmp_path):
    store = Store(tmp_path / "ti.db")
    stub = StubOllama()
    records = {"TI-0001": {"nome_canonico": "Superpowers", "fontes": [{"url": SECOND_VIDEO}]}}
    result = catalog.decide(store, stub, records, SOURCE, "https://youtube.com/watch?v=new&utm_source=test")
    assert result["novo"] and stub.embed_calls == 1


@pytest.mark.parametrize(("fit", "verification", "risk", "decision", "reason"), [
    (3, 3, 2, "BAIXA_PRIORIDADE", "risco"),
    (0, 0, 3, "BAIXA_PRIORIDADE", "risco"),
    (1, 0, 1, "BAIXA_PRIORIDADE", "verificavel"),
    (2, 0, 1, "GUARDAR", "verificavel"),
    (1, 1, 1, "GUARDAR", "encaixe"),
    (1, 2, 0, "GUARDAR", "encaixe"),
    (2, 1, 0, "GUARDAR", "verificavel"),
    (2, 2, 1, "EXPLORAR", "encaixe"),
    (3, 3, 0, "EXPLORAR", "encaixe"),
])
def test_fronteiras_da_decisao(fit, verification, risk, decision, reason):
    criteria = {key: {"nota": note, "frase": key}
                for key, note in zip(triagem.CRITERIA, (fit, verification, 0, 0, risk))}
    assert triagem.decide(criteria) == {"decisao": decision, "motivo": reason, "criterios": criteria}


@pytest.mark.parametrize(("field", "invalid"), [
    ("categoria", "Outra categoria"), ("categoria", None),
    ("aplicabilidade_projetos", ["Projeto inexistente"]),
    ("criterios", {**ASSESSMENT["criterios"], "risco": {"nota": 4, "frase": "Fora da escala."}}),
    ("criterios", {**ASSESSMENT["criterios"], "risco": {"nota": True, "frase": "Tipo errado."}}),
])
def test_triagem_refaz_resposta_invalida(local_repo, field, invalid):
    stub = StubOllama(assessments=[json.dumps({**ASSESSMENT, field: invalid}), json.dumps(ASSESSMENT)])
    result = Pipeline(local_repo, stub).process(GITHUB, dry=True)["ficha"]
    assert len(stub.assessment_prompts) == 2
    assert "A resposta anterior foi rejeitada" in stub.assessment_prompts[1]
    assert result["categoria"] == ASSESSMENT["categoria"]
    assert result["aplicabilidade_projetos"] == ASSESSMENT["aplicabilidade_projetos"]
    assert result["triagem"]["decisao"] == "EXPLORAR"


def test_triagem_recebe_cinco_registros_mais_proximos(local_repo, monkeypatch):
    records = {f"TI-{number:04d}": {"nome_canonico": f"Nome {number}", "descricao": f"Descrição {number}"}
               for number in range(1, 8)}
    scores = (0.2, 0.1, 0.3, 0.5, 0.65, 0.7, 0.4)
    vectors = [[score, math.sqrt(1 - score ** 2)] for score in scores]
    monkeypatch.setattr(catalog, "embeddings", lambda *_: [[1, 0], *vectors])
    monkeypatch.setattr(catalog, "read_catalog", lambda _: (records, {}))
    stub = StubOllama()
    Pipeline(local_repo, stub).process(GITHUB, dry=True)
    comparison = stub.assessment_prompts[0].split("Comparação com o catálogo: ")[1].splitlines()[0]
    neighbors = json.loads(comparison)["registros_proximos"]
    assert [item["id"] for item in neighbors] == ["TI-0006", "TI-0005", "TI-0004", "TI-0007", "TI-0003"]


def test_triagem_refaz_novidade_quando_link_ja_esta_catalogado(local_repo, monkeypatch):
    existing = read_json(ROOT / "catalogo/snapshots/v0.3.0/catalogo.json")["registros"][0]
    monkeypatch.setattr(catalog, "read_catalog", lambda _: ({"TI-0001": existing}, {}))
    corrected = {**ASSESSMENT, "criterios": {
        **ASSESSMENT["criterios"], "novidade": {"nota": 0, "frase": "O link já consta no catálogo."},
    }}
    stub = StubOllama(assessments=[json.dumps(ASSESSMENT), json.dumps(corrected)])
    result = Pipeline(local_repo, stub).process(GITHUB, dry=True)
    assert not result["novo"] and stub.embed_calls == 0
    assert "já foi catalogada com o mesmo link" in stub.assessment_prompts[1]
    assert result["ficha"]["triagem"]["criterios"]["novidade"]["nota"] == 0


def test_whisper_recebe_termos_do_glossario(tmp_path, monkeypatch):
    glossary = tmp_path / "glossario.txt"
    glossary.write_text("Claude\n\nClaude Code\n Codex \n", encoding="utf-8")
    monkeypatch.setattr(media, "GLOSSARY", glossary)
    calls = []

    def run(args):
        calls.append(args)
        if args[0] == "ffprobe":
            return '{"streams": [{"index": 0}]}'
        return ""

    monkeypatch.setattr(media, "run", run)
    media.transcribe(tmp_path / "video.mp4", tmp_path)
    whisper_args = calls[-1]
    assert whisper_args[whisper_args.index("--initial_prompt") + 1] == "Claude, Claude Code, Codex"
