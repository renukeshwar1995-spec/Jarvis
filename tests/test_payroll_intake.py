"""Payroll ticket intake: privacy (SSN / bank blocked, WINs never sent to the AI), classification with fallback,
field validation, the draft, similar-incident search, the feature guard on every route, and chat integration."""
import asyncio
import os

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from services import agent, servicenow  # noqa: E402
from services import payroll_intake as pi  # noqa: E402
from services.identity import AssociateProfile  # noqa: E402

WIN = "212345678"
TEXT = f"Associate {WIN} asked for the replacement as direct deposit but a live check printed in off-cycle on 11/14."


# ── privacy ───────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("bad", ["SSN 123-45-6789", "his ssn is 123456789", "social security number: 123 45 6789",
                                 "bank account 0012345678901", "routing 021000021", "acct # 556677889900"])
def test_ssn_and_bank_numbers_are_blocked(bad):
    with pytest.raises(pi.IntakeError) as e:
        pi.check_sensitive(f"Paid wrong. {bad}")
    assert e.value.code == "sensitive" and "remove" in e.value.message


@pytest.mark.parametrize("ok", [TEXT, "Check 10023456 for $1,234.56 on 2026-11-14", "INC55525869 same as before",
                                "account was charged 1500 twice"])
def test_normal_payroll_text_is_allowed(ok):
    pi.check_sensitive(ok)


def test_redact_replaces_long_numbers_and_restores_them():
    red, mapping = pi.redact(f"{TEXT} Check 10023456. See INC55525869 dated 2026-11-14. {WIN} again.")
    assert WIN not in red and "10023456" not in red
    assert "[WIN-1]" in red and "[NUM-2]" in red and red.count("[WIN-1]") == 2
    assert "INC55525869" in red and "2026-11-14" in red and "11/14" in red
    assert pi.restore("WIN [WIN-1], check [NUM-2]", mapping) == f"WIN {WIN}, check 10023456"


# ── classification ────────────────────────────────────────────────────────────────────────────────────────────
def test_keyword_fallback():
    assert pi.keyword_type("live check printed instead of direct deposit")[0] == "payment"
    assert pi.keyword_type("child support garnishment taken twice")[0] == "garnishment"
    assert pi.keyword_type("hello there")[0] == "other"


def test_classify_never_sends_the_win_and_cleans_the_ai_reply():
    seen = {}

    async def fake_json(request, prompt, system, max_tokens):
        seen["prompt"] = prompt
        return {"type": "payment", "confidence": 0.9, "summary": "ACH requested, live check printed [WIN-1]",
                "fields": {"win": "[WIN-1]", "payment_type": "Live check", "requested": "Direct deposit",
                           "made_up_field": "x", "time_system": "GTA"},
                "search_terms": ["live check", "replacement", "[WIN-1]", "off-cycle"]}
    out = asyncio.run(pi.classify(None, TEXT, fake_json))
    assert WIN not in seen["prompt"] and "[WIN-1]" in seen["prompt"]
    assert out["type"] == "payment" and out["ai"] is True
    assert out["fields"] == {"win": WIN, "payment_type": "Live check", "requested": "Direct deposit"}
    assert out["summary"] == "ACH requested, live check printed"
    assert out["search_terms"] == ["live check", "replacement", "off-cycle"]
    assert set(out["missing"]) == {"pay_date", "happened"}


def test_ai_values_that_dont_fit_a_field_are_dropped_and_number_words_converted():
    async def fake_json(request, prompt, system, max_tokens):
        return {"type": "pay_missing", "fields": {"associates": "Twelve store associates", "ppe": "11/27",
                                                  "win": "[NUM-9]", "what_wrong": "Holiday or premium pay"}}
    out = asyncio.run(pi.classify(None, "Twelve associates missed holiday premium for PPE 11/27", fake_json))
    assert out["fields"] == {"associates": "12", "what_wrong": "Holiday or premium pay"}   # no year: no date
    assert pi.as_number("3 associates") == "3" and pi.as_number("several") is None


def test_alert_tickets_never_count_as_similar():
    rows = [pi._compact(_raw(n, s)) for n, s in (
        ("INC1", "USPAYMODHYPE: PPE 10/16 | SAP Error Logs | PYI344 | WINs Unique:1 | Garnishment update error"),
        ("INC2", "PPE 11/27 | SAP Error Logs | PYE240 | WINs Unique:1 | Garnishment Document ends"),
        ("INC3", "Garnishment deducted twice for child support order"))]
    assert [r["number"] for r in pi.rank_similar(rows, "child support garnishment deducted twice")] == ["INC3"]


def test_classify_without_the_ai_falls_back_to_keywords():
    async def broken(*a, **k):
        raise RuntimeError("proxy down")
    out = asyncio.run(pi.classify(None, TEXT, broken))
    assert out["type"] == "payment" and out["ai"] is False and out["fields"] == {}
    assert WIN not in out["summary"] and out["summary"]


def test_classify_rejects_bad_input():
    async def never(*a, **k):
        raise AssertionError("must not call the AI")
    with pytest.raises(pi.IntakeError):
        asyncio.run(pi.classify(None, "short", never))
    with pytest.raises(pi.IntakeError):
        asyncio.run(pi.classify(None, "Wrong pay, SSN 123-45-6789 please fix", never))


# ── fields + draft ────────────────────────────────────────────────────────────────────────────────────────────
GOOD = {"win": WIN, "pay_date": "2026-11-14", "payment_type": "Live check", "requested": "Direct deposit replacement",
        "happened": "Live check printed in off-cycle", "associates": "1", "pay_at_risk": "Yes",
        "related": "inc55525869, HRC0012345", "amount": "$1,234.56"}


def test_field_validation_messages():
    cleaned, errors = pi.clean_fields("payment", {**GOOD, "win": "12345678", "pay_date": "14/11/2026",
                                                  "payment_type": "Cash", "related": "see email", "amount": "lots"})
    assert set(errors) == {"win", "pay_date", "payment_type", "related", "amount"}
    assert "9 digits" in errors["win"]
    cleaned, errors = pi.clean_fields("payment", GOOD)
    assert not errors and cleaned["related"] == "INC55525869, HRC0012345"


def test_draft_builds_a_complete_ticket():
    d = pi.draft("payment", TEXT, GOOD, "ACH requested, live check printed", ["INC55525869", "not-a-ticket"])
    assert d["short_description"] == "[Payment] ACH requested, live check printed"
    assert d["assignment_group"] == pi.DEFAULT_TEAM and d["urgency"] == 2 and d["impact"] == 3
    desc = d["description"]
    for piece in ("Issue type: Payment replacement, void or reissue", TEXT, f"- Associate WIN: {WIN}",
                  "- Pay date: 2026-11-14", "not the same issue): INC55525869", "Raised with Jarvis payroll intake."):
        assert piece in desc
    assert "not-a-ticket" not in desc
    assert d["servicenow_url"].startswith(pi.NEW_INCIDENT_URL) and " " not in d["servicenow_url"]
    assert d["filled"] == 9 and d["required"] == 5


def test_draft_title_has_pay_period_and_count_and_never_a_win():
    fields = {"win": WIN, "ppe": "2026-11-13", "what_wrong": "Holiday or premium pay", "expected": "8 hours",
              "associates": "12"}
    d = pi.draft("pay_missing", "Holiday premium not paid for store 1234 associates", fields, f"Holiday pay {WIN} missing")
    assert d["short_description"] == "[Pay] Holiday pay missing | PPE 11/13 | 12 associates"
    assert d["impact"] == 2 and d["urgency"] == 3


def test_draft_reports_missing_and_bad_fields():
    with pytest.raises(pi.IntakeError) as e:
        pi.draft("payment", TEXT, {"win": "123"}, "x")
    assert e.value.code == "fields"
    assert e.value.extra["errors"] == {"win": "A WIN is 9 digits."}
    assert set(e.value.extra["missing"]) >= {"pay_date", "payment_type", "requested", "happened"}
    with pytest.raises(pi.IntakeError):
        pi.draft("nope", TEXT, GOOD)
    with pytest.raises(pi.IntakeError):
        pi.draft("payment", TEXT, {**GOOD, "happened": "deposited to account 0012345678901"})


# ── similar incidents ─────────────────────────────────────────────────────────────────────────────────────────
def _raw(number, short, desc="", notes=""):
    return {"number": number, "short_description": short, "description": desc, "close_notes": notes,
            "state": 7, "sys_user_group": {"name": pi.DEFAULT_TEAM}, "opened_at": "2026-10-01 10:00:00"}


def test_similar_searches_with_the_users_token_and_ranks(monkeypatch):
    calls = []
    pages = {
        "live check": [_raw("INC1", "Associate selected ACH replacement but live check printed in offcycle",
                            notes="Off-cycle workbench payment method corrected and check voided."),
                       _raw("INC2", "PPE 11/27 | SAP Error Logs | PYE240 | WINs Unique:1 | live check")],
        "replacement": [_raw("INC1", "Associate selected ACH replacement but live check printed in offcycle"),
                        _raw("INC3", "Replacement check request for termination payout")],
        "void": [],
    }

    def fake_lookup(token, args):
        calls.append((token, args))
        return {"data": pages[args["description_contains"]]}
    monkeypatch.setattr(servicenow, "lookup_page", fake_lookup)
    out = pi.similar("user-token", "payment", TEXT)
    assert out["terms"] == ["replacement", "live check", "void"]
    assert all(c[0] == "user-token" and c[1]["assignment_group"] == pi.DEFAULT_TEAM and c[1]["opened_date_from"]
               for c in calls)
    assert out["searched"] == 3                                        # INC1 de-duplicated
    numbers = [i["number"] for i in out["incidents"]]
    assert numbers[0] == "INC1" and "INC2" not in numbers               # the alert ticket is dropped
    assert out["incidents"][0]["resolution"].startswith("Off-cycle workbench")
    assert "_text" not in out["incidents"][0]


def test_similar_fails_cleanly_when_servicenow_is_down(monkeypatch):
    monkeypatch.setattr(servicenow, "lookup_page", lambda token, args: (_ for _ in ()).throw(RuntimeError("down")))
    with pytest.raises(servicenow.SnowError):
        pi.similar("t", "garnishment", "Garnishment taken twice for one associate")


# ── routes ────────────────────────────────────────────────────────────────────────────────────────────────────
class FakeMemory:
    audits = []

    def __init__(self, *a, **k):
        pass

    def audit(self, intent, target, approved=True, detail=None):
        FakeMemory.audits.append((intent, target, detail))


@pytest.fixture
def client(monkeypatch):
    allowed = {"features": ["payroll_intake"]}
    monkeypatch.setattr(jarvis, "_my_features", lambda request: allowed["features"])
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "resolve_profile", lambda request: AssociateProfile(user_id="u1", email="u@contoso.com",
                                                                                    display_name="U"))
    monkeypatch.setattr(jarvis, "_snow_token", lambda request: "user-token")
    monkeypatch.setattr(servicenow, "writes_enabled", lambda: False)
    FakeMemory.audits = []
    return TestClient(jarvis.app), allowed


def test_every_intake_route_needs_the_feature(client):
    c, allowed = client
    allowed["features"] = ["payroll_board"]                           # has another feature, not this one
    for method, path, body in (("get", "/api/payroll/intake/types", None),
                               ("post", "/api/payroll/intake/classify", {"text": TEXT}),
                               ("post", "/api/payroll/intake/similar", {"type": "payment", "text": TEXT}),
                               ("post", "/api/payroll/intake/draft", {"type": "payment", "text": TEXT, "fields": GOOD}),
                               ("post", "/api/payroll/intake/linked", {"type": "payment", "number": "INC55525869"})):
        r = getattr(c, method)(path, **({"json": body} if body else {}))
        assert r.status_code == 403, path


def test_types_classify_and_draft_routes(client, monkeypatch):
    c, _ = client
    types = c.get("/api/payroll/intake/types").json()
    assert [t["id"] for t in types["types"]][0] == "payment" and types["writes_enabled"] is False

    async def fake_json(request, prompt, system, max_tokens):
        assert WIN not in prompt
        return {"type": "payment", "summary": "ACH requested, live check printed", "fields": {"win": "[WIN-1]"}}
    monkeypatch.setattr(jarvis.llm, "complete_json", fake_json)
    r = c.post("/api/payroll/intake/classify", json={"text": TEXT}).json()
    assert r["ok"] and r["type"] == "payment" and r["fields"]["win"] == WIN

    bad = c.post("/api/payroll/intake/classify", json={"text": "SSN 123-45-6789 not paid"})
    assert bad.status_code == 400 and bad.json()["code"] == "sensitive"

    d = c.post("/api/payroll/intake/draft", json={"type": "payment", "text": TEXT, "fields": GOOD,
                                                   "summary": "ACH requested, live check printed",
                                                   "checked": ["INC1234567"]}).json()
    assert d["ok"] and d["short_description"].startswith("[Payment]")
    intent, target, detail = FakeMemory.audits[-1]
    assert intent == "payroll_intake_drafted" and target == "payment"
    assert detail == {"type": "payment", "filled": 9, "required": 5, "similar_checked": 1}
    assert WIN not in repr(FakeMemory.audits)                         # counts only: no WINs, no problem text

    missing = c.post("/api/payroll/intake/draft", json={"type": "payment", "text": TEXT, "fields": {}})
    assert missing.status_code == 400 and "pay_date" in missing.json()["missing"]


def test_similar_and_linked_routes(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(servicenow, "lookup_page", lambda token, args: {"data": [
        _raw("INC9", "Garnishment taken twice for child support order")]})
    r = c.post("/api/payroll/intake/similar", json={"type": "garnishment", "text": "Child support garnishment taken twice"})
    assert r.json()["incidents"][0]["number"] == "INC9"
    assert c.post("/api/payroll/intake/similar", json={"type": "nope", "text": "x" * 20}).status_code == 400
    assert c.post("/api/payroll/intake/linked", json={"type": "payment", "number": "inc55525869"}).json() == {"ok": True}
    assert FakeMemory.audits[-1][:2] == ("payroll_intake_linked", "INC55525869")
    assert c.post("/api/payroll/intake/linked", json={"type": "payment", "number": "hello"}).status_code == 400


# ── chat ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_chat_offers_payroll_intake_only_with_the_feature():
    profile = AssociateProfile(user_id="u1", email="u@contoso.com", display_name="U")
    ctx = {"source": "live", "data": {}}
    assert '"payroll_intake"' in agent.system_prompt(profile, "home_office", ctx, features=["payroll_intake"])
    assert '"payroll_intake"' not in agent.system_prompt(profile, "home_office", ctx, features=["payroll_board"])
    assert '"payroll_intake"' not in agent.system_prompt(profile, "home_office", ctx)
