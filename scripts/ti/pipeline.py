import hashlib
import json
import os
import re
from pathlib import Path
from shutil import copyfile
from urllib.parse import urlsplit

from yt_dlp.utils import DownloadError

from . import catalog, ficha, media, roteador, triagem
from .nomes import Names
from .services import GitHubRepositoryNotFound, Ollama, github_metadata, github_search
from .storage import Store, exclusive, read_json, write_json, write_text


ROOT = Path(__file__).resolve().parents[2]
REPO_PART = re.compile(r"[A-Za-z0-9_.-]+\Z")


def work_dir(data, url):
    return data / "trabalho" / hashlib.sha256(url.encode()).hexdigest()


def download_video(url, work, cookies, recognize):
    try:
        metadata, captions = media.download(url, work, cookies)
    except DownloadError as error:
        if not media.instagram_post(url) or media.INSTAGRAM_NO_VIDEO.lower() not in str(error).lower():
            raise
        metadata = media.download_instagram_photos(url, work, cookies, recognize)
        captions = {"metodo": None, "idioma": None, "segmentos": []}
        write_json(work / "transcricao.json", captions)
    write_json(work / "legenda.json", captions)
    return metadata


def link_type(url):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise ValueError("Informe uma URL HTTP ou HTTPS válida, sem credenciais.")
    if parts.hostname not in {"github.com", "www.github.com"}:
        return {"tipo": "video"}
    names = parts.path.strip("/").split("/")[:2]
    if len(names) == 2:
        names[1] = names[1].removesuffix(".git")
    if len(names) != 2 or any(not REPO_PART.fullmatch(name) or name in {".", ".."} for name in names):
        raise ValueError("Informe o link de um repositório GitHub no formato github.com/dono/repositorio.")
    return {"tipo": "github", "dono": names[0], "repositorio": names[1]}


class Pipeline:
    def __init__(self, root=ROOT, ollama=None, evidence_root=None):
        self.root = root
        self.data = root / "data"
        self.evidence_root = Path(evidence_root or os.environ.get(
            "TI_EVIDENCIAS", root.with_name("Technology-Intelligence-Evidencias")
        ))
        self.ollama = ollama if ollama is not None else Ollama()
        self.store = Store(self.data / "ti.db")
        self.names = Names(root / "config")

    def acquire(self, url, work, source, cookies):
        if source["tipo"] == "github":
            metadata, readme = github_metadata(source["dono"], source["repositorio"])
            if readme is not None:
                write_text(work / "README.md", readme)
        else:
            metadata = download_video(url, work, cookies, self.ollama.ocr)
        metadata.update({"tipo": source["tipo"], "url_original": url})
        write_json(work / "metadados.json", metadata)
        return metadata

    def process(self, url, cookies=None, dry=False, *, route=False, reuse_text=False, on_stage=None, kind=None):
        url = url.strip()
        work = self.work_dir(url)
        with exclusive(work / ".lock"):
            stage = "tipo"

            def stage_changed(value):
                nonlocal stage
                stage = value
                self.store.progress(url, value)
                if on_stage is not None:
                    on_stage(value)

            self.store.start(url, work)
            try:
                result = self.stages(url, work, cookies, dry, stage_changed, route, reuse_text, kind=kind)
            except GitHubRepositoryNotFound:
                self.store.progress(url, stage, "CONCLUIDO")
                raise
            except Exception as error:
                status = "ERRO_FICHA" if isinstance(error, ficha.FichaInvalida) else "ERRO"
                self.store.progress(url, stage, status, f"{type(error).__name__}: {error}"[:4000])
                raise
            self.store.progress(url, "saida", "SECO" if dry else "CONCLUIDO")
            return result

    def work_dir(self, url):
        return work_dir(self.data, url)

    def move_to_inbox(self, url, kind, record):
        work = self.work_dir(url)
        metadata = work / "metadados.json"
        text = self.extracted_text(work)
        if not any(text.values()):
            text["descricao_catalogo"] = record.get("descricao")
        classification = {"tipo": kind, "motivo": "Classificação corrigida pelo usuário.",
                          "nomes": [record["nome_canonico"]]}
        source = read_json(metadata) if metadata.exists() else {}
        result = roteador.store_item(self.data, work, None if source.get("tipo") == "imagem" else url,
                                     source, text, classification)
        return result["item"], roteador.correct(self.data / "caixa_entrada", result["item"], kind)

    @staticmethod
    def extracted_text(work):
        paths = {key: work / filename for key, filename in (
            ("readme", "README.md"), ("transcricao", "transcricao.json"), ("ocr", "ocr.json"),
        )}
        return {
            key: (path.read_text(encoding="utf-8") if key == "readme" else read_json(path)) if path.exists() else None
            for key, path in paths.items()
        }

    def stages(self, url, work, cookies, dry, stage_changed, route=False, reuse_text=False, kind=None):
        if kind is not None and kind not in roteador.TIPOS:
            raise ValueError(f"Tipo escolhido inválido: {kind!r}.")
        chosen = route and kind is not None
        result_path = work / "resultado.json"
        previous = read_json(result_path) if not chosen and not dry and result_path.exists() else None
        if previous and previous.get("formato") == ficha.FORMAT_VERSION:
            return previous
        stage_changed("tipo")
        type_path = work / "tipo.json"
        if not type_path.exists():
            write_json(type_path, link_type(url))
        source = read_json(type_path)
        is_image = source["tipo"] == "imagem"
        source_url = None if is_image else url

        stage_changed("metadados")
        metadata_path = work / "metadados.json"
        metadata = (read_json(metadata_path) if reuse_text or metadata_path.exists()
                    else self.acquire(url, work, source, cookies))

        stage_changed("texto")
        if source["tipo"] == "video" and not reuse_text and metadata.get("midia") != media.INSTAGRAM_PHOTOS:
            media.extract_text(work, metadata, self.ollama.ocr)
        elif source["tipo"] == "github" and not reuse_text:
            if not (work / "transcricao.json").exists():
                write_json(work / "transcricao.json", {"metodo": None, "idioma": None, "segmentos": []})
            if not (work / "ocr.json").exists():
                write_json(work / "ocr.json", [])

        source_text = self.extracted_text(work)
        transcript = source_text["transcricao"]
        normalized = {**transcript, "segmentos": [
            {**segment, "texto": self.names.normalize(segment["texto"])} for segment in transcript["segmentos"]
        ]}
        write_json(work / "transcricao-normalizada.json", normalized)
        source_evidence = ficha.source_evidence(
            metadata, source_text["readme"], normalized["segmentos"], source_text["ocr"],
        )
        if route and not previous:
            stage_changed("classificacao")
            classification_path = work / "classificacao.json"
            if chosen:
                write_json(classification_path, {"tipo": kind, "motivo": "Escolhido por quem enviou.", "nomes": []})
            elif not classification_path.exists():
                write_json(classification_path, roteador.classify(self.ollama, source_evidence, (metadata or {}).get("description")))
            classification = read_json(classification_path)
            if is_image and not chosen:
                ocr_text = "\n".join(entry["texto"] for entry in source_text["ocr"])
                words = re.findall(r"\b[^\W\d_][^\W_]*\b", ocr_text)
                if len(words) < 15 and not any(
                    name.strip() and name.casefold() in source_evidence["transcricao"].casefold()
                    for name in classification["nomes"]
                ):
                    return {"ilegivel": True}
            if classification["tipo"] != "TECNOLOGIA":
                stage_changed("caixa_entrada")
                return roteador.store_item(self.data, work, source_url, metadata, source_text, classification)

        stage_changed("ficha")
        ficha_path = work / "ficha.json"
        evidence_key = hashlib.sha256(json.dumps(source_evidence, sort_keys=True).encode()).hexdigest()
        drafted = read_json(ficha_path) if ficha_path.exists() else {}
        if (drafted.get("formato"), drafted.get("hash_evidencias")) != (ficha.FORMAT_VERSION, evidence_key):
            result, model = ficha.generate(self.ollama, metadata, source_evidence, self.names)
            drafted = {"ficha": result, "modelo": model, "formato": ficha.FORMAT_VERSION,
                       "hash_evidencias": evidence_key}
            write_json(ficha_path, drafted)
        context = read_json(self.root / "config/contexto.json")

        with exclusive(self.data / "publicacao.lock"):
            stage_changed("duplicata")
            records, active = catalog.read_catalog(self.root)
            draft = dict(drafted["ficha"])
            draft["nome_canonico"] = self.names.canonical(draft["nome_canonico"])
            if draft.get("nomes_alternativos"):
                draft["nomes_alternativos"] = list(dict.fromkeys(
                    self.names.normalize(name) for name in draft["nomes_alternativos"]
                ))
            entries = [] if source["tipo"] == "github" else self.cited_entries(draft)
            draft["citadas"] = [entry["nome_canonico"] for entry in entries]
            draft.pop("citadas_da_legenda", None)
            match, decision = self.duplicate(url, records, draft, dry, source_url, previous=previous)
            existing = records.get(decision["id"])
            data = catalog.merge(draft, existing)
            data["nome_canonico"] = self.names.canonical(data["nome_canonico"])
            self.add_candidates(data)

            stage_changed("triagem")
            assessment = triagem.evaluate(self.ollama, context, data, source_evidence, match, existing)
            new_detail = assessment.pop("novo_no_video", None)
            manual = (existing or {}).get("triagem") or {}
            if manual.get("decidido_por") == "Heitor":
                assessment["triagem"] = triagem.manual_decision(assessment["triagem"], manual["decisao"])
            data.update(assessment)
            write_json(work / ("duplicata-seco.json" if dry else "duplicata.json"), decision)

            stage_changed("saida")
            dest = work / "evidencias" if dry else self.evidence_root / decision["data"] / decision["id"] / work.name
            evidence = self.write_evidence(work, dest, metadata, drafted["modelo"])
            record = catalog.make_record(data, existing, decision, metadata, evidence, source_url)
            records[record["id"]] = record
            cited, unpublished, cited_records = self.prepare_citations(
                entries, record["id"], records, metadata, evidence, url, dry,
            )
            self.update_citation_names(record, existing, cited, unpublished)
            template = (self.root / "templates/TECNOLOGIA.md").read_text(encoding="utf-8-sig")
            markdown = catalog.render(template, record)
            write_json(work / "ficha-final.json", record)
            write_text(work / "ficha-final.md", markdown)
            if not dry:
                catalog.publish(self.root, active, record, markdown)
                for cited_record in cited_records:
                    catalog.publish(self.root, active, cited_record, catalog.render(template, cited_record))
            if not new_detail or " ".join(new_detail.split()).casefold() == " ".join(
                (record.get("descricao") or "").split()
            ).casefold():
                draft_detail = draft.get("descricao") or ""
                new_detail = (draft_detail if draft_detail != record["descricao"] else
                              "Fonte adicional para a tecnologia catalogada.")
            result = {"ficha": record, "novo": bool(decision["novo"]), "citadas": cited,
                      "novo_no_video": new_detail, "formato": ficha.FORMAT_VERSION}
            write_json(work / ("resultado-seco.json" if dry else result_path.name), result)
            return result

    def duplicate(self, key, records, draft, dry, source_url=None, *, exclude=(), cited=False, previous=None):
        reservation = self.store.publication(key) if not dry else None
        republishing = (previous and reservation and previous["ficha"]["id"] == reservation["id"]
                        and reservation["id"] in records)
        avoided = (*exclude, reservation["id"]) if reservation and reservation["novo"] and not republishing else exclude
        match = catalog.decide(self.store, self.ollama, records, draft, source_url, exclude=avoided, cited=cited,
                               identity=self.names.identity)
        decision = {**match, **(reservation or {})}
        if republishing:
            decision.update(id=previous["ficha"]["id"], novo=False)
        if not dry and reservation is None:
            self.store.reserve(key, decision)
        return match, decision

    @staticmethod
    def add_candidates(record):
        raw = record.get("repositorio_oficial")
        record["repositorio_oficial"] = ficha.official_url(raw)
        if raw is not None and not record["repositorio_oficial"]:
            record["repositorios_candidatos"] = None
        if not record.get("repositorio_oficial") and not record.get("repositorios_candidatos"):
            record["repositorios_candidatos"] = github_search(record["nome_canonico"])

    def cited_entries(self, draft):
        main_names = [draft["nome_canonico"], *(draft.get("nomes_alternativos") or [])]
        entries = []
        for field in ("citadas_da_legenda", "citadas"):
            for citation in draft.get(field) or []:
                name = self.names.canonical(citation["nome"])
                if any(self.names.same_citation(name, main) for main in main_names):
                    continue
                prior = next((entry for entry in entries if self.names.same_citation(name, entry["nome_canonico"])), None)
                if prior is not None:
                    prior["comparada_ou_recomendada"] = bool(
                        prior.get("comparada_ou_recomendada") or citation.get("comparada_ou_recomendada")
                    )
                    prior["repositorio_oficial"] = prior.get("repositorio_oficial") or citation.get("repositorio_oficial")
                    continue
                entries.append({**citation, "nome_canonico": name,
                                "descricao": (citation["descricao"] or f"{name} é citado na fonte.")[:400]})
        return entries

    def update_citation_names(self, record, existing, cited, unpublished):
        new = [item["nome"] for item in cited]
        previous = (existing or {}).get("citadas") or []
        record["citadas"] = list(dict.fromkeys([
            *(name for name in previous if not any(self.names.same_citation(name, item) for item in new)), *new,
        ]))
        pending = (*(record.get("citadas_nao_catalogadas") or []), *unpublished)
        record["citadas_nao_catalogadas"] = list(dict.fromkeys(
            name for name in pending if not any(self.names.same_citation(name, item) for item in record["citadas"])
        ))

    def reprocess_citations(self, url, caption_entries):
        work = self.work_dir(url)
        with exclusive(work / ".lock"), exclusive(self.data / "publicacao.lock"):
            metadata = read_json(work / "metadados.json")
            if metadata["tipo"] == "github":
                return []
            previous = read_json(work / "resultado.json")
            draft = read_json(work / "ficha.json")["ficha"]
            original = previous["ficha"]
            evidence = next(item for item in original["evidencias"]
                            if Path(item.get("caminho") or "").parent.name == work.name)
            records, active = catalog.read_catalog(self.root)
            record = records[original["id"]]
            entries = self.cited_entries({**draft, "nome_canonico": record["nome_canonico"],
                                          "citadas_da_legenda": caption_entries})
            cited, pending, changed = self.prepare_citations(entries, record["id"], records, metadata, evidence, url, False)
            self.update_citation_names(record, record, cited, pending)
            template = (self.root / "templates/TECNOLOGIA.md").read_text(encoding="utf-8-sig")
            for item in [record, *changed]:
                catalog.publish(self.root, active, item, catalog.render(template, item))
            write_json(work / "resultado.json", {**previous, "ficha": record, "citadas": cited})
            return cited

    def prepare_citations(self, entries, main_id, records, metadata, evidence, url, dry):
        summaries = []
        unpublished = []
        changed = []
        for citation in entries:
            name = citation["nome_canonico"]
            identity = self.names.identity(name)
            if citation["tipo"] != "FERRAMENTA" or identity in self.names.ignored:
                unpublished.append(name)
                continue
            entry = {"nome_canonico": name, "descricao": citation["descricao"],
                     "repositorio_oficial": ficha.official_url(citation.get("repositorio_oficial"))}
            key = f"{url}\0{identity}"
            reservation = self.store.publication(key) if not dry else None
            avoid = (main_id, reservation["id"]) if reservation and reservation["novo"] else (main_id,)
            match = catalog.decide(self.store, self.ollama, records, entry, exclude=avoid, cited=True,
                                   identity=self.names.identity)
            decision = {**match, **(reservation or {})}
            existing = records.get(decision["id"])
            while existing and existing.get("mesclado_em"):
                existing = records[existing["mesclado_em"]]
                decision.update(id=existing["id"], novo=False)
            data = existing or entry
            if existing is None:
                self.add_candidates(data)
                compatible = any(self.names.compatible(name, urlsplit(candidate["url"]).path.rstrip("/").rsplit("/", 1)[-1])
                                 for candidate in data.get("repositorios_candidatos") or [])
                verified = data["repositorio_oficial"] or compatible or citation["comparada_ou_recomendada"]
                if not verified and reservation is None:
                    unpublished.append(name)
                    continue
                data["triagem"] = {"decisao": "A_TRIAR"}
            if not dry and reservation is None:
                self.store.reserve(key, decision)
            source_url = None if metadata["tipo"] == "imagem" else url
            record = catalog.make_record(data, existing, decision, metadata, evidence, source_url, cited=True)
            if existing is not None:
                record = {**existing, "fontes": record["fontes"]}
            changed.append(record)
            records[record["id"]] = record
            summaries.append({"nome": name, "id": record["id"], "novo": bool(decision["novo"])})
        return summaries, unpublished, changed

    def attach_images(self, record_id, image_jobs):
        with exclusive(self.data / "publicacao.lock"):
            records, active = catalog.read_catalog(self.root)
            record = records[record_id]
            while record.get("mesclado_em"):
                record = records[record["mesclado_em"]]
            entries = record.setdefault("evidencias", [])
            for key in image_jobs:
                work = self.work_dir(key)
                dest = self.evidence_root / record["data_identificacao"] / record["id"] / work.name
                evidence = self.write_evidence(work, dest, read_json(work / "metadados.json"), None)
                if not any(entry.get("caminho") == evidence["caminho"] for entry in entries):
                    entries.append(evidence)
            template = (self.root / "templates/TECNOLOGIA.md").read_text(encoding="utf-8-sig")
            catalog.publish(self.root, active, record, catalog.render(template, record))
            return record

    def attach_inbox_images(self, item, image_jobs):
        with exclusive(self.data / "publicacao.lock"):
            path = next((self.data / "caixa_entrada").glob(f"*/{item}.json"))
            record = read_json(path)
            entries = record.setdefault("evidencias", [])
            for key in image_jobs:
                work = self.work_dir(key)
                dest = self.evidence_root / item[:10] / "caixa_entrada" / item / work.name
                evidence = self.write_evidence(work, dest, read_json(work / "metadados.json"), None)
                if not any(entry.get("caminho") == evidence["caminho"] for entry in entries):
                    entries.append(evidence)
            write_json(path, record)

    @staticmethod
    def write_evidence(work, dest, metadata, model):
        for filename in ("transcricao.json", "transcricao-normalizada.json", "ocr.json", "README.md"):
            path = work / filename
            if path.exists():
                write_text(dest / filename, path.read_text(encoding="utf-8"))
        write_json(dest / "metadados.json", {**metadata, "modelo_ficha": model})
        if metadata["tipo"] == "imagem":
            paths = []
            for image in metadata["imagens"]:
                target = dest / image["arquivo"]
                pending = target.with_suffix(".part")
                try:
                    copyfile(work / target.name, pending)
                    pending.replace(target)
                finally:
                    pending.unlink(missing_ok=True)
                paths.append(str(target))
            return {"tipo": "imagem", "descricao": "Imagem do Telegram com OCR, descrição e legenda.",
                    "caminho": paths[0], "imagens": paths, "metadados": str(dest / "metadados.json")}
        audio = work / "audio.opus"
        if audio.is_file():
            pending = dest / "audio-parcial.opus"
            try:
                copyfile(audio, pending)
                pending.replace(dest / audio.name)
            finally:
                pending.unlink(missing_ok=True)
        evidence_path = str(dest / "metadados.json")
        if metadata["tipo"] == "github":
            return {"tipo": "api_github", "descricao": "Metadados públicos e README, quando disponível.",
                    "caminho": evidence_path}
        if metadata.get("midia") == media.INSTAGRAM_PHOTOS:
            return {"tipo": "post_instagram", "descricao": "Legenda do post e OCR das fotos.",
                    "caminho": evidence_path}
        return {"tipo": "analise_video", "descricao": "Transcrição com tempos, OCR e metadados do vídeo.",
                "caminho": evidence_path, "sha256_video": metadata["sha256_video"],
                **({"audio": str(dest / audio.name)} if audio.is_file() else {})}
