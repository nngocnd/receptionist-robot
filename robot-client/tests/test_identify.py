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
