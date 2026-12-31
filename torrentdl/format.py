"""Emberi olvasásra szánt formázók (a parancssor és a grafikus felület is ezt használja)."""

from __future__ import annotations

import contextlib
import re
import sys
import time


def kimenet_utf8() -> None:
    """A kimenet elbírja az ékezeteket átirányítás esetén is.

    Windowson a képernyőre írás UTF-8-cal megy, de ha a kimenet fájlba vagy
    csővezetékbe megy, a Python a rendszer régi kódlapját használja (cp1252),
    az pedig nem ismeri az "ő"-t és a "ű"-t – a program ilyenkor
    UnicodeEncodeError-ral elszállna. Ezért UTF-8-ra állítjuk; ami mégsem
    kiírható, az kérdőjel lesz a hibás leállás helyett.
    """
    for folyam in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):  # pragma: no cover - régi/pótolt folyam
            folyam.reconfigure(encoding="utf-8", errors="replace")


DURATION_RE = re.compile(r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[smhd]?)", re.IGNORECASE)
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "": 60}

STATE_LABELS = {
    "downloading": "letöltés",
    "seeding": "megosztás",
    "paused": "szüneteltetve",
    "verifying": "ellenőrzés",
    "error": "hiba",
}


def parse_duration(text: str) -> float:
    """Időtartam szövegből másodperc.

    Egység nélkül percet jelent ('30' = 30 perc); '45s', '2h', '1h30m' és
    '1h 30m' is használható. A nulla hossz hiba: a szünet abból határozatlan
    idejű lenne, nem pedig azonnal lejáró.
    """
    total = 0.0
    pos = 0
    found = False
    trimmed = text.strip()
    for match in DURATION_RE.finditer(trimmed):
        # A részek között szóköz is állhat ("1h 30m").
        if trimmed[pos : match.start()].strip():
            break
        pos = match.end()
        total += float(match.group("value")) * UNIT_SECONDS[match.group("unit").lower()]
        found = True
    if not found or pos != len(trimmed):
        raise ValueError(f"értelmezhetetlen időtartam: {text}")
    if total <= 0:
        raise ValueError(f"az időtartam legyen nullánál több: {text}")
    return total


def human_bytes(num: float | None) -> str:
    num = float(num or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(num) < 1024 or unit == "TiB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.2f} {unit}"
        num /= 1024
    return f"{num:.2f} TiB"


def human_rate(num: float | None) -> str:
    return human_bytes(num) + "/s"


def human_time(seconds) -> str:
    if seconds is None or seconds < 0 or seconds == float("inf"):
        return "?"
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}n {hours}ó {minutes}p"
    if hours:
        return f"{hours}ó {minutes}p"
    if minutes:
        return f"{minutes}p {secs}mp"
    return f"{secs}mp"


def progress_bar(fraction: float, width: int = 30) -> str:
    fraction = max(0.0, min(1.0, float(fraction or 0)))
    filled = round(fraction * width)
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def eta_seconds(job: dict):
    """Becsült hátralévő idő másodpercben, vagy None."""
    total = float(job.get("total_bytes") or 0)
    done = float(job.get("downloaded") or 0)
    rate = float(job.get("download_rate") or 0)
    if rate > 0 and total > done:
        return (total - done) / rate
    return None


def state_label(job: dict) -> str:
    """Az állapot rövid, magyar leírása (a szünet hátralévő idejével együtt)."""
    state = job.get("state", "?")
    label = STATE_LABELS.get(state, state)
    if state == "seeding":
        return label + " (a letöltés kész és ellenőrizve van)"
    if state == "verifying" and job.get("recheck_reason"):
        return f"{label} ({job['recheck_reason']})"
    if state == "paused" and job.get("paused_until"):
        label += f" (folytatás {human_time(max(0, job['paused_until'] - time.time()))} múlva)"
    if state == "paused" and job.get("recheck_pending"):
        label += " – a folytatáskor ellenőrzéssel indul"
    # A motor részletesebb állapota csak akkor érdekes, ha többet mond
    # (pl. "metaadat letöltése" vagy "ellenőrzés"), mint a saját feliratunk.
    reszlet = job.get("lt_state")
    if state == "downloading" and reszlet and reszlet != label:
        label += f" – {reszlet}"
    return label


def feltoltes_leiras(job: dict) -> str:
    """A feltöltött mennyiség és az aránya a torrent méretéhez."""
    feltoltve = float(job.get("uploaded") or 0)
    meret = float(job.get("total_bytes") or 0)
    szoveg = human_bytes(feltoltve)
    if meret > 0:
        szoveg += f" (arány: {feltoltve / meret:.2f})"
    return szoveg


def port_leiras(status: dict) -> tuple[bool, str]:
    """A "Port nyitva?" jelző: (nyitva-e, rövid magyarázat).

    Nyitottnak csak azt mondjuk, amit kívülről TCP-kapcsolat igazolt. A router
    visszaigazolása (UPnP/NAT-PMP) és az UDP-n jött kapcsolat ehhez kevés (az
    okát lásd: engine.PortAllapot), de megmutatjuk.
    """
    if not status.get("daemon"):
        return False, "a háttérdémon nem fut"
    port = status.get("port")
    if not port:
        return False, "nincs adat"
    if not port.get("figyel"):
        if port.get("figyeles_hiba"):
            return False, (
                f"a {port.get('port')} port nem nyitható meg ({port['figyeles_hiba']}); "
                "állíts be másikat"
            )
        return False, "indul…"
    # Foglalt portnál a libtorrent a következő szabadot nyitja meg. Aki kézzel
    # nyitott portot a routeren, annak ezt tudnia kell: az övé hiába van nyitva.
    beallitott = port.get("beallitott")
    masik = (
        f"a beállított {beallitott} port foglalt, helyette a {port.get('port')} figyel; "
        if beallitott and port.get("port") != beallitott
        else ""
    )
    if port.get("nyitva"):
        return True, f"{masik}nyitva (kívülről TCP-kapcsolat érkezett)"
    return False, masik + _miert_nem_biztos(port)


def _miert_nem_biztos(port: dict) -> str:
    if port.get("atiranyitas"):
        return f"a router megnyitotta ({', '.join(port['atiranyitas'])}), kívülről még nem igazolt"
    if port.get("bejovo_udp"):
        return "nincs megerősítve (csak UDP-kapcsolat jött, az zárt porton is bejut)"
    router = "a router nem nyitotta meg" if port.get("atiranyitas_hiba") else "a router nem jelzett"
    return f"nincs megerősítve ({router}, kívülről TCP-kapcsolat még nem jött)"
