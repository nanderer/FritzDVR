# Fritz!DVR

Alpha-Version eines lokalen DVR für FRITZ!Box Cable und ähnliche SAT>IP-/DVB-C-Hardware.

Fritz!DVR liest Senderlisten und DVB-EIT-EPG-Daten aus der Box, speichert sie lokal in SQLite und bietet eine Weboberfläche zum Anschauen des Programms, Planen von Aufnahmen und Streamen fertiger oder laufender Aufnahmen.

Status: **Alpha**. Das Projekt läuft auf einem realen FRITZ!Box-Cable-Setup, ist aber noch nicht breit gegen verschiedene FRITZ!OS-Versionen, Netzwerke und SAT>IP-Geräte getestet. Tests, Fehlerberichte und Mitentwicklung sind ausdrücklich willkommen.

## Disclaimer

Fritz!DVR ist ein privates Hobbyprojekt und wird ohne jede Garantie bereitgestellt. Nutzung auf eigenes Risiko.

Es gibt keinen Anspruch auf Funktion, Datenintegrität, Verfügbarkeit, Support, Fehlerbehebung oder Schadensersatz. Der Autor haftet nicht für ausgefallene Aufnahmen, beschädigte Dateien, Datenverlust, Fehlkonfigurationen, Netzwerkprobleme, volle Festplatten, Störungen an FRITZ!Box/SAT>IP-Hardware oder sonstige direkte oder indirekte Schäden.

Dieses Projekt ist nicht mit AVM verbunden, nicht von AVM unterstützt, nicht von AVM geprüft und kein offizielles AVM-Produkt.

FRITZ!, FRITZ!Box, FRITZ!OS und weitere AVM-Produktnamen sind Marken oder eingetragene Marken der AVM Computersysteme Vertriebs GmbH bzw. der jeweiligen Rechteinhaber. Die Namen werden hier nur beschreibend verwendet, um kompatible Geräte/Funktionen zu benennen.

Bitte beachte außerdem lokale Gesetze, Senderbedingungen und Rechte Dritter beim Aufnehmen, Speichern und Weiterverwenden von TV-/Radio-Inhalten.

## Lizenz

Fritz!DVR ist freie Software unter der **GNU General Public License Version 2 only**.

SPDX-License-Identifier: `GPL-2.0-only`

Das bedeutet ausdrücklich GPLv2-only, nicht „GPLv2 or later“. Die GPLv3 oder spätere Versionen gelten für dieses Projekt nicht automatisch.

Der vollständige Lizenztext liegt in [COPYING](COPYING).

## Funktionen

- Senderlisten direkt von der FRITZ!Box/SAT>IP-Box abrufen.
- DVB-EIT-EPG erfassen und in SQLite speichern.
- Weboberfläche mit Programm, Suche, Aufnahmen, Auto-Aufnahmeregeln und Konfliktanzeige.
- Manuelle und EPG-basierte Aufnahmen.
- Vorlauf/Nachlauf, Standard: 6 / 16 Minuten.
- Stream-Links als M3U für VLC/MPV.
- Laufende Aufnahmen zeitversetzt streamen.
- Statusseite mit laufenden Aufnahmen, Streams, Ports, Bitraten und Plattenplatz.
- Optional mehrere lokale IPv4-Adressen nutzen, damit eine FRITZ!Box Cable mehrere Tuner stabil parallel liefern kann.
- Qualitätstest-Script für TS-Dateien.

## Voraussetzungen

- Linux-Host im selben Netz wie die FRITZ!Box/SAT>IP-Box.
  - ich hab das ding unter debian 12 entwickelt aber ich denke alles wo die noetige software verfuegbar ist geht
- Python 3.11 oder neuer empfohlen.
- `ffmpeg` und `ffprobe`.
- `flock`, `pgrep`, `curl` für Setup/Status.
- Aktivierte DVB-C/SAT>IP-Funktion der Box.

Debian/Ubuntu-Beispiel:

```sh
sudo apt install python3 ffmpeg curl util-linux procps
```

## Schnellstart

```sh
git clone <repo-url>
cd <repo>
./install.sh
``
Aber bedenke der install.sh wurde noch nie erfolgreich getestet also i guess you are on your own (just have a look at the config)...
 
Das Setup fragt nach:

- URL/IP der FRITZ!Box oder SAT>IP-Box, z. B. `http://fritz.box`
- Aufnahmeverzeichnis
- Webserver-Port
- maximale parallele Streams
- optional lokale Quell-IPs für mehrere parallele FRITZ!Box-Sessions

Danach schreibt es `fritz_epg/config.json`, scannt Sender/EPG und startet den Dienst.

Weboberfläche:

```text
http://localhost:8090/
```

Starten:
```
./run.sh start
```
oder einfach ``../run.sh``

Status:

```sh
./run.sh status
```

Stoppen:

```sh
./run.sh stop
```

Neustarten:

```sh
./run.sh restart
```

## Konfiguration

Lokale Konfiguration liegt in `fritz_epg/config.json` und wird nicht veröffentlicht. Vorlage:

```sh
cp config.example.json config.json
```

ach ja der alte unterordner war fritz_epg der neue ist bei mir FritzDVR, wie auch immer einfach den teil weg lassen wenn du schon relativ im richtigen ordner bist...

Wichtige Felder:

```json
{
  "fritzbox_url": "http://fritz.box",
  "bind": "0.0.0.0", //#127.0.0.1 wenn nicht von aussen erreichbar sein soll, alternativ die ip einer bestimmten netzwerkkarte (auf routern z.B.)
  "port": 8090, //lokaler port des webinterrfaces
  "import_interval_hours": 6, //intervall fuer epg update 
  "epg_capture_seconds": 200, #wie lange auf einer frequenz fuer epg geblieben wurde, 200 hat sich als stabiel auserkoren, aber ist sicher nicht der weissheit letzter schluss, zu lange ist zeitverschwendung, zu kurz hast du dann nur epg vom vormittag oder so
  "padding_before_minutes": 6, #standartzeit vor aufname
  "padding_after_minutes": 16, #standartzeit nach aufname 
  "max_parallel_recordings": 1, #die Fritzbox Cable die ich mein eigen nenne erlaubtr pro ip nur ein stream, wenn du also nicht mehrer ips auf die karte legst kann dein dvr trots 4 verfuegbarer (in meinen fall fb c6490) nur einen stream, startet man ein neuer bricht der andere ab, das hat sich den ersten tag bei mir fuerchterlich aufgeschaukelt und ich dachte GPT 5.5 codex waere zu bloed bis ich es selbst mit vlc getestet habm dann war das verhalten ziemlich schnell klar
  "recording_source_ips": [],
  "recordings_dir": "./recordings",
  "database": "./data/epg.sqlite3"
}
```

ach ja, streng genommen erlauben jsons keine comments in den hier angegebenen formen also den teil der mit // oder # beginnt weglassen!

`recording_source_ips` kann leer bleiben. Dann nutzt der Host seine normale Quell-IP. Für mehrere parallele FRITZ!Box-Cable-Streams sind zusätzliche lokale IPv4-Adressen oft stabiler.

## Mehrere parallele FRITZ!Box-Cable-Streams

In Tests verhielt sich die FRITZ!Box Cable stabiler, wenn pro lokaler Client-IP nur eine aktive SAT>IP-Session läuft. Mehrere parallele Streams von derselben lokalen IP können je nach FRITZ!OS/RTP-Session-Verhalten zu verdrängten Sessions, kurzen Teilsegmenten oder lückenhaften Aufnahmen führen.

Beispiel für drei zusätzliche lokale IPs außerhalb des DHCP-Bereichs (einer Fritzbox auf default):

```sh
sudo ip addr add 192.168.178.201/24 dev eth0
sudo ip addr add 192.168.178.202/24 dev eth0
sudo ip addr add 192.168.178.203/24 dev eth0
```

sowas gehoert natuerlich fuer einen stabielen betrieb in die /etc/rc.local oder wo auch immer hin das es beim reboot neu gemacht wurde, man kann auch networkmanager verwenden aber das ist mir zu neu und ipup ist mir zu komtliziert und debian spezifisch also mach ichs halt so, solange die ips da sind bevor die zweite aufzeichnung startet ist alles gut. Ach ja bei virtualisierung aufpassen, kein nat und switch/hv/etc.. muss mehr als eine ip pro mac erlauben und so (kein problem bei ner normalen box im lan wie hier), wlan bridges sind auch manchmal problematisch aber man benutzt eh kabel fuer sowas (!)...

Danach in `config.json`:

```json
"max_parallel_recordings": 4,
"recording_source_ips": [
  "192.168.178.50",
  "192.168.178.201",
  "192.168.178.202",
  "192.168.178.203"
]
```

Interface, IPs und DHCP-Bereich müssen zum eigenen Netz passen. Die erste Adresse ist üblicherweise die normale IP des DVR-Hosts.

## Autostart

Einfacher Start ohne systemd:

```sh
.//run.sh
```

Optional als systemd-User-Service:

```sh
./install-systemd-user.sh
```

Status danach:

```sh
systemctl --user status fritz-dvr.service
```

Die Datei `fritz-epg.service` ist nur eine Template-/Beispieldatei mit Platzhaltern. Das Install-Script erzeugt die echte User-Service-Datei mit absoluten Pfaden.

## Laufzeitdaten

Diese Dateien/Ordner sind lokal und werden nicht veröffentlicht:

- `config.json`
- `data/`
- `logs/`
- `recordings/`
- `*.qualitycheck`

SQLite-Datenbank, Logs und Aufnahmen gehören nicht ins Repository.

## Sicherheit

Die Weboberfläche hat aktuell keine Anmeldung. Fritz!DVR sollte nur in einem vertrauenswürdigen Heimnetz laufen oder hinter einem eigenen Reverse Proxy mit Authentifizierung betrieben werden.

Nicht direkt ins Internet hängen.

## Statusseite und Hardware-Erkennung

`/status` zeigt laufende und bald startende Aufnahmen, aktive Streams, Ports, Einzel-/Gesamtbitrate und Plattenplatz.

Der Hardware-Name wird dynamisch erkannt (nicht getestet):

- bevorzugt per UPnP/IGD/TR-064 Description auf Port `49000`
- Fallback über den HTML-Titel der Box
- letzter Fallback: Hostname/IP aus `fritzbox_url`

## Entwicklung / bekannte Baustellen

Siehe [TODO.md](TODO.md).

Wichtigster geplanter Umbau: interne Trennung von physischem Frequenz-Capture und logischer Aufnahme. Dadurch sollen Aufnahmen auf derselben DVB-Frequenz noch stabiler zusammengefasst und später sauber pro Sendung/Sender ausgeschnitten werden.

## Manuelle Befehle

Einmaliger EPG-Import:

```sh
python3 -m fritz_epg.app --config fritz_epg/config.json --import-once
```

Web und Worker gemeinsam im Vordergrund:

```sh
python3 -m fritz_epg.app --config fritz_epg/config.json
```

Nur Worker:

```sh
python3 -m fritz_epg.app --config fritz_epg/config.json --role worker
```

Nur Web:

```sh
python3 -m fritz_epg.app --config fritz_epg/config.json --role web
```

Qualitätscheck einer TS-Datei:

```sh
python3 -m fritz_epg.qualitycheck /pfad/zur/aufnahme.ts
```

## Mithelfen

Hilfreich sind besonders:

- spread the word
- Erzaehle es einen freund.
- Installiere es dir und teste es durchgaengig auf stabilitaet
- review the code for ( security ) flaws
- test it with arch, fedora, rasperry pi, whatever meinetwegen auch wsl und osx (aber ohne mich)
- baue einen auth mechanismus so das man es ins internet haengen kann
- Tests mit anderen FRITZ!Box-Cable-Modellen und FRITZ!OS-Versionen.
- Tests mit anderer SAT>IP-Hardware.
- Rückmeldungen zu EPG-Lücken, Aufnahmeabbrüchen und A/V-Sync.
- Beispiel-Logs und `qualitycheck`-Ausgaben zu problematischen TS-Dateien. (zumindest sagt das die KI, natrlich nuer wenn du ansonsten perfekten empfang hast und derarige probleme z.B. nicht auftreten wenn du mit vlc aufzeichnest)
