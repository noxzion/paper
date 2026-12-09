import io
import shutil
import subprocess
from functools import cached_property
from http.client import parse_headers
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.networking import Request, Response
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import parse_http_range

from .metadata import YOUTUBE_HOSTS

METADATA_TIMEOUT = 6
METADATA_HOSTS = (*YOUTUBE_HOSTS, "youtubei.googleapis.com", "manifest.googlevideo.com")
MEDIA_CHUNK_SIZE = 2 * 1024 * 1024


def curl_request(curl, request, timeout=METADATA_TIMEOUT, *, max_size=None):
    with TemporaryDirectory(prefix="ppr-http-") as folder:
        header_path = Path(folder) / "headers"
        command = [
            curl,
            "--disable",
            "--globoff",
            "--http1.1",
            "--compressed",
            "--silent",
            "--show-error",
            "--max-time",
            str(timeout),
            "--location",
            "--max-redirs",
            "5",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--dump-header",
            str(header_path),
            "--write-out",
            "\n%{response_code}\n%{url_effective}",
        ]
        if max_size is not None:
            command.extend(("--max-filesize", str(max_size)))
        for name, value in request.headers.items():
            command.extend(("--header", f"{name}: {value}"))
        data = request.data
        if request.method == "POST":
            command.extend(("--data-binary", "@-"))
            data = data or b""
        command.extend(("--", request.url))
        try:
            result = subprocess.run(
                command,
                input=data,
                capture_output=True,
                check=True,
                timeout=timeout + 1,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise TransportError(
                detail or f"curl exited with status {exc.returncode}", cause=exc
            ) from exc
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise TransportError(cause=exc) from exc

        content, status, url = result.stdout.rsplit(b"\n", 2)
        final_block = (
            header_path.read_bytes().rstrip(b"\r\n").rsplit(b"\r\n\r\n", 1)[-1]
        )
        _, _, fields = final_block.partition(b"\r\n")
        headers = parse_headers(io.BytesIO(fields))
        response = Response(
            io.BytesIO(content), url.decode("utf-8"), headers, status=int(status)
        )
        if response.status >= 400:
            raise HTTPError(response)
        return response


class PlayerDownloader(YoutubeDL):
    def __init__(self, params=None):
        params = dict(params or {})
        if self.curl:
            params.setdefault("http_chunk_size", MEDIA_CHUNK_SIZE)
        super().__init__(params)

    @cached_property
    def curl(self):
        return shutil.which("curl")

    def urlopen(self, request):
        if isinstance(request, str):
            request = Request(request)
        if self.curl and isinstance(request, Request):
            target = urlsplit(request.url)
            if (
                target.scheme == "https"
                and target.hostname
                and target.username is None
                and request.method in ("GET", "POST")
                and (request.data is None or isinstance(request.data, bytes))
                and "Authorization" not in request.headers
                and "Cookie" not in request.headers
            ):
                timeout = request.extensions.get("timeout") or METADATA_TIMEOUT
                if target.hostname in METADATA_HOSTS:
                    return curl_request(self.curl, request, timeout)
                if (
                    target.hostname.endswith(".googlevideo.com")
                    and target.path == "/videoplayback"
                ):
                    start, end, _ = parse_http_range(request.headers.get("Range"))
                    if (
                        start is not None
                        and end is not None
                        and 0 < end - start + 1 <= MEDIA_CHUNK_SIZE
                    ):
                        return curl_request(
                            self.curl, request, timeout, max_size=end - start + 1
                        )
        return super().urlopen(request)
