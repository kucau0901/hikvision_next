"""Send live G.711 audio to the speaker of a Hikvision device.

The device takes audio over plain HTTP in an unusual way: an authenticated PUT with
an empty body, and then, once it has answered, raw audio written to the same
connection for as long as the sound lasts. HTTP clients cannot do that, so this
talks to the socket itself. It uses only the standard library.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterable
from contextlib import suppress
import hashlib
import os
import re
import ssl as ssl_module
from urllib.parse import urlparse

SAMPLE_RATE = 8000  # G.711 is one byte per sample
CHUNK_SIZE = 320  # 40 ms
LEAD_TIME = 0.3  # seconds of audio sent ahead, so a slow moment is not heard
TAIL_TIME = 0.5  # seconds of silence, so the last word is not cut off
TIMEOUT = 10

SILENCE = {"G.711ulaw": b"\xff", "G.711alaw": b"\xd5"}


class AudioStreamError(Exception):
    """The device did not accept the audio."""


class AudioStreamAuthError(AudioStreamError):
    """The device refused the username or password."""


def authorization_header(challenge: str, method: str, uri: str, username: str, password: str) -> str:
    """Answer a WWW-Authenticate challenge, Digest (MD5) or Basic."""
    scheme, _, rest = challenge.partition(" ")
    if scheme.lower() == "basic":
        return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
    if scheme.lower() != "digest":
        raise AudioStreamError(f"Unsupported authentication: {scheme}")

    fields = {
        key.lower(): quoted or bare for key, quoted, bare in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', rest)
    }
    if fields.get("algorithm", "MD5").upper() != "MD5":
        raise AudioStreamError(f"Unsupported digest algorithm: {fields['algorithm']}")

    def md5(text: str) -> str:
        return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()

    realm, nonce = fields.get("realm", ""), fields.get("nonce", "")
    ha1 = md5(f"{username}:{realm}:{password}")
    ha2 = md5(f"{method}:{uri}")
    parts = {"username": username, "realm": realm, "nonce": nonce, "uri": uri}
    extra = ""
    if "auth" in [qop.strip() for qop in fields.get("qop", "").split(",")]:
        cnonce = os.urandom(8).hex()
        parts["response"] = md5(f"{ha1}:{nonce}:00000001:{cnonce}:auth:{ha2}")
        parts["cnonce"] = cnonce
        extra = ", qop=auth, nc=00000001"
    else:
        parts["response"] = md5(f"{ha1}:{nonce}:{ha2}")
    if "opaque" in fields:
        parts["opaque"] = fields["opaque"]
    quoted_parts = ", ".join('{}="{}"'.format(key, value.replace('"', '\\"')) for key, value in parts.items())
    return f"Digest {quoted_parts}{extra}"


class AudioStream:
    """One connection that carries audio to the device."""

    def __init__(
        self,
        base_url: str,
        channel_id: str,
        username: str,
        password: str,
        ssl: ssl_module.SSLContext | None = None,
    ) -> None:
        """Initialize."""
        url = urlparse(base_url)
        self._host = url.hostname
        self._ssl = ssl if url.scheme == "https" else None
        self._port = url.port or (443 if url.scheme == "https" else 80)
        self._host_header = url.netloc.rpartition("@")[2]
        self._uri = f"{url.path.rstrip('/')}/ISAPI/System/TwoWayAudio/channels/{channel_id}/audioData"
        self._username = username
        self._password = password
        self._writer: asyncio.StreamWriter | None = None

    async def connect(self) -> None:
        """Open the connection, up to the point where audio can be written."""
        try:
            async with asyncio.timeout(TIMEOUT):
                status, headers = await self._request(None)
                if status == 401:
                    await self.close()
                    authorization = authorization_header(
                        headers.get("www-authenticate", ""), "PUT", self._uri, self._username, self._password
                    )
                    # Once only: repeated wrong passwords lock the device.
                    status, headers = await self._request(authorization)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError) as ex:
            await self.close()
            raise AudioStreamError(f"Cannot connect to the speaker: {ex or type(ex).__name__}") from ex
        except BaseException:
            await self.close()
            raise

        if status != 200:
            await self.close()
            if status == 401:
                raise AudioStreamAuthError("The device refused the username or password")
            raise AudioStreamError(f"The device refused the audio: HTTP {status}")

    async def _request(self, authorization: str | None) -> tuple[int, dict[str, str]]:
        reader, self._writer = await asyncio.open_connection(self._host, self._port, ssl=self._ssl)
        lines = [
            f"PUT {self._uri} HTTP/1.1",
            f"Host: {self._host_header}",
            "Content-Type: application/octet-stream",
            "Content-Length: 0",
        ]
        if authorization:
            lines.append(f"Authorization: {authorization}")
        self._writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await self._writer.drain()

        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        status = int(head[0].split(" ")[1]) if " " in head[0] else 0
        headers: dict[str, str] = {}
        for line in head[1:]:
            name, _, value = line.partition(":")
            name = name.strip().lower()
            # A device may offer several schemes: take Digest over Basic.
            if name == "www-authenticate" and headers.get(name, "").lower().startswith("digest"):
                continue
            headers[name] = value.strip()
        return status, headers

    async def play(self, audio: AsyncIterable[bytes], codec: str) -> int:
        """Send audio at the speed it is heard. Returns how many bytes were sent."""
        assert self._writer
        loop = asyncio.get_running_loop()
        start = None
        sent = 0

        async def send(data: bytes) -> None:
            nonlocal start, sent
            if start is None:
                start = loop.time()
            for offset in range(0, len(data), CHUNK_SIZE):
                chunk = data[offset : offset + CHUNK_SIZE]
                ahead = start + sent / SAMPLE_RATE - loop.time()
                if ahead > LEAD_TIME:
                    await asyncio.sleep(ahead - LEAD_TIME)
                elif ahead < 0:
                    start -= ahead  # the source stalled: go on from now, not in a burst
                self._writer.write(chunk)
                await self._writer.drain()
                sent += len(chunk)

        try:
            async for data in audio:
                await send(data)
            if sent:
                await send(SILENCE[codec] * int(SAMPLE_RATE * TAIL_TIME))
                await asyncio.sleep(max(0, start + sent / SAMPLE_RATE - loop.time()))
        except OSError as ex:
            raise AudioStreamError(f"The device closed the connection: {ex or type(ex).__name__}") from ex
        return sent

    async def close(self) -> None:
        """Close the connection."""
        writer, self._writer = self._writer, None
        if writer:
            writer.close()
            with suppress(OSError, TimeoutError):
                async with asyncio.timeout(2):
                    await writer.wait_closed()
