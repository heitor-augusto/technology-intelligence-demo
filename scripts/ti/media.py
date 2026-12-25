import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import DownloadError

from .storage import read_json, write_json


INSTAGRAM_PHOTOS = "fotos_instagram"
INSTAGRAM_NO_VIDEO = "There is no video in this post"
PHOTO_DOWNLOAD_ERROR = "Não consegui baixar as fotos do Instagram. Verifique o acesso ao post e os cookies do bot."


class InstagramPhotoError(RuntimeError):
    pass


class InstagramPostYoutubeDL(YoutubeDL):
    def save_cookies(self):
        # O yt-dlp normalmente regrava o arquivo de cookies ao fechar.
        pass

    def process_ie_result(self, ie_result, download=True, extra_info=None):
        # O Instagram entrega carrosséis como playlists que podem conter só fotos.
        if ie_result.get("extractor_key") == "Instagram" and ie_result.get("_type") == "playlist":
            entries = ie_result.get("entries")
            if isinstance(entries, list) and entries and all(
                entry.get("formats") == [] and entry.get("thumbnails") for entry in entries
            ):
                raise DownloadError(INSTAGRAM_NO_VIDEO)
        return super().process_ie_result(ie_result, download, extra_info)


def instagram_post(url):
    parts = urlsplit(url)
    return (parts.hostname in {"instagram.com", "www.instagram.com", "m.instagram.com"}
            and re.fullmatch(r"/p/[\w-]+/?", parts.path) is not None)


def run_photo_downloader(module, args, folder, timeout):
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    try:
        result = subprocess.run(
            [str(python), "-m", module, *args], stdin=subprocess.DEVNULL, capture_output=True,
            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InstagramPhotoError(PHOTO_DOWNLOAD_ERROR) from error
    images = sorted(
        (path for path in folder.iterdir() if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".avif"}),
        key=lambda path: (len(path.stem), path.name),
    )
    if result.returncode or not images:
        raise InstagramPhotoError(PHOTO_DOWNLOAD_ERROR)
    return images


def gallery_dl_photos(url, folder, cookies):
    args = [
        "--config-ignore", "--no-input", "--write-metadata", "-o", "cookies-update=false",
        "-o", "videos=false", "--http-timeout", "20", "--retries", "1",
        "-D", str(folder), "-f", "{num:04}.{extension}",
    ]
    if cookies is not None:
        args.extend(["--cookies", str(cookies)])
    images = run_photo_downloader("gallery_dl", [*args, url], folder, timeout=180)
    try:
        post = read_json(images[0].with_suffix(images[0].suffix + ".json"))
        return images, post["description"].strip(), post.get("username")
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
        raise InstagramPhotoError(PHOTO_DOWNLOAD_ERROR) from error


def instaloader_photos(shortcode, folder):
    images = run_photo_downloader("instaloader", [
        "--quiet", "--no-videos", "--no-video-thumbnails", "--no-metadata-json",
        "--max-connection-attempts", "1", "--request-timeout", "20",
        "--dirname-pattern", str(folder), "--filename-pattern", "post",
        "--post-metadata-txt={owner_username}", "--post-metadata-txt={caption}",
        "--", f"-{shortcode}",
    ], folder, timeout=90)
    try:
        author, _, caption = (folder / "post.txt").read_text(encoding="utf-8").partition("\n")
    except (OSError, UnicodeError) as error:
        raise InstagramPhotoError(PHOTO_DOWNLOAD_ERROR) from error
    return images, caption.strip(), author.strip()


def download_instagram_photos(url, work, cookies, recognize):
    shortcode = urlsplit(url).path.strip("/").split("/")[-1]
    post_url = f"https://www.instagram.com/p/{shortcode}/"
    with TemporaryDirectory(prefix="ti-instagram-") as folder:
        gallery_dir = Path(folder) / "gallery"
        gallery_dir.mkdir()
        try:
            images, caption, author = gallery_dl_photos(post_url, gallery_dir, cookies)
        except InstagramPhotoError:
            # O Instaloader não recebe o arquivo Netscape do bot pela linha de comando.
            if cookies is not None:
                raise
            loader_dir = Path(folder) / "instaloader"
            loader_dir.mkdir()
            images, caption, author = instaloader_photos(shortcode, loader_dir)
        texts = [{"imagem": path.name, "texto": recognize(path).strip()} for path in images]
        write_json(work / "ocr.json", texts)
    return {
        "midia": INSTAGRAM_PHOTOS, "description": caption, "descricao": caption,
        "uploader": author, "extractor_key": "Instagram",
    }


def run(args):
    result = subprocess.run(
        args, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"{Path(args[0]).name} saiu com código {result.returncode}: {detail[-2000:]}")
    return result.stdout


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


CAPTION_TIME = r"(?:\d{2,}:)?\d{2}:\d{2}[.,]\d{3}"
CUE = re.compile(rf"^({CAPTION_TIME})\s+-->\s+({CAPTION_TIME})(?:\s|$)")
GLOSSARY = Path(__file__).resolve().parents[2] / "config/glossario.txt"


def seconds(timestamp):
    total = 0.0
    for part in timestamp.replace(",", ".").split(":"):
        total = total * 60 + float(part)
    return round(total, 3)


def timed_captions(text):
    cues = []
    prior_lines = set()
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        lines = block.splitlines()
        for index, line in enumerate(lines[:2]):
            timing = CUE.match(line.strip())
            if timing:
                break
        else:
            continue
        start, end = map(seconds, timing.groups())
        found = list(dict.fromkeys(filter(None, (
            html.unescape(re.sub(r"<[^>]+>", "", item)).strip() for item in lines[index + 1:]
        ))))
        if cues and start <= cues[-1]["fim_s"] + 0.1:
            found = [item for item in found if item not in prior_lines]
        if found:
            cues.append({"inicio_s": start, "fim_s": end, "texto": " ".join(found)})
            prior_lines = set(found)
    return cues


def caption_tracks(info):
    original = info.get("language") or ""

    def preference(lang):
        if lang.endswith("-orig") or original and lang == original:
            return 0
        return {"pt": 1, "en": 2}.get(lang.split("-")[0], 3)

    for key in ("subtitles", "automatic_captions"):
        tracks = info.get(key) or {}
        for lang in sorted(tracks, key=preference):
            if lang == "live_chat":
                continue
            for track in tracks[lang]:
                if track.get("ext") in {"vtt", "srt"} and track.get("url"):
                    if key == "automatic_captions" and "tlang" in parse_qs(urlsplit(track["url"]).query):
                        continue
                    yield lang, track
                    break


def download(url, work, cookies):
    finished = []
    options = {
        "quiet": True, "noprogress": True, "noplaylist": True, "extract_flat": "in_playlist",
        "socket_timeout": 30, "format": "b[height<=720]/bv*[height<=720]+ba/b/bv*+ba",
        "outtmpl": str(work / "video.%(ext)s"), "post_hooks": [finished.append],
        "js_runtimes": {name: {} for name in ("deno", "node") if shutil.which(name)},
    }
    downloader = YoutubeDL
    if instagram_post(url):
        downloader = InstagramPostYoutubeDL
        if cookies is not None:
            options["cookiefile"] = str(cookies)
    elif cookies is not None:
        options["cookiefile"] = io.StringIO(cookies.read_text(encoding="utf-8-sig"))
    with downloader(options) as yt:
        info = yt.extract_info(url, download=True)
        if not finished or len(finished) != 1 or not Path(finished[0]).is_file():
            raise RuntimeError("O link precisa produzir um único vídeo.")
        video = Path(finished[0])
        captions = {"metodo": None, "idioma": None, "segmentos": []}
        errors = []
        for lang, track in caption_tracks(info):
            try:
                with yt.urlopen(Request(track["url"], headers=track.get("http_headers"))) as response:
                    segments = timed_captions(response.read().decode("utf-8-sig"))
            except (RequestError, UnicodeError) as error:
                errors.append(f"{lang}: {type(error).__name__}")
                continue
            if segments:
                captions = {"metodo": "legenda", "idioma": lang, "segmentos": segments}
                break
    metadata = {name: info.get(name) for name in (
        "id", "title", "description", "webpage_url", "duration", "upload_date",
        "uploader", "channel", "extractor_key", "language", "tags",
    )}
    metadata.update({"sha256_video": file_sha256(video), "arquivo_video": video.name})
    if errors:
        metadata["erros_legendas"] = errors
    return metadata, captions


def whisper_executable():
    default = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / (
        "Subtitle Edit/SpeechToText/Purfview-Faster-Whisper-XXL/faster-whisper-xxl.exe"
    )
    return Path(os.environ.get("TI_WHISPER_EXE", default))


def transcribe(video, work):
    stream_info = json.loads(run([
        "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=index",
        "-of", "json", str(video),
    ]))
    if not stream_info.get("streams"):
        return []
    wav = work / "audio.wav"
    run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(video),
        "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav),
    ])
    output = work / "audio.srt"
    output.unlink(missing_ok=True)
    exe = whisper_executable()
    model_dir = Path(os.environ.get("TI_WHISPER_MODELS", exe.parent / "_models"))
    terms = [line.strip() for line in GLOSSARY.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    run([
        str(exe), str(wav), "--model", "large-v2", "--model_dir", str(model_dir),
        "--device", "cuda", "--compute_type", "float16",
        "--initial_prompt", ", ".join(terms),
        "--word_timestamps", "False", "--output_dir", str(work), "--beep_off", "--output_format", "srt",
    ])
    return timed_captions(output.read_text(encoding="utf-8-sig")) if output.exists() else []


def ocr_frames(video, work, recognize):
    directory = work / "quadros"
    manifest = directory / "quadros.json"
    if not manifest.exists():
        directory.mkdir(exist_ok=True)
        for incomplete in directory.glob("quadro-*.png"):
            incomplete.unlink()
        run([
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(video),
            "-an", "-vf", "select=isnan(prev_selected_t)+gte(t-prev_selected_t\\,3)",
            "-fps_mode", "vfr", "-frames:v", "40", str(directory / "quadro-%03d.png"),
        ])
        write_json(manifest, sorted(path.name for path in directory.glob("quadro-*.png")))
    found = []
    seen = set()
    for index, name in enumerate(read_json(manifest)):
        image = directory / name
        checkpoint = image.with_suffix(".json")
        if not checkpoint.exists():
            write_json(checkpoint, recognize(image))
        lines = []
        for line in read_json(checkpoint).splitlines():
            line = " ".join(line.split())
            key = line.casefold()
            if line and key not in seen:
                lines.append(line)
                seen.add(key)
        if lines:
            found.append({"tempo_aprox_s": index * 3, "texto": "\n".join(lines)})
    return found


def extract_text(work, metadata, ocr):
    transcription = work / "transcricao.json"
    video = work / metadata["arquivo_video"]
    if not transcription.exists():
        text = read_json(work / "legenda.json")
        if not text["segmentos"]:
            text.update({"metodo": "whisper", "segmentos": transcribe(video, work)})
        write_json(transcription, text)
    text = read_json(transcription)
    words = sum(len(re.findall(r"\b[^\W_]+\b", cue["texto"])) for cue in text["segmentos"])
    output = work / "ocr.json"
    if not output.exists():
        write_json(output, ocr_frames(video, work, ocr) if words < 60 else [])
    if video.is_file():
        save_audio(video, work / "audio.opus")
    for artifact in work.glob("video.*"):
        if artifact.is_file():
            artifact.unlink(missing_ok=True)
    (work / "audio.wav").unlink(missing_ok=True)


def save_audio(video, output):
    if output.exists():
        return
    info = json.loads(run([
        "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=index",
        "-of", "json", str(video),
    ]))
    if not info.get("streams"):
        return
    pending = output.with_name("audio-parcial.opus")
    run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(video),
        "-vn", "-map", "0:a:0", "-ac", "1", "-c:a", "libopus", "-b:a", "32k", str(pending),
    ])
    pending.replace(output)
