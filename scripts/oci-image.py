"""Verify and extract a pinned build image from Docker Hub."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import urllib.request

REGISTRY = "https://registry-1.docker.io/v2"


def digest(file):
    with file.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    directory = Path(sys.argv[1])
    repository, pin = sys.argv[2:4]
    auth_url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repository}:pull"
    with urllib.request.urlopen(auth_url, timeout=30) as response:
        token = json.load(response)["token"]

    def fetch(path, destination, accept):
        request = urllib.request.Request(
            f"{REGISTRY}/{repository}/{path}",
            headers={"Authorization": f"Bearer {token}", "Accept": accept},
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            with destination.open("wb") as stream:
                while data := response.read(1024 * 1024):
                    stream.write(data)

    manifest = directory / "manifest.json"
    fetch(f"manifests/{pin}", manifest, "application/vnd.oci.image.manifest.v1+json")
    if digest(manifest) != pin:
        raise ValueError("OCI-Manifest stimmt nicht mit der Prüfsumme überein.")
    root = directory / "root"
    root.mkdir()
    layer = directory / "layer.tar"
    for entry in json.loads(manifest.read_bytes())["layers"]:
        expected = entry["digest"]
        fetch(f"blobs/{expected}", layer, "application/octet-stream")
        if digest(layer) != expected:
            raise ValueError("OCI-Schicht stimmt nicht mit der Prüfsumme überein.")
        members = subprocess.check_output(["bsdtar", "-tf", str(layer)], text=True)
        if any(Path(name).name.startswith(".wh.") for name in members.splitlines()):
            raise ValueError("Das Build-Image enthält OCI-Whiteouts.")
        subprocess.run(
            ["bsdtar", "--no-same-owner", "--no-same-permissions", "-xf", str(layer), "-C", str(root)],
            check=True,
        )


if __name__ == "__main__":
    main()
