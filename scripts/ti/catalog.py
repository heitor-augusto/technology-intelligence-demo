import hashlib
import math
import re
from collections import Counter, defaultdict
from string import Template
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from .ficha import EMBEDDING, official_url
from .nomes import key as name_key
from .storage import exclusive, now, read_json, write_json, write_text
from .triagem import PRIORITIES, decision_label


ID = re.compile(r"TI-(\d{4,})\Z")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
GITHUB_REPO = re.compile(r"/[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+(?=/|$)")
SNAPSHOT = "catalogo/snapshots/v0.3.0/catalogo"
VEREDICTS = ("ALTA", "MEDIA", "BAIXA")
THRESHOLD = 0.85
TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "igsh", "igshid", "mc_cid", "mc_eid", "ttclid",
}
SITE_TRACKING = {
    "instagram.com": {"avpt", "cnvx", "evlk", "fqnt", "hvrq", "lqvp"},
    "youtube.com": {"si"},
    "youtu.be": {"si"},
}


def read_catalog(root):
    snapshot = read_json(root / (SNAPSHOT + ".json"))
    active = read_json(root / "catalogo/tecnologias.json")
    records = {record["id"]: record for record in snapshot["registros"]}
    for record in active["technologies"]:
        records[record["id"]] = record
    # A ficha avulsa cobre uma publicação interrompida antes da atualização do catálogo.
    paths = sorted((root / "tecnologias").glob("TI-*.json"))
    for path in paths:
        record = read_json(path)
        record_id = record["id"]
        if path.stem == record_id or not (path.parent / f"{record_id}.json").is_file():
            records[record_id] = record
    return records, active


def embedding_text(record):
    return (
        "Instruct: Represent the identity of the technology by its name and function for catalog deduplication.\n"
        f"Query: Nome canônico: {record['nome_canonico']}\nDescrição: {record.get('descricao') or ''}"
    )


def embeddings(store, ollama, texts):
    keys = [hashlib.sha256(f"{EMBEDDING}\0{text}".encode()).hexdigest() for text in texts]
    cached = store.cached_vectors(keys)
    missing = {key: text for key, text in zip(keys, texts) if key not in cached}
    pairs = list(missing.items())
    for start in range(0, len(pairs), 24):
        batch = pairs[start:start + 24]
        raw_vectors = ollama.embed(EMBEDDING, [text for _, text in batch])
        if len(raw_vectors) != len(batch):
            raise RuntimeError("Ollama não retornou um vetor por texto.")
        results = []
        for (key, _), vector in zip(batch, raw_vectors):
            norm = math.hypot(*vector)
            if not norm or not math.isfinite(norm):
                raise RuntimeError("Ollama retornou um vetor vazio, nulo ou não finito.")
            results.append((key, [value / norm for value in vector]))
        store.cache_vectors(results)
        cached.update(results)
    return [cached[key] for key in keys]


def normalize_url(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return None
        host = parts.hostname.removeprefix("www.")
        netloc = f"[{host}]" if ":" in host else host
        if parts.port is not None:
            netloc += f":{parts.port}"
    except ValueError:
        return None
    tracking = TRACKING_PARAMS | SITE_TRACKING.get(host, set())
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key.lower() not in tracking and not key.lower().startswith("utm_")]
    path = parts.path.rstrip("/").removesuffix(".git")
    return urlunsplit((parts.scheme, netloc, path, urlencode(query), parts.fragment))


def video_key(url):
    normalized = normalize_url(url)
    if not normalized:
        return None
    parts = urlsplit(url.strip())
    host = parts.hostname.removeprefix("www.")
    path = [unquote(segment) for segment in parts.path.strip("/").split("/")]
    if parts.port in {None, 80 if parts.scheme == "http" else 443}:
        if host == "github.com" and (repo := GITHUB_REPO.match(parts.path)):
            name = repo[0].lower().removesuffix(".git")
            if name.rsplit("/", 1)[-1] not in {"", ".", ".."}:
                return "github:" + name.removeprefix("/")
        if host == "youtu.be" and len(path) == 1 and VIDEO_ID.fullmatch(path[0]):
            return f"youtube:{path[0]}"
        if host in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
            if path == ["watch"]:
                ids = parse_qs(parts.query).get("v", [])
                video = ids[0] if len(ids) == 1 else ""
            elif len(path) == 2 and path[0] in {"shorts", "embed", "live"}:
                video = path[1]
            else:
                video = ""
            if VIDEO_ID.fullmatch(video):
                return f"youtube:{video}"
        if host in {"instagram.com", "m.instagram.com"} and len(path) == 2:
            if path[0] in {"reel", "reels", "p", "tv"} and VIDEO_ID.fullmatch(path[1]):
                return f"instagram:{path[1]}"
        if host in {"tiktok.com", "m.tiktok.com"}:
            if len(path) == 3 and path[0].startswith("@"):
                path = path[1:]
            if len(path) == 2 and path[0] == "video" and re.fullmatch(r"[0-9]+", path[1]):
                return f"tiktok:{path[1]}"
    return "https:" + normalized.partition(":")[2]


def record_links(record, *, key=normalize_url, include_cited=False):
    if record.get("mesclado_em"):
        return set()
    urls = [official_url(record.get("repositorio_oficial"))]
    urls.extend(source.get("url") for source in record.get("fontes") or []
                if include_cited or source.get("papel") != "citada")
    return {link for url in urls if (link := key(url))}


def neighbor(record_id, record, score):
    return {"id": record_id, "nome_canonico": record.get("nome_canonico"),
            "descricao": (record.get("descricao") or "")[:400], "similaridade": score}


def nearest(store, ollama, candidates, ficha):
    if not candidates:
        return []
    texts = [embedding_text(ficha), *(embedding_text(record) for _, record in candidates)]
    current, *vectors = embeddings(store, ollama, texts)
    scored = []
    for (record_id, record), vector in zip(candidates, vectors):
        if len(current) != len(vector):
            raise RuntimeError("Vetores de tamanhos diferentes no cache de embeddings.")
        score = max(-1.0, min(1.0, math.fsum(a * b for a, b in zip(current, vector))))
        scored.append(neighbor(record_id, record, score))
    return sorted(scored, key=lambda item: item["similaridade"], reverse=True)[:5]


def decide(store, ollama, records, ficha, source_url=None, *, exclude=(), cited=False, identity=name_key):
    links = record_links(ficha)
    if source_link := normalize_url(source_url):
        links.add(source_link)
    entries = sorted((key, record) for key, record in records.items()
                     if key not in exclude and not record.get("mesclado_em"))
    date = now()[:10]
    if links:
        for record_id, record in entries:
            if links & record_links(record):
                return {"id": record_id, "novo": False, "data": date, "similaridade": 1.0,
                        "motivo": "mesmo link", "parecidos": [neighbor(record_id, record, 1.0)]}

    candidates = [(key, record) for key, record in entries if record.get("nome_canonico")]
    name = identity(ficha["nome_canonico"])
    if name:
        for record_id, record in candidates:
            names = [record["nome_canonico"], *(record.get("nomes_alternativos") or [])]
            if any(name == identity(value) for value in names if isinstance(value, str)):
                return {"id": record_id, "novo": False, "data": date, "similaridade": 1.0,
                        "motivo": "mesmo nome", "parecidos": [neighbor(record_id, record, 1.0)]}
    closest = [] if cited else nearest(store, ollama, candidates, ficha)
    best = closest[0] if closest else None
    if best and best["similaridade"] >= THRESHOLD:
        return {"id": best["id"], "novo": False, "data": date, "similaridade": best["similaridade"],
                "motivo": "similaridade por embedding", "parecidos": closest}

    taken = records.keys() | store.reserved_ids()
    number = max((int(match[1]) for key in taken if (match := ID.fullmatch(key))), default=0)
    return {"id": f"TI-{number + 1:04d}", "novo": True, "data": date,
            "similaridade": best["similaridade"] if best else None, "parecidos": closest}


def merge(data, existing):
    record = {**data, **{key: value for key, value in (existing or {}).items() if value is not None}}
    record["repositorio_oficial"] = (official_url((existing or {}).get("repositorio_oficial"))
                                     or official_url(data.get("repositorio_oficial")))
    if not record["repositorio_oficial"] and (existing or {}).get("repositorio_oficial"):
        record["repositorios_candidatos"] = None
    for key in ("nomes_alternativos", "metodologias_associadas", "alegacoes_nao_verificadas", "citadas",
                "citadas_nao_catalogadas"):
        if (existing or {}).get(key) and data.get(key):
            record[key] = list(dict.fromkeys([*existing[key], *data[key]]))
    return record


def make_record(data, existing, decision, metadata, evidence, source_url, *, cited=False):
    record = dict(data)
    source = {
        "referencia": metadata.get("repositorio") or metadata.get("title") or source_url,
        "tipo": "repositório GitHub" if metadata["tipo"] == "github" else "vídeo",
        "url": source_url,
    }
    if metadata["tipo"] == "imagem":
        source = {"referencia": metadata["title"], "tipo": "imagem", "url": None,
                  "sha256": [image["sha256"] for image in metadata["imagens"]]}
    if cited:
        source["papel"] = "citada"
    sources = list(record.get("fontes") or [])
    if not any((item.get("sha256") == source["sha256"] if source["tipo"] == "imagem"
                else normalize_url(item.get("url")) == normalize_url(source_url))
               and (cited or item.get("papel") != "citada") for item in sources):
        sources.append(source)
    items = list(record.get("evidencias") or [])
    if not any(entry.get("caminho") == evidence["caminho"] for entry in items):
        items.append(evidence)
    record.update({
        "id": decision["id"], "fontes": sources, "evidencias": items,
        "status": record.get("status") or "IDENTIFICADO",
        "data_ultima_atualizacao": decision["data"],
    })
    if existing is None:
        record.update({"historico_avaliacoes": [], "data_identificacao": decision["data"]})
    return record


def inline(value):
    if value is None or value == []:
        return "—"
    if isinstance(value, bool):
        return "Sim" if value else "Não"
    if isinstance(value, list):
        return ", ".join(inline(item) for item in value)
    if isinstance(value, dict):
        return " · ".join(f"{inline(key)} = {inline(item)}" for key, item in value.items())
    return re.sub(r"([\\`*_{}\[\]<>|#])", r"\\\1", " ".join(str(value).split()))


def evidence_lines(entries):
    return "\n".join(f"- {inline(entry)}" for entry in entries) or "—"


def render(template, record):
    if destination := record.get("mesclado_em"):
        return (f"# {record['id']} — {record['nome_canonico']}\n\n"
                f"Mesclado em [{destination}]({destination}.md).\n")
    values = defaultdict(lambda: "—", {key: inline(value) for key, value in record.items()})
    triage = record.get("triagem") or {}
    values.update({
        "decisao": inline(decision_label(triage.get("decisao"))),
        "motivo": inline(triage.get("motivo")),
        "criterios_triagem": evidence_lines(
            f"{key} ({value['nota']}/3) — {value['frase']}"
            for key, value in (triage.get("criterios") or {}).items()
        ),
        "fontes": evidence_lines(record.get("fontes") or []),
        "evidencias": evidence_lines(record.get("evidencias") or []),
        "historico_avaliacoes": evidence_lines(record.get("historico_avaliacoes") or []),
    })
    return Template(template).substitute(values)


def priority(record):
    triage = record.get("triagem") or {}
    label = PRIORITIES.get(decision_label(triage.get("decisao")))
    if label:
        return label
    raw = record.get("prioridade") or "A triar"
    return {"p0": "Alta", "p1": "Média", "p2": "Baixa", "alta": "Alta", "media": "Média",
            "média": "Média", "baixa": "Baixa"}.get(raw.casefold(), raw)


def write_index(root):
    records, _ = read_catalog(root)
    rows = [record for _, record in sorted(records.items()) if not record.get("mesclado_em")]
    statuses = Counter(record.get("status") or "—" for record in rows)
    priorities = Counter(priority(record) for record in rows)
    snapshot_md = root / (SNAPSHOT + ".md")
    headings = {}
    if snapshot_md.is_file():
        for record_id, heading in re.findall(r"^### (TI-\d+)( .+)$", snapshot_md.read_text(encoding="utf-8-sig"), re.M):
            headings[record_id] = re.sub(r"[^\w -]", "", (record_id + heading).lower()).replace(" ", "-")
    paths = {}
    for path in sorted((root / "tecnologias").glob("TI-*.md")):
        if match := re.match(r"TI-\d+", path.stem):
            record_id = match[0]
            if path.stem == record_id or record_id not in paths:
                paths[record_id] = path.name

    def record_link(record):
        record_id = record["id"]
        if record_id in paths:
            return f"[{record_id}](../tecnologias/{paths[record_id]})"
        target = snapshot_md.relative_to(root / "catalogo").as_posix()
        fragment = "#" + headings[record_id] if record_id in headings else ""
        return f"[{record_id}]({target}{fragment})"

    def table(items):
        lines = ["| ID | Nome | Prioridade | Status | Testado | Parecer | Repositório |",
                 "| --- | --- | --- | --- | --- | --- | --- |"]
        for record in items:
            label = priority(record)
            if (record.get("triagem") or {}).get("decidido_por") == "Heitor":
                label += " (você)"
            status = record.get("status")
            tested = (status or "").upper() == "TESTADO"
            opinion = record.get("parecer") or {}
            note = f"{opinion['veredito']} — {opinion['texto']}" if opinion else None
            url = official_url(record.get("repositorio_oficial"))
            repository = "—"
            if url:
                parts = urlsplit(url)
                repository = f"[{inline(parts.netloc + parts.path)}](<{url.replace('|', '%7C')}>)"
            cells = [record_link(record), inline(record.get("nome_canonico")), inline(label),
                     inline(status), inline(tested), inline(note), repository]
            lines.append("| " + " | ".join(cells) + " |")
        return lines

    status_totals = " · ".join(f"{inline(label)} {count}" for label, count in sorted(statuses.items()))
    priority_order = ("Alta", "Média", "Baixa", "A triar")
    priority_totals = " · ".join(f"{inline(label)} {priorities[label]}"
                                 for label in (*priority_order, *sorted(priorities.keys() - set(priority_order))))
    lines = ["# Catálogo de tecnologias", "", f"**Total** {len(rows)}", "",
             f"**Por status** {status_totals}", f"**Por prioridade** {priority_totals}", "", "## Testar primeiro", ""]
    first = [record for record in rows if (record.get("status") or "").upper() != "TESTADO"
             and (priority(record) == "Alta" or (record.get("parecer") or {}).get("veredito") == "ALTA")]
    lines.extend(table(first) if first else ["Nenhuma tecnologia pendente com prioridade alta."])
    groups = defaultdict(list)
    for record in rows:
        groups[record.get("categoria") or "Sem categoria"].append(record)
    for category, items in sorted(groups.items(), key=lambda item: name_key(item[0])):
        lines.extend(["", f"## {inline(category)}", "", *table(items)])
    path = root / "catalogo/INDEX.md"
    markdown = "\n".join(lines) + "\n"
    if not path.is_file() or path.read_text(encoding="utf-8-sig") != markdown:
        write_text(path, markdown)


def publish(root, active, record, markdown):
    write_record(root, record, markdown)
    entries = {item["id"]: item for item in active["technologies"]}
    entries[record["id"]] = record
    active["technologies"] = list(entries.values())
    active["updated_at"] = now()
    write_json(root / "catalogo/tecnologias.json", active)
    write_index(root)


def save_opinion(root, record_id, verdict, text, author="Claude", *, date=None):
    if verdict not in VEREDICTS or not text.strip() or not author.strip():
        raise ValueError("Informe um veredito ALTA, MEDIA ou BAIXA, um autor e um texto.")
    with exclusive(root / "data/publicacao.lock"):
        records, active = read_catalog(root)
        if record_id not in records:
            raise ValueError(f"Tecnologia não encontrada: {record_id}")
        record = records[record_id]
        if destination := record.get("mesclado_em"):
            raise ValueError(f"{record_id} foi mesclado em {destination}.")
        today = now()[:10]
        record["parecer"] = {"data": date or today, "autor": author.strip(), "texto": text.strip(), "veredito": verdict}
        record["data_ultima_atualizacao"] = today
        template = (root / "templates/TECNOLOGIA.md").read_text(encoding="utf-8-sig")
        publish(root, active, record, render(template, record))
        return record


def write_record(root, record, markdown):
    target = root / "tecnologias" / record["id"]
    write_text(target.with_suffix(".md"), markdown)
    write_json(target.with_suffix(".json"), record)


def merge_duplicate(root, duplicate_id, destination_id):
    records, active = read_catalog(root)
    duplicate = dict(records[duplicate_id])
    destination = dict(records[destination_id])
    published = {item["id"]: item for item in active["technologies"]}
    previous = duplicate.get("mesclado_em")
    if previous == destination_id and published.get(duplicate_id) == duplicate and published.get(destination_id) == destination:
        return
    if duplicate_id == destination_id or previous not in (None, destination_id) or destination.get("mesclado_em"):
        raise ValueError("Escolha duas fichas distintas e ainda ativas.")
    for field in ("fontes", "evidencias"):
        entries = list(destination.get(field) or [])
        for entry in duplicate.pop(field, None) or []:
            if entry not in entries:
                entries.append(entry)
        destination[field] = entries
    timestamp = now()
    destination["data_ultima_atualizacao"] = duplicate["data_ultima_atualizacao"] = timestamp[:10]
    duplicate["mesclado_em"] = destination_id
    template = (root / "templates/TECNOLOGIA.md").read_text(encoding="utf-8-sig")
    write_record(root, destination, render(template, destination))
    write_record(root, duplicate, render(template, duplicate))
    published.update({duplicate_id: duplicate, destination_id: destination})
    active["technologies"] = list(published.values())
    active["updated_at"] = timestamp
    write_json(root / "catalogo/tecnologias.json", active)
    write_index(root)
