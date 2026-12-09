import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import access
import certificates as cert
import ssh_keys as ssh
import tls_identity
from nas_common import Conflict


class IdentityTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for module, name, value in [(cert, "CONFIG", self.root), (ssh, "STATE", self.root/"requests"),
                                    (ssh,"AUTHORIZED",self.root/"authorized"), (access,"CONFIG",self.root/"access.json")]:
            stack.enter_context(patch.object(module, name, value))
        stack.enter_context(patch.object(cert.grp, "getgrnam", return_value=type("Group", (), {"gr_gid":os.getgid()})))
        stack.enter_context(patch.object(cert, "record"))
        stack.enter_context(patch.object(cert, "guard_active", return_value=True))
        stack.enter_context(patch.object(ssh, "record"))
        self.fields = dict(revision="original", names=["localhost","127.0.0.1"], host="localhost")

    def change(self, action, served=None, **data):
        cert.change(dict(self.fields, action=action, **data), served)

    def test_mqtt_trust_bundle_is_independent_of_https_chain(self):
        pem, _ = cert.generate(self.fields, False)
        (self.root / "tls.crt").write_bytes(pem)
        with patch("mqtt_security.load_config", return_value={"ca_pem": pem.decode() * 32}):
            self.assertEqual(len(cert.inspect()["mqtt"]["cas"]), 32)
        with patch("mqtt_security.load_config", return_value={"ca_file": str(self.root / "missing")}):
            status = cert.inspect()
            self.assertIn("error", status["mqtt"])
            self.assertEqual(status["active"]["names"], self.fields["names"])

    def test_trial_and_fresh_connection(self):
        self.change("renew")
        candidate = cert.state()["candidate"]["id"]
        self.assertNotIn("PRIVATE",cert.download("candidate"))
        with patch.object(cert, "probe", return_value=True):
            self.change("activate",id=candidate)
        self.assertEqual(tls_identity.active(self.root),candidate)
        with self.assertRaises(Conflict):
            self.change("confirm","original",id=candidate)
        self.change("confirm",{"version":candidate,"accepted":cert.time.monotonic(),"host":"localhost"},id=candidate)
        self.assertNotIn("trial",cert.state())
        self.assertFalse((cert.state_dir()/"pending").exists())

    def test_failed_probe_timeout_and_reboot_revert(self):
        self.change("renew")
        identity = cert.state()["candidate"]["id"]
        with patch.object(cert, "probe", return_value=False), self.assertRaises(Conflict):
            self.change("activate",id=identity)
        self.assertEqual(tls_identity.active(self.root),"original")
        for reason in ("timeout","boot"):
            with patch.object(cert, "probe", return_value=True):
                self.change("activate",id=identity)
            data = cert.state()
            data["trial"]["deadline" if reason=="timeout" else "boot"] = 0
            cert.expire(data)
            self.assertEqual(tls_identity.active(self.root),"original")
            self.assertFalse((cert.state_dir()/"pending").exists())

    def test_import_chain_and_csr_answer(self):
        self.change("csr")
        subject = x509.load_pem_x509_csr(cert.download("csr").encode())
        self.assertTrue(subject.is_signature_valid)
        now = datetime.now(timezone.utc)
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,"Test CA")])
        def build(key, name, ca, days=30):
            return (x509.CertificateBuilder().subject_name(name).issuer_name(ca_name).public_key(key)
                    .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(days=2))
                    .not_valid_after(now+timedelta(days=days)).add_extension(x509.BasicConstraints(ca,None),True))
        ca = build(ca_key.public_key(),ca_name,True).sign(ca_key,hashes.SHA256()).public_bytes(cert.PEM)
        def leaf(days):
            return (build(subject.public_key(),subject.subject,False,days)
                    .add_extension(subject.extensions.get_extension_for_class(x509.SubjectAlternativeName).value,False)
                    .sign(ca_key,hashes.SHA256()).public_bytes(cert.PEM))
        csr = cert.state()["csr"]
        self.change("signed",csr=csr,certificate=(leaf(30)+ca).decode())
        candidate = cert.state()["candidate"]["id"]
        for pem in [ca+leaf(30),leaf(-1)+ca,ca+ca]:
            with self.assertRaises(ValueError):
                self.change("signed",csr=csr,certificate=pem.decode())
        with self.assertRaises(ValueError):
            self.change("signed",csr=csr,certificate=(leaf(30)+ca).decode(),host="other.local")
        key = ca_key.private_bytes(cert.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode()
        with self.assertRaises(ValueError):
            self.change("import",key=key,certificate=(leaf(30)+ca).decode())
        self.assertEqual(cert.state()["candidate"]["id"],candidate)
        self.change("import",key=(cert.state_dir()/(csr+".key")).read_text(),certificate=(leaf(30)+ca).decode())

    def key(self,name):
        path = self.root/name
        subprocess.run(["ssh-keygen","-q","-t","ed25519","-N","","-C",name,"-f",str(path)],check=True)
        return path.with_suffix(".pub").read_text().strip()

    def test_admin_requires_other_login_and_preserves_existing_lines(self):
        first, second = self.key("first"), self.key("second")
        raw = "# existing settings\n"+first+"\n"
        ssh.AUTHORIZED.write_text(raw)
        def stage(action, **fields):
            ssh.stage(dict(action=action,revision=ssh.revision(ssh.AUTHORIZED.read_text()),**fields))
            return ssh.pending(ssh.AUTHORIZED.read_text())["id"]
        auth = self.root/"auth"
        auth.write_text("publickey "+first)
        with self.assertRaises(Conflict):
            stage("remove", fingerprint=ssh.parse(first)["fingerprint"])
        ticket = stage("add",public=second,label="Laptop")
        self.assertEqual(ssh.AUTHORIZED.read_text(),raw)
        os.utime(auth,(auth.stat().st_atime,ssh.pending(raw)["created"]-1))
        with self.assertRaises(Conflict):
            ssh.commit(ticket,auth,lambda item:True)
        os.utime(auth,(auth.stat().st_atime,ssh.pending(raw)["created"]+1))
        ssh.commit(ticket,auth,lambda item:True)
        ticket = stage("remove",fingerprint=ssh.parse(first)["fingerprint"])
        with self.assertRaises(Conflict):
            ssh.commit(ticket,auth,lambda item:True)
        auth.write_text("publickey "+second)
        os.utime(auth,(auth.stat().st_atime,ssh.pending(ssh.AUTHORIZED.read_text())["created"]+1))
        ssh.commit(ticket,auth,lambda item:True)
        self.assertIn("# existing settings",ssh.AUTHORIZED.read_text())
        self.assertNotIn(first,ssh.AUTHORIZED.read_text())
        ticket=stage("add",public=first)
        ssh.AUTHORIZED.write_text(ssh.AUTHORIZED.read_text()+"# manual change\n")
        with self.assertRaises(Conflict):
            ssh.commit(ticket,auth,lambda item:True)
        ticket=stage("add",public=first)
        with patch.object(ssh.time,"monotonic",return_value=float("inf")), self.assertRaises(Conflict):
            ssh.commit(ticket,auth,lambda item:True)

    def test_sftp_existing_accounts_add_remove_disable(self):
        first,second = self.key("first"),self.key("second")
        account = dict(key=first,sftp=True,smb=True,smbSet=True,rights={"share":"rw"})
        access.save(access.CONFIG,{**access.DEFAULT,"users":{"nas":account}})
        def update(action,**fields):
            keys=ssh.user_lines(access.config()["users"]["nas"])
            with patch.object(access,"apply"),patch.object(access,"status"):
                access.change(dict(section="ssh-keys",action=action,name="nas",revision=ssh.revision("\n".join(keys)),**fields))
        update("add", public=second,label="Backup")
        self.assertEqual(len(ssh.user_lines(access.config()["users"]["nas"])),2)
        update("remove",fingerprint=ssh.parse(second)["fingerprint"])
        with self.assertRaises(Conflict):
            update("remove",fingerprint=ssh.parse(first)["fingerprint"])
        update("remove",fingerprint=ssh.parse(first)["fingerprint"],disableSftp=True)
        final=access.config()["users"]["nas"]
        self.assertEqual([final["keys"],final["sftp"],final["rights"],final["smbSet"]],[[],False,{"share":"rw"},True])


if __name__ == "__main__":
    unittest.main()
