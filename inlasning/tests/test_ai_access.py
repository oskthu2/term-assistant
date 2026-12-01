"""Claude per organisation: federation (token-växling mot en fejkad Anthropic), nyckel via hemlighetsreferens,
policyn i drift, ambitionsnivå och vyerna för organisationsadministratören och verktygets administratör."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")
anthropic = pytest.importorskip("anthropic")
import httpx2  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from term_inlasning.admin import ai_access, ops  # noqa: E402
from term_inlasning.admin.app import create_app  # noqa: E402
from term_inlasning.admin.settings import AiPolicy, Namespace, Settings  # noqa: E402
from term_inlasning.admin.store import Release, Workspace  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
from test_assistant import FAKE_MCP, _message, events  # noqa: E402
from test_mapping import FakeTx  # noqa: E402
from test_start import FakeClaude  # noqa: E402

ORG_A = "11111111-2222-3333-4444-555555555555"
RULE_A, WS_A = "fdrl_RegionA0001", "wrkspc_RegionA0001"
RULE_B, WS_B = "fdrl_RegionB0001", "wrkspc_RegionB0001"


class FakeAnthropic:
    """Token-växlingen (/v1/oauth/token) och Messages API. Åtkomsttoken är bunden till regeln."""

    def __init__(self, claude=None):
        self.exchanges: list[dict] = []
        self.calls: list[dict] = []
        self.claude = claude

    def token(self, request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/v1/oauth/token"
        body = json.loads(request.content)
        self.exchanges.append(body)
        return httpx2.Response(200, json={"access_token": f"at-{body['federation_rule_id']}-{len(self.exchanges)}",
                                          "expires_in": 600, "token_type": "Bearer"})

    def api(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append({"auth": request.headers.get("authorization") or request.headers.get("x-api-key"),
                           "path": request.url.path, "body": json.loads(request.content or b"{}")})
        if self.claude is not None:
            return self.claude.handler(request)
        return httpx2.Response(200, json=_message([{"type": "text", "text": "hej"}], "end_turn", len(self.calls)))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("TERM_PRODUCTION", raising=False)
    tokens = tmp_path / "secrets"
    (tokens / "region-a").mkdir(parents=True)
    (tokens / "region-b").mkdir()
    (tokens / "region-a" / "token").write_text("jwt-region-a")
    (tokens / "region-b" / "token").write_text("jwt-region-b")
    root = tmp_path / "ws"
    Workspace(root)
    policy = AiPolicy(identity_token_dir=str(tokens), secret_dir=str(tokens), max_effort="high")
    Settings(namespaces=[Namespace(key="ex", label="Ex", base_url="http://example.org/fhir", publisher="Region A")],
             ai=policy).save(root)
    fake = FakeAnthropic()
    access = ai_access.AiAccess(root, lambda: Settings.load(root), api_transport=httpx2.MockTransport(fake.api),
                                token_transport=httpx2.MockTransport(fake.token))

    def federation(org, rule, workspace, token):
        cred = ai_access.Credential(type="federation", anthropic_organization_id=ORG_A, federation_rule_id=rule,
                                    workspace_id=workspace, identity_token_file=str(tokens / token / "token"))
        access.store.save(org, ai_access.OrgAi(credential=cred), by="admin", what="test")
    return root, tokens, policy, fake, access, federation


def ask(client):
    return asyncio.run(client.messages.create(model="claude-opus-5-5", max_tokens=10,
                                              messages=[{"role": "user", "content": "hej"}]))


def test_validation_keeps_secrets_and_paths_in_bounds(setup):
    root, tokens, policy, *_ = setup
    good = ai_access.Credential(type="federation", anthropic_organization_id=ORG_A, federation_rule_id=RULE_A,
                                workspace_id=WS_A, identity_token_file=str(tokens / "region-a" / "token"))
    assert ai_access.validate(good, policy) == []
    bad = good.model_copy(update={"workspace_id": None, "identity_token_file": "/etc/passwd",
                                  "anthropic_organization_id": "x"})
    problems = " ".join(ai_access.validate(bad, policy))
    assert "UUID" in problems and "uttalad workspace" in problems and f"under {tokens}" in problems
    sneaky = good.model_copy(update={"identity_token_file": str(tokens / ".." / "elsewhere" / "token")})
    assert any("under" in p for p in ai_access.validate(sneaky, policy))
    key = ai_access.Credential(type="nyckel", secret_ref="env:TERM_ANTHROPIC_REGION_B")
    assert ai_access.validate(key, policy) == []
    for ref in ("env:HOME", "file:/etc/shadow", "sk-ant-api03-klistrad-nyckel"):
        assert ai_access.validate(key.model_copy(update={"secret_ref": ref}), policy)


def test_federation_exchanges_once_per_organization_and_isolates_them(setup):
    root, tokens, policy, fake, access, federation = setup
    federation("region-a", RULE_A, WS_A, "region-a")
    federation("region-b", RULE_B, WS_B, "region-b")
    client, use = access.async_client("region-a")
    ask(client)
    client, _ = access.async_client("region-a")                       # ny klient, samma åtkomsttoken
    ask(client)
    sync, _ = access.sync_client("region-a")
    sync.messages.create(model="claude-opus-5-5", max_tokens=10, messages=[{"role": "user", "content": "hej"}])
    assert len(fake.exchanges) == 1                                    # identitetstoken växlas en gång
    first = fake.exchanges[0]
    assert first["assertion"] == "jwt-region-a" and first["federation_rule_id"] == RULE_A
    assert first["workspace_id"] == WS_A and first["organization_id"] == ORG_A
    assert {c["auth"] for c in fake.calls} == {f"Bearer at-{RULE_A}-1"}
    assert use.provenance() == {"organization": "region-a", "effort": "medium", "credential": "federation",
                                "anthropic_workspace": WS_A, "anthropic_organization": ORG_A}

    client, _ = access.async_client("region-b")
    ask(client)
    assert fake.exchanges[1]["assertion"] == "jwt-region-b" and fake.calls[-1]["auth"] == f"Bearer at-{RULE_B}-2"
    assert "jwt" not in (root / "ai.json").read_text() and "at-" not in (root / "ai.json").read_text()

    assert "Federationen fungerar" in access.test_connection("region-a")
    assert len(fake.exchanges) == 3                                    # testet växlar en ny token


def test_key_reference_policy_and_effort(setup, monkeypatch):
    root, tokens, policy, fake, access, federation = setup
    monkeypatch.setenv("TERM_ANTHROPIC_REGION_C", "sk-ant-region-c")
    access.store.save("region-c", ai_access.OrgAi(credential=ai_access.Credential(
        type="nyckel", secret_ref="env:TERM_ANTHROPIC_REGION_C")), by="admin", what="test")
    client, use = access.async_client("region-c")
    ask(client)
    assert "sk-ant-region-c" in fake.calls[-1]["auth"] and use.credential == "nyckel"
    assert "sk-ant-region-c" not in (root / "ai.json").read_text() + (root / "ai.log.jsonl").read_text()

    (tokens / "region-d.key").write_text("sk-ant-region-d\n")
    access.store.save("region-d", ai_access.OrgAi(credential=ai_access.Credential(
        type="nyckel", secret_ref=f"file:{tokens / 'region-d.key'}")), by="admin", what="test")
    client, _ = access.async_client("region-d")
    ask(client)
    assert "sk-ant-region-d" in fake.calls[-1]["auth"]

    # Demo/test: den gemensamma nyckeln får användas. I drift: inte utan egna uppgifter.
    assert access.status("region-e")["problem"] is not None            # ingen gemensam nyckel i miljön
    monkeypatch.setenv("TERM_PRODUCTION", "1")
    with pytest.raises(ai_access.AiAccessError, match="inga inloggningsuppgifter"):
        access.async_client("region-e")
    with pytest.raises(ai_access.AiAccessError, match="organisation"):
        access.async_client(None)
    access.store.save("region-c", ai_access.OrgAi(enabled=False, effort="max"), by="t", what="test")
    with pytest.raises(ai_access.AiAccessError, match="avstängt"):
        access.async_client("region-c")
    assert access.effort("region-c") == "high"                         # taket ai.max_effort gäller


def test_pages_federation_and_provenance(setup, monkeypatch):
    root, tokens, policy, _, _, _ = setup
    monkeypatch.setenv("TERM_DEV_USERS", "anna,bertil")
    fake = FakeAnthropic(FakeClaude())
    client = TestClient(create_app(root, tx_client_factory=FakeTx, mcp_command=FAKE_MCP,
                                   ai_transport=httpx2.MockTransport(fake.api),
                                   ai_token_transport=httpx2.MockTransport(fake.token)), follow_redirects=True)
    client.cookies.set("dev_user", "anna")                             # demo: verktygets administratör + org.admin
    org = "standard"

    r = client.post(f"/organisationer/{org}/ai", data={"type": "federation", "anthropic_organization_id": "nej",
                                                        "federation_rule_id": RULE_A})
    assert "UUID" in r.text
    r = client.post(f"/organisationer/{org}/ai", data={
        "type": "federation", "anthropic_organization_id": ORG_A, "federation_rule_id": RULE_A,
        "workspace_id": WS_A, "identity_token_file": str(tokens / "region-a" / "token")})
    assert "är sparade" in r.text and WS_A in client.get("/organisationer").text
    r = client.post(f"/organisationer/{org}/ai/testa")
    assert "Federationen fungerar" in r.text

    r = client.post("/organisation/ai", data={"enabled": "on", "effort": "max"})
    assert "högst hög" in r.text
    r = client.post("/organisation/ai", data={"enabled": "on", "effort": "high"})
    assert "sparade" in r.text and "hög" in client.get("/organisation").text and WS_A in client.get("/organisation").text
    assert "Ambitionsnivå: <b>hög</b>" in client.get("/ny").text

    steps = events(client.post("/ny/fraga", json={"instruktion": "Ett urval av civilstånd"}))
    assert steps[-1]["type"] == "done" and steps[-1]["project"], steps
    messages = [c for c in fake.calls if c["path"] == "/v1/messages"]
    assert messages and {c["auth"] for c in messages} == {f"Bearer at-{RULE_A}-1"}   # testets token återanvänds
    assert len(fake.exchanges) == 1
    assert {c["body"]["output_config"]["effort"] for c in messages} == {"high"}
    project = Workspace(root).get(steps[-1]["project"]["id"])
    assert project.origin["claude"] == {"organization": org, "effort": "high", "credential": "federation",
                                        "anthropic_workspace": WS_A, "anthropic_organization": ORG_A}
    rel = Release(version="1.0.0", status="release", author="bertil", based_on="1.0.0-rc1",
                  resources=[{"resourceType": "ValueSet", "id": "x", "url": project.template.codesystem.url,
                              "version": "1.0.0"}])
    prov = ops.provenance_bundle(Workspace(root), project, rel)["entry"][0]["resource"]
    assert any(e["what"]["display"] == f"Claude: Anthropic-workspace {WS_A}, federation, ambitionsnivå high"
               for e in prov["entity"])

    r = client.post("/organisation/ai", data={"effort": ""})           # AI avstängt för organisationen
    assert "AI är avstängt" in client.get("/ny").text
    steps = events(client.post("/ny/fraga", json={"instruktion": "Ett kodverk"}))
    assert steps[-1] == {"type": "error", "text": "AI är avstängt för organisationen."}
    log = client.get("/organisationer").text
    assert "Logg för Claude" in log and "inloggning: federation" in log
