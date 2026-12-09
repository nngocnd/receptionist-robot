"""identify_by_code(): the ID code inside the identification slot."""

from identify import CodeRefused, IdentifyContext, identify_by_code

GRANT = {"url": "wss://x", "token": "t", "room": "r"}


def ctx(typed: list[str], answers: dict[str, object], max_tries: int = 2):
    sent: list[str | None] = []
    played: list[str] = []

    async def read_code(_prompt):
        return typed.pop(0)

    async def fetch_token(code):
        sent.append(code)
        a = answers.get(code, CodeRefused("wrong code"))
        if isinstance(a, Exception):
            raise a
        return a

    c = IdentifyContext(play=played.append, fetch_token=fetch_token, read_code=read_code, max_tries=max_tries)
    return c, sent, played


async def test_right_code():
    c, sent, played = ctx(["123456"], {"123456": GRANT})
    assert await identify_by_code(c) == GRANT
    assert sent == ["123456"]
    assert played == ["ask_code"]


async def test_wrong_then_right():
    c, sent, played = ctx(["111111", "123456"], {"123456": GRANT})
    assert await identify_by_code(c) == GRANT
    assert played == ["ask_code", "wrong_code"]


async def test_wrong_twice_is_anonymous():
    c, sent, _ = ctx(["111111", "222222", "123456"], {"123456": GRANT})
    assert await identify_by_code(c) is None
    assert sent == ["111111", "222222"]


async def test_no_code_is_anonymous():
    c, sent, _ = ctx([""], {})
    assert await identify_by_code(c) is None
    assert sent == []


async def test_locked_robot_is_anonymous_at_once():
    c, sent, _ = ctx(["111111", "123456"], {"111111": CodeRefused("locked", locked=True)})
    assert await identify_by_code(c) is None
    assert sent == ["111111"]


async def test_malformed_code_is_not_sent():
    c, sent, _ = ctx(["12", "12ab56", "123456"], {"123456": GRANT}, max_tries=3)
    assert await identify_by_code(c) == GRANT
    assert sent == ["123456"]


# --- voice (step 10, Milestone 1) ------------------------------------------------------------

import asyncio
import io
import wave

import numpy as np

from identify import MicRecorder, identify_by_voice, to_wav


def test_to_wav_is_16k_mono():
    data = to_wav(np.full(48000, 1000, dtype=np.int16), 48000)
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()) == (16000, 1, 2, 16000)
        assert np.all(np.frombuffer(w.readframes(16000), dtype=np.int16) == 1000)


async def test_voice_sends_only_what_follows_the_prompt():
    rec = MicRecorder()
    sent: list[bytes] = []
    played: list[str] = []

    async def prompt_plays():
        rec.feed(np.full(480, 9999, dtype=np.int16))  # the prompt itself, heard by the mic

    async def send(wav):
        sent.append(wav)
        return {"url": "u", "token": "t", "room": "r", "identified": True}

    ctx = IdentifyContext(
        play=played.append, fetch_token=None, read_code=None, recorder=rec,
        send_clip=send, wait_quiet=prompt_plays, clip_s=0.05,
    )

    async def answer():
        await asyncio.sleep(0.01)
        for _ in range(100):  # 1 s of the guest at 48 kHz
            rec.feed(np.full(480, 500, dtype=np.int16))

    task = asyncio.create_task(answer())
    grant = await identify_by_voice(ctx)
    await task
    assert played == ["ask_name"] and grant["identified"]
    with wave.open(io.BytesIO(sent[0])) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    assert len(pcm) == 16000 and pcm.max() == 500  # the prompt was dropped
    assert len(rec.take()) == 0  # nothing kept


async def test_voice_with_no_audio_is_anonymous():
    async def send(wav):
        raise AssertionError("nothing to send")

    ctx = IdentifyContext(play=lambda s: None, fetch_token=None, read_code=None, send_clip=send, clip_s=0.01)
    assert await identify_by_voice(ctx) is None


async def test_voice_unknown_returns_the_anonymous_grant():
    anon = {"url": "u", "token": "anon", "room": "r", "identified": False}
    rec = MicRecorder()

    async def send(wav):
        return anon

    async def quiet():
        return None

    ctx = IdentifyContext(play=lambda s: None, fetch_token=None, read_code=None, recorder=rec,
                          send_clip=send, wait_quiet=quiet, clip_s=0.02)
    asyncio.get_running_loop().call_later(0.005, rec.feed, np.zeros(480, dtype=np.int16))
    assert await identify_by_voice(ctx) == anon
