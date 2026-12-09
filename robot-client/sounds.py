"""Short feedback sounds, played through the shared speaker (so the APM hears them too).

A file robot-client/sounds/<name>.wav (mono, 16-bit) replaces the built-in tone of that name.
Put the recorded Vietnamese + English prompt for the ID code in sounds/ask_code.wav: until then
ask_code is a chime, and the prompt is only printed in the terminal. Likewise sounds/ask_name.wav:
the "who is speaking" prompt of voice identification (step 10).
"""

import logging
import wave
from pathlib import Path

import numpy as np

from audio_io import SAMPLE_RATE

log = logging.getLogger("robot.sounds")
SOUND_DIR = Path(__file__).resolve().parent / "sounds"
VOLUME = 0.25


def _tones(*notes: tuple[float, float]) -> np.ndarray:
    """(frequency Hz, seconds) pairs, 0 Hz = silence; 10 ms fades against clicks."""
    parts = []
    for freq, secs in notes:
        t = np.arange(int(secs * SAMPLE_RATE)) / SAMPLE_RATE
        tone = np.sin(2 * np.pi * freq * t) if freq else np.zeros_like(t)
        fade = min(len(t) // 2, SAMPLE_RATE // 100)
        if fade:
            ramp = np.linspace(0, 1, fade)
            tone[:fade] *= ramp
            tone[-fade:] *= ramp[::-1]
        parts.append(tone)
    return (np.concatenate(parts) * VOLUME * 32767).astype(np.int16)


BUILT_IN = {
    "wake": lambda: _tones((660, 0.09), (880, 0.12)),  # rising: I'm listening
    "ask_code": lambda: _tones((0, 0.05), (880, 0.08), (0, 0.04), (880, 0.08)),
    "ask_name": lambda: _tones((0, 0.05), (660, 0.08), (0, 0.04), (990, 0.12)),
    "wrong_code": lambda: _tones((440, 0.12), (0, 0.05), (440, 0.12)),
    "sleep": lambda: _tones((880, 0.09), (660, 0.09), (440, 0.15)),  # falling: back to sleep
    "error": lambda: _tones((220, 0.25), (0, 0.08), (220, 0.25)),
}


def _load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("must be 16-bit PCM")
        rate, channels = w.getframerate(), w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1).astype(np.int16)
    if rate != SAMPLE_RATE:
        x = np.arange(0, len(pcm), rate / SAMPLE_RATE)
        pcm = np.interp(x, np.arange(len(pcm)), pcm).astype(np.int16)
    return pcm


def load_sounds() -> dict[str, bytes]:
    sounds = {}
    for name, make in BUILT_IN.items():
        path = SOUND_DIR / f"{name}.wav"
        pcm = None
        if path.exists():
            try:
                pcm = _load_wav(path)
            except Exception as e:
                log.warning("sound %s unusable (%s); using the built-in tone", path.name, e)
        sounds[name] = (pcm if pcm is not None else make()).tobytes()
    return sounds
