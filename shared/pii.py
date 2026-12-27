"""Find personal data and replace it with labels such as [PHONE_1].

We match on shape only and skip Aadhaar's checksum. Hiding a harmless number is better than leaking a real one.
"""
import re

# The zero of Hindi, Bengali, Punjabi, Gujarati, Odia, Tamil, Telugu, Kannada, Malayalam, Arabic, Urdu and wide digits.
# In each script 1 to 9 follow the zero. They become 0-9 one for one, so positions in the text stay the same.
ZEROS = "०০੦૦୦௦౦೦൦٠۰０"
OTHER_DIGITS = {ord(zero) + number: str(number) for zero in ZEROS for number in range(10)}

# What people put between groups of digits: spaces of any kind, line breaks, dashes, invisible characters
GAP = r"[\s\-\u2010-\u2014\u200b-\u200d\ufeff]{0,3}"

# Every pattern has a fixed longest length. Without the 64 (the longest name an address may have), a long text without
# any "@" would be read again from every letter, and one request could freeze the gateway.
PATTERNS = [
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+\-]{1,64}+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")),
    # Written out: "asha [at] example.com" and "asha at example dot com", but not "order at swiggy.com"
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+\-]{1,64}+(?:\s?[\[(]at[\])]\s?[A-Za-z0-9\-]{1,63}\s?(?:\.|[\[(]dot[\])]|\sdot\s)"
                         r"|\sat\s[A-Za-z0-9\-]{1,63}\sdot\s)\s?[A-Za-z]{2,}", re.IGNORECASE)),
    ("UPI", re.compile(r"[A-Za-z0-9._\-]{2,64}+@[A-Za-z]{2,}")),
    ("PAN", re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}\d{4}[A-Za-z](?![A-Za-z0-9])")),
    # With gaps we also need capitals and a valid fourth letter, or "order 4821 a" would match
    ("PAN", re.compile(rf"(?<![A-Za-z0-9])[A-Z]{{3}}[ABCFGHJLPT][A-Z]{GAP}\d{{4}}{GAP}[A-Z](?![A-Za-z0-9])")),
    # Numbers with a country code: +91 98765 43210, 919876543210, 00919876543210, +1 415 555 2671
    ("PHONE", re.compile(r"(?<!\d)(?:\+\d[\d \-()]{7,16}\d|(?:00)?91[6-9]\d{9})(?!\d)")),
    ("AADHAAR", re.compile(rf"(?<!\d)(?<!\d[\s\-])\d{{4}}{GAP}\d{{4}}{GAP}\d{{4}}(?!{GAP}\d)")),
    # Indian mobile: 10 digits starting 6 to 9, with an optional 0, gaps, dots or brackets
    ("PHONE", re.compile(rf"(?<!\d)0?\(?[6-9]{GAP}\d{GAP}\d\)?(?:{GAP}\d){{7}}(?!\d)")),
    # Landline: 022-24567890, (0484) 234 5678
    ("PHONE", re.compile(r"(?<!\d)\(?0\d{2,4}\)?[\s\-]{1,2}\d{3,4}[\s\-]?\d{3,4}(?!\d)")),
    ("PHONE", re.compile(r"(?<!\d)[6-9]\d{2}\.\d{3}\.\d{4}(?!\d)|(?<!\d)[6-9]\d{4}\.\d{5}(?!\d)")),
]

# Digits spoken as words: "nau aath saat..." or "नौ आठ सात..."
DIGIT_WORDS = (
    "शून्य|एक|दो|तीन|चार|पांच|पाँच|छह|छः|छे|सात|आठ|नौ"
    "|shunya|ek|do|teen|char|chaar|paanch|panch|chhah|chhe|chah|che|saat|aath|nau"
    "|zero|one|two|three|four|five|six|seven|eight|nine"
)
SPOKEN_NUMBER = re.compile(rf"(?<!\w)(?:(?:{DIGIT_WORDS})[\s,\-]+){{9,11}}(?:{DIGIT_WORDS})(?!\w)", re.IGNORECASE)
WORDS_IN_AADHAAR = 12


class Redactor:
    """Use one per request, so the same value always gets the same label inside that request."""

    def __init__(self) -> None:
        self.labels: dict[str, str] = {}
        self.counts: dict[str, int] = {}

    def redact(self, text: str) -> str:
        text = SPOKEN_NUMBER.sub(self._replace_spoken, text)
        for kind, pattern in PATTERNS:
            text = self._replace_pattern(text, kind, pattern)
        return text

    def redact_all(self, value):
        """Redact every string inside a nested structure of lists and dictionaries."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, list):
            return [self.redact_all(item) for item in value]
        if isinstance(value, dict):
            return {key: self.redact_all(item) for key, item in value.items()}
        return value

    def _label(self, kind: str, value: str) -> str:
        key = f"{kind}:{re.sub(r'[^0-9A-Za-z@.]', '', value).lower() or value}"
        if key not in self.labels:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.labels[key] = f"[{kind}_{self.counts[kind]}]"
        return self.labels[key]

    def _replace_spoken(self, match: re.Match) -> str:
        words = re.split(r"[\s,\-]+", match.group())
        return self._label("AADHAAR" if len(words) == WORDS_IN_AADHAAR else "PHONE", match.group())

    def _replace_pattern(self, text: str, kind: str, pattern: re.Pattern) -> str:
        searchable = text.translate(OTHER_DIGITS)
        pieces, position = [], 0
        for match in pattern.finditer(searchable):
            pieces += [text[position:match.start()], self._label(kind, match.group())]
            position = match.end()
        return "".join(pieces) + text[position:]
