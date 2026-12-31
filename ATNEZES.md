# Átnézés – 2026. december 31.

- **Branch:** `claude/atnezes-2026-12-31`. Az átnézés eredeti részét (a `main` fbe0b1f állapotából) a 14-es számú PR-ral már beolvasztottad. **Azóta egy új javítás van rajta: a „Port nyitva?" jelző**, lásd [a kérdésedre adott választ](#a-kérdésed-miért-írt-nyitva-t-ha-a-port-zárva-van). Ehhez PR nincs, nincs beolvasztva.
- **Verzió:** 1.0.0 → 1.1.0
- **Röviden:** a normál letöltés jól működött, a hibák a „mi van, ha közben elromlik valami" eseteknél voltak. A legfontosabb: ha letöltés közben betelt a lemez, a Folytatás soha többé nem töltött tovább. A lenti hibák nagy részét előidéztem a régi kódon, javítottam, és teszt is került hozzájuk.

A változtatásokat így tudod egyben megnézni:
`https://github.com/manszabi/torrent_downloader/compare/main...claude/atnezes-2026-12-31`

---

## 1. Javított hibák

### Megállt, és nem lehetett továbbvinni

| # | Mi volt a baj | Mikor jön elő | Javítás |
|---|---|---|---|
| 1 | **Tele lemez után a Folytatás nem töltött tovább**, csak a felirat váltott „letöltés"-re | Ha letöltés közben elfogy a hely. A libtorrent ilyenkor „csak feltöltés" módba vált, és magától nem jön ki belőle – a program újraindítása sem segített. | A Folytatás, az ellenőrzés és az újraindítás is törli ezt a módot. |
| 2 | Örökre 0%-on álló „letöltés", hibaüzenet nélkül | Ha a célmeghajtó nem enged ekkora fájlt (**FAT32-es pendrive, 4 GB feletti film**), vagy a célmappa írásvédett. | Megáll, és kiírja az okot. FAT32-nél azt is, hogy másik célmappa kell. |
| 3 | Örökre „ellenőrzés" állapotban maradt | Ha az ellenőrzés közben olvasási hiba történt (haldokló lemez, vírusirtó által fogott fájl). | Legfeljebb háromszor újrapróbálja, aztán megáll és szól. |
| 4 | A háttérdémon el sem indult, és a naplóba sem írt semmit | Hiányos vagy elrontott `job.json`. | Félreteszi `job.json.hibas` néven, és elindul. |
| 5 | A háttérdémon leállt, ha **a rendszerlemez** telt be | Akkor is, ha a letöltés egy másik, üres meghajtóra ment. | Megy tovább, és a mentést újrapróbálja. |
| 6 | „Nem sikerült elindítani a háttérdémont", pedig elindult | Ha összeomlás után a zárfájlban maradt folyamatazonosítót a rendszer már másnak adta. A program 25 másodpercig várt rá, és feladta. | Magát a zárat próbálja ki, nem csak az azonosítót nézi. |
| 7 | Az ablak nem frissült többé, és a gombok sem reagáltak | Egyetlen váratlan hiba a kirajzolás közben. | A frissítés hiba után is folytatódik. |
| 8 | Időzített szünet után nem folytatódott a letöltés | Ha a szünet alatt újraindult a gép. | A felület ilyenkor elindítja a démont. |

### Rossz adatot mutatott vagy mentett

| # | Mi volt a baj | Mikor jön elő | Javítás |
|---|---|---|---|
| 9 | Újraindítás után **a régi torrentet töltötte az új célmappájába** | Ha megosztás közben indítottál új letöltést, és pont akkor futott a rendszeres mentés. | A lezárt torrent késve érkező üzeneteit eldobja, és induláskor is ellenőrzi, hogy a mentés melyik torrenté. |
| 10 | Hiányos letöltés „megosztás" állapotban (pl. 95,9%-on) | Sérült fájl felismerése után szünet + folytatás. | Sérült adat után már nem számít késznek. |
| 11 | A visszakapcsolt DHT / PEX / helyi peer-keresés nem ért semmit | A már futó letöltésnél, akár újraindítás után is. | Mindig a jelenlegi beállítás érvényes. |
| 12 | „Fájlokkal együtt törölve", pedig a fájlok megmaradtak | Ha a torrent nem volt betöltve (pl. leválasztott meghajtó után). | Tényleg töröl. Ha a célmappa nem érhető el, nem enged törölni, és a munka is megmarad. |
| 13 | Egy hibás új torrent lezárta a futó megosztást | Sérült `.torrent` vagy hibás magnet link hozzáadásakor. | Előbb ellenőrzi az újat, csak utána zárja le a régit. |
| 14 | Rossz portot mutatott | Ha a beállított port foglalt, a libtorrent csendben a következőt nyitja meg. A routeren kézzel nyitott port ilyenkor hiába van nyitva. Windowson, ha egy másik program kizárólagosan foglalja a portot (vagy a Hyper-V, WSL, Docker fenntartja), IPv4-en egyáltalán nem nyílik meg, a program mégis úgy mutatta, mintha figyelne rajta. | A valódi portot mutatja, és kiírja, hogy a beállított foglalt. Ha nem nyitható meg, ezt írja ki, az okkal együtt, és hogy állíts be másikat. |
| 15 | Nagy sebességkorlátból 1 kB/s vagy korlátlan lett | 2 097 151 kB/s felett (32 bites túlcsordulás). | Nem fogad el ilyen értéket. |
| 16 | Összeomlás után elvesztek a torrent webes forrásai | Olyan torrentnél, amelyik weboldalról is tölt (`url-list`). | A `.torrent` pontos másolatát őrzi meg. |
| 17 | Magnet linknél „hiányzó/sérült adatot talált: 0 B" | Ellenőrzés, mielőtt a torrent adatai megérkeztek. | Azt írja ki, ami igaz: még nincs mit ellenőrizni. |

### A kérdésed: miért írt „nyitva"-t, ha a port zárva van?

**A sejtésed pontos volt.** A program a libtorrent `has_incoming_connections` jelzőjét nézte, és az az UDP-n (uTP) jött kapcsolatra is igazra vált. Azt pedig a router zárt port mellett is beengedi, ha a program az illetőt UDP-n már megszólította, és a DHT folyamatosan ezt teszi.

Egy elszigetelt próbahálózatban (otthoni gép – zárt router – idegen gép az interneten) a régi programmal így játszódott le:

| Az idegen gép próbálkozása | Eredmény | A régi program kiírása |
|---|---|---|
| TCP a 6881-es portra | nem jut be | piros, nincs megerősítve |
| UDP, mielőtt a program megszólította | nem jut be | piros, nincs megerősítve |
| UDP, miután a program egyszer megszólította | **bejut** | **zöld, „nyitva (bejövő kapcsolat érkezett)"** |
| TCP ezután is | nem jut be | zöld marad |

Javítás: „nyitva" és zöld pont **csak akkor van, ha az internetről TCP-n jött kapcsolat**. Az otthoni hálózatból jövő kapcsolat sem számít. Ha csak UDP-n jöttek, a program ezt írja: „nincs megerősítve (csak UDP-kapcsolat jött, az zárt porton is bejut)". Ugyanebben a hálózatban kinyitott TCP-porttal az első külső kapcsolatra azonnal zöldre váltott.

Biztonsági teendőd ettől nincs: a kijelzés volt téves, a port zárva volt.

### Forrás megadása, indítás

| # | Mi volt a baj | Mikor jön elő | Javítás |
|---|---|---|---|
| 18 | A Windows „Másolás elérési útként" parancsával bemásolt út nem működött | Az idézőjelek miatt. | Levágja őket. |
| 19 | Szóközös vagy ékezetes `.torrent` cím hibával elszállt, a félbeszakadt letöltést pedig elfogadta | `.torrent` URL megadásakor. | A címet kódolja, a csonka fájlt visszautasítja, a hibás címre érthető üzenetet ad. |
| 20 | Az indító nem tudta megjavítani a `.venv` mappát | Ha az a Python, amivel készült, eltűnt vagy frissült. | Észreveszi, és újra létrehozza. |
| 21 | Az `inditas.bat` ablaka üzenet nélkül eltűnt | Ha a Python összeomlott (negatív kilépési kód). | Megáll, így látszik a hiba. |
| 22 | A libtorrent betöltési hibájának nem maradt nyoma | Pl. hiányzó DLL Windowson. | Az ok az indító ablakában és a naplóban is látszik. |

Kisebbek: a rendszeróra visszaugrása nem állítja le a mentéseket; a feltöltött mennyiség nem nullázódik újraindításkor; az ablak egy frissen indított letöltést azonnal másodpercenként frissít (eddig akár 3 másodpercig a régi állapot látszott); kis torrentnél megszűnt egy fölösleges 5 másodperces várakozás minden ellenőrzés végén; a `pause` / `resume` / `check` nem indít démont, ha nincs letöltés; a `status -w` nem ír vezérlőkódot fájlba.

---

## 2. Viselkedésváltozások – ezekre figyelj

1. **Törlés a fájlokkal leválasztott meghajtónál:** eddig eltűnt a letöltés a listáról, a fájlok pedig maradtak. Most hibát kapsz, és a munka megmarad, amíg vissza nem csatlakoztatod a meghajtót (vagy a fájlok törlése nélkül szakítod meg).
2. **A megosztásnál a feltöltött mennyiség** mostantól az összes eddigi feltöltés, nem csak a démon utolsó indítása óta számolt.
3. **Az ablak bezárásakor** a kérdés az állapothoz igazodik: szünetelő vagy hibára futott letöltésnél már nem állítja, hogy „tovább fut a háttérben".
4. **Szünet közben kért ellenőrzés** továbbra is csak a folytatáskor indul, de ezt most ki is írja.
5. **A „Port nyitva?" pont UPnP-nél nem lesz rögtön zöld, hanem sárga:** „a router megnyitotta (UPnP), kívülről még nem igazolt". Az első külső TCP-kapcsolatra vált zöldre. Ha tartósan sárga marad, valószínűleg a szolgáltató is címfordít (CGNAT), vagy két router van egymás mögött.

---

## 3. Modernizálás, rendbetétel

- Új tesztfájl: `tests/motor_test.py`, 24 hibatűrési teszt kb. 10 másodperc alatt. A régi (`main`) kódon egyik sem megy át.
- A felület most tényleg kiírja a feltöltött mennyiséget és a hibás darabok számát; a README ezt eddig is ígérte.
- A típusellenőrzés (mypy) a jelölés nélküli függvényeket is nézi.
- CI: `actions/checkout` és `actions/setup-python` v7.
- README: az új hibaesetek, a port kijelzése és a korlátok felső határa.

---

## 4. Amit nem változtattam meg, de érdemes eldöntened

1. **Windows leállításakor a háttérdémon nem kap jelzést**, ezért minden gépújraindítás után teljes ellenőrzés fut. Biztonságos, de nagy torrentnél percekig tart. Megoldható lenne egy rejtett ablakkal, ami figyeli a kijelentkezést – vagy kikapcsolható a `verify_after_crash` beállítással.
2. **Python 3.10:** a támogatása 2026 októberében lejárt. Kivehető a CI-ből és a `pyproject.toml`-ból, ha egyik gépeden sem használod.
3. **Python 3.14:** a libtorrenthez a PyPI-n továbbra sincs hozzá kész csomag, ezért maradt a 3.13-as felső határ.
4. **A „Megosztás a letöltés után" kikapcsolása** a már futó megosztást nem zárja le, csak a következő letöltésre érvényes.
5. **Linuxon lecsatolt kötet:** ha a csatolási pont mappája megmarad, a program nem tudja megkülönböztetni az üres mappától, és oda kezdene tölteni.
6. **`last.json`:** a program írja, de semmi nem olvassa vissza. Elhagyható.
7. **A kész letöltés törlése** (`discard`) parancssorból nem érhető el, csak a felületről. Ez a `todo` fájlodban is szerepel.

---

## 5. Ellenőrzés

| Mit | Eredmény |
|---|---|
| Teljes tesztkészlet (motor, hibatűrés, felület valódi ablakkal, indító, parancsfájl) | rendben, Linuxon, Python 3.12, libtorrent 2.1.3 |
| ruff, mypy | hibátlan |
| Tele lemez | valódi, 6 MB-os fájlrendszeren előidézve: régi kód 55%-on állt, az új befejezte |
| `inditas.bat` | Wine alatt lefuttatva 0, 1 és negatív kilépési kóddal |
| „Port nyitva?" | próbahálózatban, valódi címfordítással: zárt porttal piros, nyitott porttal zöld, UPnP és NAT-PMP után (`miniupnpd` útválasztó-programmal) sárga, majd külső TCP-kapcsolatra zöld |
| GitHub CI (Linux + Windows, Python 3.10–3.13) | mind a 8 környezetben zöld; a Windows-futás hozta elő a 14. pont windowsos felét (az első két futás ezért piros) |

**Amit nem tudtam kipróbálni:** valódi Windowson a kézi használatot (FAT32-es pendrive, vírusirtó, meghajtó leválasztása), fizikai routert (csak útválasztó-programot), és több órás, nagy letöltést.
