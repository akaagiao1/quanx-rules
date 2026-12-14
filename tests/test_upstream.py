from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error

from quanx_rules.upstream import API, ARCHIVE, _github_token, download_snapshot, resolve_snapshot
from tests.helpers import SHA


class UpstreamTests(unittest.TestCase):
    def server(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join()
        self.addCleanup(cleanup)
        return f"http://127.0.0.1:{server.server_port}"

    def git_remote_with_branch(self, branch="sing"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        remote = root / "remote.git"
        work = root / "work"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", branch, str(work)], check=True, capture_output=True)
        (work / "README.md").write_text("snapshot\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(work), "-c", "user.name=test", "-c", "user.email=test@example.com",
             "commit", "-m", "initial"],
            check=True, capture_output=True,
        )
        sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "origin", f"HEAD:refs/heads/{branch}"], check=True, capture_output=True)
        return str(remote), sha

    def test_commit_lookup_retries_and_returns_a_pinned_sha(self):
        class Handler(BaseHTTPRequestHandler):
            attempts = 0
            def do_GET(self):
                Handler.attempts += 1
                if Handler.attempts == 1:
                    self.send_response(503)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(('{"sha":"' + SHA + '"}').encode())
            def log_message(self, *args):
                pass
        self.assertEqual(resolve_snapshot(api_url=self.server(Handler), retry_delay=0), SHA)

    def test_commit_lookup_sends_bearer_token_when_provided(self):
        seen = {}
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen["auth"] = self.headers.get("Authorization")
                seen["version"] = self.headers.get("X-GitHub-Api-Version")
                seen["accept"] = self.headers.get("Accept")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(('{"sha":"' + SHA + '"}').encode())
            def log_message(self, *args):
                pass
        self.assertEqual(resolve_snapshot(api_url=self.server(Handler), token="test-secret", retry_delay=0), SHA)
        self.assertEqual(seen["auth"], "Bearer test-secret")
        self.assertEqual(seen["version"], "2022-11-28")
        self.assertEqual(seen["accept"], "application/vnd.github+json")

    def test_env_github_token_is_only_sent_to_github_api_host(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": "primary-token", "GH_TOKEN": "secondary-token"}, clear=True):
            self.assertEqual(_github_token(API), "primary-token")
            self.assertIsNone(_github_token("http://127.0.0.1:8000/commits/sing"))
            self.assertIsNone(_github_token(ARCHIVE.format(SHA)))
        with patch.dict(os.environ, {"GITHUB_TOKEN": "  ", "GH_TOKEN": "secondary-token"}, clear=True):
            self.assertEqual(_github_token(API), "secondary-token")

        seen_download_auth = []
        class ArchiveHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen_download_auth.append(self.headers.get("Authorization"))
                body = b"archive-bytes"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                pass
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"GITHUB_TOKEN": "primary-token"}):
            dest = Path(temp) / "src.tgz"
            download_snapshot(SHA, dest, archive_url=self.server(ArchiveHandler), retry_delay=0)
            self.assertEqual(dest.read_bytes(), b"archive-bytes")
        self.assertEqual(seen_download_auth, [None])

    def test_cross_origin_redirect_strips_authorization_header(self):
        seen = {}
        class TargetHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen["target_auth"] = self.headers.get("Authorization")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(('{"sha":"' + SHA + '"}').encode())
            def log_message(self, *args):
                pass
        target_url = self.server(TargetHandler) + "/commits/sing"

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen["origin_auth"] = self.headers.get("Authorization")
                self.send_response(302)
                self.send_header("Location", target_url)
                self.end_headers()
            def log_message(self, *args):
                pass
        origin_url = self.server(RedirectHandler)
        self.assertEqual(resolve_snapshot(api_url=origin_url, token="secret-token", retry_delay=0), SHA)
        self.assertEqual(seen["origin_auth"], "Bearer secret-token")
        self.assertIsNone(seen["target_auth"])

    def test_rate_limited_api_falls_back_to_git_ls_remote_without_retrying(self):
        remote, expected_sha = self.git_remote_with_branch("sing")
        class Handler(BaseHTTPRequestHandler):
            attempts = 0
            def do_GET(self):
                Handler.attempts += 1
                self.send_response(403, "rate limit exceeded")
                self.end_headers()
            def log_message(self, *args):
                pass
        resolved = resolve_snapshot(api_url=self.server(Handler), git_url=remote, branch="sing", retry_delay=0)
        self.assertEqual(resolved, expected_sha)
        self.assertEqual(Handler.attempts, 1)

    def test_rate_limited_api_without_fallback_fails_fast(self):
        class Handler(BaseHTTPRequestHandler):
            attempts = 0
            def do_GET(self):
                Handler.attempts += 1
                self.send_response(403, "rate limit exceeded")
                self.end_headers()
            def log_message(self, *args):
                pass
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            resolve_snapshot(api_url=self.server(Handler), retry_delay=0)
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(Handler.attempts, 1)

    def test_missing_git_binary_reraises_original_api_error(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(403, "rate limit exceeded")
                self.end_headers()
            def log_message(self, *args):
                pass
        with patch("quanx_rules.upstream.subprocess.run", side_effect=FileNotFoundError("git")) as mock_run:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                resolve_snapshot(api_url=self.server(Handler), git_url="https://example.invalid/repo.git", retry_delay=0)
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(mock_run.call_count, 1)

    def test_truncated_http_download_never_replaces_good_cache(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"incomplete")
            def log_message(self, *args):
                pass
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / "src.tgz"
            dest.write_bytes(b"previous")
            with self.assertRaises(Exception):
                download_snapshot(SHA, dest, archive_url=self.server(Handler), retry_delay=0)
            self.assertEqual(dest.read_bytes(), b"previous")
