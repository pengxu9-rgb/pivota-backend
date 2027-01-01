"""Bounded, static checks for conflicting declarations on merchant pages."""
import re

from services.payment_orchestration.storefront_contract import VerificationError

_MAX_DEPTH = 64
# Treat comments as whitespace only between tokens in a declaration. Stripping
# them from the document would corrupt strings such as "https://..." and move
# the literal offsets. Never backtrack into a comment to find another token.
_GAP = r"(?:\s|//[^\r\n\u2028\u2029]*|/\*(?s:.*?)\*/)*+"
# Grouping does not break a reference. After the root and each member, look
# past closing parentheses for the next selector or assignment. Keep the
# original text intact so literal checks still use the correct value offset.
_AFTER = rf"{_GAP}(?:\){_GAP})*+"
_REFERENCE_END = re.compile(_AFTER)
_OPTIONAL = rf"(?:\?\.{_GAP})?"
_MEMBER = re.compile(rf"(?:\??\.{_GAP}([\w$]+)|{_OPTIONAL}\[)")
_KEY = re.compile(rf"""{_GAP}(["'\x60])(\w+)\1{_GAP}""")
# Scan bracket contents without treating brackets inside strings or comments
# as delimiters. Computed keys are never evaluated, even when they look simple.
_TOKEN = re.compile(r"""
    [^\[\]"'\x60/]++ | \[ | \] | //[^\r\n\u2028\u2029]* | /\*.*?\*/ | /(?![/*])
    | (["'\x60]) (?: \\. | (?!\1)[^\\] )*+ \1
""", re.VERBOSE | re.DOTALL)
_ASSIGN = re.compile(r"(\+\+|--|(?:\|\||&&|\?\?|\*\*|>>>|>>|<<|[+*/%&|^-])=|=(?![=>]))")
_BUILTIN = re.compile(rf"""\b(?:Object|Reflect)\b|\[{_GAP}["'\x60](?:Object|Reflect)["'\x60]{_GAP}\]""")
_MUTATORS = {"assign", "defineProperty", "defineProperties", "set", "deleteProperty", "setPrototypeOf"}
_GLOBAL = rf"""(?:(?:window|self|globalThis){_AFTER}(?:\??\.{_GAP})?)?"""
_CALL = rf"""
    {_AFTER}{_OPTIONAL}\({_GAP}(?:\({_GAP})*
    {_GLOBAL}
"""


class Declarations:
    """Conservatively detect writes to named globals, without evaluating a script."""

    def __init__(self, names, *, encoded_alias=None):
        name = "(?:" + "|".join(map(re.escape, names)) + ")"
        root = rf"""\b{name}\b|\[{_GAP}(?P<q>["'\x60]){name}(?P=q){_GAP}\]"""
        if encoded_alias:
            literal = rf"""(?P<quote>["'\x60]){re.escape(encoded_alias)}(?P=quote)"""
            # Only the known encoded key, decoded by atob or its browser-global
            # spellings. Grouping and optional calls preserve the same alias.
            before = rf"{_GAP}(?:\({_GAP})*+"
            decoder = rf"""(?:\batob\b|\[{_GAP}(?P<fnquote>["'\x60])atob(?P=fnquote){_GAP}\])"""
            call = rf"{before}{_GLOBAL}{decoder}{_AFTER}{_OPTIONAL}\("
            root += rf"|\[{call}{before}{literal}(?:{_AFTER},)?{_GAP}\){_AFTER}\]"
        root = "(?:" + root + ")"
        self.reference = re.compile(root)
        self.target = re.compile(_CALL + root, re.VERBOSE)
        self.prefix = re.compile(rf"(?:\bdelete\b|\+\+|--){_GAP}(?:\({_GAP})*+{_GLOBAL}{root}")

    def writes(self, text):
        """Yield the first field, simple-assignment flag and offset of its value."""
        if self.prefix.search(text):
            raise VerificationError("product_url_mismatch")
        # Only the first argument is a target. Copying from a theme into {}
        # is safe, but a computed method cannot prove a read.
        for builtin in _BUILTIN.finditer(text):
            method, end = _member(text, builtin.end())
            if (method == "" or method in _MUTATORS) and self.target.match(text, end):
                raise VerificationError("product_url_mismatch")
        for root in self.reference.finditer(text):
            field, end = _member(text, root.end())
            # Nested references are also checked independently.
            depth = 0
            member = field
            while member is not None:
                depth += 1
                if depth > _MAX_DEPTH:
                    raise VerificationError("product_url_mismatch")
                member, end = _member(text, end)
            op = _ASSIGN.match(text, end)
            if op:
                yield field, depth <= 1 and op[1] == "=", op.end()


def _member(text, pos):
    """Return the next name and offset. Empty means computed, None ends the path."""
    pos = _REFERENCE_END.match(text, pos).end()
    member = _MEMBER.match(text, pos)
    if not member:
        return None, pos
    if member[1]:
        return member[1], member.end()
    start = member.end()
    pos = start
    depth = 1
    while depth:
        token = _TOKEN.match(text, pos)
        if depth > _MAX_DEPTH or not token:
            raise VerificationError("product_url_mismatch")
        if text[pos] == "[":
            depth += 1
        elif text[pos] == "]":
            depth -= 1
        pos = token.end()
    key = _KEY.fullmatch(text, start, pos - 1)
    return key[2] if key else "", pos
