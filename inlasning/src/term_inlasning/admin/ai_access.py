"""Claude per organisation: vem som betalar, vilken ambitionsnivå och hur verktyget loggar in hos Anthropic.

Varje organisation i verktyget använder Claude med *egna* inloggningsuppgifter, så att förbrukningen
hamnar i organisationens egen Anthropic-workspace (med dess utgiftsgräns och hastighetsgränser) eller
i organisationens eget Anthropic-konto. Två sätt, i den här ordningen:

1. **Federation (Workload Identity Federation)** – rekommenderat. Verktyget lagrar ingen Anthropic-
   nyckel. Driftmiljön har en kortlivad, signerad identitetstoken (t.ex. ett projicerat Kubernetes-
   servicekontotoken eller en token från organisationens egen IdP) i en fil. Anthropic växlar den mot
   en åtkomsttoken för en *federationsregel*, som binder identiteten till ett servicekonto och en
   workspace. Regeln skapas hos Anthropic – i verktygsägarens konto, eller i organisationens eget
   konto om organisationen vill betala själv. Verktyget sparar bara id:n (konto, regel, workspace),
   som inte är hemliga.

   Isolering: ge varje organisation en egen identitetstoken (``identity_token_file``) och låt regeln
   matcha just den identiteten. Då är det Anthropic som hindrar att en organisations anrop hamnar
   hos en annan – inte bara verktygets kod.

2. **API-nyckel via hemlighetsreferens** – reserv. Nyckeln ligger i en hemlighetshanterare och når
   verktyget som miljövariabel (``env:TERM_ANTHROPIC_…``) eller fil (``file:/run/secrets/…``, t.ex.
   Kubernetes-hemlighet, Docker secret, Vault Agent eller Azure Key Vault CSI). Verktyget sparar bara
   referensen; nyckeln passerar aldrig webbgränssnittet, loggen eller arbetsytans filer.

Utan egna uppgifter används den gemensamma nyckeln (``ANTHROPIC_API_KEY`` eller SDK:ns egen kedja)
bara om ``ai.shared_credentials`` tillåter det – standard: ja i demo/test, nej när ``TERM_PRODUCTION=1``.
Annars är AI-funktionerna avstängda för organisationen, så att ingen annans konto debiteras.

Ambitionsnivån (``output_config.effort``) väljs per organisation inom ett tak som verktygets
administratör sätter (``ai.max_effort``).

Konfigurationen ligger i ``<arbetsyta>/ai.json`` (inga hemligheter) och varje ändring loggas i
``ai.log.jsonl``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORT_LABELS = {"low": "låg", "medium": "medel", "high": "hög", "xhigh": "mycket hög", "max": "högsta"}
REFRESH_BEFORE = 150          # sekunder: hämta ny åtkomsttoken innan den gamla går ut (SDK:n frågar vid 120)

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_RULE = re.compile(r"^fdrl_[A-Za-z0-9]{8,64}$")
_WORKSPACE = re.compile(r"^wrkspc_[A-Za-z0-9]{8,64}$")
_ACCOUNT = re.compile(r"^svac_[A-Za-z0-9]{8,64}$")
_ENV_REF = re.compile(r"^env:(TERM_ANTHROPIC_[A-Z0-9_]{1,64})$")


class AiAccessError(Exception):
    """AI kan inte användas för organisationen (visas för användaren)."""


class Credential(BaseModel):
    type: Literal["federation", "nyckel"]
    anthropic_organization_id: str | None = Field(None, description="Anthropic-kontots organisations-id (UUID)")
    federation_rule_id: str | None = Field(None, description="Federationsregeln (fdrl_…)")
    workspace_id: str | None = Field(None, description="Workspacen som förbrukningen hamnar i (wrkspc_…)")
    service_account_id: str | None = Field(None, description="Regelns servicekonto (svac_…), valfritt")
    identity_token_file: str | None = Field(None, description="Organisationens egen identitetstoken (fil); "
                                                              "tomt = ai.identity_token_file")
    secret_ref: str | None = Field(None, description="För nyckel: env:TERM_ANTHROPIC_… eller file:/run/secrets/…")

    def public(self) -> dict:
        """Det som får visas: id:n och var hemligheten finns, aldrig något hemligt värde."""
        return self.model_dump(exclude_none=True)


class OrgAi(BaseModel):
    enabled: bool = True
    effort: str | None = Field(None, description="Ambitionsnivå; tomt = ai.default_effort")
    credential: Credential | None = None


@dataclass
class Use:
    """Vad ett AI-anrop använder – blir en del av proveniensen."""
    organization: str
    effort: str
    credential: str             # federation, nyckel, delad eller test
    workspace: str | None = None
    anthropic_organization: str | None = None

    def provenance(self) -> dict:
        return {k: v for k, v in {"organization": self.organization, "effort": self.effort,
                                  "credential": self.credential, "anthropic_workspace": self.workspace,
                                  "anthropic_organization": self.anthropic_organization}.items() if v}


def _under(path: str, root: str) -> bool:
    try:
        resolved, base = Path(path).resolve(), Path(root).resolve()
    except (OSError, RuntimeError):
        return False
    return Path(path).is_absolute() and ".." not in Path(path).parts and (resolved == base or base in resolved.parents)


def validate(credential: Credential, policy) -> list[str]:
    """Fel i en konfiguration – kontrolleras innan den sparas."""
    errors = []
    if credential.type == "federation":
        if not _UUID.match(credential.anthropic_organization_id or ""):
            errors.append("Ange Anthropic-kontots organisations-id (ett UUID).")
        if not _RULE.match(credential.federation_rule_id or ""):
            errors.append("Ange federationsregelns id (fdrl_…).")
        if not _WORKSPACE.match(credential.workspace_id or ""):
            errors.append("Ange workspacen (wrkspc_…) – förbrukningen ska alltid hamna i en uttalad workspace.")
        if credential.service_account_id and not _ACCOUNT.match(credential.service_account_id):
            errors.append("Servicekontot ska ha formen svac_….")
        token_file = credential.identity_token_file or policy.identity_token_file
        if not token_file:
            errors.append("Ange organisationens identitetstoken (fil) eller ai.identity_token_file i inställningarna.")
        elif not _under(token_file, policy.identity_token_dir):
            errors.append(f"Identitetstoken ska ligga under {policy.identity_token_dir}.")
        if credential.secret_ref:
            errors.append("Federation använder ingen nyckel – ta bort hemlighetsreferensen.")
    else:
        ref = credential.secret_ref or ""
        if ref.startswith("file:"):
            if not _under(ref[5:], policy.secret_dir):
                errors.append(f"Nyckelfilen ska ligga under {policy.secret_dir}.")
        elif not _ENV_REF.match(ref):
            errors.append("Hemlighetsreferensen ska vara env:TERM_ANTHROPIC_… eller file:<sökväg under "
                          f"{policy.secret_dir}>.")
        if credential.workspace_id and not _WORKSPACE.match(credential.workspace_id):
            errors.append("Workspacen ska ha formen wrkspc_….")
        for field in ("federation_rule_id", "service_account_id", "identity_token_file"):
            if getattr(credential, field):
                errors.append("En nyckel använder ingen federationsregel – ta bort federationsfälten.")
                break
    return errors


class AiStore:
    """Organisationernas AI-inställningar i arbetsytan (utan hemligheter), med logg."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.path = self.root / "ai.json"
        self.log_path = self.root / "ai.log.jsonl"

    def _read(self) -> dict[str, OrgAi]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: OrgAi.model_validate(v) for k, v in raw.items()}

    def get(self, org: str | None) -> OrgAi:
        return self._read().get(org or "", OrgAi())

    def save(self, org: str, settings: OrgAi, by: str, what: str) -> None:
        data = self._read()
        data[org] = settings
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: v.model_dump(exclude_none=True) for k, v in data.items()}, ensure_ascii=False,
                                  indent=1), encoding="utf-8")
        tmp.replace(self.path)
        entry = {"tid": time.strftime("%Y-%m-%dT%H:%M:%S"), "av": by, "organisation": org, "ändring": what,
                 "aktiverad": settings.enabled, "ambitionsnivå": settings.effort,
                 "inloggning": settings.credential.public() if settings.credential else None}
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def log(self, org: str | None = None, limit: int = 30) -> list[dict]:
        try:
            lines = self.log_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries = [json.loads(line) for line in lines]
        if org is not None:
            entries = [e for e in entries if e.get("organisation") == org]
        return entries[-limit:][::-1]


class _SharedToken:
    """En åtkomsttoken per organisation, delad av alla klienter i processen.

    Identitetstoken växlas bara när åtkomsttoken håller på att gå ut. Det spelar roll: Anthropic godtar som
    standard en identitetstoken med ``jti`` bara en gång, och varje växling syns i kontots autentiseringslogg."""

    def __init__(self, provider):
        self.provider = provider
        self.token = None
        self.lock = threading.Lock()

    def get(self, force: bool = False):
        with self.lock:
            fresh = self.token is not None and (self.token.expires_at is None
                                                or self.token.expires_at - time.time() > REFRESH_BEFORE)
            if force or not fresh:
                self.token = self.provider()
            return self.token


class _SyncProvider:
    def __init__(self, shared: _SharedToken):
        self.shared = shared

    def __call__(self, *, force_refresh: bool = False):
        return self.shared.get(force_refresh)


class _AsyncProvider:
    def __init__(self, shared: _SharedToken):
        self.shared = shared

    async def __call__(self, *, force_refresh: bool = False):
        # Växlingen är ett blockerande HTTP-anrop: kör den utanför händelseloopen.
        return await asyncio.to_thread(self.shared.get, force_refresh)


class AiAccess:
    """Claude-klienter per organisation. ``api_transport``/``token_transport`` byter nätverket i test."""

    def __init__(self, root: str | Path, settings_loader, api_transport=None, token_transport=None,
                 base_url: str | None = None):
        self.store = AiStore(root)
        self.settings_loader = settings_loader
        self.api_transport, self.token_transport = api_transport, token_transport
        self.base_url = (base_url or os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").rstrip("/")
        self._tokens: dict[str, _SharedToken] = {}
        self._lock = threading.Lock()

    # -- inställningar ----------------------------------------------------------------------------

    def policy(self):
        return self.settings_loader().ai

    def shared_allowed(self) -> bool:
        policy = self.policy()
        if policy.shared_credentials is not None:
            return policy.shared_credentials
        return os.environ.get("TERM_PRODUCTION") != "1"

    def effort(self, org: str | None) -> str:
        policy = self.policy()
        wanted = self.store.get(org).effort or policy.default_effort
        cap = EFFORTS.index(policy.max_effort)
        return wanted if EFFORTS.index(wanted) <= cap else policy.max_effort

    def status(self, org: str | None) -> dict:
        """För vyerna: om AI kan användas, med vad och varför inte."""
        cfg = self.store.get(org)
        out: dict[str, Any] = {"enabled": cfg.enabled, "effort": self.effort(org), "wanted": cfg.effort,
                               "credential": cfg.credential.public() if cfg.credential else None, "problem": None}
        if org is None:
            out["problem"] = "Du arbetar inte för någon organisation."
        elif not cfg.enabled:
            out["problem"] = "AI är avstängt för organisationen."
        elif cfg.credential is None and not self.shared_allowed():
            out["problem"] = ("Organisationen har inga inloggningsuppgifter till Claude. Verktygets administratör "
                              "lägger upp dem under Organisationer.")
        elif cfg.credential is None and not (os.environ.get("ANTHROPIC_API_KEY") or self._env_federation()):
            out["problem"] = "Ingen gemensam Claude-nyckel (ANTHROPIC_API_KEY) och inga egna uppgifter."
        out["source"] = cfg.credential.type if cfg.credential else "delad"
        return out

    @staticmethod
    def _env_federation() -> bool:
        return bool(os.environ.get("ANTHROPIC_FEDERATION_RULE_ID") and os.environ.get("ANTHROPIC_ORGANIZATION_ID"))

    # -- klienter ---------------------------------------------------------------------------------

    def check(self, org: str | None) -> OrgAi:
        if org is None:
            raise AiAccessError("Du arbetar inte för någon organisation.")
        cfg = self.store.get(org)
        if not cfg.enabled:
            raise AiAccessError("AI är avstängt för organisationen.")
        if cfg.credential is None and not self.shared_allowed():
            raise AiAccessError("Organisationen har inga inloggningsuppgifter till Claude, och den gemensamma nyckeln "
                                "används inte i drift. Verktygets administratör lägger upp dem under Organisationer.")
        if cfg.credential is not None:
            problems = validate(cfg.credential, self.policy())
            if problems:
                raise AiAccessError("Inloggningsuppgifterna till Claude är felaktiga: " + " ".join(problems))
        return cfg

    def _shared_token(self, org: str, credential: Credential) -> _SharedToken:
        from anthropic import IdentityTokenFile, WorkloadIdentityCredentials
        token_file = credential.identity_token_file or self.policy().identity_token_file
        key = hashlib.sha256(json.dumps([org, credential.model_dump(), token_file], sort_keys=True).encode()
                             ).hexdigest()
        with self._lock:
            if key not in self._tokens:
                http_client = None
                if self.token_transport is not None:
                    import httpx2
                    http_client = httpx2.Client(transport=self.token_transport)
                provider = WorkloadIdentityCredentials(
                    identity_token_provider=IdentityTokenFile(token_file),
                    federation_rule_id=credential.federation_rule_id,
                    organization_id=credential.anthropic_organization_id,
                    service_account_id=credential.service_account_id,
                    workspace_id=credential.workspace_id, http_client=http_client)
                provider.bind_base_url(self.base_url)
                self._tokens[key] = _SharedToken(provider)
            return self._tokens[key]

    @staticmethod
    def _secret(ref: str) -> str:
        if ref.startswith("file:"):
            try:
                value = Path(ref[5:]).read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise AiAccessError(f"Nyckelfilen kunde inte läsas ({type(exc).__name__}).") from None
        else:
            value = os.environ.get(_ENV_REF.match(ref).group(1), "").strip()
        if not value:
            raise AiAccessError("Hemligheten som inloggningsuppgifterna pekar på är tom eller saknas.")
        return value

    def _kwargs(self, org: str, cfg: OrgAi, asynchronous: bool) -> tuple[dict, Use]:
        use = Use(organization=org, effort=self.effort(org), credential="delad")
        kwargs: dict[str, Any] = {}
        credential = cfg.credential
        if credential is not None and credential.type == "federation":
            shared = self._shared_token(org, credential)
            kwargs["credentials"] = _AsyncProvider(shared) if asynchronous else _SyncProvider(shared)
            use.credential, use.workspace = "federation", credential.workspace_id
            use.anthropic_organization = credential.anthropic_organization_id
        elif credential is not None:
            kwargs["api_key"] = self._secret(credential.secret_ref)
            use.credential, use.workspace = "nyckel", credential.workspace_id
        if self.api_transport is not None:
            import anthropic
            kwargs["http_client"] = (anthropic.DefaultAsyncHttpxClient if asynchronous
                                     else anthropic.DefaultHttpxClient)(transport=self.api_transport)
        if credential is not None:
            kwargs["base_url"] = self.base_url
        return kwargs, use

    def async_client(self, org: str | None):
        """(AsyncAnthropic, Use) för organisationen, eller AiAccessError."""
        from anthropic import AsyncAnthropic
        cfg = self.check(org)
        kwargs, use = self._kwargs(org, cfg, asynchronous=True)
        return AsyncAnthropic(**kwargs), use

    def sync_client(self, org: str | None):
        from anthropic import Anthropic
        cfg = self.check(org)
        kwargs, use = self._kwargs(org, cfg, asynchronous=False)
        return Anthropic(**kwargs), use

    def test_connection(self, org: str) -> str:
        """Kontrollera inloggningen utan att använda tokens: federation växlar en token, en nyckel läser
        modellistan. Returnerar en text för vyn."""
        cfg = self.check(org)
        if cfg.credential is not None and cfg.credential.type == "federation":
            token = self._shared_token(org, cfg.credential).get(force=True)
            minutes = max(0, int((token.expires_at - time.time()) // 60)) if token.expires_at else None
            return (f"Federationen fungerar: åtkomsttoken för {cfg.credential.workspace_id}"
                    + (f", giltig i {minutes} minuter." if minutes is not None else "."))
        client, use = self.sync_client(org)
        client.models.retrieve("claude-opus-5-5")
        return f"Anslutningen fungerar ({'egen nyckel' if use.credential == 'nyckel' else 'gemensam nyckel'})."
