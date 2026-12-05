"""Wake word eval (docs/step8-wakeword.md, "Eval"). Runs the recordings in data/ through the
detector offline, twice: raw mic -> detector, and raw mic -> WebRTC APM (as in audio_io.py) ->
detector. Reports, per tap point and threshold:

  detection   share of positive clips with a wake (per distance: the name has _1m or _3m)
  false/h     wakes per hour of background audio (after a wake: cooldown, as on the robot)
  near miss   near-miss clips that woke the robot
  latency     median time from the end of the speech (energy based) to the wake

    python run_eval.py                       # thresholds 0.3 .. 0.9, patience from .env (2)
    python run_eval.py --patience 1 3 --thresholds 0.4 0.5 0.6 --out report.md

Layout: data/positives/*.wav (one "hey jarvis" per clip), data/near_misses/*.wav,
data/background/*.wav. Record them with record.py.
"""

import argparse
from pathlib import Path
import sys
import wave

import numpy as np
from livekit import rtc

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parents[1]))  # robot-client/
from wakeword import FRAME, RATE, DetectionRule, FrameCutter, load_model  # noqa: E402

DATA = ROOT / "data"
FRAME_S = FRAME / RATE
COOLDOWN_S = 1.5
TARGETS = "detection >= 95% at 1 m, >= 90% at 3 m; <= 0.1 false wakes/h; 0 from the robot's own speech"


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"{path}: must be 16-bit PCM")
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        if w.getnchannels() > 1:
            pcm = pcm.reshape(-1, w.getnchannels())[:, 0].copy()
        return pcm, w.getframerate()


def apm(pcm: np.ndarray, rate: int) -> np.ndarray:
    """The same APM settings as audio_io.py, in 10 ms frames. No far-end signal: in IDLE the
    robot plays nothing."""
    proc = rtc.AudioProcessingModule(
        echo_cancellation=True, noise_suppression=True, high_pass_filter=True, auto_gain_control=True
    )
    n = rate // 100
    out = []
    for i in range(0, len(pcm) - n + 1, n):
        f = rtc.AudioFrame(pcm[i : i + n].tobytes(), rate, 1, n)
        proc.process_stream(f)
        out.append(np.frombuffer(bytes(f.data), dtype=np.int16))
    return np.concatenate(out) if out else pcm[:0]


def scores(model, pcm: np.ndarray, rate: int) -> np.ndarray:
    """One score per 80 ms frame, streaming as on the robot (pre-roll of silence included)."""
    model.reset()
    cutter = FrameCutter(rate)
    block = rate // 100
    pcm = np.concatenate([np.zeros(rate, dtype=np.int16), pcm, np.zeros(rate // 2, dtype=np.int16)])
    key = next(iter(model.models))
    out = []
    for i in range(0, len(pcm) - block + 1, block):
        for frame in cutter.push(pcm[i : i + block]):
            out.append(float(model.predict(frame)[key]))
    return np.array(out)


def wakes(frame_scores: np.ndarray, threshold: float, patience: int) -> list[int]:
    """Frame indexes of the wakes, with the robot's cooldown (and its reset) after each one."""
    rule, found, skip_until = DetectionRule(threshold, patience), [], -1
    cooldown_frames = int(COOLDOWN_S / FRAME_S)
    for i, s in enumerate(frame_scores):
        if i < skip_until:
            continue
        if rule.update(s):
            found.append(i)
            skip_until = i + cooldown_frames
            rule.reset()
    return found


def speech_end_s(pcm: np.ndarray, rate: int) -> float:
    """End of the loudest stretch: last 20 ms window above 10% of the peak RMS."""
    n = rate // 50
    rms = np.array([np.sqrt(np.mean(pcm[i : i + n].astype(float) ** 2)) for i in range(0, len(pcm) - n, n)])
    if not len(rms) or rms.max() == 0:
        return 0.0
    return (np.nonzero(rms > 0.1 * rms.max())[0][-1] + 1) * n / rate


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="hey_jarvis")
    ap.add_argument("--thresholds", type=float, nargs="+", default=[0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9])
    ap.add_argument("--patience", type=int, nargs="+", default=[2])
    ap.add_argument("--taps", nargs="+", default=["raw", "apm"], choices=["raw", "apm"])
    ap.add_argument("--data", type=Path, default=DATA, help="recordings folder (default data/)")
    ap.add_argument("--out", type=Path, help="also write the report to this Markdown file")
    args = ap.parse_args()

    sets = {name: sorted((args.data / name).rglob("*.wav")) for name in ("positives", "near_misses", "background")}
    if not sets["positives"]:
        raise SystemExit(f"no recordings in {args.data / 'positives'}: record them with record.py")
    model = load_model(args.model)
    lines = [f"# Wake word eval: {args.model}", "", f"Targets: {TARGETS}", ""]
    for name, files in sets.items():
        lines.append(f"- {name}: {len(files)} files")
    lines.append("")

    for tap in args.taps:
        print(f"scoring ({tap}) ...", file=sys.stderr)
        cache = {}
        for name, files in sets.items():
            for path in files:
                pcm, rate = read_wav(path)
                cache[path] = (scores(model, apm(pcm, rate) if tap == "apm" else pcm, rate), pcm, rate)
        bg_hours = sum(len(cache[p][1]) / cache[p][2] for p in sets["background"]) / 3600

        lines += [f"## Tap point: {tap}", "", f"Background: {bg_hours:.2f} h", ""]
        lines += ["| patience | threshold | det. all | det. 1 m | det. 3 m | false/h | near-miss wakes | latency (median) |",
                  "|---|---|---|---|---|---|---|---|"]
        for patience in args.patience:
            for th in args.thresholds:
                hit = {"all": [], "1m": [], "3m": []}
                lat = []
                for path in sets["positives"]:
                    sc, pcm, rate = cache[path]
                    w = wakes(sc, th, patience)
                    for k in hit:
                        if k == "all" or f"_{k}" in path.name:
                            hit[k].append(bool(w))
                    if w:
                        lat.append((w[0] + 1) * FRAME_S - 1.0 - speech_end_s(pcm, rate))  # 1 s pre-roll
                false = sum(len(wakes(cache[p][0], th, patience)) for p in sets["background"])
                near = sum(bool(wakes(cache[p][0], th, patience)) for p in sets["near_misses"])

                def pct(v):
                    return f"{100 * sum(v) / len(v):.0f}% ({sum(v)}/{len(v)})" if v else "-"

                fph = f"{false / bg_hours:.2f} ({false})" if bg_hours else "-"
                med = f"{1000 * float(np.median(lat)):.0f} ms" if lat else "-"
                lines.append(
                    f"| {patience} | {th:.2f} | {pct(hit['all'])} | {pct(hit['1m'])} | {pct(hit['3m'])} "
                    f"| {fph} | {near}/{len(sets['near_misses'])} | {med} |"
                )
        lines.append("")

    report = "\n".join(lines)
    print(report)
    if args.out:
        args.out.write_text(report + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
