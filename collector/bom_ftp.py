#!/usr/bin/env python3
"""Fetch and parse BoM observation products from the anonymous FTP service.

FTP rather than the website is deliberate. BoM's site returns 403 to automated
requests and directs machine access to this channel; it is also the richer feed --
it carries `maximum_gust_dir`, which the alternatives we evaluated do not publish
at all, and it serves all 44 stations in 7 files instead of 44 requests.

This module only fetches and parses. It makes no decisions about validity, and it
never invents a value that BoM did not send.
"""
from __future__ import annotations

import socket
import tarfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from ftplib import FTP, all_errors
from io import BytesIO

FTP_HOST = "ftp.bom.gov.au"
FTP_DIR = "/anon/gen/fwo"
TIMEOUT = 45
MAX_RETRIES = 2
RETRY_BACKOFF = 3      # seconds, multiplied by attempt number

# The observation elements we read. Anything absent stays absent.
ELEMENTS = (
    "air_temperature", "maximum_air_temperature", "minimum_air_temperature",
    "rel-humidity", "msl_pres", "pres",
    "wind_dir", "wind_spd_kmh", "maximum_gust_kmh", "maximum_gust_dir",
    "rainfall", "rainfall_24hr",
)


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    print(f"[{ts}] {msg}", flush=True)


@dataclass
class Observation:
    """One station reading, exactly as BoM published it."""
    bom_id: str
    bom_name: str
    product: str
    time_local: str | None
    time_utc: str | None
    lat: float | None = None
    lon: float | None = None
    elements: dict[str, str] = field(default_factory=dict)
    # Accumulation window per aggregate element, straight off the XML attributes:
    # {element: {"start": local ISO, "end": local ISO, "instance": "running"|None}}.
    #
    # These are not decoration. BoM's daily aggregates do not share weatherAUS's
    # windows -- the overnight minimum ending at 09:00 on day D+1 is MinTemp for
    # D+1, not D -- so an assembler that ignored them would shift a whole feature
    # by a day and never notice.
    windows: dict[str, dict] = field(default_factory=dict)


def fetch_product(product: str) -> bytes:
    """Download one product file over FTP, retrying transient failures."""
    return _fetch_file(f"{product}.xml", product)


def _fetch_file(filename: str, label: str) -> bytes:
    last = None
    for attempt in range(MAX_RETRIES + 1):
        buf = BytesIO()
        try:
            with FTP(FTP_HOST, timeout=TIMEOUT) as ftp:
                ftp.login()                      # anonymous
                ftp.cwd(FTP_DIR)
                ftp.retrbinary(f"RETR {filename}", buf.write)
            data = buf.getvalue()
            if not data:
                raise ValueError(f"{label}: empty response")
            return data
        except (*all_errors, OSError, socket.timeout, ValueError) as exc:
            last = exc
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF * (attempt + 1))
    raise RuntimeError(f"{label}: FTP failed after {MAX_RETRIES + 1} attempts: {last}")


# ---------------------------------------------------------------------------
# The 72-hour history.
#
# The state product above carries one reading per station: whatever was current
# when the collector ran. The models need the readings taken AT 09:00 and 15:00
# local, so a run that GitHub starts late (most of them; scheduled Actions are
# routinely delayed by hours or skipped) found nothing at those times and every
# station was withheld.
#
# BoM also publishes, per state, a bundle of every station's last ~72 hours of
# half-hourly readings: IDx60910.tgz, holding IDx60910.<wmo>.xml in the same
# format as the state product. Any run within three days can read the 09:00 and
# 15:00 readings from it, whenever it happens to start.
#
# The history carries the instantaneous elements (temperature, humidity,
# pressure, wind). It does not carry the daily maximum, minimum or 24-hour
# rainfall; those still come from the state product, whose windows stay readable
# for hours, so its timing never mattered for them.
# ---------------------------------------------------------------------------
def history_bundle(product: str) -> str:
    """'IDD60920' -> 'IDD60910', the state's 72-hour history bundle."""
    if not product.endswith("60920"):
        raise ValueError(f"no history bundle known for {product}")
    return product[:-5] + "60910"


def fetch_history(product: str, wmo_ids) -> dict[str, bytes]:
    """Download a state's history bundle; return {wmo_id: station XML} for wmo_ids."""
    bundle = history_bundle(product)
    data = _fetch_file(f"{bundle}.tgz", bundle)
    wanted = {f"{bundle}.{w}.xml": w for w in wmo_ids}
    out = {}
    with tarfile.open(fileobj=BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            name = member.name.rsplit("/", 1)[-1]
            if name in wanted and member.isfile():
                fh = tar.extractfile(member)      # read in memory; nothing is written to disk
                if fh is not None:
                    out[wanted[name]] = fh.read()
    return out


def parse_product(xml_bytes: bytes, product: str, all_periods: bool = False) -> list[Observation]:
    """Extract Observations from a product file.

    A state product carries one period per station, the latest. A history file
    carries one station with many periods; all_periods=True returns each of them.
    """
    root = ET.fromstring(xml_bytes)
    out: list[Observation] = []
    for station in root.findall(".//station"):
        periods = station.findall(".//period")
        if not periods:
            continue
        for period in (periods if all_periods else periods[:1]):
            out.append(_observation(station, period, product))
    return out


def _observation(station, period, product: str) -> Observation:
    """One Observation from one station's period element."""
    elements, windows = {}, {}
    for e in period.findall(".//element"):
        etype = e.get("type")
        if etype not in ELEMENTS or not e.text:
            continue
        elements[etype] = (e.text or "").strip()
        start, end = e.get("start-time-local"), e.get("end-time-local")
        if start or end:
            windows[etype] = {"start": start, "end": end,
                              "instance": e.get("instance")}
    return Observation(
        bom_id=station.get("bom-id"),
        bom_name=station.get("stn-name"),
        product=product,
        time_local=period.get("time-local"),
        time_utc=period.get("time-utc"),
        lat=_maybe_float(station.get("lat")),
        lon=_maybe_float(station.get("lon")),
        elements=elements,
        windows=windows,
    )


def _maybe_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch_all(products) -> tuple[dict[str, list[Observation]], dict[str, str]]:
    """Fetch every product. Returns (observations by product, errors by product).

    Products are fetched sequentially: there are only seven of them, and a single
    polite connection at a time is the right thing to point at a public service.
    """
    got, errors = {}, {}
    for product in products:
        try:
            observations = parse_product(fetch_product(product), product)
            got[product] = observations
            log(f"{product}  ok    {len(observations)} stations")
        except Exception as exc:                  # noqa: BLE001 - recorded per product
            errors[product] = str(exc)[:200]
            log(f"{product}  FAIL  {errors[product]}")
    return got, errors
