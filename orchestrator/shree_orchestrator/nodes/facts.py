"""Facts on a card line that must have been SAID: numbers, months, years, zodiac signs and initials.

An info card line is a short English summary of her Hindi/Hinglish narration, so it cannot be matched
word by word. What can be checked is every hard fact on it: each number, month, year, sign or initial on
a line has to occur in the transcript words the line quotes (spelled as digits, in English, in Hindi or
in Devanagari transliteration, the ways she and the ASR write them).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from shree_orchestrator.nodes.timeline import _sim, normalise

Fact = tuple[str, str]  # (kind, key): ("number", "7"), ("month", "june"), ("sign", "leo"), ...

_NUMBERS: dict[int, tuple[str, ...]] = {
    0: ("zero", "ज़ीरो", "शून्य"), 1: ("one", "वन", "एक"), 2: ("two", "टू", "दो"),
    3: ("three", "थ्री", "तीन"), 4: ("four", "फोर", "फ़ोर", "चार"), 5: ("five", "फाइव", "फ़ाइव", "पांच"),
    6: ("six", "सिक्स", "छह", "छः", "छे"), 7: ("seven", "सेवन", "सात"), 8: ("eight", "एट", "ऐट", "आठ"),
    9: ("nine", "नाइन", "नौ"), 10: ("ten", "टेन", "दस"), 11: ("eleven", "इलेवन", "ग्यारह"),
    12: ("twelve", "ट्वेल्व", "बारह"), 13: ("thirteen", "थर्टीन", "तेरह"), 14: ("fourteen", "फोर्टीन", "चौदह"),
    15: ("fifteen", "फिफ्टीन", "पंद्रह"), 16: ("sixteen", "सिक्सटीन", "सोलह"),
    17: ("seventeen", "सेवनटीन", "सत्रह"), 18: ("eighteen", "एटीन", "अठारह"),
    19: ("nineteen", "नाइनटीन", "उन्नीस"), 20: ("twenty", "ट्वेंटी", "बीस"), 30: ("thirty", "थर्टी", "तीस"),
    40: ("forty", "फोर्टी", "चालीस"), 50: ("fifty", "फिफ्टी", "पचास"), 60: ("sixty", "सिक्सटी", "साठ"),
    70: ("seventy", "सेवेंटी", "सत्तर"), 80: ("eighty", "एटी", "अस्सी"), 90: ("ninety", "नाइंटी", "नब्बे"),
    100: ("hundred", "हंड्रेड", "सौ"),
}  # fmt: skip
_WORD_NUMBER = {v[0]: k for k, v in _NUMBERS.items()}
MONTHS: dict[str, tuple[str, ...]] = {
    "january": ("जनवरी", "जैनुअरी"), "february": ("फरवरी", "फेब्रुअरी"), "march": ("मार्च",),
    "april": ("अप्रैल", "एप्रिल"), "may": ("मई",), "june": ("जून",), "july": ("जुलाई",),
    "august": ("अगस्त", "ऑगस्ट"), "september": ("सितंबर", "सितम्बर", "सेप्टेंबर", "सेप्टेम्बर"),
    "october": ("अक्टूबर", "ऑक्टोबर"), "november": ("नवंबर", "नवम्बर", "नोवेंबर"),
    "december": ("दिसंबर", "दिसम्बर", "डिसेंबर"),
}  # fmt: skip
SIGN_WORDS: dict[str, tuple[str, ...]] = {  # English, Hindi name, Devanagari spellings (dev-set ASR included)
    "aries": ("mesh", "मेष", "एरीज़", "एरीस", "एरिस"), "taurus": ("vrishabh", "वृषभ", "टॉरस", "टोरस", "चौरस"),
    "gemini": ("mithun", "मिथुन", "जेमिनी", "जैमिनी"), "cancer": ("kark", "कर्क", "कैंसर", "कैंसिस"),
    "leo": ("singh", "सिंह", "लियो"), "virgo": ("kanya", "कन्या", "वर्गो", "विर्गो", "वर्ग"),
    "libra": ("tula", "तुला", "लिब्रा", "लीब्रा"),
    "scorpio": ("vrishchik", "वृश्चिक", "स्कॉर्पियो", "स्कोर्पियो", "कॉपियो"),
    "sagittarius": ("dhanu", "धनु", "सैजिटेरियस", "सजिटेरियस", "solitaries"),
    "capricorn": ("makar", "मकर", "कैप्रिकॉर्न", "कैप्रिकॉन"),
    "aquarius": ("kumbh", "कुंभ", "एक्वेरियस", "क्वाइरस"), "pisces": ("meen", "मीन", "पाइसिस", "पाइसीज़", "पिसेस"),
}  # fmt: skip
LETTERS: dict[str, tuple[str, ...]] = {
    "a": ("ए",), "b": ("बी",), "c": ("सी",), "d": ("डी",), "e": ("ई",), "f": ("एफ",), "g": ("जी",),
    "h": ("एच", "एज"), "i": ("आई",), "j": ("जे",), "k": ("के",), "l": ("एल",), "m": ("एम",), "n": ("एन",),
    "o": ("ओ",), "p": ("पी",), "q": ("क्यू",), "r": ("आर",), "s": ("एस",), "t": ("टी",), "u": ("यू",),
    "v": ("वी",), "w": ("डब्ल्यू",), "x": ("एक्स",), "y": ("वाई",), "z": ("ज़ेड", "जेड"),
}  # fmt: skip

_DEV_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
_SIGN_RE = re.compile(r"\b(" + "|".join(SIGN_WORDS) + r")\b", re.I)
_MONTH_RE = re.compile(r"\b(" + "|".join(m.title() for m in MONTHS) + r")\b")


def facts_of(line: str, initials: bool = False) -> list[Fact]:
    """The facts on a card line. ``initials``: the card lists initials (single capital letters)."""
    out: list[Fact] = []
    for y in re.findall(r"\b(20\d\d)\b", line):
        out.append(("year", y))
    rest = re.sub(r"\b20\d\d\b", " ", line)
    out += [("number", str(int(n))) for n in re.findall(r"\b(\d{1,3})\b", rest)]
    out += [("number", str(_WORD_NUMBER[w.lower()])) for w in re.findall(r"\b([A-Za-z]+)\b", rest)
            if w.lower() in _WORD_NUMBER]  # fmt: skip
    for m in _MONTH_RE.finditer(line):
        word = m.group(1)
        # "May" first on a line is the verb ("May take you for granted"), not the month
        if word == "May" and not line[: m.start()].strip(" \u2022\u2013-:/,"):
            continue
        out.append(("month", word.lower()))
    out += [("sign", s.lower()) for s in _SIGN_RE.findall(line) if s[0].isupper()]
    if initials:
        out += [("initial", c.lower()) for c in re.findall(r"(?<![A-Za-z'])([A-Z])(?![A-Za-z'])", line)]
    return list(dict.fromkeys(out))


def _aliases(f: Fact) -> list[str]:
    kind, key = f
    if kind == "number":
        n = int(key)
        return [key, *_NUMBERS.get(n, ())]
    if kind == "year":
        return [key]
    if kind == "month":
        return [key, *MONTHS[key]]
    if kind == "sign":
        return [key, *SIGN_WORDS[key]]
    return [key, *LETTERS.get(key, ())]


def spoken(f: Fact, words: Sequence[str]) -> bool:
    """Is fact ``f`` among ``words`` (transcript words)? Digits by value; words exactly when short,
    else at least 0.8 alike (spelling-tolerant, as the quotes)."""
    keys = [normalise(w).translate(_DEV_DIGITS) for w in words]
    if f[0] in ("number", "year"):
        for k in keys:
            if any(d == f[1] for d in re.findall(r"\d+", k)):
                return True
    for alias in (normalise(a) for a in _aliases(f)):
        for k in keys:
            if k == alias or (len(alias) > 3 and len(k) > 3 and _sim(alias, k) >= 0.8):
                return True
    return False


def missing(line: str, words: Sequence[str], initials: bool = False) -> list[Fact]:
    """The facts on ``line`` that ``words`` do not contain."""
    return [f for f in facts_of(line, initials) if not spoken(f, words)]
