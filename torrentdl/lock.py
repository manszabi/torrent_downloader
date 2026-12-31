"""Egypéldányos zár: csak egy démon futhat egy adatkönyvtárral.

A zárat az operációs rendszer tartja, ezért összeomlás (SIGKILL, áramszünet)
után magától felszabadul – nem marad hátra „ragadt" zárfájl.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import time
from pathlib import Path
from typing import IO

if sys.platform == "win32":  # pragma: no cover - Windowson fut
    import msvcrt
else:
    import fcntl


def read_pid(path: Path) -> int | None:
    """A zárfájlba írt folyamatazonosító, vagy None, ha nincs / olvashatatlan.

    Windowson a zár az első bájtra vonatkozik, és ott ez KÖTELEZŐ zár: amíg él,
    azt a bájtot más leíró nem is olvashatja – egy egyszerű `read_text()` a
    fájl elejéről indulva sharing violation hibára futna. Ezért (ahogy az írás
    is: lásd `_write_pid`) a zárolt bájt UTÁN kezdünk olvasni.
    """
    kezdet = 1 if sys.platform == "win32" else 0
    try:
        with Path(path).open("rb") as fh:
            fh.seek(kezdet)
            nyers = fh.read()
    except OSError:
        return None
    talalat = re.search(r"\d+", nyers.decode("utf-8", "replace"))
    return int(talalat.group()) if talalat else None


def pid_alive(pid: int) -> bool:
    """Fut-e még ez a folyamat? (Csak kérdez, nem nyúl hozzá.)"""
    if sys.platform == "win32":  # pragma: no cover - Windowson fut
        # Windowson az os.kill nem kérdez, hanem LELŐ: még a 0-s "jelzés" is
        # TerminateProcess-szé válik. Ezért a folyamat leírójából olvassuk ki,
        # hogy fut-e még.
        import ctypes  # noqa: PLC0415

        SYNCHRONIZE = 0x0010_0000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
        leiro = kernel.OpenProcess(
            SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not leiro:
            return False
        try:
            kod = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(leiro, ctypes.byref(kod)):
                return False
            return kod.value == STILL_ACTIVE
        finally:
            kernel.CloseHandle(leiro)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def tartja_meg_valaki(path: Path) -> bool:
    """Van-e még élő démon a zárfájl mögött.

    A leálló démon a vezérlőcsatornáját már bezárta (nem válaszol pingre), de a
    zárat csak a mentések végén engedi el – addig egy új példány azonnal
    kilépne. Ezt a köztes állapotot mutatja ki ez a függvény. Összeomlás után a
    zárfájl ottmaradhat, ezért a folyamatot magát is megkérdezzük.

    A folyamatazonosító önmagában kevés: a rendszer újra kiosztja (a gép
    újraindítása után egy egészen más program kaphatja meg), Linuxon pedig egy
    kilőtt, de még be nem gyűjtött gyermekfolyamat is "élőnek" látszik. Ezért a
    zárat magát is kipróbáljuk.
    """
    pid = read_pid(path)
    if pid is None or not pid_alive(pid):
        return False
    return _zarolva(path)


def _zarolva(path: Path) -> bool:
    """Tartja-e valaki a zárat (egy pillanatra megpróbáljuk megszerezni)."""
    try:
        with Path(path).open("r+b") as handle:
            if sys.platform == "win32":  # pragma: no cover - Windowson fut
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                # A fájl lezárásával (a "with" végén) a próbazár is megszűnik.
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except OSError:
        return True  # valaki tartja (vagy meg sem nyitható: tekintsük foglaltnak)
    return False


# Ennyiszer próbáljuk megszerezni a zárat, ennyi szünettel. Egy futó példányt ez
# nem ér utol, viszont áthidalja azt a pillanatot, amíg egy másik folyamat a
# zárat kipróbálja (lásd `_zarolva`).
ZAR_PROBAK = 5
ZAR_SZUNET_MP = 0.1


class SingleInstanceLock:
    """Fájlzár. Az `acquire()` hamissal tér vissza, ha már fut egy példány."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.handle: IO[str] | None = None

    def acquire(self) -> bool:
        for hatra in range(ZAR_PROBAK - 1, -1, -1):
            if self._probal():
                return True
            if hatra:
                time.sleep(ZAR_SZUNET_MP)
        return False

    def _probal(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A fájlt szándékosan nyitva tartjuk: a zárolás addig él, amíg a
        # leíró nyitva van (ezért nincs "with" blokk).
        handle = self.path.open("a+")
        try:
            if sys.platform == "win32":  # pragma: no cover - Windowson fut
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not self._ugyanaz_a_fajl(handle):
                    # Amíg a zárra vártunk, az előző tulajdonos elengedte és
                    # törölte a fájlt: a mi zárunk egy már névtelen fájlon ül,
                    # egy új induló pedig a friss fájlt zárolhatná mellettünk.
                    raise OSError("a zárfájlt közben lecserélték")
        except OSError:
            handle.close()
            return False
        self.handle = handle
        self._write_pid()
        return True

    def _ugyanaz_a_fajl(self, handle: IO[str]) -> bool:
        """A nyitott leíró még mindig az útvonalon lévő fájlra mutat-e."""
        try:
            nyitott = os.fstat(handle.fileno())
            jelenlegi = self.path.stat()
        except OSError:
            return False
        return (nyitott.st_dev, nyitott.st_ino) == (jelenlegi.st_dev, jelenlegi.st_ino)

    def _write_pid(self) -> None:
        if self.handle is None:  # pragma: no cover - csak zár után hívjuk
            return
        # Windowson a zárolt első bájt nem írható felül, ezért utána írunk.
        offset = 1 if sys.platform == "win32" else 0
        self.handle.seek(offset)
        self.handle.truncate(offset)
        self.handle.write(("x" if offset else "") + str(os.getpid()) + "\n")
        self.handle.flush()

    def release(self) -> None:
        if self.handle is None:
            return
        if sys.platform == "win32":  # pragma: no cover - Windowson fut
            with contextlib.suppress(OSError):
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            self.handle.close()
            self.handle = None
            # A nyitott fájl itt nem törölhető, ezért csak a lezárás után. Ha
            # közben már egy új példányé, a törlés magától meghiúsul.
            with contextlib.suppress(OSError):
                self.path.unlink()
            return
        # A fájlt MÉG A ZÁR ALATT töröljük. Fordított sorrendnél egy épp induló
        # új példány az elengedés és a törlés között megszerezhetné a zárat, mi
        # pedig az ő zárfájlját törölnénk ki alóla – utána egy harmadik példány
        # is elindulhatna mellette.
        if self._ugyanaz_a_fajl(self.handle):
            with contextlib.suppress(OSError):
                self.path.unlink()
        self.handle.close()  # a zárat a leíró lezárása engedi el
        self.handle = None
