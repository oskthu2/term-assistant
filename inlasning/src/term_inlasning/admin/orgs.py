"""Organisationer och medlemskap – lagrade som FHIR.

Varje användare arbetar för en organisation, och varje projekt (kodverk, urval, mappning,
översättning) ägs av en organisation. Det uttrycks med FHIR:s egna mekanismer:

* **Organization** – organisationen, med identifierare enligt HL7 Sveriges basprofil
  (HSA-id ``urn:oid:1.2.752.29.4.19`` eller organisationsnummer ``urn:oid:2.5.4.97``).
* **PractitionerRole** – att en användare arbetar för organisationen: ``practitioner`` är
  användaren (logisk referens med användarnamnet som identifierare), ``organization`` är
  organisationen och ``code`` är rollen i organisationen – *organisationsadministratör* eller
  *användare* – plus de arbetsroller (redaktör, granskare …) organisationen gett personen.
* **Provenance.agent.onBehalfOf** – i varje release anges för vilken organisation personerna
  har arbetat (se ``ops.provenance_bundle``), och resursernas ``publisher`` är organisationen.
* **Canonical URL:er** – namnrymder hör till en organisation (``settings.namespaces[].organization``),
  och en release spärras om resurserna ligger i en annan organisations namnrymd.

Registret ligger i ``<arbetsyta>/organisationer.json`` som en FHIR-Bundle (collection) och
kan exporteras som den är. Varje ändring loggas i ``organisationer.log.jsonl``.

Roller i organisationen:

==========================  =================================================================
organisationsadministratör  lägga till och ta bort medlemmar i den egna organisationen och ge
                            dem arbetsroller (inte systemrollen administratör)
användare                   arbeta med organisationens projekt enligt sina arbetsroller
==========================  =================================================================

Systemrollen ``administratör`` (verktygets administratör) skapar organisationer och utser
deras första organisationsadministratör.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

HSA_ID = "urn:oid:1.2.752.29.4.19"
ORG_NUMBER = "urn:oid:2.5.4.97"
V2_0203 = "http://terminology.hl7.org/CodeSystem/v2-0203"
ROLE_SYSTEM = "urn:term-assistant:roll"   # samma URN-konvention som urn:term-assistant:arbetsflode
ORG_ADMIN = "organisationsadministratör"
MEMBER = "användare"
ORG_ROLES = {ORG_ADMIN: "Organisationsadministratör", MEMBER: "Användare"}
WORK_ROLES = ("läsare", "redaktör", "granskare", "publicerare")   # roller en organisation kan ge sina medlemmar


class OrgError(ValueError):
    """Fel som visas för användaren."""


@dataclass
class Organization:
    id: str
    name: str
    hsa_id: str | None = None
    org_number: str | None = None
    active: bool = True

    def reference(self) -> dict:
        """Logisk referens (för Provenance.onBehalfOf) – fungerar utan att Organization finns på servern."""
        ref: dict = {"display": self.name}
        if self.hsa_id:
            ref["identifier"] = {"system": HSA_ID, "value": self.hsa_id}
        elif self.org_number:
            ref["identifier"] = {"system": ORG_NUMBER, "value": self.org_number}
        else:
            ref["reference"] = f"Organization/{self.id}"
        return ref

    def resource(self) -> dict:
        identifiers = []
        if self.hsa_id:
            identifiers.append({"use": "official", "type": {"coding": [{"system": V2_0203, "code": "PRN"}]},
                                "system": HSA_ID, "value": self.hsa_id})
        if self.org_number:
            identifiers.append({"use": "official", "type": {"coding": [{"system": V2_0203, "code": "XX"}]},
                                "system": ORG_NUMBER, "value": self.org_number})
        out = {"resourceType": "Organization", "id": self.id, "active": self.active, "name": self.name}
        if identifiers:
            out["identifier"] = identifiers
        return out

    @classmethod
    def from_resource(cls, r: dict) -> "Organization":
        ids = {i.get("system"): i.get("value") for i in r.get("identifier", [])}
        return cls(id=r["id"], name=r.get("name") or r["id"], hsa_id=ids.get(HSA_ID), org_number=ids.get(ORG_NUMBER),
                   active=r.get("active", True))


@dataclass
class Membership:
    username: str
    organization: str
    admin: bool = False
    roles: set[str] = field(default_factory=set)
    name: str | None = None
    source: str = "lokal"      # lokal (PractitionerRole i registret) eller idp (organization_mapping)

    def resource(self, org: Organization | None, user_system: str) -> dict:
        codes = [ORG_ADMIN if self.admin else MEMBER] + sorted(self.roles)
        return {
            "resourceType": "PractitionerRole", "id": role_id(self.username), "active": True,
            "practitioner": {"identifier": {"system": user_system, "value": self.username},
                             "display": self.name or self.username},
            "organization": {"reference": f"Organization/{self.organization}",
                             "display": org.name if org else self.organization},
            "code": [{"coding": [{"system": ROLE_SYSTEM, "code": c, "display": ORG_ROLES.get(c, c)}]} for c in codes],
        }

    @classmethod
    def from_resource(cls, r: dict) -> "Membership":
        codes = [c.get("code") for cc in r.get("code", []) for c in cc.get("coding", [])
                 if c.get("system") == ROLE_SYSTEM]
        username = r["practitioner"]["identifier"]["value"]
        display = r["practitioner"].get("display")
        return cls(username=username, organization=r["organization"]["reference"].split("/", 1)[1],
                   admin=ORG_ADMIN in codes, roles={c for c in codes if c in WORK_ROLES},
                   name=display if display != username else None)


def role_id(username: str) -> str:
    return "anvandare-" + hashlib.sha256(username.encode()).hexdigest()[:20]


def org_id(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower().translate(str.maketrans("åäöé", "aaoe"))).strip("-")
    return s[:40] or "organisation"


class OrgStore:
    """Organisationsregistret i arbetsytan (FHIR-Bundle), med logg över varje ändring."""

    def __init__(self, root: str | Path, user_system: str = "urn:term-assistant:anvandare"):
        self.root = Path(root)
        self.path = self.root / "organisationer.json"
        self.log_path = self.root / "organisationer.log.jsonl"
        self.user_system = user_system

    # -- läsa och skriva ------------------------------------------------------------------------

    def _read(self) -> tuple[dict[str, Organization], dict[str, Membership]]:
        try:
            bundle = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}, {}
        orgs, members = {}, {}
        for entry in bundle.get("entry", []):
            r = entry.get("resource") or {}
            if r.get("resourceType") == "Organization":
                o = Organization.from_resource(r)
                orgs[o.id] = o
            elif r.get("resourceType") == "PractitionerRole" and r.get("active", True):
                m = Membership.from_resource(r)
                members[m.username] = m
        return orgs, members

    def _write(self, orgs: dict[str, Organization], members: dict[str, Membership]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._bundle(orgs, members), ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def _bundle(self, orgs: dict[str, Organization], members: dict[str, Membership]) -> dict:
        entries = [{"fullUrl": f"Organization/{o.id}", "resource": o.resource()} for o in orgs.values()]
        entries += [{"fullUrl": f"PractitionerRole/{role_id(m.username)}",
                     "resource": m.resource(orgs.get(m.organization), self.user_system)}
                    for m in sorted(members.values(), key=lambda m: (m.organization, m.username))]
        return {"resourceType": "Bundle", "type": "collection", "entry": entries}

    def _log(self, by: str, action: str, **detail) -> None:
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"tid": time.strftime("%Y-%m-%dT%H:%M:%S"), "av": by, "händelse": action, **detail},
                                ensure_ascii=False) + "\n")

    # -- organisationer ---------------------------------------------------------------------------

    def ensure_default(self, org_id_: str, name: str) -> None:
        """Standardorganisationen (för projekt och namnrymder som fanns före organisationerna)."""
        orgs, members = self._read()
        if org_id_ not in orgs:
            orgs[org_id_] = Organization(id=org_id_, name=name)
            self._write(orgs, members)

    def organizations(self) -> list[Organization]:
        return sorted(self._read()[0].values(), key=lambda o: o.name.lower())

    def organization(self, oid: str | None) -> Organization | None:
        return self._read()[0].get(oid) if oid else None

    def save_organization(self, org: Organization, by: str) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9\-]{0,63}", org.id):
            raise OrgError("Organisationens id får bara innehålla små bokstäver, siffror och bindestreck.")
        if not org.name.strip():
            raise OrgError("Ange organisationens namn.")
        if org.hsa_id and not re.fullmatch(r"SE[0-9A-Za-z\-]{3,40}", org.hsa_id):
            raise OrgError("HSA-id ska börja med SE, t.ex. SE2321000016-1234.")
        if org.org_number and not re.fullmatch(r"\d{6}-?\d{4}", org.org_number):
            raise OrgError("Organisationsnummer ska ha tio siffror, t.ex. 232100-0016.")
        orgs, members = self._read()
        for other in orgs.values():
            if other.id != org.id and ((org.hsa_id and other.hsa_id == org.hsa_id)
                                       or (org.org_number and other.org_number == org.org_number)):
                raise OrgError(f"Identifieraren används redan av {other.name}.")
        before = orgs.get(org.id)
        orgs[org.id] = org
        self._write(orgs, members)
        self._log(by, "organisation ändrad" if before else "organisation skapad", organisation=org.id,
                  namn=org.name, hsa_id=org.hsa_id, organisationsnummer=org.org_number)

    # -- medlemskap -------------------------------------------------------------------------------

    def membership(self, username: str) -> Membership | None:
        return self._read()[1].get(username)

    def members(self, oid: str) -> list[Membership]:
        return sorted((m for m in self._read()[1].values() if m.organization == oid), key=lambda m: m.username)

    def set_membership(self, membership: Membership, by: str, allow_move: bool = False) -> None:
        orgs, members = self._read()
        if membership.organization not in orgs:
            raise OrgError(f"Organisationen {membership.organization} finns inte.")
        if not re.fullmatch(r"[^\s<>\"']{1,128}", membership.username):
            raise OrgError("Ogiltigt användarnamn.")
        unknown = membership.roles - set(WORK_ROLES)
        if unknown:
            raise OrgError(f"En organisation kan inte ge rollerna {', '.join(sorted(unknown))}.")
        current = members.get(membership.username)
        if current and current.organization != membership.organization and not allow_move:
            raise OrgError(f"{membership.username} arbetar redan för {orgs[current.organization].name}. "
                           "En administratör kan flytta personen.")
        if current and current.organization == membership.organization and current.admin and not membership.admin:
            self._keep_an_admin(members, current)
        if current and current.organization != membership.organization and current.admin:
            self._keep_an_admin(members, current)
        members[membership.username] = membership
        self._write(orgs, members)
        self._log(by, "medlemskap", användare=membership.username, organisation=membership.organization,
                  administratör=membership.admin, roller=sorted(membership.roles),
                  före=None if current is None else {"organisation": current.organization,
                                                    "administratör": current.admin,
                                                    "roller": sorted(current.roles)})

    def remove_membership(self, username: str, by: str) -> None:
        orgs, members = self._read()
        current = members.get(username)
        if current is None:
            return
        if current.admin:
            self._keep_an_admin(members, current)
        del members[username]
        self._write(orgs, members)
        self._log(by, "medlemskap borttaget", användare=username, organisation=current.organization)

    @staticmethod
    def _keep_an_admin(members: dict[str, Membership], leaving: Membership) -> None:
        others = [m for m in members.values() if m.organization == leaving.organization and m.admin
                  and m.username != leaving.username]
        if not others:
            raise OrgError("Organisationen måste ha minst en organisationsadministratör kvar.")

    # -- export och logg --------------------------------------------------------------------------

    def bundle(self, oid: str | None = None) -> dict:
        """Registret som FHIR-Bundle – hela, eller en organisation med dess medlemmar."""
        orgs, members = self._read()
        if oid is not None:
            orgs = {k: v for k, v in orgs.items() if k == oid}
            members = {k: v for k, v in members.items() if v.organization == oid}
        return self._bundle(orgs, members)

    def log(self, oid: str | None = None, limit: int = 50) -> list[dict]:
        try:
            lines = self.log_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries = [json.loads(line) for line in lines]
        if oid is not None:
            entries = [e for e in entries if e.get("organisation") == oid]
        return entries[-limit:][::-1]


def resolve(store: OrgStore, auth_settings, username: str, groups: list[str], demo: bool,
            default_org: str) -> Membership | None:
    """Organisationen en inloggad person arbetar för: ett lokalt medlemskap (PractitionerRole i registret)
    går före IdP-grupper (``auth.organization_mapping``). I demoläge hamnar den som saknar medlemskap i
    standardorganisationen som organisationsadministratör, så att demon fungerar direkt."""
    found = store.membership(username)
    if found is not None and store.organization(found.organization) is not None:
        return found
    for group in groups:
        grant = auth_settings.organization_mapping.get(group)
        if grant is not None and store.organization(grant.organization) is not None:
            return Membership(username=username, organization=grant.organization, admin=grant.admin, source="idp")
    if demo:
        return Membership(username=username, organization=default_org, admin=True, source="demo")
    if auth_settings.default_membership:
        return Membership(username=username, organization=default_org, source="standard")
    return None
