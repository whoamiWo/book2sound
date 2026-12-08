"""Integration test for the openai_compat backend against a local fake server.

A stdlib ``http.server`` returns a real WAV (PCM sine tone) so the whole path —
HTTP JSON → WAV bytes → ffmpeg decode → 24 kHz mono PCM → FLAC cache → M4B —
is exercised without any external service.
"""

from __future__ import annotations

import io
import json
import math
import shutil
import struct
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from click.testing import CliRunner

from soundbook.cli import cli

pytestmark = pytest.mark.e2e

need_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None,
                                 reason="ffmpeg not installed")

LONG = ("这是一段足够长的正文，用来确保章节不会被误判为辅文。"
        "山风穿过松林，发出低沉的声响，像是有人在远处低声说话。" * 12)


def _wav(sample_rate: int = 22050, seconds: float = 0.25, freq: float = 440.0) -> bytes:
    """A real, non-silent mono WAV — different rate on purpose, to test resampling."""

    n = int(sample_rate * seconds)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        frames = b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / sample_rate)))
            for i in range(n)
        )
        wav.writeframes(frames)
    return buf.getvalue()


class _Handler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    authorizations: list[str | None] = []
    body_bytes: bytes | None = None
    declared_size: int | None = None

    def log_message(self, *args):  # silence test output
        pass

    def do_POST(self):
        if not self.path.endswith("/audio/speech"):
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).requests.append(payload)
        type(self).authorizations.append(self.headers.get("Authorization"))
        body = type(self).body_bytes if type(self).body_bytes is not None else _wav()
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        size = type(self).declared_size
        self.send_header("Content-Length", str(size if size is not None else len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass


@pytest.fixture()
def speech_server():
    _Handler.requests = []
    _Handler.authorizations = []
    _Handler.body_bytes = None
    _Handler.declared_size = None
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", _Handler.requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _invoke(args, home):
    runner = CliRunner()
    return runner.invoke(cli, args,
                         env={"SOUNDBOOK_HOME": str(home / "home"),
                              "SOUNDBOOK_CACHE_DIR": str(home / "cache")},
                         catch_exceptions=False)


@need_ffmpeg
def test_openai_compat_synth_resamples_to_24k_mono(speech_server, home):
    endpoint, requests = speech_server
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    backend = OpenAICompatBackend(TTSConfig(backend="openai_compat", endpoint=endpoint,
                                            voice="cosyvoice-zh"))
    pcm = backend.synth("测试一句话。")
    assert requests and requests[0]["input"] == "测试一句话。"
    assert requests[0]["voice"] == "cosyvoice-zh"
    assert requests[0]["response_format"] == "wav"
    # 0.25 s @ 24 kHz mono s16le = 12000 bytes
    assert len(pcm) == 12_000


@need_ffmpeg
@pytest.mark.parametrize("name, expected", [
    ("SOUNDBOOK_TTS_API_KEY", "Bearer preferred"),
    ("OPENAI_API_KEY", "Bearer openai"),
])
def test_openai_compat_sends_bearer_auth(speech_server, home, monkeypatch, name, expected):
    endpoint, requests = speech_server
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    monkeypatch.delenv("SOUNDBOOK_TTS_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv(name, expected.removeprefix("Bearer "))
    if name == "SOUNDBOOK_TTS_API_KEY":
        monkeypatch.setenv("OPENAI_API_KEY", "fallback")

    backend = OpenAICompatBackend(TTSConfig(backend="openai_compat", endpoint=endpoint))
    backend.synth("测试认证。")
    assert requests
    assert _Handler.authorizations[-1] == expected


def test_api_key_is_not_forwarded_through_redirects(monkeypatch):
    from soundbook.tts.openai_compat import OpenAICompatBackend

    received: list[str | None] = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path == "/stolen":
                received.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(307)
            self.send_header("Location", "/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("SOUNDBOOK_TTS_API_KEY", "secret")
        backend = OpenAICompatBackend()
        backend.endpoint = f"http://127.0.0.1:{server.server_address[1]}/v1"
        with pytest.raises(RuntimeError, match="TTS endpoint failed"):
            backend.synth("正文")
        assert received == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@need_ffmpeg
def test_openai_compat_rejects_oversized_stream(home, monkeypatch):
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    class Response:
        headers = {"Content-Length": "1"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            assert limit == 5
            return b"12345"

    monkeypatch.setattr("soundbook.tts.openai_compat.urllib.request.OpenerDirector.open",
                        lambda *args, **kwargs: Response())
    monkeypatch.setattr("soundbook.tts.openai_compat.MAX_RESPONSE_BYTES", 4)
    backend = OpenAICompatBackend(TTSConfig(backend="openai_compat",
                                            endpoint="http://localhost/v1",
                                            voice="cosyvoice-zh"))
    with pytest.raises(RuntimeError, match="response exceeds"):
        backend.synth("测试一句话。")


@need_ffmpeg
def test_openai_compat_rejects_negative_content_length(home, monkeypatch):
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    class Response:
        headers = {"Content-Length": "-1"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, limit):
            return b""

    monkeypatch.setattr("soundbook.tts.openai_compat.urllib.request.OpenerDirector.open",
                        lambda *args, **kwargs: Response())
    backend = OpenAICompatBackend(TTSConfig(backend="openai_compat",
                                            endpoint="http://localhost/v1"))
    with pytest.raises(RuntimeError, match="invalid Content-Length"):
        backend.synth("测试一句话。")


@need_ffmpeg
def test_openai_compat_rejects_oversized_response(speech_server, home, monkeypatch):
    endpoint, _ = speech_server
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    _Handler.body_bytes = b"not wav"
    _Handler.declared_size = 5
    monkeypatch.setattr("soundbook.tts.openai_compat.MAX_RESPONSE_BYTES", 4)
    backend = OpenAICompatBackend(TTSConfig(backend="openai_compat", endpoint=endpoint,
                                            voice="cosyvoice-zh"))
    with pytest.raises(RuntimeError, match="response exceeds"):
        backend.synth("测试一句话。")


@need_ffmpeg
@pytest.mark.parametrize("endpoint", ["notaurl", "127.0.0.1:8000/v1", "ftp://host/v1",
                                     "http://"])
def test_openai_compat_rejects_malformed_endpoint(home, endpoint):
    """A bad --endpoint must fail as 'engine unavailable' before synthesis."""

    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    with pytest.raises(ValueError, match="must be an http\\(s\\) URL"):
        OpenAICompatBackend(TTSConfig(backend="openai_compat", endpoint=endpoint))

    from helpers import Chapter, make_epub

    book = make_epub(home / "bad-endpoint.epub", [Chapter("第1章", [LONG])])
    result = _invoke(["run", str(book), "--tts", "openai_compat",
                      "--endpoint", endpoint, "-o", str(home / "bad.m4b")], home)
    assert result.exit_code == 4, result.output
    assert "TTS endpoint must be an http(s) URL" in result.output
    assert not (home / "bad.m4b").exists()


def test_openai_compat_rejects_credentials_and_query_in_endpoint():
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    for endpoint in ("https://user:secret@example.test/v1",
                     "https://example.test/v1?key=secret",
                     "https://example.test/v1#fragment"):
        with pytest.raises(ValueError, match="credentials, query or fragment"):
            OpenAICompatBackend(TTSConfig(backend="openai", endpoint=endpoint))


def test_openai_compat_rejects_empty_model_and_voice(monkeypatch):
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    monkeypatch.setenv("SOUNDBOOK_TTS_MODEL", " ")
    with pytest.raises(ValueError, match="model and voice"):
        OpenAICompatBackend(TTSConfig(backend="openai"))
    monkeypatch.setenv("SOUNDBOOK_TTS_MODEL", "tts-1")
    monkeypatch.setenv("SOUNDBOOK_TTS_VOICE", " ")
    with pytest.raises(ValueError, match="model and voice"):
        OpenAICompatBackend(TTSConfig(backend="openai"))


def test_openai_compat_empty_endpoint_is_rejected(home, monkeypatch):
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    monkeypatch.delenv("SOUNDBOOK_TTS_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    with pytest.raises(ValueError, match="must not be empty"):
        OpenAICompatBackend(TTSConfig(backend="openai_compat", endpoint=""))

    monkeypatch.setenv("SOUNDBOOK_TTS_URL", "")
    with pytest.raises(ValueError, match="must not be empty"):
        OpenAICompatBackend(TTSConfig(backend="openai_compat"))


def test_openai_compat_invalid_rate_is_rejected_before_request(home):
    from soundbook.config import TTSConfig
    from soundbook.tts.openai_compat import OpenAICompatBackend

    for rate in (0.0, -1.0, math.nan, math.inf):
        with pytest.raises(ValueError, match="finite positive"):
            OpenAICompatBackend(TTSConfig(backend="openai_compat", rate=rate))

    for timeout in (0.0, -1.0, math.nan, math.inf):
        with pytest.raises(ValueError, match="timeout must be a finite positive"):
            OpenAICompatBackend(TTSConfig(backend="openai_compat", timeout_s=timeout))


@need_ffmpeg
def test_openai_compat_full_run(speech_server, home):
    endpoint, requests = speech_server
    from helpers import Chapter, make_epub

    book = make_epub(home / "remote.epub",
                     [Chapter(f"第{i + 1}章 远程合成", [LONG, LONG]) for i in range(3)])
    out = home / "remote.m4b"
    result = _invoke(["run", str(book), "--tts", "openai_compat",
                      "--endpoint", endpoint, "--voice", "cosyvoice-zh",
                      "-o", str(out)], home)
    assert result.exit_code == 0, result.output
    assert out.is_file()
    assert len(requests) > 3

    from soundbook.assemble.m4b import probe_chapters

    assert len(probe_chapters(out)) == 3

    # Second run: fully cached, no further HTTP calls.
    before = len(requests)
    again = _invoke(["run", str(book), "--tts", "openai_compat",
                     "--endpoint", endpoint, "--voice", "cosyvoice-zh",
                     "-o", str(out)], home)
    assert again.exit_code == 0, again.output
    assert "up to date" in again.output
    assert len(requests) == before


@need_ffmpeg
def test_openai_compat_unreachable_endpoint_exits_4(home):
    from helpers import Chapter, make_epub

    book = make_epub(home / "unreachable.epub", [Chapter("第一章", [LONG, LONG])])
    result = _invoke(["run", str(book), "--tts", "openai_compat",
                      "--endpoint", "http://127.0.0.1:1/v1",
                      "--max-retries", "1", "--allow-incomplete"], home)
    # Segment-level connection failures are exit 2; backend construction
    # failures (import errors) are exit 4. Either way: no traceback, no hang.
    assert result.exit_code in (2, 4), result.output
