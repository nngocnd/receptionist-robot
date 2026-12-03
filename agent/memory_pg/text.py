"""Text helpers of the write path: removing phone and ID numbers, and comparing contents.

PII rule, kept from the earlier memory: 9 or more digits, possibly split.
Widened for the formats guests say aloud: separators may be spaces, dots, dashes, slashes and
parentheses, up to two in a row, so "(028) 3812 3456" and "+84 912-345-678" are caught as
well as "0912345678" and a 12-digit CCCD. Shorter numbers (room 1203, a 4-digit hotline
extension) are kept. Numbers spoken as words ("không chín một...") are not caught.
"""

import re
import unicodedata

PII_NUMBER = re.compile(r"\+?\d(?:[\s.\-/()]{0,2}\d){8,}")
MASK = "[số đã ẩn]"


def mask_pii(text: str) -> str:
    return PII_NUMBER.sub(MASK, text)


def has_pii(text: str) -> bool:
    return PII_NUMBER.search(text) is not None


def normalize(text: str) -> str:
    """For comparing contents: lowercase, no Vietnamese diacritics, no punctuation, one space.
    'Làm ở  FPT Software.' -> 'lam o fpt software'"""
    text = text.replace("đ", "d").replace("Đ", "D")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return " ".join(text.split())
