"""Record eval audio with the robot's own mic, raw (no APM): run_eval.py applies the APM itself
when it compares the two tap points.

    python record.py positives/minh_1m --count 10      # Enter, say "hey jarvis", one clip each
    python record.py near_misses/hey_siri --count 5
    python record.py background/lobby_morning --minutes 60

Clips are 48 kHz mono 16-bit WAV under data/ (git-ignored). Get each speaker's consent first;
the same people's clips can serve the step 10 Voice ID eval.
"""

import argparse
from datetime import datetime
import os
from pathlib import Path
import sys
import wave

import numpy as np
import sounddevice as sd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[1]))  # robot-client/
from audio_io import SAMPLE_RATE  # noqa: E402

DATA = ROOT / "data"


def save(path: Path, pcm: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.astype(np.int16).tobytes())
    print(f"saved {path.relative_to(ROOT)} ({len(pcm) / SAMPLE_RATE:.1f} s)")


def record(seconds: float, device) -> np.ndarray:
    pcm = sd.rec(int(seconds * SAMPLE_RATE), SAMPLE_RATE, channels=1, dtype="int16", device=device)
    sd.wait()
    return pcm[:, 0]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("name", help="e.g. positives/minh_1m, near_misses/jarvis, background/lobby1")
    ap.add_argument("--count", type=int, default=10, help="clips, one per Enter")
    ap.add_argument("--seconds", type=float, default=3.0, help="length of each clip")
    ap.add_argument("--minutes", type=float, help="one long recording instead of clips")
    args = ap.parse_args()
    dev = os.getenv("AUDIO_INPUT_DEVICE") or None
    device = int(dev) if dev and dev.isdigit() else dev
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"

    if args.minutes:
        print(f"recording {args.minutes} min ... (Ctrl+C stops and keeps what was recorded)")
        blocks = []
        try:
            with sd.InputStream(SAMPLE_RATE, channels=1, dtype="int16", device=device) as s:
                for _ in range(int(args.minutes * 60)):
                    blocks.append(s.read(SAMPLE_RATE)[0][:, 0].copy())
        except KeyboardInterrupt:
            pass
        save(DATA / f"{args.name}_{stamp}.wav", np.concatenate(blocks))
        return

    for i in range(args.count):
        input(f"[{i + 1}/{args.count}] Enter, then speak ({args.seconds:.0f} s) ")
        save(DATA / f"{args.name}_{stamp}_{i + 1:02d}.wav", record(args.seconds, device))


if __name__ == "__main__":
    main()
