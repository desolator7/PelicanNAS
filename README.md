# PelicanNAS

Debian 13 ARM64 für die **WD My Cloud Home Duo (Pelican)** mit Realtek RTD1296. Dieses Repository enthält die Entwicklungsumgebung für den Pelican-Kernel 6.18.59 und dokumentiert den USB-Start, die eMMC-Sicherung und den NAS-Betrieb.

<p align="center">
  <img src="https://www.westerndigital.com/content/dam/store/en-us/assets/products/cloud-storage-nad/my-cloud-home/gallery/dual/my-cloud-home-duo-left.png.thumb.840.840.png" alt="WD My Cloud Home Duo mit weißer Oberseite und silbernem Sockel" width="300">
  <br>
  <a href="https://www.westerndigital.com/en-ap/products/cloud-storage/wd-my-cloud-home">Produktabbildung von Western Digital</a>
</p>

## Funktionen im Überblick

```mermaid
flowchart TB
    NAS["PelicanNAS · Debian 13 ARM64 auf eMMC"]
    NAS --> Web["HTTPS-Weboberfläche und Dateimanager"]
    NAS --> Storage["Datenträger und Datensicherung"]
    NAS --> System["System und Heimautomatisierung"]
    Web --> Access["SMB- und SFTP-Freigaben mit Benutzerrechten"]
    Web --> Transfer["Manuelle und geplante Ordnertransfers"]
    Transfer --> Cloud["Google Drive, OneDrive und Nextcloud"]
    Storage --> SATA["SATA 1 → SATA 2 · Btrfs-Snapshot-Replikation"]
    Storage --> Health["SMART, Btrfs-Scrubs und Wiederherstellung"]
    Storage --> USB["USB-Volumes und automatisches Einbinden"]
    Storage --> Crypto["LUKS2 mit Netzwerkentsperrung über SMB"]
    System --> Power["SATA-Standby, Lüfterprofile und Powertaste"]
    System --> HA["Home Assistant über MQTT Discovery"]
```

## Architektur

```mermaid
flowchart LR
    subgraph Development["Build-Rechner · x86-64-LXC"]
        Repo["PelicanNAS-Repository"] --> Build["Debian 13 · ARM64-Crossbuild"]
        Build --> Artifacts["Kernel, Device Tree, Module"]
    end
    Artifacts --> |Tests auf dem Gerät| System
    subgraph Device["WD My Cloud Home Duo · ARM64"]
        System["eMMC · Debian 13 auf ext4"]
        System --> Primary["SATA 1 · Btrfs · Daten und Backups"]
        System --> Services["SSH/SFTP, rsync, SMB und NFS"]
        Services --> Primary
        Primary --> |Schreibgeschützte Snapshots über btrfs send/receive| Replica["SATA 2 · Btrfs · Replikation"]
    end
```

Die beiden SATA-Platten erhalten eigene Btrfs-Dateisysteme. SATA 1 hält die Nutzdaten und dient als Backup-Ziel. SATA 2 hält die zeitgesteuert replizierten Snapshots. Die erste Übertragung ist vollständig, die folgenden verwenden einen gemeinsamen Eltern-Snapshot. Die zuletzt erfolgreich übertragene Generation bestimmt den Wiederherstellungspunkt. LUKS2 mit AES-XTS ist optional und wird je Platte unterhalb von Btrfs eingerichtet. [Btrfs-Dokumentation](https://btrfs.readthedocs.io/en/latest/btrfs-send.html)

Der eMMC-Systembetrieb mit ext4 soll beide SATA-Platten unabhängig vom Betriebssystem in Standby gehen lassen. Der Community-Port startet sein Debian-System derzeit von SATA. Auf dem Gerät sind eMMC-Layout und Wiederherstellung, Kaltstarts, SATA-Standby, Lüfterregelung und die tatsächlich verfügbaren AES-Treiber zu prüfen. Für Datenbetrieb kommen SMART, Btrfs-Scrubs und Wiederherstellungstests hinzu. [Pelican-Port](https://github.com/symops/pelican-6.18/tree/v6.18.59)

## Build auf einem x86-64-LXC

Im Projektordner ausführen:

```bash
make setup
make configure
make kernel
make verify
```

`make setup` legt eine projektlokale Debian-13-amd64-Umgebung aus einem fest gepinnten offiziellen Debian-Image an. Bubblewrap verwendet dazu einen User-Namespace. Die Debian-Pakete liegen unter `.work/`; Ausgaben schreibt der Build nach `out/`. Benötigt werden auf dem LXC Bash, Bubblewrap, Python 3, bsdtar, flock, Make und Netzwerkzugriff auf Debian und GitHub. Eine Shell in der Build-Umgebung ist mit `./scripts/dev run bash` verfügbar. [Offizielles Debian-Image](https://hub.docker.com/_/debian)

Der Standard sind drei parallele Compiler-Prozesse. Bei hoher Last lässt sich der Build mit `make kernel JOBS=2` begrenzen. Ein erneuter Build nutzt die vorhandenen Kernel-Objekte.

`out/` enthält den für Pelican angepassten Kernel `emmc.uImage`, den Duo-Device-Tree `rescue.emmc.dtb` sowie `modules.tar.xz`. Kernel-Konfiguration, Versions- und Toolchain-Angaben sowie SHA256-Prüfsummen liegen daneben. Das sind Build-Artefakte für die weitere Boot- und Rootfs-Entwicklung. Ein vollständiges Installationsimage erfordert zusätzlich Debian-Rootfs, Initramfs und einen auf der Hardware erprobten Installations- und Wiederherstellungsablauf. [Build-Anleitung des Kernel-Ports](https://github.com/symops/pelican-6.18/blob/v6.18.59/BUILDING.md)

## USB-Start auf der My Cloud Home Duo

Für den Start auf der Duo verwende das Paket unter `out/usb-ubuntu/`. Es enthält `emmc.uImage`, `rescue.emmc.dtb` und das auf 4 MiB aufgefüllte `rescue.root.emmc.cpio.gz_pad.img`. `make usb-test` erzeugt unter `out/usb-test/` unter anderem das Test-Initramfs, das dieses Paket verwendet.

1. Die drei Dateien direkt auf die FAT32-Partition eines USB-Sticks mit GPT kopieren und den Stick auswerfen. Die Dateinamen beibehalten. [Pelican-Build-Anleitung, Abschnitt 10](https://github.com/symops/pelican-6.18/blob/v6.18.59/BUILDING.md#10-deploy-for-testing)
2. Das NAS herunterfahren und für einen Kaltstart vom Strom trennen. Den Stick am oberen USB-Port und Ethernet anschließen. Die versenkte Reset-Taste oberhalb der USB-Anschlüsse beim Wiederanlegen der Stromversorgung kurz gedrückt halten und zu Beginn des Startvorgangs wieder loslassen. Ein langer Tastendruck von mindestens 60 Sekunden im laufenden WD-System löst laut WD eine Datenlöschung aus. [WD-Handbuch](https://documents.westerndigital.com/content/dam/doc-library/en_us/assets/public/wd/product/external-storage/my_cloud/my_cloud_home/user-manual-my-cloud-home.pdf#page=10) · [Duo-USB-Start aus der WD-Community](https://community.wd.com/t/clean-os-debian-openmediavault-and-other-firmwares/93714?page=85)
3. Im Router nach der DHCP-Adresse von `pelicannas-usb` suchen und im LAN `http://<IP-Adresse>:8080/` öffnen. Die Statusseite meldet `PelicanNAS USB boot OK` und die Kernel-Version. Dieselbe Meldung erscheint auf der seriellen Konsole. Ist stattdessen das WD-Dashboard unter `/static/login` erreichbar, läuft unter dieser Adresse das WD-System. Mit `lsblk -o NAME,PTTYPE,FSTYPE,FSVER,LABEL,MOUNTPOINTS` auf dem Rechner mit dem Stick die Partition prüfen und die drei Dateien mit dem Paketordner vergleichen.

Das Testsystem läuft aus dem RAM und startet nur die Statusseite. Für einen dauerhaften Start sind ein Debian-Rootfs, die Sicherung der vorhandenen eMMC-Firmware und ein erprobter Wiederherstellungsweg erforderlich.

### Referenztest bei geprüftem USB-Stick

Für den Vergleich kann die `emmc.uImage` vom [Pelican-Release v6.18.59](https://github.com/symops/pelican-6.18/releases/tag/v6.18.59) auf denselben Stick kopiert werden. Der Herausgeber hat diesen Kernel auf einer Duo getestet. Device Tree und PelicanNAS-Test-Initramfs bleiben dabei gleich. Der Release-Kernel ist 5.793.208 Byte groß und hat den SHA256-Wert `1a0bbb76e1d6bb2341008dd5bb24b62933f6f83ee5779d3979715e89c6514a4c`.

Wenn auch mit dem Release-Kernel das WD-Dashboard zurückkehrt, kann ein passiver UART-Mitschnitt des Kaltstarts bei 115200 Baud zeigen, ob U-Boot den Stick findet, die drei Dateien lädt und an Linux übergibt. [Pelican-Quellcode mit serieller Konfiguration](https://github.com/symops/pelican-6.18/blob/v6.18.59/arch/arm64/boot/dts/realtek/rtd1296-wd-mycloud-home-duo.dts)

### Eigener USB-Kernel mit der Release-Toolchain

`make usb-ubuntu` richtet eine projektlokale Ubuntu-26.04-Build-Umgebung auf dem Build-Rechner ein und baut einen weiteren Testkernel mit Ubuntu-GCC 15.2.0-16ubuntu1 und Binutils 2.46. Die aufgelöste Kernel-Konfiguration muss mit der Release-Konfiguration übereinstimmen. Das Paket liegt danach unter `out/usb-ubuntu/`. Es verwendet das Test-Initramfs aus `out/usb-test/`; dieses Paket lässt sich bei Bedarf mit `make usb-test` erzeugen. [Pelican-Build-Anleitung](https://github.com/symops/pelican-6.18/blob/v6.18.59/BUILDING.md)

## Debian-13-ARM64-Rootfs

`make rootfs` baut das Debian-Basissystem mit `mmdebstrap` in einem ARM64-QEMU-Gast auf dem Build-Rechner. Aus demselben Dateibaum wird für einen zweiten Gast ein virtuelles ext4-Laufwerk erstellt. Der Build veröffentlicht das tar.xz-Archiv, die Paketliste und SHA256-Prüfsummen unter `out/rootfs/`, sobald Debian im zweiten Gast bis zur Anmeldung gestartet ist. [mmdebstrap](https://manpages.debian.org/trixie/mmdebstrap/mmdebstrap.1.en.html) · [QEMU-Plattform `virt`](https://www.qemu.org/docs/master/system/arm/virt.html)

Das Basissystem enthält systemd, udev, DHCP für Ethernet, den OpenSSH-Server sowie rsync-, Btrfs-, ext4-, LUKS2- und SMART-Werkzeuge. SSH über das Netzwerk bleibt bis zur Einrichtung eines lokalen Administrators und geräteeigener Hostschlüssel deaktiviert. Die Dienste und Datenträger des späteren NAS werden bei der Geräteinstallation eingerichtet.

### Debian vom USB-Stick testen

`make usb-debian` erstellt vier Dateien unter `out/usb-debian/`. Das Paket kombiniert den erprobten Referenzkernel mit seinen passenden Modulen. Das Initramfs liest `pelican-debian.tar.xz` von der FAT32-Partition, prüft die SHA256-Summe und startet Debian aus dem RAM. Die eMMC wird zur Laufzeit schreibgeschützt.

1. Alle vier Dateien aus `out/usb-debian/` direkt auf die vorhandene FAT32-Partition kopieren. Gleichnamige Dateien ersetzen und den Stick auswerfen.
2. Den Kaltstart mit der versenkten Reset-Taste wie im Abschnitt zum USB-Start wiederholen.
3. Im Router nach `pelicannas` suchen und den Port 8080 der zugewiesenen IP-Adresse öffnen. Debian meldet `PelicanNAS Debian USB boot OK`. Bei einem erkannten Fehler im Initramfs erscheint die Fehlermeldung auf der seriellen Konsole und bei funktionierendem DHCP unter `pelicannas-usb` auf Port 8080.

### USB-Test mit SSH

`make usb-debian-ssh` erstellt unter `out/usb-debian-ssh/` ein Paket für die Administration im LAN. Alle vier Dateien müssen gemeinsam auf den Stick. Auf dem NAS erlaubt Port 22 die Root-Anmeldung mit dem Projektschlüssel. Der private Client-Schlüssel liegt auf dem Build-Rechner unter `.work/usb-ssh/`. Das Paket enthält den privaten SSH-Geräteschlüssel und gehört auf einen privaten Stick. Der Client prüft den hinterlegten öffentlichen Geräteschlüssel bei jeder Anmeldung.

```bash
./scripts/pelican-ssh connect <IPv4-Adresse>
```

Das USB-System läuft weiterhin aus dem RAM und setzt seine eMMC-Blockgeräte beim Start auf schreibgeschützt.

## eMMC-Inventar und Sicherung

`make usb-backup` erzeugt unter `out/usb-backup/` ein USB-Paket mit dem erprobten Pelican-Kernel, dem passenden Device Tree und einem Sicherungs-Initramfs. Der Starthook prüft das Duo-Modell und den eMMC-Gerätetyp, setzt die sichtbaren eMMC-Geräte im Kernel auf schreibgeschützt und öffnet einen befehlsbeschränkten SSH-Zugang auf Port 2222. Der Client akzeptiert nur den beim Bau erzeugten Hostschlüssel. Der private Client-Schlüssel liegt auf dem Build-Rechner unter `.work/emmc-access/`. Das USB-Paket enthält den Hostschlüssel und gehört auf einen privaten Stick. [Dropbear-Handbuch](https://manpages.debian.org/trixie/dropbear-bin/dropbear.8.en.html)

Den USB-Stick mit den drei Dateien starten. `http://<IP-Adresse>:8080/emmc.txt` meldet, ob der Sicherungsdienst bereit ist. Auf dem Build-Rechner:

```bash
./scripts/emmc-backup inventory <IP-Adresse>
./scripts/emmc-backup save <IP-Adresse> out/emmc-backups/<Name>
```

Die Sicherung enthält den kompletten lesbaren eMMC-Benutzerbereich und die sichtbaren eMMC-Bootbereiche. Das Skript kontrolliert Byteanzahl und SHA256 des entpackten Abbilds. Das Partitionsinventar ist in `inventory.tsv` dokumentiert. Die VERONA-Tabelle und Prüfsummen liegen im Sicherungsordner.

Die eMMC verwendet einen DOS/MBR mit zwei Dateneinträgen im selben EBR. Das NAS und die direkte Prüfung der Rohsektoren erkennen beide. `sfdisk` zeigt den zweiten logischen Eintrag `mmcblk0p6` in seiner Ausgabe nicht. Maßgeblich für eine vollständige Wiederherstellung ist deshalb das Rohabbild.

### Dauerhafte Installation an einer eMMC-Kopie proben

```bash
make emmc-rehearsal BACKUP=out/emmc-backups/NAME-DER-SICHERUNG
```

Der Lauf erstellt ein 800-MiB-ext4-Systemabbild für `mmcblk0p5`, die bisherige WD-Cache-Partition. Aus dem SSH-USB-Build übernimmt er Debian und den SSH-Zugang für dasselbe Gerät. Ein eMMC-Initramfs wartet auf die Partition und prüft ihre UUID. Die fertigen Artefakte und Prüfprotokolle liegen unter `out/emmc-rehearsal/` und sind privat zu behandeln.

Die Probe arbeitet mit regulären Dateien. Sie installiert Kernel, Device Tree und Initramfs in die normalen VERONA-Boot-Slots und prüft, dass nur diese Slots, die VERONA-Tabelle und `mmcblk0p5` geändert werden. Anschließend stellt sie diese Bereiche aus der Sicherung wieder her und vergleicht den SHA256-Wert des vollständigen Benutzerabbilds. [Verona-Werkzeug und Tabellenformat](https://github.com/symops/verona-tool/tree/v1.0)

### Netzwerkentsperrung über SMB

Die verschlüsselten LUKS2-Schlüsseldateien liegen auf einem SMB-Server deiner Wahl. Hinterlege auf der Duo in `/etc/pelicannas/smb-unlock/host` den DNS-Namen oder die IPv4-Adresse dieses Servers. Gib beim Einrichten den Namen der Freigabe, ein SMB-Konto mit Leserechten und bei Bedarf den Unterordner an. Lege die mit `age` verschlüsselten Dateien `pelicannas-data.age` und `pelicannas-replica.age` in dieser Freigabe ab. Die private `age`-Identität verbleibt auf der Duo unter `/etc/pelicannas/smb-unlock/identity.agekey`. Die Befehle `discover` und `credentials` lesen das SMB-Passwort verdeckt ein und übertragen es im SSH-Kanal an die Duo. Der letzte Befehl prüft die Anmeldung und den Zugriff auf den konfigurierten Ordner. `verify` prüft zusätzlich Abruf und Entschlüsselung beider Dateien, wenn die Prüfsummen der beiden Klartextschlüssel als `smb-data-key.sha256` und `smb-replica-key.sha256` unter `.work/network-unlock/` liegen.

```bash
read -r -p 'IPv4-Adresse der Duo: ' NAS_IP
read -r -p 'SMB-Benutzer: ' SMB_USER
./scripts/smb-network-key discover "$NAS_IP" "$SMB_USER"
read -r -p 'SMB-Freigabe: ' SMB_SHARE
read -r -p 'Unterordner der Schlüsseldateien (optional): ' SMB_FOLDER
./scripts/smb-network-key credentials "$NAS_IP" "$SMB_SHARE" "$SMB_USER" "$SMB_FOLDER"
./scripts/smb-network-key check "$NAS_IP"
```

SATA 1 ist als `pelican-data` unter `/srv/pelican/data` eingehängt. Dort liegen das Subvolume `storage` mit den Verzeichnissen `shares` und `backups` sowie das Verzeichnis `snapshots`. SATA 2 ist als `pelican-replica` unter `/srv/pelican/replica` eingehängt und nimmt die replizierten Snapshots auf. Beide Platten verwenden getrennte LUKS2-Container und Btrfs-Dateisysteme. Je ein eigener Wiederherstellungsschlüssel und eine Kopie des LUKS2-Headers liegen im geschützten Ordner `out/luks-recovery/`. Die Dateien `data.key` und `replica.key` sind für die separate Sicherung in einem Passwortmanager vorgesehen.

### SATA-Datenträger einrichten

Installiere auf der Duo aus dem Projektordner die Hilfsprogramme und Units. Die Befehle erfordern Root-Rechte.

```bash
install -d -m 0700 /etc/pelicannas/smb-unlock
install -m 0755 smb-unlock/pelican-{smb-key,storage-unlock} /usr/local/sbin/
install -m 0644 smb-unlock/pelican-unlock@.{service,timer} /etc/systemd/system/
systemctl daemon-reload
```

Der SMB-Abruf benötigt `smbclient` und `age`. Für eine bestehende Installation übernimm die bisherige `age`-Identität und die gespeicherte Freigabekonfiguration. Setze den SMB-Host im neuen Pfad und prüfe den Zugriff mit `scripts/smb-network-key check`, bevor du die Entsperrung umstellst. Die Dateien `/etc/pelicannas/storage/data` und `/etc/pelicannas/storage/replica` bleiben gültig.

Bei einer Neuinstallation erwartet `smb-unlock/provision-sata` ein geschütztes Arbeitsverzeichnis unter `/run/pelican-sata-install.*` sowie die beiden vollständigen `/dev/disk/by-id/ata-…`-Pfade in der Reihenfolge **Daten, Replikation**. Für jede Rolle müssen darin die Wiederherstellungsschlüssel `data.recovery` und `replica.recovery` sowie die erwarteten SHA-256-Ausgaben `data.expected` und `replica.expected` für die per SMB geladenen Schlüssel liegen. Der Aufruf erfordert die Option `--erase` und löscht die beiden ausgewählten Platten. Vor dem Löschen prüft das Skript die Datenträger, die Schlüssel und die Entsperrung an einem Testabbild.

### SATA-Standby und Lüftersteuerung

`pelican-standby.service` beobachtet die Block-I/O beider SATA-Platten und sendet nach 30 Minuten Inaktivität pro Platte den ATA-Standby-Befehl.

`pelican-fan.service` verwendet die SoC-Temperatur und SMART-Temperaturen der SATA-Platten. Temperatureingaben von SATA werden bei Plattenaktivität aktualisiert. `smartctl -n standby` überspringt ruhende Platten. Im Profil **Ausgewogen** steigt die Drehzahl ab 45 °C SoC oder 35 °C SATA. In allen Profilen läuft der Lüfter ab 65 °C SoC oder 45 °C SATA mit voller Leistung und die Regelung wartet vor dem Absenken auf drei kühle Messungen. Der Dienst überwacht das Tachosignal und setzt den Lüfter beim Beenden auf PWM 255. [Kernel-Dokumentation zu PWM-Lüftern](https://docs.kernel.org/hwmon/pwm-fan.html) · [SMART-Abfrage im Standby](https://manpages.debian.org/trixie/smartmontools/smartctl.8.en.html)

### Automatische Btrfs-Replikation

`pelican-replication.timer` startet standardmäßig täglich um 03:00 Uhr in der Zeitzone Europe/Berlin. Ein während einer Auszeit verpasster Lauf wird nachgeholt. Repliziert wird das Subvolume `/srv/pelican/data/storage` mit `shares` und `backups`. Die schreibgeschützten Snapshots liegen unter `/srv/pelican/data/snapshots`, die empfangenen Wiederherstellungspunkte unter `/srv/pelican/replica/snapshots`.

Der erste Lauf überträgt das ganze Subvolume. Folgeläufe verwenden den jüngsten gemeinsamen schreibgeschützten Snapshot mit passender Btrfs-UUID. Ein Wiederherstellungspunkt wird erst nach erfolgreichem Empfang und Prüfung im Protokoll bestätigt. Ein unterbrochener Empfang wird anhand seiner Markierung beim nächsten Lauf aufgeräumt. Die vorhandenen Wiederherstellungspunkte werden aufbewahrt. [Btrfs-Send und -Receive](https://btrfs.readthedocs.io/en/latest/Send-receive.html)

### Webinterface im Heimnetz

Das Webinterface ist unter `https://<NAS-Adresse>:8443/` erreichbar. Die NAS-Adresse steht in der DHCP-Geräteliste des Routers. Der Standardbenutzer ist `admin`. Für einen anderen Benutzernamen schreibe ihn in `/etc/pelicannas/web/username` und starte `pelican-web.service` neu. Vor einem Update kannst du dort den bisherigen Benutzernamen hinterlegen. Die Datei muss für den Dienstbenutzer `pelican-web` lesbar sein. Passwort-Hash und TLS-Dateien liegen in demselben Verzeichnis.

Webinterface, SMB und SFTP verwenden das direkt verbundene IPv4-Netz von `eth0` sowie Loopback. Falls die Ethernet-Schnittstelle anders heißt, hinterlege ihren Namen in `/etc/pelicannas/lan-interface`. SMB und SFTP lassen sich im Webinterface weiter auf IPv4-Quellnetze einschränken. Prüfe gespeicherte Freigabenetze nach einem Subnetzwechsel. Für Cloud-OAuth verwende die HTTPS-Adresse deiner Installation und registriere die im Webinterface angezeigte Rückleitungsadresse beim Anbieter.

Die HTML-Anmeldeseite verwendet die vorhandenen Web-Zugangsdaten. Eine Anmeldung gilt bis zur Abmeldung, einem Neustart des Webdiensts oder dem Ablauf nach zwölf Stunden. Das Menü gliedert sich in **System**, **Datenträger** und **Dateizugriff**. Die Fragezeichen an Bedienelementen zeigen Erklärungen per Maus, Tastatur oder Antippen.

Die Oberfläche zeigt Systeminformationen, Arbeitsspeicher, eMMC, Temperaturen, Lüfterdrehzahl und die beiden SATA-Datenträger. Unter **Speicherzustand** lassen sich pro SATA-Platte alle gemeldeten SMART-Attribute mit Rohwert, Normwert, Tiefstwert und Grenzwert aufklappen. Grenzwertverletzungen und auffällige Fehlerzähler stehen oben, gefolgt von Sektor-, Übertragungs- und Betriebswerten. Während eine Platte im Standby ist, zeigt die Ansicht die zuletzt gespeicherte Messung mit Zeitstempel. [smartctl-Handbuch](https://manpages.debian.org/trixie/smartmontools/smartctl.8.en.html#A,)

Im Replikationsbereich lassen sich die Uhrzeit und der tägliche Zeitplan ändern, ein Lauf manuell starten und bestätigte Wiederherstellungspunkte ansehen. Der Webserver läuft unter einem eigenen Dienstkonto. Ein lokaler Systemdienst führt die fest definierten Verwaltungsaktionen aus.

### Energieoptionen

Unter **System → Energie → Gerät steuern** kannst du das NAS nach Bestätigung herunterfahren oder neu starten. Die Aktion startet nach fünf Sekunden. **System → Log-Ereignisse** zeigt bis zu 60 aktuelle Einträge aus dem Journal. Die Auswahl wechselt zwischen PelicanNAS-Diensten und systemweiten Warnungen und Fehlern.

Unter **Energie** lässt sich der SATA-Standby deaktivieren oder auf 5 Minuten bis 4 Stunden einstellen. Die Leerlaufzeit zählt für jede Platte einzeln. Standardmäßig sind 30 Minuten eingestellt. Die Dienste übernehmen Änderungen aus `/etc/pelicannas/power.conf` im laufenden Betrieb.

Die Lüfterprofile heißen **Ausgewogen**, **Kühl**, **Leise** und **Extrem leise**. In **Extrem leise** gibt der SoC bis einschließlich 45 °C PWM 48 vor, bis 50 °C PWM 64, bis 55 °C PWM 96, bis 60 °C PWM 128 und unter 65 °C PWM 192. Ab 65 °C gilt PWM 255. Die wärmere aktive SATA-Platte kann eine höhere Stufe vorgeben. Für den Wechsel auf PWM 48 muss sie unter 30 °C liegen. Beim Erwärmen steigt die Mindeststufe ab 32 °C SATA auf PWM 64, ab 35 °C auf 128, ab 40 °C auf 192 und ab 45 °C auf 255. Bei Sensorfehlern oder zu niedriger Drehzahl läuft der Lüfter mit voller Leistung.

Für kurzes Drücken und Halten ab zwei Sekunden kann die Powertaste unabhängig **Keine Aktion**, **Herunterfahren** oder **Neustart** auslösen. Beide Aktionen sind anfangs deaktiviert. `pelican-power-button.service` verwendet `python3-libgpiod` und liest die Powertaste auf ISO-GPIO 22. Die Unit liegt unter `hardware/` und startet `power_button.py` aus `/usr/local/lib/pelican-web/`. WD dokumentiert für fünf Sekunden Halten eine erzwungene Abschaltung. [WD-Handbuch](https://documents.westerndigital.com/content/dam/doc-library/en_us/assets/public/wd/product/external-storage/my_cloud/my_cloud_home/user-manual-my-cloud-home.pdf#page=10)

### Home Assistant

`pelican-mqtt.service` benötigt `python3-paho-mqtt` und liest seine Zugangsdaten über systemd aus `/etc/pelicannas/mqtt.json` (root, Modus 0600). Die Felder heißen `host`, `port`, `username`, `password` und `command_secret`. Für TLS stehen außerdem `tls` und optional `ca_file` zur Verfügung. Brokeradresse und Port stammen aus dieser Konfiguration.

MQTT Discovery legt das Gerät **PelicanNAS** mit Erreichbarkeit, SoC-Temperatur, Lüfterdrehzahl, Laufzeit, RAM-Auslastung und freiem eMMC-Speicher an. Die Messwerte kommen einmal pro Minute aus dem Kernel und dem eMMC-Dateisystem. SATA-Platten werden dabei weder abgefragt noch geweckt.

Die Home-Assistant-Skripte `script.pelicannas_herunterfahren` und `script.pelicannas_neu_starten` senden signierte MQTT-Anfragen. Das NAS prüft Signatur und Zeitstempel und verwirft gespeicherte MQTT-Nachrichten sowie bereits angenommene Anfragen. Das gemeinsame Geheimnis liegt in der NAS-Konfiguration und in den beiden Home-Assistant-Skripten.

### SMB, SFTP und USB im Webinterface

Unter **Freigaben** lassen sich SMB und SFTP einzeln einschalten. Eine Freigabe und ihr Benutzer müssen jeweils für das gewünschte Protokoll aktiviert sein. Pro Benutzer und Freigabe stehen **Kein Zugriff**, **Lesen** und **Lesen und schreiben** zur Verfügung. Beim Speichern von Freigaben oder Rechten werden offene Dateisitzungen getrennt. SMB verwendet ein eigenes Passwort und verschlüsseltes SMB 3.1.1 auf Port 445. SFTP verwendet einen öffentlichen OpenSSH-Schlüssel auf Port 2222 und zeigt nur die freigegebenen Ordner. Die Administrationsverbindung läuft über den bestehenden SSH-Dienst auf Port 22.

Unter **USB** zeigt **USB neu erkennen** die angeschlossenen Datenträger und ihre Partitionen. **Neue GPT mit einer Partition** belegt den gesamten USB-Datenträger mit einer Partition. Anschließend lässt sich die Partition als Btrfs oder ext4 formatieren. Beide Aktionen erfordern die Eingabe des angezeigten Gerätepfads. Optional schützt LUKS2 die Partition mit einer eigenen Passphrase oder dem bereits hinterlegten Schlüssel für SATA 1 auf dem SMB-Schlüsselserver. Ein bestehender LUKS-Container kann mit seinem bisherigen Schlüssel geöffnet oder um eine zusätzliche Passphrase ergänzt werden.

Jedes USB-Laufwerk hat eine eigene Auswahl unter **Partitionen und Aktionen**. Die Anzeige nennt die ausgehandelte USB-Linkrate. Unter **USB-Details** stehen Speichertransport (UAS oder Bulk-Only), USB-Energiezustand, Discard und die Sektorgrößen, soweit der Kernel sie meldet.

Unter **USB-Details → Autosuspend-Einstellung** kannst du für unterstützte USB-Geräte **Aus** oder **Automatisch** mit einer Leerlaufzeit in Sekunden wählen. Geräte mit USB-Seriennummer behalten die Einstellung nach erneutem Anschließen und einem Neustart. Bei Geräten ohne USB-Seriennummer gilt sie bis zum Abziehen. [Linux-Kernel-Dokumentation zu USB-Energiesparen](https://docs.kernel.org/driver-api/usb/power-management.html)

Über **Einbinden** werden USB-Volumes als Datenträger für Freigaben wählbar. Btrfs und ext4 verwenden Freigabeordner unter `pelican-shares`. Vorhandene exFAT- und NTFS-Volumes werden als Ganzes freigegeben. Der Schreibzugriff ist beim Einbinden voreingestellt. Für Schreibschutz entfernst du das Häkchen bei **Schreibzugriff erlauben**. Mit **Schreibzugriff erlauben** können SMB- und SFTP-Benutzer schreiben, sofern sie das Freigaberecht **Lesen und schreiben** haben. NTFS verwendet den Kernel-Treiber NTFS3 mit seiner Prüfung des Dateisystemzustands. [Linux-Kernel-Dokumentation zu NTFS3](https://docs.kernel.org/filesystems/ntfs3.html)

Für direkt erkannte NTFS-Volumes bietet **Partitionen und Aktionen** eine lesende **NTFS-Kurzprüfung** und **NTFS reparieren**. Die Reparatur erfordert ein ausgehängtes Volume und die Bestätigung des Gerätepfads. PelicanNAS führt `ntfsfix --clear-dirty` aus und kontrolliert danach die NTFS-Prüfmarkierung. Für beide Aktionen benötigt die Duo das Debian-Paket `ntfs-3g`. Eine vollständige NTFS-Prüfung mit Reparatur erfolgt über `chkdsk /f` unter Windows. [Debian-Handbuch zu ntfsfix](https://manpages.debian.org/trixie/ntfs-3g/ntfsfix.8.en.html)

Unter **Speicherzustand → USB-Volumes** stehen der Einhängestatus und bei eingebundenen Volumes die Kapazität. Für eingebundenes Btrfs kannst du einen Scrub ohne automatische Reparatur starten. Bei direkt erkanntem NTFS führen die Wartungsaktionen zum USB-Dialog. Der automatische Scrub-Zeitplan gilt für SATA 1 und SATA 2. [Btrfs-Dokumentation](https://btrfs.readthedocs.io/en/latest/btrfs-scrub.html)

Unter **Registrierte USB-Volumes** aktiviert **Automatik einschalten** für ein eingebundenes Volume das Einbinden beim NAS-Start und beim Anstecken. Beim erstmaligen Einbinden kannst du die Automatik direkt auswählen. LUKS-Volumes benötigen dafür den vorhandenen SATA-1-Schlüssel vom SMB-Schlüsselserver. Bei vorübergehend unerreichbarem SMB-Schlüsselserver versucht das NAS die Entsperrung erneut. Die Automatik übernimmt den zuletzt gespeicherten Schreibmodus.

**Auswerfen** hängt das Volume aus und schließt bei LUKS zusätzlich den Container. Bis zum erneuten Anstecken oder NAS-Start bleibt das ausgeworfene Volume ausgehängt. **Automatik ausschalten** speichert die Einstellung für künftige Starts und Anschlüsse. Die tägliche Snapshot-Replikation umfasst die Freigaben auf SATA 1. USB-Daten benötigen einen separaten Sicherungsablauf.

Mit **Registrierung entfernen** kannst du ein ausgehängtes Volume aus der Liste löschen, auch wenn der Datenträger fehlt oder inzwischen neu formatiert wurde. Die Aktion entfernt die Automatik und gegebenenfalls die zugehörigen Freigaben samt Zugriffsrechten nach Bestätigung. Dateien auf dem Datenträger bleiben erhalten.

### Dateimanager

Unter **Dateizugriff → Dateimanager** wählst du SATA 1, ein eingebundenes USB-Volume oder eine Cloud-Verbindung. Der anklickbare Ordnerpfad führt zu übergeordneten Ordnern. Der Namensfilter gilt für den geöffneten Ordner. Unter **Neu** kannst du Ordner anlegen oder mehrere Dateien hochladen. Einzelaktionen stehen im Drei-Punkte-Menü jeder Zeile. Wenn du Einträge markierst, erscheinen die Aktionen für die Auswahl über der Liste.

Für **Kopieren** oder **Verschieben** wählst du Dateien und Ordner aus, öffnest den Zielordner auf demselben Speicher und führst die Aktion dort aus. Gleichnamige Einträge im Ziel bleiben erhalten. Verwaltete Freigabeordner und Btrfs-Subvolumes bleiben vor dem Umbenennen, Verschieben und Löschen geschützt.

**In den Papierkorb** verschiebt die Auswahl samt Ordnerinhalt auf denselben Speicher. Öffne **Papierkorb**, um Einträge an ihrem ursprünglichen Ort wiederherzustellen oder nach Bestätigung endgültig aus dem PelicanNAS-Papierkorb zu löschen. Fehlt der ursprüngliche Ordner oder ist der Name dort belegt, bleibt der Eintrag im Papierkorb. Beim Entfernen von Cloud-Dateien kann der Anbieter eigene Aufbewahrungsregeln anwenden.

Ein Klick auf einen Dateinamen lädt die Datei herunter. Die Mehrfachauswahl unterstützt bis zu 50 Einträge. Beim Download mehrerer Einträge oder eines Ordners erzeugt PelicanNAS ein ZIP-Archiv direkt für den Browser. Links und Spezialdateien werden beim Download von Ordnern übersprungen.

### Cloud-Speicher einrichten

Installiere auf dem ARM64-NAS `rclone` mit `apt install rclone` und aktualisiere das Webinterface mit `web/install-access`. Unter **Dateizugriff → Cloud → Cloud verbinden** wählst du Google Drive, OneDrive oder Nextcloud. Anzeigename, Startordner und Schreibschutz lassen sich später unter **Einstellungen** ändern. Verwenden gespeicherte Jobs die Verbindung, müssen sie vor dem Wechsel des Startordners angepasst oder entfernt werden. [Debian-Paket für ARM64](https://packages.debian.org/trixie/arm64/rclone)

- **Google Drive** benötigt ein Google-Cloud-Projekt mit aktivierter Drive API und einem OAuth-Client vom Typ **Webanwendung**. Für ein eigenes Google-Konto führt **Google Drive einrichten** im Cloud-Dialog in den persönlichen Modus der Google Auth Platform. Verwende die vollständige Rückleitungsadresse, die PelicanNAS unter seinem HTTPS-Domainnamen anzeigt. Übertragen werden reguläre Dateien und Ordner aus **Meine Ablage**. [Google Auth Platform einrichten](https://support.google.com/cloud/answer/15544987), [Vorgaben für Rückleitungsadressen](https://developers.google.com/identity/protocols/oauth2/web-server)
- **OneDrive** benötigt eine Microsoft-Entra-Appregistrierung für die passenden Microsoft-Konten, eine Rückleitungsadresse auf der Plattform **Web** sowie die delegierten Berechtigungen `Files.ReadWrite` und `offline_access`. **OneDrive einrichten** im Cloud-Dialog zeigt die Menüpunkte für Anwendungs-ID, Clientschlüssel und Anmeldeart. Bei einer App für ein einzelnes Organisationsverzeichnis wählst du den festen Mandanten und übernimmst aus der App-Übersicht die **Verzeichnis-ID (Mandant)**. PelicanNAS verbindet das Standardlaufwerk des angemeldeten Kontos. [Microsoft-Appregistrierung](https://learn.microsoft.com/de-de/graph/auth-register-app-v2)
- **Nextcloud** verwendet die HTTPS-WebDAV-Adresse aus den Dateieinstellungen, den Benutzernamen und ein in Nextcloud erstelltes App-Passwort. [Rclone WebDAV](https://rclone.org/webdav/#nextcloud)

PelicanNAS speichert Cloud-Zugangsdaten in root-geschützten Rclone-Konfigurationen unter `/etc/pelicannas/cloud`. **Testen** prüft den Zugriff auf den Startordner. Wenn ein Token widerrufen oder ein App-Passwort geändert wurde, verwende **Erneut anmelden**. Rclone überträgt Dateiinhalte direkt oder streamt sie über das NAS.

### Manuelle und automatische Ordnertransfers

Unter **Dateimanager → Ordner übertragen** wählst du zwei unterschiedliche Speicher und bis zu 24 Ordner aus demselben Quellverzeichnis. Möglich sind Verbindungen zwischen SATA 1, USB-Volumes und Cloud-Speichern. **Neuer Ordner** legt einen Unterordner im aktuellen Ziel an und öffnet ihn.

**Kopieren** legt neue Ordner an und meldet gleichnamige Ziele als Konflikte. **Synchronisieren** ergänzt und aktualisiert Dateien einseitig in Richtung Ziel und erhält zusätzliche Dateien im Ziel. **Verschieben** verlangt eine Bestätigung und entfernt jeden Quellordner nach erfolgreicher Übertragung. Bei Transfers mit Cloud-Beteiligung prüft PelicanNAS den übertragenen Dateiinhalt vor dem Entfernen der Quelle. Kopieren und Synchronisieren überspringen Links und Spezialdateien.

Bei **Kopieren von OneDrive nach SATA 1** überträgt Rclone den ausgewählten Ordner mit zwei parallelen Dateiübertragungen in den Zwischenordner. PelicanNAS vergleicht den Quellbestand vor und nach der Kopie und prüft die Liste und Größen der Zieldateien, bevor es den Ordner im Ziel veröffentlicht. Die Anzeige nennt auch innerhalb eines Ordners den Stand in Dateien und Bytes sowie die Transferrate. [Rclone Copy](https://rclone.org/commands/rclone_copy/)

Unter der Fortschrittsanzeige lassen sich diese Kopieraufträge pausieren, fortsetzen oder abbrechen. Beim Fortsetzen verwendet PelicanNAS vollständige Dateien aus dem Zwischenordner wieder, wenn Größe und Änderungszeit zur Quelle passen. Eine teilweise geschriebene Datei wird neu übertragen. Beim Abbrechen bleiben bereits veröffentlichte Ordner im Ziel.

Mit **Automatischen Job einrichten** speicherst du dieselbe Ordnerauswahl für einen täglichen oder wöchentlichen Zeitplan in Europe/Berlin. Bei einem USB-Volume kann auch das automatische Einhängen einen Lauf auslösen. Sind zwei USB-Volumes beteiligt, müssen beide eingebunden sein. Automatische Kopier- und Verschiebejobs schreiben bei jedem Lauf in einen eigenen datierten Unterordner. Synchronisieren verwendet den gewählten Zielordner direkt. Fehlt ein Speicher zum Termin, läuft der Job zum nächsten passenden Auslöser. Fehlende Quellordner werden im Ergebnis ausgewiesen.

Unter **Automatische Transferjobs** kannst du Jobs bearbeiten, pausieren, entfernen oder sofort starten. Die Liste zeigt den letzten Lauf mit Auslöser, Zeitpunkt und Ergebnis. Die Aufträge laufen nacheinander auf dem NAS weiter, wenn du den Browser schließt. Die Jobdefinitionen liegen unter `/etc/pelicannas/transfer-jobs`. Der bei der Webinstallation aktivierte `pelican-transfer-schedule.timer` prüft die Zeitpläne jede Minute.

Webinterface, Dienste, Konten, Samba-Kennwortdatenbank und Konfiguration liegen auf der eMMC. Die SFTP-Verzeichnisse auf der eMMC enthalten Einhängepunkte für die tatsächlichen Freigabeordner. Auf der eMMC werden dabei keine Kopien der Freigabedateien abgelegt. LUKS-Passphrasen werden bei der jeweiligen Aktion verarbeitet und nicht in der Webkonfiguration gespeichert.

## Teststufen

| Umgebung | Aufgabe |
| --- | --- |
| Build-Rechner | ARM64-Crossbuild, Prüfung der Kernel-Konfiguration und Artefakte |
| Generischer Linux-Gast mit zwei virtuellen Datenplatten | Btrfs-Vollreplikation, inkrementelle Replikation, Wiederherstellung und optional LUKS2. Der Gast kann über QEMU `virt` mit ARM64-Softwareemulation laufen. |
| WD My Cloud Home Duo | Pelican-Kernel und Device Tree, wiederholte Kaltstarts, eMMC, SATA, Leistungsaufnahme, Lüfter und AES |

Der Upstream meldet, dass sich Änderungen an fest eingebauten Treibern auf den CPU0-Boot-Hänger auswirken können. Die Build-Konfiguration übernimmt daher die erprobten Moduleinstellungen aus dem Release. Vor dem Einsatz eines neuen Builds ist ein Boot-Test auf der Pelican-Hardware erforderlich. [Pelican-Build-Anleitung](https://github.com/symops/pelican-6.18/blob/v6.18.59/BUILDING.md) · [QEMU-Plattform `virt`](https://www.qemu.org/docs/master/system/arm/virt.html)
