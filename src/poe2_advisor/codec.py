"""Decode a local export without allocating more than the XML size limit."""

import base64
import binascii
import re
import zlib
from xml.etree import ElementTree as ET

MAX_XML = 10 * 1024**2
MAX_CODE = 2 * 1024**2

_XML_TAG_RE = re.compile(r"<(?:[A-Za-z_][\w:.-]*)(?:\s+[^<>]*)?>", re.DOTALL)
_XML_ATTR_RE = re.compile(r"""(\s+[A-Za-z_][\w:.-]*\s*=\s*)(["'])(.*?)\2""", re.DOTALL)


def preserve_attr_newlines(xml: str) -> str:
    """Escape raw newlines inside XML tag attributes as &#10; so ElementTree preserves multiline customMods."""
    if "\n" not in xml and "\r" not in xml:
        return xml

    def _fix_attr(match: re.Match[str]) -> str:
        prefix, quote, val = match.group(1), match.group(2), match.group(3)
        if "\n" not in val and "\r" not in val:
            return match.group(0)
        escaped = val.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "&#10;")
        return f"{prefix}{quote}{escaped}{quote}"

    def _fix_tag(match: re.Match[str]) -> str:
        tag = match.group(0)
        if "\n" not in tag and "\r" not in tag:
            return tag
        return _XML_ATTR_RE.sub(_fix_attr, tag)

    return _XML_TAG_RE.sub(_fix_tag, xml)


def parse_xml(xml: str) -> ET.Element:
    """Parse PoB2 XML while preserving raw newlines inside attributes (e.g. Config customMods)."""
    return ET.fromstring(preserve_attr_newlines(xml))


class InputError(ValueError):
    def __init__(self, code: str, detail: str, hint: str, context: str | None = None):
        super().__init__(detail)
        self.code = code
        self.hint = hint
        self.context = context


def too_large(limit: int) -> InputError:
    return InputError("payload_too_large", f"Input exceeds {limit} bytes.", "Use a smaller PoB2 export.")


def decode(value: str) -> tuple[str, ET.Element, list[str]]:
    if len(value) > MAX_XML:
        raise too_large(MAX_XML)
    warnings = []
    stripped = value.lstrip("\ufeff \r\t\n")
    try:
        if stripped.startswith("<"):
            if len(value.encode("utf-8")) > MAX_XML:
                raise too_large(MAX_XML)
            xml = stripped
        else:
            if len(value) > MAX_CODE:
                raise too_large(MAX_CODE)
            token = b"".join(value.encode("ascii").split())
            # Some pasted codes use '*' in place of '/'. The zlib checksum
            # still has to match the entire uncompressed document.
            if b"*" in token:
                token = token.replace(b"*", b"/")
                warnings.append("Normalized '*' in the pasted Base64 alphabet.")
            data = base64.b64decode(token + b"=" * (-len(token) % 4), altchars=b"-_", validate=True)
            stream = zlib.decompressobj()
            raw = stream.decompress(data, MAX_XML + 1)
            if len(raw) > MAX_XML:
                raise too_large(MAX_XML)
            if not stream.eof or stream.unused_data:
                raise ValueError("Incomplete or trailing compressed data")
            xml = raw.decode("utf-8-sig")
        if "<!DOCTYPE" in xml or "\x00" in xml:
            raise ValueError("Unsupported XML declaration or encoding")
        root = parse_xml(xml)
        if root.tag != "PathOfBuilding2" or root.find("Build") is None:
            raise ValueError("Missing PoB2 build")
    except InputError:
        raise
    except (binascii.Error, ValueError, zlib.error, ET.ParseError, LookupError) as exc:
        raise InputError(
            "invalid_pob_code", "Invalid PoB2 export.", "Paste the full PoB2 code or XML."
        ) from exc
    return xml, root, warnings
