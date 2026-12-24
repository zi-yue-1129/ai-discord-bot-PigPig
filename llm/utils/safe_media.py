"""Downloading and opening files that members choose, without trusting them.

Addresses come from chat, so a download only goes to public hosts, stops at a size and a time
limit and never blocks the event loop. A small file can hold an enormous picture, so the size of
a picture is checked before its pixels are read.
"""
from __future__ import annotations

import asyncio
import io
import ipaddress
import socket
import weakref
from typing import Any

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver
from PIL import Image
from yarl import URL

_MAX_REDIRECTS = 3
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_CHUNK_BYTES = 65536
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

# Largest picture that is decoded. JPEG files may be larger (phone photos), as they can be
# decoded at a reduced size.
_MAX_PIXELS = 40_000_000
_MAX_JPEG_PIXELS = 64_000_000
# Icons and vector formats are left out: the size they announce need not be the one they decode to.
_PICTURE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "BMP", "TIFF", "AVIF")

# How many files of one group are downloaded and decoded at the same time, over all servers.
_SLOTS_PER_GROUP = 2
_slots: "weakref.WeakKeyDictionary[Any, dict[str, asyncio.Semaphore]]" = weakref.WeakKeyDictionary()


class UnsafeUrlError(ValueError):
    """The address is not a plain web address on a public host."""


class FileTooLargeError(ValueError):
    """The file, or the picture in it, is larger than what is read."""


def media_slots(group: str) -> asyncio.Semaphore:
    """The semaphore that limits how many files of *group* are handled at once."""
    groups = _slots.setdefault(asyncio.get_running_loop(), {})
    if group not in groups:
        groups[group] = asyncio.Semaphore(_SLOTS_PER_GROUP)
    return groups[group]


def _is_public_address(address: str) -> bool:
    """Whether *address* is reachable on the public internet, also when it wraps an IPv4 address."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if inner is None and ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return _is_public_address(str(inner))
    return ip.is_global and not ip.is_multicast


class _PublicResolver(AbstractResolver):
    """Looks up host names and refuses those with a non-public address.

    The check sits in the lookup that the connection itself uses, so a name cannot answer with a
    public address for the check and an internal one for the connection.
    """

    def __init__(self) -> None:
        self._resolver = ThreadedResolver()

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list:
        found = await self._resolver.resolve(host, port, family)
        if not found or not all(_is_public_address(entry["host"]) for entry in found):
            raise UnsafeUrlError("The host has no public address")
        return found

    async def close(self) -> None:
        await self._resolver.close()


def _checked_url(url: URL) -> URL:
    """Returns *url* when it is a web address on a standard port and not a non-public IP."""
    if url.scheme not in ("http", "https") or not url.host or url.port not in (80, 443):
        raise UnsafeUrlError("Not a public web address")
    try:
        ipaddress.ip_address(url.host.split("%", 1)[0])
    except ValueError:
        # System networking libraries also recognize abbreviated, hexadecimal,
        # and integer IPv4 literals. Reject these ambiguous spellings before DNS.
        try:
            socket.inet_aton(url.host.rstrip("."))
        except OSError:
            return url  # A name; its addresses are checked by the resolver.
        raise UnsafeUrlError("Noncanonical IPv4 address")
    if not _is_public_address(url.host):
        raise UnsafeUrlError("Not a public web address")
    return url


async def fetch_public(url: str, *, max_bytes: int, timeout: float) -> bytes:
    """Downloads *url* from a public host; redirects are followed only to other public hosts.

    Args:
        url: The http(s) address.
        max_bytes: Largest file that is read.
        timeout: Seconds for the whole download, redirects included.

    Raises:
        UnsafeUrlError: The address, or one it redirects to, is not on a public host.
        FileTooLargeError: The file is larger than *max_bytes*.
        aiohttp.ClientError: The server refused the request or the connection failed.
        asyncio.TimeoutError: The download took too long.
    """
    try:
        target = URL(url)
        _checked_url(target)
    except ValueError as e:
        raise UnsafeUrlError("Not a public web address") from e

    async with asyncio.timeout(timeout):
        # Compressed answers are not unpacked, so the size limit counts what is kept in memory.
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=_PublicResolver()),
            auto_decompress=False,
            headers={"Accept-Encoding": "identity"},
        ) as session:
            for _ in range(_MAX_REDIRECTS + 1):
                async with session.get(_checked_url(target), allow_redirects=False) as response:
                    location = response.headers.get("Location")
                    if response.status in _REDIRECT_STATUSES and location:
                        try:
                            target = target.join(URL(location))
                        except ValueError as e:
                            raise UnsafeUrlError("Not a public web address") from e
                        continue
                    response.raise_for_status()
                    if (response.content_length or 0) > max_bytes:
                        raise FileTooLargeError(f"The file is larger than {max_bytes} bytes")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(_CHUNK_BYTES):
                        data += chunk
                        if len(data) > max_bytes:
                            raise FileTooLargeError(f"The file is larger than {max_bytes} bytes")
                    return bytes(data)
    raise UnsafeUrlError("Too many redirects")


def open_picture(data: bytes, max_dimension: int) -> Image.Image:
    """Opens a picture whose size is safe to decode; meant for a worker thread.

    Args:
        data: The picture file.
        max_dimension: Longest side the caller needs; large JPEG files are decoded near that size.

    Raises:
        FileTooLargeError: The picture has too many pixels.
        PIL.UnidentifiedImageError: Not a supported picture.
    """
    img = Image.open(io.BytesIO(data), formats=_PICTURE_FORMATS)
    width, height = img.size
    is_jpeg = img.format in ("JPEG", "MPO")
    if width * height > (_MAX_JPEG_PIXELS if is_jpeg else _MAX_PIXELS):
        raise FileTooLargeError(f"The picture is too large ({width}x{height} pixels)")
    if is_jpeg:
        img.draft(None, (max_dimension, max_dimension))
    return img


def flatten_picture(img: Image.Image) -> Image.Image:
    """*img* in RGB, on white where it is transparent, so that it can be saved as JPEG."""
    if img.mode == "RGB":
        return img
    if "A" not in img.getbands() and "transparency" not in img.info:
        return img.convert("RGB")
    img = img.convert("RGBA")
    canvas = Image.new("RGB", img.size, (255, 255, 255))
    canvas.paste(img, mask=img.getchannel("A"))
    return canvas
