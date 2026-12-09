"""Offline regressions for trust boundaries required before any live integration."""

import copy
import hashlib
import socket
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from tests.helpers import NOW, config, fixture
from wechat_studio.adapter import InvalidPayload, MockWechatAdapter
from wechat_studio.config import settings
from wechat_studio.editorial import review_article, validate_article, validate_assets
from wechat_studio.rendering import render_article
from wechat_studio.safety import WorkflowError, atomic_json, https_url, reject_symlink_path
from wechat_studio.sources import fetch_original


class ProductionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.article = fixture(self.root)
        self.assets = copy.deepcopy(self.article["assets"])
        self.assets[0]["path"] = str(self.root / "cover.png")

    def review(self, article):
        return review_article(article, self.assets, settings(overrides=config()), NOW)

    def test_parent_symlinks_rejected_before_creating_adapter_preview_or_json(self):
        real = self.root / "protected"
        real.mkdir()
        link = self.root / "alias"
        link.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(WorkflowError, "symlink_path"):
            reject_symlink_path(link / "missing" / "new.json")
        with self.assertRaises(InvalidPayload):
            MockWechatAdapter(link / "mock.sqlite3")
        with self.assertRaisesRegex(WorkflowError, "symlink_path"):
            atomic_json(link / "payload.json", {"safe": True})
        with self.assertRaisesRegex(WorkflowError, "symlink_path"):
            render_article(self.article, self.assets, link / "preview")
        self.assertEqual(list(real.iterdir()), [])

    def test_adapter_rechecks_path_on_each_connection(self):
        adapter = MockWechatAdapter(self.root / "mock.sqlite3")
        moved = self.root / "other.sqlite3"
        adapter.path.rename(moved)
        adapter.path.symlink_to(moved)
        before = moved.read_bytes()
        with self.assertRaises(InvalidPayload):
            adapter.create_draft({"content": "safe"}, "operation")
        self.assertEqual(moved.read_bytes(), before)

    def test_asset_parent_symlink_and_unknown_role_are_rejected(self):
        linked = self.root / "linked"
        linked.symlink_to(self.root, target_is_directory=True)
        altered = copy.deepcopy(self.assets)
        altered[0]["path"] = str(linked / "cover.png")
        with self.assertRaisesRegex(WorkflowError, "symlink_path"):
            validate_assets(altered)
        for role in ("video", "x_attachment", None, {"role": "inline"}):
            altered = copy.deepcopy(self.assets)
            altered.append({**altered[0], "id": "unknown", "role": role})
            with self.assertRaisesRegex(WorkflowError, "invalid_asset_role"):
                validate_assets(altered)

    def test_authorization_fields_require_explicit_strings(self):
        for field, value in (("license_basis", True), ("owner", {"name": "Unknown"}),
                             ("license_basis", "   "), ("scope", "x_attachment")):
            altered = copy.deepcopy(self.assets)
            altered[0][field] = value
            with self.assertRaisesRegex(WorkflowError, "wechat_image_authorization_required"):
                validate_assets(altered)
        for value in (None, [None], [{}]):
            with self.assertRaises(WorkflowError):
                validate_assets(value)

    def test_nontext_evidence_and_verification_defaults_do_not_pass_rules(self):
        for field, value in (("excerpt", ["format parameter accepts a JSON schema"]),
                             ("publisher", {"name": "Ollama"}),
                             ("origin_id", ["ollama"]), ("primary", 1),
                             ("verified", "true"), ("primary", None)):
            altered = copy.deepcopy(self.article)
            altered["sources"][0][field] = value
            result = self.review(altered)
            self.assertFalse(result["rule_passed"], (field, value))
            self.assertIn("source_evidence_invalid", result["blockers"])

    def test_claim_source_ids_and_claim_text_must_be_text(self):
        for field, value in (("source_ids", [{}]), ("source_ids", "doc"),
                             ("text", True), ("evidence_quote", ["not text"])):
            altered = copy.deepcopy(self.article)
            altered["claims"][0][field] = value
            result = self.review(altered)
            self.assertFalse(result["rule_passed"])
            self.assertIn("claim_unsupported", result["blockers"])
        for field in ("sources", "claims", "assets"):
            altered = copy.deepcopy(self.article)
            altered[field] = [None]
            with self.assertRaisesRegex(WorkflowError, "invalid_article"):
                validate_article(altered)

    def test_source_allowlist_is_a_nonempty_host_collection(self):
        for allowlist in (None, [], "example.com", [""], ["*"], ["https://example.com"],
                          ["example.com/"], [None], {"example.com": True}):
            # None is accepted by generic URL validation, but never by source retrieval.
            with self.subTest(allowlist=allowlist):
                with patch("wechat_studio.http_reader.socket.getaddrinfo") as dns:
                    with self.assertRaises(WorkflowError):
                        fetch_original("https://example.com/document", allowlist)
                    dns.assert_not_called()
        self.assertEqual(https_url("https://docs.example.com/", ["EXAMPLE.COM"]),
                         "https://docs.example.com/")
        with self.assertRaises(WorkflowError):
            https_url("https://example.com.attacker.test/", ["example.com"])

    def test_mapped_private_scoped_and_mixed_dns_addresses_fail_before_connection(self):
        for literal in ("127.0.0.1", "10.0.0.1", "::1", "::ffff:127.0.0.1",
                        "::ffff:8.8.8.8", "64:ff9b::7f00:1", "2002:0a00:0001::1",
                        "2001:4860:4860::8888%en0"):
            records = [(socket.AF_INET6 if ":" in literal else socket.AF_INET,
                        socket.SOCK_STREAM, 6, "", (literal, 443))]
            with self.subTest(literal=literal):
                with patch("wechat_studio.http_reader.socket.getaddrinfo", return_value=records), \
                     patch("wechat_studio.http_reader.socket.socket") as connect:
                    with self.assertRaisesRegex(WorkflowError, "private_destination"):
                        fetch_original("https://example.com/", ["example.com"])
                    connect.assert_not_called()
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (literal, 443))
                   for literal in ("8.8.8.8", "127.0.0.1")]
        with patch("wechat_studio.http_reader.socket.getaddrinfo", return_value=records):
            with self.assertRaisesRegex(WorkflowError, "private_destination"):
                fetch_original("https://example.com/", ["example.com"])

    def test_dns_failure_and_credential_like_urls_fail_with_fixed_codes(self):
        with patch("wechat_studio.http_reader.socket.getaddrinfo", side_effect=socket.gaierror("secret")):
            with self.assertRaisesRegex(WorkflowError, "^source_dns_failed$"):
                fetch_original("https://example.com/", ["example.com"])
        for parameter in ("client_secret", "app_secret", "refresh-token", "apiKey", "cookie"):
            with self.assertRaises(WorkflowError):
                https_url("https://example.com/?" + parameter + "=not-a-real-secret")

    def validate_image_bytes(self, data):
        path = self.root / "image.bin"
        path.write_bytes(data)
        assets = copy.deepcopy(self.assets)
        assets[0].update(path=str(path), sha256=hashlib.sha256(data).hexdigest())
        return validate_assets(assets)

    @staticmethod
    def png(width=2, height=2, *, raw=None, color=2, depth=8, interlace=0):
        def chunk(kind, body):
            return struct.pack("!I", len(body)) + kind + body + struct.pack(
                "!I", zlib.crc32(kind + body) & 0xffffffff)
        header = struct.pack("!2I5B", width, height, depth, color, 0, 0, interlace)
        if raw is None:
            channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color, 1)
            raw = (b"\0" + b"\x80" * (width * channels)) * height
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))

    def test_complete_baseline_png_variants_are_accepted(self):
        for color in (0, 2, 4, 6):
            with self.subTest(color=color):
                self.validate_image_bytes(self.png(color=color))
        self.validate_image_bytes((self.root / "cover.png").read_bytes())

    def test_fake_header_truncation_crc_scanlines_and_trailing_stream_rejected(self):
        valid = self.png()
        corrupt_crc = bytearray(valid)
        corrupt_crc[-1] ^= 1
        for data in (valid[:8], valid[:-1], bytes(corrupt_crc), valid + b"trailing",
                     self.png(raw=b"short"), self.png(raw=b"\x05" + b"\0" * 6
                                                       + b"\0" + b"\0" * 6)):
            with self.subTest(size=len(data)):
                with self.assertRaisesRegex(WorkflowError, "invalid_png"):
                    self.validate_image_bytes(data)

    def test_dimensions_and_inflated_data_are_bounded(self):
        # Explicit dimensions fail before attempting a tiny IDAT. The second payload
        # expands far beyond a 2x2 image and must stop at the declared length + 1.
        with self.assertRaisesRegex(WorkflowError, "image_dimensions_exceeded"):
            self.validate_image_bytes(self.png(width=100_000, height=100_000, raw=b"\0"))
        with self.assertRaisesRegex(WorkflowError, "invalid_png"):
            self.validate_image_bytes(self.png(raw=b"\0" * 2_000_000))

    def test_unsupported_decoders_fail_explicitly_without_format_guessing(self):
        for data in (b"\xff\xd8\xffpretend-jpeg", b"GIF89apretend-gif",
                     b"RIFF\x00\x00\x00\x00WEBPpretend-webp",
                     self.png(depth=16), self.png(interlace=1), self.png(color=3)):
            with self.subTest(signature=data[:12]):
                with self.assertRaisesRegex(WorkflowError, "image_decoder_unavailable"):
                    self.validate_image_bytes(data)


if __name__ == "__main__":
    unittest.main()
