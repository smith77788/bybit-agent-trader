"""Распознавание голосовых сообщений локально (faster-whisper, без внешних API).
Модель скачивается при первом голосовом (base ≈ 150 МБ). Выключить: VOICE_MODEL=off."""
from __future__ import annotations

import logging
import os
import threading

log = logging.getLogger(__name__)
_model = None
_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get("VOICE_MODEL", "base").lower() != "off"


def transcribe(path: str) -> str:
    global _model
    from faster_whisper import WhisperModel
    with _lock:
        if _model is None:
            name = os.environ.get("VOICE_MODEL", "base")
            log.info("загружаю модель распознавания речи %s", name)
            _model = WhisperModel(name, device="cpu", compute_type="int8",
                                  download_root=os.path.join(os.environ.get("DATA_DIR", "data"), "whisper"))
        segments, _info = _model.transcribe(path, language=os.environ.get("VOICE_LANG", "ru") or None,
                                            beam_size=1, vad_filter=True)
        return " ".join(s.text.strip() for s in segments).strip()
