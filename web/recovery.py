"""Write a verified, passphrase-protected bare-metal backup to a selected USB disk."""

import array
import fcntl
import gzip
import hashlib
import json
import os
import re
import select
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

import usb
import usb_operations
from nas_common import Conflict, load, locked, output, save

MIB = 1024**2
EMMC = Path("/dev/mmcblk0")
SYS = Path("/sys/class/block")
DATA = Path("/srv/pelican/data")
STORE = DATA / ".pelican-recovery"
KIT = STORE / "boot"
RUNTIME = Path("/run/pelican-recovery")
SOCKET = "/run/pelican-recovery.sock"
STATUS = RUNTIME / "status.json"
ROOT_UUID = "09993189-8ac3-40dd-a5ec-bcb6db55d113"
EMMC_BYTES = 3909091328
BOOT_BYTES = 128 * MIB
BOOT_FILES = ("emmc.uImage", "rescue.emmc.dtb", "rescue.root.emmc.cpio.gz_pad.img",
              "pelican-debian.tar.xz", "RETTUNG.txt")
BUSY = "running"


def run(*args, data=None, timeout=180, cwd=None):
    # Arguments contain device names and paths only. Secrets travel on stdin.
    return subprocess.run(args, input=data, stdin=subprocess.DEVNULL if data is None else None,
                          stdout=subprocess.DEVNULL, check=True, timeout=timeout, cwd=cwd)


def sector_value(dev, field):
    return int((SYS / dev.name / field).read_text())


def storage():
    ids = Path("/etc/pelicannas/storage/data").read_text().split()
    if len(ids) != 2 or output("findmnt", "-nro", "UUID", "-M", str(DATA), check=False) != ids[1]:
        raise Conflict("Für die Vorbereitung muss der verschlüsselte Datenträger SATA 1 eingebunden sein.")
    STORE.mkdir(mode=0o700, exist_ok=True)
    for path in (STORE, KIT):
        info = path.lstat() if path.exists() else None
        if not info or not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o077:
            raise Conflict("Das geschützte Verzeichnis mit dem Rettungssystem fehlt oder hat falsche Rechte.")
    if not (KIT / "SHA256SUMS").is_file():
        raise Conflict("Das startfähige Rettungssystem fehlt auf SATA 1.")


def target(fields):
    disk, _ = usb.device(fields, whole=True)
    usb.confirmation(fields, disk)
    usb.require_unused_disk(disk)
    node = SYS / Path(disk["path"]).name
    if (node / "ro").read_text().strip() != "0" or disk["features"]["logicalBlockBytes"] != "512":
        raise Conflict("Der Stick muss beschreibbar sein und logische 512-Byte-Sektoren haben.")
    if int(disk["size"]) < 512 * MIB:
        raise Conflict("Der Stick ist zu klein. Die endgültige Mindestgröße hängt vom aktuellen System ab.")
    return disk


def check_phrase(fields):
    value = fields.get("passphrase")
    if not isinstance(value, str) or not 16 <= len(value) <= 256 or any(c in value for c in "\0\r\n"):
        raise ValueError("Eine eigene Rettungspassphrase mit 16 bis 256 Zeichen eingeben.")
    if value != fields.get("repeat"):
        raise ValueError("Die Rettungspassphrasen stimmen nicht überein.")
    return value.encode()


def report(phase, message):
    save(STATUS, {"phase": phase, "message": message, "pid": os.getpid(),
                  "start": Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]})


def status():
    state = load(STATUS, {"phase": "idle", "message": ""})
    if state["phase"] == BUSY:
        try:
            alive = Path(f"/proc/{int(state['pid'])}/stat").read_text().rsplit(")", 1)[1].split()[19] == state["start"]
        except (FileNotFoundError, ProcessLookupError):
            alive = False
        if not alive:
            return {"phase": "error", "message": "Der Schreibvorgang wurde unterbrochen. Stick erneut erstellen."}
    return {key: state[key] for key in ("phase", "message")}


def submit(fields):
    check_phrase(fields)
    target(fields)
    storage()
    if status()["phase"] == BUSY:
        raise Conflict("Ein Rettungsstick wird bereits erstellt.")
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(12)
        conn.connect(SOCKET)
        conn.sendall(json.dumps(fields).encode() + b"\n")
        conn.shutdown(socket.SHUT_WR)
        with conn.makefile("rb") as stream:
            reply = json.loads(stream.readline(8192))
    if "error" in reply:
        raise Conflict(reply["error"])
    return reply


def thaw_guard(pid, mark, mounts):
    # This process is in its own systemd unit. SIGKILL or OOM in the writer also thaws the NAS.
    try:
        pidfd = os.pidfd_open(int(pid))
    except ProcessLookupError:
        pidfd = None
    if pidfd is not None:
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)
        poller.poll(240000)
        os.close(pidfd)
    Path(mark).touch()
    for mount in reversed(mounts):
        subprocess.run(["fsfreeze", "-u", mount], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@contextmanager
def frozen(mounts):
    if output("systemctl", "list-units", "--no-legend", "--plain", "--state=activating,active,deactivating",
              "pelican-thaw-*.service"):
        raise Conflict("Die vorherige eMMC-Sicherung wird noch freigegeben.")
    token = uuid.uuid4().hex
    guard = "pelican-thaw-" + token
    mark = RUNTIME / token
    run("systemd-run", "--quiet", "--collect", "--service-type=exec", "--unit=" + guard,
        "--property=StandardOutput=null", "--property=StandardError=null",
        sys.executable, __file__, "thaw", str(os.getpid()), str(mark), *mounts)
    attempted = []
    try:
        for mount in mounts:
            attempted.append(mount)
            run("fsfreeze", "-f", mount, timeout=45)
        yield
        if mark.exists():
            raise Conflict("Das Zeitlimit für eine konsistente eMMC-Sicherung wurde erreicht.")
    finally:
        with usb_operations.defer_interrupt():
            # Deadline or process death can race the explicit thaw. Ensure every mount is attempted.
            thawed = [subprocess.run(["fsfreeze", "-u", mount], capture_output=True).returncode
                      for mount in reversed(attempted)]
            if not any(thawed) or mark.exists():
                run("systemctl", "stop", guard, timeout=10)
                mark.unlink(missing_ok=True)
            else:
                raise Conflict("Das Freigeben eines Dateisystems war verzögert. Der unabhängige Wächter ist aktiv.")


def stream_range(source, length, consume):
    if length < 0:
        raise ValueError("Überlappende Abbildbereiche.")
    while length:
        chunk = source.read(min(length, 2 * MIB))
        if not chunk:
            raise OSError("Unvollständiges Abbild.")
        consume(chunk)
        length -= len(chunk)


def disk_layout():
    if (Path("/proc/device-tree/model").read_bytes().rstrip(b"\0") != b"WD My Cloud Home Duo"
            or sector_value(EMMC, "size") * 512 != EMMC_BYTES
            or output("findmnt", "-nro", "SOURCE,UUID", "-M", "/").split() != [str(EMMC) + "p5", ROOT_UUID]):
        raise Conflict("Die aktive eMMC oder die PelicanNAS-Systempartition passt nicht zur Duo.")
    lines = output("findmnt", "-rn", "-o", "SOURCE,TARGET,FSTYPE").splitlines()
    mounts = {}
    seen = set()
    for line in lines:
        source, dest, kind = line.split()
        if not source.startswith(str(EMMC)):
            continue
        dev = Path(source.split("[", 1)[0])
        seen.add(dev)
        if dest in ("/", "/state") and kind == "ext4" and source == str(dev):
            mounts[dev] = dest
    if set(mounts) != seen or mounts.get(Path(str(EMMC) + "p5")) != "/":
        raise Conflict("Zusätzliche eMMC-Dateisysteme vor der Sicherung aushängen.")
    return mounts


def capture(work, payload):
    mounts = disk_layout()
    clones = {}
    report(BUSY, "Konsistenter Stand von Debian und Einstellungen wird erfasst.")
    with ExitStack() as files:
        copies = []
        for dev in mounts:
            size = sector_value(dev, "size") * 512
            raw = work / (dev.name + ".raw")
            source = files.enter_context(dev.open("rb", buffering=0))
            destination = files.enter_context(raw.open("xb", buffering=0))
            copies.append((source, destination, size))
        # e2fsprogs probes writable mountpoints. Only raw read-only descriptors
        # may touch the frozen filesystems, including when / itself is frozen.
        with frozen(sorted(mounts.values())):
            for source, destination, size in copies:
                stream_range(source, size, destination.write)
                if destination.tell() != size:
                    raise OSError("Unvollständige Kopie der eMMC-Partition.")
    for dev in mounts:
        raw = work / (dev.name + ".raw")
        image = work / (dev.name + ".ext4")
        run("e2image", "-ra", raw, image)
        run("e2fsck", "-fn", image)
        clones[sector_value(dev, "start") * 512] = (image, raw.stat().st_size)
        raw.unlink()
    report(BUSY, "Systemabbild mit Bootbereich, Konten, Schlüsseln und Datenbanken wird komprimiert.")
    raw_hash = hashlib.sha256()
    image = payload / "emmc.img.gz"
    with EMMC.open("rb", buffering=0) as disk, gzip.open(image, "wb", compresslevel=1) as archive:
        def append(chunk):
            raw_hash.update(chunk)
            archive.write(chunk)

        for start, (clone, size) in sorted(clones.items()):
            stream_range(disk, start - disk.tell(), append)
            with clone.open("rb") as part:
                actual = clone.stat().st_size
                if actual > size:
                    raise Conflict("Die ermittelte eMMC-Partitionsgröße ist ungültig.")
                stream_range(part, actual, append)
            disk.seek(start + actual)
            stream_range(disk, size - actual, append)
        stream_range(disk, EMMC_BYTES - disk.tell(), append)
    (payload / "emmc.manifest").write_text(f"{raw_hash.hexdigest()} {EMMC_BYTES}\n")
    for clone, _ in clones.values():
        clone.unlink()


def verify_payload(directory):
    digest, size = (directory / "emmc.manifest").read_text().split()
    if not re.fullmatch("[0-9a-f]{64}", digest) or int(size) != EMMC_BYTES:
        raise ValueError("Ungültiges eMMC-Manifest.")
    calculated = hashlib.sha256()
    with gzip.open(directory / "emmc.img.gz", "rb") as archive:
        stream_range(archive, EMMC_BYTES, calculated.update)
        if archive.read(1) or calculated.hexdigest() != digest:
            raise Conflict("Das verschlüsselte Abbild hat die Rückleseprüfung nicht bestanden.")


def sparse(path, size):
    with path.open("xb") as file:
        file.truncate(size)


def encrypt(work, payload, key):
    container = work / "system.luks"
    used = (payload / "emmc.img.gz").stat().st_size
    sparse(container, (used // MIB + used // (15 * MIB) + 56) * MIB)
    report(BUSY, "Das Systemabbild wird mit LUKS2 verschlüsselt.")
    run("cryptsetup", "luksFormat", "--type", "luks2", *usb.PBKDF, "--batch-mode", "--label",
        "PELICAN-RECOVERY", "--key-file=-", container, data=key)
    name = "pelican-stick-" + work.name.removeprefix("write-")
    mapper = Path("/dev/mapper") / name
    mount = work / "check"
    mount.mkdir()
    try:
        run("cryptsetup", "open", "--type", "luks2", "--key-file=-", container, name, data=key)
        run("mkfs.ext4", "-q", "-m", "0", "-L", "PELICANBACKUP", "-d", payload, mapper)
        run("e2fsck", "-fn", mapper)
        run("mount", "-t", "ext4", "-o", "ro,noload,nosuid,nodev,noexec", mapper, mount)
        report(BUSY, "Das verschlüsselte Systemabbild wird geöffnet und vollständig geprüft.")
        verify_payload(mount)
    finally:
        with usb_operations.defer_interrupt():
            if os.path.ismount(mount):
                run("umount", mount)
            if mapper.exists():
                run("cryptsetup", "close", name)
    return container


def boot_image(work):
    manifest = (KIT / "SHA256SUMS").read_text().splitlines()
    if len(manifest) != len(BOOT_FILES) or {line[66:] for line in manifest} != set(BOOT_FILES):
        raise Conflict("Das Rettungssystem hat ein unvollständiges Manifest.")
    run("sha256sum", "--strict", "-c", "SHA256SUMS", cwd=KIT)
    boot = work / "boot.fat"
    sparse(boot, BOOT_BYTES)
    run("mkfs.fat", "-F", "32", "-h", "2048", "-n", "PELICANBOOT", boot)
    for filename in (*BOOT_FILES, "SHA256SUMS"):
        run("mcopy", "-i", boot, KIT / filename, "::/")
    run("fsck.fat", "-n", boot)
    return boot


def table_image(work, capacity, backup_size):
    start = BOOT_BYTES + MIB
    if start + backup_size + MIB > capacity:
        need = (start + backup_size + MIB + MIB - 1) // MIB
        raise Conflict(f"Der Stick ist zu klein. Dieses Abbild benötigt {need} MiB.")
    table = work / "gpt.img"
    sparse(table, capacity)
    layout = (f'label: gpt\nunit: sectors\n\nstart=2048, size={BOOT_BYTES // 512}, type=EBD0A0A2-B9E5-4433-87C0-68B6B72699C7, name="PelicanBoot"\n'
              f'start={start // 512}, size={backup_size // 512}, type=CA7D7CCB-63ED-4C53-861C-1742536059CC, name="PelicanBackup"\n')
    run("sfdisk", "--no-tell-kernel", table, data=layout.encode())
    run("sfdisk", "--verify", table)
    return table


def block_info(fd, ioctl):
    data = array.array("Q", [0])
    fcntl.ioctl(fd, ioctl, data, True)
    return data[0]


def write_stick(fields, disk, work, boot, backup):
    capacity = int(disk["size"])
    length = backup.stat().st_size
    table = table_image(work, capacity, length)
    target(fields)
    path = disk["path"]
    sequence = sector_value(Path(path), "diskseq")
    fd = os.open(path, os.O_RDWR | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+b", buffering=0) as dest:
        identity = hashlib.sha256(f"{path}:{sequence}".encode()).hexdigest()[:16]
        if (not stat.S_ISBLK(os.fstat(fd).st_mode) or block_info(fd, 0x80081280) != sequence or
                identity != disk["id"] or block_info(fd, 0x80081272) != capacity):
            raise Conflict("Der angeschlossene Datenträger hat sich geändert.")
        regions = [(boot, 0, MIB, BOOT_BYTES), (backup, 0, MIB + BOOT_BYTES, length),
                   (table, capacity - 33 * 512, capacity - 33 * 512, 33 * 512), (table, 0, 0, MIB)]
        hashes = []
        report(BUSY, "Bootpartition, verschlüsselte Sicherung und GPT werden auf den Stick geschrieben.")
        for source, src, dst, size in regions:
            digest = hashlib.sha256()
            dest.seek(dst)
            def write(chunk):
                digest.update(chunk)
                if dest.write(chunk) != len(chunk):
                    raise OSError("Unvollständiger USB-Schreibzugriff.")
            with source.open("rb") as file:
                file.seek(src)
                stream_range(file, size, write)
            hashes.append(digest.digest())
        os.fsync(fd)
        fcntl.ioctl(fd, 0x1261)  # BLKFLSBUF: verify from the device after flushing the page cache.
        report(BUSY, "Geschriebene Partitionen und Partitionstabelle werden vom Stick zurückgelesen.")
        for (_, _, offset, size), expected in zip(regions, hashes):
            dest.seek(offset)
            digest = hashlib.sha256()
            stream_range(dest, size, digest.update)
            if digest.digest() != expected:
                raise Conflict("Die Rückleseprüfung des USB-Sticks ist fehlgeschlagen.")
        fcntl.ioctl(fd, 0x125f)  # BLKRRPART
    run("udevadm", "settle", "--timeout=15")


def discard_interrupted_jobs():
    # The storage lock excludes a live writer. Private mounts vanish with its unit.
    for path in STORE.glob("write-*"):
        meta = path.lstat()
        if not (stat.S_ISDIR(meta.st_mode) and meta.st_uid == 0 and meta.st_mode & 0o077 == 0
                and re.fullmatch(r"write-[a-z0-9_]{8}", path.name)):
            continue
        name = "pelican-stick-" + path.name.removeprefix("write-")
        if (Path("/dev/mapper") / name).exists():
            run("cryptsetup", "close", name)
        shutil.rmtree(path)


def worker():
    os.umask(0o077)
    accepted = False
    try:
        fields = json.loads(sys.stdin.buffer.readline(16384))
        key = check_phrase(fields)
        with usb_operations.operation(), locked():
            disk = target(fields)
            storage()
            discard_interrupted_jobs()
            if shutil.disk_usage(STORE).free < 3 * EMMC_BYTES:
                raise Conflict("Auf SATA 1 werden vorübergehend 11 GiB freier Platz benötigt.")
            report(BUSY, "Rettungssystem wird geprüft.")
            print(json.dumps(status()), flush=True)
            accepted = True
            with tempfile.TemporaryDirectory(prefix="write-", dir=STORE) as temp:
                work = Path(temp)
                boot = boot_image(work)
                payload = work / "payload"
                payload.mkdir()
                capture(work, payload)
                backup = encrypt(work, payload, key)
                write_stick(fields, disk, work, boot, backup)
            report("done", f"Rettungsstick auf {disk['path']} erstellt und vollständig zurückgelesen.")
    except Exception as exc:
        known = isinstance(exc, (ValueError, Conflict, usb_operations.Interrupted))
        message = str(exc) if known else "Erstellung fehlgeschlagen. Details stehen im Systemjournal des Rettungsdienstes."
        if not known:
            # Exclude input, environment and command payloads from the system journal.
            print(f"Rettungsstick: {type(exc).__name__}: {exc}", file=sys.stderr)
        if accepted:
            report("error", message)
        else:
            print(json.dumps({"error": message}), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["thaw"]:
        thaw_guard(sys.argv[2], sys.argv[3], sys.argv[4:])
    elif sys.argv[1:] == ["write"]:
        worker()
