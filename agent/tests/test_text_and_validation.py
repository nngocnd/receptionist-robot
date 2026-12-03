"""PII removal, text normalization and validation of the extractor's reply. No database."""

from datetime import datetime, timedelta
import json

import pytest

from memory_pg.extract import LOCAL_TZ, ExtractionError, Turn, build_messages, parse
from memory_pg.text import has_pii, mask_pii, normalize

T0 = datetime(2026, 12, 3, 10, 0, tzinfo=LOCAL_TZ)
NEW = [Turn("user", "hi", T0), Turn("user", "bye", T0 + timedelta(minutes=5))]


@pytest.mark.parametrize(
    "text",
    [
        "số của tôi là 0912345678",
        "gọi 0912 345 678 nhé",
        "0912.345.678",
        "0912-345-678",
        "+84 912 345 678",
        "+84912345678",
        "(028) 3812 3456",
        "CCCD 001203004567",
        "CMND 012 345 678",
        "my number is +1 (415) 555-0123",
        "+44 20 7946 0958",
    ],
)
def test_pii_is_masked(text):
    assert has_pii(text)
    masked = mask_pii(text)
    assert not has_pii(masked)
    assert "[số đã ẩn]" in masked


@pytest.mark.parametrize(
    "text",
    ["phòng 1203 tầng 12", "năm 2026", "mã nhân viên 12345", "lúc 10:30 ngày 03/12", "ext 4567"],
)
def test_short_numbers_are_kept(text):
    assert not has_pii(text)
    assert mask_pii(text) == text


def test_normalize_ignores_diacritics_case_punctuation():
    assert normalize("Làm ở  FPT Software.") == normalize("lam o fpt software")
    assert normalize("Đức") == "duc"


def test_prompt_masks_turns_and_lists_stored_facts():
    msgs = build_messages({"company": "Works at FPT."}, [], [Turn("user", "call 0912345678", T0)])
    assert "0912345678" not in msgs[1]["content"]
    assert "company: Works at FPT." in msgs[1]["content"]
    assert "2026-12-03T10:00:00+07:00" in msgs[1]["content"]


def _reply(*items):
    return json.dumps({"memories": list(items)})


@pytest.mark.parametrize("raw", ["not json", "[]", '{"items": []}', '{"memories": {}}', ""])
def test_unusable_reply_drops_the_batch(raw):
    with pytest.raises(ExtractionError):
        parse(raw, NEW)


def test_valid_items_pass():
    r = parse(
        _reply(
            {"type": "personal", "key": "name", "content": "Tên là Minh.", "status": "new"},
            {"type": "episodic", "content": "Came to visit FPT.", "occurred_at": "2026-12-03T10:02:00+07:00"},
        ),
        NEW,
    )
    assert [(p.key, p.content, p.status) for p in r.personal] == [("name", "Tên là Minh.", "new")]
    assert r.episodic[0].occurred_at == T0 + timedelta(minutes=2)
    assert r.dropped == []


@pytest.mark.parametrize(
    "item, reason",
    [
        ("just a string", "not an object"),
        ({"type": "personal", "key": "name"}, "empty content"),
        ({"type": "personal", "key": "name", "content": "   "}, "empty content"),
        ({"type": "personal", "key": "salary", "content": "Earns a lot."}, "not allowed"),
        ({"type": "personal", "content": "No key."}, "not allowed"),
        ({"type": "opinion", "content": "Likes it."}, "type 'opinion' not allowed"),
        ({"type": "episodic", "content": "x" * 201}, "longer than 200"),
        ({"type": "personal", "key": "name", "content": "Phone 0912345678."}, "phone or ID"),
    ],
)
def test_invalid_items_are_dropped(item, reason):
    r = parse(_reply(item), NEW)
    assert not r.personal and not r.episodic
    assert len(r.dropped) == 1 and reason in r.dropped[0]


def test_second_item_for_same_key_is_dropped():
    r = parse(
        _reply(
            {"type": "personal", "key": "company", "content": "Works at A."},
            {"type": "personal", "key": "company", "content": "Works at B."},
        ),
        NEW,
    )
    assert [p.content for p in r.personal] == ["Works at A."]
    assert "second item" in r.dropped[0]


@pytest.mark.parametrize(
    "occurred_at",
    [None, "yesterday", "2026-12-03T10:02:00", "2026-12-01T10:00:00+07:00", "2027-01-01T00:00:00+07:00"],
)
def test_bad_or_out_of_range_time_falls_back_to_last_turn(occurred_at):
    r = parse(_reply({"type": "episodic", "content": "Visited.", "occurred_at": occurred_at}), NEW)
    assert r.episodic[0].occurred_at == NEW[-1].at
