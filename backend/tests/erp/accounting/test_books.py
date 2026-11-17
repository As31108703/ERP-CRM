"""日記簿、總分類帳、明細分類帳與試算表（Task 12）。"""

import uuid
from datetime import date

from loguru import logger
from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting import api
from src.modules.erp.accounting.ledger import books
from tests.erp.accounting.helpers import AccUser
from tests.erp.accounting.ledger_helpers import BOOKS, REPORTS, assert_drills_sum, drill_sum, url


def _data(owner: AccUser) -> dict[str, str]:
    """10 月：股東投入 300,000 到銀行、好客商行賒帳 20,000；11 月：好客商行再賒帳 15,450 並匯入
    15,450、付租金 21,000。"""
    company = owner.books(opening="2026-10-01")
    bank = owner.bank_account()
    code = owner.bank_account_code(bank)
    customer = owner.create_customer("好客商行")
    other = owner.create_customer("大眾商店")
    owner.post_voucher("2026-10-01", [(code, 300000, 0), ("3111", 0, 300000)], "股東投入資本")
    owner.receivable(customer, 20000, date="2026-10-15")
    owner.receivable(other, 3000, date="2026-10-20")
    owner.receivable(customer, 15450, date="2026-11-02")
    owner.post_entry(
        "2026-11-10",
        [
            {"role": code, "debit": 15450},
            {"role": "ar", "credit": 15450, "party": customer},
        ],
        summary="好客商行匯款",
    )
    owner.post_voucher("2026-11-25", [("6112", 21000, 0), (code, 0, 21000)], "付 11 月店面租金")
    return {
        "company": company,
        "bank_account": owner.bank_sub_account(bank),
        "customer": customer,
        "other": other,
    }


def test_general_ledger_running_balance(acc_owner: AccUser):
    data = _data(acc_owner)
    with Session(acc_owner.engine) as db:
        gl = books.general_ledger(
            db,
            uuid.UUID(data["company"]),
            uuid.UUID(data["bank_account"]),
            date(2026, 11, 1),
            date(2026, 11, 30),
        )
    assert gl["opening"] == 300000
    assert [(r["debit"], r["credit"]) for r in gl["rows"]] == [(15450, 0), (0, 21000)]
    assert gl["rows"][-1]["balance"] == 294450
    assert gl["closing"] == 294450

    out = acc_owner.ok(
        acc_owner.get(
            url(
                f"{BOOKS}/general",
                account_id=data["bank_account"],
                **{"from": "2026-11-01", "to": "2026-11-30"},
            )
        )
    )
    assert out["title"].startswith("總分類帳")
    assert out["period_label"] == "2026-11-01 至 2026-11-30"
    keys = [c["key"] for c in out["columns"]]
    assert keys == ["date", "doc_no", "summary", "debit", "credit", "balance"]
    assert [c for c in out["columns"] if c.get("link")] == [
        {"key": "doc_no", "label": "傳票號碼", "numeric": False, "link": True}
    ]
    first, *moves, last = out["rows"]
    assert first == {"voucher_id": None, "cells": {"summary": "期初餘額", "balance": 300000}}
    assert [m["cells"]["balance"] for m in moves] == [315450, 294450]
    assert all(m["voucher_id"] for m in moves)
    assert moves[1]["cells"]["summary"] == "付 11 月店面租金"
    assert last["voucher_id"] is None and last["cells"]["balance"] == 294450

    # 選上層科目（銀行存款）時含全部銀行帳戶
    parent = acc_owner.account("1113")["id"]
    out = acc_owner.ok(
        acc_owner.get(
            url(f"{BOOKS}/general", account_id=parent, **{"from": "2026-11-01", "to": "2026-11-30"})
        )
    )
    assert out["rows"][-1]["cells"]["balance"] == 294450
    # 不是這家公司的科目 404、日期不正確 422
    missing = acc_owner.get(
        url(f"{BOOKS}/general", account_id=str(uuid.uuid4()), **{"from": "2026-11-01"})
    )
    assert missing.status_code == 404
    bad = acc_owner.get(url(f"{BOOKS}/general", account_id=parent, **{"from": "2026/11/01"}))
    assert bad.status_code == 422


def test_journal(acc_owner: AccUser):
    _data(acc_owner)
    out = acc_owner.ok(
        acc_owner.get(url(f"{BOOKS}/journal", **{"from": "2026-11-01", "to": "2026-11-30"}))
    )
    assert out["title"] == "日記簿"
    assert [c["key"] for c in out["columns"]] == [
        "date",
        "doc_no",
        "summary",
        "account",
        "debit",
        "credit",
    ]
    *lines, total = out["rows"]
    # 3 張傳票、各 2 列明細；每張傳票只有第一列有日期與傳票號碼
    assert len(lines) == 6
    assert sum(1 for line in lines if line["cells"].get("doc_no")) == 3
    assert total["voucher_id"] is None
    assert total["cells"]["debit"] == total["cells"]["credit"] == 15450 + 15450 + 21000
    assert any("好客商行" in line["cells"]["account"] for line in lines)


def test_subsidiary_ledger_by_party(acc_owner: AccUser):
    data = _data(acc_owner)
    ar = acc_owner.acc_account_id("ar")
    with Session(acc_owner.engine) as db:
        balance = api.party_balance(
            db, uuid.UUID(data["company"]), "customer", uuid.UUID(data["customer"])
        )
    one = acc_owner.ok(
        acc_owner.get(
            url(
                f"{BOOKS}/subsidiary",
                account_id=ar,
                party_kind="customer",
                party_id=data["customer"],
                **{"from": "2026-11-01", "to": "2026-11-30"},
            )
        )
    )
    first, *moves, last = one["rows"]
    assert first["cells"]["balance"] == 20000
    assert len(moves) == 2
    assert last["cells"]["balance"] == balance["receivable"] == 20000
    assert "好客商行" in first["cells"]["summary"]

    # 沒有指定往來對象：依往來對象分組，各有期初與期末列
    every = acc_owner.ok(
        acc_owner.get(
            url(f"{BOOKS}/subsidiary", account_id=ar, **{"from": "2026-11-01", "to": "2026-11-30"})
        )
    )
    summaries = [r["cells"].get("summary") for r in every["rows"] if r["voucher_id"] is None]
    assert summaries == [
        "大眾商店　期初餘額",
        "大眾商店　期末餘額",
        "好客商行　期初餘額",
        "好客商行　期末餘額",
    ]
    # 銀行帳戶的明細：沒有往來對象，只有一組
    bank = acc_owner.ok(
        acc_owner.get(
            url(
                f"{BOOKS}/subsidiary",
                account_id=data["bank_account"],
                **{"from": "2026-11-01", "to": "2026-11-30"},
            )
        )
    )
    assert bank["rows"][0]["cells"]["summary"] == "期初餘額"
    assert bank["rows"][-1]["cells"]["balance"] == 294450
    # 往來對象的種類不符 404；只給種類 422
    wrong = acc_owner.get(
        url(f"{BOOKS}/subsidiary", account_id=ar, party_kind="supplier", party_id=data["customer"])
    )
    assert wrong.status_code == 404
    half = acc_owner.get(url(f"{BOOKS}/subsidiary", account_id=ar, party_kind="customer"))
    assert half.status_code == 422


def test_trial_balance_balanced_and_drill(acc_owner: AccUser):
    data = _data(acc_owner)
    for basis, start in (("movement", "202611"), ("cumulative", "202610")):
        with Session(acc_owner.engine) as db:
            tb = books.trial_balance(db, uuid.UUID(data["company"]), start, "202611", basis=basis)
        assert tb["totals"]["debit"] == tb["totals"]["credit"]
        assert tb["balanced"] is True
        [bank] = [r for r in tb["rows"] if r["account"]["id"] == data["bank_account"]]
        assert bank["closing"] == 294450
        assert drill_sum(acc_owner, bank["drill"]["closing"]) == 294450

        out = acc_owner.ok(
            acc_owner.get(
                url(f"{REPORTS}/trial-balance", basis=basis, to="202611", **{"from": start})
            )
        )
        assert out["balanced"] is True
        # 累計餘額從第一個期間算起，期間說明是「截至」
        assert out["period_label"] == (
            "2026 年 11 月" if basis == "movement" else "截至 2026 年 11 月"
        )
        assert out["columns"][0]["key"] == "label"
        total = out["rows"][-1]
        assert total["kind"] == "total"
        assert total["cells"]["debit"] == total["cells"]["credit"] == tb["totals"]["debit"]
        rows = {r["key"]: r for r in out["rows"]}
        assert rows[data["bank_account"]]["cells"]["closing"] == 294450
        # 上層科目（銀行存款）是下層的加總
        assert rows[acc_owner.account("1113")["id"]]["kind"] == "subtotal"
        assert rows[acc_owner.account("1113")["id"]]["cells"]["closing"] == 294450
        # 每個可以追查的數字：追查的傳票加總等於它（期初從公司第一個期間 202610 起）
        assert assert_drills_sum(acc_owner, out) > 0
        if basis == "movement":
            opening = rows[data["bank_account"]]["drills"]["opening"]
            assert opening == [
                {
                    "account_ids": [data["bank_account"]],
                    "period_from": "202610",
                    "period_to": "202610",
                }
            ]
            assert rows[data["bank_account"]]["cells"]["opening"] == 300000
        else:
            assert "opening" not in [c["key"] for c in out["columns"]]

    # 計算方式的選項由後端提供，第一個是預設
    options = acc_owner.ok(acc_owner.get("/api/v1/erp/options"))["trial_balance_bases"]
    assert options == [
        {"value": "movement", "label": books.BASIS_LABELS["movement"]},
        {"value": "cumulative", "label": books.BASIS_LABELS["cumulative"]},
    ]
    bad = acc_owner.get(
        url(f"{REPORTS}/trial-balance", basis="x", to="202611", **{"from": "202611"})
    )
    assert bad.status_code == 422
    reversed_range = acc_owner.get(
        url(f"{REPORTS}/trial-balance", to="202610", **{"from": "202611"})
    )
    assert reversed_range.status_code == 422
    # 格式正確但不合理的年份 422（不是 500）
    absurd = acc_owner.get(url(f"{REPORTS}/trial-balance", to="000012", **{"from": "000012"}))
    assert absurd.status_code == 422


def test_trial_balance_unbalanced_logs(acc_owner: AccUser):
    data = _data(acc_owner)
    # 直接改餘額表製造不平衡（程式錯誤的情境），試算表標記 balanced = False 並寫錯誤紀錄
    with acc_owner.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE acc_balance SET debit_total = debit_total + 1"
                " WHERE company_id = :c AND account_id = :a AND period = '202611'"
            ),
            {"c": data["company"], "a": data["bank_account"]},
        )
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), format="{message}", level="ERROR")
    try:
        with Session(acc_owner.engine) as db:
            tb = books.trial_balance(
                db, uuid.UUID(data["company"]), "202611", "202611", basis="movement"
            )
    finally:
        logger.remove(sink)
    assert tb["balanced"] is False
    # 只記公司與期間，不記金額（final review M-2）
    expected = f"試算不平衡：公司 {data['company']} 期間 202611–202611（movement）"
    assert [m.strip() for m in messages if "試算不平衡" in m] == [expected]
    with acc_owner.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE acc_balance SET debit_total = debit_total - 1"
                " WHERE company_id = :c AND account_id = :a AND period = '202611'"
            ),
            {"c": data["company"], "a": data["bank_account"]},
        )
