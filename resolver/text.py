"""Small text helpers shared by retrieval, the offline model and the checks."""
import re

STOP = set(
    "a an and are as at be been but by can could did do does for from had has have how i if in into is it its "
    "just like may me might more most must my no not of on or our shall should so some such than that the their "
    "them then there these they this those to too us was we were what when where which while who why will with "
    "would you your get gets got keep keeps up after before about again any all one same".split()
)
CITATION = re.compile(r"\[((?:D\d+|T-\d+|ACCOUNT-C\d+))\]")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
CARD = re.compile(r"\bcard ending \d{4}\b|\b(?:\d[ -]?){13,16}\b", re.I)
PHONE = re.compile(r"(?<!\d)(?:\+\d{1,3}[ -]?)?\(?\d{3}\)?[ -]\d{3}[ -]\d{4}(?!\d)")


def stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed") and not w.endswith("eed"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not re.search(r"(ss|us|is)$", w):
        return w[:-1]
    return w


def tokenize(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [stem(w) for w in words if w not in STOP and (len(w) > 1 or w.isdigit())]


def terms(text: str) -> set[str]:
    return set(tokenize(text))


def sentences(text: str) -> list[str]:
    # split after . ! ? or after a trailing citation like "... minutes. [D01]"
    parts = re.split(r"(?<=[.!?\]])\s+(?=[A-Z0-9\"'(])|\n+", text.strip())
    return [p.strip() for p in parts if p.strip()]


def coverage(needle: str, haystack: str) -> float:
    """Share of the needle's content terms that appear in the haystack."""
    n = terms(CITATION.sub("", needle))
    return len(n & terms(haystack)) / len(n) if n else 0.0


def citations(text: str) -> list[str]:
    seen = []
    for c in CITATION.findall(text):
        if c not in seen:
            seen.append(c)
    return seen


def redact(text: str) -> str:
    text = EMAIL.sub("[email]", text)
    text = CARD.sub("[card]", text)
    return PHONE.sub("[phone]", text)
