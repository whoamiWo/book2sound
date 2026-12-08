"""OpenAI-compatible ``/v1/audio/speech`` backend (plan stage 5).

Deliberately endpoint-agnostic: any server that answers the OpenAI speech
contract (CosyVoice wrappers, vLLM, local gateways) works.  No image name or
model name is baked in beyond the OpenAI defaults; both are overridable.
"""

from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request

from soundbook.config import TTSConfig
from soundbook.models import EngineInfo
from soundbook.util.audio import decode_to_pcm

MAX_RESPONSE_BYTES = 64 * 1024 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class OpenAICompatBackend:
    def __init__(self, config: TTSConfig | None = None) -> None:
        self.config = config or TTSConfig()
        rate = self.config.rate
        if rate is None or not math.isfinite(rate) or rate <= 0:
            raise ValueError("TTS rate must be a finite positive number")
        timeout = self.config.timeout_s
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("TTS timeout must be a finite positive number")
        configured_endpoint = next(
            (value for value in (
                self.config.endpoint,
                os.environ.get("SOUNDBOOK_TTS_URL"),
                os.environ.get("OPENAI_BASE_URL"),
            ) if value is not None),
            None,
        )
        self.endpoint = (configured_endpoint or "http://127.0.0.1:8000/v1").rstrip("/")
        if configured_endpoint is not None and not configured_endpoint.strip():
            raise ValueError("TTS endpoint must not be empty")
        parts = urllib.parse.urlsplit(self.endpoint)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError(
                f"TTS endpoint must be an http(s) URL, got {self.endpoint!r}")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("TTS endpoint must not contain credentials, query or fragment")
        self.model = os.environ.get("SOUNDBOOK_TTS_MODEL", "tts-1")
        self.voice = self.config.voice or os.environ.get("SOUNDBOOK_TTS_VOICE", "alloy")
        if not self.model.strip() or not self.voice.strip():
            raise ValueError("TTS model and voice must not be empty")

    def info(self) -> EngineInfo:
        return EngineInfo(
            name="openai_compat",
            model_id=self.model,
            model_version=f"api:{self.endpoint}",
            sample_rate=24_000,
            voice=self.voice,
        )

    def synth(self, text: str) -> bytes:
        payload = json.dumps(
            {
                "model": self.model,
                "input": text,
                "voice": self.voice,
                "response_format": "wav",
                "speed": float(self.config.rate or 1.0),
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        api_key = os.environ.get("SOUNDBOOK_TTS_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(
            f"{self.endpoint}/audio/speech",
            data=payload,
            headers=headers,
            method="POST",
        )
        try:
            opener = urllib.request.build_opener(_NoRedirectHandler)
            with opener.open(request, timeout=self.config.timeout_s) as response:
                declared = response.headers.get("Content-Length")
                try:
                    declared_size = int(declared) if declared is not None else None
                except ValueError:
                    declared_size = None
                if declared_size is not None and declared_size < 0:
                    raise RuntimeError("TTS response has an invalid Content-Length")
                if declared_size is not None and declared_size > MAX_RESPONSE_BYTES:
                    raise RuntimeError(
                        f"TTS response exceeds {MAX_RESPONSE_BYTES // (1024 * 1024)} MiB")
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise RuntimeError(
                        f"TTS response exceeds {MAX_RESPONSE_BYTES // (1024 * 1024)} MiB")
        except urllib.error.URLError as exc:
            raise RuntimeError(f"TTS endpoint failed: {exc}") from exc
        except ValueError as exc:
            raise RuntimeError(f"TTS endpoint failed: {exc}") from exc
        pcm = decode_to_pcm(body, sample_rate=24_000, channels=1)
        if not pcm:
            raise RuntimeError("TTS endpoint returned no audio")
        return pcm
