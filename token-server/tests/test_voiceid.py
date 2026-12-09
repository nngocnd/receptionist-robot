"""Voice ID, Milestone 1 (Roadmap step 10): matching rules, audio handling, POST /session/identify."""

import asyncio
import json

from fastapi.testclient import TestClient
import jwt
import numpy as np
import pytest

from conftest import MIGRATIONS, TEST_DSN, needs_pg
import main
import voiceid


def unit(*v):
    return voiceid.normalize(np.array(v, dtype=np.float32))


A, B = unit(1, 0, 0), unit(0, 1, 0)
PROFILES = [("guest-a", A), ("guest-b", B)]


# --- matching --------------------------------------------------------------------------------


def test_accepts_a_clear_best_match():
    d = voiceid.match(unit(1, 0.1, 0), PROFILES, accept=0.5, margin=0.1)
    assert d.user_id == "guest-a" and d.best > 0.99 and d.second is not None


def test_below_accept_is_unknown():
    d = voiceid.match(unit(0.3, 0.1, 1), PROFILES, accept=0.5, margin=0.1)
    assert d.user_id is None and d.best_user == "guest-a"  # the best is still logged


def test_too_close_to_the_second_is_unknown():
    d = voiceid.match(unit(1, 1, 0), PROFILES, accept=0.5, margin=0.1)  # 0.71 vs 0.71
    assert d.user_id is None


def test_one_profile_has_no_margin_to_beat():
    assert voiceid.match(unit(1, 0.1, 0), [("guest-a", A)], 0.5, 0.1).user_id == "guest-a"


def test_no_profiles_is_unknown():
    d = voiceid.match(A, [], 0.5, 0.1)
    assert d.user_id is None and "unknown" in d.log_line()


def test_log_line_has_the_scores():
    line = voiceid.match(unit(1, 0.1, 0), PROFILES, 0.5, 0.1).log_line()
    assert "decision=guest-a" in line and "best=guest-a:0.99" in line and "second=0.100" in line


# --- audio -----------------------------------------------------------------------------------


def test_wav_round_trip_and_resample():
    x = (0.5 * np.sin(np.arange(48000) / 10)).astype(np.float32)
    y = voiceid.read_wav(voiceid.write_wav(x, rate=48000))
    assert len(y) == 16000 and y.dtype == np.float32 and np.abs(y).max() <= 0.51


def test_stereo_is_mixed_down():
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(np.full(200, 1000, dtype=np.int16).tobytes())
    assert len(voiceid.read_wav(buf.getvalue())) == 100


def test_not_a_wav():
    with pytest.raises(voiceid.BadClip):
        voiceid.read_wav(b"hello")


def test_fit_repeats_short_and_crops_long():
    assert np.array_equal(voiceid.fit(np.array([1, 2, 3.0]), 7), [1, 2, 3, 1, 2, 3, 1])
    assert np.array_equal(voiceid.fit(np.arange(10.0), 4), [3, 4, 5, 6])


class FakeEncoder:
    name = "fake-v1"
    window = 16000

    def __init__(self, vector=A):
        self.vector = vector
        self.seen: list[int] = []

    def embed(self, x):
        self.seen.append(len(x))
        return self.vector


def test_enrollment_averages_window_pieces():
    enc = FakeEncoder()
    emb, n = voiceid.enroll_embedding(enc, np.zeros(16000 * 3 + 8000, dtype=np.float32))
    assert n == 3  # the last 0.5 s is too short to be a piece of its own
    assert np.allclose(emb, A)


# --- the endpoint ----------------------------------------------------------------------------


class FakeProfiles:
    def __init__(self, profiles):
        self.profiles = profiles
        self.models: list[str] = []

    async def active(self, model):
        self.models.append(model)
        return self.profiles


@pytest.fixture
def voice(monkeypatch):
    enc = FakeEncoder()
    profiles = FakeProfiles(PROFILES)
    monkeypatch.setattr(main, "VOICE_ENCODER", enc)
    monkeypatch.setattr(main, "VOICE_PROFILES", profiles)
    monkeypatch.setattr(main, "VOICEID_ACCEPT", 0.5)
    monkeypatch.setattr(main, "VOICEID_MARGIN", 0.1)
    monkeypatch.setattr(main.SCHEDULE, "_dsn", "postgresql://fake")  # "enabled"; never connected
    return enc, profiles


def post(client, body, **params):
    return client.post("/session/identify", params={"identity": "robot-01", **params}, content=body)


def metadata(resp) -> dict:
    claims = jwt.decode(resp.json()["token"], options={"verify_signature": False})
    return json.loads(claims["roomConfig"]["agents"][0]["metadata"])


CLIP = voiceid.write_wav(np.zeros(16000 * 3, dtype=np.float32))


def test_known_voice_gets_its_user(voice):
    with TestClient(main.app) as client:
        resp = post(client, CLIP)
    assert resp.status_code == 200 and resp.json()["identified"] is True
    md = metadata(resp)
    assert md["user_id"] == "guest-a" and md["trigger"] == "wake_word" and md["robot_id"] == "robot-01"
    assert voice[1].models == ["fake-v1"]  # only profiles of the same model


def test_unknown_voice_is_anonymous(voice):
    voice[0].vector = unit(0.2, 0.2, 1)
    with TestClient(main.app) as client:
        resp = post(client, CLIP)
    assert resp.json()["identified"] is False and metadata(resp)["user_id"] is None


def test_encoder_failure_is_anonymous(voice):
    def boom(x):
        raise RuntimeError("model crashed")

    voice[0].embed = boom
    with TestClient(main.app) as client:
        resp = post(client, CLIP)
    assert resp.status_code == 200 and metadata(resp)["user_id"] is None


def test_profiles_down_is_anonymous(voice):
    async def down(model):
        raise ConnectionError("postgres down")

    voice[1].active = down
    with TestClient(main.app) as client:
        resp = post(client, CLIP)
    assert resp.status_code == 200 and metadata(resp)["user_id"] is None


def test_too_short_clip_is_anonymous_without_the_model(voice):
    with TestClient(main.app) as client:
        resp = post(client, voiceid.write_wav(np.zeros(8000, dtype=np.float32)))
    assert metadata(resp)["user_id"] is None and voice[0].seen == []


def test_no_model_is_anonymous(monkeypatch):
    monkeypatch.setattr(main, "VOICE_ENCODER", None)
    with TestClient(main.app) as client:
        resp = post(client, CLIP)
    assert resp.status_code == 200 and resp.json()["identified"] is False


def test_bad_wav_is_400(voice):
    with TestClient(main.app) as client:
        assert post(client, b"not audio").status_code == 400


def test_too_big_is_413(voice):
    with TestClient(main.app) as client:
        assert post(client, b"0" * (main.VOICEID_MAX_BYTES + 1)).status_code == 413


def test_robot_key_checked(voice, monkeypatch):
    import robot_keys

    monkeypatch.setattr(main, "ROBOT_KEYS", {"robot-01": robot_keys.hash_key("right-key")})
    with TestClient(main.app) as client:
        resp = client.post(
            "/session/identify", params={"identity": "robot-01"}, content=CLIP,
            headers={"x-robot-key": "wrong"},
        )
    assert resp.status_code == 401


# --- the table (Postgres) --------------------------------------------------------------------


async def _round_trip():
    import asyncpg

    conn = await asyncpg.connect(TEST_DSN)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        for path in sorted(MIGRATIONS.glob("*.sql")):
            await conn.execute(path.read_text(encoding="utf-8"))
    finally:
        await conn.close()
    pool = await asyncpg.create_pool(TEST_DSN, min_size=1, max_size=2)

    async def get_pool():
        return pool

    try:
        store = voiceid.VoiceProfiles(get_pool)
        await store.put("guest-a", A, "m1", 3)
        await store.put("guest-b", B, "m2", 2)
        await store.put("guest-a", B, "m1", 4)  # enrolling again replaces
        active = await store.active("m1")
        assert [u for u, _ in active] == ["guest-a"] and np.allclose(active[0][1], B)
        assert [p["n_samples"] for p in await store.all()] == [4, 2]
        assert await store.delete("guest-a") == 1
        assert await store.active("m1") == []
    finally:
        await pool.close()


@needs_pg
def test_profiles_round_trip():
    asyncio.run(_round_trip())
