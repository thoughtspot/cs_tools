from __future__ import annotations

import pathlib

from cs_tools.sync.base import DatabaseSyncer
from cs_tools.sync.snowflake.syncer import Snowflake
import pytest
import sqlalchemy as sa


@pytest.fixture()
def no_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop __finalize__ from opening a real connection (create_all / Session.begin)."""
    monkeypatch.setattr(DatabaseSyncer, "__finalize__", lambda *_: None)


@pytest.fixture()
def key_file(tmp_path: pathlib.Path) -> pathlib.Path:
    # pydantic.FilePath only requires the path to exist; engine construction never reads it
    # (the key is loaded lazily by the driver at connect time, which these tests do not reach).
    kf = tmp_path / "rsa_key.p8"
    kf.write_text("-----BEGIN PRIVATE KEY-----\nnot-a-real-key\n-----END PRIVATE KEY-----\n")
    return kf


def _snowflake(**overrides) -> Snowflake:
    kwargs = {
        "account_name": "acct",
        "username": "u",
        "warehouse": "w",
        "role": "r",
        "database": "d",
        "schema": "s",
        "authentication": "basic",
        "secret": "pw",
    }
    kwargs.update(overrides)
    return Snowflake(**kwargs)


@pytest.mark.usefixtures("no_connect")
def test_keypair_credentials_are_not_placed_in_the_url(key_file: pathlib.Path) -> None:
    """
    Regression guard: newer snowflake-sqlalchemy raises ArgumentError when 'private_key_file'
    is passed via the URL query string. Sensitive params must ride in connect_args on
    create_engine() instead. See snowflake.sqlalchemy.util._reject_or_warn.
    """
    syncer = _snowflake(authentication="key-pair", secret="pw", private_key_path=str(key_file))

    url = str(syncer.make_url())
    connect_args = syncer.make_connect_args()

    assert "private_key" not in url
    assert connect_args["private_key_file"] == str(key_file)
    assert connect_args["private_key_file_pwd"] == "pw"


@pytest.mark.usefixtures("no_connect")
def test_keypair_engine_builds_without_argument_error(key_file: pathlib.Path) -> None:
    """The engine must construct; the previous URL-based approach raised ArgumentError here."""
    syncer = _snowflake(authentication="key-pair", secret="pw", private_key_path=str(key_file))
    assert isinstance(syncer._engine, sa.engine.Engine)


@pytest.mark.usefixtures("no_connect")
def test_query_tag_rides_in_connect_args_not_the_url() -> None:
    """session_parameters belong in connect_args, not serialized into the URL query string."""
    syncer = _snowflake(authentication="basic", secret="pw")

    assert "connect_args" not in str(syncer.make_url())
    assert "query_tag" in syncer.make_connect_args()["session_parameters"]


@pytest.mark.usefixtures("no_connect")
@pytest.mark.parametrize("authentication", ["basic", "sso", "oauth"])
def test_non_keypair_auth_still_builds(authentication: str) -> None:
    """basic / sso / oauth are untouched by the key-pair code path and must still build cleanly."""
    secret = None if authentication == "sso" else "pw"
    syncer = _snowflake(authentication=authentication, secret=secret)

    assert isinstance(syncer._engine, sa.engine.Engine)
    assert "private_key" not in str(syncer.make_url())


class RecordingSession:
    """Stands in for the syncer's SQLAlchemy session, keeping the SQL it was asked to run."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement, *_, **__):
        self.statements.append(str(statement))
        return self

    def scalar(self) -> None:
        return None


def _table(*columns: sa.Column) -> sa.Table:
    return sa.Table("t", sa.MetaData(), *columns)


@pytest.mark.usefixtures("no_connect")
def test_merge_into_a_table_whose_columns_are_all_key_only_inserts() -> None:
    # `WHEN MATCHED THEN UPDATE SET` WITH NOTHING AFTER IT IS A SNOWFLAKE SYNTAX ERROR.
    syncer = _snowflake()
    syncer._session = session = RecordingSession()  # type: ignore[assignment]
    table = _table(sa.Column("a", sa.String, primary_key=True), sa.Column("b", sa.String, primary_key=True))

    syncer.merge_into(into=table, from_="@stage")

    (sql,) = session.statements
    assert "WHEN     MATCHED" not in sql
    assert "UPDATE SET" not in sql
    assert "WHEN NOT MATCHED THEN INSERT (a, b) VALUES (SOURCE.a, SOURCE.b)" in sql


@pytest.mark.usefixtures("no_connect")
def test_merge_into_updates_the_columns_outside_the_key() -> None:
    syncer = _snowflake()
    syncer._session = session = RecordingSession()  # type: ignore[assignment]
    table = _table(sa.Column("a", sa.String, primary_key=True), sa.Column("b", sa.String))

    syncer.merge_into(into=table, from_="@stage")

    (sql,) = session.statements
    assert "WHEN     MATCHED THEN UPDATE SET TARGET.b = SOURCE.b" in sql


def test_staged_csv_keeps_empty_strings_apart_from_null(tmp_path: pathlib.Path) -> None:
    # THE STAGE READS AN UNQUOTED EMPTY FIELD AS NULL, AND "" AS AN EMPTY STRING.
    from cs_tools.sync import utils as sync_utils

    data = [{"k": "1", "v": ""}, {"k": "2", "v": None}, {"k": "3", "v": 'say "hi"'}, {"k": 4, "v": True}]

    with sync_utils.temp_csv_for_upload(tmp=tmp_path, filename="t", data=data, quote_all_but_null=True) as fd:
        text = pathlib.Path(fd.name).read_bytes().decode("utf-8")

    assert text.split("\r\n") == ['"1"|""', '"2"|', '"3"|"say ""hi"""', '"4"|"True"', ""]
