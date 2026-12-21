"""Tests for `trainer pair` URL normalization, pairing URI, and QR generation."""

from contextlib import redirect_stdout
import io
import unittest

from trainer.commands import pair


class PairCommandTests(unittest.TestCase):
    def test_normalize_server_url_strips_known_paths_and_rejects_http(self):
        self.assertEqual(
            pair.normalize_server_url("https://my-trainer.onrender.com/"),
            "https://my-trainer.onrender.com",
        )
        self.assertEqual(
            pair.normalize_server_url(
                "https://my-trainer.onrender.com/v1/health/batches"
            ),
            "https://my-trainer.onrender.com",
        )
        for bad in (
            "http://my-trainer.onrender.com",
            "https://user:pass@my-trainer.onrender.com",
            "not-a-url",
        ):
            with self.assertRaises(ValueError):
                pair.normalize_server_url(bad)

    def test_pairing_uri_and_qr_matrix_dimensions(self):
        token = "a" * 43
        uri = pair.build_pairing_uri("https://example.invalid", token)
        self.assertTrue(uri.startswith("opentrainer://pair?"))
        self.assertIn("url=https%3A%2F%2Fexample.invalid", uri)
        self.assertIn("token=" + token, uri)

        matrix = pair.make_qr_matrix(uri)
        size = len(matrix)
        self.assertGreaterEqual(size, 21)
        self.assertTrue(all(len(row) == size for row in matrix))
        self.assertTrue(all(matrix[0][c] == 1 for c in range(7)))
        self.assertTrue(all(matrix[6][c] == 1 for c in range(7)))
        rendered = pair.render_qr_terminal(matrix)
        self.assertGreater(len(rendered.splitlines()), 10)

    def test_cli_prints_hash_and_uri(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = pair.main(
                ["--url", "https://example.invalid", "--token", "t" * 40, "--no-qr"]
            )
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("HEALTH_UPLOAD_TOKEN_SHA256=" + pair.token_sha256("t" * 40), out)
        self.assertIn("opentrainer://pair?", out)


if __name__ == "__main__":
    unittest.main()
