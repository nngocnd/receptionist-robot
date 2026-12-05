"""The detection rule, the 16 kHz framing, and the real model on non-speech."""

import numpy as np
import pytest

from wakeword import FRAME, DetectionRule, FrameCutter, WakeWordUnavailable, load_model


def run(rule: DetectionRule, scores: list[float]) -> list[int]:
    return [i for i, s in enumerate(scores) if rule.update(s)]


def test_needs_patience_frames_in_a_row():
    assert run(DetectionRule(0.5, 2), [0.6, 0.1, 0.6, 0.1]) == []
    assert run(DetectionRule(0.5, 2), [0.6, 0.7]) == [1]


def test_fires_once_per_run_of_high_scores():
    assert run(DetectionRule(0.5, 2), [0.6, 0.7, 0.9, 0.8, 0.2, 0.6, 0.6]) == [1, 6]


def test_threshold_is_inclusive():
    assert run(DetectionRule(0.5, 1), [0.5]) == [0]


def test_reset_forgets_the_run():
    rule = DetectionRule(0.5, 2)
    rule.update(0.9)
    rule.reset()
    assert not rule.update(0.9)


@pytest.mark.parametrize("threshold,patience", [(0, 1), (1.5, 1), (0.5, 0)])
def test_bad_settings(threshold, patience):
    with pytest.raises(ValueError):
        DetectionRule(threshold, patience)


def test_frame_cutter_makes_80ms_frames_at_16k():
    cutter = FrameCutter()
    frames = []
    for _ in range(200):  # 2 s of 10 ms blocks at 48 kHz
        frames += cutter.push(np.zeros(480, dtype=np.int16))
    assert all(len(f) == FRAME for f in frames)
    assert 23 <= len(frames) <= 25  # 2 s = 25 frames, minus the resampler's delay


def test_frame_cutter_keeps_a_tone_s_frequency():
    t = np.arange(48000) / 48000
    tone = (np.sin(2 * np.pi * 1000 * t) * 10000).astype(np.int16)
    cutter = FrameCutter()
    out = np.concatenate([f for i in range(0, 48000, 480) for f in cutter.push(tone[i : i + 480])])
    peak = np.argmax(np.abs(np.fft.rfft(out))) * 16000 / len(out)
    assert abs(peak - 1000) < 20


def test_missing_model_file():
    with pytest.raises(WakeWordUnavailable):
        load_model("does/not/exist.onnx")


def test_unknown_model_name():
    pytest.importorskip("openwakeword")
    with pytest.raises(WakeWordUnavailable):
        load_model("hey_nobody")


def test_real_model_ignores_silence_and_noise():
    pytest.importorskip("openwakeword")
    try:
        model = load_model("hey_jarvis")
    except WakeWordUnavailable:
        pytest.skip("hey_jarvis not downloaded (python client.py --download-model)")
    rng = np.random.default_rng(0)
    rule = DetectionRule(0.5, 2)
    audio = np.concatenate([np.zeros(16000 * 3), rng.normal(0, 2000, 16000 * 5)]).astype(np.int16)
    for i in range(0, len(audio) - FRAME, FRAME):
        score = model.predict(audio[i : i + FRAME])["hey_jarvis"]
        assert not rule.update(score)
