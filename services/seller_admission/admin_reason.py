"""Validation for the reason recorded with a seller admission or proof decision."""

import re
import unicodedata

MIN_REASON = 20
MAX_REASON = 2000
_FILLER = re.compile(r"[<>{}\[\]]|\b(?:todo|tbd|lorem|ipsum|placeholder|n/?a|asdf|xxx+|test reason|reason here|your reason)\b", re.I)


def reason_is_typed(reason: str) -> bool:
    """A reason a person wrote about this store: long enough, printable, several different words, no template in it."""
    if not reason.isprintable():
        return False
    text = " ".join(unicodedata.normalize("NFKC", reason).split())
    words = re.findall(r"[^\W\d_]{2,}", text.lower())
    # Both lengths: the table's CHECK measures what was typed (a ligature can be one character typed and many words read).
    typed = len(reason.strip(" "))
    return (MIN_REASON <= typed <= MAX_REASON and len(text) >= MIN_REASON and len(set(words)) >= 4
            and not _FILLER.search(text))
