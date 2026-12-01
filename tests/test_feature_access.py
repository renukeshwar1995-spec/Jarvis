"""Feature access: who sees the restricted payroll features (groups / emails / editors), editor-only admin, the
server-side route guard, and /api/me."""
import os

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi import Depends, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from services import feature_access as fa  # noqa: E402
from services import knowledge_base as kb  # noqa: E402
from services.identity import AssociateProfile  # noqa: E402

EDITOR = next(iter(kb.BOOTSTRAP_EDITORS))
PAYROLL_TECH = "someone.payroll@contoso.com"
OUTSIDER = "someone.else@contoso.com"
ALL = list(fa.FEATURES)


class FakeDB:
    def __init__(self):
        self.tables = {kb.T_KB: [], kb.T_EDITORS: [], fa.T_ACCESS: []}
        self.fail = False

    def ensure_table(self, *a, **k):
        return {}

    def query_rows(self, table, filters=None, limit=1000, **k):
        if self.fail:
            raise kb.PersistenceDBError(503, "down")
        return [dict(r) for r in self.tables[table]][:limit]

    def upsert_rows(self, table, rows, conflict):
        for r in rows:
            self.tables[table] = [x for x in self.tables[table] if any(x[c] != r[c] for c in conflict)] + [dict(r)]
        return len(rows)

    def delete_rows(self, table, filters):
        f = filters[0]
        before = len(self.tables[table])
        self.tables[table] = [x for x in self.tables[table] if x.get(f["column"]) != f["value"]]
        return before - len(self.tables[table])


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(kb, "_client", lambda request: fake)
    monkeypatch.setattr(kb, "_ready", True)
    monkeypatch.setattr(fa, "_ready", True)
    monkeypatch.setattr(fa, "_snap", {"rows": None, "at": float("-inf")})
    return fake


def _as(monkeypatch, email, groups=()):
    """Pretend the identity provider confirmed this caller (email + memberOf) for their token."""
    identity = {"email": email, "groups": list(groups)} if email else None
    monkeypatch.setattr(kb, "verified_identity", lambda request: identity)
    monkeypatch.setattr(kb, "verified_email", lambda request: email)


# ── who sees what ─────────────────────────────────────────────────────────────────────────────────────────
def test_default_group_sees_every_feature_before_any_edit(monkeypatch, db):
    _as(monkeypatch, PAYROLL_TECH, ["appIDCAllAssociates4", "EBSPayrollTechAll"])
    assert fa.allowed_features(None) == ALL
    _as(monkeypatch, OUTSIDER, ["appIDCAllAssociates4"])
    assert fa.allowed_features(None) == []


def test_unverified_caller_sees_nothing(monkeypatch, db):
    _as(monkeypatch, None)
    assert fa.allowed_features(None) == []


def test_editors_always_see_every_feature(monkeypatch, db):
    _as(monkeypatch, EDITOR, [])
    assert fa.allowed_features(None) == ALL


def test_group_match_ignores_case_and_distinguished_name_form(monkeypatch, db):
    _as(monkeypatch, PAYROLL_TECH, ["CN=ebspayrolltechall,OU=Groups,DC=corp,DC=contoso,DC=com"])
    assert fa.allowed_features(None) == ALL


def test_email_added_to_one_feature_sees_only_that_feature_and_removal_is_immediate(monkeypatch, db):
    _as(monkeypatch, EDITOR)
    fa.add_access(None, "payroll_intake", "Pilot.User@contoso.com")
    _as(monkeypatch, "pilot.user@contoso.com", ["appIDCAllAssociates4"])
    assert fa.allowed_features(None) == ["payroll_intake"]
    _as(monkeypatch, EDITOR)
    fa.remove_access(None, "payroll_intake", "email", "pilot.user@contoso.com")
    _as(monkeypatch, "pilot.user@contoso.com", ["appIDCAllAssociates4"])
    assert fa.allowed_features(None) == []


def test_removed_default_group_stays_removed_and_other_features_keep_it(monkeypatch, db):
    _as(monkeypatch, EDITOR)
    fa.remove_access(None, "payroll_run", "group", "EBSPayrollTechAll")
    fa._snap.update(rows=None, at=float("-inf"))                     # as if another pod reads it fresh
    _as(monkeypatch, PAYROLL_TECH, ["EBSPayrollTechAll"])
    assert fa.allowed_features(None) == ["payroll_intake", "payroll_board"]
    _as(monkeypatch, EDITOR)
    fa.add_access(None, "payroll_run", "USPayrollIDC")                 # adding again doesn't bring the default back
    view = {f["id"]: f for f in fa.admin_view(None)["features"]}
    assert [g["value"] for g in view["payroll_run"]["groups"]] == ["USPayrollIDC"]
    assert [g["value"] for g in view["payroll_board"]["groups"]] == ["EBSPayrollTechAll"]
    assert view["payroll_board"]["groups"][0]["default"] is True


def test_adding_a_group_keeps_the_default_and_pasted_dn_is_shortened(monkeypatch, db):
    _as(monkeypatch, EDITOR, ["USPayrollIDC"])
    row = fa.add_access(None, "payroll_board", "CN=USPayrollIDC,OU=Groups,DC=corp")
    assert row == {"feature_id": "payroll_board", "kind": "group", "value": "USPayrollIDC"}
    view = {f["id"]: f for f in fa.admin_view(None)["features"]}
    groups = view["payroll_board"]["groups"]
    assert [g["value"] for g in groups] == ["EBSPayrollTechAll", "USPayrollIDC"]
    assert [g["mine"] for g in groups] == [False, True]                 # "you're in this group" hint
    _as(monkeypatch, "idc.user@contoso.com", ["uspayrollidc"])
    assert fa.allowed_features(None) == ["payroll_board"]


def test_values_and_features_are_validated(monkeypatch, db):
    _as(monkeypatch, EDITOR)
    for bad in ("", "not an email@", "<script>", "x" * 130):
        with pytest.raises(ValueError):
            fa.add_access(None, "payroll_intake", bad)
    with pytest.raises(fa.UnknownFeature):
        fa.add_access(None, "payroll_everything", "EBSPayrollTechAll")
    with pytest.raises(ValueError):
        fa.remove_access(None, "payroll_intake", "seeded", "")


def test_only_editors_can_change_access(monkeypatch, db):
    _as(monkeypatch, PAYROLL_TECH, ["EBSPayrollTechAll"])           # can SEE the features, can't manage them
    with pytest.raises(kb.NotEditor):
        fa.admin_view(None)
    with pytest.raises(kb.NotEditor):
        fa.add_access(None, "payroll_intake", "me@contoso.com")
    with pytest.raises(kb.NotEditor):
        fa.remove_access(None, "payroll_intake", "group", "EBSPayrollTechAll")


def test_unreadable_rules_fail_closed_except_for_editors(monkeypatch, db):
    db.fail = True
    _as(monkeypatch, PAYROLL_TECH, ["EBSPayrollTechAll"])
    assert fa.allowed_features(None) == []
    db.fail = False
    assert fa.allowed_features(None) == []                              # retry waits RETRY_S, not every request
    fa._snap["at"] = float("-inf")
    assert fa.allowed_features(None) == ALL                             # read again once the retry is due
    fa._snap["at"] = float("-inf")
    db.fail = True
    assert fa.allowed_features(None) == ALL                             # earlier copy kept during an outage


# ── API ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_admin_api_is_editor_only_and_round_trips(monkeypatch, db):
    client = TestClient(jarvis.app)
    monkeypatch.setattr(jarvis, "Memory", lambda *a, **k: type("M", (), {"audit": lambda *a, **k: None})())
    _as(monkeypatch, OUTSIDER)
    assert client.get("/api/kb/features").status_code == 403
    assert client.post("/api/kb/features/payroll_intake/access", json={"value": "x@contoso.com"}).status_code == 403
    _as(monkeypatch, EDITOR)
    assert client.post("/api/kb/features/payroll_intake/access", json={"value": "x@contoso.com"}).json()["kind"] == "email"
    assert client.post("/api/kb/features/nope/access", json={"value": "x@contoso.com"}).status_code == 400
    ids = [f["id"] for f in client.get("/api/kb/features").json()["features"]]
    assert ids == ALL
    r = client.delete("/api/kb/features/payroll_intake/access", params={"kind": "email", "value": "x@contoso.com"})
    assert r.json() == {"removed": 1}


def test_route_guard_blocks_without_access(monkeypatch, db):
    probe = FastAPI()

    @probe.get("/probe", dependencies=[Depends(jarvis.require_feature("payroll_board"))])
    def _probe():
        return {"ok": True}

    client = TestClient(probe)
    _as(monkeypatch, OUTSIDER, ["appIDCAllAssociates4"])
    r = client.get("/probe")
    assert r.status_code == 403 and "isn't available" in r.json()["detail"]
    _as(monkeypatch, PAYROLL_TECH, ["EBSPayrollTechAll"])
    assert client.get("/probe").json() == {"ok": True}
    with pytest.raises(fa.UnknownFeature):
        jarvis.require_feature("typo_feature")


def test_api_me_and_api_features_list_allowed_features(monkeypatch, db):
    profile = AssociateProfile(user_id="u1", email=PAYROLL_TECH, display_name="P T")
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (profile, {"connected": False}))
    monkeypatch.setattr(kb, "warm", lambda request: None)
    client = TestClient(jarvis.app)
    _as(monkeypatch, PAYROLL_TECH, ["EBSPayrollTechAll"])
    assert client.get("/api/me").json()["features"] == ALL
    assert client.get("/api/features").json() == {"features": ALL}
    _as(monkeypatch, OUTSIDER)
    assert client.get("/api/me").json()["features"] == []


def test_api_me_never_fails_because_of_feature_access(monkeypatch, db):
    profile = AssociateProfile(user_id="u1", email=OUTSIDER, display_name="O")
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (profile, {"connected": False}))
    monkeypatch.setattr(kb, "warm", lambda request: None)
    monkeypatch.setattr(fa, "allowed_features", lambda request: 1 / 0)
    r = TestClient(jarvis.app).get("/api/me")
    assert r.status_code == 200 and r.json()["features"] == []


# ── OIDC identity (groups come from userinfo memberOf) ─────────────────────────────────────────────────
def test_local_mode_identity_is_the_local_user(monkeypatch):
    monkeypatch.setenv("OIDC_USERINFO_URL", "")
    monkeypatch.setenv("LOCAL_USER_EMAIL", "Me@Example.com")
    monkeypatch.setenv("LOCAL_USER_GROUPS", "EBSPayrollTechAll, Other")
    assert kb.verified_identity(None) == {"email": "me@example.com", "groups": ["EBSPayrollTechAll", "Other"]}


def test_verified_identity_reads_memberof_and_caches(monkeypatch):
    monkeypatch.setenv("OIDC_USERINFO_URL", "https://idp.contoso.test/userinfo")
    calls = []

    class Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"mail": "Someone.Payroll@contoso.com", "memberOf": ["EBSPayrollTechAll", "USPayrollIDC"]}

    monkeypatch.setattr(kb, "resolve_token", lambda request: "tok-123")
    monkeypatch.setattr(kb.httpx, "get", lambda *a, **k: calls.append(1) or Resp())
    monkeypatch.setattr(kb, "_verified", {})
    ident = kb.verified_identity(None)
    assert ident == {"email": "someone.payroll@contoso.com", "groups": ["EBSPayrollTechAll", "USPayrollIDC"]}
    assert kb.verified_email(None) == "someone.payroll@contoso.com"
    assert len(calls) == 1                                              # one userinfo call serves both


def test_verified_identity_without_a_token_or_email_is_none(monkeypatch):
    monkeypatch.setenv("OIDC_USERINFO_URL", "https://idp.contoso.test/userinfo")
    monkeypatch.setattr(kb, "_verified", {})
    monkeypatch.setattr(kb, "resolve_token", lambda request: (_ for _ in ()).throw(RuntimeError("no token")))
    assert kb.verified_identity(None) is None

    class Resp:
        status_code = 401

        @staticmethod
        def json():
            return {}
    monkeypatch.setattr(kb, "resolve_token", lambda request: "forged")
    monkeypatch.setattr(kb.httpx, "get", lambda *a, **k: Resp())
    assert kb.verified_identity(None) is None
