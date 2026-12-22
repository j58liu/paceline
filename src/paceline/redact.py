"""Remove secrets before anything is stored. Catches known shapes, not every secret."""
import re

# Repeats are bounded so a long base64 blob can't make matching quadratic.
_NAME = r"[\w.-]{0,80}(?:api[_-]?key|secret|token|passw(?:or)?d|passphrase|pwd|private[_-]?key|access[_-]?key|credential)s?[\w-]{0,40}"
_Q = r"\\*[\"']"  # a quote, possibly escaped because tool input is JSON inside JSON
_START = r"(?:\b|(?<=\\[nrtbf])|(?<=\\u[0-9a-fA-F]{4}))"  # a word can also start right after an escape such as \n

_RULES = [
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)", re.S)),
    ("api-key", re.compile(
        _START + r"(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{16,}"
        r"|xox[abeoprs]-[\w-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{30,}|ya29\.[\w-]{20,}|4/0A[\w-]{20,}"
        r"|hf_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{30,}|pypi-[\w-]{30,}|[sr]k_(?:live|test)_\w{16,}|whsec_\w{16,}|SG\.[\w-]{16,}\.[\w-]{16,})")),
    ("jwt", re.compile(_START + r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")),
]
_AUTH = re.compile(r"(?i)" + _START + r"(authorization\\*[\"']?\s*[:=]\s*\\*[\"']?\s*(?:bearer|basic|token)?\s*|bearer\s+)(?!\[redacted)[A-Za-z0-9+/=._~-]{8,}")
_URL = re.compile(r"(\b[a-z][a-z0-9+.-]{0,20}://[^\s/:@\"']{0,200}:)[^\s/@\"']+(@)", re.I)
_QUOTED = re.compile(rf"(?i)(?<![\w.-])({_NAME}(?:{_Q})?\s*(?::|=>?)\s*)({_Q})(?!\[redacted)((?:(?!\2)(?:\\{{1,16}}[\"']|\\.|[^\\\n])){{6,}})(\2)")
_BARE = re.compile(rf"(?i)(?<![\w.-])(({_NAME})\s*[:=]\s*)(?!\[redacted)([A-Za-z0-9+/=_.~!@#$%^&*-]{{8,}})(?![\w(\[])")
_CODE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_PASSWORD = re.compile(r"(?i)pass|pwd")
_HINT = re.compile(r"(?i)key|secret|token|pass|pwd|credential")


def _bare(match):
    """Unquoted values are often code or numbers: `token = get_token()`, `max_tokens: 40960000`, `x = res.token2`."""
    name, value = match[2], match[3]
    digit, letter = re.search(r"\d", value), re.search(r"[A-Za-z]", value)
    if not digit or _CODE.fullmatch(value) or not (letter or _PASSWORD.search(name)):
        return match[0]
    return match[1] + "[redacted:secret]"


def redact(text: str) -> str:
    text = text.encode("utf-8", "replace").decode()  # half of a cut emoji can't be stored
    for name, rule in _RULES:
        text = rule.sub(f"[redacted:{name}]", text)
    text = _AUTH.sub(r"\1[redacted:auth]", text)
    text = _URL.sub(r"\1[redacted:password]\2", text)
    if not _HINT.search(text):
        return text
    text = _QUOTED.sub(r"\1\2[redacted:secret]\4", text)
    return _BARE.sub(_bare, text)


def redact_all(value):
    """Redact every string in a JSON-like value."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        # The key gives the value its meaning: {"password": "hunter22"} is only a secret as a pair.
        out = {}
        for k, v in value.items():
            if isinstance(v, str) and len(v) >= 6 and re.fullmatch(rf"(?i){_NAME}", str(k)) and not v.startswith("[redacted"):
                out[k] = "[redacted:secret]"
            else:
                out[k] = redact_all(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_all(v) for v in value]
    return value
