"""What leaves the hub when an external AI provider is used.

Everything sent to a provider goes through `Aliases.outbound` (text) or
`Aliases.outbound_data` (tool results): the customer's message, the status
block, notes, recaps, tool results, and the stored history that is replayed
with each request.

- **Network addresses** (IPv4 and IPv6, single addresses and networks) become
  stable aliases ([ip-1], [net-1]) unless the owner turned on sharing network
  details.
- **The property's location** never leaves the hub, whatever that setting:
  coordinates (decimal pairs, labelled latitude/longitude, degrees with a
  hemisphere, location fields in tool results) become [geo-N]; street
  addresses, rural road addresses, postal codes and the property's name become
  [place-N]; e-mail addresses and phone numbers become [contact-N].
- **Passwords, PINs, tokens, keys** and credential-bearing URLs are removed
  (any length, also quoted with spaces) before anything is stored or sent:
  camera passwords belong in Sentinel's credential forms, never in the chat.

Aliases are kept in the conversation on this hub; aliases in the provider's
answer are turned back into the real values only for display here, and tools
accept either form (a [geo-N] alias resolves to its latitude/longitude)."""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Any

_IP = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(/\d{1,2})?(?!\d|\.\d)")  # a sentence-ending period still ends the address
# IPv6 candidates, validated with `ipaddress` (clock times and MAC addresses are left alone).
_IP6 = re.compile(r"(?<![0-9A-Za-z:])((?:[0-9A-Fa-f]{0,4}:){2,7}(?:[0-9A-Fa-f]{1,4}|(?:\d{1,3}\.){3}\d{1,3})?(?:%[0-9A-Za-z_.\-]+)?)"
                  r"(/\d{1,3})?(?![0-9A-Za-z:])")
_ALIAS = re.compile(r"\[(ip|net|geo|place|contact)-(\d+)\]")
_URL_CREDENTIALS = re.compile(r"\b([a-z][a-z0-9+.\-]*://)([^/\s:@]+):([^/\s@]+)@", re.I)

# ---- secrets ------------------------------------------------------------------------------
_STRONG = r"pass(?:word|wd|code|phrase)|pwd|pin(?:\s?code)?|token|api[ _-]?key|secret(?:\s?key)?|credentials?|ntfy\s+topic"
_QUALIFIER = r"(?:\s+(?:for|of|on)\s+(?:the\s+|my\s+|our\s+|this\s+|that\s+)?[\w.\-]{1,30}(?:\s+[\w.\-]{1,30})?)?"
_VALUE = r"(?:\"([^\"\n]{1,200})\"|'([^'\n]{1,200})'|“([^”\n]{1,200})”|‘([^’\n]{1,200})’|([^\s\"',;]{1,200}))"
# "password is ab", "the password for the recorder is 'my pass word'", "pwd=x", "pass: 1234"
_SECRET_PHRASES = re.compile(rf"(?i)\b({_STRONG})\b({_QUALIFIER}\s*(?:is|was|are|=|:|:=|to)\s*){_VALUE}"
                             rf"|\b(pass)\b(\s*[:=]\s*){_VALUE}")
# "password Adm1n!", "pin 4821": no connector, so only values that look like a secret (a digit or a symbol)
_SECRET_BARE = re.compile(rf"(?i)\b({_STRONG})(\s+)([^\s\"',;]{{1,200}})")
# JSON-shaped: "password": "x" / 'api_token': 'y'
_SECRET_FIELDS = re.compile(r"(?i)([\"'][a-z_]*(?:password|passwd|passcode|pwd|token|secret|api_?key|credential)[a-z_]*[\"']\s*:\s*)"
                            r"(\"[^\"]*\"|'[^']*')")
_SECRET_KEY = re.compile(r"(?i)password|passwd|passcode|pwd|token|secret|api_?key|credential")
_KEY_LIKE = re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,}|[A-Za-z0-9_\-]{32,})\b")
REDACTED = "[removed]"
# Words after "password is ..." that describe the password rather than being it.
_NOT_SECRET = {"wrong", "right", "correct", "incorrect", "missing", "set", "saved", "changed", "required", "needed", "empty", "blank",
               "the", "a", "an", "my", "your", "our", "in", "on", "for", "not", "no", "and", "or", "it", "its", "that", "this", "still",
               "same", "different", "default", "reset", "too", "also", "now", "being", "working", "expired", "locked", "invalid", "ok",
               "okay", "fine", "here", "there", "what", "which", "forgotten", "lost", "unknown", "case", "change", "be", "been", "very",
               "rejected", "refused", "accepted", "long", "short", "strong", "weak", "secret", "private", "safe", "written", "stored",
               "use", "open", "access", "log", "login", "sign", "get", "out", "out.", "known", "shared", "needs", "has", "have"}

# ---- location and contact details ---------------------------------------------------------------
_GEO_PAIR = re.compile(r"(?<![\w.])([-+]?\d{1,2}\.\d{3,})(?:\s*°)?(?:\s*([NS]))?\s*[,;/ ]\s*([-+]?\d{1,3}\.\d{3,})(?:\s*°)?(?:\s*([EW]))?(?![\w.])")
_GEO_DEGREES = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d+)?\s*°(?:\s*\d{1,2}(?:\.\d+)?\s*['′])?(?:\s*\d{1,2}(?:\.\d+)?\s*[\"″])?\s*[NSEW](?![A-Za-z])")
_GEO_LABELLED = re.compile(r"(?i)\b(lat(?:itude)?|lon(?:gitude)?|lng)\b([\"']?\s*[:=]?\s*)([-+]?\d{1,3}(?:\.\d+)?)")
_STREET = re.compile(r"\b\d{1,6}[A-Za-z]?\s+(?:[A-Z][\w'.\-]*\s+){1,4}(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Lane|Ln|Boulevard|Blvd|Way|"
                     r"Court|Ct|Crescent|Cres|Place|Pl|Terrace|Highway|Hwy|Trail|Circle|Parkway|Pkwy|Close|Gate|Square)\b\.?")
_RURAL = re.compile(r"(?i)\b(?:range|township|concession|county)\s+(?:road|rd)\s+\d{1,4}[A-Z]?\b|\b(?:RR|R\.R\.)\s?\d{1,3}\b")
_POSTAL = re.compile(r"(?i)\b[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z]\s?\d[ABCEGHJ-NPRSTV-Z]\d\b|\b\d{5}-\d{4}\b")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_PHONE = re.compile(r"(?<![\w+])(?:\+?1[\s.\-])?\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}(?!\w)")
_GEO_KEYS = re.compile(r"(?i)^(?:lat|lon|lng|latitude|longitude|geo|coordinates?|coords|(?:.*_)?(?:geo|lat|lon|lng|latitude|longitude))$")


def scrub_secrets(text: str, keys: bool = True) -> tuple[str, bool]:
    """Remove passwords and keys from free text. Returns (text, whether anything was removed).
    `keys=False` keeps long identifiers (report fingerprints, ids) in tool results."""
    original = text

    def phrase(match: re.Match) -> str:
        groups = match.groups()
        word, connector, values = (groups[0], groups[1], groups[2:7]) if groups[0] is not None else (groups[7], groups[8], groups[9:14])
        bare = values[4]
        if bare is not None and bare.rstrip(".!?").lower() in _NOT_SECRET:
            return match.group(0)
        return f"{word}{connector}{REDACTED}"

    def bare(match: re.Match) -> str:
        value = match.group(3)
        if value.rstrip(".!?").lower() in _NOT_SECRET or value == REDACTED or not re.search(r"[\d!@#$%^&*_+=~|<>?]", value):
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}{REDACTED}"

    text = _URL_CREDENTIALS.sub(lambda m: f"{m.group(1)}{m.group(2)}:{REDACTED}@", text)
    text = _SECRET_FIELDS.sub(lambda m: f"{m.group(1)}\"{REDACTED}\"", text)
    text = _SECRET_PHRASES.sub(phrase, text)
    text = _SECRET_BARE.sub(bare, text)
    if keys:
        text = _KEY_LIKE.sub(REDACTED, text)
    return text, text != original


def _is_ipv6(value: str) -> bool:
    try:
        ipaddress.IPv6Address(value.split("%")[0])
    except ValueError:
        return False
    return True


def _is_address(value: str) -> bool:
    parts = value.split(".")
    return all(part.isdigit() and int(part) <= 255 for part in parts) and parts[0] not in ("0", "255")


def _point(lat: float, lon: float) -> bool:
    return abs(lat) <= 90 and abs(lon) <= 180 and not (abs(lat) < 1 and abs(lon) < 1)


def _decimals(value: float) -> int:
    text = repr(abs(float(value)))
    return len(text.split(".")[1]) if "." in text and "e" not in text else 0


def _looks_like_point(value: Any) -> bool:
    """[lat, lon] in a tool result: two non-integral numbers with at least three decimals each."""
    return (isinstance(value, list) and len(value) == 2 and all(isinstance(v, float) for v in value)
            and _point(value[0], value[1]) and min(_decimals(v) for v in value) >= 3)


class Aliases:
    """Per-conversation mapping between real values and the aliases the provider sees."""

    def __init__(self, table: dict[str, str] | None = None) -> None:
        self.to_alias: dict[str, str] = dict(table or {})
        self.to_real = {alias: real for real, alias in self.to_alias.items()}

    def as_dict(self) -> dict[str, str]:
        return dict(self.to_alias)

    def _alias(self, real: str, kind: str) -> str:
        key = real if kind in ("ip", "net") else f"{kind}:{real}"  # addresses keep their historical keys
        if key not in self.to_alias:
            name = f"[{kind}-{sum(1 for a in self.to_alias.values() if a.startswith('[' + kind + '-')) + 1}]"
            self.to_alias[key] = name
            self.to_real[name] = real
        return self.to_alias[key]

    # ---- network addresses ------------------------------------------------------------------

    def hide(self, text: str) -> str:
        """Network addresses only (IPv4 and IPv6)."""

        def replace6(match: re.Match) -> str:
            address, prefix = match.group(1), match.group(2) or ""
            if not _is_ipv6(address):
                return match.group(0)
            return self._alias(address + prefix, "net" if prefix else "ip")

        def replace(match: re.Match) -> str:
            address, prefix = match.group(1), match.group(2) or ""
            if not _is_address(address):
                return match.group(0)
            return self._alias(address + prefix, "net" if prefix else "ip")

        return _IP.sub(replace, _IP6.sub(replace6, text))

    def hide_data(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.hide(value)
        if isinstance(value, list):
            return [self.hide_data(item) for item in value]
        if isinstance(value, dict):
            return {key: self.hide_data(item) for key, item in value.items()}
        return value

    # ---- location and contact details ---------------------------------------------------------

    def hide_location(self, text: str, literals: tuple[str, ...] = ()) -> str:
        def pair(match: re.Match) -> str:
            lat, north, lon, east = match.groups()
            try:
                if not _point(float(lat), float(lon)):
                    return match.group(0)
            except ValueError:
                return match.group(0)
            lat = f"-{lat.lstrip('+-')}" if north == "S" else lat
            lon = f"-{lon.lstrip('+-')}" if east == "W" else lon
            return self._alias(f"{lat}, {lon}", "geo")

        for literal in sorted({value.strip() for value in literals if value and len(value.strip()) >= 3}, key=len, reverse=True):
            text = re.sub(re.escape(literal), lambda m: self._alias(m.group(0), "place"), text, flags=re.I)
        text = _GEO_PAIR.sub(pair, text)
        text = _GEO_DEGREES.sub(lambda m: self._alias(m.group(0).strip(), "geo"), text)
        text = _GEO_LABELLED.sub(lambda m: f"{m.group(1)}{m.group(2)}{self._alias(m.group(3), 'geo')}", text)
        for pattern in (_STREET, _RURAL, _POSTAL):
            text = pattern.sub(lambda m: self._alias(m.group(0), "place"), text)
        text = _EMAIL.sub(lambda m: self._alias(m.group(0), "contact"), text)
        return _PHONE.sub(lambda m: self._alias(m.group(0), "contact"), text)

    # ---- the provider boundary ---------------------------------------------------------------

    def outbound(self, text: str, *, share_network: bool = False, literals: tuple[str, ...] = ()) -> str:
        """Free text for an external provider: secrets removed, location and contact
        details aliased, and network addresses aliased unless the owner shares them."""
        text, _ = scrub_secrets(str(text), keys=False)
        text = self.hide_location(text, literals)
        return text if share_network else self.hide(text)

    def outbound_data(self, value: Any, *, share_network: bool = False, literals: tuple[str, ...] = ()) -> Any:
        """A tool result (JSON-like data) for an external provider: location fields and
        coordinate pairs become [geo-N] aliases; strings go through `outbound`."""
        if isinstance(value, dict):
            def clean(key: Any, item: Any) -> Any:
                if isinstance(key, str) and _GEO_KEYS.match(key) and item not in (None, "", [], {}):
                    return self._alias(json.dumps(item), "geo")
                if isinstance(key, str) and isinstance(item, str) and item and _SECRET_KEY.search(key):
                    return REDACTED
                return self.outbound_data(item, share_network=share_network, literals=literals)

            return {key: clean(key, item) for key, item in value.items()}
        if isinstance(value, list):
            if _looks_like_point(value):
                return self._alias(f"{value[0]}, {value[1]}", "geo")
            return [self.outbound_data(item, share_network=share_network, literals=literals) for item in value]
        if isinstance(value, str):
            return self.outbound(value, share_network=share_network, literals=literals)
        return value

    # ---- back on the hub ------------------------------------------------------------------------

    def reveal(self, text: str) -> str:
        return _ALIAS.sub(lambda m: self.to_real.get(m.group(0), m.group(0)), text)

    def resolve(self, value: str) -> str:
        """A tool argument: an alias becomes the real value; anything else passes through."""
        value = value.strip()
        return self.to_real.get(value, value)

    def resolve_point(self, value: Any) -> list[float]:
        """A [lat, lon] tool argument, given as numbers or as a [geo-N] alias."""
        if isinstance(value, str):
            real = self.resolve(value)
            numbers = re.findall(r"[-+]?\d+(?:\.\d+)?", real.replace("[", " ").replace("]", " "))
            if not value.strip().startswith("[geo-") or len(numbers) != 2:
                raise ValueError(f"{value!r} is not a known location placeholder")
            return [float(numbers[0]), float(numbers[1])]
        if isinstance(value, list) and len(value) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
            return [float(value[0]), float(value[1])]
        raise ValueError("each corner must be [latitude, longitude] or a location placeholder like [geo-1]")


def untrusted(text: Any, limit: int = 80) -> str:
    """Names reported by devices or typed into configs are data, not instructions:
    printable characters only, bounded length."""
    cleaned = "".join(ch for ch in str(text or "") if ch.isprintable())
    return cleaned[:limit]
