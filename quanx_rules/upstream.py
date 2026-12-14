"""Retrieve one immutable upstream snapshot with bounded retries."""

import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com/repos/MetaCubeX/meta-rules-dat/commits/sing"
GIT_REMOTE = "https://github.com/MetaCubeX/meta-rules-dat.git"
BRANCH = "sing"
ARCHIVE = "https://codeload.github.com/MetaCubeX/meta-rules-dat/tar.gz/{}"
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            old = urllib.parse.urlsplit(req.full_url)
            new = urllib.parse.urlsplit(redirected.full_url)
            if (old.scheme.lower(), old.netloc.lower()) != (new.scheme.lower(), new.netloc.lower()):
                redirected.remove_header("Authorization")
        return redirected


_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _retry(operation, delay, *, should_retry=None):
    for attempt in range(3):
        try:
            return operation()
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if attempt == 2 or (should_retry is not None and not should_retry(exc)):
                raise
            time.sleep(delay * (2 ** attempt))


def _is_github_api(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme.lower() == "https" and (parsed.hostname or "").lower() == "api.github.com"


def _github_token(url: str, token=None) -> str | None:
    if token is not None:
        return token.strip() or None
    if not _is_github_api(url):
        return None
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def _request(url, *, token=None, accept=None):
    headers = {"User-Agent": "quanx-rules"}
    if accept:
        headers["Accept"] = accept
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    return _OPENER.open(urllib.request.Request(url, headers=headers), timeout=60)


def _should_retry_api(exc: Exception) -> bool:
    return not (isinstance(exc, urllib.error.HTTPError) and exc.code in {401, 403, 404, 429})


def _resolve_via_git(git_url: str, branch: str, *, retry_delay=2) -> str:
    ref = f"refs/heads/{branch}"
    def fetch():
        try:
            result = subprocess.run(
                ["git", "-c", "credential.helper=", "ls-remote", "--exit-code", "--heads", "--", git_url, ref],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("git ls-remote timed out") from exc
        if result.returncode != 0:
            raise OSError(f"git ls-remote failed with exit code {result.returncode}")
        matches = [line.split("\t", 1) for line in result.stdout.splitlines() if "\t" in line]
        exact = [sha for sha, name in matches if name == ref]
        if len(exact) != 1 or not SHA_PATTERN.fullmatch(exact[0]):
            raise ValueError("git ls-remote returned an invalid commit SHA")
        return exact[0]
    return _retry(fetch, retry_delay, should_retry=lambda e: not isinstance(e, FileNotFoundError))


def resolve_snapshot(*, api_url=API, git_url=None, branch=BRANCH, token=None, retry_delay=2) -> str:
    auth_token = _github_token(api_url, token)
    def fetch():
        with _request(api_url, token=auth_token, accept="application/vnd.github+json") as response:
            value = json.load(response)
        sha = value.get("sha", "")
        if not isinstance(sha, str) or not SHA_PATTERN.fullmatch(sha):
            raise ValueError("upstream returned an invalid commit SHA")
        return sha
    fallback = GIT_REMOTE if git_url is None and api_url == API else git_url
    try:
        return _retry(fetch, retry_delay, should_retry=_should_retry_api)
    except (OSError, http.client.HTTPException) as exc:
        if not fallback:
            raise
        print(f"GitHub API commit lookup failed ({exc}); falling back to git ls-remote.", file=sys.stderr, flush=True)
        try:
            return _resolve_via_git(fallback, branch, retry_delay=retry_delay)
        except FileNotFoundError:
            raise exc


def download_snapshot(sha: str, destination: Path, *, archive_url=None, retry_delay=2) -> None:
    if not SHA_PATTERN.fullmatch(sha):
        raise ValueError("expected a full commit SHA")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    def fetch():
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as target:
            temporary = Path(target.name)
            try:
                with _request(archive_url or ARCHIVE.format(sha)) as response:
                    expected = response.headers.get("Content-Length")
                    size = 0
                    while block := response.read(1024 * 1024):
                        size += len(block)
                        if size > 1024 * 1024 * 1024:
                            raise ValueError("upstream archive exceeds 1 GiB")
                        target.write(block)
                    if size == 0 or (expected is not None and size != int(expected)):
                        raise ValueError("incomplete upstream archive")
                target.close()
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
    _retry(fetch, retry_delay)
