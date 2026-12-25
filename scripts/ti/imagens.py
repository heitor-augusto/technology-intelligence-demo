import hashlib
import re
from pathlib import Path

from .storage import read_json, write_json


IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}
EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
URL = re.compile(
    r"(?<![\w.@/-])(?:https?://[^\s<>\]}]+|"
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}/"
    r"(?=[^\s<>\]}/?#]*[a-z0-9])[^\s<>\]}]+)",
    re.IGNORECASE,
)
GITHUB_REPO = re.compile(r"(?<![\w./@-])([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)/([A-Za-z0-9_.-]+)(?![\w/-])")
NON_REPO_PAIRS = {
    "e/ou", "and/or",
    "km/h", "km/hr", "mi/h", "m/s", "m/s2", "cm/s", "mm/s", "ft/s", "ft/min",
    "r/min", "rev/min", "kg/h", "g/l", "mg/l", "mg/dl", "mg/kg", "ml/min", "l/min",
    "kb/s", "mb/s", "gb/s",
}
ASCII_LETTER = re.compile(r"[A-Za-z]")


def attachment(message):
    if photos := message.get("photo"):
        return max(photos, key=lambda photo: photo["width"] * photo["height"])["file_id"]
    document = message.get("document") or {}
    mime = document.get("mime_type")
    suffix = Path(document.get("file_name", "")).suffix.lower()
    if mime in IMAGE_TYPES or mime in {None, "application/octet-stream"} and suffix in EXTENSIONS:
        return document["file_id"]
    return None


def image_links(text):
    for match in URL.finditer(text):
        url = match[0].rstrip(".,;:!?'\"`*")
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        yield url if "://" in url else "https://" + url


def ocr_links(text):
    yield from image_links(text)
    for match in GITHUB_REPO.finditer(URL.sub(" ", text)):
        owner, repo = match.groups()
        repo = repo.rstrip(".")
        pair = f"{owner}/{repo}"
        if (len(repo) >= 2 and ASCII_LETTER.search(owner) and ASCII_LETTER.search(repo)
                and pair.lower() not in NON_REPO_PAIRS):
            yield f"https://github.com/{pair}"


def download(work, file_id, telegram):
    stem = hashlib.sha256(file_id.encode()).hexdigest()
    path = next(work.glob(f"{stem}.*"), None)
    if path and path.suffix in EXTENSIONS:
        return path, hashlib.sha256(path.read_bytes()).hexdigest()
    data = telegram.download_image(file_id)
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        suffix = ".png"
    elif data.startswith(b"\xff\xd8\xff"):
        suffix = ".jpg"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        suffix = ".webp"
    else:
        raise ValueError("O arquivo não é uma imagem PNG, JPEG ou WebP.")
    path = work / (stem + suffix)
    pending = work / (stem + ".part")
    pending.write_bytes(data)
    pending.replace(path)
    return path, hashlib.sha256(data).hexdigest()


def extract(work, images, messages, ollama):
    metadata_path = work / "metadados.json"
    if metadata_path.exists():
        return read_json(metadata_path)
    ocr = []
    transcript = []
    for sha, path in images.items():
        analysis_path = work / f"{sha}.json"
        if not analysis_path.exists():
            write_json(analysis_path, {"texto": ollama.ocr(path).strip(),
                                       "descricao": ollama.describe_image(path).strip()})
        analysis = read_json(analysis_path)
        ocr.append({"imagem": path.name, "texto": analysis["texto"]})
        transcript.extend([analysis["texto"], analysis["descricao"]])
    captions = list(dict.fromkeys(message["caption"] for message in messages if message["caption"]))
    metadata = {
        "tipo": "imagem", "url_original": None, "title": "Imagem do Telegram",
        "imagens": [{"arquivo": path.name, "sha256": sha} for sha, path in images.items()],
        "description": "\n".join(captions),
    }
    write_json(work / "ocr.json", ocr)
    write_json(work / "transcricao.json", {"metodo": "imagem", "idioma": None, "segmentos": [
        {"inicio_s": 0, "fim_s": 0, "texto": entry} for entry in [*transcript, *captions] if entry
    ]})
    write_json(work / "tipo.json", {"tipo": "imagem"})
    write_json(metadata_path, metadata)
    return metadata
