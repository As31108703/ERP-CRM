"""自架版的命令列工具：create-owner、reset-password、invite-link。"""

import io
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from src import cli
from src.config.settings import Settings

ORIGIN = {"Origin": "http://testserver"}
AUTH = "/api/v1/auth"
PASSWORD = "correct horse battery"
_TOKEN_RE = re.compile(r"token=([0-9a-f]{64})")


def run(
    argv: list[str],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    stdin: str = "",
) -> tuple[int, str, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    code = cli.main(argv, settings=settings)
    out = capsys.readouterr()
    return code, out.out, out.err


def _login(client: TestClient, email: str, password: str):
    return client.post(f"{AUTH}/login", json={"email": email, "password": password}, headers=ORIGIN)


@pytest.mark.xfail(strict=True, reason="建立公司的服務在 Task 4 提供")
def test_cli_create_owner_and_reset_password(
    make_prod_client, prod_settings: Settings, monkeypatch, capsys, outbox
):
    client = make_prod_client()
    argv = ["create-owner", "--email", "boss@example.com", "--name", "老闆", "--company", "甲公司"]
    code, out, err = run(argv, prod_settings, monkeypatch, capsys, stdin=PASSWORD + "\n")
    assert code == 0, err
    assert PASSWORD not in out + err
    res = _login(client, "boss@example.com", PASSWORD)
    assert res.status_code == 200, res.text
    assert [c["name"] for c in res.json()["companies"]] == ["甲公司"]

    code, out, err = run(["reset-password", "boss@example.com"], prod_settings, monkeypatch, capsys)
    assert code == 0, err
    token = _TOKEN_RE.search(out).group(1)
    res = client.post(
        f"{AUTH}/password/reset",
        json={"token": token, "password": "a new long password"},
        headers=ORIGIN,
    )
    assert res.status_code == 200, res.text

    argv2 = ["create-owner", "--email", "two@example.com", "--name", "二", "--company", "乙公司"]
    code, out, err = run(argv2, prod_settings, monkeypatch, capsys, stdin=PASSWORD + "\n")
    assert code != 0
    assert "single_company" in err


def test_cli_owner_account_and_reset_link(
    make_prod_client, prod_settings: Settings, prod_engine: Engine, monkeypatch, capsys, outbox
):
    """帳號部分：老闆帳號免驗證信即可登入；reset-password 印出的一次性連結可以使用。"""
    client = make_prod_client()
    with cli.session_for(prod_settings) as db:
        cli.create_owner_account(db, prod_settings, "Boss@Example.com ", "老闆", PASSWORD)
        db.commit()
    assert _login(client, "boss@example.com", PASSWORD).status_code == 200

    code, out, err = run(["reset-password", "BOSS@example.com"], prod_settings, monkeypatch, capsys)
    assert code == 0, err
    assert "/reset-password#token=" in out
    token = _TOKEN_RE.search(out).group(1)
    with prod_engine.connect() as conn:
        assert token not in conn.execute(text("SELECT token_hash FROM auth_token")).scalars().all()
    res = client.post(
        f"{AUTH}/password/reset",
        json={"token": token, "password": "a new long password"},
        headers=ORIGIN,
    )
    assert res.status_code == 200, res.text
    assert _login(client, "boss@example.com", "a new long password").status_code == 200
    # 連結只能用一次
    res = client.post(
        f"{AUTH}/password/reset", json={"token": token, "password": PASSWORD}, headers=ORIGIN
    )
    assert res.status_code == 410


def test_cli_reset_password_unknown_email(prod_settings, prod_engine, monkeypatch, capsys):
    code, out, err = run(
        ["reset-password", "nobody@example.com"], prod_settings, monkeypatch, capsys
    )
    assert code != 0
    assert "token=" not in out


def test_cli_rejects_weak_password_and_duplicate(prod_settings, prod_engine, monkeypatch, capsys):
    from src.core.problem import Problem

    with cli.session_for(prod_settings) as db:
        with pytest.raises(Problem) as exc:
            cli.create_owner_account(db, prod_settings, "a@example.com", "甲", "short")
        assert exc.value.code == "password_weak"
        cli.create_owner_account(db, prod_settings, "a@example.com", "甲", PASSWORD)
        db.commit()
        with pytest.raises(Problem) as exc:
            cli.create_owner_account(db, prod_settings, "A@example.com", "甲", PASSWORD)
        assert exc.value.code == "account_exists"


def test_cli_refuses_simulation_mode(test_settings: Settings, monkeypatch, capsys):
    code, _out, err = run(["reset-password", "a@example.com"], test_settings, monkeypatch, capsys)
    assert code != 0
    assert "正式模式" in err


def test_cli_create_owner_refused_on_cloud(prod_settings, prod_engine, monkeypatch, capsys):
    from src.config.settings import MailConfig

    cloud = prod_settings.model_copy(
        update={
            "app": prod_settings.app.model_copy(update={"deployment": "cloud"}),
            "mail": MailConfig(backend="smtp", host="h", sender="s@example.com"),
        }
    )
    argv = ["create-owner", "--email", "a@example.com", "--name", "甲", "--company", "甲"]
    code, _out, err = run(argv, cloud, monkeypatch, capsys, stdin=PASSWORD + "\n")
    assert code != 0
    assert "自架版" in err
