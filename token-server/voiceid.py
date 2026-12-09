"""Voice ID (Roadmap step 10, Milestone 1; docs/step10-voiceid.md).

POST /session/identify sends a WAV clip of the guest's answer. This module turns it into a
speaker embedding (ReDimNet2) and matches it against the `voice_profile` table
(agent/migrations/003_voice_profile.sql). Matching runs here, not on the robot: profiles are
shared by all robots, and the robot never chooses a user_id.

VOICEID_MODEL picks the encoder, so another model (the mentor's Vietnamese fine-tune) drops in
without code changes:
  - a path to an .onnx file: raw 16 kHz float waveform in, one embedding out (onnxruntime);
  - hub:<owner>/<repo>:<entry>[:key=value,...], e.g. hub:PalabraAI/redimnet2:redimnet2:model_name=b6,train_type=lm
    (torch.hub; needs torch and torchaudio, which are not in requirements.txt).
Profiles are tied to the model name: a new model never matches embeddings of another one, and
everyone has to be enrolled again (enroll.py).

Never guess: below the accept threshold, or too close to the second best, the guest is unknown
and gets an anonymous session. Loading another guest's memory is worse than loading none.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import io
import logging
from pathlib import Path
import wave

import numpy as np

log = logging.getLogger("uvicorn.error")

RATE = 16000
MIN_CLIP_S = 1.0  # shorter than this is not worth an embedding

# Milestone 1 only: the eval sets VOICEID_ACCEPT and VOICEID_MARGIN; until then these apply.
TEMP_ACCEPT = 0.5
TEMP_MARGIN = 0.1


class BadClip(ValueError):
    """The upload is not a usable WAV clip (400)."""


# --- audio -------------------------------------------------------------------------------------


def read_wav(data: bytes) -> np.ndarray:
    """16-bit PCM WAV, any rate, mono or stereo -> float32 mono 16 kHz in [-1, 1]."""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            if w.getsampwidth() != 2:
                raise BadClip("WAV must be 16-bit PCM")
            rate, channels = w.getframerate(), w.getnchannels()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    except (wave.Error, EOFError) as e:
        raise BadClip(f"not a WAV file: {e}") from None
    x = pcm.astype(np.float32) / 32768.0
    if channels > 1:
        x = x[: len(x) - len(x) % channels].reshape(-1, channels).mean(axis=1)
    return resample(x, rate)


def resample(x: np.ndarray, rate: int) -> np.ndarray:
    """To 16 kHz. An integer ratio (48 kHz) averages blocks, which also filters; otherwise linear
    interpolation (good enough for enrollment files recorded at 44.1 kHz)."""
    if rate == RATE or not len(x):
        return x.astype(np.float32)
    if rate % RATE == 0:
        k = rate // RATE
        return x[: len(x) - len(x) % k].reshape(-1, k).mean(axis=1).astype(np.float32)
    pos = np.arange(0, len(x), rate / RATE)
    return np.interp(pos, np.arange(len(x)), x).astype(np.float32)


def write_wav(x: np.ndarray, rate: int = RATE) -> bytes:
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16) if x.dtype != np.int16 else x
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def fit(x: np.ndarray, n: int) -> np.ndarray:
    """A fixed-size model window: repeat a short clip to fill it, center-crop a long one (as the
    ReDimNet2 ONNX card says)."""
    if len(x) >= n:
        start = (len(x) - n) // 2
        return x[start : start + n]
    reps = -(-n // max(len(x), 1))
    return np.tile(x, reps)[:n]


def normalize(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(v))
    if not np.isfinite(norm) or norm == 0:
        raise ValueError("empty embedding")
    return v / norm


# --- encoders ----------------------------------------------------------------------------------


class OnnxEncoder:
    def __init__(self, path: Path) -> None:
        import onnxruntime as ort

        self.name = path.stem
        self._session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        inp = self._session.get_inputs()[0]
        self._input = inp.name
        last = inp.shape[-1]
        self.window = last if isinstance(last, int) and last > 0 else None  # None: any length

    def embed(self, x: np.ndarray) -> np.ndarray:
        if self.window:
            x = fit(x, self.window)
        out = self._session.run(None, {self._input: x[None, :].astype(np.float32)})[0]
        return normalize(out[0])


class TorchHubEncoder:
    def __init__(self, spec: str) -> None:
        import torch  # optional dependency, only for hub: models

        repo, entry, *rest = spec.split(":")
        kwargs: dict[str, object] = {}
        for item in ",".join(rest).split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                kwargs[k.strip()] = v.strip()
        self.name = f"{repo}:{entry}:" + ",".join(f"{k}={v}" for k, v in sorted(kwargs.items()))
        self._torch = torch
        self._model = torch.hub.load(repo, entry, **kwargs).eval()
        self.window = None

    def embed(self, x: np.ndarray) -> np.ndarray:
        with self._torch.no_grad():
            out = self._model(self._torch.from_numpy(x.astype(np.float32))[None, :])
        return normalize(out[0].cpu().numpy())


def load_encoder(spec: str, base: Path | None = None):
    spec = spec.strip()
    if spec.startswith("hub:"):
        return TorchHubEncoder(spec[4:])
    path = Path(spec)
    if not path.is_absolute() and base is not None:
        path = base / path
    if path.suffix.lower() != ".onnx":
        raise ValueError(f"VOICEID_MODEL must be an .onnx path or hub:..., not {spec!r}")
    return OnnxEncoder(path)


def enroll_embedding(encoder, x: np.ndarray) -> tuple[np.ndarray, int]:
    """One voice print from a long recording: the average of window-sized pieces (each at least
    MIN_CLIP_S), so nothing is cropped away. Returns (embedding, pieces)."""
    win = encoder.window or 6 * RATE
    pieces = [x[i : i + win] for i in range(0, len(x), win)]
    pieces = [p for p in pieces if len(p) >= MIN_CLIP_S * RATE] or [x]
    vectors = [encoder.embed(p) for p in pieces]
    return normalize(np.mean(vectors, axis=0)), len(vectors)


# --- matching ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    user_id: str | None  # None: unknown
    best_user: str | None
    best: float | None
    second: float | None

    def log_line(self) -> str:
        def f(v):
            return "-" if v is None else f"{v:.3f}"

        return (
            f"voiceid decision={self.user_id or 'unknown'} best={self.best_user or '-'}:{f(self.best)}"
            f" second={f(self.second)}"
        )


def match(embedding: np.ndarray, profiles: list[tuple[str, np.ndarray]], accept: float, margin: float) -> Decision:
    """Cosine similarity against every profile. The best one wins only if it is at least
    `accept` and ahead of the second best by at least `margin`; otherwise unknown."""
    if not profiles:
        return Decision(None, None, None, None)
    scores = sorted(
        ((float(np.dot(embedding, normalize(emb))), uid) for uid, emb in profiles), reverse=True
    )
    best, best_user = scores[0]
    second = scores[1][0] if len(scores) > 1 else None
    ok = best >= accept and (second is None or best - second >= margin)
    return Decision(best_user if ok else None, best_user, best, second)


# --- profiles ----------------------------------------------------------------------------------


class VoiceProfiles:
    """The `voice_profile` table. Raises on a database error."""

    def __init__(self, get_pool: Callable[[], Awaitable]) -> None:
        self._get_pool = get_pool

    async def active(self, model: str) -> list[tuple[str, np.ndarray]]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT user_id, embedding FROM voice_profile WHERE status = 'active' AND model = $1",
            model,
        )
        return [(r["user_id"], np.asarray(r["embedding"], dtype=np.float32)) for r in rows]

    async def put(self, user_id: str, embedding: np.ndarray, model: str, n_samples: int) -> None:
        """Enrollment: replaces the guest's profile."""
        pool = await self._get_pool()
        await pool.execute(
            """INSERT INTO voice_profile (user_id, embedding, model, n_samples, status)
               VALUES ($1, $2, $3, $4, 'active')
               ON CONFLICT (user_id) DO UPDATE SET embedding = EXCLUDED.embedding,
                   model = EXCLUDED.model, n_samples = EXCLUDED.n_samples,
                   status = 'active', updated_at = now()""",
            user_id, [float(v) for v in embedding], model, n_samples,
        )

    async def all(self) -> list[dict]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT user_id, model, n_samples, status, updated_at FROM voice_profile ORDER BY user_id"
        )
        return [dict(r) for r in rows]

    async def delete(self, user_id: str) -> int:
        pool = await self._get_pool()
        status = await pool.execute("DELETE FROM voice_profile WHERE user_id = $1", user_id)
        return int(status.split()[-1])
