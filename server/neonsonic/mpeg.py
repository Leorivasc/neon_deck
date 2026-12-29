"""Finds where the audio of an MP3 file really starts."""

from pathlib import Path

SEARCH_BYTES = 128 * 1024
RATES = {  # kbps by header index, for MPEG 1 and for MPEG 2 and 2.5.
    True: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    False: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
SAMPLE_RATES = (44100, 48000, 32000)


def audio_start(path: Path) -> int | None:
    """Bytes before the first MP3 frame, or None when there is no clear MP3 audio.

    Some files begin with zeros, remains of other data, or a WAV header. Players skip them, but
    Firefox recognizes the format by the first bytes and rejects the whole file.
    """
    with open(path, "rb") as file:
        data = file.read(4096)
        if data.startswith(b"ID3") or _frames_at(data, 0):
            return 0
        data += file.read(SEARCH_BYTES - len(data))
    position = data.find(b"\xff")
    while position >= 0:
        if _frames_at(data, position):
            return position
        position = data.find(b"\xff", position + 1)
    return None


def _frames_at(data: bytes, position: int) -> bool:
    """Three frames in a row, because one header can appear by chance."""
    for _ in range(3):
        size = _frame_size(data[position:position + 4])
        if not size:
            return False
        position += size
    return True


def _frame_size(header: bytes) -> int:
    """Size of a Layer III frame, or 0 when these bytes are not its header."""
    if len(header) < 4 or header[0] != 0xFF or header[1] & 0xE6 != 0xE2:
        return 0
    version, rate, sample = header[1] >> 3 & 3, header[2] >> 4, header[2] >> 2 & 3
    if version == 1 or rate in (0, 15) or sample == 3:
        return 0
    first = version == 3
    frequency = SAMPLE_RATES[sample] >> {3: 0, 2: 1, 0: 2}[version]
    return (144 if first else 72) * RATES[first][rate] * 1000 // frequency + (header[2] >> 1 & 1)
