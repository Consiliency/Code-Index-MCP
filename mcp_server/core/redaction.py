"""One redaction for error text, before it is logged, stored or returned.

Any package can import this module: it needs nothing but ``re``.
"""

import re
from typing import Optional

# Bearer tokens, API keys and token-like parts of a text.
# Keep every part linear in the length of the text: no part may scan again what an
# earlier start position has already scanned.
_CREDENTIAL_NAME = r"(?:api[_-]?key|token|secret|passw(?:or)?d|authorization|credential)"
#: What follows ``-----BEGIN`` in a PEM private key, to the end of the text when truncated.
_PEM_KEY_REST = r" [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
_SECRET_REDACTION_PATTERN = re.compile(
    r"(?i:bearer\s+[A-Za-z0-9._\-]+)"
    # key=value / key: value where the key names a credential (api_key, token,
    # aws_secret_access_key, password, ...). Only the start of a name is tried, which is
    # also where a PEM block ends; the name is looked through once and never given back.
    r"|(?i:(?:(?<![A-Za-z0-9_.\-])|(?<=PRIVATE KEY-----))"
    r"(?=[A-Za-z0-9_.\-]*?" + _CREDENTIAL_NAME + r")[A-Za-z0-9_.\-]*+\s*+[=:]\s*+"
    # A switch such as QDRANT_REQUIRE_API_KEY=false is advice, not a credential.
    r"(?!(?:true|false)(?:[\s,;'\"]|\.?$|\.\s))"
    # "Authorization: Basic <credential>", unless that word may begin another match.
    r"(?:(?:bearer|basic)\s++(?!\S*?(?:bearer|-----BEGIN|" + _CREDENTIAL_NAME + r"))"
    r"[A-Za-z0-9._~+/\-]+=*(?=[\s,;'\"]|\Z)"
    # Any other value, which can be a PEM block.
    r"|[^\s,;'\"]+(?-i:(?<=-----BEGIN)" + _PEM_KEY_REST + r")?))"
    r"|(?:sk-[A-Za-z0-9_\-]{6,})"
    r"|(?:\bpa-[A-Za-z0-9._\-]{8,})"
    # GitHub tokens: classic (ghp_/gho_/ghu_/ghs_/ghr_) and fine-grained PATs.
    r"|(?:\bgh[pousr]_[A-Za-z0-9]{20,})"
    r"|(?:\bgithub_pat_[A-Za-z0-9_]{20,})"
    # AWS access key ids.
    r"|(?:\b(?:AKIA|ASIA)[0-9A-Z]{16}\b)"
    # Slack tokens.
    r"|(?:\bxox[abprs]-[A-Za-z0-9\-]{10,})"
    r"|(?:-----BEGIN" + _PEM_KEY_REST + r")"
    # Credentials embedded in URLs (scheme://user:password@host).
    r"|(?:(?<=://)[^/\s:@]+:[^/\s@]+@)"
)

# The value of name="value" or "name": "value"; the name stays readable. A quote may be
# escaped, as in JSON inside JSON: the closing quote has as many backslashes (``esc``) as
# the opening one, and one backslash more is an escaping backslash at that level. Without
# a closing quote the value ends with the line. Linear, like the pattern above.
_QUOTED_VALUE_PATTERN = re.compile(
    r"(?i:(?<![A-Za-z0-9_.\-])(?=[A-Za-z0-9_.\-]*?" + _CREDENTIAL_NAME + r")[A-Za-z0-9_.\-]*+"
    r"(?:\\{0,7}+['\"])?+\s*+[=:]{1,2}+>?+\s*+[bfru]{0,2}+)"
    r"(?P<esc>\\{0,7}+)(?P<quote>['\"])"
    # Nothing, one character, a switch, or the name of a setting such as OPENAI_API_KEY.
    r"(?!(?:(?i:true|false|none|null)|[A-Z][A-Z0-9_]*_(?:KEY|TOKEN|SECRET|PASSWORD)|[^\\\n])?"
    r"(?P=esc)(?P=quote))"
    # The quote that ends a text such as "Missing token:", and the punctuation after it.
    r"(?![ ,:;)\]}]{1,3}(?:(?P=esc)(?P=quote)|$|\n))"
    r"(?P<value>(?:\\(?P=esc)(?:\\(?P=esc)|(?P=esc)['\"])|(?!(?P=esc)(?P=quote))[^\n])++)"
)

_ONE_VALUE_SCHEMES = r"token|api-?key|api-?token|private-?token|key|negotiate|ntlm|dpop"
_PARAMETER_SCHEMES = (
    r"digest|hawk|oauth|signature|googlelogin|sharedkey(?:lite)?|scram-sha-(?:1|256)"
    r"|aws4-hmac-sha256"
)
# Parts of an Authorization header. A line that starts with a space or a tab continues the
# line before it, unless it is the next "Name: value" of an indented list.
_FOLD = r"\n[ \t]++(?![A-Za-z0-9_\-]++:\s)"
_HEADER_SPACE = r"(?:[ \t]|\r?" + _FOLD + r")"
#: The quote that closes the text around a header, not one inside a value such as "it's".
_CLOSING_QUOTE = r"\\{0,7}+['\"](?=[\s,;:.)\]}\\]|\Z)"
#: Only words in lower case up to the end, as in "authorization: missing header".
_WORDS = r"[a-z]++(?:[,.]?[ \t]++[a-z]++)*+[,.]?"
_PROSE = _WORDS + r"(?:" + _CLOSING_QUOTE + r"|[ \t\r]*+(?:\n|\Z))"

# More forms, each on its own. Only ``value`` is hidden.
_MORE_VALUE_PATTERNS = (
    # name = """value""", over several lines. Without closing quotes it ends with the text.
    re.compile(
        r"(?i:(?<![A-Za-z0-9_.\-])(?=[A-Za-z0-9_.\-]*?" + _CREDENTIAL_NAME + r")[A-Za-z0-9_.\-]*+"
        r"['\"]?+\s*+[=:]\s*+[bfru]{0,2}+)(?P<quotes>\"{3}|'{3})"
        r"(?P<value>(?:(?!(?P=quotes))[\s\S])++)"
    ),
    # Authorization: Bearer <value>, also if the value itself contains a word like "token".
    re.compile(
        r"(?i:authorization['\"]?+\s*+[=:]\s*+['\"]?+(?:bearer|basic)\s++)"
        r"(?P<value>[A-Za-z0-9._~+/\-]++=*+)"
    ),
    # The same for other schemes with one value, and for schemes with parameters, whose
    # names say nothing about them: there the rest of the line is hidden.
    re.compile(
        r"(?i:authorization['\"]?+\s*+[=:]\s*+['\"]?+"
        r"(?:" + _ONE_VALUE_SCHEMES + r")\s++)"
        r"(?P<value>[^\s,;'\"\])}]++)"
    ),
    re.compile(
        r"(?i:authorization['\"]?+\s*+[=:]\s*+['\"]?+"
        r"(?:" + _PARAMETER_SCHEMES + r")[ \t]++)(?P<value>[^\n]++)"
    ),
    # "password": 12345. Names with "token" are left out, because those numbers are counts.
    re.compile(
        r"(?i:(?:api[_-]?key|passw(?:or)?d|secret|credential)\\{0,7}+['\"]\s*+:\s*+)"
        r"(?P<value>-?[0-9][0-9.]*+)"
    ),
    # scheme://token@host and scheme://:password@host; "git" is the usual SSH user, no secret.
    re.compile(r"(?<=://)(?!git@)(?P<value>[^/\s@?#'\"<>]++@)"),
    re.compile(r"(?i:[?&]key=)(?P<value>[^\s&#'\"<>]++)"),
    # Google API keys.
    re.compile(r"(?P<value>AIza[A-Za-z0-9_\-]{16,})"),
)

# Authorization headers in running text, each rule on its own. Only ``value`` is hidden.
_HEADER_PATTERNS = (
    # The rule above for schemes with parameters, with the lines that continue the header.
    re.compile(
        r"(?i:authorization['\"]?+\s*+[=:]\s*+['\"]?+"
        r"(?:" + _PARAMETER_SCHEMES + r")" + _HEADER_SPACE + r"++)"
        r"(?P<value>(?:[^\n]|" + _FOLD + r")++)"
    ),
    # Any other scheme or none: all of the header, up to the end of the quoted text around
    # it. Quoted parts inside the value belong to it, but a quote that can close the text
    # around it always does, as after "=" at the end of a value. A switch, ordinary words
    # and, after a quoted name, a JSON object, list or number are no header.
    re.compile(
        r"(?i:authorization(?:['\"]\s*+[=:]" + _HEADER_SPACE + r"*+(?![\[{0-9])"
        r"|\s*+[=:]" + _HEADER_SPACE + r"*+)(?:\\{0,7}+['\"])?+"
        r"(?!(?:bearer|basic|" + _ONE_VALUE_SCHEMES + "|" + _PARAMETER_SCHEMES + r")\s)"
        r"(?!(?:true|false|none|null)(?:[\s,;'\")\]}]|\.?$|\.\s)))(?!" + _PROSE + r")"
        r"(?P<value>(?:(?<=[\s=:,;(\[{])(?!" + _CLOSING_QUOTE + r")(?P<inner>\\{0,7}+['\"])"
        r"(?:(?!(?P=inner))[^\n])*+(?P=inner)?+"
        r"|(?!" + _CLOSING_QUOTE + r")[^\n]|" + _FOLD + r")++)"
    ),
    # ("Authorization", "<value>"), but not a list of header names.
    re.compile(
        r"(?i:authorization)\\{0,7}+['\"]\s*+,\s*+[bfruBFRU]{0,2}+"
        r"(?P<esc>\\{0,7}+)(?P<quote>['\"])"
        r"(?!(?:[A-Za-z_\-]{0,30}+|" + _WORDS + r")(?P=esc)(?P=quote))"
        r"(?P<value>(?:\\(?P=esc)(?:\\(?P=esc)|(?P=esc)['\"])|(?!(?P=esc)(?P=quote))[^\n])++)"
    ),
)

# What reranker errors hide on top of that: switches, and everything attached to a value.
# Each rule runs on its own and continues through another start of itself, so no match can
# end between a credential and what announces it.
_NAME_AND_SEPARATOR = _CREDENTIAL_NAME + r"\s*+[=:]\s*+"
_ATTACHED_VALUE_PATTERNS = (
    re.compile(r"(?i:bearer\s++(?:bearer\s++|[A-Za-z0-9._\-])++)"),
    re.compile(
        r"(?i:" + _NAME_AND_SEPARATOR + r"(?:" + _NAME_AND_SEPARATOR + r"|bearer\s++|[^\s,;])++)"
    ),
    re.compile(r"\b(?:sk|pa)-[A-Za-z0-9._\-]{8,}"),
    re.compile(r"(?i:sk-[A-Za-z0-9\-]{6,})"),
)


def redact_secrets(
    text: Optional[str], *, strict: bool = False, headers: bool = True
) -> Optional[str]:
    """Return *text* with everything that looks like a credential replaced.

    Names stay readable where possible, and so do switches such as
    ``QDRANT_REQUIRE_API_KEY=false``. With *strict* those are hidden too, with
    quotes and brackets that follow a value. Reranker errors use it: they give no
    advice about settings. Without *headers* the rules for header lines are left out,
    for a caller that builds *text* from a name and its value.
    """
    if not text:
        return text
    text = str(text)
    # All patterns read the original text, so none can uncover what another one hides.
    spans = [match.span() for match in _SECRET_REDACTION_PATTERN.finditer(text)]
    header_patterns = _HEADER_PATTERNS if headers else ()
    for pattern in (_QUOTED_VALUE_PATTERN, *_MORE_VALUE_PATTERNS, *header_patterns):
        spans += [match.span("value") for match in pattern.finditer(text)]
    if strict:
        spans += [match.span() for p in _ATTACHED_VALUE_PATTERNS for match in p.finditer(text)]
    shown, position = [], 0
    for start, end in sorted(spans):
        if start >= position:
            shown += [text[position:start], "[REDACTED]"]
        position = max(position, end)
    return "".join(shown) + text[position:]
