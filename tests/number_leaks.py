"""Looking for a short number in a text that also holds random ids, times or timings: `"4399" not in text` fails by chance
(ap_788c24399a4c...). Those are taken out first; what is left is searched as it always was, so a number inside a longer one (a
card number's last four) or glued to a word is still found. NOT for a number that can itself look like one of those parts: a run
of 24-64 hex digits (a long amount, too) or the digits after a dot when there are three or more (a 3-decimal amount, a rate):
search those with plain `in`."""

import re

_BY_CHANCE = re.compile(
    r"(?<![0-9A-Za-z])[a-z]{2,6}_[0-9a-f]{24}(?![0-9A-Za-z])"                     # our ids: ap_, pp_, rp_, pcn_, ...
    r"|(?<![0-9A-Za-z])[0-9a-f]{24,64}(?![0-9A-Za-z])"                            # a handle, a digest (no card number is as long)
    r"|(?<![0-9A-Za-z])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9A-Za-z])"  # a uuid
    r"|\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?"      # a time
    r"|datetime\.datetime\([^()]*(?:\([^()]*\)[^()]*)*\)"                         # its repr
    r"|(?<=\d)\.\d{3,}"                                                          # 3+ digits after a digit's dot: a timing's fraction, but also a 3-decimal amount or a rate
    r"|\.py:\d+"                                                                 # a log record's own line
)


def without_chance(text: str) -> str:
    return _BY_CHANCE.sub("<>", text)


def says_number(text: str, number: str) -> bool:
    """`number` is in `text`, the parts that hold any digits by chance left out."""
    return number in without_chance(text)
