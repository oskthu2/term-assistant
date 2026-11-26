"""Starta ett projekt från en beskrivning: skapa-verktygen (kontroller mot terminologitjänsten, organisationen,
proveniens) och hela flödet med en fejkad Claude och en riktig MCP-underprocess."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")
anthropic = pytest.importorskip("anthropic")
import httpx2  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from term_inlasning.admin import ops, orgs, start  # noqa: E402
from term_inlasning.admin.app import create_app  # noqa: E402
from term_inlasning.admin.settings import Namespace, Settings  # noqa: E402
from term_inlasning.admin.store import Release, Workspace  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
from test_assistant import FAKE_MCP, _message, events  # noqa: E402
from test_mapping import NO, V3, FakeTx  # noqa: E402

NS = Namespace(key="ex", label="Exempel", base_url="http://example.org/fhir", publisher="Exempelorganisationen")
ORG = orgs.Organization(id="standard", name="Region A", hsa_id="SE2321000016-0001")


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def make(tmp_path):
    root = tmp_path / "ws"
    ws = Workspace(root)
    Settings(namespaces=[NS]).save(root)
    store = orgs.OrgStore(root)
    store.save_organization(ORG, by="t")

    def new(instruction="beskrivning"):
        return start.Start(ws, ORG, NS, "intern", "anna", instruction, FakeTx,
                           [p for p in ws.projects()])
    return ws, new


def test_codesystem_from_description(make):
    ws, new = make
    s = new("Kodverk för vårdkontakter")
    with pytest.raises(start.StartError, match="två gånger.*BESOK|Den överordnade koden X"):
        run(s.codesystem("Vårdkontakt", "Vardkontakt", [
            {"code": "BESOK", "display": "Besök"}, {"code": "BESOK", "display": "Besök igen"},
            {"code": "TEL", "display": "Telefon", "parent": "X"}]))
    result = run(s.codesystem("Typ av vårdkontakt", "typ av vårdkontakt", [
        {"code": "FYSISK", "display": "Fysisk kontakt", "definition": "Patienten och vårdpersonal möts."},
        {"code": "BESOK", "display": "Besök", "definition": "Patienten besöker mottagningen.", "parent": "FYSISK"},
        {"code": "DISTANS", "display": "Distanskontakt", "definition": "Kontakt på distans."},
        {"code": "VIDEO", "display": "Video", "definition": "Videosamtal.", "parent": "DISTANS"}],
        "Typer av vårdkontakter.", "För uppföljning."))
    project = ws.get(result["projekt"])
    assert result["canonical"] == "http://example.org/fhir/CodeSystem/TypAvVardkontakt" and result["rader"] == 4
    assert project.organization == "standard" and project.template.codesystem.publisher == "Exempelorganisationen"
    assert project.template.namespace == "ex" and project.template.classification == "intern"
    assert project.origin["kind"] == "beskrivning" and project.origin["instruction"] == "Kodverk för vårdkontakter"
    resources, warnings = ops.build(project, ws.data(project.id))
    cs = next(r for r in resources if r["resourceType"] == "CodeSystem")
    assert cs["hierarchyMeaning"] == "is-a" and len(cs["concept"]) == 4
    besok = next(c for c in cs["concept"] if c["code"] == "BESOK")
    assert {"code": "parent", "valueCode": "FYSISK"} in besok["property"]
    with pytest.raises(start.StartError, match="redan skapat"):                       # ett projekt per beskrivning
        run(s.codesystem("Igen", "Igen", [{"code": "A", "display": "A"}]))


def test_valueset_and_mapping_codes_are_checked(make):
    ws, new = make
    result = run(new().valueset("Civilstånd för register", "CivilstandRegister", [
        {"system": V3, "code": "M", "display": "Gift"}, {"system": V3, "code": "D"},
        {"system": V3, "code": "X", "display": "Påhittad"}], "Civilstånd."))
    project = ws.get(result["projekt"])
    rows = ws.data(project.id)["Urval"].rows
    assert [(r["Kod"], r["Benämning"]) for r in rows] == [("M", "Married"), ("D", "Divorced")]   # tjänstens text
    assert any("X i" in q.text and "togs inte med" in q.text for q in project.questions)
    assert project.organization == "standard" and project.origin["verified"][0]["code"] == "M"

    result = run(new().conceptmap("Norska civilstånd till v3", "NoTillV3", NO, V3, [
        {"source_code": "gift", "target_code": "M", "relation": "likvärdig"},
        {"source_code": "ugift", "target_code": "X", "relation": "likvärdig"},
        {"source_code": "uoppgitt", "relation": "ingen motsvarighet", "comment": "Saknas i v3"},
        {"source_code": "finnsinte", "target_code": "S", "relation": "likvärdig"}]))
    project = ws.get(result["projekt"])
    rows = ws.data(project.id)["Mappningar"].rows
    assert [(r["Källkod"], r.get("Målkod"), r.get("Relation")) for r in rows] == [
        ("gift", "M", "likvärdig"), ("ugift", None, None), ("uoppgitt", None, "ingen motsvarighet")]
    assert rows[0]["Måltext"] == "Married" and rows[0]["Källtext"] == "Gift"
    notes = " ".join(result["öppna_frågor"])
    assert "målkoden X finns inte" in notes and "finnsinte finns inte" in notes

    with pytest.raises(start.StartError, match="Ingen av koderna"):
        run(new().valueset("Tomt", "Tomt", [{"system": V3, "code": "Q"}]))


def test_translation_and_provenance(make):
    ws, new = make
    result = run(new("Översätt norska civilstånd").translation(
        "Norska civilstånd på svenska", NO, "sv", [{"code": "gift", "translation": "Gift"},
                                                   {"code": "nope", "translation": "?"}]))
    project = ws.get(result["projekt"])
    rows = {r["Kod"]: r for r in ws.data(project.id)["Översättningar"].rows}
    assert rows["gift"]["Översättning"] == "Gift" and rows["ugift"]["Översättning"] is None
    assert project.template.codesystem.url == "http://example.org/fhir/CodeSystem/CivilSv"
    assert "nope finns inte" in " ".join(result["öppna_frågor"])

    rel = Release(version="1.0.0", status="release", author="bertil", based_on="1.0.0-rc1",
                  resources=[{"resourceType": "CodeSystem", "id": "CivilSv", "url": project.template.codesystem.url,
                              "version": "1.0.0"}])
    prov = ops.provenance_bundle(ws, project, rel)["entry"][0]["resource"]
    assert prov["id"].startswith("start-") and prov["contained"][0]["resourceType"] == "Device"
    assert prov["activity"]["text"] == "Projektet startades från en beskrivning med AI-stöd"
    author, enterer = prov["agent"]
    assert author["who"]["reference"] == "#ai" and "onBehalfOf" not in author
    assert enterer["who"]["identifier"]["value"] == "anna" and enterer["onBehalfOf"]["display"] == "Region A"
    assert prov["entity"][0]["what"]["display"] == "Beskrivning: Översätt norska civilstånd"


class FakeClaude:
    """Spelar Claude: tittar efter befintliga projekt och söker i MCP-servern, skapar ett urval, sammanfattar."""

    def __init__(self):
        self.requests: list[dict] = []

    def __call__(self):
        return anthropic.AsyncAnthropic(api_key="test", http_client=anthropic.DefaultAsyncHttpxClient(
            transport=httpx2.MockTransport(self.handler)))

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        last = body["messages"][-1]["content"]
        answered = {b.get("tool_use_id") for b in last if isinstance(b, dict)} if isinstance(last, list) else set()
        if "t3" in answered:
            return httpx2.Response(200, json=_message([{"type": "text", "text":
                "Urvalet **Civilstånd** är skapat med två koder."}], "end_turn", 3))
        if "t1" in answered:
            return httpx2.Response(200, json=_message([{"type": "tool_use", "id": "t3", "name": "create_valueset",
                "input": {"title": "Civilstånd", "name": "Civilstand", "description": "Civilstånd för register.",
                          "concepts": [{"system": V3, "code": "M"}, {"system": V3, "code": "S"}]}}], "tool_use", 2))
        return httpx2.Response(200, json=_message([
            {"type": "tool_use", "id": "t1", "name": "org_projects", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "search_concepts", "input": {"system": V3, "text": "married"}}],
            "tool_use", 1))


def test_start_page_creates_project_in_users_organization(tmp_path, monkeypatch):
    monkeypatch.setenv("TERM_DEV_USERS", "anna,bertil")
    root = tmp_path / "ws"
    root.mkdir()
    Settings(namespaces=[NS, Namespace(key="b", label="B", base_url="http://b.example/fhir",
                                       organization="region-b")]).save(root)
    claude = FakeClaude()
    client = TestClient(create_app(root, tx_client_factory=FakeTx, assistant_client_factory=claude,
                                   mcp_command=FAKE_MCP), follow_redirects=True)
    client.cookies.set("dev_user", "anna")
    page = client.get("/ny").text
    assert "Starta ett projekt från en beskrivning" in page and "http://example.org/fhir" in page
    assert "http://b.example/fhir" not in page                    # bara organisationens namnrymder

    steps = events(client.post("/ny/fraga", json={"instruktion": "Ett urval av civilstånd för ett register",
                                                  "namespace": "b"}))
    assert [e["type"] for e in steps] == ["tool_use", "tool_use", "tool_result", "tool_result", "tool_use",
                                          "tool_result", "text", "done"], steps
    created = json.loads(steps[5]["text"])
    assert created["canonical"] == "http://example.org/fhir/ValueSet/Civilstand"   # annans namnrymd ignoreras
    assert steps[-1]["project"]["id"] == created["projekt"]
    project = Workspace(root).get(created["projekt"])
    assert project.organization == "standard" and project.origin["tools"] == {
        "org_projects": 1, "search_concepts": 1, "create_valueset": 1}
    assert project.origin["mcp_server"]["base_url"] == "https://tx.example.org/fhir"

    first = claude.requests[0]
    names = {t["name"] for t in first["tools"]}
    assert {"org_projects", "create_codesystem", "create_valueset", "create_conceptmap", "create_translation",
            "search_concepts"} <= names and "draft_valueset" not in names
    assert "(Exempelorganisationen)" in first["system"] and "http://example.org/fhir" in first["system"]
    assert first["messages"][0]["content"] == "Beskrivning: Ett urval av civilstånd för ett register"
    assert "Fortsätter" not in client.get("/ny").text and "Dialogen fortsätter" not in client.get("/ny").text

    page = client.get(f"/p/{project.id}").text
    assert "Startat från en beskrivning med AI-stöd" in page
    assert client.post("/ny/fraga", json={"instruktion": ""}).status_code == 400
