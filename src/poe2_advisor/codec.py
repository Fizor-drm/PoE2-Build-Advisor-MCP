"""Decode a local export without allocating more than the XML size limit."""

import base64
import binascii
import zlib
from xml.etree import ElementTree as ET

MAX_XML = 10 * 1024**2
MAX_CODE = 2 * 1024**2


class InputError(ValueError):
    def __init__(self, code: str, detail: str, hint: str):
        super().__init__(detail)
        self.code = code
        self.hint = hint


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
        root = ET.fromstring(xml)
        if root.tag != "PathOfBuilding2" or root.find("Build") is None:
            raise ValueError("Missing PoB2 build")
    except InputError:
        raise
    except (binascii.Error, ValueError, zlib.error, ET.ParseError, LookupError) as exc:
        raise InputError(
            "invalid_pob_code", "Invalid PoB2 export.", "Paste the full PoB2 code or XML."
        ) from exc
    return xml, root, warnings
