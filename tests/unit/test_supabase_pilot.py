"""No credentials or network required for the Supabase pilot admission checks."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from scripts.benchmark_supabase import (
    CREDENTIAL,
    _PilotStore,
    _verify_archive,
    cloud_engine,
    compare_writes,
    diagnose,
    main,
    pooler_url,
    remember,
    saved_url,
)

HOST = "aws-1-ap-northeast-1.pooler.supabase.com"
URI = f"postgresql://postgres.{'a' * 20}:[YOUR-DATABASE-PASSWORD]@{HOST}:5432/postgres"


@pytest.mark.parametrize(
    "placeholder", ["[YOUR-DATABASE-PASSWORD]", "[YOUR-PASSWORD]", "[YOUR_PASSWORD]"]
)
def test_dashboard_template(placeholder: str) -> None:
    password = "example@:/?#%"
    url = pooler_url(URI.replace("[YOUR-DATABASE-PASSWORD]", placeholder), password)
    assert (url.host, url.port, url.password) == (HOST, 5432, password)
    assert "example" not in str(url)


@pytest.mark.parametrize(
    "value",
    [
        URI.replace("5432", "6543"),
        URI.replace(HOST, HOST + ".example.org"),
        URI.replace("[YOUR-DATABASE-PASSWORD]", "literal"),
        URI + "?sslmode=disable",
        URI + "?host=example.org",
    ],
)
def test_reject_other_targets_and_options(value: str) -> None:
    with pytest.raises(ValueError):
        pooler_url(value, "example")


def test_empty_password() -> None:
    with pytest.raises(ValueError):
        pooler_url(URI, "")


def test_pilot_requires_ca_and_verifies_hostname() -> None:
    url = pooler_url(URI, "example")
    with pytest.raises(ValueError):
        cloud_engine(url, Path("missing-test-certificate.crt"))
    with patch("scripts.benchmark_supabase.create_engine") as create:
        cloud_engine(url, Path(__file__))
        options = create.call_args.kwargs["connect_args"]
        assert options["sslmode"] == "verify-full"
        assert options["sslrootcert"] == str(Path(__file__).resolve())


def test_credentials_bind_password_to_validated_endpoint() -> None:
    cred = Mock(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2)
    url = pooler_url(URI, "example:@/#?密")
    with patch.dict("sys.modules", {"win32cred": cred, "pywintypes": Mock()}):
        remember(url)
        saved = cred.CredWrite.call_args.args[0]
        assert saved["TargetName"] == CREDENTIAL and saved["Persist"] == 2
        # win32cred accepts text on write but returns the raw UTF-16LE bytes.
        saved["CredentialBlob"] = saved["CredentialBlob"].encode("utf-16-le")
        cred.CredRead.return_value = saved
        assert saved_url() == url
        cred.CredRead.assert_called_once_with(CREDENTIAL, 1, 0)
        saved["CredentialBlob"] = saved["CredentialBlob"].replace(
            HOST.encode("utf-16-le"), b"e\x00"
        )
        with pytest.raises(ValueError):
            saved_url()


def test_saved_pilot_uses_no_prompt_and_does_not_retry() -> None:
    url = pooler_url(URI, "secret-example")
    with (
        patch("sys.platform", "win32"),
        patch("sys.argv", ["pilot", "--supabase", "--saved", "--ca", __file__]),
        patch("getpass.getpass") as prompt,
        patch("scripts.benchmark_supabase.saved_url", return_value=url),
        patch("scripts.benchmark_supabase.cloud_engine") as connect,
        patch("scripts.benchmark_supabase.run", side_effect=RuntimeError("secret-example")) as run,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert "secret-example" not in str(error.value)
    prompt.assert_not_called()
    connect.assert_called_once_with(url, Path(__file__))
    run.assert_called_once()


def test_failed_pilot_does_not_replace_credentials() -> None:
    with (
        patch("sys.platform", "win32"),
        patch("sys.argv", ["pilot", "--supabase", "--remember", "--ca", __file__]),
        patch("sys.stdin.isatty", return_value=True),
        patch("getpass.getpass", side_effect=[URI, "example"]),
        patch("scripts.benchmark_supabase.cloud_engine", side_effect=RuntimeError),
        patch("scripts.benchmark_supabase.remember") as save,
        pytest.raises(SystemExit),
    ):
        main()
    save.assert_not_called()


def test_compare_reads_skips_generation_and_setup() -> None:
    args = ["pilot", "--supabase", "--compare-reads", "--saved", "--ca", __file__]
    with (
        patch("sys.platform", "win32"),
        patch("sys.argv", args),
        patch("scripts.benchmark_supabase.saved_url", return_value=pooler_url(URI, "example")),
        patch("scripts.benchmark_supabase.cloud_engine") as connect,
        patch("scripts.benchmark_supabase.run") as write,
        patch("scripts.benchmark_supabase.compare_reads", return_value={}) as compare,
    ):
        main()
    compare.assert_called_once_with(connect.return_value)
    write.assert_not_called()


def test_probe_is_select_only_and_alternates_payloads() -> None:
    engine = MagicMock()
    conn = engine.connect.return_value.__enter__.return_value
    sizes: list[int] = []

    def select(sql: str, args: tuple[str, ...] = ()) -> Mock:
        if not args:
            assert sql == "SELECT 1"
            return Mock(scalar_one=lambda: 1)
        assert sql == "SELECT octet_length(%s::text)"
        sizes.append(len(args[0]))
        return Mock(scalar_one=lambda: len(args[0]))

    conn.exec_driver_sql.side_effect = select
    with patch("scripts.benchmark_supabase.event") as events:
        data = diagnose(engine)
    assert set(data) == {"cold", "reuse", "reconnect", "payload_p50_ms_by_bytes"}
    assert sizes[3:] == [1, 16000, 71000, 71000, 16000, 1] * 3
    assert events.remove.call_args == events.listen.call_args
    assert engine.dispose.call_count == 2


def test_probe_failure_does_not_fall_back_to_writes(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["pilot", "--supabase", "--diagnose", "--saved", "--ca", __file__]
    with (
        patch("sys.platform", "win32"),
        patch("sys.argv", args),
        patch("scripts.benchmark_supabase.saved_url", return_value=pooler_url(URI, "example")),
        patch("scripts.benchmark_supabase.cloud_engine") as connect,
        patch("scripts.benchmark_supabase.event") as events,
        patch("scripts.benchmark_supabase.run") as write,
        pytest.raises(SystemExit) as error,
    ):
        connect.return_value.connect.side_effect = RuntimeError("secret-example")
        main()
    out = capsys.readouterr()
    assert "cold" in out.out and "secret-example" not in out.out + out.err + str(error.value)
    assert events.remove.call_args == events.listen.call_args
    connect.return_value.dispose.assert_called_once()
    write.assert_not_called()


@pytest.mark.parametrize("trusted", [True, False])
def test_existing_archive_uses_one_check_and_never_bootstraps(trusted: bool) -> None:
    engine = MagicMock()
    scoped = engine.execution_options.return_value
    conn = scoped.connect.return_value.__enter__.return_value
    conn.exec_driver_sql.return_value.scalar_one_or_none.return_value = trusted
    if trusted:
        _PilotStore(engine)
    else:
        with pytest.raises(ValueError, match="missing RLS"):
            _PilotStore(engine)
    scoped.begin.assert_not_called()
    conn.exec_driver_sql.assert_called_once()
    conn.execution_options.assert_called_once_with(isolation_level="AUTOCOMMIT")


def test_comparison_cannot_create_an_archive() -> None:
    engine = MagicMock()
    scoped = engine.execution_options.return_value
    conn = scoped.connect.return_value.__enter__.return_value
    conn.exec_driver_sql.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(ValueError, match="existing"):
        _PilotStore(engine, existing_only=True)
    scoped.begin.assert_not_called()


@pytest.mark.parametrize("failure", [False, True])
def test_write_comparison_alternates_and_never_retries(failure: bool) -> None:
    engine = MagicMock()
    store = MagicMock(write_timings=[])
    order: list[bool] = []

    def save(run: int, fake_scenario: str) -> None:
        assert run == len(order) and fake_scenario == "success"
        order.append(store.explicit_commit)
        if failure and run == 2:
            raise ConnectionError("unknown outcome")
        store.write_timings.append((0, 0))

    store.save_completed.side_effect = save
    with (
        patch("scripts.benchmark_supabase.samples", return_value=list(range(42))),
        patch("scripts.benchmark_supabase._PilotStore", return_value=store),
        patch("scripts.benchmark_supabase._verify_archive", return_value=6) as verify,
    ):
        if failure:
            with pytest.raises(ConnectionError):
                compare_writes(engine)
            assert order == [True, False, False]
            verify.assert_not_called()
        else:
            report = compare_writes(engine)
            assert report["verified"] == 42 and report["timed_pairs"] == 20
            assert order == [True, False] + [False, True, True, False] * 10
            verify.assert_called_once_with(store, list(range(42)))
    engine.dispose.assert_called()


@pytest.mark.parametrize("defect", ["missing", "payload", "sha256", "episode_id", "kind"])
def test_archive_comparison_rejects_missing_or_changed_results(defect: str) -> None:
    store = MagicMock()
    conn = store.engine.connect.return_value.__enter__.return_value
    run = Mock()
    run.episode.episode_id = "id"
    row = SimpleNamespace(
        episode_id="id", payload="body", sha256="digest", kind="finished", fake_scenario="success"
    )
    setattr(row, defect, "other")
    conn.execute.return_value = [] if defect == "missing" else [row]
    with (
        patch("scripts.benchmark_supabase._serialized", return_value=("body", "digest")),
        pytest.raises(ValueError, match="archive|Archive"),
    ):
        _verify_archive(store, [run])


def test_write_probe_is_explicit_and_never_chains_another_run() -> None:
    args = ["pilot", "--supabase", "--compare-writes", "--saved", "--ca", __file__]
    with (
        patch("sys.platform", "win32"),
        patch("sys.argv", args),
        patch("scripts.benchmark_supabase.saved_url", return_value=pooler_url(URI, "example")),
        patch("scripts.benchmark_supabase.cloud_engine") as connect,
        patch("scripts.benchmark_supabase.run") as default,
        patch("scripts.benchmark_supabase.compare_writes", return_value={}) as compare,
    ):
        main()
    compare.assert_called_once_with(connect.return_value)
    default.assert_not_called()
