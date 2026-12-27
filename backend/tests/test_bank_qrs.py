"""Saved bank QRs: CRUD, selection, and which account ends up in debt reminder emails."""
import pytest

import app.database as database
import app.services.email_service as email_service
from app.core.config import settings
from tests.conftest import seed_deposit

LAN = {"bank_code": "VCB", "bank_name": "Vietcombank", "account_number": "0123456789", "account_name": "NGUYEN THI LAN"}


@pytest.fixture()
def outbox(monkeypatch):
    mails = []
    monkeypatch.setattr(email_service, "_send", lambda to, subject, html: mails.append((to, html)))
    return mails


def _add(client, admin, **overrides):
    return client.post("/api/bank-qrs", headers=admin["headers"], json={**LAN, **overrides})


def _select(client, admin, qr_id):
    return client.put("/api/bank-qrs/selected", headers=admin["headers"], json={"id": qr_id})


def _selected(rows):
    return [r["id"] for r in rows if r["selected"]]


class TestManage:
    def test_default_account_selected_initially(self, client, admin):
        rows = client.get("/api/bank-qrs", headers=admin["headers"]).json()
        assert [r["account_number"] for r in rows] == [settings.bank_account]
        assert _selected(rows) == [0]

    def test_saving_does_not_change_selection(self, client, admin):
        res = _add(client, admin)
        assert res.status_code == 201
        assert res.json()[1] == {**LAN, "id": 1, "selected": False}
        assert _selected(res.json()) == [0]

    def test_rejects_duplicate_and_bad_account(self, client, admin):
        _add(client, admin)
        assert _add(client, admin, bank_code="vcb").status_code == 400
        assert _add(client, admin, account_number="12 34/..").status_code == 422
        assert _add(client, admin, bank_code="V/CB").status_code == 422

    def test_selecting_replaces_previous(self, client, admin):
        _add(client, admin)
        assert _select(client, admin, 99).status_code == 404
        assert _selected(_select(client, admin, 1).json()) == [1]
        assert _selected(_select(client, admin, 0).json()) == [0]

    def test_edit_keeps_selection(self, client, admin):
        _add(client, admin)
        _select(client, admin, 1)
        new = {**LAN, "bank_code": "TCB", "bank_name": "Techcombank", "account_name": "NGUYEN LAN"}
        res = client.put("/api/bank-qrs/1", headers=admin["headers"], json=new)
        assert res.status_code == 200
        assert res.json()[1] == {**new, "id": 1, "selected": True}

    def test_edit_rejects_unknown_default_and_duplicate(self, client, admin):
        _add(client, admin)
        _add(client, admin, account_number="999999")
        put = lambda qr_id, body: client.put(f"/api/bank-qrs/{qr_id}", headers=admin["headers"], json=body).status_code
        assert put(99, LAN) == 404
        assert put(0, LAN) == 404
        assert put(2, LAN) == 400

    def test_deleting_selected_falls_back_to_default(self, client, admin):
        _add(client, admin)
        _select(client, admin, 1)
        res = client.delete("/api/bank-qrs/1", headers=admin["headers"])
        assert res.status_code == 200 and _selected(res.json()) == [0]
        assert client.delete("/api/bank-qrs/0", headers=admin["headers"]).status_code == 404

    def test_requires_admin(self, client, user):
        h = user["headers"]
        assert client.get("/api/bank-qrs", headers=h).status_code == 403
        assert client.post("/api/bank-qrs", headers=h, json=LAN).status_code == 403
        assert client.put("/api/bank-qrs/selected", headers=h, json={"id": 0}).status_code == 403
        assert client.put("/api/bank-qrs/1", headers=h, json=LAN).status_code == 403
        assert client.delete("/api/bank-qrs/1", headers=h).status_code == 403


class TestReminderEmail:
    def _send(self, client, admin):
        return client.post("/api/reminders/send", headers=admin["headers"], json={"channel": "email"})

    def test_default_only(self, client, db, admin, user, outbox):
        seed_deposit(db, 50, 2, 80, dtype="charge")
        assert self._send(client, admin).json()["sent"] == 1
        to, html = outbox[0]
        assert to == "binh@test.local"
        assert html.count("img.vietqr.io") == 1 and settings.bank_account in html

    def test_replaced_by_saved_qr(self, client, db, admin, user, outbox):
        seed_deposit(db, 50, 2, 80, dtype="charge")
        _add(client, admin)
        _select(client, admin, 1)
        self._send(client, admin)
        html = outbox[0][1]
        assert "/VCB-0123456789-" in html and "amount=80000" in html and "Vietcombank" in html
        assert settings.bank_account not in html

    def test_weekly_job_sends_only_selected_qr(self, client, db, admin, user, outbox, monkeypatch):
        import app.services.scheduler as scheduler
        monkeypatch.setattr(database, "init_db", lambda: None)
        monkeypatch.setattr(database, "get_db", lambda: db)
        monkeypatch.setattr(settings, "teams_webhook_url", "")
        db.document("_settings/debt_reminder").set({"enabled": True})
        seed_deposit(db, 50, 2, 80, dtype="charge")
        _add(client, admin, account_name="LAN <b>")
        _select(client, admin, 1)
        scheduler._job_debt_reminder()
        assert len(outbox) == 1
        html = outbox[0][1]
        assert html.count("img.vietqr.io") == 1 and "/VCB-0123456789-" in html
        assert "LAN &lt;b&gt;" in html and "LAN <b>" not in html
