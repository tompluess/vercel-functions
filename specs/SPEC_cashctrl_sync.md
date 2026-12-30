# SPEC: Moco → CashCtrl

Status: **freigegeben am 29.12.2026.** Schreibzugriffe auf CashCtrl, Moco, Bexio und Vercel brauchen weiterhin je ein eigenes OK.

Legende: **D** = steht fest, **E** = Entscheid (Stand in Kapitel 18), **T** = Test in der Testorganisation, der ein eigenes OK braucht.

## 1. Ziel

Moco-Ausgaben und Moco-Rechnungen kommen als Belege in CashCtrl an und bleiben dort so lange wie möglich aktuell. Zahlungen aus der Buchhaltung und nicht übernommene Änderungen sind in Moco sichtbar. Das Repo unterstützt danach Bexio und CashCtrl nebeneinander, pro Vercel-Projekt konfiguriert.

**Nicht Teil davon:** Bankimport (camt), Löhne, manuelle Buchungen, Jahresabschluss, Import 2023 bis 2026. Das bleibt bei den Skripten in `cashctrl-automation` oder in der Oberfläche.

## 2. Heute und neu

| Thema | Bexio heute | CashCtrl neu |
|---|---|---|
| Beleg erkennen | Lieferantenname + Rechnungsnummer des Lieferanten; Kundenrechnungen gar nicht | Belegnummer = Moco-Nummer |
| Person erkennen | Name | Nummer |
| Positionen | nur die erste (Ausgaben), eine Sammelposition (Rechnungen) | alle |
| Änderungen | Ausgabe nur solange Entwurf, Rechnung nie | solange CashCtrl es zulässt (Kapitel 6) |
| Archivierte Ausgaben | übersprungen | werden weiter abgeglichen |
| Rechnungsstatus | nur `sent` | `sent`, `overdue`, `partially_paid`, `paid` |
| Verbuchen | eigener Schritt | jeder Status einer Einkaufsrechnung bucht |
| Zahlung | Zahlungsausgang automatisch angelegt | Zahlungsdatei von Hand, mit Erinnerung (E7) |
| Rückmeldung | Kommentar | Kommentar, Label, echte Moco-Zahlung |

## 3. Feststehende Regeln

- **D1** Belegnummer in CashCtrl = Moco-Nummer (`identifier`).
- **D2** Personen über die Nummer: Kunden mit `identifier` der Firma (Form `K0000`), sonst `MOCO-<Firmen-Id>`. Nie über den Namen.
- **D3** Der Steuercode wird für jede Position bewusst bestimmt. «Kein Code» ist nur bei ausdrücklich 0% erlaubt, nie als Folge eines Fehlers.
- **D4** HTTP 200 mit `"success": false` ist ein Fehler.
- **D5** `update.json` leert weggelassene Felder: immer zuerst lesen, dann vollständig zurückschreiben.
- **D6** Belege mit Status «Zahlung beauftragt» werden nicht überschrieben.
- **D7** Der Sync löscht in CashCtrl nie etwas.
- **D8** Anmeldung mit API-Key über Basic Auth. Weiterleitungen werden abgelehnt, damit der Key nie an einen anderen Host geht.
- **D9** Die Bexio-Endpunkte bleiben bis zum Ende des Parallelbetriebs in Betrieb. Geändert wird daran nur der Test-Filter (E3) und der Schutz vor eigenen Änderungen (E15).

## 4. Betrieb auf Vercel

### 4.1 Projekte

`cashctrl-prod` und `cashctrl-test` sind Platzhalter. Die echten Projektnamen enthalten die Moco-Subdomain und stehen darum nicht im Repo.

| Projekt | Zweck | Buchhaltung |
|---|---|---|
| `vercel-functions` (besteht) | PVcontracting bis zum Ende des Parallelbetriebs | Bexio |
| `cashctrl-prod` (neu) | PVcontracting ab Beginn des Parallelbetriebs | CashCtrl, produktiv |
| `cashctrl-test` (neu) | Test | CashCtrl, Testorganisation |
| zweites Projekt (besteht) | andere Moco-Instanz | keine |

**E1, entschieden: eigenes Testprojekt, kein Staging-Branch.** Alle Projekte hängen am selben Repo mit `main` als Produktions-Branch. Ein Merge nach `main` deployt automatisch in alle Projekte, auch in die produktiven (Continuous Deployment, wie heute).

- `cashctrl-test` hat dadurch eine feste, öffentliche Webhook-URL, eigene Variablen und einen eigenen Zeitplan. Es unterscheidet sich von `cashctrl-prod` nur durch die Variablen.
- **Test vor dem Merge:** Der Feature-Branch wird per CLI direkt in die Produktionsumgebung von `cashctrl-test` deployt. Die Webhook-URL bleibt gleich. Der nächste Merge nach `main` ersetzt diesen Stand wieder.
- Weil ein Merge sofort produktiv ist, muss der Test vorher abgeschlossen sein. Neue Endpunkte bleiben ohne Webhook und Variablen wirkungslos, sie lassen sich also gefahrlos vorab mergen.

**E2, entschieden: alles zieht um.** Am Ende des Parallelbetriebs übernimmt `cashctrl-prod` alle Endpunkte dieser Moco-Instanz: CashCtrl, OCR, Brevo, Zeiteinträge. Bis dahin bleiben OCR, Brevo und Zeiteinträge in `vercel-functions`. Jeder Moco-Entwurf darf nur von einem Projekt per OCR verarbeitet werden.

### 4.2 Test-Belege

Eine Variable pro Projekt steuert den Umgang mit dem Label «Test» (Gross-/Kleinschreibung egal):

| `MOCO_TEST_TAG_FILTER` | Verhalten |
|---|---|
| `exclude` | Belege mit «Test» werden übersprungen, Info im Log, kein Telegram |
| `only` | nur Belege mit «Test» werden verarbeitet, alle anderen übersprungen |
| `all` | kein Filter, alle Belege werden verarbeitet |

Die Variable ist nicht Pflicht, der Standard ist `exclude`. Ein anderer Wert führt zu einem Fehler 500, damit ein Tippfehler nicht still als `exclude` gilt. **`cashctrl-test` läuft seit dem 30.12.2026 bewusst mit `all` und Stichtag 01.12.2026**, damit auch echte Ausgaben geprüft werden. Jede Ausgabe ab dem Stichtag, die in Moco erstellt oder geändert wird, geht damit in die Testorganisation und erhält in Moco ein CashCtrl-Label. Vor dem produktiven Start müssen diese Labels weg, sonst sieht eine Ausgabe übernommen aus, die im produktiven Account fehlt. Mit `only` verarbeitet das Projekt nur Belege mit «Test», und die Telegram-Meldungen beginnen mit `[TEST]`. Der Filter gilt auch für die direkte Übergabe nach OCR.

**E3, entschieden: Der Filter kommt zuerst in die produktiven Bexio-Endpunkte** (Ausgaben und Rechnungen), als erster eigener PR. Ohne ihn landet jede Test-Ausgabe in der echten Bexio-Buchhaltung, gebucht und bei vorhandener IBAN mit Zahlungsausgang.

Grenzen des Labels:

- Moco lässt beim Erfassen einer Ausgabe kein Label zu, der erste Webhook kommt also immer ohne «Test» (30.12.2026). Darum zuerst **ohne Lieferant** speichern, dann das Label setzen und erst danach den Lieferanten. Ohne Lieferant legt Bexio nichts an.
- Test-Ausgaben nie über Posteingang oder Sammelupload erfassen: Das löst die produktive OCR aus, die eine Ausgabe ohne «Test» anlegen und an Bexio übergeben kann. Bei Rechnungen ist das unkritisch, weil sie erst nach dem Versand laufen.
- Trägt ein Beleg «Test» und existiert schon in der produktiven Buchhaltung, bleibt er dort. Der Sync meldet das per Telegram.
- Per OCR erstellte Ausgaben tragen kein «Test». OCR bleibt im Testprojekt ohne Webhook und wird über die bestehenden Skripte geprüft.
- Test-Belege verbrauchen echte Moco-Nummern und erscheinen in Moco-Auswertungen, bis sie dort gelöscht sind.

### 4.3 Umgebungsvariablen

| Name | Inhalt | Pflicht |
|---|---|---|
| `MOCO_SUBDOMAIN`, `MOCO_API_KEY`, `MOCO_WEBHOOK_SECRET` | wie heute | ja |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | wie heute | ja |
| `CASHCTRL_SUBDOMAIN`, `CASHCTRL_API_KEY` | Organisation und Key des API-Benutzers | ja |
| `MOCO_TEST_TAG_FILTER` | `exclude`, `only` oder `all` | nein, Standard `exclude` |
| `CASHCTRL_SYNC_FROM_DATE` | frühestes Belegdatum, z. B. `2027-01-01` | ja |
| `CASHCTRL_PRIVATE_ACCOUNT_MAP` | JSON: Moco-Benutzer-Id → Kontokorrentkonto | ja, nur Ausgaben |
| `CASHCTRL_EXCLUDED_CUSTOMER_IDS` | Ids der Moco-Firmen, durch Komma getrennt, deren Rechnungen nicht übernommen werden (Aktivierungen) | nein |
| `EXPENSE_HANDOFF_TARGET` | Übergabe nach OCR: `bexio`, `cashctrl`, `bexio,cashctrl` oder `none` | nein, Standard = heutiges Verhalten |
| `CRON_SECRET` | schützt und aktiviert den täglichen Abgleich | nur in `cashctrl-prod` und `cashctrl-test` |

Der produktive CashCtrl-Key steht nur in der Umgebung «Production», nie in «Preview».

## 5. Endpunkte und Ablauf

| Endpunkt | Auslöser | Zweck |
|---|---|---|
| `POST /api/cashctrl-expense-sync` | `Purchase` create, update, delete | Ausgabe → Einkaufsrechnung oder Gutschrift |
| `POST /api/cashctrl-invoice-sync` | `Invoice` create, update, delete | Rechnung → Verkaufsrechnung |
| `POST /api/cashctrl-company-sync` | `Company` update | vorhandene Person aktualisieren |
| `GET /api/cashctrl-reconcile` | Montag bis Freitag per Vercel Cron Job, zusätzlich von Hand | Abgleich in beide Richtungen (Kapitel 9) |

Authentisierung, Zeitfenster und Fehlerantworten laufen über die bestehende gemeinsame Pipeline.

### 5.1 Schritte pro Beleg

1. Webhook prüfen, Id lesen.
2. **Beleg frisch aus Moco lesen.** Moco garantiert die Reihenfolge der Webhooks nicht. Der Inhalt des Webhooks dient nur als Auslöser, verarbeitet wird immer der aktuelle Stand.
3. Filter: Test-Label, Belegdatum, «Review pending», Status, Betrag 0, ausgeschlossene Firma.
4. Beleg in CashCtrl über die Nummer suchen. Mehr als ein Treffer: abbrechen und melden.
5. Soll-Zustand berechnen. Ist er gleich wie beim letzten Sync, hier aufhören.
6. Person sicherstellen (Kapitel 8).
7. Neuer Beleg: **unmittelbar vor dem Anlegen nochmals suchen**, dann anlegen. Vorhandener Beleg: ändern.
8. Zurücklesen, Total mit Moco vergleichen und **nach doppelten Nummern suchen** (5.3).
9. PDF anhängen, Zahlungsreferenz und Bankkonto setzen.
10. Bei privat bezahlten Ausgaben die Zahlung buchen, mit denselben Kontrollen vor und nach dem Schreiben.
11. Label und bei Bedarf Kommentar in Moco setzen.

Jeder Schritt prüft zuerst, ob er schon erledigt ist. Bricht der Ablauf nach Schritt 7 ab, holt der nächste Aufruf den Rest nach.

### 5.2 Zehn-Sekunden-Grenze

Moco wartet höchstens 10 Sekunden auf eine Antwort und wiederholt danach den Webhook. Das ist sehr wahrscheinlich eine Ursache der doppelten Bexio-Belege: Der erste Aufruf läuft noch, während der zweite schon sucht und nichts findet. Eine zweite Ursache ist der heutige Suchschlüssel: Ändert jemand Lieferantenname oder Rechnungsnummer, findet der Sync den alten Beleg nicht mehr. Beides ist aus Code und Doku abgeleitet, nicht mit Logs belegt.

**E4, entschieden 30.12.2026: synchron, ohne Warteschlange.** Gemessen am 30.12.2026 auf Vercel (Region Frankfurt), mit allen Aufrufen an Moco: neuer Beleg 6.5 s beim ersten Lauf nach einer Pause, 3.5 s mit zwei Positionen und PDF, Änderung 1.6 s, Löschung 0.5 s.

Der Sync schreibt die Dauer jedes Laufs ins Log. Liegen Werte über 8 Sekunden, wäre Vercel Queues die Alternative: sofort antworten, im Hintergrund verarbeiten. Robuster, aber noch Beta und eine weitere Komponente.

### 5.3 Parallele Webhooks

**CashCtrl nimmt doppelte Belegnummern an** (T1, 29.12.2026): nacheinander und gleichzeitig, beide Male mit `success: true` und ohne Warnung. Die Belegnummer schützt also nicht vor Duplikaten, das muss der Sync selbst tun.

**E5, entschieden: keine Sperre, dafür Kontrollen.** Der Sync kommt ohne Redis und ohne Warteschlange aus:

1. **Vor dem Anlegen:** Alle langsamen Schritte (Moco lesen, Person, Steuercodes) laufen vorher. Zwischen der letzten Suche und dem Anlegen liegt nur noch dieser eine Aufruf, im Test rund 0.1 Sekunden.
2. **Direkt danach:** Der Sync sucht die Nummer nochmals. Laufen zwei Aufrufe gleichzeitig, sieht mindestens der spätere beide Belege. Melden soll nur der Aufruf, dessen Beleg die höhere Id hat. So kommt genau eine Meldung.
3. **Jeden Werktag:** Der Abgleich sucht nach doppelten Nummern (9.3).

**Bei einem Duplikat** löscht der Sync nichts (D7). Er macht es sichtbar:

- **Moco:** Label «CashCtrl prüfen» und ein Kommentar mit der Belegnummer, Links zu beiden Belegen und dem Hinweis, welcher zu löschen ist.
- **Telegram:** ❌-Meldung mit denselben Angaben. Sie geht auch raus, wenn Label oder Kommentar in Moco scheitern.
- **Sync:** Solange es zwei Belege gibt, ändert er keinen davon. Der tägliche Abgleich meldet den Fall jeden Werktag nochmals per Telegram, bis er behoben ist.

**Beheben:** Ein Beleg wird in CashCtrl von Hand gelöscht. In der Regel ist es der spätere. Ist an einem schon eine Zahlung gebucht oder beauftragt, bleibt dieser. Der nächste Webhook oder der tägliche Abgleich findet nur noch einen Beleg, ersetzt «CashCtrl prüfen» durch «CashCtrl» und hält das in einem Kommentar fest.

Das ist dringend, weil sonst beide Belege in die nächste Zahlungsdatei kommen könnten.

**Personen:** Bei Kunden und Lieferanten lehnt CashCtrl eine doppelte Nummer ab: «Die Nr. wird schon von einer anderen Person verwendet.» (geprüft am 29.12.2026, nacheinander). Der Sync sucht dann nochmals und verwendet die vorhandene Person. Gleichzeitige Aufrufe sind hier nicht getestet.

**Gleichzeitige Änderungen:** Zwei Aufrufe können sich beim Ändern überholen, dann steht kurz ein älterer Stand in CashCtrl. Der tägliche Abgleich korrigiert das, weil `sync-hash` und Moco nicht mehr übereinstimmen.

**Die Suche braucht immer ein Geschäftsjahr** (geprüft am 29.12.2026). Ohne `fiscalPeriodId` liefert `order/list.json` nur das aktuelle Jahr und die noch offenen Belege aus dem Vorjahr. Ein bezahlter Beleg aus dem Vorjahr fehlt, und der Sync würde ihn nochmals anlegen. Der Sync sucht darum ausdrücklich im Jahr des Belegdatums sowie im Jahr davor und danach, falls vorhanden. So findet er einen Beleg auch, wenn sein Datum über den Jahreswechsel verschoben wurde. Ein offener Beleg erscheint in zwei Jahren, gezählt wird deshalb nach der Id. Dasselbe gilt für die Suche nach `moco-id` und den täglichen Abgleich.

### 5.4 Fehlerantworten

| Fall | Antwort | Telegram |
|---|---|---|
| CashCtrl oder Moco nicht erreichbar, 5xx, 429 | 502, Moco wiederholt | nein |
| Beleg doppelt angelegt | 200 mit `ok: false` | ja, ❌ |
| `success: false`, 4xx, interner Fehler | 200 mit `ok: false` | ja, ❌ |
| 401/403 von CashCtrl (Key oder Rechte) | 200 mit `ok: false` | ja, ❌ |
| fachlich übersprungen | 200 mit `skipped` | je nach Fall, Kapitel 10 |

**Wiederholungen von Moco** tragen den Zeitstempel des ersten Versuchs, der Abstand wächst (30.12.2026 beobachtet: 21 s, 35 s, 1, 2, 5 und 12 Minuten). Bis dahin lehnte die Prüfung alles ab, was älter als 5 Minuten war, die späteren Versuche gingen also verloren. Neu gelten Webhooks 24 Stunden, auf allen Endpunkten.

Nach einem Timeout beim Schreiben ist offen, ob CashCtrl den Beleg angelegt hat. Der nächste Versuch findet ihn über die Nummer.

## 6. Wie lange Änderungen ankommen

Hier widersprechen sich zwei Vorgaben: «so lang wie möglich synchronisieren» und «ab Zahlung beauftragt nicht mehr überschreiben». Vorschlag:

| Zustand in CashCtrl | Änderung in Moco |
|---|---|
| Offen, ohne Zahlung | alles wird übernommen |
| Zahlung beauftragt | nichts wird übernommen. Der tägliche Abgleich holt die Änderung nach, sobald der Beleg bezahlt ist |
| Teilweise oder ganz bezahlt | nur wenn Person, Datum und Total gleich bleiben: Konto, Aufteilung der Positionen, Steuercode, Texte |
| Monat in CashCtrl abgeschlossen | nichts wird übernommen |
| In CashCtrl von Hand geändert | nichts wird übernommen (E6) |
| Storniert | nichts wird übernommen |

Wird eine Änderung nicht übernommen, erhält der Beleg in Moco das Label «CashCtrl prüfen» und einen Kommentar mit Grund und Unterschied, dazu geht eine Telegram-Meldung raus.

**MWST:** Eine Änderung an Konto oder Steuercode verändert auch bereits eingereichte Quartale. Als Schutz dient der Monatsabschluss in CashCtrl (`fiscalperiod/complete_months`). Nach dem Einreichen der MWST werden die drei Monate von Hand abgeschlossen, danach lehnt CashCtrl Änderungen und neue Belege ab (T4): «Der Monat Januar ist abgeschlossen und kann nicht mehr verändert werden.» Das gilt auch, wenn nur der Text ändert. Die Antwort enthält keinen Fehlercode. Der Sync prüft darum vor dem Schreiben `closedMonthIds` des Geschäftsjahrs, statt den Meldungstext auszuwerten. Der Sync öffnet nie einen Monat. Von Hand geht das über `fiscalperiod/reopen_months`; `complete_months` mit leerer Liste meldet Erfolg, öffnet aber nichts.

Ein bezahlter Beleg behält nach `update.json` Zahlung und Status, und die Buchung wechselt auf das neue Konto und den neuen Steuercode (T3). Geprüft ist das mit einer von Hand gebuchten Zahlung. Ob auch die Verknüpfung mit einer importierten Bankzahlung bleibt, ist offen. Geht sie verloren, gilt für bezahlte Belege dieselbe Regel wie für «Zahlung beauftragt».

**E6, entschieden: Handkorrekturen in CashCtrl bleiben**, zum Beispiel wenn die Treuhand ein Konto ändert. Der Sync überschreibt sie nicht. **Angepasst am 30.12.2026:** Ändert eine Korrektur nur Konto, Steuercode, Datum, Frist oder Texte, löst sie keine Meldung aus. Erst wenn sich der Beleg auch in Moco ändert und der Sync diese Änderung deswegen nicht schreiben kann, erhält Moco «CashCtrl prüfen» mit dem Unterschied, dazu geht eine Telegram-Meldung raus. Das Label verschwindet, sobald beide übereinstimmen oder die Änderung in Moco zurückgenommen ist.

Der Preis dafür: Ein in CashCtrl korrigiertes Konto bleibt in Moco unbemerkt falsch.

**Ausnahme sind Felder, die die Zahlung verändern.** Hier genügt die Korrektur allein für «CashCtrl prüfen», weil Geld an den Falschen, in falscher Höhe oder gar nicht fliessen könnte:

| Feld in CashCtrl | Grund |
|---|---|
| IBAN, Lieferant | anderes Konto, anderer Empfänger |
| Total, Belegart | falsche Höhe oder Richtung |
| Zahlungsreferenz | Zahlung lässt sich nicht oder falsch zuordnen |
| Storniert oder gelöscht | Rechnung bleibt unbezahlt |

Bei Rechnungen an Kunden zählen nur Kunde, Total und «storniert oder gelöscht». Gefunden werden solche Abweichungen durch den täglichen Abgleich (9.3). Eine gewollte Änderung wird in Moco nachgetragen, dann verschwindet das Label.

**In CashCtrl gelöscht:** Der Sync legt den Beleg erst wieder an, wenn ein Mensch die Ausgabe in Moco ändert. Bei Webhooks mit `X-Moco-Origin: api`, zum Beispiel durch das eigene Label, und beim täglichen Abgleich meldet er nur.

**Erkennung:** Zwei eigene Felder am Beleg halten den Stand des letzten Syncs fest:

| Feld | Inhalt |
|---|---|
| `moco-id` | interne Id des Belegs in Moco. Nötig bei Löschungen, weil Moco dann nur diese Id schickt |
| `sync-hash` | Prüfsumme des Belegs, wie ihn der Sync zuletzt geschrieben hat: Nummer, Datum, Frist, Person, Text, Positionen mit Konto, Betrag und Steuercode, Zahlungsreferenz, IBAN und die eigenen Zeilen in den Notizen |

Der Sync bildet dieselbe Prüfsumme aus den aktuellen Moco-Daten und aus dem Beleg in CashCtrl:

| Moco passt zum Hash | CashCtrl passt zum Hash | Aktion |
|---|---|---|
| ja | ja | nichts |
| nein | ja | CashCtrl anpassen |
| ja | nein | Korrektur bleibt. «CashCtrl prüfen» nur, wenn sie die Zahlung verändert |
| nein | nein | stimmen beide überein: Hash erneuern. Sonst nicht überschreiben, «CashCtrl prüfen» |

Der Hash beginnt mit einer Versionsnummer. Ändert sich später, was er umfasst, sähen sonst alle vorhandenen Belege wie von Hand korrigiert aus.

Ein unveränderter Webhook hört nach der Suche auf und liest den Beleg nicht. Fehlen am Beleg nur Referenz und IBAN, gilt das als unterbrochener Lauf und wird ergänzt. Erhält die Firma später eine Moco-Nummer, zählt die neue Personennummer nicht als Korrektur. Enthält ein Beleg in CashCtrl etwas, das Moco nicht kennt und ein Update löschen würde (Kostenstellen, Rabatt, Textzeilen, Fremdwährung), wird er nicht überschrieben.

Ein Hash genügt, weil CashCtrl die Werte unverändert zurückgibt (T9), auch Umlaute und Sonderzeichen. Er steht vor dem Speichern fest und geht im selben Aufruf mit. Die IBAN liefert nur `order/document/read.json`, das ist ein zusätzlicher Aufruf. Zeilen, die jemand in CashCtrl unter die Notizen des Syncs schreibt, zählen nicht zur Prüfsumme und bleiben beim Aktualisieren erhalten. `lastUpdatedBy` wäre kein Ersatz, weil auch Bankimport und Zahlungsdatei es ändern.

Die Felder müssen in jeder Organisation einmal angelegt werden. Der Sync findet sie über die Bezeichnung. Gefiltert wird mit dem technischen Namen (`customField<Id>`), und die Belegliste liefert die Werte mit.

**Belege ohne `sync-hash` überschreibt der Sync nie.** Das schützt die Belege 2026: Dort weichen einzelne Beträge, Konten und Codes bewusst von Moco ab.

## 7. Belege

### 7.1 Ausgaben

| Moco | CashCtrl |
|---|---|
| `identifier` | Belegnummer |
| Total positiv / negativ | Kategorie Rechnung / Gutschrift (Einkauf), Beträge immer positiv |
| `date`, `due_date` | Datum, `dueDays` (mindestens 0) |
| `title` + `receipt_identifier` | Beschreibung, ohne Dateiendung, max. 200 Zeichen |
| `items[]` | eine Position pro Moco-Position: Titel, Bruttobetrag, Konto aus der Kategorie, Steuercode |
| `reference` | Zahlungsreferenz (7.3) |
| `file_url` | PDF-Anhang |
| Link, `receipt_identifier`, `info` (Zusatzinfo) | Notizen, je eine Zeile in dieser Reihenfolge (7.3) |

Status: Neue Belege erhalten «Offen», bei Änderungen bleibt der vorhandene Status.

**Steuercode pro Position:**

| Moco | Konto 4xxx | übrige Konten |
|---|---|---|
| 8.1% | VN1 | VN2 |
| 2.6% | VR1 | VR2 |
| 3.8% | VS1 | VS2 |
| 0% | kein Code | kein Code |
| Bezugsteuer | nicht übernehmen, melden | nicht übernehmen, melden |
| Gutschrift auf 15xx, 8.1% | – | VN2G, sobald geklärt |
| anderer Satz oder kein Satz | nicht übernehmen, melden | nicht übernehmen, melden |

- **Bezugsteuer, geändert am 30.12.2026:** Der Sync bucht sie nicht, sondern meldet den Beleg. CashCtrl versteht den Betrag eines Belegs immer inklusive Steuer (T13): Bei einer Rechnung über 100.00 bucht es mit `BN1` und `BN2` 92.51 an den Lieferanten und 7.49 als geschuldete Steuer. Der Lieferant bekäme zu wenig. `isDisplayItemGross` ändert daran nichts. Ausserdem heisst `BN2` «ohne Vorsteuer», nicht «übriger Aufwand». Betroffen sind wenige Fälle, 2026 war die Markierung in Moco beide Male falsch, es waren Warenimporte.
- **Gutschriften auf Anlagekonten:** `VN2G` bucht auch als Beleg richtig: Nettobetrag auf dem Anlagekonto, Steuer auf 1171 im Haben (T5). Offen ist die Freigabe durch die Treuhand, weil Ziffer 405 im MWST-Formular von Hand zu korrigieren ist. Bis dahin werden solche Gutschriften nicht übernommen, sondern gemeldet.
- **Einfuhrsteuer (VZ2)** erkennt der Sync nicht. Solche Belege von Hand erfassen.

**Wird nicht übernommen:**

| Fall | Meldung |
|---|---|
| «Review pending», «Test» (je nach Umgebung), Betrag 0, Datum vor dem Stichtag | nur Log |
| kein Lieferant, kein Konto an einer Position | Telegram und Label |
| Fremdwährung | Telegram und Label. Betrag und Kurs brauchen einen Entscheid, von Hand erfassen (wenige Fälle pro Jahr) |
| Positionen mit gemischten Vorzeichen, oder Summe weicht vom Total ab | Telegram und Label |
| Konto fehlt in CashCtrl | Telegram und Label |

Heute fällt ein unbekanntes Konto still auf 4000 zurück. Neu wird der Beleg gemeldet statt falsch gebucht.

**Privat oder mit Karte bezahlt (E12, entschieden):** Hinter den Zahlungsarten Karte und bar stehen nur private Auslagen, es gibt keine Firmenkarten. Hat eine solche Ausgabe in Moco eine Zahlung, bucht der Sync sie gegen das Kontokorrent des Benutzers und setzt den Beleg auf «Bezahlt». Fehlt der Benutzer in der Zuordnung, bleibt der Beleg offen und wird gemeldet. Dasselbe gilt, wenn in Moco keine Zahlung erfasst ist (2026 bei allen 7 Barausgaben) und bei Rückerstattungen. Kommt später eine Firmenkarte dazu, braucht es vorher eine neue Regel.

### 7.2 Rechnungen

- Übernommen werden `sent`, `overdue`, `partially_paid` und `paid`. Heute gehen Änderungen verloren, sobald eine Rechnung überfällig ist.
- Kunde ist die Firma der Rechnung (`customer_id`), nicht der Kunde des Projekts. Das deckt auch Rechnungen ohne Projekt ab.
- **Positionen:** alle Moco-Positionen vom Typ `item`, ohne optionale. Titel, Texte und Zwischentotale werden nicht übernommen, das Original-PDF hängt am Beleg. **Rechnungen mit Abzügen** (negative Positionen, z. B. Akonto) werden zu einer einzigen Position mit dem Rechnungstitel: Ob CashCtrl negative Positionen annimmt, ist nicht getestet, und Konto und Steuercode sind ohnehin gleich.
- **Erlöskonto:** wie heute aus den Projekt-Labels, für alle Positionen gleich. Trägt die Rechnung selbst das Label «Systemdienstleistung», gilt 3050, unabhängig vom Projekt (entschieden am 30.12.2026, nur für CashCtrl). Ohne passendes Label gilt 3210 mit einer Telegram-Meldung, einmal pro Rechnung. Dasselbe gilt für Rechnungen ohne gültige RF-Referenz.
- **Artikel:** passend zum Erlöskonto, wo einer existiert. Für 3410 und 3480 gibt es keinen, dort bleibt die Position ohne Artikel.
- **Steuercode:** 8.1% → UN1, 0% → UNO. Andere Sätze werden gemeldet.
- **Beträge:** Moco rechnet netto und rundet das Total auf 5 Rappen. Der Sync verteilt das Moco-Total brutto auf die Positionen, der letzte Rappen geht an die grösste. So stimmt das Total immer, ohne Rundungskonto. Rabatte sind darin enthalten.
- **Referenz:** RF-Referenz aus Moco, damit der Bankimport die Zahlung erkennt.
- **Aktivierungen** (Rechnungen an die eigene interne Firma) sind keine Debitoren. Sie werden über `CASHCTRL_EXCLUDED_CUSTOMER_IDS` ausgeschlossen und bleiben Journalbuchungen.
- **Stornorechnungen** (`reversal`) und `ignored`: in der ersten Version nur melden und von Hand als Gutschrift erfassen. Der Status «Storniert» genügt nicht: Bei Einkaufsrechnungen bleibt die Buchung nachweislich bestehen, für Verkaufsrechnungen ist es nicht getestet.
  - Original (`ignored`), falls es in CashCtrl ist: «CashCtrl prüfen», bis jemand das Label entfernt.
  - Stornorechnung: «CashCtrl prüfen», bis jemand nach dem Erfassen der Gutschrift das Label «CashCtrl» setzt.
  - Rechnungen mit negativem Total werden ebenfalls gemeldet statt gebucht.
- **Handkorrekturen (E6):** Bei Rechnungen werden nur Kunde, Total, Storno und Löschung gemeldet. Eine geänderte Referenz bewegt kein Geld.
- **Projekt-Labels** lösen keinen Rechnungs-Webhook aus. Änderungen daran findet der tägliche Abgleich nicht automatisch. Wer nachträglich ein Label ändert, speichert die Rechnung einmal neu oder nutzt das Skript für den Nachtrag.

Rechnungen aus `EnergyCreditNoteService` laufen ohne Änderung über diesen Weg, sobald sie von Hand versendet sind.

### 7.3 Zahlungsreferenz und IBAN

- IBAN der Ausgabe, sonst jene des Lieferanten.
- QR-IBAN: Referenz auf 27 Ziffern mit führenden Nullen ergänzen, Prüfziffer kontrollieren.
- Die IBAN muss bei der Person stehen und am Beleg gewählt sein (`recipientBankAccountId`).
- Fehlt bei einer QR-IBAN eine gültige Referenz, wird der Beleg trotzdem angelegt, mit Telegram und «CashCtrl prüfen». Dasselbe gilt für Überweisungen ohne oder mit ungültiger IBAN. Achtung: CashCtrl nimmt dann ein vorhandenes Konto des Lieferanten, der Beleg kann also trotzdem in eine Zahlungsdatei gelangen.
- RF-Referenz: gilt auch mit normaler IBAN und steht strukturiert in der Zahlungsdatei (geprüft am 29.12.2026).
- **Zusatzinfo** (Mitteilung vom Einzahlungsschein, Freitext): CashCtrl hat dafür kein Feld, das in die Zahlungsdatei geht. Der Sync schreibt sie immer in die Notizen, als neue Zeile nach der Belegnummer des Lieferanten. HTML-Zeichen werden maskiert.
- **Andere Texte im Feld Referenz** (weder QR noch RF) erreichen die Bank ebenso wenig und stehen in derselben Warnung.
- **Warnung «Zusatzinfo geht nicht an die Bank»:** nur wenn die Ausgabe noch zu bezahlen ist, eine Zusatzinfo hat und weder eine gültige QR- noch eine gültige RF-Referenz. Die Bank erhält dann nur unsere Belegnummer als Mitteilung. Der Sync schreibt einen Kommentar in Moco und schickt eine ⚠️-Meldung per Telegram, beides beim Anlegen und wenn sich Zusatzinfo, Referenz oder IBAN ändern. Die Erinnerung an die Fälligkeit (E7) enthält den Hinweis nochmals. Das Label «CashCtrl prüfen» wird nicht gesetzt, weil Moco und CashCtrl übereinstimmen.
- **Neue IBAN bei einem bekannten Lieferanten:** wird als zusätzliches Konto erfasst, nie als Ersatz, und per Telegram gemeldet. Gefälschte Rechnungen mit geänderter IBAN sind ein verbreitetes Betrugsmuster, und die Zahlungsdatei übernimmt die Angaben direkt.

### 7.4 PDF

- Ablauf: `file/prepare` → Upload → `order/update_attachments`. Der Upload geht nur an erwartete Hosts.
- Ausgaben: einmal beim Anlegen, danach nur wenn der Anhang fehlt.
- Rechnungen: Ändert der Beleg, löst derselbe Schreibzugriff das alte PDF vom Beleg, danach kommt das neue dazu. Bricht der Ablauf dazwischen ab, fehlt das PDF sichtbar und der nächste Lauf holt es nach. Von Hand angehängte Dateien bleiben. Ändert in Moco nur ein Text, den CashCtrl nicht führt, bleibt das bisherige PDF.
- Ein fehlgeschlagener Upload lässt den Beleg stehen, wird gemeldet und beim täglichen Abgleich nachgeholt.
- **Speicherplatz:** Die PDFs von 2026 belegen rund 80 MB. 1 GB reicht damit für über zehn Jahre.

## 8. Personen

- Moco ist führend. Übernommen werden Name, Adresse, E-Mail, Telefon, MWST-Nummer, IBAN und ein Link nach Moco.
- Angelegt wird eine Person erst mit ihrem ersten Beleg. `cashctrl-company-sync` aktualisiert nur Personen, die es in CashCtrl schon gibt.
- Zusätze wie «(Lieferant)» am Ende des Namens werden entfernt, weil der Name an die Bank geht.
- Lieferanten haben in Moco keine Nummer, sie behalten `MOCO-<Id>`. Erhält eine Firma später eine Nummer, stellt der Sync die vorhandene Person um, statt eine zweite anzulegen.
- Ist dieselbe Firma in Moco als Kunde und als Lieferant erfasst, gibt es auch in CashCtrl zwei Personen.
- Ids von Adressen und Bankkonten werden beim Schreiben mitgegeben, sonst verlieren Belege ihren Bezug.
- **Personen mit Rolle Mitarbeiter oder Versicherung** ändert der Sync nie. Ihre Lohn- und Vertragsdaten gingen bei einem unvollständigen Update verloren. Änderungen werden gemeldet.
- Nicht lesbare Adresse: Person ohne Adresse anlegen und melden. Der Beleg geht vor.

**E8, entschieden: nur Firmen mit Belegen.** Ansprechpersonen und Firmen ohne Beleg werden nicht übernommen.

## 9. Rückmeldung nach Moco

CashCtrl hat keine Webhooks. Zahlungen findet nur ein regelmässiger Abgleich.

### 9.1 Labels: «Booked» und «Paid»

- **«Booked»** sagt weniger, als es klingt: In CashCtrl ist jede Einkaufsrechnung sofort gebucht. Nützlich ist die Aussage «ist in CashCtrl angekommen, und keine Änderung aus Moco ist offen».
- **«Paid»** würde etwas doppeln, das Moco schon kennt. Moco leitet «bezahlt» aus erfassten Zahlungen ab. Ein Label daneben kann widersprechen und veraltet, wenn eine Zahlung korrigiert wird.

**E9, entschieden:**

| Signal | Bedeutung | Gesetzt von |
|---|---|---|
| Label «CashCtrl» | Beleg ist in CashCtrl, keine Änderung aus Moco ist offen | Sync |
| Label «CashCtrl prüfen» | nicht oder unvollständig übernommen, Kommentar nennt den Grund | Sync, entfernt es selbst wieder |
| Echte Zahlung in Moco (statt «Paid») | in CashCtrl bezahlt, mit Datum und Betrag | täglicher Abgleich |

Die beiden Labels schliessen sich aus. Gesetzt werden sie über `/taggings`, das einzelne Labels ergänzt oder entfernt und die übrigen nicht anfasst. Ob das auch bei Rechnungen und bei gesperrten Rechnungen geht, ist zu prüfen (T12).

**Kommentare** nur beim Anlegen (mit Link), bei «CashCtrl prüfen», wenn der Fall erledigt ist und bei einer Zusatzinfo, die nicht an die Bank geht (7.3). Kein Kommentar pro Aktualisierung.

Die Buchhaltungsexporte von Moco («verbucht») wären eine Alternative zum Label. Sie sind für einen einmaligen Export gedacht und können Belege sperren, was den späteren Änderungen widerspricht.

### 9.2 Zahlungen: camt nur noch einmal abgleichen

Die Bankdatei wird nur noch in CashCtrl importiert. Der tägliche Abgleich liest dort die Zahlungsbuchungen am Beleg und erfasst jede in Moco (`/purchases/payments`, `/invoices/payments`). Damit entfällt der zweite camt-Abgleich in Moco.

- Moco kennt keinen Schutz vor doppelten Zahlungen. Vor dem Schreiben vergleicht der Abgleich Datum und Betrag mit den vorhandenen Zahlungen. Bereits durch OCR erfasste Kartenzahlungen werden so nicht verdoppelt.
- Skonto und Verrechnungen sind ebenfalls Buchungen am Beleg und werden als Zahlung übernommen, sonst bliebe in Moco ein Rest offen.
- Weicht das Total in CashCtrl von Moco ab, bleibt in Moco ein Rest offen oder es ist zu viel bezahlt. Vor der Zahlung meldet das die Kontrolle in 9.3, danach der Abgleich per Telegram, wenn er die Zahlung überträgt.
- Verschwindet eine Zahlung in CashCtrl, wird sie in Moco nicht gelöscht, sondern gemeldet.
- Folgen in Moco: Ausgaben mit Zahlung lassen sich nicht mehr löschen, bezahlte Rechnungen sind gesperrt.
- **Ab Beginn des Parallelbetriebs darf in Moco keine camt-Datei mehr eingelesen werden.**

### 9.3 Täglicher Abgleich

1. **Moco → CashCtrl:** alle seit dem letzten Lauf geänderten Ausgaben und Rechnungen (`updated_after`) durch denselben Sync schicken. Das fängt verpasste Webhooks auf. Belege mit «CashCtrl prüfen» meldet er nicht jedes Mal erneut, ausser Duplikate (5.3).
2. **CashCtrl → Moco:** Belegliste lesen, bei geänderten Belegen Zahlungen übernehmen.
3. **Kontrolle:** doppelte Nummern, Belege mit fehlendem PDF, in Moco oder in CashCtrl gelöschte Belege. Dazu vergleicht er alle noch nicht bezahlten Belege, auch solche mit «Zahlung beauftragt», in den Feldern aus Kapitel 6 mit Moco (IBAN, Lieferant, Total, Zahlungsreferenz, Status). Eine Abweichung führt zu «CashCtrl prüfen» mit Kommentar und Telegram. Das Label zeigt, dass der Fall bekannt ist, darum kommt die Meldung nur einmal. Offene Fälle listet der Abgleich nicht täglich auf, das Label «CashCtrl prüfen» wird in Moco von Hand kontrolliert (entschieden 30.12.2026). Bis auf die IBAN steht alles in der Belegliste, für sie braucht es einen Aufruf pro offenem Beleg. Die Konten der Person zu prüfen genügt nicht, weil der Beleg auf eines davon verweist. Wer eine IBAN ändert und vor dem nächsten Lauf bezahlt, bleibt unbemerkt, dagegen hilft nur die Kontrolle im E-Banking.
4. **Fälligkeiten:** offene Einkaufsrechnungen, die in 5 Tagen fällig werden (E7). Gemeldet wird ein Beleg 5 Tage vor der Fälligkeit, also einmal. Am Montag kommen die Belege dazu, deren Erinnerung auf Samstag oder Sonntag fiel, sie sind also in 3 oder 4 Tagen fällig. Besteht eine Abweichung aus Punkt 3 noch oder fehlt die IBAN, steht das in der Erinnerung.
5. **Telegram:** eine Zusammenfassung, nur wenn etwas zu tun ist.

**Auslöser, entschieden: werktags plus von Hand** (30.12.2026, vorher täglich). Am Wochenende ändert sich wenig, und es spart 2 von 7 Läufen. Was am Freitag nach dem Lauf oder am Wochenende geändert wird, findet er am Montag. Feiertage behandelt er wie Werktage. Ein Vercel Cron Job in `vercel.json` ruft den Endpunkt von Montag bis Freitag einmal pro Tag auf (`1-5` im Feld Wochentag), geschützt mit `CRON_SECRET`. Auf dem Hobby-Plan startet er irgendwann innerhalb der gewählten Stunde (UTC). Nach dem Bankimport startet ein Skript denselben Abgleich sofort.

`vercel.json` gilt für alle Projekte aus diesem Repo. Ohne `CRON_SECRET` antwortet der Endpunkt deshalb sofort mit 200 und tut nichts. Die Variable wird nur in `cashctrl-prod` und `cashctrl-test` gesetzt, nie in `vercel-functions`. Dort liefe der Abgleich im Parallelbetrieb sonst ein zweites Mal und könnte Zahlungen in Moco doppelt erfassen.

Der Lauf merkt sich keinen Stand. Er prüft alles, was in Moco in den letzten 7 Tagen geändert wurde. Unveränderte Belege erkennt er am `sync-hash`. So holt er auch einige ausgefallene Läufe nach.

### 9.4 Keine Endlosschleife

Ein Label über die API löste im Test keinen Webhook aus (T11), bei Zahlungen ist das offen. Kommt doch einer: Der Sync erkennt am unveränderten Soll-Zustand, dass nichts zu tun ist, und schreibt nichts. Labels werden nur gesetzt, wenn sie sich ändern. Den Header `X-Moco-Origin: api` nur zu loggen genügt: Als Filter würde er auch gewollte Änderungen über die API verwerfen.

**E15, entschieden: Die Bexio-Endpunkte überspringen Änderungen, die über die Moco-API entstehen.** Dieselben Webhooks gehen auch an die Bexio-Endpunkte. Falls Label oder Zahlung einen Webhook auslösen (T11):

- **Rechnungen:** keine Duplikate. Der Bexio-Sync gibt die Moco-Nummer als `document_nr` mit, und Bexio lehnt eine schon verwendete Nummer mit 422 ab. Es entsteht aber jedes Mal eine ❌-Meldung in Telegram.
- **Ausgaben:** Die Bexio-Rechnung ist dann meist schon gebucht, jeder zusätzliche Webhook erzeugt eine ⚠️-Meldung. Trifft er ein, während der erste noch läuft, ist ein **Duplikat** möglich, weil dieser Schutz bei Lieferantenrechnungen fehlt. Das Label folgt nur Sekunden nach dem Anlegen, der Fall ist also realistisch.

Darum überspringen beide Bexio-Endpunkte `update`-Webhooks mit `X-Moco-Origin: api` still. Versendete Rechnungen sind davon nicht betroffen, weil sie von Hand versendet werden. Freigegebene Ausgaben aus OCR gehen weiterhin direkt an Bexio.

### 9.5 Gelöscht in Moco

Der Webhook enthält nur die Moco-Id, der Beleg wird über das Feld `moco-id` gefunden. Weil der Sync nie löscht, geht eine Telegram-Meldung mit Link zum CashCtrl-Beleg raus.

## 10. Telegram

Gleiche Regeln wie bei Bexio: Symbol zuerst, Link zu Moco und CashCtrl, keine Meldung bei vorübergehenden Fehlern. Meldungen aus dem Testprojekt beginnen mit «[TEST]».

Der Link öffnet den Beleg direkt: `https://<organisation>.cashctrl.com/#order/document?id=<id>`, gleich für Ausgaben und Rechnungen. CashCtrl dokumentiert diese Adresse nicht, sie stammt aus dem Browser.

| Ereignis | Meldung |
|---|---|
| Beleg angelegt oder geändert | keine (wie heute) |
| Fachlich nicht übernommen (kein Lieferant, kein Konto, Fremdwährung, unbekannter Satz, Bezugsteuer) | ⚠️ |
| Angelegt, aber unvollständig (PDF, Referenz, Kontokorrent) | ⚠️ |
| Änderung nicht übernommen (bezahlt, Monat abgeschlossen, Handkorrektur) | ⚠️ |
| Handkorrektur in CashCtrl, die die Zahlung nicht verändert, ohne Änderung in Moco | keine, nur Log |
| IBAN, Lieferant, Total oder Zahlungsreferenz weicht ab, Beleg in CashCtrl storniert oder gelöscht | ⚠️ |
| Total weicht ab, wenn eine Zahlung nach Moco übertragen wird | ⚠️ |
| Neue IBAN bei bekanntem Lieferanten | ⚠️ |
| Zusatzinfo ohne QR- und ohne RF-Referenz (7.3) | ⚠️ |
| Fehler ohne Aussicht auf Wiederholung | ❌ |
| Täglicher Abgleich mit Befund, bald fällige Belege | ⚠️ gesammelt |
| «Review pending», Test-Filter, Status, Stichtag, Betrag 0 | keine, nur Log |

**Wiederholungen** (30.12.2026): Beim Erfassen kommen mehrere Webhooks innert Sekunden. Dieselbe Meldung zum selben Beleg geht darum innert 10 Minuten nur einmal raus. Danach meldet jeder weitere Webhook sie wieder, solange das Problem besteht, denn ein stilles Telegram soll heissen, dass alles funktioniert hat. Ein anderer Grund oder ein neuer Fall nach «Erledigt» wird sofort gemeldet. Den Zeitpunkt liest der Sync aus seinem letzten Kommentar in Moco. Sind die Kommentare nicht lesbar, meldet er lieber doppelt.

## 11. OCR und Freigabe

- `EXPENSE_HANDOFF_TARGET` bestimmt, wohin freigegebene Ausgaben gehen. Beide Dienste erhalten dieselbe Schnittstelle `sync(purchase)`. Im Parallelbetrieb gehen sie an beide Systeme (`bexio,cashctrl`). Ein Fehler in einem System hält das andere nicht auf. `vercel-functions` braucht dafür die CashCtrl-Variablen.
- Laut `CLAUDE.md` liefert Moco für Ausgaben, die über die API entstehen, kein `Purchase:create`. Die Moco-Doku beschreibt dagegen einen Header für genau solche Ereignisse. Möglich ist auch, dass nur `update` abonniert ist. Zu prüfen in den Moco-Einstellungen. Bis dahin bleibt die direkte Übergabe, der tägliche Abgleich ist das zweite Netz.
- **«Auto» nur bei vollständigen Daten:** `PurchaseReviewGate` erhält eine weitere Bedingung: Fehlt die Rechnungsnummer, wird die Ausgabe mit dem Grund «keine Rechnungsnummer» zurückgehalten. Dasselbe gilt für Überweisungen ohne IBAN. Die Regel wirkt auf allen Instanzen und kann als eigener PR vorgezogen werden.

## 12. Feste Ids

Ids aus der Testorganisation gelten im produktiven Account möglicherweise nicht. Sie stehen darum weder im Code noch in Variablen:

| Objekt | Nachschlagen über |
|---|---|
| Konten | Kontonummer |
| Steuercodes | Code |
| Artikel | Artikelnummer |
| Belegkategorien, Status | Typ (Einkauf/Verkauf) und deutscher Name, Gegenprobe mit `isBook` und `actionId` |
| Personenkategorien | deutscher Name |

Das Ergebnis bleibt im Speicher der laufenden Instanz und wird sonst neu gelesen. Fehlt ein Eintrag oder ist er mehrdeutig, bricht der Sync ab, bevor er etwas schreibt.

## 13. API-Limit

Die AGB nennen 30'000 Aufrufe pro Monat, der Support ein paar tausend pro API-Benutzer, noch nicht festgelegt. Schätzung bei rund 27 Belegen pro Monat:

| Vorgang | CashCtrl-Aufrufe |
|---|---|
| Neuer Beleg | 19 bis 27 |
| Änderung | 15 bis 20 |
| Webhook ohne Änderung | 2 |
| Täglicher Abgleich, Montag bis Freitag | 3 bis 10, dazu 1 pro offenem Beleg für die IBAN (10 bis 20) |
| **Pro Monat** | **rund 1'700 bis 2'900** |

Das passt auch unter die tiefere Angabe, solange Webhooks ohne Änderung früh aufhören. Der Sync loggt die Anzahl Aufrufe pro Lauf. Sync und Importskripte sollten getrennte API-Benutzer haben. Jeder belegt laut AGB einen Benutzerplatz.

## 14. Zahlungsausgang

**E7, entschieden: von Hand, mit Erinnerung.** Die Zahlungsdatei wird wie getestet in CashCtrl erstellt und im E-Banking hochgeladen. Der Sync sorgt dafür, dass Fälligkeit, IBAN und Referenz stimmen. Der tägliche Abgleich meldet per Telegram, welche Belege bald fällig sind: Nummer, Lieferant, Betrag, Fälligkeit, Link und einen Hinweis, falls der Beleg von Moco abweicht. Keine IBAN und keine Zahlungsdatei im Chat.

Eine Zahlung auf eine normale IBAN ohne QR-Referenz steht richtig in der Datei (pain.001.001.09): Betrag, Name, Adresse, IBAN und die Belegnummer als Mitteilung (T7). Geprüft ist nur der Inhalt, nicht die Annahme durch die Bank. Der Lieferant sieht damit unsere Belegnummer, nicht seine Rechnungsnummer. Über die API lässt sich das nicht ändern: Weder der Beleg noch `order/payment/create` hat ein Feld für die Mitteilung.

## 15. Umschaltung

**E10, entschieden: Parallelbetrieb.** Belege ab Datum 01.01.2027 gehen in beide Systeme, bis der Januar 2027 in beiden abgeschlossen und verglichen ist. Das dauert voraussichtlich 4 bis 6 Wochen.

| Phase | Inhalt | Bedingung |
|---|---|---|
| 1 | Test-Filter in den Bexio-Endpunkten (E3) | Spezifikation freigegeben |
| 2 | Tests aus Kapitel 17 in der Testorganisation | OK pro Schreibzugriff |
| 3 | Umsetzung, Feature-Branches vor dem Merge in `cashctrl-test` mit «Test»-Belegen prüfen | Phasen 1 und 2 |
| 4 | Labels «CashCtrl» und «CashCtrl prüfen» aus der Testphase in Moco entfernen, Webhooks von `cashctrl-test` deaktivieren oder dessen Filter auf `only` stellen (4.2). `cashctrl-prod` einrichten, noch ohne Webhooks. In CashCtrl das Geschäftsjahr 2027 und die Felder `moco-id` und `sync-hash` anlegen | Import 2023 bis 2026 fertig, Account freigegeben |
| 5 | Januar-Belege nachtragen: zuerst Probelauf, dann schreiben | Liste geprüft |
| 6 | **Parallelbetrieb:** zusätzliche Webhooks auf `cashctrl-prod`, OCR übergibt an beide | E15 umgesetzt |
| 7 | Januar abschliessen und vergleichen | – |
| 8 | Bexio-Webhooks deaktivieren, OCR, Brevo und Zeiteinträge zügeln | Salden und offene Posten stimmen |

**Regeln im Parallelbetrieb:**

- **Bezahlt wird nur aus CashCtrl.** Der Bexio-Sync bleibt unverändert und legt weiterhin Zahlungsausgänge an. Sie werden schon heute von Hand ausgelöst und in dieser Zeit nicht mehr freigegeben.
- **Übergang:** Januar-Belege, die vorher schon aus Bexio bezahlt wurden, stehen nach dem Nachtrag in CashCtrl als offen. Vor der ersten Zahlungsdatei aus CashCtrl darum zuerst den Bankauszug importieren und die offene Liste prüfen.
- **Bankabgleich:** In CashCtrl und in Bexio, sonst lassen sich die offenen Posten nicht vergleichen. In Moco nicht mehr.
- **Vergleich:** Salden pro Konto, offene Debitoren und Kreditoren, MWST. Bekannte Unterschiede vorher festhalten: Bexio übernimmt nur die erste Position und keine späteren Änderungen.
- **Am Ende:** nicht freigegebene Zahlungsausgänge in Bexio löschen.

- **Nachtrag:** `scripts/cashctrl_backfill.py --from 2027-01-01` nutzt denselben Dienst wie der Webhook. Probelauf ist Standard, Schreiben nur mit ausdrücklicher Angabe der Organisation. Das Skript kann auch einzelne Belege nachholen.
- **Belege 2026:** Vorhandene bleiben unangetastet (kein `sync-hash`). Späte Rechnungen mit Datum 2026 erfasst bis zum Abschluss das bestehende Skript. Nach dem Import kann der Stichtag auf 2026 gesetzt werden, dann legt der Sync fehlende Belege an, ohne vorhandene zu ändern.
- **Weg zurück im Parallelbetrieb:** Die neuen Webhooks deaktivieren. Bexio ist vollständig, es muss nichts nachgetragen werden.
- **Weg zurück danach:** Webhooks in Moco wieder auf das alte Projekt richten, kein Deploy nötig. Belege aus der Zwischenzeit in Moco nochmals speichern, dann holt Bexio sie nach. Schon vorhandene Rechnungen lehnt Bexio über die Nummer ab. Das geht nur bis zum Ende des Bexio-Abos.

## 16. Umsetzung

Eine Klasse pro Datei, nur `urllib`, Dienste mit Fakes getestet.

| Datei | Aufgabe |
|---|---|
| `api/cashctrl_api.py` | HTTP, `success`-Prüfung, 429, Zähler für Aufrufe |
| `api/cashctrl_id_resolver.py` | Ids nachschlagen und zwischenspeichern |
| `api/cashctrl_tax_code_resolver.py` | Steuercode pro Position |
| `api/cashctrl_person_service.py` | Personen anlegen und abgleichen |
| `api/cashctrl_order.py` | Inhalt eines Belegs, Hash, Unterschiede, Notizen |
| `api/payment_details.py` | IBAN und Referenz prüfen |
| `api/cashctrl_expense_mapper.py` | Moco-Ausgabe in einen Beleg umsetzen |
| `api/cashctrl_order_writer.py` | gemeinsamer Ablauf: suchen, vergleichen, schreiben, zurücklesen, PDF, Referenz |
| `api/cashctrl_document_sync_service.py` | gemeinsamer Ablauf von Ausgaben und Rechnungen: filtern, schreiben, zurückmelden |
| `api/cashctrl_expense_sync_service.py` | Ausgaben |
| `api/cashctrl_invoice_mapper.py` | Moco-Rechnung in einen Beleg umsetzen |
| `api/cashctrl_invoice_sync_service.py` | Rechnungen |
| `api/cashctrl_reconcile_service.py` | täglicher Abgleich |
| `api/moco_feedback_service.py` | Labels, Kommentare, Zahlungen in Moco |
| `api/moco_test_tag_filter.py` | Test-Label |
| `api/revenue_account_resolver.py` | Label → Erlöskonto, aus `bexio_config.py` herausgelöst, von beiden Syncs genutzt |

Reihenfolge (1 und 2 je ein eigener PR, die CashCtrl-Schritte ab 3 auf einem gemeinsamen Branch):

1. Test-Filter für die Bexio-Endpunkte (E3)
2. Bexio-Endpunkte überspringen eigene Änderungen (E15), Rechnungsnummer als Bedingung für «Auto»
3. CashCtrl-Zugriff, Ids, Steuercodes, Personen
4. Ausgaben
5. Rechnungen
6. Rückmeldung nach Moco und täglicher Abgleich
7. Übergabe aus OCR, Nachtrag-Skript, Doku

Testdaten sind erfunden. Echte Namen, IBANs, Beträge und Nummern kommen nicht ins Repo.

## 17. Tests vor der Umsetzung

Alle in der Testorganisation, jeder Schreibzugriff erst nach OK.

| Nr. | Frage | Entscheidet über | Ergebnis |
|---|---|---|---|
| T1 | Lehnt CashCtrl eine doppelte Belegnummer ab, nacheinander und gleichzeitig? | E5 | **nein, beides wird angenommen** (29.12.2026) |
| T2 | Beleg mit mehreren Konten und Steuercodes: stimmen Buchungen und Total? | 7.1 | ja (29.12.2026) |
| T3 | Konto an einem bezahlten Beleg ändern: bleiben Zahlung und Bankverknüpfung? | Kapitel 6 | Zahlung und Status bleiben (29.12.2026). **Bankverknüpfung offen** |
| T4 | Beleg in abgeschlossenem Monat ändern: welche Meldung kommt? | Kapitel 6 | wird abgelehnt, auch neue Belege (29.12.2026) |
| T5 | Gutschrift als Beleg auf 15xx mit `VN2G`: steht 1171 im Haben? | 7.1 | ja (29.12.2026) |
| T6 | Rechnung brutto verteilt: stimmen MWST und Total mit Moco? | 7.2 | ja, mit nachgerechnetem Moco-Total (29.12.2026). Verteilen eines Restrappens kam nicht vor, das decken Unit-Tests ab |
| T7 | Zahlungsdatei mit normaler IBAN | Kapitel 14 | Inhalt richtig (29.12.2026), nicht hochgeladen |
| T8 | Person ändern: bleiben Ids von Adresse und Bankkonto? (Adresse bereits bestätigt) | Kapitel 8 | ja, wenn die Ids mitgeschickt werden (29.12.2026) |
| T9 | Eigene Felder: in Liste und Beleg lesbar, filterbar? Kommen die Werte des Belegs unverändert zurück? | Kapitel 6 | ja (29.12.2026) |
| T10 | Dauer eines vollständigen Laufs auf Vercel | E4 | 30.12.2026: neuer Beleg 3.5 bis 6.5 s, Änderung 1.6 s |
| T11 | Lösen Label und Zahlung über die Moco-API einen Webhook aus? Kommt einer, wenn eine Rechnung überfällig wird? | 9.4, E15 | Label an Ausgaben: kein Webhook beobachtet (30.12.2026). Ein nachträglich angehängtes PDF löst auch keinen aus, es kommt mit der nächsten Änderung oder dem täglichen Abgleich. Zahlung und Rechnungen offen |
| T12 | Labels an Rechnungen und gesperrten Rechnungen setzen | 9.1 | Ausgaben ja (30.12.2026), Rechnungen offen |
| T13 | Ausgaben-Sync gegen die Testorganisation: PDF, Referenz nach einer Änderung, Wechsel des Lieferanten, Total bei Bezugsteuer, Privatzahlung | 7.1, 7.3, 7.4 | 30.12.2026: alles in Ordnung ausser Bezugsteuer (7.1). Neuer Beleg 2.6 bis 4.1 s ohne die Aufrufe an Moco, 19 bis 27 Aufrufe; Änderung 15 bis 20; ohne Änderung 2. Danach mit echten Webhooks geprüft: Anlegen, Änderung, IBAN von Hand geändert und wieder angeglichen, Löschung |
| T14 | Rechnungs-Sync gegen die Testorganisation: Artikel am Beleg (bleiben Konto und Text?), PDF nach einer Änderung, negative Positionen | 7.2, 7.4 | offen. Der Probelauf ohne Schreiben setzt 85 Rechnungen von 2026 um. 79 davon verglichen: 76 gleich wie der Import, 3 weichen nur wegen Einzelentscheiden beim Import ab (30.12.2026) |

T11 und T12 schreiben in Moco, an Belegen mit Label «Test». Vorher muss E3 umgesetzt sein.

Das Geschäftsjahr 2027 ist in der Testorganisation angelegt. CashCtrl hat es dabei zum aktuellen Jahr gemacht. Voraussetzung bleibt, dass der Zugang nicht abläuft. Die PRO-Demo ist laut Anbieter auf 30 Tage begrenzt. Falls die Testorganisation eine Demo ist, braucht es eine dauerhafte Kopie.

## 18. Entscheide

| Nr. | Frage | Stand |
|---|---|---|
| E1 | Testumgebung | entschieden 29.12.2026: eigenes Projekt, `main` deployt alle Projekte, kein Staging-Branch |
| E2 | Umfang von `cashctrl-prod` | entschieden 29.12.2026: alle Endpunkte dieser Moco-Instanz, Umzug am Ende des Parallelbetriebs |
| E3 | Test-Filter auch für Bexio | entschieden 29.12.2026: ja, als erster PR |
| E4 | synchron oder Warteschlange | entschieden 30.12.2026: synchron (T10) |
| E5 | Schutz vor doppelten Belegen | entschieden 29.12.2026: keine Sperre, Kontrolle vor und nach dem Schreiben und jeden Werktag. Kein Redis |
| E6 | Handkorrekturen in CashCtrl | entschieden 29.12.2026: bleiben. Angepasst 30.12.2026: sofort gemeldet nur, was die Zahlung verändert (IBAN, Lieferant, Total, Referenz, storniert, gelöscht), alles andere erst bei einem Konflikt mit einer Änderung aus Moco. Erkannt über die Felder `moco-id` und `sync-hash` |
| E7 | Zahlungsdatei | entschieden 29.12.2026: von Hand, mit Erinnerung per Telegram |
| E8 | Personen | entschieden 29.12.2026: nur Firmen mit Belegen |
| E9 | Labels | entschieden 29.12.2026: «CashCtrl», «CashCtrl prüfen», echte Zahlung statt «Paid» |
| E10 | Stichtag und Umschaltung | entschieden 29.12.2026: ab Belegdatum 01.01.2027 parallel, Ende nach Abschluss und Vergleich des Januars, Zahlungen nur aus CashCtrl |
| E11 | `VN2G` | Buchung geprüft (T5), Freigabe durch Treuhand offen. Empfehlung: verwenden, Ziffer 405 von Hand korrigieren |
| E12 | Karten und bar | entschieden 29.12.2026: nur private Auslagen, Kontokorrent |
| E13 | Vercel-Plan | entschieden 29.12.2026: vorerst Hobby |
| E14 | Grundsatzentscheid für CashCtrl | offen, Voraussetzung für Phase 4 |
| E15 | Bexio-Endpunkte überspringen Änderungen, die über die Moco-API entstehen | entschieden 29.12.2026: ja |
