import json
import re
from datetime import datetime, time as wall_time, timedelta
from queue import Empty, Queue
from textwrap import wrap
from threading import Event, Lock, Thread
from time import monotonic, time
from zoneinfo import ZoneInfo

from . import catalog, ficha, imagens, media, resumo, roteador, triagem
from .bot_ops import GitError, backup_catalog, event_log, git, wait_for_ollama
from .services import GitHubRepositoryNotFound, OllamaUnavailable, serialize_ollama_requests
from .storage import exclusive, now, read_json
from .telegram import Telegram, TelegramError, read_credentials


COMMAND = re.compile(r"^(/\w+)(?:@\w+)?(?:\s+(.*))?$", re.DOTALL)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PRIORITIES = triagem.PRIORITIES
ALBUM_WAIT = 2
# Marca, no lugar do número da mensagem, a resposta guardada sem avisar. /ultimos envia essas respostas.
QUIET = 0
OFFLINE_NOTICE = 300
INBOX_TYPES = dict(zip(roteador.TIPOS[1:], ("Filme", "Música", "Adestramento", "Receita", "Outro")))
LINK_ACTIONS = {"link:resumo": "Resumo", "link:catalogar": "Catalogar"}
LINK_SELECTIONS = {"link": tuple(LINK_ACTIONS), **{name: (name,) for name in LINK_ACTIONS}}
CANCEL_LINK = "link:cancelar"
REDO_SUMMARY = "resumo:refazer"
REDO_MARKUP = {"inline_keyboard": [[{"text": "Refazer resumo", "callback_data": REDO_SUMMARY}]]}
TELEGRAM_TEXT_LIMIT = 4096
OLLAMA_RETRY_MINUTES = (5, 15, 30)
# O Hub reconhece esta frase para explicar a falha em "Meus envios" (hub/envios.py).
CLOSED_POST = "Esse Reel é fechado (só abre com login), não consegui ler. Mande o nome do filme ou outro link."
CLOSED_POST_HINT = "\nPara cadastrar o filme, responda a esta mensagem só com o nome dele."


def closed_post(error):
    return "empty media response" in str(error)


def ollama_retry(attempts):
    if attempts < len(OLLAMA_RETRY_MINUTES):
        deadline = time() + 60 * OLLAMA_RETRY_MINUTES[attempts]
        local = datetime.fromtimestamp(deadline, ZoneInfo("America/Sao_Paulo"))
        return deadline, f"Ollama ocupado, tento de novo às {local:%H:%M}"


def keyboard(recommended=None, *, categories=False):
    def button(text, data):
        return {"text": text, "callback_data": data}

    if categories:
        options = [button(label, "tipo:" + key) for key, label in INBOX_TYPES.items()]
        rows = [options[start:start + 3] for start in range(0, len(options), 3)]
    else:
        rows = [
            [button("⭐ " + label if key == recommended else label, "prioridade:" + key)
             for key, label in PRIORITIES.items()],
            [button("Não é tecnologia", "tipos")],
        ]
    return {"inline_keyboard": rows}


def repeated(reply):
    """O aviso de link repetido tem linhas abaixo da URL (já catalogado, recebido ou resumido)."""
    return "\n" in (reply["texto"] or "")


def link_markup(actions, *, cancel=False):
    buttons = [{"text": LINK_ACTIONS[action], "callback_data": action} for action in actions]
    if buttons and cancel:
        buttons.append({"text": "Cancelar", "callback_data": CANCEL_LINK})
    return {"inline_keyboard": [buttons] if buttons else []}


def links(message):
    text = message.get("text", message.get("caption", ""))
    entities = message.get("entities", message.get("caption_entities", []))
    if any(entity["type"] in {"url", "text_link"} for entity in entities):
        encoded = text.encode("utf-16-le")
        for entity in entities:
            if entity["type"] == "text_link":
                yield entity["url"]
            elif entity["type"] == "url":
                start = entity["offset"] * 2
                url = encoded[start:start + entity["length"] * 2].decode("utf-16-le")
                yield url if "://" in url else "https://" + url
    else:
        yield from imagens.image_links(text)


def compact(text):
    return " ".join(text.split())


def summary_messages(text):
    text = text.strip()
    # Conta unidades UTF-16 e nunca divide um par de substitutos.
    limit = TELEGRAM_TEXT_LIMIT * 2
    while len(encoded := text.encode("utf-16-le")) > limit:
        part = encoded[:limit].decode("utf-16-le", errors="ignore")
        boundary = part.rfind("\n")
        if boundary < len(part) // 2:
            boundary = part.rfind(" ")
        if boundary >= len(part) // 2:
            part = part[:boundary]
        yield part.rstrip()
        text = text[len(part):].lstrip()
    if text:
        yield text


def classification_text(classification):
    names = ", ".join(classification["nomes"]) or "sem nomes citados"
    return f"Classificado como {classification['tipo']}: {names}"


def short_date(value):
    return datetime.fromisoformat(value[:10]).strftime("%d/%m")


def record_text(record, new=None, *, detail=None, cited=(), image=False):
    description = compact(record.get("descricao") or "Descrição indisponível.")
    lines = wrap(description, width=130, max_lines=2, placeholder="…")
    if new is False and detail:
        source = "nesta imagem" if image else "neste vídeo"
        lines = [description[:500], f"Novo {source}: {compact(detail)[:500]}"]
    elif len(lines) == 1 and record.get("finalidade") and compact(record["finalidade"]) != description:
        lines.append(compact(record["finalidade"])[:130])
    elif len(lines) == 1 and len(words := description.split()) > 1:
        middle = (len(words) + 1) // 2
        lines = [" ".join(words[:middle]), " ".join(words[middle:])]
    triage = record.get("triagem") or {}
    value = triagem.decision_label(triage.get("decisao"))
    label = PRIORITIES.get(value, "A triar")
    if triage.get("decidido_por") == "Heitor":
        label += " (você)"
    decision = f"Prioridade: {label}"
    if triage.get("motivo"):
        decision += f" — {compact(triage['motivo'])[:1000]}"
    criteria = triage.get("criterios") or {}
    grades = " ".join(f"{label}={criteria.get(key, {}).get('nota', '—')}"
                      for label, key in zip("EVCNR", triagem.CRITERIA))
    action = {True: "novo", False: "complementou", None: "ficha existente"}[new]
    result = [compact(record["nome_canonico"])[:500], *lines, decision, grades, f"{action} {record['id']}"]
    if cited:
        names = [f"{compact(entry['nome'])[:120]} ({'novo' if entry['novo'] else 'complementou'} {entry['id']})"
                 for entry in cited]
        result.append("Também citados: " + ", ".join(names))
    return "\n".join(result)


class Bot:
    def __init__(self, pipeline, telegram, cookies=None, logger=None):
        self.pipeline = pipeline
        self.telegram = telegram
        self.cookies = cookies
        self.connect = pipeline.store.connect
        self.inbox = pipeline.data / "caixa_entrada"
        self.logger = logger or event_log(pipeline.data)
        self.ollama_lock = Lock()
        self.started_at = monotonic()
        self.version = "indisponível"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS telegram_estado (
                    id INTEGER PRIMARY KEY CHECK (id = 1), offset INTEGER NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO telegram_estado (id) VALUES (1);
                CREATE TABLE IF NOT EXISTS telegram_fila (
                    id INTEGER PRIMARY KEY, chave TEXT UNIQUE NOT NULL, url TEXT NOT NULL,
                    estado TEXT NOT NULL DEFAULT 'PENDENTE', resposta TEXT, item TEXT
                );
                CREATE TABLE IF NOT EXISTS telegram_respostas (
                    id INTEGER PRIMARY KEY, texto TEXT NOT NULL, item TEXT, mensagem INTEGER
                );
                CREATE INDEX IF NOT EXISTS telegram_respostas_mensagem ON telegram_respostas (mensagem);
                CREATE TABLE IF NOT EXISTS telegram_resumos (
                    resposta INTEGER PRIMARY KEY, url TEXT NOT NULL, processando INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS hub_resumos (
                    id INTEGER PRIMARY KEY, url TEXT NOT NULL, estado TEXT NOT NULL DEFAULT 'PENDENTE',
                    erro TEXT, retentativas INTEGER NOT NULL DEFAULT 0, disponivel_em REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS telegram_classificacoes (
                    id INTEGER PRIMARY KEY, resposta INTEGER NOT NULL, comando TEXT NOT NULL,
                    valor TEXT NOT NULL, botao INTEGER NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS telegram_classificacoes_botao
                    ON telegram_classificacoes (resposta) WHERE botao=1;
                CREATE TABLE IF NOT EXISTS telegram_acoes (
                    id INTEGER PRIMARY KEY, metodo TEXT NOT NULL, dados TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_imagem_hash (
                    sha256 TEXT PRIMARY KEY, trabalho TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_link_imagem (
                    fila_id INTEGER NOT NULL, imagem TEXT NOT NULL, PRIMARY KEY (fila_id, imagem)
                );
                CREATE TABLE IF NOT EXISTS bot_estado (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    heartbeat REAL, ultimo_erro TEXT, dia_backup TEXT
                );
                INSERT OR IGNORE INTO bot_estado (id) VALUES (1);
            """)
            for table, column, definition in (
                ("telegram_fila", "versao", "INTEGER NOT NULL DEFAULT 0"),
                ("telegram_fila", "imagens", "TEXT"),
                ("telegram_fila", "disponivel_em", "REAL NOT NULL DEFAULT 0"),
                ("telegram_fila", "retentativas", "INTEGER NOT NULL DEFAULT 0"),
                ("telegram_fila", "tipo_escolhido", "TEXT"),
                ("telegram_fila", "tipo_roteador", "TEXT"),
                ("telegram_fila", "motivo_roteador", "TEXT"),
                ("telegram_resumos", "disponivel_em", "REAL NOT NULL DEFAULT 0"),
                ("telegram_resumos", "retentativas", "INTEGER NOT NULL DEFAULT 0"),
                ("telegram_resumos", "refazer", "INTEGER NOT NULL DEFAULT 0"),
                ("telegram_respostas", "ficha_id", "TEXT"),
                ("telegram_respostas", "url", "TEXT"),
                ("telegram_respostas", "selecao", "TEXT"),
                ("telegram_respostas", "sistema", "INTEGER NOT NULL DEFAULT 0"),
                ("bot_estado", "falha_backup", "TEXT"),
            ):
                if column not in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def offset(self):
        with self.connect() as db:
            return db.execute("SELECT offset FROM telegram_estado").fetchone()["offset"]

    def reply(self, db, text, item=None, record_id=None, url=None, *, system=False, selection=None, quiet=False):
        text = self.telegram.redact(text)
        for key, label in PRIORITIES.items():
            legacy = f"|{triagem.LEGACY_DECISION}" if key == "BAIXA_PRIORIDADE" else ""
            text = re.sub(rf"(?m)^(?:{key}{legacy}):", f"Prioridade: {label} —", text)
        if len(text) > 4000:
            text = text[:3999] + "…"
        return db.execute("""
            INSERT INTO telegram_respostas (texto, item, ficha_id, url, sistema, selecao, mensagem)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (text, item, record_id, url, system, selection, QUIET if quiet else None)).lastrowid

    @staticmethod
    def from_hub(db, job_id):
        """Link enviado pelo Hub: quem enviou acompanha em Meus envios."""
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hub_envios'").fetchone()
        return bool(table and db.execute("SELECT 1 FROM hub_envios WHERE fila=?", (job_id,)).fetchone())

    @staticmethod
    def action(db, method, **payload):
        db.execute("INSERT INTO telegram_acoes (metodo, dados) VALUES (?, ?)",
                   (method, json.dumps(payload, ensure_ascii=False)))

    def handle_update(self, update):
        next_offset = update["update_id"] + 1
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        authorized = message.get("chat", {}).get("id") == self.telegram.chat_id
        text = message.get("text", message.get("caption", "")).strip() if authorized else ""
        command = COMMAND.fullmatch(text)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if next_offset <= db.execute("SELECT offset FROM telegram_estado").fetchone()["offset"]:
                return
            if authorized:
                self.logger.info("recebido %s", "callback" if callback else "mensagem")
                if callback:
                    self.callback(db, callback, message["message_id"])
                elif file_id := imagens.attachment(message):
                    self.enqueue_image(db, message, file_id)
                elif command:
                    self.command(db, message, command[1].lower(), (command[2] or "").strip())
                elif not self.named_film(db, message, text):
                    self.offer_links(db, links(message))
            db.execute("UPDATE telegram_estado SET offset=?", (next_offset,))

    def enqueue_image(self, db, message, file_id):
        group = message.get("media_group_id")
        key = f"imagem:album:{group}" if group else f"imagem:mensagem:{message['message_id']}"
        attachment = {"file_id": file_id, "caption": message.get("caption", ""), "links": list(links(message))}
        deadline = time() + ALBUM_WAIT if group else 0
        job = db.execute("SELECT id, imagens, estado FROM telegram_fila WHERE chave=?", (key,)).fetchone()
        if job:
            if job["estado"] == "PENDENTE":
                entries = json.loads(job["imagens"])
                if attachment not in entries:
                    db.execute("""
                        UPDATE telegram_fila SET imagens=?, disponivel_em=MAX(disponivel_em, ?) WHERE id=?
                    """, (json.dumps([*entries, attachment]), deadline, job["id"]))
            return
        db.execute("INSERT INTO telegram_fila (chave, url, imagens, disponivel_em) VALUES (?, ?, ?, ?)",
                   (key, key, json.dumps([attachment]), deadline))
        count = self.queue_count(db)
        self.reply(db, f"Recebido (imagem, {count} na fila)")

    @staticmethod
    def queue_count(db):
        return db.execute(
            "SELECT count(*) FROM telegram_fila WHERE estado IN ('PENDENTE', 'PROCESSANDO')"
        ).fetchone()[0]

    def named_film(self, db, message, text):
        """Nome de filme em resposta ao aviso de Reel fechado vai para a caixa de entrada com o link original."""
        name = compact(text)[:120]
        reply_id = message.get("reply_to_message", {}).get("message_id")
        if not name or next(iter(links(message)), None):
            return False
        reply = db.execute("SELECT * FROM telegram_respostas WHERE mensagem=?", (reply_id,)).fetchone()
        if not reply or not reply["url"] or not reply["texto"].startswith(CLOSED_POST):
            return False
        job = db.execute("SELECT * FROM telegram_fila WHERE url=? ORDER BY id DESC LIMIT 1", (reply["url"],)).fetchone()
        if not job or job["estado"] != "ERRO":
            self.reply(db, "Esse link já foi resolvido.", system=True)
            return True
        work = self.pipeline.work_dir(job["url"])
        work.mkdir(parents=True, exist_ok=True)
        stored = roteador.store_item(self.pipeline.data, work, job["url"], {"title": name}, None, {
            "tipo": "FILME", "motivo": "Nome informado por quem enviou.", "nomes": [name],
        })
        answer = f"Anotado: {name}. Entra no CineBox em alguns minutos."
        db.execute("UPDATE telegram_fila SET estado='CONCLUIDO', item=?, resposta=? WHERE id=?",
                   (stored["item"], answer, job["id"]))
        self.reply(db, answer, stored["item"], url=job["url"])
        return True

    def offer_links(self, db, urls):
        seen = set()
        records = None
        for url in urls:
            key = catalog.video_key(url)
            if not key or key in seen or self.telegram.redact(url) != url:
                continue
            seen.add(key)
            if records is None:
                records, _ = catalog.read_catalog(self.pipeline.root)
            matches, saved, actions = self.link_state(db, key, records)
            notices = [url]
            for record in matches:
                date = record.get("data_identificacao") or record.get("data_ultima_atualizacao")
                suffix = f" ({short_date(date)})" if date else ""
                notices.append(f"⚠️ Já catalogado: tecnologia {record['id']} {record['nome_canonico']}{suffix}")
            items = dict.fromkeys(job["item"] for job in self.finished_inbox(db, key))
            for item in items:
                path = next(self.inbox.glob(f"*/{item}.json"), None)
                if path and (kind := INBOX_TYPES.get(path.parent.name)):
                    notices.append(f"⚠️ Já recebido: {kind}, na caixa de entrada ({short_date(item)})")
            if saved:
                notices.append(f"ℹ️ Resumo já feito em {short_date(saved.date)}")
            selection = "link" if len(actions) == 2 else next(iter(actions), None)
            self.reply(db, "\n".join(notices), url=url, system=True, selection=selection)

    def link_state(self, db, key, records):
        github = key.startswith("github:")
        matches = [record for record in records.values()
                   if key in catalog.record_links(record, key=catalog.video_key, include_cited=not github)]
        saved = None if github else resumo.find_saved(db, self.pipeline.data, key)
        actions = []
        if not github and not saved:
            actions.append("link:resumo")
        if not matches and not self.received(db, key):
            actions.append("link:catalogar")
        return matches, saved, actions

    def received(self, db, key):
        """Link já roteado para a caixa de entrada (filme, música etc.) não precisa de Catalogar."""
        return any(next(self.inbox.glob(f"*/{job['item']}.json"), None) for job in self.finished_inbox(db, key))

    @staticmethod
    def finished_inbox(db, key):
        jobs = db.execute("SELECT * FROM telegram_fila WHERE estado='CONCLUIDO' AND item IS NOT NULL ORDER BY id")
        return (job for job in jobs if catalog.video_key(job["url"]) == key)

    def enqueue_summary(self, db, url, *, force=False):
        if not force and (saved := resumo.find_saved(db, self.pipeline.data, catalog.video_key(url))):
            self.send_summary(db, saved.url, saved.text)
            return
        reply_id = self.reply(db, "Resumindo…", system=True)
        db.execute("INSERT INTO telegram_resumos (resposta, url, refazer) VALUES (?, ?, ?)", (reply_id, url, force))

    def enqueue_hub_summary(self, db, url):
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        key = catalog.video_key(url)
        jobs = db.execute("""
            SELECT id, url FROM hub_resumos WHERE estado IN ('PENDENTE', 'PROCESSANDO', 'CONCLUIDO') ORDER BY id
        """)
        for job in jobs:
            if catalog.video_key(job["url"]) == key:
                return job["id"]
        return db.execute("INSERT INTO hub_resumos (url) VALUES (?)", (url,)).lastrowid

    def send_summary(self, db, url, text, job=None):
        parts = summary_messages(self.telegram.redact(text))
        first = next(parts)
        if job is None:
            db.execute("INSERT INTO telegram_respostas (texto, url, sistema, selecao) VALUES (?, ?, 1, 'refazer')",
                       (first, url))
        else:
            db.execute("UPDATE telegram_respostas SET texto=?, url=?, selecao='refazer' WHERE id=?",
                       (first, url, job["resposta"]))
            self.action(db, "editMessageText", chat_id=self.telegram.chat_id, message_id=job["mensagem"],
                        text=first, link_preview_options={"is_disabled": True}, reply_markup=REDO_MARKUP)
        db.executemany("INSERT INTO telegram_respostas (texto, sistema) VALUES (?, 1)", ((part,) for part in parts))

    def enqueue(self, db, urls, image=None, *, kind=None):
        seen = set()
        for url in urls:
            if self.telegram.redact(url) != url:
                continue
            key = catalog.normalize_url(url)
            if not key or key in seen:
                continue
            seen.add(key)
            job = db.execute("SELECT * FROM telegram_fila WHERE chave=?", (key,)).fetchone()
            if image:
                if job is None:
                    job_id = db.execute("INSERT INTO telegram_fila (chave, url, tipo_escolhido) VALUES (?, ?, ?)",
                                        (key, url, kind)).lastrowid
                else:
                    job_id = job["id"]
                db.execute("INSERT OR IGNORE INTO telegram_link_imagem VALUES (?, ?)", (job_id, image))
                if job and job["estado"] == "CONCLUIDO":
                    db.execute("UPDATE telegram_fila SET estado='PENDENTE' WHERE id=?", (job_id,))
                job = db.execute("SELECT * FROM telegram_fila WHERE id=?", (job_id,)).fetchone()
            if job and job["estado"] == "CONCLUIDO" and not job["item"] and job["versao"] < ficha.FORMAT_VERSION:
                db.execute("UPDATE telegram_fila SET estado='PENDENTE' WHERE id=?", (job["id"],))
                job = db.execute("SELECT * FROM telegram_fila WHERE id=?", (job["id"],)).fetchone()
            if job is None and image is None:
                job = next(self.finished_inbox(db, catalog.video_key(url)), None)
            if job and job["estado"] == "CONCLUIDO":
                record = self.existing_record(catalog.video_key(url)) if not job["item"] else None
                self.reply(db, f"Já catalogado\n{record_text(record)}" if record else job["resposta"], job["item"],
                           record["id"] if record else None, job["url"])
            elif job and job["estado"] == "ERRO":
                self.reply(db, "Link com erro na fila. Use /tentar para refazer.")
            else:
                if job is None:
                    existing = self.existing_record(catalog.video_key(url))
                    if existing:
                        self.reply(db, f"Já catalogado\n{record_text(existing)}", record_id=existing["id"], url=url)
                        continue
                    db.execute("INSERT INTO telegram_fila (chave, url, tipo_escolhido) VALUES (?, ?, ?)",
                               (key, url, kind))
                count = self.queue_count(db)
                self.reply(db, f"Recebido ({count} na fila)")

    def existing_record(self, key):
        records, _ = catalog.read_catalog(self.pipeline.root)
        return next((record for record in records.values() if key in catalog.record_links(record, key=catalog.video_key)),
                    None)

    def command(self, db, message, command, argument):
        if command == "/resumo":
            urls = list(links(message))
            if len(urls) == 1 and catalog.normalize_url(urls[0]) and self.telegram.redact(urls[0]) == urls[0]:
                self.enqueue_summary(db, urls[0])
            else:
                self.reply(db, "Use /resumo URL com o link de um vídeo.", system=True)
        elif command == "/status":
            count = self.queue_count(db)
            last = db.execute("SELECT ultimo_erro FROM bot_estado").fetchone()[0]
            uptime = timedelta(seconds=int(monotonic() - self.started_at))
            self.reply(db, f"Versão: {self.version}\nTempo ligado: {uptime}\n"
                           f"Itens na fila: {count}\nÚltimo erro: {last or 'nenhum'}", system=True)
        elif command == "/fila":
            jobs = db.execute("""
                SELECT url, estado, imagens FROM telegram_fila WHERE estado IN ('PENDENTE', 'PROCESSANDO') ORDER BY id
            """).fetchall()
            lines = [f"{job['estado']}: {'imagem' if job['imagens'] else job['url']}" for job in jobs]
            self.reply(db, "\n".join(lines) or "Fila vazia.")
        elif command == "/tentar":
            changed = db.execute("UPDATE telegram_fila SET estado='PENDENTE' WHERE estado='ERRO'").rowcount
            self.reply(db, f"{changed} link(s) recolocado(s) na fila.")
        elif command == "/ultimo":
            last = db.execute("""
                SELECT texto, item, ficha_id, url FROM telegram_respostas
                WHERE mensagem IS NOT NULL AND sistema=0 ORDER BY id DESC LIMIT 1
            """).fetchone()
            if last:
                self.reply(db, last["texto"], last["item"], last["ficha_id"], last["url"])
            else:
                self.reply(db, "Nenhuma resposta anterior.")
        elif command == "/ultimos":
            changed = db.execute("""
                UPDATE telegram_respostas SET mensagem=NULL WHERE id IN (
                    SELECT id FROM telegram_respostas WHERE mensagem=? ORDER BY id DESC LIMIT 10)
            """, (QUIET,)).rowcount
            if not changed:
                self.reply(db, "Nenhum envio novo do Hub.", system=True)
        elif command in {"/tipo", "/prioridade"}:
            self.classification_command(db, message, command[1:], argument.upper())

    @staticmethod
    def priority_record(reply):
        if reply is None or reply["ficha_id"]:
            return reply["ficha_id"] if reply else None
        legacy = re.search(r"(?m)^(?:novo|complementou|ficha existente) (TI-\d{4,})$", reply["texto"])
        return legacy[1] if legacy else None

    @staticmethod
    def queue_classification(db, reply, command, value, *, button=False):
        return db.execute("""
            INSERT OR IGNORE INTO telegram_classificacoes (resposta, comando, valor, botao) VALUES (?, ?, ?, ?)
        """, (reply["id"], command, value, button)).rowcount

    def classification_command(self, db, message, command, value):
        reply_id = message.get("reply_to_message", {}).get("message_id")
        reply = db.execute("SELECT * FROM telegram_respostas WHERE mensagem=?", (reply_id,)).fetchone()
        if command == "prioridade":
            if value not in triagem.DECISIONS:
                self.reply(db, "Escolha Alta, Média ou Baixa na ficha.")
                return
            if not self.priority_record(reply):
                self.reply(db, "Responda a uma ficha do bot para alterar a prioridade.")
                return
        else:
            if value not in roteador.TIPOS:
                self.reply(db, "Escolha um tipo válido para a classificação.")
                return
            if not reply or not (reply["item"] or reply["url"] and reply["ficha_id"] and value in INBOX_TYPES):
                self.reply(db, "Responda a uma mensagem de classificação da caixa de entrada.")
                return
        self.queue_classification(db, reply, command, value)
        self.reply(db, "Classificação na fila.", system=True)

    def save_priority(self, record_id, decision):
        records, active = catalog.read_catalog(self.pipeline.root)
        if record_id not in records:
            return False
        record = records[record_id]
        if destination := record.get("mesclado_em"):
            record = records[destination]
        current = record.get("triagem") or {}
        if current.get("decidido_por") == "Heitor" and current.get("decisao") == decision:
            return True
        record["triagem"] = triagem.manual_decision(record.get("triagem") or {}, decision)
        record["data_ultima_atualizacao"] = now()[:10]
        template = (self.pipeline.root / "templates/TECNOLOGIA.md").read_text(encoding="utf-8-sig")
        catalog.publish(self.pipeline.root, active, record, catalog.render(template, record))
        return True

    def reclassify(self, db, reply, kind):
        item = reply["item"]
        if item:
            result = roteador.correct(self.inbox, item, kind)
        elif reply["url"] and reply["ficha_id"] and kind in INBOX_TYPES:
            records, _ = catalog.read_catalog(self.pipeline.root)
            record = records.get(reply["ficha_id"])
            if not record:
                return None, None
            url = reply["url"]
            key = url if url.startswith("imagem:") else catalog.normalize_url(url)
            job = db.execute("SELECT url, estado FROM telegram_fila WHERE chave=?", (key,)).fetchone()
            if job and job["estado"] != "CONCLUIDO":
                return None, None
            item, result = self.pipeline.move_to_inbox(job["url"] if job else url, kind, record)
            db.execute("""
                INSERT INTO telegram_fila (chave, url, estado, item) VALUES (?, ?, 'CONCLUIDO', ?)
                ON CONFLICT(chave) DO UPDATE SET item=excluded.item
            """, (key, url, item))
        else:
            return None, None
        if result:
            db.execute("UPDATE telegram_fila SET resposta=? WHERE item=?", (classification_text(result), item))
        return item, result

    def callback(self, db, callback, message_id):
        reply = db.execute("SELECT * FROM telegram_respostas WHERE mensagem=?", (message_id,)).fetchone()
        data = callback.get("data", "")
        command, _, value = data.partition(":")
        if reply and reply["ficha_id"] and (
            (command == "prioridade" and value in PRIORITIES and reply["selecao"] is None)
            or (command == "tipo" and value in INBOX_TYPES and reply["selecao"] == "tipos")
        ):
            queued = self.queue_classification(db, reply, command, value, button=True)
            notice = "Classificação na fila." if queued else "Classificação já na fila."
            self.action(db, "answerCallbackQuery", callback_query_id=callback["id"], text=notice)
            return
        if (reply and reply["sistema"] and reply["url"] and data in LINK_ACTIONS
                and reply["selecao"] in {*LINK_SELECTIONS, "final"}):
            self.select_link_action(db, reply, data, callback["id"])
            return
        if reply and reply["sistema"] and reply["url"] and data == CANCEL_LINK and reply["selecao"] in LINK_SELECTIONS:
            db.execute("UPDATE telegram_respostas SET selecao='final' WHERE id=?", (reply["id"],))
            self.action(db, "answerCallbackQuery", callback_query_id=callback["id"], text="Cancelado. Nada foi gravado.")
            self.action(db, "editMessageReplyMarkup", chat_id=self.telegram.chat_id, message_id=message_id,
                        reply_markup={"inline_keyboard": []})
            return
        self.action(db, "answerCallbackQuery", callback_query_id=callback["id"])
        if not reply or reply["selecao"] == "final":
            return
        target = {"chat_id": self.telegram.chat_id, "message_id": message_id}
        if reply["selecao"] == "refazer" and data == REDO_SUMMARY:
            db.execute("UPDATE telegram_respostas SET selecao='final' WHERE id=?", (reply["id"],))
            self.action(db, "editMessageReplyMarkup", **target, reply_markup={"inline_keyboard": []})
            self.enqueue_summary(db, reply["url"], force=True)
            return
        if data == "tipos" and reply["ficha_id"] and reply["selecao"] is None:
            pending = db.execute("SELECT 1 FROM telegram_classificacoes WHERE resposta=? AND botao=1",
                                 (reply["id"],)).fetchone()
            if not pending:
                db.execute("UPDATE telegram_respostas SET selecao='tipos' WHERE id=?", (reply["id"],))
                self.action(db, "editMessageReplyMarkup", **target, reply_markup=keyboard(categories=True))

    def select_link_action(self, db, reply, action, callback_id):
        url = reply["url"]
        key = catalog.video_key(url)
        records, _ = catalog.read_catalog(self.pipeline.root)
        matches, saved, available = self.link_state(db, key, records)
        offered = LINK_SELECTIONS.get(reply["selecao"], ())
        notice = None
        if action == "link:catalogar" and matches:
            notice = "Já catalogado."
        elif action == "link:catalogar" and "link:catalogar" not in available:
            notice = "Já recebido."
        elif action == "link:resumo" and saved:
            notice = "Resumo já feito."
        elif action == "link:resumo" and key.startswith("github:"):
            notice = "Resumo disponível para links de vídeo."

        payload = {"text": notice} if notice else {}
        self.action(db, "answerCallbackQuery", callback_query_id=callback_id, **payload)
        if action not in offered:
            return
        remaining = [item for item in offered if item in available] if notice else []
        selection = next(iter(remaining), "final")
        db.execute("UPDATE telegram_respostas SET selecao=? WHERE id=?", (selection, reply["id"]))
        self.action(db, "editMessageReplyMarkup", chat_id=self.telegram.chat_id, message_id=reply["mensagem"],
                    reply_markup=link_markup(remaining, cancel=bool(notice) or repeated(reply)))
        if not notice:
            if action == "link:resumo":
                self.enqueue_summary(db, url)
            else:
                self.enqueue(db, [url])

    def classification_once(self):
        with self.connect() as db:
            job = db.execute("SELECT * FROM telegram_classificacoes ORDER BY id LIMIT 1").fetchone()
        if job is None:
            return False
        try:
            with exclusive(self.pipeline.data / "publicacao.lock"), self.connect() as db:
                reply = db.execute("SELECT * FROM telegram_respostas WHERE id=?", (job["resposta"],)).fetchone()
                self.apply_classification(db, job, reply)
                db.execute("DELETE FROM telegram_classificacoes WHERE id=?", (job["id"],))
        except Exception as error:
            self.record_error("classificação manual", error)
            with self.connect() as db:
                self.reply(db, "Falha ao salvar a classificação. Tente novamente.", system=True)
                db.execute("DELETE FROM telegram_classificacoes WHERE id=?", (job["id"],))
        return True

    def apply_classification(self, db, job, reply):
        value = job["valor"]
        item = None
        if job["comando"] == "prioridade":
            record_id = self.priority_record(reply)
            if not self.save_priority(record_id, value):
                self.reply(db, "Responda a uma ficha do bot para alterar a prioridade.")
                return
            priority = f"Prioridade: {PRIORITIES[value]} (você)"
            text = (re.sub(r"(?m)^Prioridade: .*", priority, reply["texto"], count=1)
                    if job["botao"] else f"{record_id} — {priority}")
        else:
            item, result = self.reclassify(db, reply, value)
            if result is None:
                self.reply(db, "Responda a uma mensagem de classificação da caixa de entrada.")
                return
            text = classification_text(result)

        if not job["botao"]:
            self.reply(db, text, item)
            return
        db.execute("UPDATE telegram_respostas SET texto=?, selecao='final', item=? WHERE id=?",
                   (text, item, reply["id"]))
        target = {"chat_id": self.telegram.chat_id, "message_id": reply["mensagem"]}
        self.action(db, "editMessageReplyMarkup", **target, reply_markup={"inline_keyboard": []})
        self.action(db, "editMessageText", **target, text=text, link_preview_options={"is_disabled": True})

    def resume(self):
        with self.connect() as db:
            db.execute("UPDATE telegram_fila SET estado='PENDENTE' WHERE estado='PROCESSANDO'")
            db.execute("UPDATE telegram_resumos SET processando=0 WHERE processando=1")
            db.execute("UPDATE hub_resumos SET estado='PENDENTE' WHERE estado='PROCESSANDO'")

    def summary_once(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = time()
            job = db.execute("""
                SELECT resumo.*, resposta.mensagem
                FROM telegram_resumos AS resumo
                JOIN telegram_respostas AS resposta ON resposta.id=resumo.resposta
                WHERE resumo.processando=0 AND resumo.disponivel_em<=? AND resposta.mensagem IS NOT NULL
                ORDER BY resumo.resposta LIMIT 1
            """, (current,)).fetchone()
            hub = job is None
            if hub:
                job = db.execute("""
                    SELECT * FROM hub_resumos WHERE estado='PENDENTE' AND disponivel_em<=? ORDER BY id LIMIT 1
                """, (current,)).fetchone()
                if job is None:
                    return False
                db.execute("UPDATE hub_resumos SET estado='PROCESSANDO' WHERE id=?", (job["id"],))
            else:
                db.execute("UPDATE telegram_resumos SET processando=1 WHERE resposta=?", (job["resposta"],))
        url = job["url"]
        failure_message = None
        retry = None
        try:
            with self.connect() as db:
                force = not hub and job["refazer"]
                saved = None if force else resumo.find_saved(db, self.pipeline.data, catalog.video_key(url))
            if saved:
                url, _, text = saved
            else:
                with serialize_ollama_requests(self.ollama_lock):
                    result = resumo.resumir(url, self.cookies, root=self.pipeline.root)
                text = resumo.render(result, markdown=False)
        except Exception as error:
            self.record_error("resumo", error)
            if isinstance(error, OllamaUnavailable):
                retry = ollama_retry(job["retentativas"])
            failure_message = str(error) if isinstance(error, media.InstagramPhotoError) else (
                CLOSED_POST if closed_post(error) else "Não consegui resumir o vídeo."
            )
        with self.connect() as db:
            if retry:
                deadline, notice = retry
                if hub:
                    db.execute("""
                        UPDATE hub_resumos SET estado='PENDENTE', retentativas=retentativas+1,
                            disponivel_em=? WHERE id=?
                    """, (deadline, job["id"]))
                else:
                    db.execute("""
                        UPDATE telegram_resumos SET processando=0, retentativas=retentativas+1,
                            disponivel_em=? WHERE resposta=?
                    """, (deadline, job["resposta"]))
                    self.reply(db, notice, system=True)
                return True
            if hub:
                state = "ERRO" if failure_message is not None else "CONCLUIDO"
                db.execute("UPDATE hub_resumos SET estado=?, erro=?, disponivel_em=0 WHERE id=?",
                           (state, failure_message, job["id"]))
                return True
            if failure_message is not None:
                self.action(db, "editMessageText", chat_id=self.telegram.chat_id, message_id=job["mensagem"],
                            text=failure_message, link_preview_options={"is_disabled": True})
            else:
                self.send_summary(db, url, text, job)
            db.execute("DELETE FROM telegram_resumos WHERE resposta=?", (job["resposta"],))
        return True

    def prepare_image(self, job):
        key = job["chave"]
        work = self.pipeline.work_dir(key)
        work.mkdir(parents=True, exist_ok=True)
        messages = json.loads(job["imagens"])
        downloaded = {}
        for file_id in dict.fromkeys(message["file_id"] for message in messages):
            path, sha = imagens.download(work, file_id, self.telegram)
            downloaded.setdefault(sha, path)
        images = {}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for sha, path in downloaded.items():
                db.execute("INSERT OR IGNORE INTO telegram_imagem_hash VALUES (?, ?)", (sha, key))
                if db.execute("SELECT trabalho FROM telegram_imagem_hash WHERE sha256=?", (sha,)).fetchone()[0] == key:
                    images[sha] = path
        if not images:
            return {"duplicada": True}
        imagens.extract(work, images, messages, self.pipeline.ollama)
        urls = [url for entry in read_json(work / "ocr.json") for url in imagens.ocr_links(entry["texto"])]
        for message in messages:
            urls.extend(message["links"])
            urls.extend(imagens.image_links(message["caption"]))
        urls = [url for url in urls if catalog.normalize_url(url) and self.telegram.redact(url) == url]
        return {"links": urls} if urls else None

    def work_once(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("""
                SELECT * FROM telegram_fila WHERE estado='PENDENTE' AND disponivel_em<=? ORDER BY id LIMIT 1
            """, (time(),)).fetchone()
            if job is None:
                return False
            db.execute("UPDATE telegram_fila SET estado='PROCESSANDO' WHERE id=?", (job["id"],))
            evidence = [row[0] for row in db.execute(
                "SELECT imagem FROM telegram_link_imagem WHERE fila_id=? ORDER BY imagem", (job["id"],)
            )]
        item = None
        record_id = None
        routed = {}
        urls = []
        try:
            with serialize_ollama_requests(self.ollama_lock):
                result = self.prepare_image(job) if job["imagens"] else None
                existing = self.existing_record(catalog.video_key(job["url"])) if evidence and not job["item"] else None
                if existing:
                    result = {"ficha": existing, "novo": None}
                if result is None:
                    result = self.pipeline.process(job["url"], self.cookies, route=True, kind=job["tipo_escolhido"],
                                                   on_stage=lambda stage: self.logger.info("etapa %s", stage))
                    # Decisão original do roteador, para medir acertos mesmo após uma correção.
                    receipt = self.pipeline.work_dir(job["url"].strip()) / "classificacao.json"
                    if not job["tipo_escolhido"] and receipt.exists():
                        routed = read_json(receipt)
            if "links" in result:
                urls = result["links"]
                text = None
            elif "duplicada" in result:
                text = "Imagem já recebida."
            elif "ilegivel" in result:
                text = "Não consegui ler a imagem"
            elif "classificacao" in result:
                item = result["item"]
                if evidence or job["imagens"]:
                    self.pipeline.attach_inbox_images(item, evidence or [job["chave"]])
                text = classification_text(result["classificacao"])
            else:
                record = result["ficha"]
                if evidence:
                    record = self.pipeline.attach_images(record["id"], evidence)
                record_id = record["id"]
                text = record_text(record, result["novo"], detail=result.get("novo_no_video"),
                                   cited=result.get("citadas", ()), image=bool(job["imagens"]))
            state = "CONCLUIDO"
        except GitHubRepositoryNotFound:
            text = f"Repositório não encontrado no GitHub: {job['url']}"
            state = "CONCLUIDO"
        except Exception as error:
            with self.connect() as db:
                row = db.execute("SELECT etapa FROM fila WHERE url=?", (job["url"],)).fetchone()
            stage = row["etapa"] if row else ("imagem" if job["imagens"] else "inicialização")
            self.record_error(stage, error)
            if isinstance(error, OllamaUnavailable) and (retry := ollama_retry(job["retentativas"])):
                deadline, notice = retry
                with self.connect() as db:
                    db.execute("""
                        UPDATE telegram_fila SET estado='PENDENTE', retentativas=retentativas+1,
                            disponivel_em=? WHERE id=?
                    """, (deadline, job["id"]))
                    self.reply(db, notice, system=True)
                return True
            detail = compact(ANSI.sub("", str(error))) or type(error).__name__
            text = CLOSED_POST if closed_post(error) else f"Falha em {stage}: {self.telegram.redact(detail)[:350]}"
            state = "ERRO"
        with self.connect() as db:
            db.execute("""
                UPDATE telegram_fila SET estado=?, resposta=?, item=?, versao=?, disponivel_em=0, retentativas=0,
                    tipo_roteador=COALESCE(?, tipo_roteador), motivo_roteador=COALESCE(?, motivo_roteador)
                WHERE id=?
            """, (state, self.telegram.redact(text) if text else None, item, ficha.FORMAT_VERSION,
                  routed.get("tipo"), routed.get("motivo"), job["id"]))
            if urls:
                self.enqueue(db, urls, image=job["chave"])
            if text:
                # Envio do Hub que deu certo não avisa; falha e Reel fechado avisam sempre.
                quiet = bool(item or record_id) and self.from_hub(db, job["id"])
                self.reply(db, text + CLOSED_POST_HINT if text == CLOSED_POST else text, item, record_id, job["url"],
                           quiet=quiet)
        return True

    def deliver_once(self):
        with self.connect() as db:
            # A edição do resumo deve sair antes das mensagens de continuação.
            db.execute("BEGIN")
            action = db.execute("SELECT * FROM telegram_acoes ORDER BY id LIMIT 1").fetchone()
            reply = db.execute("""
                SELECT * FROM telegram_respostas WHERE mensagem IS NULL ORDER BY id LIMIT 1
            """).fetchone()
        if action:
            self.telegram.call(action["metodo"], json.loads(action["dados"]), 15)
            with self.connect() as db:
                db.execute("DELETE FROM telegram_acoes WHERE id=?", (action["id"],))
            return True
        if not reply:
            return False
        if (actions := LINK_SELECTIONS.get(reply["selecao"])):
            message_id = self.telegram.send(reply["texto"], markup=link_markup(actions, cancel=repeated(reply)))
        elif reply["selecao"] == "refazer":
            message_id = self.telegram.send(reply["texto"], markup=REDO_MARKUP)
        elif reply["ficha_id"] and not reply["item"]:
            records, _ = catalog.read_catalog(self.pipeline.root)
            record = records.get(reply["ficha_id"], {})
            assessment = record.get("triagem") or {}
            suggestion = triagem.decision_label(assessment.get("decisao_automatica") or assessment.get("decisao"))
            text = reply["texto"]
            if suggestion in PRIORITIES and assessment.get("decidido_por") != "Heitor":
                text = re.sub(r"(?m)^Prioridade: (Alta|Média|Baixa)", r"Prioridade: \1 (recomendado)", text,
                              count=1)
            message_id = self.telegram.send(text, markup=keyboard(suggestion))
        else:
            message_id = self.telegram.send(reply["texto"])
        with self.connect() as db:
            db.execute("UPDATE telegram_respostas SET mensagem=? WHERE id=?", (message_id, reply["id"]))
        return True

    def record_error(self, stage, error):
        detail = str(error) if isinstance(error, (GitError, OllamaUnavailable)) else type(error).__name__
        if isinstance(error, TelegramError) and error.status is not None:
            detail += f" HTTP {error.status}"
        self.logger.error("erro %s (%s)", stage, detail)
        with self.connect() as db:
            db.execute("UPDATE bot_estado SET ultimo_erro=?", (f"{now()} — {stage} ({detail})",))

    def heartbeat(self, *, startup=False):
        timestamp = time()
        with self.connect() as db:
            if startup:
                previous = db.execute("SELECT heartbeat FROM bot_estado").fetchone()[0]
                if previous is not None and timestamp - previous > OFFLINE_NOTICE:
                    back, left = datetime.fromtimestamp(timestamp), datetime.fromtimestamp(previous)
                    since = f"{left:%H:%M}" if left.date() == back.date() else f"{left:%H:%M de %d/%m}"
                    self.reply(db, f"Bot voltou às {back:%H:%M} (estava fora desde {since})", system=True)
            db.execute("UPDATE bot_estado SET heartbeat=?", (timestamp,))

    def backup_if_due(self, current):
        cutoff = current.date() - timedelta(days=current.time() < wall_time(23, 30))
        day = cutoff.isoformat()
        today = current.date().isoformat()
        with self.connect() as db:
            last, failed_on = db.execute("SELECT dia_backup, falha_backup FROM bot_estado").fetchone()
            if last is None and cutoff != current.date():
                # Primeiro uso antes das 23:30 aguarda o primeiro horário programado.
                db.execute("UPDATE bot_estado SET dia_backup=?", (day,))
                return
        if failed_on == today or last is not None and last >= day:
            return
        failure = None
        try:
            if backup_catalog(self.pipeline.root, self.pipeline.data, today):
                self.logger.info("etapa backup concluído")
        except Exception as error:
            self.record_error("backup", error)
            failure = today
        with self.connect() as db:
            db.execute("UPDATE bot_estado SET dia_backup=?, falha_backup=?", (day, failure))

    def maintain(self, stop):
        while not stop.is_set():
            self.heartbeat()
            self.backup_if_due(datetime.fromisoformat(now()))
            stop.wait(15)

    def run(self, *, wait_ollama=False):
        with exclusive(self.pipeline.data / "telegram.lock", wait=False):
            if wait_ollama:
                self.logger.info("etapa aguardando Ollama")
                try:
                    wait_for_ollama()
                except OSError as error:
                    self.record_error("Ollama", error)
            try:
                self.version = git(self.pipeline.root, "rev-parse", "--short", "HEAD").decode("ascii")
            except GitError as error:
                self.record_error("versão", error)
            self.resume()
            self.started_at = monotonic()
            self.heartbeat(startup=True)
            self.logger.info("etapa bot ligado versão=%s", self.version)
            try:
                self.run_threads()
            except Exception as error:
                self.record_error("execução", error)
                raise
            finally:
                self.heartbeat()
                self.logger.info("etapa bot desligado")

    def run_threads(self):
        stop = Event()
        update_lock = Lock()
        failures = Queue()

        def supervise(target, *args):
            try:
                target(stop, *args)
            except Exception as error:
                failures.put(error)
                stop.set()

        poller = Thread(target=supervise, args=(self.poll, update_lock), daemon=True)
        worker = Thread(target=supervise, args=(self.work,))
        summaries = Thread(target=supervise, args=(self.work_summaries,))
        maintenance = Thread(target=supervise, args=(self.maintain,))
        for thread in (poller, worker, summaries, maintenance):
            thread.start()
        try:
            while not stop.is_set():
                try:
                    if not self.deliver_once():
                        stop.wait(0.25)
                except TelegramError as error:
                    self.wait_retry(stop, "envio Telegram", error)
        except KeyboardInterrupt:
            pass
        finally:
            # Após a parada, o long poll pendente já não pode aplicar atualizações.
            with update_lock:
                stop.set()
            for thread in (worker, summaries, maintenance):
                thread.join()
        try:
            error = failures.get_nowait()
        except Empty:
            return
        raise error

    def poll(self, stop, update_lock):
        while not stop.is_set():
            try:
                updates = self.telegram.updates(self.offset())
            except TelegramError as error:
                self.wait_retry(stop, "consulta Telegram", error)
                continue
            for update in sorted(updates, key=lambda update: update["update_id"]):
                with update_lock:
                    if stop.is_set():
                        return
                    self.handle_update(update)

    def work(self, stop):
        while not stop.is_set():
            if not self.classification_once() and not self.work_once():
                stop.wait(0.25)

    def work_summaries(self, stop):
        while not stop.is_set():
            if not self.summary_once():
                stop.wait(0.25)

    def wait_retry(self, stop, stage, error):
        self.record_error(stage, error)
        if error.status in {400, 401, 403, 404, 409}:
            raise error
        stop.wait(error.retry or 5)


def run(pipeline, cookies=None, *, wait_ollama=False):
    logger = event_log(pipeline.data)
    try:
        try:
            token, chat_id = read_credentials()
        except RuntimeError:
            logger.error("erro credenciais do Telegram indisponíveis")
            raise
        Bot(pipeline, Telegram(token, chat_id), cookies, logger).run(wait_ollama=wait_ollama)
    finally:
        for handler in logger.handlers:
            handler.close()
