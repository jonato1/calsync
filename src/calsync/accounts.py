"""Credentials and connections. Secrets stay in private files and are never printed."""

from __future__ import annotations

import os
import stat
from collections.abc import Collection
from pathlib import Path

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials

from .providers.base import Guarded, Provider
from .providers.google import SCOPES, SERVICE_SCOPES, SETUP_SCOPES, GoogleProvider
from .providers.icloud import ICloudProvider

# Calendars whose title starts with this can be written to without being in write_to.
TEST_PREFIX = "calsync test"


class SetupError(Exception):
    """Something the user needs to set up. The message says what to do."""


class Accounts:
    def __init__(self, data_dir: Path, env_file: Path):
        self.env_file = env_file
        self.client_file = data_dir / "google_client.json"
        self.token_file = data_dir / "google_token.json"
        self.service_file = data_dir / "google_service.json"

    def connect(self, kinds: Collection[str] = ("google", "icloud")) -> dict[str, Provider]:
        """Read-only connections."""
        makers = {"google": self._google, "icloud": self._icloud}
        return {kind: makers[kind]() for kind in makers if kind in kinds}

    def connect_writable(self, kinds: Collection[str]) -> dict[str, Provider]:
        """Connections that can write, but only to test and approved calendars."""
        makers = {"google": self._google_service, "icloud": self._icloud}
        return {
            kind: Guarded(makers[kind](write=True), TEST_PREFIX) for kind in makers if kind in kinds
        }

    def google_setup(self) -> tuple[Provider, str]:
        """A one-time connection to create and share calendars, and the address to share with.

        The user approves it in the browser. The sign-in is kept in memory only.
        """
        email = self._service_credentials().service_account_email
        creds = self._browser_sign_in(SETUP_SCOPES)
        missing = set(SETUP_SCOPES) - set(creds.granted_scopes or SETUP_SCOPES)
        if missing:
            raise SetupError("tick every box on Google's permission page, then run it again")
        return GoogleProvider(AuthorizedSession(creds), write=True), email

    def google_sign_in(self) -> None:
        """Open a browser for the user to approve read-only access, then save the token."""
        creds = self._browser_sign_in(SCOPES)
        if not creds.refresh_token:
            raise SetupError("Google did not return a lasting sign-in; run auth again")
        write_private(self.token_file, creds.to_json())

    def _browser_sign_in(self, scopes: list[str]) -> Credentials:
        from google_auth_oauthlib.flow import InstalledAppFlow

        _require_private(self.client_file, "download the OAuth client file from Google Cloud")
        try:
            flow = InstalledAppFlow.from_client_secrets_file(str(self.client_file), scopes)
        except ValueError as e:
            raise SetupError(f"{self.client_file} is not a Desktop OAuth client file") from e
        return flow.run_local_server(port=0, access_type="offline", prompt="consent")

    def _service_credentials(self, scopes: list[str] | None = None):
        _require_private(self.service_file, "see 'Turning on writing' in the README")
        try:
            return service_account.Credentials.from_service_account_file(
                str(self.service_file), scopes=scopes
            )
        except (ValueError, GoogleAuthError) as e:
            raise SetupError(f"{self.service_file} is not a service account key") from e

    def _google_service(self, write: bool = False) -> Provider:
        creds = self._service_credentials(SERVICE_SCOPES)
        return GoogleProvider(AuthorizedSession(creds), write=write, service=True)

    def _google(self) -> Provider:
        if not self.token_file.exists() and self.service_file.exists():
            return self._google_service()
        _require_private(self.token_file, "run: calsync auth")
        try:
            creds = Credentials.from_authorized_user_file(str(self.token_file), SCOPES)
        except (ValueError, GoogleAuthError) as e:
            raise SetupError(f"{self.token_file} is damaged; run: calsync auth") from e
        return GoogleProvider(AuthorizedSession(creds))

    def _icloud(self, write: bool = False) -> Provider:
        found = []
        for name in ("ICLOUD_USERNAME", "ICLOUD_APP_PASSWORD"):
            value = self.setting(name)
            if not value:
                raise SetupError(f"{name} is not set; fill it in in {self.env_file}")
            found.append(value)
        return ICloudProvider(*found, write=write)

    def setting(self, name: str) -> str | None:
        """From the environment (as in the container), else from the .env file."""
        if value := os.environ.get(name):
            return value
        if not self.env_file.exists():
            return None
        _require_private(self.env_file, "")
        return read_env(self.env_file).get(name) or None


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[name.strip()] = value
    return values


def _require_private(path: Path, how: str) -> None:
    if not path.exists():
        raise SetupError(f"{path} is missing; {how}")
    if _shared(path):
        # Copying a file to a NAS often loses its permissions, so put them right if we can.
        try:
            path.chmod(0o600)
        except OSError:
            pass
        if _shared(path):
            raise SetupError(f'{path} can be read by other users; run: chmod 600 "{path}"')
    if not os.access(path, os.R_OK):
        raise SetupError(f"{path} cannot be read by this user")


def _shared(path: Path) -> bool:
    return bool(stat.S_IMODE(path.stat().st_mode) & 0o077)


def require_owner(folder: Path) -> None:
    """In a container, say which user to run as instead of failing on permissions later."""
    if not folder.is_dir():
        raise SetupError(f"{folder} is missing; check the folder under 'volumes'")
    owner = folder.stat()
    if owner.st_uid == os.getuid():
        return
    if owner.st_uid == 0:
        raise SetupError(f"{folder} belongs to root; create it with an ordinary account instead")
    raise SetupError(
        f"{folder} belongs to another user; in the compose file, set "
        f'user: "{owner.st_uid}:{owner.st_gid}"'
    )


def write_private(path: Path, text: str) -> None:
    """Write a file only this user can read, replacing any old one in a single step."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".new")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(temporary, path)
