from datetime import UTC, datetime, timedelta

import pytest
import yaml
from servers import GoogleServer, ICloudServer

from calsync import accounts as accounts_module
from calsync import cli
from calsync.accounts import Accounts, SetupError, read_env, require_owner, write_private
from calsync.backup import back_up
from calsync.config import load_config, parse_config
from calsync.ledger import Ledger
from calsync.providers.base import ProviderError
from calsync.providers.google import SCOPES, GoogleProvider
from calsync.providers.icloud import ICloudProvider

NOW = datetime(2027, 3, 1, tzinfo=UTC)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    google, icloud = GoogleServer(), ICloudServer()
    google.put("g1", summary="SECRET G", start={"date": "2099-01-04"}, end={"date": "2099-01-05"})
    icloud.put("home", "i1", "SUMMARY:SECRET I\nDTSTART:20990104T090000Z")
    providers = {
        "google": GoogleProvider(google, sleep=lambda s: None),
        "icloud": ICloudProvider("me@me.com", "pw", icloud, sleep=lambda s: None),
    }
    monkeypatch.setattr(Accounts, "connect", lambda self, kinds=("google", "icloud"): providers)
    config = tmp_path / "config.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "calendars": {
                    "i_home": {"provider": "icloud", "id": "home"},
                    "g_home": {"provider": "google", "id": "me@gmail.com"},
                    "g_new": {"provider": "google", "create_as": "New"},
                },
                "pairs": [["i_home", "g_home"]],
            }
        )
    )

    def run(*args):
        return cli.main(["--config", str(config), "--data", str(tmp_path / "data"), *args])

    return run, tmp_path, google, icloud, providers


def test_sync_is_a_dry_run_and_hides_titles_by_default(setup, capsys):
    run, tmp, google, icloud, _ = setup
    assert run("sync") == cli.OK
    out = capsys.readouterr().out
    assert "Nothing was changed" in out and "2 create" in out and "SECRET" not in out
    assert run("sync", "--titles") == cli.OK
    assert '"SECRET I", 2099-01-04' in capsys.readouterr().out
    assert {m for m, _ in google.requests} == {"GET"}
    assert {m for m, _ in icloud.requests} == {"GET", "PROPFIND", "REPORT"} - {"GET"}
    assert not (tmp / "data").exists()
    assert run("sync", "--apply") == cli.SETUP
    assert {m for m, _ in google.requests} == {"GET"}


def test_list_and_suggest(setup, capsys, tmp_path):
    run, _, google, icloud, _ = setup
    google.calendars.append({"id": "h2", "summary": "home", "accessRole": "owner"})
    icloud.calendars["ABC-2"] = "Family & Friends"
    icloud.files["ABC-2"] = {}
    icloud.read_only = {"ABC-2"}
    assert run("list-calendars") == cli.OK
    assert "Holidays  [read-only]" in capsys.readouterr().out
    assert run("list-calendars", "--suggest") == cli.OK
    draft = tmp_path / "draft.yaml"
    draft.write_text(capsys.readouterr().out)
    config = load_config(draft)
    assert config.calendars["g_home"].id == "h2"
    assert config.calendars["g_family_friends"].create_as == "Family & Friends"
    assert config.route_between("g_family_friends", "i_family_friends")
    assert config.route_between("i_family_friends_2", "g_family_friends_2").writeback is False
    assert config.route_between("g_family_friends_2", "i_family_friends_2") is None


def test_backup_saves_everything_privately(setup, capsys):
    run, tmp, _google, icloud, _ = setup
    icloud.put("home", "odd", "SUMMARY:Unparseable\nDTSTART:garbage")
    assert run("backup") == cli.OK
    assert "i_home: 2 events" in capsys.readouterr().out
    (folder,) = (tmp / "data/backups").iterdir()
    assert {f.name for f in folder.iterdir()} == {"i_home.ics", "g_home.ics", "g_home.json"}
    text = (folder / "i_home.ics").read_text()
    assert "SECRET I" in text and "Unparseable" in text
    assert "SECRET G" in (folder / "g_home.ics").read_text()
    assert folder.stat().st_mode & 0o077 == 0
    assert all(f.stat().st_mode & 0o077 == 0 for f in folder.iterdir())


def test_backup_is_all_or_nothing_and_prunes_only_its_own_old_folders(setup):
    _, tmp, google, _, providers = setup
    root = tmp / "backups"
    config = parse_config(
        {
            "calendars": {
                "i": {"provider": "icloud", "id": "home"},
                "g": {"provider": "google", "id": "me@gmail.com"},
            },
            "pairs": [["i", "g"]],
        }
    )

    def go(now):
        return back_up(config, providers, Ledger(), root, now)

    go(NOW)
    go(NOW + timedelta(days=20))
    (root / "my notes").mkdir()
    google.failures = [ConnectionAbortedError()]
    with pytest.raises(ConnectionAbortedError):
        go(NOW + timedelta(days=40))
    assert len(list(root.iterdir())) == 3  # nothing half-written, nothing pruned
    go(NOW + timedelta(days=40))
    names = {f.name for f in root.iterdir()}
    assert names == {"my notes", "2027-03-21T000000Z", "2027-04-10T000000Z"}


def test_vanished_calendar_stops_the_backup(setup, capsys):
    run, tmp, _, icloud, _ = setup
    del icloud.files["home"]
    assert run("backup") == cli.ATTENTION
    assert "Stopped" in capsys.readouterr().err
    assert list((tmp / "data/backups").iterdir()) == []


# --- credentials ------------------------------------------------------------------------------


def test_missing_or_exposed_credentials_explain_what_to_do(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ICLOUD_USERNAME", raising=False)
    monkeypatch.delenv("ICLOUD_APP_PASSWORD", raising=False)
    env = tmp_path / ".env"
    accounts = Accounts(tmp_path / "data", env)
    with pytest.raises(SetupError, match="calsync auth"):
        accounts.connect(["google"])
    with pytest.raises(SetupError, match="ICLOUD_USERNAME is not set"):
        accounts.connect(["icloud"])
    env.write_text("ICLOUD_USERNAME=me@me.com\nICLOUD_APP_PASSWORD='abcd-efgh'\n")
    env.chmod(0o644)
    with monkeypatch.context() as m, pytest.raises(SetupError, match="chmod 600") as e:
        m.setattr(type(env), "chmod", lambda *a: None)  # a folder where this does not work
        accounts.connect(["icloud"])
    assert "abcd" not in str(e.value)
    env.chmod(0o600)
    assert accounts.connect(["icloud"])["icloud"].http.session.auth == ("me@me.com", "abcd-efgh")
    assert cli.main(["--data", str(tmp_path / "data"), "auth"]) == cli.SETUP
    assert "google_client.json is missing" in capsys.readouterr().err


def test_a_private_file_copied_with_open_permissions_is_tightened(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1")
    env.chmod(0o666)
    assert Accounts(tmp_path, env).setting("A") == "1"
    assert env.stat().st_mode & 0o777 == 0o600


def test_the_folder_owner_is_checked_and_named(tmp_path, monkeypatch):
    require_owner(tmp_path)
    owner = tmp_path.stat()
    monkeypatch.setattr(accounts_module.os, "getuid", lambda: owner.st_uid + 1)
    with pytest.raises(SetupError, match=f'user: "{owner.st_uid}:{owner.st_gid}"'):
        require_owner(tmp_path)
    with pytest.raises(SetupError, match="missing"):
        require_owner(tmp_path / "nope")


def test_env_parsing_and_private_files(tmp_path):
    path = tmp_path / "deep" / "file"
    write_private(path, '# note\nA = 1\nB="x=y"\n')
    assert read_env(path) == {"A": "1", "B": "x=y"}
    write_private(path, "A=2")
    assert path.stat().st_mode & 0o777 == 0o600 and read_env(path) == {"A": "2"}


def test_google_access_is_read_only():
    assert SCOPES == ["https://www.googleapis.com/auth/calendar.readonly"]


def test_provider_error_is_not_a_crash(setup, capsys):
    run, _, google, _, _ = setup
    google.failures = [ProviderError("boom")]
    assert run("list-calendars") == cli.ATTENTION
