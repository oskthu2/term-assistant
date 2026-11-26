"""Organisationer: medlemskap som FHIR (Organization, PractitionerRole), projekt som ägs av en organisation,
organisationsadministratörens befogenheter, namnrymder och Provenance.onBehalfOf."""

import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))

from make_examples import make_family_workbook  # noqa: E402

from term_inlasning.admin import auth, ops, orgs  # noqa: E402
from term_inlasning.admin.app import create_app  # noqa: E402
from term_inlasning.admin.settings import AuthSettings, Namespace, OrganizationGrant, Settings  # noqa: E402
from term_inlasning.admin.store import Release, Workspace  # noqa: E402
from term_inlasning.importer.plan import plan_import  # noqa: E402
from term_inlasning.importer.registry import PropertyRegistry  # noqa: E402

NS_A = Namespace(key="a", label="Region A", base_url="http://region-a.example/fhir", publisher="Region A")
NS_B = Namespace(key="b", label="Region B", base_url="http://region-b.example/fhir", organization="region-b")


def headers(user, groups=""):
    return {"X-Forwarded-User": user, "X-Forwarded-Groups": groups}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "trusted_proxy", lambda host, trusted: True)
    root = tmp_path / "ws"
    ws = Workspace(root)
    Settings(namespaces=[NS_A, NS_B], auth=AuthSettings(
        mode="proxy", default_roles=["läsare"], role_mapping={"admins": ["administratör", "läsare"]},
        organization_mapping={"region-b-kodverk": OrganizationGrant(organization="region-b")})).save(root)
    store = orgs.OrgStore(root)
    store.ensure_default("standard", "Region A")
    store.save_organization(orgs.Organization(id="standard", name="Region A", hsa_id="SE2321000016-0001"), by="t")
    store.save_organization(orgs.Organization(id="region-b", name="Region B", org_number="232100-0017"), by="t")
    store.set_membership(orgs.Membership("anna", "standard", admin=True, roles={"redaktör"}), by="t")
    store.set_membership(orgs.Membership("cecilia", "standard", roles={"redaktör"}), by="t")
    store.set_membership(orgs.Membership("bertil", "region-b", admin=True, roles={"redaktör", "granskare"}), by="t")
    path = make_family_workbook(tmp_path / "familj.xlsx")
    plan, sheets = plan_import(path, NS_A.base_url, PropertyRegistry.default())
    plan.proposals[0].template.codesystem.description = "Exempel."
    mine = ops.create_project(ws, plan.proposals[0], sheets, "Familj A", "anna", namespace=NS_A)
    theirs = ops.create_project(ws, plan.proposals[0], sheets, "Familj B", "bertil", namespace=NS_B)
    theirs.organization = "region-b"
    ws.save(theirs)
    client = TestClient(create_app(root), follow_redirects=False)
    return ws, store, client, mine, theirs


def test_registry_is_fhir(tmp_path):
    store = orgs.OrgStore(tmp_path)
    store.save_organization(orgs.Organization(id="region-a", name="Region A", hsa_id="SE2321000016-0001"), by="adm")
    store.set_membership(orgs.Membership("anna", "region-a", admin=True, roles={"redaktör"}, name="Anna A"), by="adm")
    bundle = store.bundle()
    org = bundle["entry"][0]["resource"]
    assert org["resourceType"] == "Organization" and org["identifier"][0] == {
        "use": "official", "type": {"coding": [{"system": orgs.V2_0203, "code": "PRN"}]},
        "system": orgs.HSA_ID, "value": "SE2321000016-0001"}
    role = bundle["entry"][1]["resource"]
    assert role["resourceType"] == "PractitionerRole" and role["organization"]["reference"] == "Organization/region-a"
    assert role["practitioner"]["identifier"] == {"system": "urn:term-assistant:anvandare", "value": "anna"}
    assert [c["coding"][0]["code"] for c in role["code"]] == ["organisationsadministratör", "redaktör"]
    assert store.membership("anna") == orgs.Membership("anna", "region-a", admin=True, roles={"redaktör"},
                                                        name="Anna A")

    store.save_organization(orgs.Organization(id="region-b", name="Region B"), by="adm")
    with pytest.raises(orgs.OrgError, match="arbetar redan för Region A"):
        store.set_membership(orgs.Membership("anna", "region-b"), by="adm")
    with pytest.raises(orgs.OrgError, match="minst en organisationsadministratör"):
        store.set_membership(orgs.Membership("anna", "region-a", admin=False), by="adm")
    with pytest.raises(orgs.OrgError, match="kan inte ge rollerna administratör"):
        store.set_membership(orgs.Membership("erik", "region-a", roles={"administratör"}), by="adm")
    with pytest.raises(orgs.OrgError, match="HSA-id"):
        store.save_organization(orgs.Organization(id="x", name="X", hsa_id="123"), by="adm")
    with pytest.raises(orgs.OrgError, match="används redan"):
        store.save_organization(orgs.Organization(id="x", name="X", hsa_id="SE2321000016-0001"), by="adm")
    store.set_membership(orgs.Membership("bo", "region-a", admin=True), by="adm")
    store.set_membership(orgs.Membership("anna", "region-b", admin=True), by="adm", allow_move=True)  # flyttas
    assert store.membership("anna").organization == "region-b"
    assert [e["händelse"] for e in store.log()][:2] == ["medlemskap", "medlemskap"]


def test_projects_belong_to_their_organization(setup):
    ws, store, client, mine, theirs = setup
    page = client.get("/", headers=headers("anna")).text
    assert "Familj A" in page and "Familj B" not in page and "Projekt – Region A" in page
    assert client.get(f"/p/{mine.id}", headers=headers("anna")).status_code == 200
    assert client.get(f"/p/{theirs.id}", headers=headers("anna")).status_code == 404   # röjs inte
    assert client.get(f"/p/{theirs.id}", headers=headers("bertil")).status_code == 200
    assert client.post(f"/p/{theirs.id}/meta", headers=headers("anna"), data={}).status_code == 404
    assert "Familj A" not in client.get("/", headers=headers("bertil")).text

    # Verktygets administratör utan organisation läser alla projekt men ändrar inget.
    admin = headers("david", "admins")
    page = client.get("/", headers=admin).text
    assert "Andra organisationers projekt" in page and "Familj B" in page
    assert client.get(f"/p/{theirs.id}", headers=admin).status_code == 200
    assert client.post(f"/p/{theirs.id}/meta", headers=admin, data={}).status_code in (403, 404)

    # Utan organisation kommer man inte åt något; en IdP-grupp kan ge organisationen.
    assert "Ingen organisation" in client.get("/", headers=headers("frida")).text
    page = client.get("/", headers=headers("gustav", "region-b-kodverk")).text
    assert "Familj B" in page and "Familj A" not in page


def test_organization_admin_manages_own_members(setup):
    ws, store, client, mine, theirs = setup
    r = client.post("/organisation/medlem", headers=headers("anna"),
                    data={"username": "erik", "r_läsare": "on", "r_redaktör": "on"})
    assert r.status_code == 303 and "sparat" in r.headers["location"]
    assert store.membership("erik") == orgs.Membership("erik", "standard", roles={"läsare", "redaktör"})
    page = client.get("/organisation", headers=headers("erik")).text
    assert "Region A" in page and "som användare" in page and "Lägg till en medlem" not in page
    assert "redaktör" in client.get("/", headers=headers("erik")).text      # rollen från organisationen gäller

    r = client.post("/organisation/medlem", headers=headers("anna"), data={"username": "bertil"})
    assert "arbetar+redan+f%C3%B6r+Region+B" in r.headers["location"]          # annan organisations medlem
    r = client.post("/organisation/medlem", headers=headers("anna"), data={"username": "x", "r_administratör": "on"})
    assert store.membership("x").roles == set()                                # systemrollen kan inte ges här
    assert client.post("/organisation/medlem", headers=headers("cecilia"),
                       data={"username": "y"}).status_code == 403              # inte organisationsadministratör
    r = client.post("/organisation/medlem", headers=headers("anna"), data={"username": "anna"})
    assert "minst+en" in r.headers["location"]                                 # sista administratören
    bundle = client.get("/organisation/bundle.json", headers=headers("cecilia")).json()
    assert {e["resource"]["resourceType"] for e in bundle["entry"]} == {"Organization", "PractitionerRole"}
    assert "bertil" not in str(bundle)

    assert client.get("/organisationer", headers=headers("anna")).status_code == 403   # bara verktygets administratör
    r = client.post("/organisationer", headers=headers("david", "admins"),
                    data={"new": "1", "name": "Region C", "hsa_id": "SE2321000016-0003", "admin": "cecilia"})
    assert r.status_code == 303 and store.membership("cecilia").organization == "region-c"   # flyttad
    assert store.organization("region-c").hsa_id == "SE2321000016-0003"


def test_namespaces_and_provenance_follow_the_owner(setup):
    ws, store, client, mine, theirs = setup
    cfg = Settings.load(ws.root)
    assert [n.key for n in cfg.namespaces_for("standard")] == ["a"]
    assert ops.foreign_namespace(cfg, "http://region-b.example/fhir/CodeSystem/x", "standard")
    assert ops.foreign_namespace(cfg, "http://region-b.example/fhir/CodeSystem/x", "region-b") is None
    resources = [{"resourceType": "CodeSystem", "name": "X", "url": "http://region-b.example/fhir/CodeSystem/x"}]
    assert any("annan organisation" in e for e in ops.namespace_errors(mine, resources, cfg))
    # Bara den egna organisationens namnrymder kan väljas – en annan organisations nyckel ignoreras.
    assert "Region B" not in client.get("/mappning/ny", headers=headers("anna")).text

    rel = Release(version="1.0.0", status="release", author="cecilia", based_on="1.0.0-rc1",
                  resources=[{"resourceType": "CodeSystem", "id": "x", "url": NS_A.base_url + "/CodeSystem/x",
                              "version": "1.0.0"}])
    bundle = ops.provenance_bundle(ws, mine, rel)
    agents = [a for e in bundle["entry"] for a in e["resource"]["agent"]]
    assert agents and all(a["onBehalfOf"] == {"display": "Region A", "identifier": {
        "system": orgs.HSA_ID, "value": "SE2321000016-0001"}} for a in agents)
