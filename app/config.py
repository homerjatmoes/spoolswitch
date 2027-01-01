"""Settings (env vars) and printers (config.yaml)."""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

import yaml


def norm(text: str | None) -> str:
    """Case/space/hyphen/underscore-insensitive key used for location matching."""
    return re.sub(r"[\s\-_]+", "", text or "").lower()


EXTERNAL = "External"        # the slot after the box's own: the spool holder outside it


@dataclass
class Printer:
    name: str
    host: str
    type: str  # "qidi" | "creality"
    alias: str = ""
    label: str = ""  # name printed on slot labels, e.g. "i7 Den"; defaults to alias
    tdfp_slot: str = ""  # 3DFP location of this printer's slots, e.g. "Q2 AMS Slot {n}"; learned if blank
    port: int = 7125
    slots: int = 4                          # of the QIDI Box or CFS, without the external holder
    external: bool = True                   # has a spool holder outside the box
    aliases: list[str] = field(default_factory=list)
    # Fallback slot -> spool id for slots no spool claims by Location.
    fallback: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.alias = self.alias or self.name
        self.label = self.label or self.alias
        if self.type not in ("qidi", "creality"):
            raise ValueError(f"printer {self.name}: type must be 'qidi' or 'creality'")
        if not 1 <= self.slots <= 8:
            raise ValueError(f"printer {self.name}: slots must be 1-8")

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def labels(self) -> list[str]:
        """Human slot labels: 1-4 for QIDI Box, A-D for Creality CFS, then External."""
        box = list("ABCDEFGH") if self.type == "creality" else [str(i + 1) for i in range(8)]
        return box[: self.slots] + ([EXTERNAL] if self.external else [])

    def is_external(self, idx: int | None) -> bool:
        return idx == self.slots and self.external

    def label_text(self, idx: int) -> str:
        """The slot as printed on its label."""
        return "EXT" if self.is_external(idx) else self.labels()[idx]

    def names(self) -> set[str]:
        return {self.name, self.alias, *self.aliases}

    def location(self, idx: int, fmt: str) -> str:
        return fmt.format(printer=self.alias, slot=self.labels()[idx])

    def slot_key(self, idx: int) -> str:
        """URL-safe key used in slot QR codes, e.g. 'Den-C'."""
        return f"{self.alias}-{self.labels()[idx]}".replace(" ", "")


@dataclass
class Settings:
    spoolman_url: str = ""
    park_location: str = "Shelf"
    location_format: str = "{printer} {slot}"
    web_port: int = 8099
    public_url: str = ""
    poll_seconds: float = 30.0
    data_dir: Path = Path("/data")
    config_file: Path = Path("/data/config.yaml")
    link_field: str = "tdfp_code"
    watcher_enabled: bool = True
    tdfp_api_key: str = ""
    tdfp_poll_minutes: int = 120
    tdfp_create_in_spoolman: bool = True
    color_tolerance: float = 8.0
    default_spool_price: float | None = 20.0   # for spools without a price; None = leave them
    log_level: str = "info"
    printers: list[Printer] = field(default_factory=list)


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _price(v: str) -> float | None:
    v = v.strip().lstrip("$")
    return float(v) if v else None


EXAMPLE = Path(__file__).parent / "config.yaml.example"


def load_printers(path: Path) -> list[Printer]:
    if not path.exists():
        if not EXAMPLE.exists():
            raise FileNotFoundError(f"{path} not found - copy config.yaml.example there and edit it")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(EXAMPLE.read_text())
        logging.getLogger("spoolswitch").warning(
            "%s was missing: wrote a starter copy with your four printers. "
            "Check the printer IPs (which i7 is Den/Office) and restart.", path)
    raw = yaml.safe_load(path.read_text()) or {}
    out: list[Printer] = []
    for p in raw.get("printers", []):
        fb = {str(k): int(v) for k, v in (p.get("slots_fallback") or {}).items()}
        out.append(
            Printer(
                name=p["name"],
                alias=p.get("alias", ""),
                label=p.get("label", ""),
                tdfp_slot=p.get("tdfp_slot", "") or "",
                host=p["host"],
                port=int(p.get("port", 7125)),
                type=p["type"],
                slots=int(p.get("slots", 4)),
                external=bool(p.get("external", True)),
                aliases=list(p.get("aliases") or []),
                fallback=fb,
            )
        )
    if not out:
        raise ValueError(f"{path}: no printers defined")
    return out


def load_settings(env: Mapping[str, str] | None = None, load_config: bool = True) -> Settings:
    e = os.environ if env is None else env
    s = Settings(
        spoolman_url=e.get("SPOOLMAN_URL", Settings.spoolman_url).rstrip("/"),
        park_location=e.get("PARK_LOCATION", "Shelf") or "Shelf",
        location_format=e.get("LOCATION_FORMAT", "{printer} {slot}"),
        web_port=int(e.get("WEB_PORT", "8099")),
        public_url=e.get("PUBLIC_URL", "").rstrip("/"),
        poll_seconds=float(e.get("POLL_SECONDS", "30")),
        data_dir=Path(e.get("DATA_DIR", "/data")),
        config_file=Path(e.get("CONFIG_FILE", e.get("DATA_DIR", "/data") + "/config.yaml")),
        link_field=e.get("TDFP_LINK_FIELD", "tdfp_code"),
        watcher_enabled=_bool(e.get("WATCHER_ENABLED"), True),
        log_level=e.get("LOG_LEVEL", "info").lower(),
        tdfp_api_key=e.get("TDFP_API_KEY", "").strip(),
        tdfp_poll_minutes=int(e.get("TDFP_POLL_MINUTES", "120") or 120),
        default_spool_price=_price(e.get("DEFAULT_SPOOL_PRICE", "20")),
        tdfp_create_in_spoolman=_bool(e.get("TDFP_CREATE_IN_SPOOLMAN"), True),
        color_tolerance=float(e.get("COLOR_MATCH_TOLERANCE", "8") or 8),
    )
    if "{printer}" not in s.location_format or "{slot}" not in s.location_format:
        raise ValueError("LOCATION_FORMAT must contain {printer} and {slot}")
    if not s.spoolman_url:
        raise ValueError("SPOOLMAN_URL is not set - add it to .env, e.g. SPOOLMAN_URL=http://192.168.1.10:7912")
    if load_config:
        s.printers = load_printers(s.config_file)
    return s
