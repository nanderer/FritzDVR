# Fritz!DVR TODO

Stand: 2026-06-23 19:22 CEST

## Nächster größerer Umbau: robuste Same-Frequency-Aufnahmen

Ziel: Aufnahmen auf derselben DVB-Frequenz sollen stabiler und planbarer laufen, ohne laufende Aufnahmen unnötig zu unterbrechen.

### Gewünschtes Zielmodell

- Intern zwischen zwei Ebenen unterscheiden:
  - Frequenz-Capture: ein physischer FRITZ!Box-Stream pro Frequenz/IP.
  - Logische Aufnahme: eine Sendung/ein Sender, die aus einem Frequenz-Capture erzeugt wird.
- Erwartbare parallele oder spätere Aufnahmen auf derselben Frequenz schon vor Start erkennen.
- Beim Start eines Frequenz-Captures direkt alle benötigten PIDs bis zum geplanten Ende mit aufnehmen, solange die FRITZ!Box-/Bandbreiten-Limits eingehalten werden.
- Aus dem gemeinsamen Roh-TS nachträglich einzelne Aufnahme-Dateien pro logischer Aufnahme erzeugen.
- Wenn während einer laufenden Aufnahme unerwartet ein Sender auf derselben Frequenz dazukommt:
  - wenn freie Kapazität vorhanden ist: neuen erweiterten Stream starten,
  - kurze Überlappung erzeugen,
  - alten Stream danach stoppen,
  - Segmente anhand der Überlappung so sauber wie möglich verbinden.

### Aktueller Stand

- Aktuell werden zusätzliche PIDs bei laufendem Stream durch Neustart des `rtsp_dump` übernommen.
- Dadurch entstehen `.part*.ts`-Segmente.
- Normale aufeinanderfolgende Segmente werden per Byte-Join verbunden.
- Wenn bei einer Einzelaufnahme mehrere Segmente existieren und echte zeitliche Überschneidung erkannt wird, ist ein Clean-Join vorbereitet:
  - Overlap wird per Video-PTS erkannt,
  - Folgesegment wird entsprechend getrimmt,
  - Ausgabe wird wieder als TS erzeugt.
- Shared-Multiplex-Aufnahmen bleiben vorerst beim Byte-Join, damit nicht versehentlich andere Sender aus dem gemeinsamen TS entfernt werden.
- Änderung wirkt erst nach Worker-Neustart; Dienst wurde dafür nicht neu gestartet.

### Offene Arbeit

1. Datenmodell erweitern:
   - Capture-Objekte separat von Recording-Objekten speichern/verwalten.
   - Recording zeigt auf Capture + Zeitfenster + Sender-PIDs.
2. Scheduler umbauen:
   - gleiche Frequenzen im Voraus gruppieren,
   - PIDs für erwartbare Aufnahmen vorab in den Capture aufnehmen,
   - konservative Konfliktwarnung trotzdem beibehalten.
3. Make-before-break implementieren:
   - neuen erweiterten Capture parallel starten,
   - Overlap-Zeit messen,
   - alten Capture erst nach erfolgreichem neuen Capture stoppen.
4. Finalisierung:
   - aus gemeinsamen Captures pro logischer Aufnahme eigene TS-Datei erzeugen,
   - dabei Sender-PIDs, PAT/PMT und Zeitfenster sauber behandeln.
5. Qualitätssicherung:
   - Join-Grenzen mit `qualitycheck.py` prüfen,
   - sichtbare Artefakte und A/V-Sync an Testdateien manuell kontrollieren,
   - Statusseite um Capture-vs-Recording-Sicht erweitern.

### Aufwandsschätzung

- Minimal/pragmatisch: ca. 4–7% weekly.
- Robust und sauber getestet: ca. 8–15% weekly.
- Produktionsnah mit echtem TS-Smart-Splice ohne Re-Encoding: ca. 15–25% weekly.

Empfohlener nächster Schritt: erst Minimalversion umsetzen, messen, dann entscheiden ob vollständiges Capture-/Recording-Modell nötig ist.
