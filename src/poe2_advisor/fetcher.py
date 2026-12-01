import asyncio
import re
from urllib.parse import urljoin

import httpx

from .codec import InputError, too_large
from .settings import trust_env

MAX_DOWNLOAD = 1024**2
SHARE = re.compile(r"https://pobb\.in/([A-Za-z0-9_-]+)(?:/raw)?/?", re.ASCII | re.IGNORECASE)


def raw_url(url: str) -> str:
    match = SHARE.fullmatch(url)
    if not match:
        raise InputError("url_not_allowed", "Unsupported build URL.", "Use https://pobb.in/<build-id>.")
    return f"https://pobb.in/{match[1]}/raw"


async def fetch(url: str, transport: httpx.AsyncBaseTransport | None = None) -> str:
    target = raw_url(url)
    try:
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(
                transport=transport,
                follow_redirects=False,
                trust_env=trust_env(),
                headers={"Accept-Encoding": "identity"},
            ) as client,
        ):
            for _ in range(6):
                async with client.stream("GET", target) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            break
                        target = raw_url(urljoin(target, location))
                        continue
                    response.raise_for_status()
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise ValueError("Expected uncompressed transport")
                    length = response.headers.get("content-length")
                    if length and int(length) > MAX_DOWNLOAD:
                        raise too_large(MAX_DOWNLOAD)
                    body = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(body) + len(chunk) > MAX_DOWNLOAD:
                            raise too_large(MAX_DOWNLOAD)
                        body.extend(chunk)
                    return body.decode("utf-8-sig")
    except InputError:
        raise
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        raise InputError(
            "pob_fetch_failed", "Could not read the shared build.", "Retry or paste its code."
        ) from exc
    raise InputError("pob_fetch_failed", "Too many or invalid redirects.", "Paste the build code.")
