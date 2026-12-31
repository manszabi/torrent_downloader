"""Útvonalak és beállítások kezelése."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_CONFIG = {
    # Hálózat
    "listen_port": 6881,
    "enable_dht": True,
    "enable_pex": True,
    "enable_lsd": True,
    "enable_utp": True,
    "enable_upnp": True,
    "enable_natpmp": True,
    # Titkosítás: "disabled" | "enabled" (ha a peer is tudja) | "forced" (csak titkosítva)
    "encryption": "enabled",
    # Korlátok (kB/s, 0 = korlátlan)
    "max_download_rate": 0,
    "max_upload_rate": 0,
    "max_connections": 200,
    # Működés
    "seed_after_complete": False,  # kész letöltés után nem seedelünk, alapállapotba állunk
    "resume_save_interval": 30,    # másodperc: ilyen gyakran mentjük a folytatási adatot
    # Nem tiszta leállás (áramszünet, összeomlás) után teljes fájlellenőrzés.
    # Nagyon nagy torrentnél ez percekig tarthat; kikapcsolva a program a
    # mentett folytatási adatban bízik.
    "verify_after_crash": True,
    "idle_timeout": 600,           # ennyi tétlen másodperc után kilép a démon (0 = soha)
}

CONFIG_KEY_TYPES = {k: type(v) for k, v in DEFAULT_CONFIG.items()}

ENCRYPTION_VALUES = ("disabled", "enabled", "forced")

# A libtorrent a sebességkorlátot bájtban, 32 bites egész számként kezeli. Ennél
# nagyobb érték csendben körbefordulna: a 4194305 kB/s-ból 1 kB/s lenne.
MAX_KORLAT_KB = (2**31 - 1) // 1024

# A számértékek megengedett tartománya (alsó, felső; None = nincs felső határ).
CONFIG_RANGES: dict[str, tuple[int, int | None]] = {
    "listen_port": (1, 65535),
    "max_download_rate": (0, MAX_KORLAT_KB),
    "max_upload_rate": (0, MAX_KORLAT_KB),
    "max_connections": (2, 65535),
    "resume_save_interval": (5, None),
    "idle_timeout": (0, None),
}


def home() -> Path:
    """A program adatkönyvtára (felülírható a TORRENTDL_HOME környezeti változóval).

    Windowson az AppData, máshol az XDG szerinti adatkönyvtár alá kerül.
    """
    env = os.environ.get("TORRENTDL_HOME")
    if env:
        base = Path(env).expanduser()
    else:
        appdata = os.environ.get("APPDATA")
        xdg = os.environ.get("XDG_DATA_HOME")
        if sys.platform == "win32" and appdata:
            base = Path(appdata) / "torrentdl"
        elif xdg:
            base = Path(xdg).expanduser() / "torrentdl"
        else:
            base = Path.home() / ".local" / "share" / "torrentdl"
    base.mkdir(parents=True, exist_ok=True)
    return base


def letoltes_mappa(windows: bool | None = None, kereso=None) -> Path:
    """Az alapértelmezett célmappa: Windowson a Letöltések, máshol a home.

    A Letöltések mappát a felhasználó át is helyezhette (akár másik meghajtóra),
    ezért a Windowstól kérdezzük meg a tényleges helyét (`SHGetKnownFolderPath`,
    FOLDERID_Downloads). Ha ez nem megy, a `~/Downloads` a tartalék, végül a
    home könyvtár.
    """
    if windows is None:
        windows = sys.platform == "win32"
    if not windows:
        return Path.home()
    ut = (kereso or _windows_letoltesek)()
    if ut:
        jelolt = Path(ut)
        if jelolt.is_dir():
            return jelolt
    alap = Path.home() / "Downloads"
    return alap if alap.is_dir() else Path.home()


def _windows_letoltesek() -> str | None:  # pragma: no cover - csak Windowson
    """A Letöltések mappa tényleges helye a Windowstól (FOLDERID_Downloads)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes  # noqa: PLC0415 - csak Windowson, csak induláskor
        from uuid import UUID  # noqa: PLC0415

        # A KNOWNFOLDERID a memóriában 16 bájt, a UUID bytes_le pontosan ilyen
        # sorrendben adja – így nem kell szerkezetet kézzel összeraknunk.
        azonosito = (ctypes.c_ubyte * 16)(
            *UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le
        )
        mutato = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(azonosito), 0, None, ctypes.byref(mutato)
        ):
            return None  # a Windows hibát adott
        try:
            return mutato.value
        finally:
            ctypes.windll.ole32.CoTaskMemFree(mutato)
    except Exception:
        return None


def path(name: str) -> Path:
    return home() / name


ENDPOINT_NAME = "daemon.endpoint"
PID_NAME = "daemon.lock"
LOG_NAME = "daemon.log"
SESSION_STATE_NAME = "session.state"
JOB_NAME = "job.json"
LAST_NAME = "last.json"
RESUME_NAME = "resume.dat"
TORRENT_COPY_NAME = "current.torrent"
CONFIG_NAME = "config.json"
GUI_NAME = "gui.json"

# A démon a hurokcímen (127.0.0.1) figyel egy szabad porton. A port és a
# hozzá tartozó jelszó ebben a fájlban van – így a megoldás Windowson is
# működik (ott nincs unix socket), és csak az fér a démonhoz, aki a fájlt
# olvasni tudja.


def endpoint_path() -> Path:
    return home() / ENDPOINT_NAME


def write_endpoint(port: int, token: str) -> None:
    target = endpoint_path()
    write_json(target, {"host": "127.0.0.1", "port": int(port), "token": token})
    with contextlib.suppress(OSError):  # pragma: no cover - egzotikus fájlrendszer
        target.chmod(0o600)


def read_endpoint():
    data = read_json(endpoint_path())
    if not isinstance(data, dict) or "port" not in data or "token" not in data:
        return None
    return data


def new_token() -> str:
    return secrets.token_hex(16)


def write_atomic(target: Path, data: bytes, durable: bool = True) -> None:
    """Atomi fájlírás, hogy összeomlás esetén se maradjon félkész állapotfájl.

    A `durable=False` a lemezre kényszerítést (fsync) hagyja el: a csere így is
    atomi marad, csak áramszünetnél eshet vissza az előző tartalomra. Gyakran
    frissülő, nem létfontosságú adatnál (pl. haladás kijelzése) ez a helyes
    választás, mert az fsync minden alkalommal megvárja a lemezt.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        # A csere is elbukhat, ha a célfájlt épp olvassa valaki (Windowson a
        # megnyitott fájlt nem lehet felülírni). Ez múló állapot, megvárjuk.
        for maradek_probalkozas in (4, 3, 2, 1, 0):
            try:
                Path(tmp).replace(target)
            except PermissionError:  # noqa: PERF203 - újrapróbálkozás, nem forró ciklus
                if not maradek_probalkozas:
                    raise
                time.sleep(0.05)
            else:
                break
        # A névcsere is elveszhet áramszünetnél, ha a könyvtár bejegyzése nem
        # került ki a lemezre. Windowson erre nincs mód, ott az os.replace
        # önmagában is atomi.
        if durable and os.name != "nt":
            try:
                konyvtar = os.open(str(target.parent), os.O_RDONLY)
            except OSError:
                konyvtar = None
            if konyvtar is not None:
                try:
                    os.fsync(konyvtar)
                finally:
                    os.close(konyvtar)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(tmp).unlink()
        raise


def write_json(target: Path, obj, durable: bool = True) -> None:
    write_atomic(
        target, json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8"), durable=durable
    )


def read_json(target: Path, default=None):
    """JSON beolvasása; hiba esetén az alapértelmezett érték.

    Windowson egy éppen zajló atomi csere (lásd `write_atomic`) pillanatában a
    fájl megnyitása "hozzáférés megtagadva" hibát adhat, pedig a fájl ott van és
    ép. Ilyenkor rövid szünettel újrapróbáljuk – enélkül a felület egy villanásra
    azt hinné, hogy nincs is letöltés.
    """
    for maradek_probalkozas in (2, 1, 0):
        try:
            with target.open("rb") as fh:
                return json.loads(fh.read().decode("utf-8"))
        except FileNotFoundError:  # noqa: PERF203 - újrapróbálkozás, nem forró ciklus
            return default  # nincs ilyen fájl: ezen az újrapróbálás nem segít
        except PermissionError:
            if not maradek_probalkozas:
                return default
            time.sleep(0.05)
        except (OSError, ValueError):
            return default
    return default  # pragma: no cover - a ciklus mindig visszatér


def munka_ervenyes(job: object) -> bool:
    """Használható-e a mentett munka: megvan-e benne, ami nélkül nem folytatható."""
    return isinstance(job, dict) and all(
        isinstance(job.get(kulcs), str) and job[kulcs]
        for kulcs in ("source", "source_type", "save_path", "state")
    )


def read_job() -> dict | None:
    """A mentett munka, vagy None, ha nincs, illetve ha a fájl használhatatlan.

    A `job.json`-t kézzel is szerkeszthették, vagy egy lemezhiba tehette tönkre.
    Egy hiányos bejegyzésen a démon az indulásakor, a felület pedig a
    kirajzoláskor szállna el.
    """
    job = read_json(path(JOB_NAME))
    return job if munka_ervenyes(job) else None


def valid_value(key: str, value: object) -> bool:
    """Megfelel-e az érték a beállítás típusának és tartományának."""
    kind = CONFIG_KEY_TYPES[key]
    if kind is int:
        # A bool az int leszármazottja: a "listen_port": true nem lehet érvényes.
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        also, felso = CONFIG_RANGES.get(key, (0, None))
        return value >= also and (felso is None or value <= felso)
    if not isinstance(value, kind):
        return False
    if key == "encryption":
        return value in ENCRYPTION_VALUES
    return True


def load_config() -> dict:
    """A beállítások; a hibás (kézzel elrontott) értékek helyett az alapérték jár.

    Egy rossz típusú érték (pl. szöveg a port helyén) különben a démon
    indulását akasztaná meg, és a felület csak annyit látna, hogy nem indul.
    """
    cfg = dict(DEFAULT_CONFIG)
    stored = read_json(path(CONFIG_NAME), {})
    if not isinstance(stored, dict):
        return cfg
    for key, value in stored.items():
        if key in cfg and valid_value(key, value):
            cfg[key] = value
    return cfg


def save_config(cfg: dict) -> None:
    write_json(path(CONFIG_NAME), {k: v for k, v in cfg.items() if k in DEFAULT_CONFIG})


def coerce(key: str, raw: str):
    """Szöveges CLI érték átalakítása a beállítás típusára."""
    kind = CONFIG_KEY_TYPES[key]
    if kind is bool:
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "igen", "on"):
            return True
        if low in ("0", "false", "no", "nem", "off"):
            return False
        raise ValueError(f"{key}: logikai érték kell (true/false)")
    if kind is int:
        try:
            szam = int(raw.strip())
        except ValueError:
            raise ValueError(f"{key}: egész szám kell (kapott: {raw!r})") from None
        if not valid_value(key, szam):
            also, felso = CONFIG_RANGES.get(key, (0, None))
            hatar = f"{also} és {felso} között" if felso is not None else f"legalább {also}"
            raise ValueError(f"{key}: az érték {hatar} legyen")
        return szam
    szoveg = raw.strip()
    if key == "encryption":
        szoveg = szoveg.lower()
        if szoveg not in ENCRYPTION_VALUES:
            raise ValueError(f"{key}: ezek közül egy: {', '.join(ENCRYPTION_VALUES)}")
    return szoveg
