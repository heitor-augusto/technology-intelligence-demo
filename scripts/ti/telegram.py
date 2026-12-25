import http.client
import json
import re
import socket
import subprocess
from contextlib import ExitStack, closing
from urllib.parse import quote


def connect_telegram(address, timeout, source_address=None):
    candidates = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    last_error = OSError("Nenhum endereço disponível para a API do Telegram.")
    # Nesta rede o DNS retorna IPv6, mas a conexão expira antes de tentar IPv4.
    for family, kind, protocol, _, peer in sorted(candidates, key=lambda entry: entry[0] != socket.AF_INET):
        try:
            with ExitStack() as pending:
                sock = socket.socket(family, kind, protocol)
                pending.callback(sock.close)
                sock.settimeout(timeout)
                if source_address is not None:
                    sock.bind(source_address)
                sock.connect(peer)
                pending.pop_all()
                return sock
        except OSError as error:
            last_error = error
    raise last_error


def telegram_https(timeout):
    connection = http.client.HTTPSConnection("api.telegram.org", timeout=timeout)
    # HTTPSConnection continua usando o hostname para SNI e validação do certificado.
    connection._create_connection = connect_telegram
    return connection


def read_credentials():
    # O Windows PowerShell restaura o SecureString com o DPAPI do usuário atual.
    script = r"""
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1')
function Read-Credential([string]$path) {
    $secure = ConvertTo-SecureString -String ([IO.File]::ReadAllText($path).Trim())
    $pointer = [IntPtr]::Zero
    try {
        $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    } finally {
        if ($pointer -ne [IntPtr]::Zero) {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        }
        $secure.Dispose()
    }
}
$config = 'C:\AI-Labs\Orquestra-Notify\Config'
@{
    token = Read-Credential (Join-Path $config 'telegram_token.enc')
    chat = Read-Credential (Join-Path $config 'telegram_chat_id.enc')
} | ConvertTo-Json -Compress
"""
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(result.stdout)
        if re.fullmatch(r"\d{5,20}:[A-Za-z0-9_-]{20,100}", data["token"]) and re.fullmatch(
            r"-?\d{1,20}", data["chat"]
        ):
            return data["token"], int(data["chat"])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    raise RuntimeError("Credenciais do Orquestra-Notify indisponíveis para o usuário Windows atual.")


class TelegramError(RuntimeError):
    def __init__(self, operation, status=None, retry=0):
        super().__init__(f"Telegram {operation}: HTTP {status}." if status else
                         f"Telegram {operation}: falha de rede ou resposta inválida.")
        self.status = status
        self.retry = retry


class Telegram:
    def __init__(self, token, chat_id):
        self.token = token
        self.chat_id = chat_id

    def redact(self, text):
        return text.replace(self.token, "[credencial removida]")

    def call(self, operation, payload, timeout):
        # Requisição direta, sem redirecionamento nem logs de URLs com o token.
        try:
            with closing(telegram_https(timeout)) as connection:
                connection.request(
                    "POST", f"/bot{self.token}/{operation}", json.dumps(payload).encode(),
                    {"Content-Type": "application/json"},
                )
                with connection.getresponse() as response:
                    status = response.status
                    data = json.loads(response.read())
        except (OSError, http.client.HTTPException, ValueError):
            raise TelegramError(operation) from None
        if status != 200 or data.get("ok") is not True:
            description = data.get("description", "").lower()
            if status == 400 and (
                (operation.startswith("editMessage") and "message is not modified" in description)
                or (operation == "answerCallbackQuery" and "query is too old" in description)
            ):
                return None
            retry = (data.get("parameters") or {}).get("retry_after", 0)
            raise TelegramError(operation, status, retry)
        return data["result"]

    def updates(self, offset):
        return self.call("getUpdates", {
            "offset": offset, "timeout": 50, "allowed_updates": ["message", "callback_query"],
        }, 60)

    def download_image(self, file_id):
        limit = 20 * 1024 * 1024
        file = self.call("getFile", {"file_id": file_id}, 15)
        path = file.get("file_path")
        if not path or (file.get("file_size") or 0) > limit:
            raise TelegramError("getFile")
        try:
            with closing(telegram_https(60)) as connection:
                connection.request("GET", f"/file/bot{self.token}/{quote(path)}")
                with connection.getresponse() as response:
                    if response.status != 200:
                        raise TelegramError("download", response.status)
                    data = response.read(limit + 1)
        except (OSError, http.client.HTTPException):
            raise TelegramError("download") from None
        if len(data) > limit:
            raise TelegramError("download")
        return data

    def send(self, text, markup=None):
        payload = {
            "chat_id": self.chat_id, "text": text, "link_preview_options": {"is_disabled": True},
        }
        if markup is not None:
            payload["reply_markup"] = markup
        result = self.call("sendMessage", payload, 15)
        return result["message_id"]
