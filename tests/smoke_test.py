"""Végponttól végpontig működő füstteszt hálózat nélkül.

Amit ellenőriz:
  1. kész (már meglévő) fájlok esetén: hozzáadás -> ellenőrzés -> alapállapot
  2. szüneteltetés időzítéssel és automatikus folytatás
  3. megszakítás a fájlok törlésével
  4. összeomlás (SIGKILL) utáni folytatás a mentett állapotból

Futtatás:  python3 tests/smoke_test.py
"""

from __future__ import annotations

import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import libtorrent as lt

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from torrentdl import config as cfgmod  # noqa: E402
from torrentdl import lock as lock_modul  # noqa: E402
from torrentdl.format import kimenet_utf8  # noqa: E402

kimenet_utf8()

FAILURES = []


def run(home: Path, *args, check=True):
    env = dict(os.environ, TORRENTDL_HOME=str(home), PYTHONPATH=str(ROOT))
    proc = subprocess.run(
        [sys.executable, "-m", "torrentdl", *args],
        env=env,
        capture_output=True,
        # A gyerek UTF-8-cal ír (lásd kimenet_utf8); a text=True viszont a
        # rendszer kódlapjával olvasna vissza, ami Windowson elszáll.
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,  # a hibát mi magunk értékeljük ki
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"'{' '.join(args)}' hibára futott:\n{proc.stdout}\n{proc.stderr}"
            + naplo_reszlet(home)
        )
    return proc


def naplo_reszlet(home: Path, sorok: int = 25) -> str:
    """A démon naplójának vége – e nélkül egy indulási hiba okát nem látni."""
    naplo = home / "daemon.log"
    if not naplo.is_file():
        return "\n(nincs démonnapló)"
    vege = naplo.read_text(encoding="utf-8", errors="replace").splitlines()[-sorok:]
    return "\n--- a démon naplójának vége ---\n" + "\n".join(vege)


def torrent_fajlok(forras: Path):
    """A torrent fájllistája; a libtorrent 2.1 a régi file_storage utat elavultnak jelöli."""
    if hasattr(lt, "list_files"):
        return lt.list_files(str(forras))
    fs = lt.file_storage()  # pragma: no cover - libtorrent 2.0
    lt.add_files(fs, str(forras))
    return fs


def make_torrent(source_dir: Path, out: Path) -> Path:
    torrent = lt.create_torrent(torrent_fajlok(source_dir), piece_size=16 * 1024)
    torrent.set_creator("torrentdl smoke test")
    lt.set_piece_hashes(torrent, str(source_dir.parent))
    out.write_bytes(lt.bencode(torrent.generate()))
    return out


def make_payload(directory: Path, size: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(1234)
    (directory / "adat.bin").write_bytes(bytes(rnd.getrandbits(8) for _ in range(size)))
    (directory / "olvass.txt").write_text("torrentdl teszt\n", encoding="utf-8")


def status(home: Path) -> dict:
    # Ugyanazzal az olvasóval, amit a program használ: UTF-8, és elviseli, ha a
    # fájlt épp atomi cserével írják felül (Windowson ez hibát adhatna).
    return {
        "job": cfgmod.read_json(home / "job.json"),
        "last": cfgmod.read_json(home / "last.json"),
    }


def demon_allapot(home: Path) -> dict:
    """A futó démon élő állapota (a libtorrent adataival együtt)."""
    regi_home = os.environ.get("TORRENTDL_HOME")
    os.environ["TORRENTDL_HOME"] = str(home)
    try:
        from torrentdl import client

        return client.call("status")
    finally:
        if regi_home is None:
            os.environ.pop("TORRENTDL_HOME", None)
        else:
            os.environ["TORRENTDL_HOME"] = regi_home


def wait_for(predicate, timeout=60, interval=0.5, what="", home=None):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    # Az időtúllépés önmagában semmit nem árul el. Ha megkaptuk az
    # adatkönyvtárat, kiírjuk, milyen állapotban ragadt a munka, és mit írt
    # közben a démon – e nélkül egy másik rendszeren (pl. a CI Windows-ágán)
    # nem lehet kideríteni, mi történt.
    reszletek = ""
    if home is not None:
        job = status(home)["job"] or {}
        reszletek = (
            f"\n  a munka állapota: {job.get('state')!r}"
            f" (haladás: {job.get('progress')!r},"
            f" ellenőrzés oka: {job.get('recheck_reason')!r},"
            f" hiba: {job.get('error')!r})" + naplo_reszlet(home)
        )
    raise AssertionError(f"időtúllépés: {what}{reszletek}")


def check(name: str, fn):
    print(f"--- {name}")
    try:
        fn()
        print(f"    OK: {name}")
    except Exception as exc:
        FAILURES.append(name)
        print(f"    HIBA: {name}: {exc}")


class HamisHibakod:
    def __init__(self, ertek=0):
        self._ertek = ertek

    def value(self):
        return self._ertek


class HamisAlert:
    """A libtorrent hibariasztóit utánozza (érték + üzenet)."""

    def __init__(self, kod=0, uzenet=""):
        self.error = HamisHibakod(kod)
        self._uzenet = uzenet

    def message(self):
        return self._uzenet


def test_hibafelismeres():
    """A tele lemezt meg kell különböztetni a többi hibától."""
    import errno as errno_modul

    from torrentdl import engine

    tele_kod = 112 if os.name == "nt" else errno_modul.ENOSPC
    assert engine._hely_hiba(HamisAlert(tele_kod, "write failed"))
    assert engine._hely_hiba(HamisAlert(0, "No space left on device"))
    assert engine._hely_hiba(HamisAlert(0, "There is not enough space on the disk"))
    assert not engine._hely_hiba(HamisAlert(errno_modul.EACCES, "permission denied"))
    assert not engine._hely_hiba(HamisAlert(0, "file not found"))


class HamisSession:
    """Amit a fő ciklus időzített része kér a sessiontől."""

    def post_session_stats(self):
        pass

    def pop_alerts(self):
        return []


class HamisHash:
    def get_best(self):
        return "0" * 40


class HamisAllapot:
    """A torrent_handle.status() mezői, amiket a démon megkérdez."""

    def __init__(self):
        # Nem "ellenőrzés" állapot: a félbehagyott ellenőrzés kiértékelése
        # pont ilyenkor futna le a hibás változatban.
        self.state = lt.torrent_status.states.downloading
        self.progress = 0.5          # a leállított ellenőrzés hiányosnak látszik
        self.has_metadata = True     # enélkül nem lenne mit ellenőrizni
        self.errc = HamisHibakod()
        self.name = "teszt"
        self.info_hashes = HamisHash()
        self.total_wanted = 1000
        self.total_wanted_done = 500
        self.total_done = 500
        self.download_payload_rate = 0
        self.upload_payload_rate = 0
        self.all_time_upload = 0
        self.num_peers = 0
        self.num_seeds = 0
        self.num_pieces = 0


class HamisHandle:
    """Annyit tud, amennyit a szüneteltetés és a folytatás megkérdez tőle."""

    def __init__(self):
        self.hivasok = []

    def is_valid(self):
        return True

    def status(self):
        return HamisAllapot()

    def __getattr__(self, nev):
        def naplozo(*_a, **_kw):
            self.hivasok.append(nev)

        return naplozo


def test_idotartam():
    """A szünet hossza: egység nélkül perc, szóközzel tagolva is; nulla nem lehet."""
    from torrentdl.format import parse_duration

    assert parse_duration("30") == 1800
    assert parse_duration("45s") == 45
    assert parse_duration("1h30m") == 5400
    assert parse_duration("1h 30m") == 5400
    assert parse_duration(" 2H ") == 7200
    for rossz in ("", "abc", "10x", "0", "0s", "1h-5m"):
        try:
            parse_duration(rossz)
        except ValueError:
            continue
        raise AssertionError(f"el kellett volna utasítani: {rossz!r}")


def test_beallitas_ellenorzes():
    """Hibás beállítás nem akaszthatja meg a démon indulását."""
    regi_home = os.environ.get("TORRENTDL_HOME")
    munka = Path(tempfile.mkdtemp(prefix="torrentdl-cfg-"))
    os.environ["TORRENTDL_HOME"] = str(munka)
    try:
        assert cfgmod.coerce("listen_port", " 6881 ") == 6881
        assert cfgmod.coerce("encryption", "Forced") == "forced"
        assert cfgmod.coerce("enable_dht", "nem") is False
        for kulcs, ertek in (
            ("listen_port", "0"),
            ("listen_port", "70000"),
            ("listen_port", "abc"),
            ("max_download_rate", "-1"),
            ("encryption", "valami"),
            ("enable_dht", "talán"),
        ):
            try:
                cfgmod.coerce(kulcs, ertek)
            except ValueError:
                continue
            raise AssertionError(f"el kellett volna utasítani: {kulcs}={ertek}")

        # Kézzel elrontott config.json: a rossz értékek helyett alapérték jár.
        (munka / cfgmod.CONFIG_NAME).write_text(
            '{"listen_port": "hatezer", "enable_dht": "igen", "encryption": "rot13",'
            ' "max_connections": 50, "max_upload_rate": true, "ismeretlen": 1}',
            encoding="utf-8",
        )
        cfg = cfgmod.load_config()
        alap = cfgmod.DEFAULT_CONFIG
        assert cfg["listen_port"] == alap["listen_port"], cfg
        assert cfg["enable_dht"] == alap["enable_dht"], cfg
        assert cfg["encryption"] == alap["encryption"], cfg
        assert cfg["max_upload_rate"] == alap["max_upload_rate"], cfg
        assert cfg["max_connections"] == 50, cfg
        assert "ismeretlen" not in cfg, cfg
        (munka / cfgmod.CONFIG_NAME).write_text("[1, 2]", encoding="utf-8")
        assert cfgmod.load_config() == alap
    finally:
        if regi_home is None:
            os.environ.pop("TORRENTDL_HOME", None)
        else:
            os.environ["TORRENTDL_HOME"] = regi_home
        shutil.rmtree(munka, ignore_errors=True)


def test_torrent_masolat():
    """A mentett .torrent másolat ugyanazt a torrentet írja le (azonosító, fájlok)."""
    from torrentdl import engine

    munka = Path(tempfile.mkdtemp(prefix="torrentdl-masolat-"))
    try:
        src = munka / "adat" / "csomag"
        make_payload(src, 50_000)
        eredeti = lt.torrent_info(str(make_torrent(src, munka / "a.torrent")))
        bajtok = engine.torrent_fajl_bajtok(eredeti, ["udp://tracker.example:1337"])
        masolat = lt.torrent_info(lt.bdecode(bajtok))
        assert masolat.info_hashes().get_best() == eredeti.info_hashes().get_best()
        assert masolat.name() == eredeti.name()
        assert lt.bdecode(bajtok)[b"announce"] == b"udp://tracker.example:1337"

        class Fogo:
            def torrent_file(self):
                return eredeti

        fajlok = sorted(engine.torrent_fajllista(Fogo()))
        assert fajlok == sorted(
            str(Path("csomag") / nev) for nev in ("adat.bin", "olvass.txt")
        ), fajlok

        class Valasz:
            def __init__(self, uzenet):
                self._u = uzenet

            def message(self):
                return self._u

        nem_valt = "x: resume data was not generated: fastresume not modified since last save"
        assert engine._nem_valtozott(Valasz(nem_valt))
        assert not engine._nem_valtozott(Valasz("x: resume data was not generated: disk error"))
    finally:
        shutil.rmtree(munka, ignore_errors=True)


def test_port_jelzo():
    """A "Port nyitva?" jelző csak megerősített nyitott portra zöld."""
    from torrentdl import engine
    from torrentdl.format import port_leiras

    def leiras(port):
        return port_leiras({"daemon": True, "port": port.adat()})

    port = engine.PortAllapot(6881)
    assert leiras(port) == (False, "indul…")
    port.figyeles_sikertelen("address in use")
    nyitva, szoveg = leiras(port)
    assert not nyitva and "address in use" in szoveg, szoveg

    port = engine.PortAllapot(6881)
    port.figyeles_ok()
    port.figyeles_sikertelen("IPv6 nem elérhető")  # a másik címcsalád hibája nem számít
    nyitva, szoveg = leiras(port)
    assert not nyitva and "nincs megerősítve" in szoveg, szoveg

    # A router visszaigazolása biztató, de szolgáltatói címfordítás mögött kevés.
    port.atiranyitas_ok("UPnP")
    nyitva, szoveg = leiras(port)
    assert not nyitva and "a router megnyitotta (UPnP)" in szoveg, szoveg
    port.atiranyitas_sikertelen("UPnP", "a router elutasította")
    nyitva, szoveg = leiras(port)
    assert not nyitva and "router nem nyitotta meg" in szoveg, szoveg

    # UDP-n az is bejut, akit a programunk már megszólított: nem bizonyíték.
    # Az otthoni hálózatból jövő sem az: a routeren át sem ment.
    port.sajat_cim("2a02:ab88:1:2::10")
    assert not port.bejovo_kapcsolat("8.8.8.8", tcp=False)
    for otthoni in ("192.168.1.20", "127.0.0.1", "fe80::1%eth0", "::ffff:10.0.0.3",
                    "100.64.3.4", "2a02:ab88:1:2::77", "nem cím"):
        assert not port.bejovo_kapcsolat(otthoni, tcp=True), otthoni
    nyitva, szoveg = leiras(port)
    assert not nyitva and "csak UDP-kapcsolat" in szoveg, szoveg

    # Az internetről jött TCP-kapcsolathoz viszont tényleg nyitott port kell.
    for cim in ("8.8.8.8", "::ffff:8.8.8.8", "2a02:ab88:1:3::77"):
        masik = engine.PortAllapot(6881)
        masik.figyeles_ok()
        masik.sajat_cim("2a02:ab88:1:2::10")
        assert masik.bejovo_kapcsolat(cim, tcp=True), cim
        assert not masik.bejovo_kapcsolat(cim, tcp=True), "csak az első számít újnak"
        assert leiras(masik) == (True, "nyitva (kívülről TCP-kapcsolat érkezett)")

    # Ha a beállított port foglalt, a libtorrent másikat nyit: ezt mondjuk is meg.
    port = engine.PortAllapot(6881)
    # Csatolónként más is lehet: a kívülről elérhető IPv4-es cím a mérvadó.
    for cim, hol in (("127.0.0.1", 6887), ("fe80::1%eth0", 6885), ("192.168.1.5", 6882),
                     ("::1", 6888), ("2001:db8::1", 6885)):
        port.figyeles_ok(hol, engine.cim_rang(cim))
    assert port.adat()["port"] == 6882, port.adat()
    _nyitva, szoveg = leiras(port)
    assert "6881 port foglalt" in szoveg and "6882" in szoveg, szoveg

    # Windowson a kizárólagosan foglalt port csak IPv4-en nem nyílik meg. Az
    # IPv6-os siker ezt nem fedheti el, akármelyik jelzés jön is előbb.
    v4, v6, sajat = (engine.cim_rang(c) for c in ("192.168.1.5", "fe80::1", "127.0.0.1"))
    for sorrend in (True, False):
        port = engine.PortAllapot(6881)
        if sorrend:
            port.figyeles_ok(6881, v6)
        port.figyeles_sikertelen("hozzáférés megtagadva", v4)
        port.figyeles_ok(6881, sajat)
        port.figyeles_ok(6881, v6)
        port.atiranyitas_ok("UPnP")  # a routeren hiába van nyitva
        assert not port.figyel and not port.adat()["nyitva"], port.adat()
        nyitva, szoveg = leiras(port)
        assert not nyitva and "6881" in szoveg and "megtagadva" in szoveg, szoveg
        port.figyeles_ok(6882, v4)  # később mégis lett portunk
        assert port.figyel and port.adat()["port"] == 6882, port.adat()
        port.figyeles_sikertelen("nincs IPv6", v6)
        assert port.figyel, port.adat()

    assert port_leiras({"daemon": False}) == (False, "a háttérdémon nem fut")

    from types import SimpleNamespace

    statisztika = SimpleNamespace(values={engine.DHT_NODES_METRIKA: 7})
    assert engine.dht_nodes_ertek(statisztika) == 7


def test_forras_meret_hatar():
    """Túl nagy fájl nem mehet át a vezérlőcsatornán: előbb derüljön ki."""
    from torrentdl import client

    munka = Path(tempfile.mkdtemp(prefix="torrentdl-forras-"))
    try:
        nagy = munka / "nagy.torrent"
        with nagy.open("wb") as fh:
            fh.write(b"d")
            fh.truncate(client.MAX_TORRENT_BYTES + 1)
        try:
            client.load_source(str(nagy))
            raise AssertionError("a túl nagy fájlt el kellett volna utasítani")
        except client.SourceError as exc:
            assert "túl nagy" in str(exc), exc

        kicsi = munka / "kicsi.torrent"
        kicsi.write_bytes(b"d3:foo3:bare")
        assert client.load_source(str(kicsi))["source_type"] == "file"
    finally:
        shutil.rmtree(munka, ignore_errors=True)


def test_zar_eszlelese():
    """A leálló démon zárát észre kell venni, különben az újraindítás elbukik.

    A démon a vezérlőcsatornát a mentések ELŐTT zárja be, a zárat viszont csak
    utánuk engedi el. Ha a leállítás csak a pingig vár, egy azonnal induló új
    példány a zárba ütközik és rögtön kilép ("nem sikerült elindítani a
    háttérdémont"). Ezt a köztes állapotot kell látnia a programnak.
    """
    munka = Path(tempfile.mkdtemp(prefix="torrentdl-zar-"))
    try:
        zarfajl = munka / "daemon.lock"
        assert not lock_modul.tartja_meg_valaki(zarfajl), "zárfájl nélkül nincs mit tartani"

        zar = lock_modul.SingleInstanceLock(zarfajl)
        assert zar.acquire(), "a zárat meg kellett volna kapni"
        assert lock_modul.read_pid(zarfajl) == os.getpid()
        assert lock_modul.tartja_meg_valaki(zarfajl), "a tartott zárat észre kell venni"
        zar.release()
        assert not lock_modul.tartja_meg_valaki(zarfajl), "elengedés után szabad a zár"

        # Összeomlás után ottmaradt zárfájl: a folyamat már nem él.
        halott = munka / "halott.lock"
        halott.write_text("999999999\n", encoding="utf-8")
        assert not lock_modul.pid_alive(999_999_999)
        assert not lock_modul.tartja_meg_valaki(halott), "a hátrahagyott zárfájl ne blokkoljon"
    finally:
        shutil.rmtree(munka, ignore_errors=True)


def test_szunet_ellenorzes_kozben():
    """Ellenőrzés közben megnyomott Szünet: a szünetnek meg kell maradnia.

    Korábban a félbehagyott ellenőrzést a program kiértékelte. A leállított
    torrent haladása hiányosnak látszik, ezért "sérült adatot" hitt, a
    szünetet felülírva letöltésre váltott, és magától újraindult.
    """
    from torrentdl import engine

    munka = Path(tempfile.mkdtemp(prefix="torrentdl-szunet-"))
    regi_home = os.environ.get("TORRENTDL_HOME")
    os.environ["TORRENTDL_HOME"] = str(munka / "home")
    try:
        cel = munka / "cel"
        cel.mkdir()
        daemon = engine.Daemon.__new__(engine.Daemon)  # session és zár nélkül
        engine.Daemon.__init__(daemon)
        daemon.handle = HamisHandle()
        daemon.ses = HamisSession()
        daemon.job = {
            "source": "teszt",
            "source_type": "file",
            "save_path": str(cel),
            "state": engine.STATE_VERIFYING,
            "recheck_reason": engine.OK_KERES,
            "paused_until": None,
        }
        daemon.recheck = {"ok": engine.OK_KERES, "kezdet": time.monotonic(), "latott": True}

        daemon.cmd_pause({})
        assert daemon.job["state"] == engine.STATE_PAUSED, daemon.job["state"]
        assert daemon.recheck is None, "a szünet után nem maradhat futó ellenőrzés"
        assert daemon.job.get("recheck_pending") == engine.OK_KERES

        # A fő ciklus időzített hívása nem írhatja felül a szünetet.
        daemon._periodic()
        assert daemon.job["state"] == engine.STATE_PAUSED, (
            f"a szünetet felülírta az ellenőrzés kiértékelése: {daemon.job['state']}"
        )

        # Folytatáskor viszont az elhalasztott ellenőrzés induljon el.
        daemon._do_resume()
        assert daemon.job["state"] == engine.STATE_VERIFYING, daemon.job["state"]
        assert daemon.recheck is not None, "a folytatás nem indította újra az ellenőrzést"
        assert "force_recheck" in daemon.handle.hivasok
    finally:
        if regi_home is None:
            os.environ.pop("TORRENTDL_HOME", None)
        else:
            os.environ["TORRENTDL_HOME"] = regi_home
        shutil.rmtree(munka, ignore_errors=True)


def test_torles_takaritas():
    """A törlés a torrent könyvtárát is elviszi, de csak ha tényleg üres."""
    from torrentdl import engine

    munka = Path(tempfile.mkdtemp(prefix="torrentdl-torles-"))
    try:
        cel = munka / "cel"
        (cel / "csomag" / "mely").mkdir(parents=True)
        (cel / "csomag" / "adat.bin").write_bytes(b"x")

        # A célmappán kívülre mutató nevet nem fogadunk el (magnet "dn" mezője
        # a felhasználótól jön, az útvonal-trükköt itt kell megállítani).
        assert engine.torrent_celpont(cel, "../kifele") is None
        assert engine.torrent_celpont(cel, "") is None
        assert engine.torrent_celpont(cel, "csomag") == cel / "csomag"

        # Amíg maradt fájl a könyvtárban, nem nyúlunk hozzá.
        engine.torrent_konyvtar_takaritas(cel, "csomag")
        assert (cel / "csomag").is_dir(), "a nem üres könyvtárat nem szabad törölni"

        # A libtorrent a fájlokat törli; az üres könyvtárat mi takarítjuk el.
        (cel / "csomag" / "adat.bin").unlink()
        engine.torrent_konyvtar_takaritas(cel, "csomag")
        assert not (cel / "csomag").exists(), "az üres könyvtár nem törlődött"

        # A kész (session-ből kivett) letöltés fájljait magunk töröljük – de
        # könyvtárat csak a befejezéskor mentett fájllista alapján, hogy a
        # felhasználó ottani saját fájljai ne essenek áldozatul.
        (cel / "film").mkdir()
        (cel / "film" / "film.mkv").write_bytes(b"x")
        assert engine.torrent_fajlok_torlese(cel, "film") is not None
        assert (cel / "film").is_dir(), "fájllista nélkül nem törlünk könyvtárat"
        assert engine.torrent_fajlok_torlese(cel, "film", ["film/film.mkv"]) is None
        assert not (cel / "film").exists(), "a kész letöltés könyvtára megmaradt"
        (cel / "egy.bin").write_bytes(b"x")
        assert engine.torrent_fajlok_torlese(cel, "egy.bin") is None
        assert not (cel / "egy.bin").exists()
        # Ami már nincs meg, arra nem panaszkodunk; a rossz névre igen.
        assert engine.torrent_fajlok_torlese(cel, "nincs.bin") is None
        assert engine.torrent_fajlok_torlese(cel, "../kifele") is not None

        # Fájllistával csak a torrent saját fájljait törli: ami más van a
        # mappában, az marad (és akkor a mappa is).
        (cel / "sorozat" / "extra").mkdir(parents=True)
        (cel / "sorozat" / "1.mkv").write_bytes(b"x")
        (cel / "sorozat" / "2.mkv").write_bytes(b"x")
        (cel / "sorozat" / "sajat.txt").write_text("a felhasználó fájlja")
        lista = ["sorozat/1.mkv", "sorozat/2.mkv"]
        assert engine.torrent_fajlok_torlese(cel, "sorozat", lista) is None
        assert not (cel / "sorozat" / "1.mkv").exists()
        assert (cel / "sorozat" / "sajat.txt").exists(), "idegen fájlt nem törlünk"
        assert (cel / "sorozat").is_dir(), "a mappa nem üres, maradnia kell"
        (cel / "sorozat" / "sajat.txt").unlink()
        engine.torrent_konyvtar_takaritas(cel, "sorozat")
        assert not (cel / "sorozat").exists()

        # A célmappán kívülre mutató fájllistára nem törlünk semmit.
        (cel / "megvan.bin").write_bytes(b"x")
        assert engine.torrent_fajlok_torlese(cel, "x", ["../kifele.bin"]) is not None
        assert (cel / "megvan.bin").exists()

        # Elérhetetlen célmappa: kivétel, hogy a bejegyzés megmaradjon.
        try:
            engine.torrent_fajlok_torlese(munka / "nincs-ilyen-mappa", "x", ["a.bin"])
        except ValueError:
            pass
        else:
            raise AssertionError("az elérhetetlen célmappát jelezni kell")

        # A gyökérmappát a fájllistából olvassuk ki (ha egyértelmű).
        assert engine.torrent_gyokermappa(["film/a.mkv", "film/b.mkv"], "más") == "film"
        assert engine.torrent_gyokermappa(["egy.mkv"], "egy.mkv") == "egy.mkv"
    finally:
        shutil.rmtree(munka, ignore_errors=True)


def test_letoltes_mappa():
    """Alapértelmezett célmappa: Windowson a Letöltések, máshol a home."""
    assert cfgmod.letoltes_mappa(windows=False) == Path.home()
    van = cfgmod.letoltes_mappa(windows=True, kereso=lambda: str(Path.home()))
    assert van == Path.home(), van
    # Ha a Windows nem adja meg (vagy rossz utat ad), a tartalék a home.
    assert cfgmod.letoltes_mappa(windows=True, kereso=lambda: None) in (
        Path.home(),
        Path.home() / "Downloads",
    )


def test_folyamat_inditas():
    """A háttérdémon indítási módja Windowson (konzolablak nélkül)."""
    from torrentdl import client

    # 1) Melyik Pythonnal induljon a démon?
    #
    # A .venv Scripts mappájában lévő pythonw.exe csak egy átirányító, ami az
    # alaptelepítés Pythonját indítja - a 3.13.0-ig a KONZOLOS python.exe-t
    # (CPython gh-126084). Ezért az alaptelepítés valódi pythonw.exe-jét
    # keressük: elsőként a sys._base_executable mellett.
    ut, valodi = client.daemon_python(
        windows=True,
        futo="/v/Scripts/python.exe",
        alap="/py313/python.exe",
        letezik=lambda p: True,
        olvaso=lambda p: "",
    )
    assert (ut, valodi) == (str(Path("/py313/pythonw.exe")), True), (ut, valodi)

    # Ha az nincs meg, a .venv pyvenv.cfg "home" sora mondja meg, hol keressük.
    ut, valodi = client.daemon_python(
        windows=True,
        futo="/v/Scripts/python.exe",
        alap="",
        letezik=lambda p: "py313" in str(p),
        olvaso=lambda p: "home = /py313\nversion = 3.13.0\n",
    )
    assert (ut, valodi) == (str(Path("/py313/pythonw.exe")), True), (ut, valodi)
    assert client.venv_alap_mappa("/v", lambda p: "home = /py313\n") == "/py313"
    assert client.venv_alap_mappa("/v", lambda p: "") is None

    # Ha az alaptelepítés sehogy sem érhető el, marad a .venv pythonw.exe-je -
    # de ez lehet a hibás átirányító, ezért nem "valódi".
    ut, valodi = client.daemon_python(
        windows=True, futo="/v/Scripts/python.exe", alap="", letezik=lambda p: True,
        olvaso=lambda p: "",
    )
    assert (ut, valodi) == (str(Path("/v/Scripts/pythonw.exe")), False), (ut, valodi)

    # Ha pythonw.exe sincs, a most futó Python marad (változatlan szövegként).
    ut, valodi = client.daemon_python(
        windows=True, futo="/v/Scripts/python.exe", alap="", letezik=lambda p: False,
        olvaso=lambda p: "",
    )
    assert (ut, valodi) == ("/v/Scripts/python.exe", False), (ut, valodi)

    # Windowson kívül nincs mit keresni.
    assert client.daemon_python(windows=False, futo="/x/python3") == ("/x/python3", False)

    # 2) Milyen jelzőkkel induljon?
    #
    # Valódi grafikus pythonw.exe: leválasztva, hogy se örökölt, se új konzol
    # ne legyen. A CREATE_NO_WINDOW-t a Windows úgyis eldobná mellette (és
    # grafikus programra amúgy sem vonatkozik).
    jelzok = client.indito_jelzok(windows=True, valodi_pythonw=True)
    assert jelzok & client.DETACHED_PROCESS, hex(jelzok)
    assert not jelzok & client.CREATE_NO_WINDOW, hex(jelzok)
    # Ctrl+C egy konzolban ne állítsa le a háttérben futó démont.
    assert jelzok & client.CREATE_NEW_PROCESS_GROUP, hex(jelzok)

    # Konzolos Python (vagy átirányító): NEM szabad leválasztani. A leválasztott
    # szülőből induló konzolos program vadonatúj, LÁTHATÓ konzolablakot kapna;
    # az ablak nélküli konzolt viszont a gyermekei is öröklik.
    tartalek = client.indito_jelzok(windows=True, valodi_pythonw=False)
    assert tartalek == client.CREATE_NO_WINDOW, hex(tartalek)

    assert client.indito_jelzok(windows=False) == 0, client.indito_jelzok(windows=False)

    # 3) A démon lássa a program fájljait és a .venv csomagjait (libtorrent):
    # az alaptelepítés Pythonja magától nem tud a virtuális környezetről.
    env = client.daemon_kornyezet({"PYTHONPATH": "/regi"}, ["/v/Lib/site-packages"], "/projekt")
    assert env["PYTHONPATH"].split(os.pathsep) == [
        "/projekt",
        "/v/Lib/site-packages",
        "/regi",
    ], env["PYTHONPATH"]
    ures = client.daemon_kornyezet({}, ["/v/Lib/site-packages"], "/projekt")
    assert ures["PYTHONPATH"].split(os.pathsep) == ["/projekt", "/v/Lib/site-packages"], ures


def test_session_statisztika():
    """A DHT-számláló kiolvasása a session statisztikából.

    A régi session.status() elavult; helyette a post_session_stats() +
    session_stats_alert utat használjuk. Ez a teszt azt őrzi, hogy a metrika
    neve és a mezők elérése a telepített libtorrenttel is működik (egy
    verzióváltás különben csendben nullázná a kijelzett DHT-node számot).
    """
    from torrentdl import engine

    assert engine.DHT_NODES_INDEX >= 0, "nincs meg a dht.dht_nodes metrika"
    ses = lt.session(
        {
            "alert_mask": lt.alert_category.stats,
            "enable_dht": False,
            "listen_interfaces": "127.0.0.1:0",
        }
    )
    try:
        ses.post_session_stats()
        hatarido = time.time() + 10
        while time.time() < hatarido:
            for alert in ses.pop_alerts():
                if isinstance(alert, lt.session_stats_alert):
                    ertek = engine.dht_nodes_ertek(alert)
                    assert isinstance(ertek, int) and ertek >= 0, ertek
                    return
            time.sleep(0.05)
        raise AssertionError("nem érkezett session_stats_alert")
    finally:
        del ses


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="torrentdl-test-"))
    home = work / "home"
    home.mkdir()
    check("hibafelismerés (tele lemez vagy más hiba)", test_hibafelismeres)
    check("session statisztika (DHT-számláló)", test_session_statisztika)
    check("folyamatindítás konzolablak nélkül", test_folyamat_inditas)
    check("törléskor a torrent könyvtára is megy", test_torles_takaritas)
    check("alapértelmezett célmappa", test_letoltes_mappa)
    check("szüneteltetés ellenőrzés közben", test_szunet_ellenorzes_kozben)
    check("forrás méretkorlátja", test_forras_meret_hatar)
    check("egypéldány-zár észlelése", test_zar_eszlelese)
    check("szünet hossza (időtartam)", test_idotartam)
    check("beállítások ellenőrzése", test_beallitas_ellenorzes)
    check("a .torrent másolat és a fájllista", test_torrent_masolat)
    check("a \"Port nyitva?\" jelző", test_port_jelzo)
    port = random.randint(20000, 40000)
    run(home, "config", "--set", f"listen_port={port}", "--set", "idle_timeout=30")

    # -------------------------------------------------- 1. kész letöltés
    def test_complete():
        src = work / "kesz" / "csomag"
        make_payload(src, 300_000)
        torrent = make_torrent(src, work / "kesz.torrent")
        dest = work / "cel-kesz"
        dest.mkdir()
        shutil.copytree(src, dest / src.name)  # a fájlok már megvannak: ellenőrzés kell csak
        out = run(home, "add", str(torrent), "-d", str(dest))
        assert "Letöltés hozzáadva" in out.stdout, out.stdout
        wait_for(
            lambda: status(home)["job"] is None and status(home)["last"] is not None,
            timeout=60,
            what="a letöltés befejeződése és alapállapotba állás",
            home=home,
        )
        last = status(home)["last"]
        assert last["verified"] is True, last
        # A démon a bejövő portot is jelenti (a "Port nyitva?" jelzőhöz).
        port = demon_allapot(home)["port"]
        assert port["figyel"] is True, port
        assert "Port:" in run(home, "status").stdout
        assert last["name"] == "csomag", last
        assert (dest / "csomag" / "adat.bin").exists()
        text = run(home, "status").stdout
        assert "Nincs aktív letöltés" in text, text
        assert "Utoljára befejezve" in text, text

        # A kész letöltés adata a démonnal együtt jár le: a program
        # újranyitásakor ne a régi, kész torrent fogadjon.
        run(home, "daemon", "stop")
        assert not (home / "last.json").exists(), "a kész letöltés adata megmaradt"
        text = run(home, "status").stdout
        assert "Utoljára befejezve" not in text, text
        assert "Nincs aktív letöltés" in text, text

    check("kész fájlok: ellenőrzés után alapállapot", test_complete)

    # -------------------------------------------------- 2. szünet + folytatás
    def test_pause_resume():
        src = work / "fut" / "nagy"
        make_payload(src, 400_000)
        torrent = make_torrent(src, work / "fut.torrent")
        dest = work / "cel-fut"
        run(home, "add", str(torrent), "-d", str(dest))
        wait_for(lambda: status(home)["job"] is not None, what="a letöltés megjelenése", home=home)
        run(home, "pause", "--for", "5s")
        assert status(home)["job"]["state"] == "paused"
        assert status(home)["job"]["paused_until"] is not None
        wait_for(
            lambda: status(home)["job"]["state"] == "downloading",
            timeout=30,
            what="automatikus folytatás a szünet lejártakor",
            home=home,
        )
        run(home, "pause")
        assert status(home)["job"]["state"] == "paused"
        run(home, "resume")
        assert status(home)["job"]["state"] == "downloading"

    check("szüneteltetés időzítéssel és folytatás", test_pause_resume)

    # ------------------------------ 2b. tétlen démon kilép (szüneteltetve is)
    def test_tetlen_kilepes():
        """Szüneteltetve nincs mit tennie: a tétlenségi idő után kilép.

        Az időzített szünet a kivétel – azt meg kell várnia, hogy a végén
        folytathassa; ezt a fenti teszt őrzi.
        """
        run(home, "config", "--set", "idle_timeout=5")
        run(home, "daemon", "stop")  # az új beállítás induláskor lép életbe
        run(home, "daemon", "start")
        run(home, "pause")  # határozatlan időre
        # A wait_for időtúllépéskor magától elszáll, a naplóval együtt.
        wait_for(
            lambda: run(home, "daemon", "status", check=False).returncode != 0,
            timeout=45,
            interval=1,
            what="a tétlen (szüneteltetett) démon kilépése",
            home=home,
        )
        # A munka nem veszett el: a folytatás újraindítja a démont.
        run(home, "config", "--set", "idle_timeout=30")
        run(home, "resume")
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") in ("downloading", "verifying"),
            timeout=30,
            what="a folytatás a tétlen kilépés után",
            home=home,
        )

    check("tétlen démon kilépése szüneteltetve is", test_tetlen_kilepes)

    # -------------------------------------------------- 3. összeomlás utáni folytatás
    def test_crash_resume():
        pid = lock_modul.read_pid(home / "daemon.lock")
        assert pid is not None, "nincs folyamatazonosító a zárfájlban"
        kegyetlen_leallitas(pid)
        wait_for(
            lambda: not lock_modul.pid_alive(pid),
            timeout=20,
            what="a démon leállása",
            home=home,
        )
        assert status(home)["job"] is not None, "a megszakadt letöltés adatai elvesztek"
        text = run(home, "status").stdout
        assert "megszakadt" in text, text

        # Ezt az utat járja a felület is: a démon puszta elindítása folytatja a
        # munkát (visszaáll a mentett állapotból, ellenőriz, és tölt tovább) -
        # külön "resume" parancs nélkül.
        run(home, "daemon", "start")
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") in ("verifying", "downloading"),
            timeout=30,
            what="a megszakadt munka folytatása a démon indításakor",
            home=home,
        )

        run(home, "resume")
        wait_for(
            lambda: status(home)["job"]["state"] == "downloading",
            timeout=30,
            what="folytatás összeomlás után",
            home=home,
        )

    check("összeomlás utáni folytatás", test_crash_resume)

    # -------------------------------------------------- 4. törlés fájlokkal
    def test_cancel():
        dest = work / "cel-fut"
        run(home, "cancel", "--delete-files", "-y")
        wait_for(
            lambda: status(home)["job"] is None, timeout=20, what="a letöltés törlése"
        )
        leftovers = [p for p in dest.rglob("*") if p.is_file()]
        assert not leftovers, f"maradtak fájlok: {leftovers}"
        # A libtorrent a fájlokat törli, a könyvtárat nem – azt mi takarítjuk.
        assert not (dest / "nagy").exists(), "a torrent könyvtára megmaradt"
        proc = run(home, "cancel", check=False)
        assert proc.returncode != 0 or "Nincs aktív" in proc.stdout, proc.stdout

    check("megszakítás a fájlok törlésével", test_cancel)

    # ------------------------------- 4b. kész letöltés törlése a fájljaival
    def test_discard():
        """Ez a felület "Törlés a fájlokkal" gombja kész letöltésnél.

        A kész torrent már nincs a session-ben, ezért a fájljait a démon
        magától törli – a torrent könyvtárával együtt.
        """
        src = work / "kesz2" / "film"
        make_payload(src, 200_000)
        torrent = make_torrent(src, work / "kesz2.torrent")
        dest = work / "cel-kesz2"
        dest.mkdir()
        shutil.copytree(src, dest / src.name)  # már kész: csak ellenőrzés kell
        run(home, "add", str(torrent), "-d", str(dest))
        wait_for(
            lambda: status(home)["job"] is None and status(home)["last"] is not None,
            timeout=60,
            what="a második letöltés befejeződése",
            home=home,
        )
        regi_home = os.environ.get("TORRENTDL_HOME")
        os.environ["TORRENTDL_HOME"] = str(home)
        try:
            from torrentdl import client

            # A napló ürítése futó démonnál: Windowson a megnyitott fájlt csak
            # ő tudja lecserélni, és utána is tudnia kell naplózni.
            naplo = home / "daemon.log"
            regi_meret = naplo.stat().st_size
            assert regi_meret > 0, "üres a napló, nincs mit üríteni"
            client.naplo_urites()
            assert naplo.stat().st_size < regi_meret, "a napló nem ürült ki"
            assert "kiürítette" in naplo.read_text(encoding="utf-8", errors="replace")

            valasz = client.call("discard", delete_files=True)
        finally:
            if regi_home is None:
                os.environ.pop("TORRENTDL_HOME", None)
            else:
                os.environ["TORRENTDL_HOME"] = regi_home
        assert valasz["files_deleted"] is True, valasz
        assert not valasz.get("warning"), valasz
        assert not (dest / "film").exists(), "a kész letöltés könyvtára megmaradt"
        assert not (home / "last.json").exists(), "a kész letöltés adata megmaradt"
        text = run(home, "status").stdout
        assert "Utoljára befejezve" not in text, text

    check("kész letöltés törlése a fájljaival", test_discard)

    # -------------------------------------------------- 5. megosztás a letöltés után
    def test_seeding():
        run(home, "config", "--set", "seed_after_complete=true")
        run(home, "daemon", "stop", check=False)  # az új beállítás induláskor él
        src = work / "megoszt" / "keszlet"
        make_payload(src, 250_000)
        torrent = make_torrent(src, work / "megoszt.torrent")
        dest = work / "cel-megoszt"
        dest.mkdir()
        shutil.copytree(src, dest / src.name)  # már kész: az ellenőrzés után megosztás jön
        run(home, "add", str(torrent), "-d", str(dest))
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") == "seeding",
            timeout=60,
            what="a megosztásba lépés a letöltés után",
            home=home,
        )
        assert status(home)["last"]["verified"] is True

        # A démon leállítása és újraindítása után is megy tovább a megosztás.
        run(home, "daemon", "stop")
        allapot = (status(home)["job"] or {}).get("state")
        assert allapot == "seeding", "a megosztás állapota elveszett"
        run(home, "daemon", "start")
        out = run(home, "status").stdout
        assert "megosztás" in out, out
        assert (status(home)["job"] or {}).get("state") == "seeding"

        # Megosztás közben is indítható új letöltés: az előzőt magától lezárja.
        masik = make_torrent(src, work / "megoszt2.torrent")
        run(home, "add", str(masik), "-d", str(work / "cel-megoszt2"))
        wait_for(
            lambda: status(home)["job"] is not None
            and status(home)["job"]["save_path"].endswith("cel-megoszt2"),
            timeout=30,
            what="az új letöltés indulása megosztás közben",
            home=home,
        )
        run(home, "cancel", "-y")
        # A megosztott fájlok a helyükön maradtak.
        assert (dest / src.name / "adat.bin").is_file()
        run(home, "config", "--set", "seed_after_complete=false")
        run(home, "daemon", "stop", check=False)

    check("megosztás a letöltés után, újraindítás után is", test_seeding)

    # -------------------------------------------------- 6-7. adatvesztés és javítás
    romlas = {}

    def test_serult_adat():
        """Megosztás közben megsérül egy fájl: az ellenőrzés újratöltendőnek jelöli."""
        run(home, "config", "--set", "seed_after_complete=true")
        run(home, "daemon", "stop", check=False)
        src = work / "ep" / "adatok"
        make_payload(src, 400_000)
        torrent = make_torrent(src, work / "ep.torrent")
        dest = work / "cel-ep"
        dest.mkdir()
        shutil.copytree(src, dest / src.name)
        run(home, "add", str(torrent), "-d", str(dest))
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") == "seeding",
            timeout=60,
            what="a kész torrent megosztásba lépése",
            home=home,
        )
        fajl = dest / src.name / "adat.bin"
        romlas["fajl"] = fajl
        romlas["eredeti"] = fajl.read_bytes()

        # Egy darab közepét felülírjuk: pontosan ezt kell újratöltenie.
        rontott = bytearray(romlas["eredeti"])
        rontott[150_000:150_500] = b"X" * 500
        fajl.write_bytes(bytes(rontott))

        run(home, "check")
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") == "downloading",
            timeout=90,
            what="a sérült darab felismerése",
            home=home,
        )
        job = status(home)["job"]
        assert job["progress"] < 1.0, "a program épnek hitte a sérült fájlt"
        assert job.get("repaired_bytes", 0) > 0, job

        # Helyreállítjuk a fájlt: az ellenőrzés után újra megosztás jön.
        fajl.write_bytes(romlas["eredeti"])
        run(home, "check")
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") == "seeding",
            timeout=90,
            what="az ép fájl elfogadása",
            home=home,
        )

    check("sérült fájl felismerése és újratöltése", test_serult_adat)

    def test_nem_tiszta_leallas():
        """Áramszünet-szerű leállás: induláskor mindent újraellenőriz."""
        pid = lock_modul.read_pid(home / "daemon.lock")
        assert pid is not None, "nincs folyamatazonosító a zárfájlban"
        kegyetlen_leallitas(pid)
        wait_for(
            lambda: not lock_modul.pid_alive(pid),
            timeout=20,
            what="a démon leállása",
            home=home,
        )

        # Amíg a program áll, "elromlik" a lemezen az adat.
        fajl = romlas["fajl"]
        rontott = bytearray(romlas["eredeti"])
        rontott[20_000:20_800] = b"Y" * 800
        fajl.write_bytes(bytes(rontott))

        run(home, "daemon", "start")
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") == "downloading",
            timeout=90,
            what="indulási ellenőrzés a nem tiszta leállás után",
            home=home,
        )
        job = status(home)["job"]
        assert job["progress"] < 1.0, "a program a mentett állapotot hitte el a lemez helyett"

        fajl.write_bytes(romlas["eredeti"])
        run(home, "cancel", "-y")
        run(home, "config", "--set", "seed_after_complete=false")
        run(home, "daemon", "stop", check=False)

    check("nem tiszta leállás után teljes ellenőrzés", test_nem_tiszta_leallas)

    def test_levalasztott_meghajto():
        """Ha a célmappa eltűnik, ne kezdjen újra letölteni máshová."""
        run(home, "config", "--set", "seed_after_complete=true")
        run(home, "daemon", "stop", check=False)
        src = work / "kulso" / "mentes"
        make_payload(src, 200_000)
        torrent = make_torrent(src, work / "kulso.torrent")
        dest = work / "cel-kulso"
        dest.mkdir()
        shutil.copytree(src, dest / src.name)
        run(home, "add", str(torrent), "-d", str(dest))
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") == "seeding",
            timeout=60,
            what="a megosztásba lépés",
            home=home,
        )

        # "Leválasztjuk a meghajtót": a célmappa eltűnik, amíg a program áll.
        run(home, "daemon", "stop")
        dest.rename(work / "cel-kulso-elrejtve")
        run(home, "daemon", "start")
        wait_for(
            lambda: (status(home)["job"] or {}).get("state") == "error",
            timeout=30,
            what="a hiányzó célmappa felismerése",
            home=home,
        )
        job = status(home)["job"]
        assert "célmappa" in (job.get("error") or ""), job
        assert not dest.exists(), "a program újra létrehozta a célmappát"

        # "Visszacsatlakoztatjuk": folytatás után minden megy tovább.
        (work / "cel-kulso-elrejtve").rename(dest)
        run(home, "resume")
        wait_for(
            lambda: (status(home)["job"] or {}).get("state")
            in ("seeding", "verifying", "downloading"),
            timeout=60,
            what="folytatás a meghajtó visszacsatlakoztatása után",
            home=home,
        )
        # A felirat önmagában kevés: a torrentnek valóban vissza kell kerülnie
        # a libtorrenthez (induláskor a hiányzó mappa miatt ki is maradt).
        # Ezt csak a démon élő állapota mutatja meg, a mentett nem.
        elo = demon_allapot(home)["job"]
        assert elo.get("lt_state"), f"a torrent nem került vissza a session-be: {elo}"
        wait_for(
            lambda: (demon_allapot(home)["job"] or {}).get("state") == "seeding",
            timeout=60,
            what="a megosztás valóban folytatódik",
            home=home,
        )
        run(home, "cancel", "-y")
        run(home, "config", "--set", "seed_after_complete=false")
        run(home, "daemon", "stop", check=False)

    check("leválasztott meghajtó: nem tölt újra máshová", test_levalasztott_meghajto)

    run(home, "daemon", "stop", check=False)
    if FAILURES:
        print(f"\n{len(FAILURES)} teszt bukott el: {', '.join(FAILURES)}")
        print(f"munkakönyvtár (vizsgálathoz): {work}")
        return 1
    shutil.rmtree(work, ignore_errors=True)
    print("\nMinden teszt rendben.")
    return 0


def kegyetlen_leallitas(pid: int) -> None:
    """Áramszünet-szerű leállítás: a folyamat nem takaríthat maga után.

    Unixon ezt a SIGKILL adja. Windowson nincs SIGKILL, ott az os.kill minden
    más jelzésre a TerminateProcess-t hívja – az pedig ugyanilyen azonnali,
    lekezelhetetlen leállás, tehát pontosan ezt a helyzetet állítja elő.
    """
    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)


if __name__ == "__main__":
    raise SystemExit(main())
