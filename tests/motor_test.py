"""A letöltő motor hibatűrésének tesztje folyamaton belüli démonnal, hálózat nélkül.

A `smoke_test.py` valódi háttérfolyamatokkal járja végig a teljes utat. Itt a
ritkábban előjövő helyzeteket állítjuk elő: ehhez a démont ebben a folyamatban
hozzuk létre, és a fő ciklusát mi magunk léptetjük, így a köztes állapotok is
láthatók, és nem kell perceket várni.

Futtatás:  python3 tests/motor_test.py
"""

from __future__ import annotations

import contextlib
import faulthandler
import http.server
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import libtorrent as lt

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

MUNKA = Path(tempfile.mkdtemp(prefix="torrentdl-motor-"))
os.environ["TORRENTDL_HOME"] = str(MUNKA / "home")

from torrentdl import cli, client, engine, naplo  # noqa: E402
from torrentdl import config as cfgmod  # noqa: E402
from torrentdl import lock as lock_modul  # noqa: E402
from torrentdl.format import kimenet_utf8, port_leiras, state_label  # noqa: E402

kimenet_utf8()
faulthandler.dump_traceback_later(600, exit=True)

HIBAK = []
UPLOAD_MODE = lt.torrent_flags.upload_mode


def check(nev: str, fn) -> None:
    print(f"--- {nev}")
    # Minden teszt tiszta adatkönyvtárral indul.
    home = Path(tempfile.mkdtemp(prefix="home-", dir=MUNKA))
    os.environ["TORRENTDL_HOME"] = str(home)
    kezdet = time.monotonic()
    try:
        fn(Path(tempfile.mkdtemp(prefix="munka-", dir=MUNKA)))
        print(f"    OK: {nev} ({time.monotonic() - kezdet:.1f} mp)")
    except Exception as exc:
        HIBAK.append(nev)
        print(f"    HIBA: {nev}: {type(exc).__name__}: {exc}")
    finally:
        while DEMONOK:  # a teszt démonjai ne zavarják a következőt (port, fájlok)
            lezar(DEMONOK.pop())


# --------------------------------------------------------------- segédek

DEMONOK: list = []


def adatok(mappa: Path, meret: int = 200_000, mag: int = 1) -> Path:
    mappa.mkdir(parents=True, exist_ok=True)
    (mappa / "adat.bin").write_bytes(random.Random(mag).randbytes(meret))
    (mappa / "olvass.txt").write_text(f"teszt {mag}\n", encoding="utf-8")
    return mappa


def torrent(forras: Path, ki: Path, **mezok) -> Path:
    if hasattr(lt, "list_files"):
        t = lt.create_torrent(lt.list_files(str(forras)), piece_size=16 * 1024)
    else:  # pragma: no cover - libtorrent 2.0
        fs = lt.file_storage()
        lt.add_files(fs, str(forras))
        t = lt.create_torrent(fs, piece_size=16 * 1024)
    lt.set_piece_hashes(t, str(forras.parent))
    tartalom = t.generate()
    tartalom.update({kulcs.replace("_", "-").encode(): ertek for kulcs, ertek in mezok.items()})
    ki.write_bytes(lt.bencode(tartalom))
    return ki


def demon(**cfg) -> engine.Daemon:
    """Démon külön folyamat nélkül; a beállításai a lemezre is kikerülnek."""
    alap = dict(
        cfgmod.DEFAULT_CONFIG,
        listen_port=random.randint(20000, 40000),
        enable_dht=False,
        enable_lsd=False,
        enable_upnp=False,
        enable_natpmp=False,
    )
    alap.update(cfg)
    cfgmod.save_config(alap)
    d = engine.Daemon()
    d.ses = d._make_session()
    DEMONOK.append(d)
    return d


def lezar(d: engine.Daemon) -> None:
    """A session megszüntetése: elengedi a portot és (Windowson fontos) a fájlokat."""
    d.handle = None
    d.ses = None


def leptet(d: engine.Daemon, felteltel=None, mp: float = 20.0) -> bool:
    """A démon fő ciklusa, amíg a feltétel nem teljesül."""
    veg = time.monotonic() + mp
    while time.monotonic() < veg:
        d._process_alerts()
        d._periodic()
        if felteltel is not None and felteltel():
            return True
        time.sleep(0.02)
    return False


def allapot(d: engine.Daemon):
    return (d.job or {}).get("state")


def varj(d: engine.Daemon, vart: str, mp: float = 20.0) -> None:
    assert leptet(d, lambda: allapot(d) == vart, mp), (
        f"nem lett {vart!r}, hanem {allapot(d)!r} (hiba: {(d.job or {}).get('error')!r})"
    )


def hozzaad(d: engine.Daemon, forras: Path | str, cel: Path) -> dict:
    return d.cmd_add(dict(client.load_source(str(forras)), save_path=str(cel)))


def megosztas(munka: Path, nev: str = "a", meret: int = 200_000, mag: int = 1, **cfg):
    """Kész torrent, ami már a megosztásnál tart: (démon, torrent, célmappa)."""
    adatok(munka / "forras" / nev, meret, mag)
    fajl = torrent(munka / "forras" / nev, munka / f"{nev}.torrent")
    shutil.copytree(munka / "forras", munka / "cel")
    d = demon(seed_after_complete=True, **cfg)
    hozzaad(d, fajl, munka / "cel")
    varj(d, "seeding")
    return d, fajl, munka / "cel"


def hibat_var(kivetel, fn, *args, **kwargs) -> str:
    try:
        fn(*args, **kwargs)
    except kivetel as exc:
        return str(exc)
    raise AssertionError(f"{kivetel.__name__} kellett volna")


def ujraindit(d: engine.Daemon, tiszta: bool = True, **cfg) -> engine.Daemon:
    d._clean_exit = tiszta
    if tiszta:  # összeomlásnál semmi nem mentődik, csak ami már a lemezen van
        d._shutdown()
    lezar(d)
    uj = demon(**dict(d.cfg, **cfg))
    uj._restore_job()
    return uj


# ------------------------------------------------------- letöltés és lemez


def test_tele_lemez_utan(munka: Path) -> None:
    """Írási hiba után a libtorrent "csak feltöltés" módba vált: abból ki kell jönni."""
    adatok(munka / "forras" / "a")
    fajl = torrent(munka / "forras" / "a", munka / "a.torrent")
    d = demon()
    hozzaad(d, fajl, munka / "cel")
    leptet(d, mp=0.3)
    # Pontosan ezt teszi a libtorrent, ha íráskor betelik a lemez.
    d.handle.set_flags(UPLOAD_MODE)
    d._on_error("nincs elég szabad hely a lemezen")
    assert allapot(d) == "error"
    d.cmd_resume({})
    leptet(d, mp=0.3)
    assert allapot(d) == "downloading", allapot(d)
    assert not d.handle.flags() & UPLOAD_MODE, "a Folytatás után sem töltene semmit"

    # A mentett folytatási adat sem hozhatja vissza a jelzőt.
    d.handle.set_flags(UPLOAD_MODE)
    d = ujraindit(d)
    leptet(d, mp=0.3)
    assert not d.handle.flags() & UPLOAD_MODE, "újraindítás után sem töltene semmit"


def test_tul_nagy_fajl(munka: Path) -> None:
    """A fájlrendszernek túl nagy fájl (FAT32-n 4 GB felett): álljon meg és szóljon."""
    try:
        import resource
    except ImportError:
        print("    (kihagyva: ezen a rendszeren nem állítható elő)")
        return
    adatok(munka / "forras" / "a", 3_000_000)
    fajl = torrent(munka / "forras" / "a", munka / "a.torrent")
    port = random.randint(41000, 50000)
    kod = (
        "import libtorrent as lt, time\n"
        f"s = lt.session({{'listen_interfaces': '127.0.0.1:{port}', 'enable_dht': False,"
        " 'enable_lsd': False, 'enable_upnp': False, 'enable_natpmp': False,"
        " 'allow_multiple_connections_per_ip': True})\n"
        f"a = lt.add_torrent_params(); a.ti = lt.torrent_info({str(fajl)!r})\n"
        f"a.save_path = {str(munka / 'forras')!r}; a.flags |= lt.torrent_flags.seed_mode\n"
        "s.add_torrent(a); print('fut', flush=True); time.sleep(60)\n"
    )
    megoszto = subprocess.Popen([sys.executable, "-c", kod], stdout=subprocess.PIPE)
    megoszto.stdout.readline()  # amíg nem figyel, nem érdemes kapcsolódni
    regi = resource.getrlimit(resource.RLIMIT_FSIZE)
    d = demon()
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (1_000_000, regi[1]))
        hozzaad(d, fajl, munka / "cel")

        def kesz() -> bool:
            if allapot(d) != "error":
                d.handle.connect_peer(("127.0.0.1", port))
                time.sleep(0.2)
            return allapot(d) == "error"

        assert leptet(d, kesz, 30), f"{allapot(d)}: hiba nélkül állna 0%-on"
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, regi)
        megoszto.kill()
        megoszto.communicate()
    assert "nem enged ekkora fájlt" in d.job["error"], d.job["error"]


def test_hiba_utani_riasztasok(munka: Path) -> None:
    """Megállás után a további (ugyanarról szóló) lemezhibák nem indíthatnak újra semmit."""
    d, _fajl, _cel = megosztas(munka)
    d._on_error("nincs elég szabad hely a lemezen")
    riaszto = SimpleNamespace(
        error=SimpleNamespace(value=lambda: 13), message=lambda: "permission denied"
    )
    d._on_lemezhiba(riaszto)
    assert allapot(d) == "error", allapot(d)
    assert d.recheck is None
    assert d._hiba_javitasok == 0


def test_serules_utan_nem_kesz(munka: Path) -> None:
    """Sérült adat után a letöltés már nem kész: a folytatás sem mondhatja annak."""
    d, _fajl, cel = megosztas(munka)
    adat = cel / "a" / "adat.bin"
    ep = adat.read_bytes()
    adat.write_bytes(ep[:50_000] + b"X" * 100 + ep[50_100:])
    d.cmd_check({})
    varj(d, "downloading")
    d.cmd_pause({})
    d.cmd_resume({})
    assert allapot(d) == "downloading", f"hiányos adattal {allapot(d)!r}"
    assert d.handle.status().progress < 1.0


def test_lemezhiba_ellenorzes_kozben(munka: Path) -> None:
    """Olvasási hiba az ellenőrzés közben: véges sok próba után megáll és szól."""
    d, _fajl, cel = megosztas(munka)
    d.cmd_pause({})  # a szünet alatt a libtorrent elengedi a fájlokat
    leptet(d, mp=0.5)
    adat = cel / "a" / "adat.bin"
    adat.unlink()
    adat.mkdir()  # olvasásra megnyitva nem "nincs ilyen fájl", hanem valódi hiba
    d.cmd_check({})
    assert d.job.get("recheck_pending"), "szünet alatt az ellenőrzés a folytatásig vár"
    assert "ellenőrzéssel indul" in state_label(d.job), state_label(d.job)
    d.cmd_resume({})
    varj(d, "error", 30)
    assert "ellenőrzés közben" in d.job["error"], d.job["error"]
    assert d.job.get("recheck_pending"), "a félbemaradt ellenőrzés elveszett"
    # A hiba elhárítása után a Folytatás mindent helyrehoz.
    adat.rmdir()
    shutil.copy(munka / "forras" / "a" / "adat.bin", adat)
    d.cmd_resume({})
    varj(d, "seeding", 30)


def test_celmappa_eltunik_ellenorzes_kozben(munka: Path) -> None:
    """Ha ellenőrzés közben tűnik el a meghajtó, az nem "sérült adat"."""
    d = demon()
    kesz = lt.torrent_status.states.downloading
    allas = SimpleNamespace(
        state=kesz, progress=0.0, has_metadata=False, total_wanted=1, total_wanted_done=0,
        errc=SimpleNamespace(value=lambda: 0, message=lambda: ""),
    )
    hivasok: list[str] = []
    d.handle = SimpleNamespace(
        is_valid=lambda: True,
        status=lambda: allas,
        pause=lambda: hivasok.append("pause"),
        resume=lambda: hivasok.append("resume"),
    )
    d.job = {"source": "x", "source_type": "file", "save_path": str(munka / "nincs"),
             "state": "verifying"}
    d.recheck = {"ok": engine.OK_KERES, "kezdet": time.monotonic(), "latott": True}
    d._ellenorzes_figyeles()
    assert allapot(d) == "error", allapot(d)
    assert "célmappa" in d.job["error"], d.job["error"]
    assert d.job.get("recheck_pending") == engine.OK_KERES
    assert "resume" not in hivasok, "újratöltésbe kezdett"
    d.handle = None


def test_tele_rendszerlemez(munka: Path) -> None:
    """Ha a rendszerlemez telik be, az állapot mentése elbukik – a démon nem állhat le."""
    d, _fajl, _cel = megosztas(munka)
    eredeti = cfgmod.write_atomic

    def tele(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    cfgmod.write_atomic = tele
    try:
        d._save_resume()
        d._last_job_flush = -1e9
        leptet(d, mp=0.5)
        d.cmd_pause({})
        d.cmd_resume({})
    finally:
        cfgmod.write_atomic = eredeti
    # Helyfelszabadítás után magától pótolja.
    d._last_job_flush = -1e9
    leptet(d, mp=0.3)
    assert (cfgmod.read_job() or {}).get("state") == "seeding"


# ------------------------------------------------------- folytatás, állapot


def test_halozati_kapcsolok(munka: Path) -> None:
    """A visszakapcsolt DHT/PEX/LSD a már futó letöltésre is érvényes legyen."""
    adatok(munka / "forras" / "a")
    fajl = torrent(munka / "forras" / "a", munka / "a.torrent")
    d = demon(enable_dht=False, enable_pex=False, enable_lsd=False)
    hozzaad(d, fajl, munka / "cel")
    leptet(d, mp=0.3)
    jelzok = lt.torrent_flags
    assert d.handle.flags() & jelzok.disable_dht
    d = ujraindit(d, enable_dht=True, enable_pex=True, enable_lsd=True)
    leptet(d, mp=0.3)
    maradt = [
        nev for nev in ("disable_dht", "disable_pex", "disable_lsd")
        if d.handle.flags() & getattr(jelzok, nev)
    ]
    assert not maradt, f"a visszakapcsolás után is kikapcsolva: {maradt}"


def test_kesve_erkezo_mentes(munka: Path) -> None:
    """A lezárt torrent késve érkező folytatási adata nem írhatja felül az újét."""
    d, _fajl, cel = megosztas(munka, "regi")
    regi_azonosito = d.job["info_hash"]
    d.handle.set_upload_limit(1000)  # legyen mit menteni
    d._save_resume()  # az időzített mentés kérése...
    magnet = "magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=uj"
    hozzaad(d, magnet, munka / "cel2")  # ...és közben új letöltés indul
    leptet(d, mp=1.0)
    if d.resume_path.exists():
        atp = lt.read_resume_data(d.resume_path.read_bytes())
        assert str(atp.info_hashes.get_best()) != regi_azonosito, "a régi torrenté"
    assert (cel / "regi" / "adat.bin").exists()

    # Ha valahogy mégis idegen adat maradt ott, induláskor nem hihetünk neki.
    d2, _fajl2, _cel2 = megosztas(munka / "m2", "masik", mag=2)
    d2._save_resume(blocking=True)
    idegen = d2.resume_path.read_bytes()
    d.resume_path.write_bytes(idegen)
    assert d._atp_folytatasi_adatbol(d.job) is None, "idegen torrent adatából indulna"


def test_mentett_masolat(munka: Path) -> None:
    """A mentett .torrent bájtra az eredeti: a webes források sem veszhetnek el."""
    adatok(munka / "forras" / "a")
    fajl = torrent(
        munka / "forras" / "a", munka / "a.torrent",
        announce=b"http://127.0.0.1:9/announce", url_list=b"http://127.0.0.1:9/a/",
    )
    d = demon()
    hozzaad(d, fajl, munka / "cel")
    assert d.torrent_copy.read_bytes() == fajl.read_bytes(), "a másolat eltér az eredetitől"
    assert len(d.handle.url_seeds()) == 1
    leptet(d, mp=0.3)
    d = ujraindit(d, tiszta=False)
    assert len(d.handle.url_seeds()) == 1, "összeomlás után elveszett a webes forrás"


def test_elrontott_job_json(munka: Path) -> None:
    """Hiányos vagy elrontott állapotfájl: a démon induljon el, a fájl maradjon meg."""
    for tartalom in (
        [1, 2],
        "szoveg",
        {"state": "downloading"},
        {"state": "downloading", "source": "x", "source_type": "file", "save_path": None},
    ):
        d = demon()
        d.job_path.write_text(json.dumps(tartalom), encoding="utf-8")
        assert client.fetch_status()["job"] is None, tartalom  # a felület is elviseli
        d._restore_job()
        assert d.job is None, tartalom
        felre = d.job_path.with_name(d.job_path.name + ".hibas")
        assert json.loads(felre.read_text(encoding="utf-8")) == tartalom
        felre.unlink()


def test_visszaugro_ora(munka: Path) -> None:
    """Ha a rendszeróra visszaugrik, a rendszeres mentés nem állhat le."""
    d, _fajl, _cel = megosztas(munka)
    eredeti = time.time
    time.time = lambda: eredeti() - 86_400
    try:
        d._last_job_flush -= 11
        d._last_resume_save -= 31
        mentesek = []
        d._save_resume = lambda **_kw: mentesek.append(1)
        elozo = d._last_job_flush
        d._periodic()
    finally:
        time.time = eredeti
        with contextlib.suppress(AttributeError):
            del d._save_resume
    assert mentesek, "a folytatási adat mentése egy napig szünetelne"
    assert d._last_job_flush > elozo, "az állapot mentése egy napig szünetelne"


# ------------------------------------------------------- parancsok


def test_hibas_uj_torrent(munka: Path) -> None:
    """Egy hibás új torrent nem zárhatja le a futó megosztást."""
    d, _fajl, _cel = megosztas(munka)
    rossz = munka / "rossz.torrent"
    rossz.write_bytes(b"d4:infod4:name1:xee")
    uzenet = hibat_var(ValueError, hozzaad, d, rossz, munka / "cel2")
    assert allapot(d) == "seeding", f"a régi megosztás lezárult ({uzenet})"
    assert "torrent fájl hibás" in uzenet, uzenet


def test_torles_session_nelkul(munka: Path) -> None:
    """Törlés a fájlokkal akkor is, ha a torrent nincs a libtorrentben."""
    d, _fajl, cel = megosztas(munka)
    sajat = cel / "a" / "sajat.txt"
    sajat.write_text("a felhasználó fájlja", encoding="utf-8")
    d._shutdown()
    lezar(d)
    cel.rename(munka / "elrejtve")  # leválasztott meghajtó
    d = demon(seed_after_complete=True)
    d._restore_job()
    assert d.handle is None and allapot(d) == "error"

    # Amíg nincs meg a célmappa, nem törölhető – de a munka se vesszen el.
    uzenet = hibat_var(ValueError, d.cmd_cancel, {"delete_files": True})
    assert "célmappa" in uzenet, uzenet
    assert d.job is not None, "a munka elveszett, a fájlok ottmaradnának"

    (munka / "elrejtve").rename(cel)
    valasz = d.cmd_cancel({"delete_files": True})
    assert valasz["files_deleted"] is True and not valasz["warning"], valasz
    assert not (cel / "a" / "adat.bin").exists(), "azt mondta, törölte, de megmaradt"
    assert sajat.exists(), "idegen fájlt törölt"


def test_magnet_ellenorzese(munka: Path) -> None:
    """Metaadat nélkül nincs mit ellenőrizni: ezt mondja, ne "sérült adatot"."""
    d = demon()
    hozzaad(d, "magnet:?xt=urn:btih:" + "cd" * 20 + "&dn=proba", munka / "cel")
    uzenet = hibat_var(ValueError, d.cmd_check, {})
    assert "még nem érkeztek meg" in uzenet, uzenet
    assert allapot(d) == "downloading"
    assert not d.job.get("repaired_bytes")


def test_feltoltes_megmarad(munka: Path) -> None:
    """A feltöltött mennyiség a démon újraindításával nem nullázódhat le."""
    d, _fajl, _cel = megosztas(munka)
    valodi = d.handle

    class Allas:
        """A valódi állapot, csak az előző futásban már feltöltött valamennyit."""

        all_time_upload = 5000
        total_payload_upload = 10

        def __getattr__(self, nev):
            return getattr(valodi.status(), nev)

    d.handle = SimpleNamespace(is_valid=lambda: True, status=Allas)
    assert d.cmd_status()["job"]["uploaded"] == 5000
    d.handle = valodi


# ------------------------------------------------------- port, korlátok, zár


def test_bejovo_kapcsolat(munka: Path) -> None:
    """UDP-n (uTP) jött kapcsolatra ne írjon "nyitva"-t, TCP-n jöttre igen.

    Az UDP-kapcsolat zárt port mellett is bejut attól, akit a programunk már
    megszólított. A libtorrent saját jelzője mindkettőre igazra vált.
    """
    d, fajl, _cel = megosztas(munka)
    port = d.port_allapot
    eredeti = port.bejovo_kapcsolat
    jottek = []

    def internetrol(cim: str, tcp: bool) -> bool:
        assert not eredeti(cim, tcp), f"a gépen belüli kapcsolat ({cim}) nem bizonyíték"
        jottek.append(tcp)
        return eredeti("8.8.8.8", tcp)

    port.bejovo_kapcsolat = internetrol
    for tcp in (False, True):
        idegen = lt.session({
            "listen_interfaces": "127.0.0.1:0", "enable_dht": False, "enable_lsd": False,
            "enable_upnp": False, "enable_natpmp": False,
            "enable_outgoing_tcp": tcp, "enable_outgoing_utp": not tcp,
        })
        p = lt.add_torrent_params()
        p.ti = lt.torrent_info(str(fajl))
        p.save_path = str(munka / "idegen")
        idegen.add_torrent(p).connect_peer(("127.0.0.1", port.port))
        assert leptet(d, lambda tcp=tcp: tcp in jottek), f"nem jött kapcsolat (TCP: {tcp})"
        nyitva, szoveg = port_leiras({"daemon": True, "port": port.adat()})
        assert nyitva == tcp, szoveg
        assert ("csak UDP-kapcsolat" in szoveg) == (not tcp), szoveg


def test_foglalt_port(munka: Path) -> None:
    """Foglalt portnál azt mutassa, amelyiken valóban figyel – vagy a hibát.

    A libtorrent a következő szabad portra lép. Windowson a kizárólagosan foglalt
    portra viszont "hozzáférés megtagadva" a válasz, és ott megáll: ezt nem
    fedheti el, hogy ugyanaz a port IPv6-on közben megnyílt.
    """
    foglalo = socket.socket()
    # Windowson a sima foglalás mellett egy másik program ugyanazt a portot egy
    # konkrét csatolón még megnyithatja, tehát nem számítana foglaltnak.
    kizarolagos = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
    if kizarolagos is not None:
        foglalo.setsockopt(socket.SOL_SOCKET, kizarolagos, 1)
    foglalo.bind(("0.0.0.0", 0))  # noqa: S104 - minden csatolón foglalt legyen
    foglalo.listen(1)
    port = foglalo.getsockname()[1]
    try:
        d = demon(listen_port=port)
        allapot = d.port_allapot
        assert leptet(d, lambda: allapot.figyel or allapot.figyeles_hiba, 15), "nincs válasz"
        leptet(d, mp=0.5)
        adat = allapot.adat()
        nyitva, szoveg = port_leiras({"daemon": True, "port": adat})
        assert not nyitva and str(port) in szoveg, szoveg
        if adat["figyel"]:
            assert adat["port"] == d.ses.listen_port() != port, adat
            assert str(adat["port"]) in szoveg, szoveg
        else:
            assert os.name == "nt" and "nem nyitható meg" in szoveg, (adat, szoveg)
    finally:
        foglalo.close()


def test_sebessegkorlat(munka: Path) -> None:
    """A 32 bites korláton túli érték körbefordulna: el kell utasítani."""
    legnagyobb = cfgmod.MAX_KORLAT_KB
    assert cfgmod.coerce("max_download_rate", str(legnagyobb)) == legnagyobb
    for ertek in (legnagyobb + 1, 4_194_305):
        hibat_var(ValueError, cfgmod.coerce, "max_download_rate", str(ertek))
    d = demon(max_download_rate=legnagyobb)
    assert d.ses.get_settings()["download_rate_limit"] == legnagyobb * 1024


def test_idegen_folyamat_a_zarban(munka: Path) -> None:
    """A zárfájlban maradt, azóta másé lett folyamatazonosító nem foglalt zár."""
    zarfajl = cfgmod.path(cfgmod.PID_NAME)
    # Windowson a zárolt első bájt után áll az azonosító (lásd lock._write_pid).
    zarfajl.write_text(("x" if os.name == "nt" else "") + f"{os.getpid()}\n", encoding="utf-8")
    assert lock_modul.pid_alive(os.getpid())
    assert not lock_modul.tartja_meg_valaki(zarfajl), "egy idegen folyamatot démonnak hisz"

    cfgmod.save_config(dict(cfgmod.DEFAULT_CONFIG, listen_port=random.randint(20000, 40000)))
    kezdet = time.monotonic()
    try:
        assert client.spawn_daemon(wait=30), naplo.naplo_vege()
        assert time.monotonic() - kezdet < 25, "végigvárta a határidőt a semmire"
    finally:
        client.stop_daemon()


def test_zar_elengedese(munka: Path) -> None:
    """Az elengedés nem törölheti ki egy új példány zárfájlját."""
    zarfajl = munka / "proba.lock"
    elso = lock_modul.SingleInstanceLock(zarfajl)
    assert elso.acquire()
    if os.name != "nt":  # Windowson a nyitott fájl nem cserélhető le
        zarfajl.unlink()
        masodik = lock_modul.SingleInstanceLock(zarfajl)
        assert masodik.acquire()
        elso.release()
        assert zarfajl.exists(), "a másik példány zárfájlját törölte"
        harmadik = lock_modul.SingleInstanceLock(zarfajl)
        assert not harmadik.acquire(), "két démon futhatna egyszerre"
        masodik.release()
    else:
        elso.release()
    assert not zarfajl.exists()


# ------------------------------------------------------- kliens, parancssor


class Kiszolgalo(http.server.BaseHTTPRequestHandler):
    """Egy apró webkiszolgáló a .torrent URL-ek kipróbálásához."""

    torrent = b""
    latott: ClassVar[list] = []

    def do_GET(self):
        self.latott.append((self.path, self.headers.get("User-Agent")))
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.torrent)))
        self.end_headers()
        vege = len(self.torrent) // 2 if self.path.startswith("/csonka") else None
        self.wfile.write(self.torrent[:vege])

    def log_message(self, *_args):
        pass


def test_forras_beolvasas(munka: Path) -> None:
    """URL-ek, elérési utak és magnet linkek, ahogy a felhasználó beilleszti őket."""
    adatok(munka / "forras" / "a")
    fajl = torrent(munka / "forras" / "a", munka / "űrhajó film.torrent")
    Kiszolgalo.torrent = fajl.read_bytes()
    Kiszolgalo.latott = []
    szerver = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Kiszolgalo)
    threading.Thread(target=szerver.serve_forever, daemon=True).start()
    cim = f"http://127.0.0.1:{szerver.server_address[1]}"
    try:
        # Szóköz és ékezet az URL-ben; ami már kódolva van, az úgy marad.
        assert client.load_source(f"{cim}/űr hajó/a%20b.torrent?x=1&y=á")["name"] == "a"
        ut, ugynok = Kiszolgalo.latott[-1]
        assert ut == "/%C5%B1r%20haj%C3%B3/a%20b.torrent?x=1&y=%C3%A1", ut
        assert ugynok.startswith("torrentdl/"), ugynok
        assert client.load_source(cim.replace("http", "HTTP") + "/a.torrent")["name"] == "a"
        # Félbeszakadt letöltés: a csonka fájl nem mehet tovább.
        uzenet = hibat_var(client.SourceError, client.load_source, f"{cim}/csonka")
        assert "félbeszakadt" in uzenet, uzenet
    finally:
        szerver.shutdown()
        szerver.server_close()

    # Hibás címre érthető hiba kell, nem hívási lánc.
    for rossz in ("http://127.0.0.1:abc/x", "http://[::1", "http://", f"{cim}/a.torrent"):
        hibat_var(client.SourceError, client.load_source, rossz)
    # A Windows "Másolás elérési útként" parancsa idézőjelbe teszi az utat.
    assert client.load_source(f'"{fajl}"')["name"] == "a"
    assert client.load_source("MAGNET:?xt=urn:btih:" + "ab" * 20)["source_type"] == "magnet"
    for rossz in ("nincs-ilyen.torrent", "x" * 5000, str(munka)):
        hibat_var(client.SourceError, client.load_source, rossz)


def futtat(*args, **kornyezet) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "torrentdl", *args],
        env=dict(os.environ, **{"PYTHONPATH": str(ROOT), **kornyezet}),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace", timeout=60, check=False,
    )


def test_parancssor(munka: Path) -> None:
    """Munka nélkül ne induljon démon, és a hibás kapcsoló derüljön ki azonnal."""
    for parancs in ("pause", "resume", "check"):
        proc = futtat(parancs)
        assert proc.returncode == 1 and "Nincs aktív letöltés" in proc.stdout, proc.stdout
    assert not cfgmod.path(cfgmod.PID_NAME).exists(), "feleslegesen elindította a démont"
    for rossz in (("status", "-w", "-i", "0"), ("daemon", "log", "-n", "-5")):
        assert futtat(*rossz).returncode == 2, rossz
    # Nincs, aki a kérdésre válaszoljon: ez nem lehet hívási lánc.
    proc = futtat("cancel", "--delete-files")
    assert proc.returncode == 1 and "Traceback" not in proc.stdout, proc.stdout
    # Csővezetékbe írva nem kerülhet bele képernyőtörlő vezérlőkód.
    assert "\033" not in futtat("status", "-w").stdout

    munka_adat = {"state": "paused", "save_path": "x", "source": "x"}
    szoveg = cli.render_status({"daemon": None, "job": munka_adat})
    assert "megszakadt" not in szoveg, szoveg
    szoveg = cli.render_status({"daemon": None, "job": dict(munka_adat, paused_until=9e9)})
    assert "daemon start" in szoveg, szoveg


def test_libtorrent_hiba_a_naploban(munka: Path) -> None:
    """A háttérben induló démon betöltési hibája a naplóba kerüljön."""
    csonk = munka / "csonk"
    csonk.mkdir()
    (csonk / "libtorrent.py").write_text(
        "raise ImportError('DLL load failed: hiányzó könyvtár')\n", encoding="utf-8"
    )
    proc = futtat("daemon", "run", PYTHONPATH=os.pathsep.join([str(csonk), str(ROOT)]))
    assert proc.returncode != 0
    assert "Traceback" not in proc.stdout, proc.stdout
    assert "DLL load failed" in naplo.naplo_vege(), naplo.naplo_vege()


TESZTEK = [
    ("tele lemez után a Folytatás tovább tölt", test_tele_lemez_utan),
    ("a fájlrendszernek túl nagy fájl", test_tul_nagy_fajl),
    ("további lemezhibák a megállás után", test_hiba_utani_riasztasok),
    ("sérült adat után nem kész a letöltés", test_serules_utan_nem_kesz),
    ("lemezhiba az ellenőrzés közben", test_lemezhiba_ellenorzes_kozben),
    ("eltűnő célmappa az ellenőrzés közben", test_celmappa_eltunik_ellenorzes_kozben),
    ("tele rendszerlemez", test_tele_rendszerlemez),
    ("visszakapcsolt DHT/PEX/LSD", test_halozati_kapcsolok),
    ("késve érkező folytatási adat", test_kesve_erkezo_mentes),
    ("a mentett .torrent teljes", test_mentett_masolat),
    ("elrontott job.json", test_elrontott_job_json),
    ("visszaugró rendszeróra", test_visszaugro_ora),
    ("hibás új torrent megosztás mellett", test_hibas_uj_torrent),
    ("törlés a fájlokkal, session nélkül", test_torles_session_nelkul),
    ("magnet link ellenőrzése metaadat nélkül", test_magnet_ellenorzese),
    ("a feltöltött mennyiség megmarad", test_feltoltes_megmarad),
    ("foglalt bejövő port", test_foglalt_port),
    ("nyitott portot csak TCP-kapcsolat bizonyít", test_bejovo_kapcsolat),
    ("sebességkorlát felső határa", test_sebessegkorlat),
    ("idegen folyamatazonosító a zárfájlban", test_idegen_folyamat_a_zarban),
    ("a zár elengedése", test_zar_elengedese),
    ("források beolvasása", test_forras_beolvasas),
    ("parancssor", test_parancssor),
    ("libtorrent betöltési hiba a naplóban", test_libtorrent_hiba_a_naploban),
]


def main() -> int:
    # Éles futásban 5 másodperc; itt csak az számít, hogy újrapróbálja.
    engine.ELLENORZES_UJRA_MP = 0.2
    for nev, fn in TESZTEK:
        check(nev, fn)
    if HIBAK:
        print(f"\n{len(HIBAK)} teszt bukott el: {', '.join(HIBAK)}")
        print(f"munkakönyvtár (vizsgálathoz): {MUNKA}")
        return 1
    shutil.rmtree(MUNKA, ignore_errors=True)
    print("\nA motor tesztjei rendben.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
