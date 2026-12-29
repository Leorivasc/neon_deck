"""Startup configuration. Library data lives in the database instead."""

import ipaddress
import os
import shutil
import sys
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path
from urllib.parse import urlsplit

# Addresses that count as the local network for the admin page.
LOCAL_NETWORKS = (
    "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "169.254.0.0/16", "fc00::/7", "fe80::/10",
)


class ConfigError(Exception):
    pass


@dataclass
class Config:
    data_dir: Path
    host: str = "127.0.0.1"
    port: int = 4040
    serve_deck: bool = True
    deck_dir: Path | None = None
    tls_cert: Path | None = None
    tls_key: Path | None = None
    public_url: str | None = None
    admin_networks: tuple[str, ...] = LOCAL_NETWORKS
    ffmpeg: str | None = None
    transcode_bit_rate: int = 256

    @property
    def db_path(self) -> Path:
        return self.data_dir / "library.db"

    def validate(self) -> None:
        if not 1 <= self.port <= 65535:
            raise ConfigError(f"Invalid port: {self.port}")
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ConfigError("tls_cert and tls_key must be set together")
        for path in (self.tls_cert, self.tls_key):
            if path and not path.is_file():
                raise ConfigError(f"File not found: {path}")
        if not self.tls_cert and not is_loopback(self.host):
            raise ConfigError(
                f"Refusing to listen on {self.host} without HTTPS. "
                "Use 127.0.0.1 behind an HTTPS proxy, or set tls_cert and tls_key."
            )
        if self.public_url:
            parts = urlsplit(self.public_url)
            if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/"):
                raise ConfigError("public_url must look like https://music.example.com")
        try:
            for network in self.admin_networks:
                ipaddress.ip_network(network)
        except ValueError as error:
            raise ConfigError(f"Invalid admin_networks: {error}") from error
        if self.ffmpeg and not shutil.which(self.ffmpeg):
            raise ConfigError(f"ffmpeg was not found: {self.ffmpeg}")
        if not 32 <= self.transcode_bit_rate <= 320:
            raise ConfigError("transcode_bit_rate must be between 32 and 320")
        if self.serve_deck and not (self.deck_dir and (self.deck_dir / "index.html").is_file()):
            raise ConfigError("The web player was not found. Set deck_dir, or serve_deck = false.")


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def default_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    folder, earlier = Path(base) / "neonsonic", Path(base) / "neondeck-server"
    # The server had another name before; its library stays where it is.
    return earlier if earlier.is_dir() and not folder.exists() else folder


def load_config(path: str | None = None) -> Config:
    values: dict = {}
    base = Path.cwd()
    if path:
        source = Path(path).resolve()
        base = source.parent
        try:
            values = tomllib.loads(source.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            raise ConfigError(f"Cannot read {source}: {error}") from error

    types = {
        "host": str, "port": int, "serve_deck": bool,
        "data_dir": str, "deck_dir": str, "tls_cert": str, "tls_key": str,
        "public_url": str, "admin_networks": list,
        "ffmpeg": str, "transcode_bit_rate": int,
    }
    unknown = set(values) - {f.name for f in fields(Config)}
    if unknown:
        raise ConfigError(f"Unknown settings: {', '.join(sorted(unknown))}")
    for key, value in values.items():
        if type(value) is not types[key]:
            raise ConfigError(f"{key} must be of type {types[key].__name__}")
        if key in ("data_dir", "deck_dir", "tls_cert", "tls_key"):
            values[key] = (base / Path(value).expanduser()).resolve()

    if "admin_networks" in values:
        values["admin_networks"] = tuple(str(item) for item in values["admin_networks"])
    if "public_url" in values:
        values["public_url"] = values["public_url"].rstrip("/")
    values.setdefault("data_dir", default_data_dir())
    # In a repository checkout the deck is two levels above this package.
    values.setdefault("deck_dir", Path(__file__).resolve().parents[2])
    return Config(**values)
