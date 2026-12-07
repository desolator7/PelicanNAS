import hashlib
import json
import ssl
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mqtt_config
import mqtt_power
import mqtt_security
from nas_common import Conflict


class MqttSecurityTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for module in (mqtt_power, mqtt_security):
            for name in ("LOCK", "SECRET", "STATUS", "CONFIG"):
                stack.enter_context(patch.object(module, name, self.directory / name.lower()))
        stack.enter_context(patch.object(mqtt_power, "STATE", self.directory))
        for name in ("PENDING", "LEGACY_REPLAY", "REPLAY"):
            stack.enter_context(patch.object(mqtt_security, name, self.directory / name.lower()))
        self.profile = {"host": "mqtt.local", "port": 8883, "username": "nas",
                        "password": "broker-pass", "tls_mode": "verify", "ca_pem": "",
                        "power_enabled": False, "_generation": "f" * 32}
        self.fields = {"host": "mqtt.local", "port": 8883, "username": "nas",
                       "tlsMode": "verify", "powerEnabled": False}

    def test_password_stays_bound_to_every_broker_preference(self):
        self.assertEqual(mqtt_security.candidate(self.fields, self.profile)["password"], "broker-pass")
        with patch.object(mqtt_security, "validate_ca", return_value="other-ca"):
            for change in ({"host": "other.local"}, {"port": 1883}, {"username": "other"},
                           {"tlsMode": "insecure", "confirmInsecure": True}, {"caPem": "other-ca"}):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "Passwort"):
                    mqtt_security.candidate({**self.fields, **change}, self.profile)

    def test_new_and_downgraded_profile_cannot_enable_power(self):
        mqtt_security.SECRET.write_text("test-only-secret")
        for mode in ("plain", "insecure"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                mqtt_security.candidate({**self.fields, "tlsMode": mode, "confirmInsecure": True,
                                         "powerEnabled": True, "password": "other"}, self.profile)
        with self.assertRaisesRegex(ValueError, "bestätige.*unverschlüsselte"):
            mqtt_security.candidate({**self.fields, "tlsMode": "plain", "password": "other"}, None)
        new = mqtt_security.candidate({**self.fields, "tlsMode": "plain", "password": "other",
                                      "confirmInsecure": True}, None)
        self.assertEqual(new["tls_mode"], "plain")
        self.assertFalse(new["power_enabled"])

    def test_outdated_revision_is_rejected_before_connection(self):
        mqtt_security.write_json(mqtt_security.CONFIG, self.profile)
        with patch.object(mqtt_security, "check_connection") as probe:
            with self.assertRaisesRegex(Conflict, "zwischenzeitlich"):
                mqtt_security.change({**self.fields, "action": "apply", "revision": "stale"})
            probe.assert_not_called()

    def test_tls_contexts_enforce_the_chosen_policy(self):
        verified = Mock()
        mqtt_config.apply_connection_settings(verified, self.profile)
        context = verified.tls_set_context.call_args.args[0]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        verified.tls_insecure_set.assert_not_called()

        insecure = Mock()
        mqtt_config.apply_connection_settings(insecure, {**self.profile, "tls_mode": "insecure"})
        context = insecure.tls_set_context.call_args.args[0]
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        self.assertFalse(context.check_hostname)
        insecure.tls_insecure_set.assert_called_once_with(True)

    def test_legacy_migration_preserves_replay_and_keeps_plain_telemetry(self):
        mqtt_security.write_json(mqtt_security.CONFIG, {
            "host": "mqtt.local", "username": "nas", "password": "broker-pass", "tls": False,
            "command_secret": "test-command-secret",
        })
        mqtt_security.LEGACY_REPLAY.write_text("100")
        mqtt_security.migrate()
        migrated = mqtt_security.load_config()
        self.assertNotIn("command_secret", migrated)
        self.assertEqual(mqtt_security.SECRET.read_text(), "test-command-secret")
        self.assertEqual(migrated["tls_mode"], "plain")
        self.assertEqual(migrated["port"], 1883)
        self.assertFalse(migrated["power_enabled"])
        self.assertEqual(mqtt_security.REPLAY.read_text(), "100\n")
        mqtt_security.REPLAY.write_text("110")
        mqtt_security.migrate()
        self.assertEqual(mqtt_security.REPLAY.read_text(), "110")
        self.assertEqual(mqtt_security.load_config(), migrated)
        public = json.dumps(mqtt_security.status())
        self.assertNotIn("test-command-secret", public)
        self.assertNotIn("broker-pass", public)

    def test_failed_install_restores_the_original_configuration(self):
        mqtt_security.write_json(mqtt_security.CONFIG, self.profile)
        with patch.object(mqtt_security, "service", return_value=True) as service, \
                patch.object(mqtt_security, "check_connection") as probe, \
                patch.object(mqtt_security, "wait_for_connection", return_value=False), \
                patch.object(mqtt_security, "audit") as audit:
            with self.assertRaisesRegex(Conflict, "wiederhergestellt"):
                mqtt_security.change({**self.fields, "action": "apply", "password": "candidate"})
            self.assertEqual(probe.call_args.args[0]["password"], "candidate")
            self.assertEqual(sum(call.args == ("restart",) for call in service.call_args_list), 2)
            audit.assert_called_once_with("mqtt_rollback", "Vorherige MQTT-Konfiguration wiederhergestellt")
        self.assertEqual(mqtt_security.load_config(), self.profile)
        self.assertFalse(mqtt_security.PENDING.exists())

    def test_power_checks_mode_generation_signature_and_persists_replay(self):
        secret = "test-command-secret"
        mqtt_power.SECRET.write_text(secret)
        generation = self.profile["_generation"]
        mqtt_power.STATUS.write_text(json.dumps({"generation": generation, "state": "connected"}))
        stamp = time.time_ns() // 10**6
        signature = hashlib.sha256(f"reboot {stamp} {secret}".encode()).hexdigest()
        payload = f"reboot {stamp} {signature}".encode()
        with patch.object(mqtt_power, "schedule") as schedule, patch("builtins.print"):
            for mode in ("plain", "insecure", "verify"):
                mqtt_security.write_json(mqtt_power.CONFIG, {
                    **self.profile, "power_enabled": True, "tls_mode": mode,
                })
                if mode != "verify":
                    self.assertFalse(mqtt_power.accept(generation, payload))
            self.assertFalse(mqtt_power.accept("stale", payload))
            self.assertFalse(mqtt_power.accept(generation, payload[:-2]))
            self.assertTrue(mqtt_power.accept(generation, payload))
            self.assertFalse(mqtt_power.accept(generation, payload))
            schedule.assert_called_once_with("reboot")
        self.assertEqual((self.directory / "last-command").read_text(), f"{stamp}\n")


if __name__ == "__main__":
    unittest.main()
