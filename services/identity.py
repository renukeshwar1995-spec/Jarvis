"""Identity & context resolver for Jarvis.

Local single-user mode (default): the profile comes from LOCAL_USER_* settings in .env.
Optional: if requests carry a JWT (Authorization header / AccessToken cookie / AUTH_TOKEN) its claims are decoded,
and if OIDC_USERINFO_URL is set, the standard OpenID Connect userinfo endpoint of YOUR identity provider fills in
the directory fields. Richer org fields (title, department, manager) are layered on from Microsoft Graph when
Microsoft 365 is connected.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import List, Optional

import httpx

from common.auth import resolve_token
from common.tls import ca_verify

log = logging.getLogger("jarvis.identity")



def userinfo_url() -> str:
    """Your OIDC provider's userinfo endpoint (blank = local single-user mode)."""
    return (os.environ.get("OIDC_USERINFO_URL") or "").strip()


def _signed_in() -> dict | None:
    try:
        from common import ms_auth
        return ms_auth.account()
    except Exception as e:                    # never let a token-cache problem break the app
        log.info("couldn't read the Microsoft account: %s", e)
        return None


def local_user() -> dict:
    """The person using this copy of Jarvis: the Microsoft account they signed in with, else LOCAL_USER_* in .env."""
    acc = _signed_in()
    email = ((acc or {}).get("username") or os.environ.get("LOCAL_USER_EMAIL") or "me@example.com").strip().lower()
    groups = [g.strip() for g in (os.environ.get("LOCAL_USER_GROUPS") or "").split(",") if g.strip()]
    name = ((acc or {}).get("name") or os.environ.get("LOCAL_USER_NAME") or "").strip()
    return {"email": email, "name": name or email.split("@")[0],
            "title": os.environ.get("LOCAL_USER_TITLE") or "", "department": os.environ.get("LOCAL_USER_DEPARTMENT") or "",
            "location": os.environ.get("LOCAL_USER_LOCATION") or "", "country": os.environ.get("LOCAL_USER_COUNTRY") or "",
            "groups": groups}

_userinfo_cache: dict[str, tuple[float, dict]] = {}  # user_id -> (expires_at, info)
_TTL = 3600


def _clean(v):
    return None if v in (None, "", "NOT_FOUND") else v


def _userinfo(token: str, user_id: str) -> dict:
    """Fetch the user's directory profile from the OIDC userinfo endpoint (cached per user for 1h)."""
    if not userinfo_url():
        return {}
    hit = _userinfo_cache.get(user_id)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        r = httpx.get(userinfo_url(), headers={"Authorization": f"Bearer {token}"}, verify=ca_verify(), timeout=6)
        info = r.json() if r.status_code == 200 else {}
    except Exception as e:
        log.info("userinfo lookup failed: %s", e)
        info = {}
    if info:
        _userinfo_cache[user_id] = (time.time() + _TTL, info)
    return info


def _title_case(s: str) -> str:
    """'SOFTWARE ENGINEER III' -> 'Software Engineer III' (keeps roman numerals / acronyms)."""
    keep = {"I", "II", "III", "IV", "V", "VI", "VP", "SVP", "EVP", "IT", "HR", "DC", "QA", "AI", "ML", "US"}
    return " ".join(w.upper() if w.upper() in keep else w.capitalize() for w in s.split())


def _cn(dn: str | None) -> str | None:
    """'CN=Jane Doe - j0d01,CN=Users,...' -> 'Jane Doe'."""
    if not dn:
        return None
    m = re.match(r"CN=([^,]+)", dn)
    return m.group(1).split(" - ")[0].strip() if m else None


@dataclass
class AssociateProfile:
    user_id: str
    email: str
    display_name: str
    job_title: str = "Associate"
    department: str = ""
    work_location: str = "Global"
    manager_email: Optional[str] = None
    manager_name: Optional[str] = None
    ad_groups: List[str] = field(default_factory=list)
    given_name: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None   # ISO-2 (e.g. "IN", "US"): picks which official policy library applies

    @property
    def first_name(self) -> str:
        if self.given_name:
            return self.given_name
        name = (self.display_name or "").split(" - ")[0].strip()
        if "," in name:  # "Last, First" directory format
            name = name.split(",", 1)[1].strip()
        return name.split(" ")[0] if name else "there"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["first_name"] = self.first_name
        return d


def _decode_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def resolve_profile(request) -> AssociateProfile:
    """Build an AssociateProfile from the caller's token claims, or the local user from .env when there is none."""
    try:
        token = resolve_token(request)
        claims = _decode_claims(token)
    except RuntimeError:
        token, claims = "", {}
    if not claims:
        me = local_user()
        claims = {"email": me["email"], "name": me["name"], "jobTitle": me["title"] or "Associate",
                  "department": me["department"], "officeLocation": me["location"] or "Global", "groups": me["groups"]}
        if me["country"]:
            claims["country"] = me["country"]
    email = claims.get("upn") or claims.get("email") or claims.get("sub") or local_user()["email"]
    user_id = claims.get("userid") or claims.get("oid") or email.split("@")[0]
    info = _userinfo(token, user_id) if token else {}
    display = _clean(info.get("displayName")) or claims.get("name") or " ".join(
        x for x in (_clean(info.get("givenName")), _clean(info.get("sn"))) if x) or user_id
    city = ", ".join(x for x in (_clean(info.get("l")), _clean(info.get("st"))) if x)
    country = _clean(info.get("c")) or claims.get("country")
    return AssociateProfile(
        user_id=user_id,
        email=_clean(info.get("mail")) or email,
        display_name=display,
        given_name=_clean(info.get("givenName")),
        job_title=_title_case(_clean(info.get("title")) or claims.get("jobTitle") or "Associate"),
        department=_clean(info.get("department")) or claims.get("department", ""),
        work_location=city or claims.get("officeLocation", "Global"),
        manager_email=claims.get("managerEmail"),
        manager_name=_cn(_clean(info.get("manager"))),
        ad_groups=claims.get("groups", []) or [],
        city=_clean(info.get("l")),
        state=_clean(info.get("st")),
        country=country.upper() if isinstance(country, str) and len(country) == 2 else None,
    )


def enrich_from_graph(profile: AssociateProfile, me: dict | None, manager: dict | None) -> AssociateProfile:
    if me:
        profile.display_name = me.get("displayName") or profile.display_name
        profile.job_title = me.get("jobTitle") or profile.job_title
        profile.department = me.get("department") or profile.department
        profile.work_location = me.get("officeLocation") or profile.work_location
        profile.city = me.get("city") or profile.city
        profile.state = me.get("state") or profile.state
        c = me.get("country")
        if isinstance(c, str) and len(c.strip()) == 2:
            profile.country = c.strip().upper()
    if manager:
        profile.manager_email = manager.get("mail") or manager.get("userPrincipalName") or profile.manager_email
        profile.manager_name = manager.get("displayName")
    return profile
