"""Settings: a fresh clone without .env gets one readable message, not a stack trace (N182)."""

import os
import unittest
from unittest.mock import patch

from app.core.config import MissingSettingsError, load_settings


class LoadSettingsTests(unittest.TestCase):
    def test_missing_database_settings_name_themselves_and_point_to_env_example(self):
        """Without .env and environment variables the error lists the absent names and the fix."""
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(MissingSettingsError) as raised:
                load_settings(env_file=None)

        message = str(raised.exception)
        self.assertIn("POSTGRES_DB", message)
        self.assertIn("POSTGRES_PASSWORD", message)
        self.assertIn("Copy .env.example to .env", message)

    def test_error_is_a_value_error_the_pipeline_reports_in_one_line(self):
        """data_pipeline catches ValueError and prints its message instead of a stack trace."""
        self.assertTrue(issubclass(MissingSettingsError, ValueError))

    def test_settings_from_the_environment_need_no_file(self):
        """CI and the database tests pass the settings as environment variables."""
        environment = {
            "POSTGRES_DB": "db",
            "POSTGRES_USER": "user",
            "POSTGRES_PASSWORD": "secret",
        }
        with patch.dict(os.environ, environment, clear=True):
            settings = load_settings(env_file=None)

        self.assertEqual(settings.postgres_db, "db")
        self.assertEqual(settings.postgres_host, "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
