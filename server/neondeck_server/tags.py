"""Audio tag and embedded artwork reading, normalized across formats."""

import base64
import re
from dataclasses import dataclass
from pathlib import Path

import mutagen
from mutagen.asf import ASFTags
from mutagen.flac import Picture
from mutagen.id3 import ID3
from mutagen.mp4 import MP4Tags

MIME_TYPES = {
    "mp3": "audio/mpeg", "ogg": "audio/ogg", "oga": "audio/ogg", "opus": "audio/ogg",
    "aac": "audio/aac", "m4a": "audio/mp4", "m4b": "audio/mp4", "flac": "audio/flac",
    "wav": "audio/wav", "wma": "audio/x-ms-wma", "aif": "audio/x-aiff",
    "aiff": "audio/x-aiff", "ape": "audio/x-monkeys-audio", "mpc": "audio/x-musepack",
    "shn": "audio/x-shn", "mka": "audio/x-matroska", "wv": "audio/x-wavpack",
    "tta": "audio/x-tta", "dsf": "audio/x-dsf",
}

ID3_KEYS = {
    "title": ("TIT2",), "artist": ("TPE1",), "album_artist": ("TPE2",), "album": ("TALB",),
    "track": ("TRCK",), "disc": ("TPOS",), "genre": ("TCON",), "year": ("TDRC", "TYER", "TDRL"),
}
MP4_KEYS = {
    "title": ("\xa9nam",), "artist": ("\xa9ART",), "album_artist": ("aART",),
    "album": ("\xa9alb",), "track": ("trkn",), "disc": ("disk",), "genre": ("\xa9gen",),
    "year": ("\xa9day",),
}
ASF_KEYS = {
    "title": ("Title",), "artist": ("Author",), "album_artist": ("WM/AlbumArtist",),
    "album": ("WM/AlbumTitle",), "track": ("WM/TrackNumber",), "disc": ("WM/PartOfSet",),
    "genre": ("WM/Genre",), "year": ("WM/Year",),
}
# Vorbis comments (FLAC, Ogg, Opus) and APEv2, compared in lower case.
TEXT_KEYS = {
    "title": ("title",), "artist": ("artist",),
    "album_artist": ("albumartist", "album artist", "album_artist"), "album": ("album",),
    "track": ("tracknumber", "track"), "disc": ("discnumber", "disc"), "genre": ("genre",),
    "year": ("date", "year", "originaldate"),
}


@dataclass
class Tags:
    title: str | None = None
    artist: str | None = None
    album_artist: str | None = None
    album: str | None = None
    track: int | None = None
    disc: int | None = None
    genre: str | None = None
    year: int | None = None
    duration: int | None = None
    bit_rate: int | None = None
    has_art: bool = False
    error: str | None = None


def read_tags(path: Path) -> Tags:
    """Reads one file. Damaged or unknown files return a Tags with an error."""
    try:
        audio = mutagen.File(path)
        if audio is None:
            return Tags(error="Unrecognized audio format")
        return _normalize(audio)
    except Exception as error:  # Any parser failure must not stop a scan.
        return Tags(error=f"{type(error).__name__}: {error}")


def read_artwork(path: Path) -> bytes | None:
    """Returns the embedded image, preferring the front cover."""
    try:
        audio = mutagen.File(path)
        return _artwork(audio) if audio is not None else None
    except Exception:
        return None


def _normalize(audio) -> Tags:
    values = _values(audio.tags)
    result = Tags(has_art=_artwork(audio) is not None)
    for name in ("title", "album", "genre"):
        setattr(result, name, next(iter(values.get(name, [])), None))
    for name in ("artist", "album_artist"):
        setattr(result, name, ", ".join(values.get(name, [])) or None)
    result.track = _number(values.get("track"))
    result.disc = _number(values.get("disc"))
    result.year = _year(values.get("year"))

    length = getattr(audio.info, "length", None)
    if length and 0 < length < 10**7:
        result.duration = round(length)
    bit_rate = getattr(audio.info, "bitrate", None)
    if bit_rate and bit_rate > 0:
        result.bit_rate = round(bit_rate / 1000)
    return result


def _values(tags) -> dict[str, list[str]]:
    if not tags:
        return {}
    result = {}
    if isinstance(tags, ID3):
        for name, keys in ID3_KEYS.items():
            frame = next((tags[key] for key in keys if key in tags), None)
            if frame is not None:
                # TCON.genres resolves numeric genre references such as "(17)".
                result[name] = frame.genres if name == "genre" else frame.text
    elif isinstance(tags, (MP4Tags, ASFTags)):
        keys_by_name = MP4_KEYS if isinstance(tags, MP4Tags) else ASF_KEYS
        for name, keys in keys_by_name.items():
            result[name] = next((tags[key] for key in keys if key in tags), [])
    else:
        lowered = {key.lower(): key for key in tags.keys()}
        for name, keys in TEXT_KEYS.items():
            key = next((lowered[key] for key in keys if key in lowered), None)
            if key is not None:
                value = tags[key]
                result[name] = [value] if isinstance(value, str) else list(value)
    return {name: cleaned for name, items in result.items() if (cleaned := _clean(items))}


def _clean(items) -> list[str]:
    cleaned = []
    for item in items:
        if isinstance(item, tuple):  # MP4 stores (number, total).
            item = item[0]
        text = str(item).encode("utf-8", "replace").decode("utf-8")
        text = text.replace("\0", " ").strip()
        if text:
            cleaned.append(text)
    return cleaned


def _number(values) -> int | None:
    match = re.match(r"\d{1,6}", values[0]) if values else None
    return int(match.group()) or None if match else None


def _year(values) -> int | None:
    match = re.search(r"(?<!\d)(1\d{3}|2\d{3})(?!\d{1,3}(?:\D|$))", values[0]) if values else None
    return int(match.group(1)) if match else None


def _artwork(audio) -> bytes | None:
    tags = audio.tags
    pictures = list(getattr(audio, "pictures", None) or [])
    if isinstance(tags, ID3):
        pictures += tags.getall("APIC")
    elif isinstance(tags, MP4Tags):
        covers = tags.get("covr")
        return bytes(covers[0]) if covers else None
    elif isinstance(tags, ASFTags):
        for item in tags.get("WM/Picture", []):
            if data := _asf_picture(item.value):
                return data
    elif tags:
        for key in tags.keys():
            lowered = key.lower()
            if lowered == "metadata_block_picture":
                values = tags[key]
                for value in [values] if isinstance(values, str) else values:
                    try:
                        pictures.append(Picture(base64.b64decode(value)))
                    except Exception:
                        continue
            elif lowered == "cover art (front)":  # APEv2: file name, NUL, image.
                return bytes(tags[key].value).partition(b"\0")[2] or None
    pictures = [picture for picture in pictures if picture.data]
    if not pictures:
        return None
    return next((p for p in pictures if p.type == 3), pictures[0]).data


def _asf_picture(value: bytes) -> bytes | None:
    # Type (1 byte), size (4 bytes), then MIME type and description as
    # NUL-terminated UTF-16 strings, then the image.
    size = int.from_bytes(value[1:5], "little")
    return value[-size:] if 0 < size <= len(value) - 9 else None
