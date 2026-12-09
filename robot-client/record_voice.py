"""Record a team member's voice for Voice ID enrollment (Roadmap step 10, Milestone 1), with the
robot's own mic so the recording sounds like what the robot hears.

    cd robot-client
    python record_voice.py ../token-server/enroll_data/guest-1/a.wav            # 8 s
    python record_voice.py ../token-server/enroll_data/guest-1/b.wav --seconds 8

Speak normally, in full sentences, Vietnamese or English. Record 2 files of ~8 s each, then:
    cd ../token-server && python enroll.py --user guest-1 enroll_data/guest-1/*.wav
Uses AUDIO_INPUT_DEVICE from .env, like client.py. Stop client.py first (it holds the mic).
"""

import argparse
import os
from pathlib import Path
import wave

from dotenv import load_dotenv
import numpy as np
import sounddevice as sd

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
RATE = 16000


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out", type=Path)
    ap.add_argument("--seconds", type=float, default=8.0)
    args = ap.parse_args()

    device = os.getenv("AUDIO_INPUT_DEVICE") or None
    if device and device.isdigit():
        device = int(device)
    input("Press Enter, then speak...")
    print(f"recording {args.seconds:.0f} s")
    pcm = sd.rec(int(args.seconds * RATE), samplerate=RATE, channels=1, dtype="int16", device=device)
    sd.wait()
    level = 20 * np.log10(max(float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2))), 1.0) / 32768)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(args.out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    print(f"saved {args.out} ({level:.0f} dBFS{', too quiet?' if level < -45 else ''})")


if __name__ == "__main__":
    main()
