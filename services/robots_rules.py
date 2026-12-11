"""One robots.txt reader (RFC 9309) for every crawler path: `crawl_politeness` and the census job.

Plain text in, decisions out; nothing here fetches.

GROUPS. A group is a run of `User-agent:` lines and the rules after it; a `User-agent:` line that
follows an Allow or Disallow line starts the next group, and blank lines and `Crawl-delay:` lines do
not (RFC 9309 2.1). Every group
naming a name is MERGED into one rule list for that name (RFC 9309 2.2.1), and a group naming several
names (`*` among them) gives its rules to each.

NAMES. A `User-agent:` value is cut to its product token (the text before the first "/", so
`PivotaAgent/1.0` and `PivotaBot/*` name PivotaAgent and PivotaBot) and compared EXACTLY, ignoring
case. `User-agent: bot` or `Pivota` names neither: the stdlib parser's substring match would bind
us to both.

WHICH GROUPS BIND (`binding`). An agent may answer to several names (our crawler: PivotaAgent, and
PivotaBot, its name before). Every name some group names binds, and a path is allowed only if each
of those names' merged rules allows it; the `*` rules decide only when no group names any of them.
So a PivotaAgent Allow does not lift a PivotaBot Disallow: that line was written for this crawler,
and nothing on the site withdrew it.

RULES (`path_allowed`). The longest matching pattern wins and Allow wins a tie; no matching rule
allows. `*` is any run of characters, a trailing `$` ties the pattern to the end of the path,
anything else is literal (percent-encoding and case are compared as written), and without `$` the
pattern is a prefix. A pattern too large to evaluate FAILS CLOSED: as a Disallow it disallows, as an
Allow it is not there.

CRAWL-DELAY. Not in RFC 9309; read as the largest delay any binding name's groups ask for. A group
naming us without one means no delay from robots.txt, even if `*` has one: the `*` group does not
bind us then.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

MAX_PATTERN_CHARS = 512
MAX_PATTERN_STARS = 16
# Rules kept for the names asked about plus `*`; groups of other names are neither kept nor counted.
MAX_RULES = 5000
# Longest path (plus `?query`) evaluated; a longer one is not allowed.
MAX_PATH_CHARS = 8192

Rule = Tuple[bool, str]  # (allow, pattern)

_DELAY_RE = re.compile(r"\d+(?:\.\d+)?")


class TooManyRules(Exception):
    """More than `MAX_RULES` rules bind the names asked about: the file is not evaluated."""


@dataclass(frozen=True)
class Robots:
    """A robots.txt read for a set of names (lower-cased product tokens, plus `*`)."""

    named: FrozenSet[str]
    rules: Dict[str, List[Rule]]
    delays: Dict[str, float]


def agent_name(value: str) -> str:
    """A `User-agent:` value's product token, lower-cased: `PivotaAgent/1.0` -> `pivotaagent`."""
    return value.split("/", 1)[0].strip().lower()


def parse(text: str, names: Iterable[str], *, max_rules: int = MAX_RULES) -> Robots:
    """Read `text` for `names` (and `*`). One pass over the lines; raises `TooManyRules`."""
    wanted = {agent_name(name) for name in names if agent_name(name)} | {"*"}
    rules: Dict[str, List[Rule]] = {}
    delays: Dict[str, float] = {}
    group_delays: List[Tuple[set, float]] = []  # (the group's agent set, still growing, delay)
    named: set = set()
    agents: set = set()
    listing_agents = False
    count = 0
    for line in text.splitlines():
        key, colon, value = line.split("#", 1)[0].partition(":")
        if not colon:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if not listing_agents:
                agents, listing_agents = set(), True
            name = agent_name(value)
            if name in wanted:
                agents.add(name)
                named.add(name)
        elif key in ("allow", "disallow"):
            listing_agents = False
            if not value or not agents:
                continue  # an empty pattern matches nothing; a rule outside our groups is not ours
            for name in agents:
                rules.setdefault(name, []).append((key == "allow", value))
            count += 1
            if count > max_rules:
                raise TooManyRules()
        elif key == "crawl-delay":
            # NOT the end of the agent list: only Allow/Disallow end it, so `User-agent: PivotaBot`,
            # `Crawl-delay: 5`, `User-agent: *`, `Disallow: /x` is one group of two names. The delay
            # belongs to the group, including agent lines that follow it.
            if _DELAY_RE.fullmatch(value):  # `agents` may still be empty: later lines fill it
                group_delays.append((agents, float(value)))
    for group, delay in group_delays:
        for name in group:
            delays[name] = max(delays.get(name, 0.0), delay)
    return Robots(frozenset(named), rules, delays)


def binding(robots: Robots, names: Sequence[str]) -> List[str]:
    """The names whose rules bind an agent answering to `names`: each of them some group names,
    else `*` (if any group names it), else none."""
    ours = [name for name in dict.fromkeys(agent_name(n) for n in names) if name in robots.named]
    if ours:
        return ours
    return ["*"] if "*" in robots.named else []


def glob_matches(pattern: str, path: str) -> bool:
    """Does a robots path pattern match `path`? `*` is any run of characters, a trailing `$` ties
    the pattern to the end of the path, anything else is literal (percent-encoding is compared as
    written), and without `$` the pattern is a prefix.

    LINEAR. The pattern is split on `*`: the first piece must be a prefix of the path, each middle
    piece is found (`str.find`) after the previous one, and the last piece is found after them --
    or, with `$`, must end the path without overlapping them. Taking each piece at its leftmost
    place never loses a match, so nothing is retried: the cost is about len(pattern) + len(path),
    not their product (a quadratic matcher, fed hostile patterns and a long caller-chosen path,
    held the event loop for a minute)."""
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    pieces = pattern.split("*")
    first = pieces[0]
    if not path.startswith(first):
        return False
    if len(pieces) == 1:
        return len(path) == len(first) if anchored else True
    pos = len(first)
    for piece in pieces[1:-1]:
        if piece:
            found = path.find(piece, pos)
            if found < 0:
                return False
            pos = found + len(piece)
    last = pieces[-1]
    if anchored:
        return path.endswith(last) and len(path) - len(last) >= pos
    return path.find(last, pos) >= 0


def path_allowed(rules: Sequence[Rule], path: str) -> bool:
    """Longest matching pattern wins; Allow wins a tie; no matching rule allows."""
    best: Optional[Tuple[int, bool]] = None
    for allow, raw in rules:
        if len(raw) > MAX_PATTERN_CHARS and "*" not in raw:
            too_large = True
        else:
            pattern = re.sub(r"\*+", "*", raw)  # a run of `*` means what one does
            too_large = len(pattern) > MAX_PATTERN_CHARS or pattern.count("*") > MAX_PATTERN_STARS
        if too_large:
            # Not evaluated. FAIL CLOSED: as a Disallow it disallows, as an Allow it is not there.
            if allow:
                continue
            return False
        if glob_matches(pattern, path):
            candidate = (len(pattern), allow)
            if best is None or candidate > best:
                best = candidate
    return best is None or best[1]


def allows(robots: Robots, names: Sequence[str], path: str) -> bool:
    """Is `path` (path plus `?query`, as written) allowed for an agent answering to `names`?

    A path longer than `MAX_PATH_CHARS` is not evaluated and is NOT allowed (fail closed): servers
    commonly refuse request lines that long (414), and every rule costs time in its length."""
    if len(path) > MAX_PATH_CHARS:
        return False
    return all(path_allowed(robots.rules.get(name, ()), path) for name in binding(robots, names))


def crawl_delay(robots: Robots, names: Sequence[str]) -> Optional[float]:
    """The largest `Crawl-delay` any binding name's groups ask for, else None."""
    delays = [robots.delays[name] for name in binding(robots, names) if name in robots.delays]
    return max(delays) if delays else None


@dataclass
class RobotsFile:
    """A fetched robots.txt, read once per set of names that asks about it (lanes with different
    agents share one fetch per host)."""

    text: str
    _read: Dict[Tuple[str, ...], object] = field(default_factory=dict, repr=False)

    def for_names(self, names: Sequence[str]) -> Robots:
        """`parse(text, names)`, memoised; raises `TooManyRules` (every time it is asked)."""
        key = tuple(sorted({agent_name(n) for n in names}))
        got = self._read.get(key)
        if got is None:
            try:
                got = parse(self.text, key)
            except TooManyRules as exc:
                got = exc
            self._read[key] = got
        if isinstance(got, TooManyRules):
            raise TooManyRules()
        return got  # type: ignore[return-value]
