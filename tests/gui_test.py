"""A grafikus felület ellenőrzése valódi Tk ablakkal, hálózat nélkül.

Linuxon fejkiszolgáló (Xvfb) kell hozzá:

    xvfb-run -a python3 tests/gui_test.py

Windowson egyszerűen: python tests\\gui_test.py
"""

from __future__ import annotations

import contextlib
import faulthandler
import os
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

MUNKA = Path(tempfile.mkdtemp(prefix="torrentdl-gui-"))
os.environ["TORRENTDL_HOME"] = str(MUNKA / "home")

import libtorrent as lt  # noqa: E402

from torrentdl import client  # noqa: E402
from torrentdl import config as cfgmod  # noqa: E402
from torrentdl.format import human_bytes, human_time, kimenet_utf8  # noqa: E402

kimenet_utf8()
from torrentdl import gui as guimod  # noqa: E402
from torrentdl.gui import (  # noqa: E402
    KONZOL_JELZO,
    PONT_PIROS,
    PONT_SARGA,
    PONT_ZOLD,
    App,
    demon_inditas_kell,
    gomb_allapotok,
    gui_beallitas_olvasas,
    kilepes_kerdes,
    konzol_elengedes,
    reszlet_szoveg,
    tcl_kornyezet,
)

HIBAK = []

# Biztosítófék: ha egy párbeszéd vagy a démon beragad, a teszt ne álljon meg
# némán (a CI ilyenkor csak fél óra után szakítja meg, kimenet nélkül). A
# faulthandler kiírja, melyik soron állt meg, és kilép.
faulthandler.dump_traceback_later(600, exit=True)


def szin(widget):
    """A Tcl újabb változatai szín-objektumot adnak vissza szöveg helyett."""
    return str(widget.cget("foreground"))


class Megnyitott:
    """Feljegyzi, milyen kezdőállapottal nyílt meg a párbeszéd."""

    def __init__(self):
        self.fajlokkal = []


@contextlib.contextmanager
def valaszol_a_kerdesre(rendben: bool):
    """A megszakítás párbeszédét valódi ablakként nyitjuk, csak a gombot nyomjuk meg.

    A felület saját ablakot nyit (nem messagebox-ot), és `wait_window`-val vár
    rá: válasz nélkül a teszt örökre megállna. Az eredeti osztály marad – így a
    jelölőnégyzet és a gombok is a valódiak –, egy időzítő nyomja meg helyettünk
    a "Rendben" vagy a "Mégse" gombot.
    """
    naplo = Megnyitott()
    eredeti = guimod.MegszakitasKerdes

    class Onmukodo(eredeti):  # type: ignore[valid-type,misc]
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            naplo.fajlokkal.append(self.fajlokkal.get())
            self.after(50, self._ok if rendben else self.destroy)

    guimod.MegszakitasKerdes = Onmukodo
    try:
        yield naplo
    finally:
        guimod.MegszakitasKerdes = eredeti


def check(nev, kapott, vart):
    if kapott == vart:
        print(f"ok    {nev}")
    else:
        HIBAK.append(nev)
        print(f"HIBA  {nev}: kapott={kapott!r} vart={vart!r}")


def porgeti(app, masodperc=1.0):
    """Az ablakot életben tartva vár (az események így lefutnak)."""
    veg = time.time() + masodperc
    while time.time() < veg:
        app.update()
        time.sleep(0.02)


def var(app, felteltel, masodperc=45, mit=""):
    veg = time.time() + masodperc
    while time.time() < veg:
        app.update()
        if felteltel():
            return True
        time.sleep(0.05)
    HIBAK.append(f"időtúllépés: {mit}")
    print(f"HIBA  időtúllépés: {mit}")
    return False


def torrent_fajlok(forras: Path):
    """A torrent fájllistája; a libtorrent 2.1 a régi file_storage utat elavultnak jelöli."""
    if hasattr(lt, "list_files"):
        return lt.list_files(str(forras))
    fs = lt.file_storage()  # pragma: no cover - libtorrent 2.0
    lt.add_files(fs, str(forras))
    return fs


def torrent_keszit(forras: Path, cel: Path) -> Path:
    forras.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(99)
    (forras / "adat.bin").write_bytes(bytes(rnd.getrandbits(8) for _ in range(200_000)))
    t = lt.create_torrent(torrent_fajlok(forras), piece_size=16 * 1024)
    lt.set_piece_hashes(t, str(forras.parent))
    cel.write_bytes(lt.bencode(t.generate()))
    return cel


def allapot():
    return cfgmod.read_json(cfgmod.path(cfgmod.JOB_NAME))


def main() -> int:
    # --- Tk nélkül is ellenőrizhető logika
    check("gombok üres állapotban", gomb_allapotok({"job": None})["indit"], True)
    check(
        "letöltés közben nincs új indítás",
        gomb_allapotok({"job": {"state": "downloading"}})["indit"],
        False,
    )
    check(
        "szüneteltetve folytatható",
        gomb_allapotok({"job": {"state": "paused"}})["folytat"],
        True,
    )
    check(
        "megosztás közben indítható új letöltés",
        gomb_allapotok({"job": {"state": "seeding"}})["indit"],
        True,
    )
    check(
        "ellenőrzés gomb megosztás közben is aktív",
        gomb_allapotok({"job": {"state": "seeding"}})["ellenoriz"],
        True,
    )
    check(
        "ellenőrzés gomb munka nélkül inaktív",
        gomb_allapotok({"job": None})["ellenoriz"],
        False,
    )

    # A kész (már nem aktív) letöltés fájljai is törölhetők maradnak.
    kesz = {"daemon": True, "job": None, "last": {"name": "film", "save_path": "/x"}}
    check("kész letöltésnél a törlés lehetséges", gomb_allapotok(kesz)["torol"], True)
    check("kész letöltésnél nincs mit megszakítani", gomb_allapotok(kesz)["megszakit"], False)
    check("kész letöltés mellett új indítható", gomb_allapotok(kesz)["indit"], True)
    check(
        "üres állapotban nincs mit törölni",
        gomb_allapotok({"daemon": True, "job": None, "last": None})["torol"],
        False,
    )

    # --- Megszakadt letöltés: a felület magától elindítja a háttérdémont.
    # (Összeomlás vagy gépleállás után a mentett állapot megvan, de a démon áll.)
    megszakadt = {"daemon": False, "job": {"state": "downloading"}}
    check("megszakadt letöltéshez elindítjuk a démont", demon_inditas_kell(megszakadt), True)
    check(
        "amíg indul, nem indítjuk újra",
        demon_inditas_kell(megszakadt, inditas_fut=True),
        False,
    )
    check(
        "sikertelen indítás után nem próbálkozunk körbe-körbe",
        demon_inditas_kell(megszakadt, mar_probaltuk=True),
        False,
    )
    check(
        "szüneteltetett munkát nem indítunk el magunktól",
        demon_inditas_kell({"daemon": False, "job": {"state": "paused"}}),
        False,
    )
    check(
        "hibára futott munkát sem",
        demon_inditas_kell({"daemon": False, "job": {"state": "error"}}),
        False,
    )
    check(
        "futó démonhoz nincs teendő",
        demon_inditas_kell({"daemon": True, "job": {"state": "downloading"}}),
        False,
    )
    check("munka nélkül nincs mit indítani", demon_inditas_kell({"daemon": False}), False)
    # Az időzített szünet végén magától kell folytatódnia: ehhez futnia kell a
    # démonnak (például gépújraindítás után).
    check(
        "időzített szünethez elindítjuk a démont",
        demon_inditas_kell({"daemon": False, "job": {"state": "paused", "paused_until": 9e9}}),
        True,
    )

    # --- A haladás alatti sorok: amit a README ígér, annak ott is kell lennie.
    oszt = {"state": "seeding", "total_bytes": 1000, "downloaded": 1000, "uploaded": 1500}
    check("megosztásnál a feltöltés is látszik",
          "feltöltve: 1.46 KiB (arány: 1.50)" in reszlet_szoveg(oszt), True)
    check("megosztásnál nincs hátralévő idő", "hátralévő" in reszlet_szoveg(oszt), False)
    tolt = {"state": "downloading", "hash_errors": 3, "error": "baj van"}
    check("a hibás darabok száma látszik", "hibás darab érkezett: 3" in reszlet_szoveg(tolt), True)
    check("a hiba látszik", "hiba: baj van" in reszlet_szoveg(tolt), True)
    check("letöltésnél van hátralévő idő", "hátralévő" in reszlet_szoveg(tolt), True)

    # --- Kilépéskor ne ígérjünk olyat, ami nem fog megtörténni.
    def kerdes(state, demon=True, **mezok):
        return kilepes_kerdes({"daemon": demon, "job": dict(mezok, state=state)})

    check("kilépés letöltés közben", "tovább fut" in kerdes("downloading"), True)
    check("kilépés megosztás közben", "megosztás" in kerdes("seeding"), True)
    check("kilépés szünet közben", "szünetelni fog" in kerdes("paused"), True)
    check("kilépés időzített szünetnél", "folytatódik" in kerdes("paused", paused_until=9e9), True)
    check("kilépés hiba után", "tovább fut" in kerdes("error"), False)
    check("kilépés álló démonnál", "tovább fut" in kerdes("downloading", demon=False), False)

    # --- Elrontott gui.json: a felület ettől még induljon el.
    gui_json = cfgmod.path(cfgmod.GUI_NAME)
    for rossz in ('["lista"]', '"szoveg"', '{"cel": 5}', "nem json"):
        gui_json.write_text(rossz, encoding="utf-8")
        check(f"elrontott gui.json ({rossz})", gui_beallitas_olvasas(), {})
    gui_json.unlink()

    # A gombok is igazodnak ahhoz, hogy fut-e a démon.
    check("álló démonnál a Folytatás aktív", gomb_allapotok(megszakadt)["folytat"], True)
    check("álló démonnál a Szünet inaktív", gomb_allapotok(megszakadt)["szunet"], False)
    check(
        "futó démonnál a Szünet aktív",
        gomb_allapotok({"daemon": True, "job": {"state": "downloading"}})["szunet"],
        True,
    )

    # Windowson a .venv-ből induló Python nem találja magától a Tcl/Tk-t.
    with tempfile.TemporaryDirectory() as alap:
        os.makedirs(os.path.join(alap, "tcl", "tcl8.6"))
        os.makedirs(os.path.join(alap, "tcl", "tk8.6"))
        regi = {k: os.environ.pop(k, None) for k in ("TCL_LIBRARY", "TK_LIBRARY")}
        try:
            check(
                "Windowson beállítja a Tcl/Tk könyvtárat",
                tcl_kornyezet(base=alap, windows=True),
                {
                    "TCL_LIBRARY": os.path.join(alap, "tcl", "tcl8.6"),
                    "TK_LIBRARY": os.path.join(alap, "tcl", "tk8.6"),
                },
            )
            os.environ.pop("TCL_LIBRARY", None)
            os.environ.pop("TK_LIBRARY", None)
            check("máshol nem nyúl hozzá", tcl_kornyezet(base=alap, windows=False), {})
            os.environ["TCL_LIBRARY"] = "/mar/be/van/allitva"
            check("meglévő beállítást nem ír felül", tcl_kornyezet(base=alap, windows=True), {})
        finally:
            for kulcs, ertek in regi.items():
                os.environ.pop(kulcs, None)
                if ertek is not None:
                    os.environ[kulcs] = ertek

    # A Python 3.14 Windows-telepítője már a Tcl/Tk 9-et hozza.
    with tempfile.TemporaryDirectory() as alap:
        os.makedirs(os.path.join(alap, "tcl", "tcl9.0"))
        os.makedirs(os.path.join(alap, "tcl", "tk9.0"))
        os.makedirs(os.path.join(alap, "tcl", "tcllib"))  # ez nem a Tcl könyvtára
        regi = {k: os.environ.pop(k, None) for k in ("TCL_LIBRARY", "TK_LIBRARY")}
        try:
            check(
                "a Tcl/Tk 9 mappáit is megtalálja",
                tcl_kornyezet(base=alap, windows=True),
                {
                    "TCL_LIBRARY": os.path.join(alap, "tcl", "tcl9.0"),
                    "TK_LIBRARY": os.path.join(alap, "tcl", "tk9.0"),
                },
            )
            check("másodszorra már nem nyúl hozzá", tcl_kornyezet(base=alap, windows=True), {})
        finally:
            for kulcs, ertek in regi.items():
                os.environ.pop(kulcs, None)
                if ertek is not None:
                    os.environ[kulcs] = ertek

    # Az indító konzolját az ablak megnyitása után végleg elengedjük: amíg a
    # folyamathoz tartozik, a Windows visszahozhatja a felület elé (például
    # amikor beállítás mentésekor újraindul a háttérdémon).
    hivasok = []
    regi_jelzo = os.environ.pop(KONZOL_JELZO, None)
    try:
        check(
            "saját terminálból indítva nem válunk le",
            konzol_elengedes(windows=True, levalaszto=lambda: hivasok.append(1) or True),
            False,
        )
        check("ilyenkor semmit nem hívunk", hivasok, [])
        os.environ[KONZOL_JELZO] = "1"
        check(
            "az indító konzolját elengedjük",
            konzol_elengedes(windows=True, levalaszto=lambda: hivasok.append(1) or True),
            True,
        )
        check("egyszer, a leválasztóval", hivasok, [1])
        check(
            "Windowson kívül nincs mit tenni",
            konzol_elengedes(windows=False, levalaszto=lambda: hivasok.append(1) or True),
            False,
        )
        check("máshol sem hívunk semmit", hivasok, [1])
    finally:
        os.environ.pop(KONZOL_JELZO, None)
        if regi_jelzo is not None:
            os.environ[KONZOL_JELZO] = regi_jelzo

    check("méret formázás", human_bytes(1536), "1.50 KiB")
    check("idő formázás", human_time(3725), "1ó 2p")

    cfgmod.save_config(
        dict(cfgmod.load_config(), listen_port=random.randint(20000, 40000), idle_timeout=30)
    )

    torrent = torrent_keszit(MUNKA / "adatok" / "csomag", MUNKA / "teszt.torrent")
    celmappa = MUNKA / "cel"
    celmappa.mkdir()
    # A fájlok már a helyükön vannak: a letöltés az ellenőrzéssel azonnal kész lesz.
    shutil.copytree(MUNKA / "adatok" / "csomag", celmappa / "csomag")

    app = App()
    # Induláskor még nem tudjuk, fut-e a démon: a jelzés piros.
    check("a démonjelző induláskor piros", szin(app.demon_pont), PONT_PIROS)
    check("a portjelző induláskor piros", szin(app.port_pont), PONT_PIROS)
    porgeti(app, 0.5)
    check("ablak címe", app.title(), "Torrent letöltő")
    check("induláskor nincs munka", app.megszakit_gomb.instate(["disabled"]), True)

    # --- egy kirajzolási hiba nem állíthatja meg örökre a frissítést
    eredeti_rajz = app._allapot_kirajzol
    kivetelek = []

    def rossz_rajz(_status):
        app._allapot_kirajzol = eredeti_rajz
        raise KeyError("próba")

    app.report_callback_exception = lambda tipus, *_a: kivetelek.append(tipus.__name__)
    app._allapot_kirajzol = rossz_rajz
    var(app, lambda: bool(kivetelek), 15, "az előidézett kirajzolási hiba")
    app.utolso_status = {}
    app._allapot_frissites()
    var(app, lambda: bool(app.utolso_status), 15, "frissülés a kirajzolási hiba után")
    check("a hiba nem veszett el", kivetelek, ["KeyError"])
    del app.report_callback_exception

    # --- hibás forrás: hibaüzenet, nem indul letöltés
    app.forras_valtozo.set("ez-nem-letezik.torrent")
    app.cel_valtozo.set(str(celmappa))
    hibak_elott = list(HIBAK)
    import tkinter.messagebox as mb

    eredeti = mb.showerror
    latott = []
    mb.showerror = lambda *a, **k: latott.append(a)
    app._inditas()
    # A forrást a háttérszál olvassa be (egy URL lassú lehet): a hibaüzenet
    # rövid idő múlva érkezik, addig az ablak nem fagy be.
    var(app, lambda: bool(latott), 10, "hibaüzenet hibás forrásnál")
    mb.showerror = eredeti
    check("hibás forrásnál hibaüzenet", bool(latott), True)
    check("hibás forrásnál nincs munka", allapot(), None)
    check("a hibás forrás a mezőben marad", app.forras_valtozo.get(), "ez-nem-letezik.torrent")
    HIBAK[:] = hibak_elott

    # --- valódi indítás: a démon elindul, a fájlok ellenőrzése lefut
    app.forras_valtozo.set(str(torrent))
    app.cel_valtozo.set(str(celmappa))
    app._inditas()
    check("indítás után a mentett célmappa",
          (cfgmod.read_json(cfgmod.path(cfgmod.GUI_NAME)) or {}).get("cel"), str(celmappa))
    var(app, lambda: client.ping() is not None, 40, "a háttérdémon elindulása")
    var(app, lambda: allapot() is not None or app.utolso_naplo, 40, "a letöltés megjelenése")
    porgeti(app, 1.5)
    check("letöltés közben a szünet gomb aktív vagy már kész",
          app.szunet_gomb.instate(["!disabled"]) or allapot() is None, True)

    # --- kész: alapállapot, a napló és a felirat frissül
    var(app, lambda: allapot() is None and cfgmod.read_json(cfgmod.path(cfgmod.LAST_NAME)),
        60, "az ellenőrzés befejezése és alapállapot")
    # Munka közben másodpercenként frissül: ennyi idő alatt látszania kell.
    var(app, lambda: app.utolso_status.get("last"), 2.5, "a kész letöltés kirajzolása")
    check("kész letöltés után nincs aktív munka", app.megszakit_gomb.instate(["disabled"]), True)
    check("kész letöltés után indítható új", app.indit_gomb.instate(["!disabled"]), True)
    check(
        "kész letöltés fájljai törölhetők maradnak",
        app.torol_gomb.instate(["!disabled"]),
        True,
    )
    check("a démonjelző zöld, amíg fut a démon", szin(app.demon_pont), PONT_ZOLD)
    # A port állapota a géptől függ (router, peerek), ezért itt csak azt
    # nézzük, hogy a démon jelentése megérkezett; a színeket lent, ismert
    # állapottal ellenőrizzük.
    check(
        "a portjelző a démon jelentését mutatja",
        str(app.port_cimke.cget("text")) not in ("", "a háttérdémon nem fut"),
        True,
    )
    alap_allapot = dict(app.utolso_status)  # a többi felirat maradjon a valódi
    app._allapot_kirajzol(dict(alap_allapot, port={
        "port": 6881, "figyel": True, "nyitva": True, "atiranyitas": ["UPnP"], "bejovo": True,
    }))
    check("nyitott portnál a jelző zöld", szin(app.port_pont), PONT_ZOLD)
    check("a felirat megmondja, miből tudjuk",
          app.port_cimke.cget("text"), "nyitva (kívülről TCP-kapcsolat érkezett)")
    app._allapot_kirajzol(dict(alap_allapot, port={
        "port": 6881, "figyel": True, "nyitva": False, "atiranyitas": ["UPnP"], "bejovo": False,
    }))
    check("ha csak a router igazolta vissza, a jelző sárga", szin(app.port_pont), PONT_SARGA)
    app._allapot_kirajzol(dict(alap_allapot, port={
        "port": 6881, "figyel": False, "figyeles_hiba": "foglalt", "nyitva": False,
        "atiranyitas": ["UPnP"], "bejovo": False,
    }))
    check("ha nem is figyelünk, a router válasza mit sem ér", szin(app.port_pont), PONT_PIROS)
    app._allapot_kirajzol(dict(alap_allapot, port={
        "port": 6881, "figyel": True, "nyitva": False, "atiranyitas": [], "bejovo": False,
    }))
    check("meg nem erősített portnál a jelző piros", szin(app.port_pont), PONT_PIROS)
    check("a napló megjelent az ablakban", "démon elindult" in app.utolso_naplo, True)
    check("a felirat a kész letöltésről szól",
          "elkészült" in str(app.allapot_cimke.cget("text")), True)

    # --- új letöltés indítása, majd szüneteltetés és megszakítás
    masik = torrent_keszit(MUNKA / "adatok2" / "masik", MUNKA / "masik.torrent")
    app.forras_valtozo.set(str(masik))
    app.cel_valtozo.set(str(MUNKA / "cel2"))
    app._inditas()
    var(app, lambda: allapot() is not None, 40, "a második letöltés megjelenése")
    porgeti(app, 0.3)
    check("sikeres indítás után a forrás mező üres", app.forras_valtozo.get(), "")
    app._szunet()
    var(app, lambda: (allapot() or {}).get("state") == "paused", 20, "szüneteltetés")
    porgeti(app, 1.2)
    check("szünet után a folytatás gomb aktív", app.folytat_gomb.instate(["!disabled"]), True)
    app._folytatas()
    var(app, lambda: (allapot() or {}).get("state") == "downloading", 20, "folytatás")

    # A megszakítás saját párbeszédet nyit (nem messagebox): a teszt a valódi
    # ablakot nyitja meg, és a gombot nyomja meg helyettünk.

    # "Mégse": a letöltés érintetlen marad.
    with valaszol_a_kerdesre(rendben=False):
        app._megszakitas(True)
    porgeti(app, 0.5)
    check("Mégse után a letöltés megmarad", allapot() is not None, True)

    with valaszol_a_kerdesre(rendben=True) as megnyitott:
        app._megszakitas(True)
    check("a megszakítás megkérdezte a fájlok sorsát", megnyitott.fajlokkal, [True])
    var(app, lambda: allapot() is None, 30, "megszakítás a fájlokkal")
    maradek = [p for p in (MUNKA / "cel2").rglob("*") if p.is_file()]
    check("a fájlok törlődtek", maradek, [])

    app.destroy()
    client.stop_daemon()

    if HIBAK:
        print(f"\n{len(HIBAK)} ellenőrzés bukott el: {', '.join(HIBAK)}")
        print(f"munkakönyvtár: {MUNKA}")
        return 1
    shutil.rmtree(MUNKA, ignore_errors=True)
    print("\nA grafikus felület tesztjei rendben.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
