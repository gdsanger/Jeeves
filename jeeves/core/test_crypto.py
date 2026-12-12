from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from jeeves.core import crypto

KEY_A = Fernet.generate_key().decode()
KEY_B = Fernet.generate_key().decode()


class CryptoTests(SimpleTestCase):
    @override_settings(JEEVES_ENCRYPTION_KEYS=[KEY_A])
    def test_round_trip_and_ciphertext_differs(self):
        token = crypto.encrypt("geheim")
        self.assertNotIn("geheim", token)
        self.assertEqual(crypto.decrypt(token), "geheim")

    @override_settings(JEEVES_ENCRYPTION_KEYS=[])
    def test_missing_key_is_a_configuration_error(self):
        with self.assertRaises(ImproperlyConfigured):
            crypto.encrypt("x")

    def test_rotation_old_key_still_decrypts(self):
        with self.settings(JEEVES_ENCRYPTION_KEYS=[KEY_A]):
            token = crypto.encrypt("alt")
        with self.settings(JEEVES_ENCRYPTION_KEYS=[KEY_B, KEY_A]):
            self.assertEqual(crypto.decrypt(token), "alt")

    def test_unknown_key_raises_secret_unreadable(self):
        with self.settings(JEEVES_ENCRYPTION_KEYS=[KEY_A]):
            token = crypto.encrypt("x")
        with (
            self.settings(JEEVES_ENCRYPTION_KEYS=[KEY_B]),
            self.assertRaises(crypto.SecretUnreadable),
        ):
            crypto.decrypt(token)
