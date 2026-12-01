import asyncio

import httpx
import pytest

from poe2_advisor.codec import InputError
from poe2_advisor.fetcher import MAX_DOWNLOAD, fetch


class Body(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def test_raw_path_and_allowed_redirect():
    def handle(request):
        if request.url.path == "/abc/raw":
            return httpx.Response(302, headers={"location": "/xyz/raw"})
        assert str(request.url) == "https://pobb.in/xyz/raw"
        return httpx.Response(200, stream=Body(b"the ", b"code"))

    assert asyncio.run(fetch("https://pobb.in/abc", httpx.MockTransport(handle))) == "the code"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(302, headers={"location": "https://example.com/bad"}), "url_not_allowed"),
        (httpx.Response(200, stream=Body(b"x" * MAX_DOWNLOAD, b"!")), "payload_too_large"),
        (httpx.Response(404), "pob_fetch_failed"),
    ],
)
def test_fetch_errors(response, error):
    def handle(request):
        assert request.url.host == "pobb.in"
        return response

    with pytest.raises(InputError) as caught:
        asyncio.run(fetch("https://pobb.in/abc", httpx.MockTransport(handle)))
    assert caught.value.code == error
