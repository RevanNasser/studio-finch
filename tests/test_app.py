"""Security-focused tests for Studio Finch's first-run experience."""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi import HTTPException


os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("GOOGLE_CLIENT_SECRET", "test-client-secret")
os.environ.setdefault("PUBLIC_BASE_URL", "https://studio-finch.test")
os.environ.setdefault("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ.setdefault("APP_ADMIN_TOKEN", "test-admin-token")
os.environ.setdefault("MCP_TOKEN", "test-mcp-token")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as studio_finch  # noqa: E402


class StudioFinchSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db = studio_finch.DB
        self.original_admin = studio_finch.ADMIN
        self.original_mcp_token = studio_finch.MCP_TOKEN
        self.original_legacy_token = studio_finch.LEGACY_MCP_QUERY_TOKEN
        studio_finch.DB = str(Path(self.temp_dir.name) / "tokens.db")
        studio_finch.ADMIN = "admin-token"
        studio_finch.MCP_TOKEN = "mcp-token"
        studio_finch.LEGACY_MCP_QUERY_TOKEN = None
        studio_finch.init_db()

    def tearDown(self):
        studio_finch.DB = self.original_db
        studio_finch.ADMIN = self.original_admin
        studio_finch.MCP_TOKEN = self.original_mcp_token
        studio_finch.LEGACY_MCP_QUERY_TOKEN = self.original_legacy_token
        self.temp_dir.cleanup()

    def test_mcp_rejects_administrative_token(self):
        verifier = studio_finch.AppTokenVerifier()

        self.assertIsNone(asyncio.run(verifier.verify_token("admin-token")))
        access_token = asyncio.run(verifier.verify_token("mcp-token"))

        self.assertIsNotNone(access_token)
        self.assertEqual(access_token.subject, "mcp-client")

    def test_legacy_mcp_token_is_only_a_migration_compatibility_path(self):
        studio_finch.LEGACY_MCP_QUERY_TOKEN = "legacy-token"

        self.assertTrue(studio_finch.valid_mcp_token("mcp-token"))
        self.assertTrue(studio_finch.valid_mcp_token("legacy-token"))
        self.assertFalse(studio_finch.valid_mcp_token("admin-token"))

    def test_oauth_state_must_match_and_cannot_be_reused(self):
        studio_finch.save_oauth_state("expected-state")

        with self.assertRaises(HTTPException) as invalid_state:
            studio_finch.consume_oauth_state("wrong-state")
        self.assertEqual(invalid_state.exception.status_code, 400)

        with self.assertRaises(HTTPException) as consumed_state:
            studio_finch.consume_oauth_state("expected-state")
        self.assertEqual(consumed_state.exception.status_code, 400)

        studio_finch.save_oauth_state("fresh-state")
        studio_finch.consume_oauth_state("fresh-state")

    def test_setup_screen_never_exposes_tokens(self):
        response = studio_finch.setup()
        html = response.body.decode()

        self.assertIn("Your channel data, ready for better questions.", html)
        self.assertIn("MCP token", html)
        self.assertIn("MCP_TOKEN", html)
        self.assertNotIn("mcp-token", html)
        self.assertNotIn("admin-token", html)


if __name__ == "__main__":
    unittest.main()
