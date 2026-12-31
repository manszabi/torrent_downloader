"""A háttérdémon: egyetlen torrent letöltése libtorrent motorral."""

from __future__ import annotations

import base64
import contextlib
import errno
import ipaddress
import logging
import logging.handlers
import math
import os
import selectors
import shutil
import signal
import socket
import time
from pathlib import Path
from typing import Any, cast

import libtorrent as lt

from . import __version__
from . import config as cfgmod
from .format import human_bytes as _meret
from .lock import SingleInstanceLock
from .protocol import recv_line, send_line, tokens_match

log = logging.getLogger("torrentdl")

STATE_DOWNLOADING = "downloading"
STATE_PAUSED = "paused"
STATE_VERIFYING = "verifying"
STATE_SEEDING = "seeding"
STATE_ERROR = "error"

MAX_VERIFY_ATTEMPTS = 2

# Ennyiszer próbáljuk magunktól helyrehozni a lemezhibát (ellenőrzés + újratöltés),
# utána már a felhasználónak kell közbelépnie.
MAX_HIBA_JAVITAS = 3

# Ha az ellenőrzést magát akasztja meg lemezhiba, ennyi várakozás után próbáljuk
# újra: egy vírusirtó vagy mentőprogram csak rövid ideig fogja a fájlt.
ELLENORZES_UJRA_MP = 5.0

# Az ellenőrzés indításának okai (a naplóban és az állapotban is ez látszik).
OK_BEFEJEZES = "befejezés"
OK_INDULAS = "nem tiszta leállás"
OK_LEMEZHIBA = "lemezhiba"
OK_KERES = "kérésre"

DHT_BOOTSTRAP = ",".join(
    [
        "router.bittorrent.com:6881",
        "router.utorrent.com:6881",
        "dht.transmissionbt.com:6881",
        "dht.libtorrent.org:25401",
    ]
)


DHT_NODES_METRIKA = "dht.dht_nodes"


def _metrika_indexek() -> dict[str, int]:
    """A számlálók helye a statisztikában (a régebbi, listás kötésekhez)."""
    return {m.name: m.value_index for m in lt.session_stats_metrics()}


METRIKA_INDEXEK = _metrika_indexek()
DHT_NODES_INDEX = METRIKA_INDEXEK.get(DHT_NODES_METRIKA, -1)


def metrika_ertek(alert, nev: str) -> int | None:
    """Egy számláló értéke a session statisztikából, vagy None.

    A régi session.status() elavult, helyette a post_session_stats() +
    session_stats_alert páros a támogatott út. A Python-kötés a számlálókat
    névvel indexelt szótárban adja (régebbi változatok listában), ezért
    mindkettőt kezeljük.
    """
    ertekek = getattr(alert, "values", None)
    index = METRIKA_INDEXEK.get(nev, -1)
    if isinstance(ertekek, dict):
        ertek = ertekek.get(nev)
    elif ertekek is not None and 0 <= index < len(ertekek):
        ertek = ertekek[index]
    else:
        ertek = None
    return int(ertek) if ertek is not None else None


def dht_nodes_ertek(alert) -> int | None:
    """A DHT-node szám a session statisztikából, vagy None."""
    return metrika_ertek(alert, DHT_NODES_METRIKA)


class ParancsHiba(ValueError):
    """A parancs most nem teljesíthető; az üzenet a felhasználónak szól."""


class PortAllapot:
    """Nyitva van-e a bejövő port – amennyire ez belülről megállapítható.

    Kívülről (egy másik gépről) nem próbáljuk ki a portot, ahhoz külső
    szolgáltatás kellene. Bizonyíték csak egy van: az internetről TCP-n
    kapcsolódott hozzánk valaki. Ami még kevés hozzá:
      - UDP-n (uTP) jött kapcsolat. A router zárt port mellett is visszaengedi
        azt, akit a programunk UDP-n már megszólított (DHT, kimenő uTP), és ezt
        a libtorrent saját "has_incoming_connections" jelzője is beszámítja.
      - A router megnyitotta a portot (UPnP vagy NAT-PMP visszaigazolás). Ha a
        szolgáltató is címfordít (CGNAT), vagy két router van egymás mögött,
        kívülről ettől még zárva marad.
    Megerősítés nélkül is megy a letöltés, csak a peerek nem tudnak hozzánk
    kapcsolódni, mindig nekünk kell.
    """

    def __init__(self, port: int):
        self.port = port
        # Ha a beállított port foglalt, a libtorrent csendben a következő
        # szabadot nyitja meg: azt kell mutatni, amelyiken tényleg figyelünk.
        self.beallitott = port
        # A mutatott port, illetve a hiba címének súlya (lásd cim_rang).
        self._rang = -1
        self._hiba_rang = -1
        self.figyeles_hiba: str | None = None
        self.atiranyitasok: set[str] = set()
        self.atiranyitas_hiba: str | None = None
        self.bejovo = False  # az internetről, TCP-n
        self.bejovo_udp = False  # az internetről, de csak UDP-n (uTP)
        self._otthoni: set[ipaddress.IPv6Network] = set()

    @property
    def figyel(self) -> bool:
        """Figyelünk-e ott, ahová a peerek jellemzően kapcsolódnak."""
        return self._rang >= 0 and self.figyeles_hiba is None

    def figyeles_ok(self, port: int | None = None, rang: int = 2) -> None:
        if port and rang >= self._rang:
            self.port = port
        self._rang = max(self._rang, rang)
        if rang >= self._hiba_rang:
            self.figyeles_hiba = None
            self._hiba_rang = -1

    def figyeles_sikertelen(self, uzenet: str, rang: int = 2) -> None:
        # Minden cím (csatoló, IPv4, IPv6) külön próbálkozik. A kevésbé mérvadó
        # hibája nem teszi használhatatlanná a portot, fordítva viszont igen:
        # ha Windowson egy másik program kizárólagosan foglalja (vagy a Hyper-V
        # fenntartja), IPv4-en nincs portunk, hiába nyílt meg IPv6-on.
        if rang > self._rang and rang >= self._hiba_rang:
            self.figyeles_hiba = uzenet
            self._hiba_rang = rang

    def atiranyitas_ok(self, mod: str) -> None:
        self.atiranyitasok.add(mod)
        self.atiranyitas_hiba = None

    def atiranyitas_sikertelen(self, mod: str, uzenet: str) -> None:
        self.atiranyitasok.discard(mod)
        self.atiranyitas_hiba = uzenet

    def sajat_cim(self, cim: str) -> None:
        """A gép egyik címe. IPv6-on az otthoni gépeknek is internetes címük van."""
        ip = _ip(cim)
        if isinstance(ip, ipaddress.IPv6Address) and ip.is_global:
            self._otthoni.add(ipaddress.IPv6Network((ip, 64), strict=False))

    def bejovo_kapcsolat(self, cim: str, tcp: bool) -> bool:
        """Egy peer kapcsolódott hozzánk. Igaz, ha épp ez bizonyította a nyitott portot."""
        ip = _ip(cim)
        if ip is None or not ip.is_global or any(ip in halo for halo in self._otthoni):
            return False  # otthoni gép: a routeren át sem ment
        if not tcp:
            self.bejovo_udp = True
            return False
        elso = not self.bejovo
        self.bejovo = True
        return elso

    def adat(self) -> dict:
        return {
            "port": self.port,
            "beallitott": self.beallitott,
            "figyel": self.figyel,
            "figyeles_hiba": self.figyeles_hiba,
            "atiranyitas": sorted(self.atiranyitasok),
            "atiranyitas_hiba": self.atiranyitas_hiba,
            "bejovo": self.bejovo,
            "bejovo_udp": self.bejovo_udp,
            "nyitva": self.figyel and self.bejovo,
        }


# Ilyen sűrűn kérünk session statisztikát (csak amíg van munka).
STATISZTIKA_MP = 5.0


def _verzio_szamok(verzio: str) -> tuple[int, int, int, int]:
    """A "1.2.3" alakú verzió számai a peer-ujjlenyomathoz (0–9 között)."""
    szamok = [int(r) if r.isdigit() else 0 for r in verzio.split(".")[:4]]
    szamok += [0] * (4 - len(szamok))
    a, b, c, d = (max(0, min(9, x)) for x in szamok)
    return a, b, c, d


def setup_logging(logfile: Path, to_stderr: bool = False) -> None:
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handler = logging.handlers.RotatingFileHandler(
        str(logfile), maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(fmt)
    log.addHandler(handler)
    if to_stderr:
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        log.addHandler(stream)


def _enc_policy(name: str) -> int:
    return {
        "disabled": lt.enc_policy.disabled,
        "enabled": lt.enc_policy.enabled,
        "forced": lt.enc_policy.forced,
    }.get(str(name).lower(), lt.enc_policy.enabled)


# Tele lemez hibakodja: POSIX-on ENOSPC, Windowson ERROR_DISK_FULL /
# ERROR_HANDLE_DISK_FULL. (A számokat platformonként külön nézzük, mert
# ugyanaz a szám máshol egészen mást jelent.)
# A libtorrent a hibát néha a "generic" kategóriában adja (ott az ENOSPC a jó
# szám), ezért Windowson is felvesszük.
HELY_HIBAKODOK = (112, 39, errno.ENOSPC) if os.name == "nt" else (errno.ENOSPC,)
HELY_SZOVEGEK = ("no space", "disk full", "not enough space", "nincs elég hely")


# Nagyobb fájl, mint amekkorát a fájlrendszer enged (FAT32-n 4 GB a határ);
# Windowson ERROR_FILE_TOO_LARGE.
NAGY_FAJL_KODOK = (223, errno.EFBIG) if os.name == "nt" else (errno.EFBIG,)


def _hibakod(alert) -> int:
    """A hibariasztó számszerű kódja (0, ha nincs neki)."""
    with contextlib.suppress(Exception):
        return int(alert.error.value())
    return 0


def _hely_hiba(alert) -> bool:
    """Igaz, ha a hibát a betelt lemez okozta."""
    if _hibakod(alert) in HELY_HIBAKODOK:
        return True
    uzenet = alert.message().lower()
    return any(jel in uzenet for jel in HELY_SZOVEGEK)


def _forras_ellenorzes(source: str, source_type: str, nyers: bytes | None) -> None:
    """Értelmezhető-e a forrás; ha nem, érthető üzenettel jelezzük.

    Még azelőtt kell kiderülnie, hogy bármihez hozzányúlnánk: egy hibás torrent
    miatt nem zárhatjuk le a futó megosztást.
    """
    try:
        if source_type == "magnet":
            lt.parse_magnet_uri(source)
        else:
            lt.torrent_info(cast("Any", lt.bdecode(nyers or b"")))
    except Exception as exc:
        mi = "a magnet link" if source_type == "magnet" else "a .torrent fájl"
        raise ParancsHiba(f"{mi} hibás, nem használható: {exc}") from exc


def _torrent_bajtok(request: dict) -> bytes:
    """A kérésben érkező .torrent tartalma (base64, régebbi felülettől hex)."""
    if request.get("torrent_b64"):
        return base64.b64decode(request["torrent_b64"])
    return bytes.fromhex(request["torrent_data"])


def _nem_valtozott(alert) -> bool:
    """A folytatási adat mentése azért maradt el, mert nem változott semmi.

    Az `only_if_modified` mentés ilyenkor "sikertelen" riasztást küld – ez
    nem hiba, csak annyi, hogy nem volt mit menteni (pl. szünet vagy
    megosztás peerek nélkül).
    """
    return "not modified" in alert.message().lower()


def _fajlszerkezet(info):
    """A torrent fájlszerkezete (a libtorrent 2.1 a files()-t elavultnak jelöli)."""
    layout = getattr(info, "layout", None)
    return layout() if layout is not None else info.files()


def torrent_fajl_bajtok(
    info, trackerek: list[str] | None = None, webseedek: list[str] | None = None
) -> bytes:
    """Egy .torrent fájl tartalma a metaadatból (a mentett másolathoz).

    A libtorrent 2.1 a `create_torrent(torrent_info)` utat elavultnak jelöli;
    a nyers "info" szótár (info_section) viszont bájtra pontosan megőrzi a
    torrent azonosítóját. Régebbi kötésnél marad a régi út.
    """
    szakasz = getattr(info, "info_section", None)
    if szakasz is None:  # pragma: no cover - régi libtorrent
        return lt.bencode(lt.create_torrent(info).generate())
    tartalom: dict = {b"info": lt.bdecode(bytes(szakasz()))}
    if trackerek:
        tartalom[b"announce"] = trackerek[0].encode()
        tartalom[b"announce-list"] = [[url.encode()] for url in trackerek]
    if webseedek:
        tartalom[b"url-list"] = [url.encode() for url in webseedek]
    return lt.bencode(tartalom)


def _tcp(alert) -> bool:
    """A riasztás (figyelő port, bejövő kapcsolat) TCP-ről szól-e, nem uTP-ről (UDP)."""
    tipus = getattr(alert, "socket_type", None)
    return tipus is None or str(tipus).rsplit(".", 1)[-1] == "tcp"


def _ip(cim: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """A szövegként kapott IP-cím, vagy None. (IPv6-ba csomagolt IPv4-nél az IPv4.)"""
    try:
        ip = ipaddress.ip_address(cim.split("%", 1)[0])
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def cim_rang(cim: str) -> int:
    """Mennyire mérvadó egy figyelt cím a "melyik porton vagyunk" kérdésben.

    A libtorrent minden hálózati csatolón külön nyit portot, és ha valahol
    foglalt a beállított, ezek el is térhetnek. A peerek jellemzően IPv4-en
    jönnek; a gép belső (loopback) címére pedig kívülről senki sem tud
    kapcsolódni, az csak akkor számít, ha más nincs.
    """
    ip = _ip(cim)
    if ip is None:
        return 1
    if ip.is_loopback:
        return 0
    return 2 if ip.version == 4 else 1


def _atiranyitas_neve(alert) -> str:
    """UPnP vagy NAT-PMP – melyik úton nyitotta meg a router a portot."""
    return "UPnP" if alert.map_transport == lt.portmap_transport.upnp else "NAT-PMP"


def state_name(status) -> str:
    try:
        return {
            lt.torrent_status.states.checking_files: "ellenőrzés",
            lt.torrent_status.states.downloading_metadata: "metaadat letöltése",
            lt.torrent_status.states.downloading: "letöltés",
            lt.torrent_status.states.finished: "kész",
            lt.torrent_status.states.seeding: "megosztás",
            lt.torrent_status.states.checking_resume_data: "folytatás ellenőrzése",
        }[status.state]
    except (KeyError, AttributeError):
        return str(status.state)


def torrent_celpont(save_path: str | Path, nev: str) -> Path | None:
    """A torrent saját bejegyzése a célmappában: `save_path/<név>`.

    Egy fájlos torrentnél ez maga a fájl, több fájlosnál a torrent könyvtára.
    None, ha a név nem használható: üresre, útvonal-elválasztót vagy ".."-t
    tartalmazó névre nem törlünk (magnet linkből a név a felhasználótól jön,
    így nem mutathat a célmappán kívülre).
    """
    nev = (nev or "").strip()
    if not nev or nev in (".", "..") or any(jel in nev for jel in ("/", "\\", os.sep)):
        return None
    gyoker = Path(save_path)
    celpont = gyoker / nev
    try:
        if celpont.resolve().parent != gyoker.resolve():
            return None  # jelkapcsolat vagy trükkös név: kilépne a célmappából
    except OSError:
        return None
    return celpont


def maradt_fajl(konyvtar: Path) -> bool:
    """Maradt-e fájl a könyvtárban (bármilyen mélyen)."""
    return any(fajlok for _gyoker, _mappak, fajlok in os.walk(konyvtar))


def torrent_konyvtar_takaritas(save_path: str | Path, nev: str) -> None:
    """A torrent üresen maradt könyvtárának eltakarítása.

    A libtorrent a fájlokat törli, a könyvtárakat viszont otthagyja – pedig a
    felhasználó a torrentet a mappájával együtt akarta törölni. Csak akkor
    törlünk, ha tényleg nem maradt benne fájl (ha igen, azok nem a torrenthez
    tartoznak, és nem a mi dolgunk eltakarítani őket).
    """
    celpont = torrent_celpont(save_path, nev)
    if celpont is None or not celpont.is_dir() or celpont.is_symlink():
        return
    if maradt_fajl(celpont):
        log.info("a torrent könyvtára nem üres, marad: %s", celpont)
        return
    try:
        shutil.rmtree(celpont)
    except OSError as exc:
        log.warning("a torrent könyvtárát nem sikerült törölni: %s", exc)
    else:
        log.info("a torrent könyvtára törölve: %s", celpont)


def celmappan_belul(gyoker: Path, relativ: str) -> Path | None:
    """A célmappán belüli útvonal, vagy None, ha kilógna belőle.

    A fájllista a torrent metaadatából jön, a célmappa a felhasználótól – a
    kettő találkozásánál ellenőrizzük, hogy tényleg a célmappán belül maradunk.
    """
    if not relativ:
        return None
    ut = gyoker / relativ
    try:
        feloldott, gyoker_f = ut.resolve(), gyoker.resolve()
    except OSError:
        return None
    if feloldott == gyoker_f or gyoker_f not in feloldott.parents:
        return None
    return ut


def torrent_gyokermappa(fajlok: list[str], nev: str) -> str:
    """A torrent saját mappája a célmappában (több fájlos torrentnél)."""
    elsok = {Path(f).parts[0] for f in fajlok if Path(f).parts}
    tobb_szintu = any(len(Path(f).parts) > 1 for f in fajlok)
    if tobb_szintu and len(elsok) == 1:
        return elsok.pop()
    return nev


def torrent_fajllista(handle) -> list[str]:
    """A torrent fájljainak útvonala a célmappához képest."""
    try:
        return info_fajllista(handle.torrent_file())
    except Exception:  # pragma: no cover - a torrent közben megszűnhet
        log.warning("a torrent fájllistája nem olvasható ki", exc_info=True)
        return []


def info_fajllista(info) -> list[str]:
    """A metaadatban felsorolt fájlok útvonala (metaadat nélkül üres lista)."""
    try:
        if info is None:
            return []
        fajlok = _fajlszerkezet(info)
        # A kitöltő (pad) fájlok nem valódi fájlok, a lemezen nincsenek ott.
        kitolto = getattr(fajlok, "flag_pad_file", 0)
        return [
            fajlok.file_path(i)
            for i in range(fajlok.num_files())
            if not (kitolto and fajlok.file_flags(i) & kitolto)
        ]
    except Exception:  # pragma: no cover - metaadat nélkül nincs lista
        log.warning("a torrent fájllistája nem olvasható ki", exc_info=True)
        return []


def _torles(ut: Path) -> str | None:
    """Egy fájl törlése; hiba esetén a rövid üzenet.

    A fájllistában csak fájlok lehetnek. Ha a helyén mappa áll, azt nem mi
    tettük oda: a tartalmával együtt nem töröljük.
    """
    try:
        if ut.is_symlink() or ut.is_file():
            ut.unlink()
        elif ut.is_dir():
            return f"{ut.name}: a fájl helyén mappa van, azt nem törlöm"
    except OSError as exc:
        log.warning("nem sikerült törölni: %s (%s)", ut, exc)
        return f"{ut.name}: {exc}"
    return None


def torrent_fajlok_torlese(
    save_path: str | Path, nev: str, fajlok: list[str] | None = None
) -> str | None:
    """Egy már lezárt (session-ből kivett) torrent fájljainak törlése.

    A befejezett letöltést a libtorrent már nem ismeri, ezért magunk törlünk –
    de csak azt, ami a torrenthez tartozik: a befejezéskor mentett fájllistát.
    Ami mást talál a torrent mappájában (a felhasználó saját fájljai), az marad;
    maga a mappa csak akkor megy, ha üresen maradt.

    Ha a célmappa nem érhető el (pl. leválasztott meghajtó), kivételt dobunk:
    ilyenkor a hívó ne felejtse el a bejegyzést, hogy később újra lehessen
    próbálni. Részleges hiba esetén a figyelmeztetés szövegét adjuk vissza.
    """
    gyoker = Path(save_path)
    if not gyoker.is_dir():
        raise ParancsHiba(f"a célmappa nem érhető el: {gyoker}")
    fajlok = list(fajlok or [])
    utak = []
    for relativ in fajlok:
        ut = celmappan_belul(gyoker, relativ)
        if ut is None:
            return f"a mentett fájllista nem használható, ezért nem törlök: {relativ}"
        utak.append(ut)
    if not utak:
        # Fájllista nélkül csak az egy fájlos torrentnél tudunk biztosat
        # mondani; könyvtárat vaktában nem törlünk.
        celpont = torrent_celpont(gyoker, nev)
        if celpont is None or celpont.is_dir():
            return "a letöltés fájllistája hiányzik, ezért nem törlök semmit"
        utak = [celpont]
    hibak = [uzenet for uzenet in map(_torles, utak) if uzenet]
    torrent_konyvtar_takaritas(gyoker, torrent_gyokermappa(fajlok, nev))
    if hibak:
        return "néhány fájlt nem sikerült törölni – " + "; ".join(hibak[:3])
    log.info("a kész letöltés fájljai törölve: %s", nev)
    return None


class Daemon:
    def __init__(self, foreground: bool = False):
        self.home = cfgmod.home()
        self.cfg = cfgmod.load_config()
        self.endpoint_path = cfgmod.endpoint_path()
        self.lock = SingleInstanceLock(self.home / cfgmod.PID_NAME)
        self.token = cfgmod.new_token()
        self.job_path = self.home / cfgmod.JOB_NAME
        self.last_path = self.home / cfgmod.LAST_NAME
        self.resume_path = self.home / cfgmod.RESUME_NAME
        self.torrent_copy = self.home / cfgmod.TORRENT_COPY_NAME
        self.session_state = self.home / cfgmod.SESSION_STATE_NAME
        self.foreground = foreground

        self.ses: lt.session | None = None
        self.port = 0
        self.handle: lt.torrent_handle | None = None
        self.job: dict | None = None
        self.running = True
        self._clean_exit = False  # csak rendes leállásnál lesz igaz
        # Folyamatban lévő ellenőrzés: {"ok": ..., "kezdet": ..., "latott": bool}
        self.recheck: dict | None = None
        self._hiba_javitasok = 0
        self._hash_hibak = 0
        self._dht_nodes = 0
        self.port_allapot = PortAllapot(int(self.cfg["listen_port"]))
        self._jelzett_port: int | None = None  # erről az eltérésről már szóltunk
        # Az időközöket a monoton órával mérjük: ha a rendszeróra visszaugrik
        # (időszinkronizálás, Windows és Linux felváltva ugyanazon a gépen), a
        # mentések és a tétlenségi idő attól még ketyegnek tovább.
        self._last_stats_keres = -math.inf
        # A legutóbb befejezett letöltés adatai (a last.json gyorsítótára).
        self._last_info: dict | None = None
        self._last_resume_save = -math.inf
        self._last_job_flush = -math.inf
        self._last_job_sig: tuple = ()
        # A legutóbbi mentési hiba szövege (hogy ne írjuk ki körönként újra).
        self._mentes_hiba: str | None = None
        self._idle_since = time.monotonic()
        self._pending_resume_writes = 0
        self._parancs_tabla: dict | None = None

    # ------------------------------------------------------------------ élet

    def run(self) -> int:
        setup_logging(self.home / cfgmod.LOG_NAME, to_stderr=self.foreground)
        if not self.lock.acquire():
            log.error("már fut egy démon ezzel az adatkönyvtárral")
            return 1
        for sig in (signal.SIGTERM, signal.SIGINT):
            # Néhány környezetben (pl. nem fő szál) nem állítható be a kezelő.
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, self._on_signal)

        try:
            self.ses = self._make_session()
            listener = self._bind_socket()
        except Exception:
            log.exception("a démon indítása sikertelen")
            self.lock.release()
            return 1
        sel = selectors.DefaultSelector()
        sel.register(listener, selectors.EVENT_READ)
        log.info(
            "démon elindult (pid=%s, vezérlőport=%s, torrent port=%s)",
            os.getpid(),
            self.port,
            self.cfg["listen_port"],
        )

        # A legutóbb befejezett letöltés adatát szándékosan NEM olvassuk vissza:
        # az csak a démon életéig érdekes. Ha a fájlok megvannak és nincs
        # megosztás, a program újranyitásakor már nincs mit kezdeni vele – ne az
        # utolsó kész torrent fogadja a felhasználót. Egy korábbi példány (pl.
        # összeomlás) után maradt fájlt is eltakarítunk.
        self._last_takaritas()
        try:
            self._restore_job()
            while self.running:
                # Munka közben sűrűbben nézünk körül; tétlenül ritkábban ébredünk.
                events = sel.select(timeout=0.5 if self.job is not None else 2.0)
                for key, _ in events:
                    if key.fileobj is listener:
                        self._accept(listener)
                self._process_alerts()
                self._periodic()
            self._clean_exit = True
        except Exception:
            log.exception("váratlan hiba a fő ciklusban")
            raise
        finally:
            sel.close()
            listener.close()
            self._shutdown()
        return 0

    def _last_takaritas(self) -> None:
        """A befejezett letöltés lemezre mentett adatának törlése."""
        with contextlib.suppress(OSError):
            self.last_path.unlink()

    def _on_signal(self, signum, _frame):
        log.info("jel érkezett (%s), leállás", signum)
        self.running = False

    def _bind_socket(self) -> socket.socket:
        """Vezérlőcsatorna a hurokcímen; a portot és a jelszót fájlba írjuk."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.listen(8)
        sock.setblocking(False)
        cfgmod.write_endpoint(self.port, self.token)
        return sock

    def _shutdown(self) -> None:
        if self.job is not None and self._clean_exit:
            # Ezzel jelezzük, hogy rendben álltunk le: indulásnál csak akkor
            # ellenőrizzük végig a fájlokat, ha ez a jelzés hiányzik.
            self.job["clean_shutdown"] = True
        if self.handle is not None and self.handle.is_valid():
            try:
                self.handle.pause()
                self._save_resume(blocking=True)
            except Exception:
                log.exception("nem sikerült menteni a folytatási adatot leálláskor")
        self._flush_job()
        if self.ses is not None:
            try:
                cfgmod.write_atomic(
                    self.session_state, lt.write_session_params_buf(self.ses.session_state())
                )
            except Exception:
                log.exception("session állapot mentése sikertelen")
        # A befejezett letöltés adata a démonnal együtt jár le: a következő
        # induláskor a felület alapállapotból indul, nem a régi, kész torrenttel.
        self._last_takaritas()
        with contextlib.suppress(OSError):
            self.endpoint_path.unlink()
        self.lock.release()
        log.info("démon leállt")

    # --------------------------------------------------------------- session

    def _make_session(self) -> lt.session:
        cfg = self.cfg
        port = int(cfg["listen_port"])
        policy = _enc_policy(cfg["encryption"])
        settings = {
            "user_agent": f"torrentdl/{__version__} libtorrent/{lt.__version__}",
            "peer_fingerprint": lt.generate_fingerprint("TD", *_verzio_szamok(__version__)),
            "alert_mask": (
                lt.alert_category.status
                | lt.alert_category.error
                | lt.alert_category.storage
                | lt.alert_category.performance_warning
                | lt.alert_category.stats
                | lt.alert_category.port_mapping  # a "Port nyitva?" jelzőhöz
                | lt.alert_category.peer  # ugyanahhoz: a bejövő kapcsolatok
            ),
            "listen_interfaces": f"0.0.0.0:{port},[::]:{port}",
            "enable_dht": bool(cfg["enable_dht"]),
            "enable_lsd": bool(cfg["enable_lsd"]),
            "enable_upnp": bool(cfg["enable_upnp"]),
            "enable_natpmp": bool(cfg["enable_natpmp"]),
            "enable_outgoing_utp": bool(cfg["enable_utp"]),
            "enable_incoming_utp": bool(cfg["enable_utp"]),
            "dht_bootstrap_nodes": DHT_BOOTSTRAP,
            # Titkosítás (MSE/PE)
            "out_enc_policy": policy,
            "in_enc_policy": policy,
            "allowed_enc_level": lt.enc_level.both,
            "prefer_rc4": True,
            # Korlátok
            "download_rate_limit": int(cfg["max_download_rate"]) * 1024,
            "upload_rate_limit": int(cfg["max_upload_rate"]) * 1024,
            "connections_limit": int(cfg["max_connections"]),
            "announce_to_all_trackers": True,
            "announce_to_all_tiers": True,
            # Lemez és memória (a libtorrent "tuning" ajánlásai alapján):
            # - a hash-számítás külön szálakon fut, ez gyorsítja az ellenőrzést,
            #   amit a program minden befejezésnél és összeomlás után futtat;
            # - a nyitott fájlok gyorsítótára sok fájlból álló torrentnél és
            #   Windowson (vírusirtó a fájlnyitáson) számít sokat;
            # - egyetlen torrenthez nem kell több ezer peer nyilvántartása.
            "hashing_threads": max(1, min(4, os.cpu_count() or 1)),
            "file_pool_size": 128,
            "max_peerlist_size": 1000,
            "max_paused_peerlist_size": 200,
        }
        ismert = lt.default_settings()
        ismeretlen = [kulcs for kulcs in settings if kulcs not in ismert]
        for kulcs in ismeretlen:  # más libtorrent-verzió: ne szálljon el az indulás
            log.warning("ismeretlen libtorrent beállítás, kihagyva: %s", kulcs)
            settings.pop(kulcs)
        params = None
        if self.session_state.exists():
            try:
                params = lt.read_session_params(self.session_state.read_bytes())
                merged = dict(params.settings)
                merged.update(settings)
                # A kötés szótárt is elfogad, a típusleírás csak settings_pack-et.
                params.settings = cast("Any", merged)
            except Exception:
                log.warning("a mentett session állapot sérült, új session indul")
                params = None
        if params is None:
            params = lt.session_params(cast("Any", settings))
        ses = lt.session(params)
        log.info(
            "session kész: DHT=%s PEX=%s LSD=%s titkosítás=%s",
            cfg["enable_dht"],
            cfg["enable_pex"],
            cfg["enable_lsd"],
            cfg["encryption"],
        )
        return ses

    def _torrent_flags(self, base: int, paused: bool) -> int:
        flags = base
        flags &= ~lt.torrent_flags.auto_managed  # kézi vezérlés: mi döntünk a szüneteltetésről
        flags &= ~lt.torrent_flags.paused
        flags &= ~lt.torrent_flags.duplicate_is_error
        # A mentett folytatási adat a torrent régi jelzőit is visszahozza. Ami a
        # beállításokon múlik, azt mindig újra eldöntjük (különben az egyszer
        # kikapcsolt DHT/PEX/LSD a visszakapcsolás után is kikapcsolva maradna),
        # a tele lemez miatti "csak feltöltés" módot pedig nem visszük tovább:
        # abban a torrent soha többé nem töltene.
        for jelzo in (
            lt.torrent_flags.disable_dht,
            lt.torrent_flags.disable_pex,
            lt.torrent_flags.disable_lsd,
            lt.torrent_flags.upload_mode,
        ):
            flags &= ~jelzo
        if not self.cfg["enable_dht"]:
            flags |= lt.torrent_flags.disable_dht
        if not self.cfg["enable_pex"]:
            flags |= lt.torrent_flags.disable_pex
        if not self.cfg["enable_lsd"]:
            flags |= lt.torrent_flags.disable_lsd
        if paused:
            flags |= lt.torrent_flags.paused
        return flags

    def _build_atp(self, job: dict, use_resume: bool = True):
        atp = self._atp_folytatasi_adatbol(job) if use_resume else None
        if atp is None:
            atp = self._atp_metaadatbol(job)
        atp.save_path = job["save_path"]
        # A hibára futott munka sem indulhat el magától: az a felhasználó
        # döntése (Folytatás), különben "hiba" felirat mellett töltene tovább.
        atp.flags = self._torrent_flags(atp.flags, job["state"] in (STATE_PAUSED, STATE_ERROR))
        return atp

    def _atp_folytatasi_adatbol(self, job: dict):
        """A mentett folytatási adat, vagy None, ha nincs vagy nem használható."""
        if not self.resume_path.exists():
            return None
        try:
            atp = lt.read_resume_data(self.resume_path.read_bytes())
        except Exception:
            log.warning("a folytatási adat sérült, elölről indul az ellenőrzés")
            return None
        # Másik torrent folytatási adatából indulva azt a másikat töltenénk le.
        vart = job.get("info_hash")
        if vart and vart not in {str(atp.info_hashes.get_best()), str(atp.info_hashes.v1)}:
            log.warning("a folytatási adat egy másik torrenthez tartozik, nem használom")
            return None
        log.info("folytatási adat betöltve")
        return atp

    def _atp_metaadatbol(self, job: dict):
        """Torrent-adatok folytatási adat nélkül (a metaadatot megtartva).

        A mentett .torrent másolat magnet linknél is megvan, ha a metaadat
        egyszer már megérkezett – így egy teljes ellenőrzéshez nem kell újra
        letölteni a hálózatról.
        """
        if self.torrent_copy.exists():
            try:
                atp = lt.add_torrent_params()
                atp.ti = lt.torrent_info(str(self.torrent_copy))
            except Exception:
                log.warning("a mentett .torrent nem olvasható, a forrást próbálom")
            else:
                return atp
        if job["source_type"] == "magnet":
            return lt.parse_magnet_uri(job["source"])
        atp = lt.add_torrent_params()
        atp.ti = lt.torrent_info(job["source"])
        return atp

    def _restore_job(self) -> None:
        job = cfgmod.read_json(self.job_path)
        if not job:
            return
        if not cfgmod.munka_ervenyes(job):
            # Hiányos vagy elrontott állapotfájl: ettől még el kell indulnunk.
            # Nem töröljük, hanem félretesszük, hogy meg lehessen nézni.
            felre = self.job_path.with_name(self.job_path.name + ".hibas")
            with contextlib.suppress(OSError):
                self.job_path.replace(felre)
            log.error("a mentett letöltés adatai használhatatlanok, félretéve ide: %s", felre)
            return
        tiszta_leallas = bool(job.pop("clean_shutdown", False))
        if job.get("state") == STATE_SEEDING:
            log.info("a megosztás folytatódik: %s", job.get("name") or job["source"])
        if job.get("state") == STATE_VERIFYING:
            # a félbemaradt ellenőrzés a hozzáadáskori ellenőrzés után újraindul
            job["state"] = STATE_DOWNLOADING
        self.job = job
        # A jelzést azonnal töröljük a lemezről is: ha a program most, indulás
        # közben áll le csúnyán, a következő indulás ne higgye tiszta
        # leállásnak (és így ne hagyja ki a teljes ellenőrzést).
        self._flush_job()
        if not self._cel_elerheto():
            # Fontos, hogy ez a torrent hozzáadása ELŐTT dőljön el: különben a
            # libtorrent a hiányzó meghajtó helyén kezdene mappát/fájlt írni.
            # A nem tiszta leállás utáni ellenőrzés sem veszhet el: a
            # visszacsatlakoztatás utáni Folytatáskor fut le.
            if not tiszta_leallas and self.cfg["verify_after_crash"]:
                job["recheck_pending"] = OK_INDULAS
            self._on_error(self._cel_hianyzik())
            return
        # Nem tiszta leállás után a mentett folytatási adat azt állíthatja, hogy
        # minden darab megvan – pedig a lemezen lévő adat sérülhetett. Ha ilyenkor
        # a folytatási adattal adnánk hozzá a torrentet, a teljes ellenőrzés csak
        # a force_recheck-en múlna, és ha az elkésik, a program a hibás adatot
        # épnek hinné. Ezért ilyenkor eleve folytatási adat nélkül adjuk hozzá:
        # a libtorrentnek így muszáj minden darabot újrahasholnia.
        kell_teljes_ellenorzes = not tiszta_leallas and bool(self.cfg["verify_after_crash"])
        if not self._torrent_hozzaadas(use_resume=not kell_teljes_ellenorzes):
            return
        log.info("letöltés folytatva: %s (%s)", job.get("name") or job["source"], job["state"])
        if not tiszta_leallas and job["state"] == STATE_ERROR:
            # A hibára futott munkát nem indítjuk el a felhasználó helyett: az
            # ellenőrzés a Folytatáskor fut le.
            if self.cfg["verify_after_crash"]:
                job["recheck_pending"] = OK_INDULAS
                self._flush_job()
        elif not tiszta_leallas and not self.cfg["verify_after_crash"]:
            log.warning(
                "a program nem rendesen állt le, de az indulási ellenőrzés ki van kapcsolva "
                "(verify_after_crash=false)"
            )
        elif not tiszta_leallas:
            # Áramszünet, összeomlás vagy kilőtt folyamat után a lemezen lévő
            # adat és a mentett folytatási adat eltérhet (a rendszer nem írta ki
            # az utolsó darabokat). Ilyenkor mindent újraellenőrzünk, és ami
            # hiányzik vagy sérült, azt a program újratölti.
            log.warning("a program nem rendesen állt le, teljes ellenőrzés indul")
            self._ellenorzes_indit(OK_INDULAS)
        elif job.get("recheck_pending") and job["state"] != STATE_ERROR:
            self._ellenorzes_indit(job["recheck_pending"])

    def _torrent_hozzaadas(self, use_resume: bool = True) -> bool:
        """A mentett munka torrentjének hozzáadása a session-höz.

        Hamis, ha nem sikerült – ilyenkor a munka hibaállapotba kerül (és nem
        dob kivételt, mert a fő ciklusból is hívjuk).
        """
        if self.job is None:  # pragma: no cover - védelem
            return False
        try:
            self.handle = self.ses.add_torrent(self._build_atp(self.job, use_resume=use_resume))
        except Exception as exc:
            log.exception("a mentett letöltés visszaállítása sikertelen")
            self.handle = None
            self.job["state"] = STATE_ERROR
            self.job["error"] = f"a letöltés nem állítható vissza: {exc}"
            self._flush_job()
            return False
        return True

    # ---------------------------------------------------------------- alertek

    def _process_alerts(self) -> None:
        for alert in self.ses.pop_alerts():
            self._alert_feldolgozas(alert)

    def _alert_feldolgozas(self, alert) -> None:
        """Egy üzenet kezelése; egyetlen hibás üzenet nem állíthatja meg a többit."""
        try:
            self._handle_alert(alert)
        except Exception:
            log.exception("hiba az alert feldolgozásakor: %s", alert)

    def _handle_alert(self, alert) -> None:
        if isinstance(alert, (lt.save_resume_data_alert, lt.save_resume_data_failed_alert)):
            self._pending_resume_writes = max(0, self._pending_resume_writes - 1)
        if isinstance(alert, lt.torrent_alert) and alert.handle != self.handle:
            # Egy már eltávolított torrent késve érkező üzenete, miközben akár
            # egy új letöltés fut. Ha ezt is feldolgoznánk, a régi torrent
            # folytatási adata felülírná az újét, és a következő indulásnál a
            # program a régi torrentet töltené az új helyére.
            log.debug("egy korábbi torrent üzenete, kihagyva: %s", alert.message())
            return
        if isinstance(alert, lt.save_resume_data_alert):
            try:
                cfgmod.write_atomic(self.resume_path, lt.write_resume_data_buf(alert.params))
            except OSError as exc:
                log.warning("folytatási adat mentése sikertelen: %s", exc)
            else:
                log.debug("folytatási adat mentve")
        elif isinstance(alert, lt.save_resume_data_failed_alert):
            if _nem_valtozott(alert):
                log.debug("folytatási adat: nem változott, nincs mit menteni")
            else:
                log.warning("folytatási adat mentése sikertelen: %s", alert.message())
        elif isinstance(alert, lt.metadata_received_alert):
            log.info("metaadat megérkezett")
            self._refresh_job_meta()
            self._save_torrent_copy()
            self._save_resume()
        elif isinstance(alert, lt.torrent_finished_alert):
            self._on_finished()
        elif isinstance(alert, lt.torrent_checked_alert):
            log.info("fájlellenőrzés lefutott")
        elif isinstance(alert, (lt.torrent_error_alert, lt.file_error_alert)):
            self._on_lemezhiba(alert)
        elif isinstance(alert, lt.hash_failed_alert):
            # A libtorrent magától újratölti a hibás darabot; mi csak számoljuk.
            self._hash_hibak += 1
            # Rossz peernél ez sűrűn jöhet: ne öntsük tele vele a naplót.
            if self._hash_hibak <= 5 or self._hash_hibak % 25 == 0:
                log.warning(
                    "hibás darab érkezett (%s. alkalom), a program újratölti", self._hash_hibak
                )
        elif isinstance(alert, lt.fastresume_rejected_alert):
            log.warning("folytatási adat elutasítva: %s", alert.message())
        elif isinstance(alert, lt.session_stats_alert):
            ertek = dht_nodes_ertek(alert)
            if ertek is not None:
                self._dht_nodes = ertek
        elif isinstance(alert, lt.incoming_connection_alert):
            if self.port_allapot.bejovo_kapcsolat(str(alert.endpoint[0]), _tcp(alert)):
                log.info("kívülről TCP-kapcsolat érkezett: a bejövő port nyitva van")
        elif isinstance(alert, lt.listen_succeeded_alert):
            self.port_allapot.sajat_cim(str(alert.address))
            if _tcp(alert):
                self._port_megnyilt(int(alert.port), cim_rang(str(alert.address)))
        elif isinstance(alert, lt.listen_failed_alert):
            if _tcp(alert):
                uzenet = alert.message()
                log.warning("a bejövő port nem nyitható meg: %s", uzenet)
                # A végén áll a rendszer hibája, előtte csak technikai részletek.
                self.port_allapot.figyeles_sikertelen(
                    uzenet.rsplit("] ", 1)[-1], cim_rang(str(alert.address))
                )
        elif isinstance(alert, lt.portmap_alert):
            if alert.map_protocol == lt.portmap_protocol.tcp:
                mod = _atiranyitas_neve(alert)
                log.info("a router megnyitotta a portot (%s)", mod)
                self.port_allapot.atiranyitas_ok(mod)
        elif isinstance(alert, lt.portmap_error_alert):
            mod = _atiranyitas_neve(alert)
            log.info("portnyitás a routeren nem sikerült (%s): %s", mod, alert.message())
            self.port_allapot.atiranyitas_sikertelen(mod, alert.message())
        elif isinstance(alert, lt.state_changed_alert):
            log.debug("állapotváltás: %s", alert.message())

    def _port_megnyilt(self, port: int, rang: int) -> None:
        self.port_allapot.figyeles_ok(port, rang)
        beallitott = self.port_allapot.beallitott
        if rang and port not in (beallitott, self._jelzett_port):
            # A routeren kézzel megnyitott port ilyenkor hiába van nyitva.
            self._jelzett_port = port
            log.warning(
                "a beállított port (%s) foglalt, helyette a %s porton figyelek", beallitott, port
            )

    def _on_finished(self) -> None:
        if self.job is None or self.handle is None or self.recheck:
            return
        if self.job.get("state") == STATE_SEEDING:
            return  # már kész és ellenőrizve: megosztás közben nem ellenőrzünk újra
        self.job["verify_attempts"] = int(self.job.get("verify_attempts", 0)) + 1
        log.info("letöltés kész, a fájlok épségének ellenőrzése indul")
        self._ellenorzes_indit(OK_BEFEJEZES)

    def _ellenorzes_indit(self, ok: str) -> bool:
        """Teljes fájlellenőrzés indítása.

        A libtorrent minden darabot újraolvas és hasheléssel összeveti a
        torrenttel; ami hiányzik vagy sérült, azt utána újratölti. Szüneteltetett
        munkánál az ellenőrzés a folytatásig várat magára.
        """
        if self.job is None or self.handle is None or not self.handle.is_valid():
            return False
        if self.recheck:
            return True  # már fut egy ellenőrzés
        if not self.handle.status().has_metadata:
            # Friss magnet link: még azt sem tudjuk, milyen fájlok lesznek.
            self.job.pop("recheck_pending", None)
            log.info("a torrent adatai még nem érkeztek meg, nincs mit ellenőrizni")
            return True
        if not self._cel_elerheto():
            self._on_error(
                f"a célmappa nem érhető el ({self.job['save_path']}) – az ellenőrzés "
                "csatlakoztatás után indítható"
            )
            return False
        if self.job["state"] == STATE_PAUSED:
            self.job["recheck_pending"] = ok
            self._flush_job()
            log.info("az ellenőrzés (%s) a folytatáskor indul el", ok)
            return True
        self.job["state"] = STATE_VERIFYING
        self.job["recheck_reason"] = ok
        self.job["error"] = None
        self.job.pop("recheck_pending", None)
        self._flush_job()
        self._ellenorzes_kezdes(ok)
        return True

    def _ellenorzes_kezdes(self, ok: str) -> None:
        self.recheck = {"ok": ok, "kezdet": time.monotonic(), "latott": False}
        self._hibajelzok_torlese()
        self.handle.force_recheck()
        self.handle.resume()
        # A libtorrent sorban hajtja végre a kéréseket, így ez a lekérdezés már
        # az elindult ellenőrzést látja. Egy kis torrentnél a következő körre
        # véget is ér: e nélkül hiába várnánk rá, hogy elinduljon.
        self._ellenorzes_tart(self.handle.status())

    def _ellenorzes_elhalasztas(self) -> None:
        """A futó ellenőrzés eldobása; a Folytatáskor elölről indul."""
        self.job["recheck_pending"] = self.recheck["ok"]
        self.job.pop("recheck_reason", None)
        self.recheck = None

    def _hibajelzok_torlese(self) -> None:
        """A libtorrent saját hibaállapotának törlése, hogy a torrent újra tölthessen.

        Írási hibánál (tele lemez, írásvédett mappa, a fájlrendszernek túl nagy
        fájl) a libtorrent "csak feltöltés" módba teszi a torrentet, és abból
        magától nem jön ki. E nélkül a Folytatás után a munka "letöltés"
        feliratot mutatna, de soha többé nem töltene semmit.
        """
        with contextlib.suppress(Exception):
            self.handle.clear_error()
        with contextlib.suppress(Exception):
            self.handle.unset_flags(lt.torrent_flags.upload_mode)

    def _ellenorzes_figyeles(self) -> None:
        """Az ellenőrzés végét állapotlekérdezéssel követjük.

        A torrent_checked_alert megbízhatatlan időzítésű (a hozzáadáskori
        ellenőrzés alertje ugyanabban a csomagban érkezhet), ezért inkább azt
        figyeljük, mikor lép ki a torrent az ellenőrző állapotból.
        """
        if self.job is None or self.handle is None or not self.handle.is_valid():
            return
        ujra = self.recheck.get("ujra")
        if ujra is not None:
            if time.monotonic() >= ujra:
                self._ellenorzes_kezdes(self.recheck["ok"])
            return
        status = self.handle.status()
        if status.errc.value():
            self._ellenorzes_elakadt(status.errc.message())
            return
        if self._ellenorzes_tart(status):
            return
        if status.progress < 1.0 and not self._cel_elerheto():
            # Ellenőrzés közben tűnt el a célmappa: ami most "hiányzik", az a
            # leválasztott meghajtón van. Nem szabad újra letölteni.
            self._on_error(self._cel_hianyzik())
            return

        ok = self.recheck["ok"]
        self.recheck = None
        self.job.pop("recheck_reason", None)
        if status.progress >= 1.0:
            self._ellenorzes_rendben(ok)
        else:
            self._ellenorzes_hianyt_talalt(ok, status)

    def _ellenorzes_tart(self, status) -> bool:
        """Fut-e még az ellenőrzés (vagy épp csak most indul)."""
        if status.state in (
            lt.torrent_status.states.checking_files,
            lt.torrent_status.states.checking_resume_data,
            lt.torrent_status.states.allocating,
        ):
            self.recheck["latott"] = True
            return True
        return not self.recheck["latott"] and time.monotonic() - self.recheck["kezdet"] < 5

    def _ellenorzes_elakadt(self, uzenet: str) -> None:
        """Lemezhiba az ellenőrzés közben.

        A libtorrent ilyenkor leállítja a torrentet, az állapota viszont
        "ellenőrzés" marad: magára hagyva a munka örökre ott állna. Rövid szünet
        után újrapróbáljuk, és ha úgy sem megy, megállunk és szólunk.
        """
        if not self._cel_elerheto():
            self._on_error(self._cel_hianyzik())
            return
        self._hiba_javitasok += 1
        if self._hiba_javitasok > MAX_HIBA_JAVITAS:
            self._on_error(
                f"ismétlődő lemezhiba az ellenőrzés közben ({self._hiba_javitasok - 1}x), "
                f"a letöltés leállt: {uzenet}"
            )
            return
        log.warning(
            "lemezhiba az ellenőrzés közben (%d/%d): %s – %d mp múlva újrapróbálom",
            self._hiba_javitasok,
            MAX_HIBA_JAVITAS,
            uzenet,
            ELLENORZES_UJRA_MP,
        )
        self.recheck["ujra"] = time.monotonic() + ELLENORZES_UJRA_MP

    def _ellenorzes_rendben(self, ok: str) -> None:
        """Minden darab megvan és ép."""
        self._hiba_javitasok = 0
        self.job["verify_attempts"] = 0
        if ok == OK_BEFEJEZES or not self.job.get("completed_at"):
            log.info("az ellenőrzés sikeres, minden fájl ép")
            self._complete()
            return
        log.info("az ellenőrzés sikeres, a megosztás folytatódik")
        self.job["state"] = STATE_SEEDING
        self.job["error"] = None
        self._refresh_job_meta()
        self._flush_job()
        if self.handle is not None:
            self.handle.resume()

    def _ellenorzes_hianyt_talalt(self, ok: str, status) -> None:
        """Hiányzó vagy sérült adat: a hibás darabokat újratöltjük."""
        # A "wanted" mezők csak a letöltendő fájlokat számolják (ha egyszer
        # lesz fájlválasztás, akkor is jó marad).
        hianyzik = max(0, int(status.total_wanted) - int(status.total_wanted_done))
        if ok == OK_BEFEJEZES and int(self.job.get("verify_attempts", 0)) >= MAX_VERIFY_ATTEMPTS:
            self._on_error("az ellenőrzés ismételten hibás fájlokat talált, a letöltés leállt")
            return
        log.warning(
            "az ellenőrzés hiányzó/sérült adatot talált: %s (%.1f%% van meg) – újratöltés indul",
            _meret(hianyzik),
            status.progress * 100,
        )
        self.job["state"] = STATE_DOWNLOADING
        self.job["error"] = None
        # Már nem kész: enélkül egy szünet + folytatás "megosztás" állapotba
        # vinné, és az újratöltött részt sem ellenőriznénk a végén.
        self.job.pop("completed_at", None)
        self.job["repaired_bytes"] = int(self.job.get("repaired_bytes", 0)) + hianyzik
        self.job["repaired_at"] = time.time()
        self._refresh_job_meta()  # a mentett haladás is a lemez valóságát mutassa
        self._flush_job()
        if self.handle is not None:
            # Az ellenőrzés indítása után is érkezhet még hiba egy korábbi
            # írásról, ami újra "csak feltöltés" módba tette a torrentet.
            self._hibajelzok_torlese()
            self.handle.resume()

    def _on_error(self, message: str) -> None:
        """Végleges hiba: a munka megáll, a felhasználónak kell közbelépnie."""
        if self.job is None:
            return
        log.error("hiba: %s", message)
        # Előbb állítsuk meg a torrentet, és csak utána mentsünk: tele lemeznél
        # a mentés is elbukhat, a letöltésnek akkor is meg kell állnia.
        if self.handle is not None and self.handle.is_valid():
            self.handle.pause()
        if self.recheck:
            self._ellenorzes_elhalasztas()
        self.job["state"] = STATE_ERROR
        self.job["error"] = message
        self._flush_job()

    def _cel_elerheto(self) -> bool:
        """A célmappa a helyén van-e.

        Ha egy külső meghajtót leválasztottak (vagy Windowson megváltozott a
        betűjele), a mappa eltűnik. Ilyenkor nem szabad ellenőrizni és újratölteni:
        a program a régi útvonalra kezdene el letölteni, a meglévő adat pedig
        elérhetetlen marad. Inkább megállunk, és szólunk a felhasználónak.
        """
        return self.job is not None and Path(self.job["save_path"]).is_dir()

    def _cel_hianyzik(self) -> str:
        return (
            f"a célmappa nem érhető el ({self.job['save_path']}) – ha külső "
            "meghajtóról van szó, csatlakoztasd, majd nyomd meg a Folytatás gombot"
        )

    def _on_lemezhiba(self, alert) -> None:
        """Fájl- vagy tárolóhiba: ami menthető, azt ellenőrzéssel helyrehozzuk.

        Tele lemeznél vagy elérhetetlen mappánál nincs mit javítani (az
        újratöltés is ugyanabba a hibába futna), ilyenkor megállunk és szólunk.
        """
        uzenet = alert.message()
        if self.job is None or self.job["state"] == STATE_ERROR:
            # Már megálltunk. Ugyanarról a hibáról a libtorrent egyszerre akár
            # tucatnyi riasztást is küld; ezek nem indíthatják újra a munkát.
            log.debug("további lemezhiba a megállás után: %s", uzenet)
            return
        vegleges = self._javithatatlan(alert)
        if vegleges:
            self._on_error(vegleges)
            return
        if self.recheck:
            # Ugyanarról a hibáról a libtorrent több riasztást is küld (fájl- és
            # torrenthiba): a már futó javítást nem számoljuk újra.
            log.debug("lemezhiba a javítás közben: %s", uzenet)
            return
        self._hiba_javitasok += 1
        if self._hiba_javitasok > MAX_HIBA_JAVITAS:
            self._on_error(
                f"ismétlődő lemezhiba ({self._hiba_javitasok - 1}x), "
                f"a letöltés leállt: {uzenet}"
            )
            return
        log.warning(
            "lemezhiba (%d/%d): %s – ellenőrzés és az érintett rész újratöltése",
            self._hiba_javitasok,
            MAX_HIBA_JAVITAS,
            uzenet,
        )
        self.job["error"] = None
        self._ellenorzes_indit(OK_LEMEZHIBA)

    def _javithatatlan(self, alert) -> str | None:
        """Miért nem segítene az ellenőrzés és az újratöltés; None, ha segíthet."""
        if _hely_hiba(alert):
            return f"nincs elég szabad hely a lemezen: {alert.message()}"
        if _hibakod(alert) in NAGY_FAJL_KODOK:
            return (
                "a célmeghajtó fájlrendszere nem enged ekkora fájlt (FAT32-n 4 GB a határ), "
                f"másik célmappa kell: {alert.message()}"
            )
        if not self._cel_elerheto():
            return self._cel_hianyzik()
        if self.handle is None or not self.handle.status().has_metadata:
            # Nem a lemez a baj: metaadat nélkül még nincs is mit írni rá.
            return f"a torrent hibára futott: {alert.message()}"
        return None

    def _complete(self) -> None:
        if self.job is None or self.handle is None:  # pragma: no cover - védelem
            return
        status = self.handle.status()
        info = {
            "name": self.job.get("name") or status.name,
            "save_path": self.job["save_path"],
            "source": self.job["source"],
            "info_hash": self.job.get("info_hash"),
            "total_bytes": int(status.total_wanted),
            "finished_at": time.time(),
            "verified": True,
            # A fájllista a törléshez kell: a kész torrent már nincs a
            # session-ben, így a libtorrent nem tudná megmondani, mi a sajátja.
            "files": torrent_fajllista(self.handle),
        }
        self._last_info = info
        try:
            cfgmod.write_json(self.last_path, info)
        except OSError as exc:  # a letöltés ettől még kész
            log.warning("a kész letöltés adata nem menthető: %s", exc)

        if self.cfg["seed_after_complete"]:
            # A torrent a session-ben marad, és a munka is: így a felület
            # mutatja a megosztást, a démon nem lép ki tétlenség miatt, és
            # újraindítás után a mentett állapotból folytatódik a megosztás.
            self.job["state"] = STATE_SEEDING
            self.job["completed_at"] = info["finished_at"]
            self.job["progress"] = 1.0
            self.job["error"] = None
            self._flush_job()
            self._save_resume()
            log.info(
                "kész: %s -> %s (a megosztás folytatódik)", info["name"], info["save_path"]
            )
            return

        self.ses.remove_torrent(self.handle)
        self.handle = None
        self.job = None
        for stale in (self.resume_path, self.job_path, self.torrent_copy):
            with contextlib.suppress(OSError):
                stale.unlink()
        self._idle_since = time.monotonic()
        log.info("kész: %s -> %s (alapállapot)", info["name"], info["save_path"])

    # -------------------------------------------------------------- időzített

    def _periodic(self) -> None:
        now = time.monotonic()
        if self.job is not None and self.recheck:
            self._ellenorzes_figyeles()
        if self.job is not None:
            until = self.job.get("paused_until")
            if self.job["state"] == STATE_PAUSED and until and time.time() >= until:
                log.info("a szüneteltetés lejárt, folytatás")
                self._do_resume()
            if now - self._last_resume_save >= float(self.cfg["resume_save_interval"]):
                self._last_resume_save = now
                if self.job["state"] in (STATE_DOWNLOADING, STATE_VERIFYING, STATE_SEEDING):
                    self._save_resume(only_if_modified=True)
            if now - self._last_job_flush >= 10:
                self._refresh_job_meta()
                self._flush_job(durable=False)
        if self.job is not None and now - self._last_stats_keres >= STATISZTIKA_MP:
            self._last_stats_keres = now
            self.ses.post_session_stats()
        # Tétlenül nem tartjuk életben a folyamatot: ami dolga volt, azt a
        # lemezre mentette, és a felület újranyitásakor visszaáll.
        if self._tetlen():
            timeout = int(self.cfg["idle_timeout"])
            if timeout and now - self._idle_since >= timeout:
                log.info("nincs tennivaló %s másodperce, a démon kilép", timeout)
                self.running = False
        else:
            self._idle_since = now

    def _tetlen(self) -> bool:
        """Van-e most tennivalója a démonnak.

        Nem csak az alapállapot tétlen: a határozatlan időre szüneteltetett és
        a hibaállapotban álló munka mellett sem tölt és nem oszt meg semmit –
        ilyenkor is lejárhat a tétlenségi idő. Az *időzített* szünet viszont
        nem: annak a végén nekünk kell folytatnunk a letöltést.
        """
        if self.job is None:
            return True
        if self.recheck:
            return False
        allapot = self.job.get("state")
        if allapot == STATE_ERROR:
            return True
        return allapot == STATE_PAUSED and not self.job.get("paused_until")

    def _save_resume(self, blocking: bool = False, only_if_modified: bool = False) -> None:
        if self.handle is None or not self.handle.is_valid():
            return
        status = self.handle.status()
        if not status.has_metadata:
            return
        flags = lt.torrent_handle.save_info_dict | lt.torrent_handle.flush_disk_cache
        if only_if_modified:
            flags |= lt.torrent_handle.only_if_modified
        self._pending_resume_writes += 1
        self.handle.save_resume_data(flags)
        if blocking:
            deadline = time.monotonic() + 10
            while self._pending_resume_writes > 0 and time.monotonic() < deadline:
                self._process_alerts()
                time.sleep(0.05)

    def _save_torrent_copy(self) -> None:
        """A .torrent tartalmát elmentjük, hogy újraindítás után is meglegyen."""
        if self.handle is None or not self.handle.is_valid():
            return
        info = self.handle.torrent_file()
        if info is None:
            return
        trackerek: list[str] = []
        webseedek: list[str] = []
        with contextlib.suppress(Exception):  # a két lista csak kényelem
            trackerek = [t["url"] for t in self.handle.trackers() if t.get("url")]
            webseedek = list(self.handle.url_seeds())
        try:
            cfgmod.write_atomic(
                self.torrent_copy, torrent_fajl_bajtok(info, trackerek, webseedek)
            )
        except Exception:
            log.exception(".torrent másolat mentése sikertelen")

    def _refresh_job_meta(self) -> None:
        if self.job is None or self.handle is None or not self.handle.is_valid():
            return
        status = self.handle.status()
        if status.name:
            self.job["name"] = status.name
        self.job["info_hash"] = str(status.info_hashes.get_best())
        self.job["total_bytes"] = int(status.total_wanted)
        self.job["progress"] = float(status.progress)
        self.job["downloaded"] = int(status.total_done)

    def _job_ujjlenyomat(self) -> tuple:
        """Azok a mezők, amiktől érdemes újraírni az állapotfájlt."""
        job = self.job or {}
        return (
            job.get("state"),
            job.get("error"),
            round(float(job.get("progress") or 0.0), 4),
            job.get("paused_until"),
            job.get("recheck_reason"),
            job.get("recheck_pending"),
            job.get("repaired_bytes"),
            job.get("clean_shutdown"),
        )

    def _flush_job(self, durable: bool = True) -> None:
        """Az állapot lemezre írása.

        A rendszeres haladás-mentésnél (durable=False) elhagyjuk az fsync-et, és
        át is ugorjuk az írást, ha semmi lényeges nem változott: így a program
        nem terheli fölöslegesen a lemezt egy több órás letöltés alatt.
        """
        self._last_job_flush = time.monotonic()
        if self.job is None:
            return
        ujjlenyomat = self._job_ujjlenyomat()
        if not durable and ujjlenyomat == self._last_job_sig:
            return
        try:
            cfgmod.write_json(self.job_path, self.job, durable=durable)
        except OSError as exc:
            # Betelt vagy hibás rendszerlemez: ettől a démon nem állhat le (a
            # letöltés akár egy másik meghajtóra is mehet). A következő körben
            # újra megpróbáljuk.
            self._last_job_sig = ()
            if str(exc) != self._mentes_hiba:
                self._mentes_hiba = str(exc)
                log.error("a letöltés állapota nem menthető: %s", exc)
            return
        self._mentes_hiba = None
        self._last_job_sig = ujjlenyomat

    # -------------------------------------------------------------- parancsok

    def _accept(self, listener: socket.socket) -> None:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        with conn:
            try:
                request = recv_line(conn, timeout=5.0)
                if request is None:
                    return
                data = self._dispatch(request)
                send_line(conn, {"ok": True, "data": data})
            except Exception as exc:
                if isinstance(exc, ParancsHiba):
                    # A felhasználónak szóló válasz ("nincs aktív letöltés"),
                    # nem programhiba: nem kell hozzá hívási lánc a naplóba.
                    log.warning("a parancs nem teljesíthető: %s", exc)
                else:
                    log.exception("parancs hiba")
                with contextlib.suppress(OSError):
                    send_line(conn, {"ok": False, "error": str(exc)})

    def _parancsok(self) -> dict:
        """A parancsnevek és a hozzájuk tartozó eljárások (egyszer épül fel)."""
        if self._parancs_tabla is None:
            self._parancs_tabla = {
                "ping": self.cmd_ping,
                "status": lambda r: self.cmd_status(),
                "add": self.cmd_add,
                "pause": self.cmd_pause,
                "resume": self.cmd_resume,
                "cancel": self.cmd_cancel,
                "discard": self.cmd_discard,
                "clear_log": self.cmd_naplo_urites,
                "check": self.cmd_check,
                "shutdown": self.cmd_shutdown,
            }
        return self._parancs_tabla

    def cmd_ping(self, request: dict):
        return {"pid": os.getpid(), "version": lt.__version__, "port": self.port}

    def _dispatch(self, request: dict):
        if not tokens_match(self.token, request.get("token")):
            raise ParancsHiba("érvénytelen jelszó")
        command = request.get("command")
        handler = self._parancsok().get(command)
        if handler is None:
            raise ParancsHiba(f"ismeretlen parancs: {command}")
        return handler(request)

    def cmd_add(self, request: dict):
        megosztas = self.job is not None and self.job.get("state") == STATE_SEEDING
        if self.job is not None and not megosztas:
            raise ParancsHiba(
                "már fut egy letöltés (%s) – előbb fejezd be vagy szakítsd meg"
                % (self.job.get("name") or self.job["source"])
            )
        source = request["source"]
        source_type = request["source_type"]
        save_path = request["save_path"]
        nyers = _torrent_bajtok(request) if source_type == "file" else None
        _forras_ellenorzes(source, source_type, nyers)
        try:
            Path(save_path).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ParancsHiba(f"a célmappa nem hozható létre: {exc}") from exc
        if megosztas:
            # A kész torrent megosztása nem akadálya új letöltésnek: lezárjuk –
            # de csak most, amikor már tudjuk, hogy az új forrás használható.
            log.info("az előző letöltés megosztása véget ér: %s", self.job.get("name"))
            self.cmd_cancel({"delete_files": False})
        # Egy korábbi munkából maradt .torrent másolat nem keveredhet az új
        # letöltéshez (magnet linknél a másolatból indulnánk el!).
        for stale in (self.resume_path, self.torrent_copy):
            with contextlib.suppress(OSError):
                stale.unlink()
        if nyers is not None:
            # Az eredeti fájlt tartjuk meg, bájtra pontosan: egy nem tiszta
            # leállás után ebből indulunk, és a trackereken kívül a webes
            # források (url-list) és a v2-es ellenőrző összegek is kellenek.
            cfgmod.write_atomic(self.torrent_copy, nyers)
        self._hash_hibak = 0
        self._hiba_javitasok = 0
        job = {
            "source": source,
            "source_type": source_type,
            "save_path": str(Path(save_path).resolve()),
            "name": request.get("name") or "",
            "added_at": time.time(),
            "state": STATE_PAUSED if request.get("paused") else STATE_DOWNLOADING,
            "paused_until": None,
            "error": None,
            "verify_attempts": 0,
        }
        self.job = job
        try:
            self.handle = self.ses.add_torrent(self._build_atp(job, use_resume=False))
        except Exception:
            # Hibás torrent esetén ne maradjon "félig hozzáadott" munka, ami
            # minden további letöltést blokkolna.
            self.job = None
            self.handle = None
            for stale in (self.job_path, self.torrent_copy):
                with contextlib.suppress(OSError):
                    stale.unlink()
            raise
        self._refresh_job_meta()
        self._flush_job()
        log.info("új letöltés: %s -> %s", job.get("name") or source, job["save_path"])
        return self.cmd_status()

    def cmd_pause(self, request: dict):
        if self.job is None:
            raise ParancsHiba("nincs aktív letöltés")
        seconds = request.get("seconds")
        if self.recheck:
            # Futó ellenőrzés közben is szabad szüneteltetni. A félbehagyott
            # ellenőrzést nem szabad kiértékelni: a leállított torrent haladása
            # ilyenkor hiányosnak látszik, a program "sérült adatot" hinne, és
            # a szünetet felülírva magától újratöltésbe kezdene. Ezért az
            # ellenőrzést elhalasztjuk a folytatásig.
            self._ellenorzes_elhalasztas()
            log.info("a futó ellenőrzés a folytatáskor indul újra")
        self.job["state"] = STATE_PAUSED
        self.job["paused_until"] = time.time() + float(seconds) if seconds else None
        if self.handle is not None and self.handle.is_valid():
            self.handle.pause()
        self._save_resume()
        self._flush_job()
        log.info("szüneteltetve%s", f" {int(seconds)} másodpercre" if seconds else "")
        return self.cmd_status()

    def _do_resume(self) -> bool:
        """Folytatás. Hamis, ha nem lehet (a hibát ilyenkor beállítja).

        Kivételt szándékosan nem dob: az időzített szünet lejártakor a fő ciklus
        hívja, és egy kivétel ott a démont állítaná le.
        """
        if self.recheck:
            return True  # már dolgozik: az ellenőrzés végén magától folytatja
        if not self._cel_elerheto():
            self._on_error(
                f"a célmappa nem érhető el ({self.job['save_path']}) – csatlakoztasd "
                "a meghajtót, vagy szakítsd meg a letöltést"
            )
            return False
        # Ha a démon indulásakor a célmappa hiányzott (vagy a visszaállítás
        # elbukott), a torrent nincs a session-ben: most adjuk hozzá. Enélkül a
        # munka "letöltés" feliratot mutatna, de semmi nem történne.
        if self.handle is None or not self.handle.is_valid():
            # Ha teljes ellenőrzés vár ránk, a mentett folytatási adatban nem
            # bízunk (lásd _restore_job).
            teljes = self.job.get("recheck_pending") == OK_INDULAS
            if not self._torrent_hozzaadas(use_resume=not teljes):
                return False
        # A már befejezett letöltés megosztásba tér vissza, nem letöltésbe.
        self.job["state"] = STATE_SEEDING if self.job.get("completed_at") else STATE_DOWNLOADING
        self.job["paused_until"] = None
        self.job["error"] = None
        if self.handle is not None and self.handle.is_valid():
            self._hibajelzok_torlese()
            self.handle.resume()
        self._flush_job()
        varo = self.job.pop("recheck_pending", None)
        if varo:
            self._ellenorzes_indit(varo)
        return True

    def _uj_probalkozasok(self) -> None:
        """A felhasználó közbelépett a hiba után: a próbálkozások újra járnak."""
        if self.job["state"] == STATE_ERROR:
            self._hiba_javitasok = 0
            self.job["verify_attempts"] = 0

    def cmd_resume(self, request: dict):
        if self.job is None:
            raise ParancsHiba("nincs aktív letöltés")
        self._uj_probalkozasok()
        if not self._do_resume():
            raise ParancsHiba(self.job.get("error") or "a folytatás nem sikerült")
        log.info("letöltés folytatva")
        return self.cmd_status()

    def cmd_cancel(self, request: dict):
        if self.job is None:
            raise ParancsHiba("nincs aktív letöltés")
        delete_files = bool(request.get("delete_files"))
        name = self.job.get("name") or self.job["source"]
        save_path = self.job["save_path"]
        if delete_files and not self._cel_elerheto():
            # Ha most elengednénk a munkát, a leválasztott meghajtón ottmaradnának
            # a fájlok, és a program már nem tudná, mit kellene törölnie.
            raise ParancsHiba(
                f"a célmappa nem érhető el ({save_path}), ezért a fájlok most nem "
                "törölhetők – csatlakoztasd a meghajtót, vagy szakítsd meg a letöltést "
                "a fájlok törlése nélkül"
            )
        info_hash = self.job.get("info_hash")
        handle, self.handle = self.handle, None
        self.job = None
        self.recheck = None
        warning = None
        if handle is not None and handle.is_valid():
            # metaadat nélkül (pl. friss magnet) még nincs mit törölni a lemezről
            status = handle.status()
            had_files = status.has_metadata
            # A lemezen a torrent saját nevén szerepel (ez nem feltétlenül
            # ugyanaz, mint a munkába mentett név, pl. magnet "dn" mezője).
            nev_lemezen = status.name or name
            azonositok = status.info_hashes
            self.ses.remove_torrent(handle, lt.session.delete_files if delete_files else 0)
            if delete_files and had_files:
                warning = self._await_delete(azonositok)
                if warning is None:
                    # A libtorrent a fájlokat törli, az üresen maradt könyvtárat
                    # viszont otthagyja – azt magunk takarítjuk el.
                    torrent_konyvtar_takaritas(save_path, nev_lemezen)
        elif delete_files:
            # A torrent nincs a session-ben (a visszaállítása nem sikerült), így a
            # libtorrent sem tud törölni: a mentett .torrent alapján mi tesszük.
            warning = torrent_fajlok_torlese(save_path, name, self._masolat_fajllista())
        for stale in (self.resume_path, self.job_path, self.torrent_copy):
            with contextlib.suppress(OSError):
                stale.unlink()
        # Ha ugyanezt a torrentet zártuk le, a "legutóbb befejezett" bejegyzés
        # is elévült: ne kínáljuk fel törlésre a most megszűnt letöltést.
        if info_hash and self._last_info and self._last_info.get("info_hash") == info_hash:
            self._last_info = None
            self._last_takaritas()
        self._idle_since = time.monotonic()
        log.info("megszakítva: %s (fájlok törlése: %s)", name, delete_files)
        return {
            "cancelled": name,
            "files_deleted": delete_files and warning is None,
            "warning": warning,
        }

    def _masolat_fajllista(self) -> list[str]:
        """A mentett .torrent másolat fájllistája (üres, ha nem olvasható)."""
        try:
            return info_fajllista(lt.torrent_info(str(self.torrent_copy)))
        except Exception:
            return []

    def _await_delete(self, azonositok, timeout: float = 15.0) -> str | None:
        """Megvárja a törlés visszaigazolását; hiba esetén figyelmeztetést ad vissza."""
        deadline = time.monotonic() + timeout
        torles = (lt.torrent_deleted_alert, lt.torrent_delete_failed_alert)
        while time.monotonic() < deadline:
            uzenet = None
            kesz = False
            # A csomagot végig feldolgozzuk: a törlés visszaigazolása után más
            # üzenet (pl. a router portnyitása) is jöhet, azt sem dobhatjuk el.
            for alert in self.ses.pop_alerts():
                if not isinstance(alert, torles) or alert.info_hashes != azonositok:
                    self._alert_feldolgozas(alert)
                    continue
                kesz = True
                if isinstance(alert, lt.torrent_delete_failed_alert):
                    log.warning("a fájlok törlése nem sikerült: %s", alert.message())
                    uzenet = f"a fájlok törlése nem sikerült maradéktalanul: {alert.message()}"
            if kesz:
                return uzenet
            time.sleep(0.05)
        log.warning("a fájlok törlésének visszaigazolása időtúllépés")
        return "a fájlok törlésének visszaigazolása időtúllépéssel zárult"

    def cmd_discard(self, request: dict):
        """A befejezett letöltés elengedése – kérésre a fájljaival együtt.

        A kész torrent már nincs a session-ben (a program alapállapotba állt),
        ezért a libtorrent nem tudja törölni a fájljait: magunk tesszük meg.
        """
        if self.job is not None:
            raise ParancsHiba("van aktív letöltés – azt a megszakítás zárja le")
        info = self._last_info
        if not info:
            raise ParancsHiba("nincs befejezett letöltés")
        delete_files = bool(request.get("delete_files"))
        warning = None
        if delete_files:
            # Ha a célmappa nem érhető el, ez kivételt dob: a bejegyzés marad,
            # hogy a felhasználó a meghajtó csatlakoztatása után újra próbálja.
            warning = torrent_fajlok_torlese(
                info["save_path"], info.get("name") or "", info.get("files")
            )
        self._last_info = None
        self._last_takaritas()
        self._idle_since = time.monotonic()
        log.info("a kész letöltés elengedve: %s (fájlok törlése: %s)",
                 info.get("name"), delete_files)
        return {
            "cancelled": info.get("name"),
            "files_deleted": delete_files and warning is None,
            "warning": warning,
        }

    def cmd_naplo_urites(self, request: dict):
        """A naplófájl kiürítése úgy, hogy a futó démon utána is tudjon írni.

        A kezelőt előbb lezárjuk: Windowson a megnyitott fájlt nem lehet
        törölni. A forgatott másolatok (daemon.log.1, .2) is mennek.
        """
        naplo = self.home / cfgmod.LOG_NAME
        for handler in list(log.handlers):
            with contextlib.suppress(Exception):
                handler.close()
        log.handlers.clear()
        for ut in (naplo, *sorted(self.home.glob(cfgmod.LOG_NAME + ".*"))):
            with contextlib.suppress(OSError):
                ut.unlink()
        setup_logging(naplo, to_stderr=self.foreground)
        log.info("a naplót a felhasználó kiürítette")
        return {"cleared": True}

    def cmd_check(self, request: dict):
        """Fájlok ellenőrzése kérésre; a hiányzó/sérült részt újratölti."""
        if self.job is None:
            raise ParancsHiba("nincs aktív letöltés")
        self._uj_probalkozasok()
        if (self.handle is None or not self.handle.is_valid()) and self._cel_elerheto():
            # A torrent nincs a session-ben (pl. indításkor hiányzott a
            # célmappa): ellenőrzéshez előbb vissza kell állítani.
            self._torrent_hozzaadas()
        if (
            self.handle is not None
            and self.handle.is_valid()
            and not self.handle.status().has_metadata
        ):
            raise ParancsHiba("a torrent adatai még nem érkeztek meg, nincs mit ellenőrizni")
        if not self._ellenorzes_indit(OK_KERES):
            raise ParancsHiba(self.job.get("error") or "az ellenőrzés most nem indítható")
        log.info("ellenőrzés kérésre")
        return self.cmd_status()

    def cmd_shutdown(self, request: dict):
        self.running = False
        return {"stopping": True}

    def cmd_status(self):
        data = {
            "daemon": True,
            "pid": os.getpid(),
            "config": self.cfg,
            "last": self._last_info,
            "port": self.port_allapot.adat(),
            "job": None,
        }
        if self.job is None:
            return data
        job = dict(self.job)
        if self.handle is not None and self.handle.is_valid():
            st = self.handle.status()
            job.update(
                {
                    "name": st.name or job.get("name"),
                    "progress": float(st.progress),
                    "download_rate": int(st.download_payload_rate),
                    "upload_rate": int(st.upload_payload_rate),
                    "downloaded": int(st.total_done),
                    # Az összes eddigi feltöltés: a folytatási adattal együtt
                    # mentődik, így a démon újraindítása nem nullázza.
                    "uploaded": int(st.all_time_upload),
                    "total_bytes": int(st.total_wanted),
                    "peers": int(st.num_peers),
                    "seeds": int(st.num_seeds),
                    "lt_state": state_name(st),
                    "has_metadata": bool(st.has_metadata),
                    "num_pieces": int(st.num_pieces),
                }
            )
        job["hash_errors"] = self._hash_hibak
        job["disk_repairs"] = self._hiba_javitasok
        job["dht_nodes"] = self._dht_nodes
        data["job"] = job
        return data
