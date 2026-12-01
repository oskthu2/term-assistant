"""Inställningar för en arbetsyta (``<arbetsyta>/settings.json``).

* **Namnrymder** – väljs vid inläsning. De bestämmer bas-URL och URL-mönster
  för canonical URL:er, OID-rot (och om OID krävs), förvald utgivare och
  paketnamn. Releaser spärras om resurserna inte följer namnrymden.
* **Informationsklasser** – följer med projektet och märks på varje resurs
  (``meta.security``, v3-Confidentiality) och i paketets package.json.
* **Mål** – vart paket och resurser får publiceras. Varje mål har en högsta
  tillåten informationsklass; ett paket i en högre klass spärras.
* **Redaktionella regler** – om manuella ändringar ska granskas och om
  releaser kräver fyra ögon (godkännare ≠ den som skapade kandidaten).
* **Organisationer** – varje användare arbetar för en organisation och varje projekt ägs av
  en organisation (se ``orgs.py``). Namnrymder hör till en organisation; bara den
  organisationens projekt får publicera under namnrymden. ``default_organization`` är den
  organisation som befintliga projekt och namnrymder utan ägare hör till.
* **Claude** – ambitionsnivå och vilka inloggningsuppgifter till Anthropic som godtas (``ai``); varje
  organisation har sina egna (``ai_access.py``).
* **Inloggning och roller** – demo (användarval i sidhuvudet), proxy (en
  betrodd inloggningsproxy sätter användarhuvuden) eller OIDC (verktyget
  loggar in mot organisationens IdP). IdP-grupper/approller kopplas till
  verktygets roller i ``auth.role_mapping``; se ``auth.py``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

CONFIDENTIALITY = "http://terminology.hl7.org/CodeSystem/v3-Confidentiality"
# Kodsystemets egna displaytexter – validatorn underkänner andra (t.ex. svenska) etiketter.
CONFIDENTIALITY_DISPLAY = {"U": "unrestricted", "L": "low", "M": "moderate", "N": "normal", "R": "restricted",
                           "V": "very restricted"}


class Namespace(BaseModel):
    key: str
    label: str
    base_url: str
    url_pattern: str | None = Field(None, description="Reguljärt uttryck; standard: <bas>/(CodeSystem|ValueSet|"
                                                      "ConceptMap)/<namn>")
    oid_root: str | None = None
    require_oid: bool = False
    publisher: str | None = None
    package_prefix: str | None = Field(None, description="t.ex. 'se.example.kodverk'")
    organization: str | None = Field(None, description="Organisationen som äger namnrymden (id); tomt = "
                                                       "standardorganisationen")

    def pattern(self) -> re.Pattern:
        if self.url_pattern:
            return re.compile(self.url_pattern)
        return re.compile(rf"^{re.escape(self.base_url.rstrip('/'))}/(CodeSystem|ValueSet|ConceptMap)/"
                          r"[A-Za-z0-9._\-]+$")

    def package_name(self, project_id: str) -> str:
        prefix = self.package_prefix
        if not prefix:
            host = re.sub(r"^https?://", "", self.base_url).split("/")[0].split(":")[0]
            prefix = ".".join(reversed(host.split(".")))
        name = f"{prefix}.{project_id}".lower()
        return re.sub(r"[^a-z0-9.\-]", "-", name)


class Classification(BaseModel):
    key: str
    label: str
    confidentiality: str = Field(description="Kod i v3-Confidentiality: U, L, M, N, R, V")
    rank: int
    description: str = ""


class Target(BaseModel):
    key: str
    label: str
    kind: Literal["fhir-api", "package-dir"]
    base_url: str | None = Field(None, description="För fhir-api; tomt = TX_BASE_URL")
    directory: str | None = Field(None, description="För package-dir: katalog som inläsningen läser paket från")
    max_classification: str = "öppen"


class Editorial(BaseModel):
    review_manual_edits: bool = False
    four_eyes_release: bool = True
    block_rc_with_open_proposals: bool = True


class OidcSettings(BaseModel):
    """Inloggning mot en OpenID Connect-IdP (Entra ID, Keycloak, Ineras IdP …). Klienthemligheten läses ur
    miljövariabeln TERM_OIDC_CLIENT_SECRET och sessionsnyckeln ur TERM_SESSION_SECRET – aldrig ur filen."""

    issuer: str = Field(description="IdP:ns issuer, t.ex. https://login.microsoftonline.com/<tenant>/v2.0")
    client_id: str
    scopes: list[str] = ["openid", "profile", "email"]
    roles_claim: str = Field("groups", description="Claim med grupper/roller; punktnotation för nästlade, "
                                                   "t.ex. 'roles' (Entra approller) eller 'realm_access.roles'")
    username_claim: str = Field("preferred_username", description="Claim som blir användarnamn (och journalens "
                                                                  "författare)")
    public_url: str | None = Field(None, description="Verktygets publika adress, t.ex. https://kodverk.example.se; "
                                                     "callback blir <public_url>/auth/callback")


class OrganizationGrant(BaseModel):
    """En IdP-grupp som ger medlemskap i en organisation."""

    organization: str
    admin: bool = Field(False, description="Gruppen ger rollen organisationsadministratör")


class AuthSettings(BaseModel):
    mode: Literal["demo", "proxy", "oidc"] = "demo"
    oidc: OidcSettings | None = None
    role_mapping: dict[str, list[str]] = Field(
        default_factory=dict, description="IdP-grupp/approll -> roller i verktyget, t.ex. "
                                          "{\"kodverk-granskare\": [\"läsare\", \"granskare\"]}")
    default_roles: list[str] = Field(default_factory=list, description="Roller som alla inloggade får, t.ex. "
                                                                       "[\"läsare\"]")
    organization_mapping: dict[str, OrganizationGrant] = Field(
        default_factory=dict, description="IdP-grupp/approll -> organisation, t.ex. {\"region-a-kodverk\": "
                                          "{\"organization\": \"region-a\"}}. Ett lokalt medlemskap går före.")
    default_membership: bool = Field(
        False, description="Inloggade som saknar medlemskap och IdP-grupp arbetar för standardorganisationen (som "
                           "användare). Passar när bara en organisation använder verktyget; låt vara av när flera "
                           "organisationer delar det – då kommer den som saknar organisation inte åt något.")
    proxy_user_header: str = "X-Forwarded-User"
    proxy_groups_header: str = "X-Forwarded-Groups"
    trusted_proxies: list[str] = Field(default_factory=lambda: ["127.0.0.1", "::1"],
                                       description="Proxyadresser (IP eller CIDR) vars användarhuvuden godtas")
    session_minutes: int = 480


class AiPolicy(BaseModel):
    """Claude i verktyget: ambitionsnivå och varifrån inloggningsuppgifterna får komma (se ``ai_access.py``).
    Inga hemligheter här – bara sökvägar och regler."""

    default_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        "high", description="Högsta ambitionsnivå en organisation får välja")
    shared_credentials: bool | None = Field(
        None, description="Får organisationer utan egna inloggningsuppgifter använda den gemensamma nyckeln "
                          "(ANTHROPIC_API_KEY)? Tomt = ja i demo/test, nej när TERM_PRODUCTION=1.")
    identity_token_file: str | None = Field(
        None, description="Standard-identitetstoken för federation, t.ex. ett projicerat Kubernetes-servicekontotoken")
    identity_token_dir: str = Field("/var/run/secrets", description="Identitetstoken måste ligga under den här katalogen")
    secret_dir: str = Field("/run/secrets", description="Nyckelfiler (file:-referenser) måste ligga under den här katalogen")


class Settings(BaseModel):
    namespaces: list[Namespace] = [
        Namespace(key="exempel", label="Exempel (ändra i settings.json)", base_url="http://example.org/fhir",
                  publisher="Exempelorganisationen"),
    ]
    allow_custom_namespace: bool = True
    classifications: list[Classification] = [
        Classification(key="öppen", label="Öppen", confidentiality="U", rank=0,
                       description="Får spridas fritt, t.ex. till publika testservrar."),
        Classification(key="intern", label="Intern", confidentiality="N", rank=1,
                       description="Får spridas inom vård och omsorg och till avtalade parter."),
        Classification(key="begränsad", label="Begränsad", confidentiality="R", rank=2,
                       description="Får bara spridas till namngivna mottagare (t.ex. licensvillkor)."),
    ]
    default_classification: str = "intern"
    targets: list[Target] = [
        Target(key="tx", label="Terminologitjänsten (TX_BASE_URL)", kind="fhir-api", max_classification="intern"),
    ]
    editorial: Editorial = Editorial()
    auth: AuthSettings = AuthSettings()
    default_organization: str = Field("standard", description="Organisationen som projekt och namnrymder utan "
                                                              "angiven ägare hör till")
    ai: AiPolicy = AiPolicy()
    user_identifier_system: str = Field("urn:term-assistant:anvandare",
                                        description="Identifierarsystem för användarnamn i PractitionerRole, "
                                                    "t.ex. urn:oid:1.2.752.29.4.19 om användarnamnen är HSA-id")
    release_required_metadata: list[str] = Field(
        default_factory=lambda: ["publisher", "description"],
        description="Metadata som måste finnas innan en releasekandidat skapas (Shareable-profilerna kräver "
                    "publisher och description). Möjliga: publisher, description, contact, identifier, "
                    "purpose, copyright.")

    @classmethod
    def load(cls, root: str | Path) -> "Settings":
        path = Path(root) / "settings.json"
        if path.exists():
            return cls.model_validate_json(path.read_text(encoding="utf-8"))
        return cls()

    def save(self, root: str | Path) -> None:
        (Path(root) / "settings.json").write_text(self.model_dump_json(indent=2), encoding="utf-8")

    def namespace(self, key: str | None) -> Namespace | None:
        return next((n for n in self.namespaces if n.key == key), None)

    def classification(self, key: str | None) -> Classification:
        hit = next((c for c in self.classifications if c.key == key), None)
        return hit or next(c for c in self.classifications if c.key == self.default_classification)

    def namespace_owner(self, ns: Namespace) -> str:
        return ns.organization or self.default_organization

    def namespaces_for(self, organization: str | None) -> list[Namespace]:
        """Namnrymderna som en organisation äger (och därmed får välja vid inläsning)."""
        return [n for n in self.namespaces if self.namespace_owner(n) == organization]

    def target(self, key: str) -> Target | None:
        return next((t for t in self.targets if t.key == key), None)

    def allowed(self, classification: str | None, target: Target) -> bool:
        return self.classification(classification).rank <= self.classification(target.max_classification).rank

    def security_label(self, classification: str | None) -> dict:
        c = self.classification(classification)
        return {"system": CONFIDENTIALITY, "code": c.confidentiality,
                "display": CONFIDENTIALITY_DISPLAY.get(c.confidentiality, c.confidentiality)}
