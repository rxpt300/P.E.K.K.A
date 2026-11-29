"""Cloud opt-in checks; no API key or network access required."""

import os
import unittest
from unittest.mock import patch

from engine.voice.gemini_llm import GeminiLLM
from engine.voice.mode import current_mode, select_mode


class OfflinePolicyTests(unittest.TestCase):
    def test_key_alone_does_not_enable_cloud(self):
        with patch.dict(os.environ, {}, clear=True):
            provider = GeminiLLM(api_key="test-placeholder")
            self.assertEqual(current_mode(), "offline")
            self.assertFalse(provider.configured)
            provider.warm()  # Must return before importing the SDK or calling it.
            self.assertIsNone(provider._client)

    def test_explicit_auto_enables_cloud_only_with_key(self):
        with patch.dict(os.environ, {}, clear=True):
            select_mode("auto")
            self.assertTrue(GeminiLLM(api_key="test-placeholder").configured)
            self.assertFalse(GeminiLLM(api_key="").configured)
            select_mode("offline")
            self.assertFalse(GeminiLLM(api_key="test-placeholder").configured)

    def test_unknown_environment_value_fails_closed(self):
        for value in ["", "online", "automatic", "offlien"]:
            with self.subTest(value=value), patch.dict(os.environ, {"PEKKA_LLM_MODE": value}):
                self.assertEqual(current_mode(), "offline")
                self.assertFalse(GeminiLLM(api_key="test-placeholder").configured)

    def test_invalid_selection_does_not_enable_cloud(self):
        with patch.dict(os.environ, {"PEKKA_LLM_MODE": "offline"}):
            with self.assertRaises(ValueError):
                select_mode("typo")
            self.assertEqual(current_mode(), "offline")
