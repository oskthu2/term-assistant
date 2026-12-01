"""Starta ett projekt från en beskrivning – i stället för att läsa in ett kalkylark.

Redaktören beskriver vad som behövs ("ett kodverk för vårdkontakttyper", "ett urval av
civilstånd ur HL7 v3 för ett register", "en mappning från norska civilstånd till v3").
Claude arbetar i en loop med två sorters verktyg:

* **MCP-serverns läsande verktyg** (samma som AI-assistenten i projektet) – för att se vad
  som redan finns på terminologitjänsten och slå upp koder.
* **Startverktygen** – ``org_projects`` visar organisationens egna projekt, och ett
  skapa-verktyg per projekttyp (``create_codesystem``, ``create_valueset``,
  ``create_conceptmap``, ``create_translation``) skapar projektet.

Principer:

* **Återanvänd först.** Finns ett motsvarande kodverk eller urval redan (hos organisationen eller
  på terminologitjänsten) säger Claude det i stället för att skapa ett nytt, och urval och
  mappningar använder befintliga kodsystem.
* **Kontrollerat, inte betrott.** Koder ur befintliga kodsystem valideras mot
  terminologitjänsten (eller organisationens egna kodverk) innan projektet skapas. Det som
  inte finns tas inte med och blir en öppen fråga i projektet.
* **Organisationen äger.** Projektet hamnar i användarens organisation, under en av dess
  namnrymder, och ursprunget – modell, beskrivning, terminologitjänst och verktygsanrop – blir
  Provenance i den första releasen. Allt granskas och släpps som vanligt.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from typing import Any, Awaitable, Callable

from ..importer import conceptmap, supplement
from ..importer.mapping import CodeSystemMeta, ColumnMapping, ColumnRole, ImportTemplate, MappingSpec, SourceInfo, \
    TranslationSpec, UiHints
from . import assistant, ops
from .settings import Namespace
from .store import Project, Question, SheetData, Workspace, now

MODEL = assistant.MODEL
MAX_CONCEPTS = 300     # större kodverk läses hellre in från ett kalkylark
SOURCE = "beskrivning (AI-stött)"

EXAMPLES = [
    "Ett kodverk för typ av vårdkontakt: fysiskt besök, telefon, video, chatt och hembesök, med definitioner.",
    "Ett urval av civilstånd ur HL7 v3 MaritalStatus för ett vårdregister: gift, ogift, skild och änka/änkling.",
    "En mappning från norska civilstånd (no-basis-marital-status) till HL7 v3 MaritalStatus.",
    "En svensk översättning av de norska familjerelationerna.",
]

SYSTEM = """\
Du hjälper en redaktör att starta ett projekt i ett administrationsverktyg för kodverk, urval,
mappningar och översättningar i FHIR, utifrån en beskrivning – i stället för att läsa in ett
kalkylark. Projektet ägs av redaktörens organisation ({org}) och hamnar i namnrymden {base}.

Projekttyper och verktyg:
- kodverk (CodeSystem) med nya, egna koder: create_codesystem
- urval (ValueSet) av koder ur befintliga kodsystem: create_valueset
- mappning (ConceptMap) från ett kodsystem till ett annat: create_conceptmap
- översättning (CodeSystem-supplement) av ett befintligt kodsystem: create_translation

Arbetsgång:
1. Ta reda på vad som redan finns: organisationens projekt (org_projects) och terminologitjänsten
   (list_codesystems, list_valuesets, find_codesystem, search_concepts). Om något befintligt redan
   motsvarar beskrivningen: säg det, och fråga om redaktören vill utgå från det, i stället för att
   skapa något nytt. Ett nytt kodverk ska inte göra om ett befintligt kodsystem – föreslå då ett
   urval ur det.
2. Är beskrivningen för oklar för att skapa något bra: ställ en kort fråga och vänta på svaret.
3. Skapa projektet med ett av skapa-verktygen – ett projekt per beskrivning. Svarar verktyget med
   fel: rätta och försök igen.

Regler:
- Hitta aldrig på koder ur befintliga kodsystem: slå upp, sök eller validera dem med verktygen.
  För SNOMED CT: sök med snomed_ecl och avgränsa till rätt hierarki.
- Koder i ett nytt kodverk hittar du på själv: korta, stabila och utan betydelsebärande löpnummer
  (t.ex. "BESOK", "TELEFON"), benämningar på svenska med stor begynnelsebokstav, och en definition
  per kod som skiljer den från de andra. Använd överordnad kod bara när kodverket verkligen är en
  hierarki.
- Namn (name) är ett datorvänligt namn i PascalCase, titel (title) är läsbar svenska.
- Högst {max_concepts} koder; större kodverk läses hellre in från ett kalkylark.
- Avsluta med en kort sammanfattning på svenska: vad som skapades, vad som inte kom med och vad
  redaktören bör granska först."""


class StartError(ops.OpError):
    pass


def _name(text: str, fallback: str) -> str:
    from ..importer.transform import _ascii
    parts = re.split(r"[^A-Za-z0-9]+", _ascii(text or ""))
    name = "".join(p[:1].upper() + p[1:] for p in parts if p)
    if name[:1].isdigit():
        name = "K" + name
    return name[:64] or fallback


def _text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


class Start:
    """En beskrivning: verktygen, kontrollerna och projektet som skapas (högst ett)."""

    def __init__(self, ws: Workspace, organization, namespace: Namespace, classification: str | None, author: str,
                 instruction: str, tx_client: Callable[[], Any], org_projects: list[Project]):
        self.ws, self.organization, self.namespace = ws, organization, namespace
        self.classification, self.author, self.instruction = classification, author, instruction
        self.tx_client, self.own_projects = tx_client, org_projects
        self.created: Project | None = None
        self.model = MODEL
        self.effort = "medium"                 # organisationens ambitionsnivå (ai_access)
        self.claude: dict[str, Any] = {}       # vems Claude-konto anropen gick mot (ai_access.Use)
        self.tools_used: list[str] = []
        self.mcp_server: dict[str, Any] = {}
        self.verified: list[dict] = []
        from ..config import ServerConfig
        self.terminology_server = ServerConfig.from_env().base_url

    @property
    def base(self) -> str:
        return self.namespace.base_url.rstrip("/")

    # -- organisationens projekt -------------------------------------------------------------

    def projects(self) -> dict:
        out = []
        for p in self.own_projects:
            tpl = p.template
            item = {"titel": p.title, "typ": tpl.kind, "canonical": tpl.codesystem.url,
                    "beskrivning": (tpl.codesystem.description or "")[:200] or None}
            if tpl.mapping:
                item["mappning"] = f"{tpl.mapping.source_system} → {tpl.mapping.target_system}"
            if tpl.translation:
                item["översätter"] = tpl.translation.codesystem
            out.append({k: v for k, v in item.items() if v})
        return {"organisation": self.organization.name, "projekt": out}

    def _local_codes(self) -> dict[str, dict[str, str | None]]:
        """Organisationens egna kodverk (arbetskopian): canonical -> kod -> benämning."""
        out: dict[str, dict[str, str | None]] = {}
        for p in self.own_projects:
            tpl = p.template
            if tpl.kind != "codesystem":
                continue
            code_col, display_col = tpl.column(ColumnRole.CODE), tpl.column(ColumnRole.DISPLAY)
            if code_col is None:
                continue
            try:
                data = self.ws.data(p.id)
            except (KeyError, OSError):
                continue
            codes = {}
            for sheet in data.values():
                for row in sheet.rows:
                    code = _text(row.get(code_col.source_column))
                    if code:
                        codes[code] = _text(row.get(display_col.source_column)) if display_col else None
            out[tpl.codesystem.url] = codes
        return out

    async def _check_codes(self, wanted: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
        """Koder ur befintliga kodsystem: (system, kod) -> {result, display, version, message}."""
        local = self._local_codes()
        found: dict[tuple[str, str], dict] = {}
        remote = []
        for system, code in dict.fromkeys(wanted):
            if system in local:
                display = local[system].get(code)
                found[(system, code)] = {"result": code in local[system], "display": display,
                                         "message": None if code in local[system] else
                                         "finns inte i organisationens kodverk"}
            else:
                remote.append((system, code))
        if remote:
            async with self.tx_client() as client:
                for system, code in remote:
                    try:
                        found[(system, code)] = await client.validate_code(code, system=system)
                    except Exception as exc:  # noqa: BLE001 – tjänsten svarar inte: koden tas inte med
                        found[(system, code)] = {"result": False, "message": str(exc)}
        for (system, code), result in found.items():
            if result.get("result"):
                self.verified.append({"system": system, "code": code, "version": result.get("version"),
                                      "display": result.get("display")})
        return found

    async def _exists(self, resource_type: str, url: str) -> bool:
        if any(p.template.codesystem.url == url for p in self.own_projects):
            return True
        try:
            async with self.tx_client() as client:
                return await client.read_canonical(resource_type, url) is not None
        except Exception:  # noqa: BLE001 – kan vi inte kontrollera får releasen visa en krock
            return False

    def _meta(self, kind: str, title: str, name: str, description: str | None, purpose: str | None,
              language: str = "sv") -> CodeSystemMeta:
        if not _text(title):
            raise StartError("Ange en titel.")
        name = _name(name or title, {"CodeSystem": "Kodverk", "ValueSet": "Urval", "ConceptMap": "Mappning"}
                     .get(kind, "Projekt"))
        return CodeSystemMeta(url=f"{self.base}/{kind}/{name}", name=name, title=title.strip(), language=language,
                              description=_text(description), purpose=_text(purpose),
                              publisher=self.namespace.publisher or self.organization.name,
                              sources={"url": "namnrymd", "description": "beskrivning (AI)"})

    def _guard(self) -> None:
        if self.created is not None:
            raise StartError(f"Projektet {self.created.title} är redan skapat – ett projekt per beskrivning.")

    def _finish(self, project: Project, notes: list[str], resource_type: str) -> dict:
        project.organization = self.organization.id
        project.questions = [Question(text="Startat från en beskrivning med AI-stöd – granska innehållet innan "
                                           "release.")] + [Question(text=n) for n in notes]
        project.origin = self.origin(project, resource_type)
        self.ws.save(project, author=self.author, action="Startat från en beskrivning",
                     detail={"organisation": self.organization.id, "modell": self.model,
                             "beskrivning": self.instruction[:300]})
        self.created = project
        rows = sum(len(s.rows) for s in self.ws.data(project.id).values())
        return {"skapat": project.title, "projekt": project.id, "adress": f"/p/{project.id}", "rader": rows,
                "canonical": project.template.codesystem.url, "öppna_frågor": notes}

    def origin(self, project: Project, resource_type: str) -> dict:
        tools: dict[str, int] = {}
        for name in self.tools_used:
            tools[name] = tools.get(name, 0) + 1
        return {"kind": "beskrivning", "ai": True, "resourceType": resource_type, "id": project.template.codesystem.name,
                "url": project.template.codesystem.url, "version": project.template.codesystem.version,
                "model": self.model, "instruction": self.instruction,
                "instruction_sha256": hashlib.sha256(self.instruction.encode()).hexdigest(),
                "terminology_server": self.terminology_server, "mcp_server": self.mcp_server or None,
                "tools": tools, "verified": self.verified[:50], "source": SOURCE,
                "taken_in_by": self.author, "taken_in_at": now(), "organization": self.organization.id,
                "claude": self.claude or None}

    # -- skapa-verktygen -----------------------------------------------------------------------

    async def codesystem(self, title: str, name: str, concepts: list[dict], description: str | None = None,
                         purpose: str | None = None) -> dict:
        self._guard()
        meta = self._meta("CodeSystem", title, name, description, purpose)
        if not concepts:
            raise StartError("Kodverket har inga koder.")
        if len(concepts) > MAX_CONCEPTS:
            raise StartError(f"Högst {MAX_CONCEPTS} koder – läs in större kodverk från ett kalkylark.")
        if await self._exists("CodeSystem", meta.url):
            raise StartError(f"Det finns redan ett kodsystem med URL:en {meta.url}. Välj ett annat namn – eller "
                             "utgå från det befintliga.")
        rows, problems, seen = [], [], set()
        for n, c in enumerate(concepts, start=1):
            code, display = _text(c.get("code")), _text(c.get("display"))
            if not code or not display:
                problems.append(f"Kod {n}: kod och benämning krävs.")
                continue
            if code in seen:
                problems.append(f"Koden {code} förekommer två gånger.")
                continue
            seen.add(code)
            rows.append({"Kod": code, "Benämning": display, "Definition": _text(c.get("definition")),
                         "Överordnad": _text(c.get("parent"))})
        missing = {r["Överordnad"] for r in rows if r["Överordnad"]} - seen
        problems += [f"Den överordnade koden {p} finns inte i kodverket." for p in sorted(missing)]
        if problems:
            raise StartError(problems)
        hierarchy = any(r["Överordnad"] for r in rows)
        if hierarchy:
            meta.hierarchy_meaning = "is-a"
        spec = [("Kod", ColumnRole.CODE), ("Benämning", ColumnRole.DISPLAY), ("Definition", ColumnRole.DEFINITION)]
        if hierarchy:
            spec.append(("Överordnad", ColumnRole.PARENT))
        columns = [ColumnMapping(source_column=h, role=role, rationale="Startat från en beskrivning",
                                 ui=UiHints(label=h, order=i, editable=role != ColumnRole.CODE,
                                            widget="textarea" if role == ColumnRole.DEFINITION else "text"))
                   for i, (h, role) in enumerate(spec)]
        sheet = "Kodverk"
        tpl = ImportTemplate(kind="codesystem", codesystem=meta, source=SourceInfo(file=SOURCE, sheet=sheet),
                             columns=columns, namespace=self.namespace.key, classification=self.classification)
        headers = [h for h, _ in spec]
        data = {sheet: SheetData(headers=headers, rows=[{h: r[h] for h in headers} for r in rows])}
        project = Project(id=self.ws.new_id(meta.title), title=meta.title, template=tpl, source_file=SOURCE)
        self.ws.save(project, data, author=self.author, action="Kodverk startat från en beskrivning",
                     detail={"koder": len(rows)})
        return self._finish(project, [], "CodeSystem")

    async def valueset(self, title: str, name: str, concepts: list[dict], description: str | None = None,
                       purpose: str | None = None) -> dict:
        self._guard()
        meta = self._meta("ValueSet", title, name, description, purpose)
        wanted = [(str(c.get("system") or "").strip(), str(c.get("code") or "").strip()) for c in concepts]
        wanted = [(s, c) for s, c in wanted if s and c]
        if not wanted:
            raise StartError("Urvalet har inga koder (system och kod krävs för varje).")
        if len(wanted) > MAX_CONCEPTS:
            raise StartError(f"Högst {MAX_CONCEPTS} koder.")
        found = await self._check_codes(wanted)
        given = {(str(c.get("system")).strip(), str(c.get("code")).strip()): _text(c.get("display")) for c in concepts}
        notes = [f"{code} i {system} finns inte ({found[(system, code)].get('message') or 'okänd kod'}) – togs inte med."
                 for system, code in dict.fromkeys(wanted) if not found[(system, code)].get("result")]
        kept = [(s, c) for s, c in dict.fromkeys(wanted) if found[(s, c)].get("result")]
        if not kept:
            raise StartError(["Ingen av koderna finns i kodsystemen."] + notes)
        includes: dict[str, list[dict]] = {}
        for system, code in kept:
            includes.setdefault(system, []).append(
                {"code": code, "display": found[(system, code)].get("display") or given.get((system, code))})
        resource = {"resourceType": "ValueSet", "id": meta.name, "url": meta.url, "name": meta.name,
                    "title": meta.title, "version": meta.version, "status": "draft", "description": meta.description,
                    "purpose": meta.purpose,
                    "compose": {"include": [{"system": s, "concept": cs} for s, cs in includes.items()]}}
        project = ops._project_from_resource(self.ws, resource, meta.title, self.author, self.namespace,
                                             self.classification)
        project.template.codesystem.publisher = meta.publisher
        project.template.source.file = project.source_file = SOURCE
        return self._finish(project, notes, "ValueSet")

    async def conceptmap(self, title: str, name: str, source_system: str, target_system: str, rows: list[dict],
                         description: str | None = None, source_valueset: str | None = None) -> dict:
        self._guard()
        meta = self._meta("ConceptMap", title, name, description, None)
        source_system, target_system = str(source_system or "").strip(), str(target_system or "").strip()
        if not source_system or not target_system:
            raise StartError("Ange käll- och målkodsystem.")
        if not rows:
            raise StartError("Mappningen har inga rader.")
        if len(rows) > MAX_CONCEPTS:
            raise StartError(f"Högst {MAX_CONCEPTS} rader.")
        wanted = [(source_system, str(r.get("source_code") or "").strip()) for r in rows]
        wanted += [(target_system, str(r.get("target_code")).strip()) for r in rows if _text(r.get("target_code"))]
        found = await self._check_codes([w for w in wanted if w[1]])
        spec = MappingSpec(source_system=source_system, target_system=target_system,
                           source_valueset=_text(source_valueset), origin=SOURCE)
        tpl = conceptmap.template(meta, spec)
        col = {role: tpl.column(role).source_column for role in (
            ColumnRole.CODE, ColumnRole.MAP_SOURCE, ColumnRole.MAP_SOURCE_DISPLAY, ColumnRole.MAP_RELATION,
            ColumnRole.MAP_TARGET, ColumnRole.MAP_TARGET_DISPLAY, ColumnRole.COMMENT)}
        out, notes = [], []
        for r in rows:
            source = str(r.get("source_code") or "").strip()
            if not source or not found.get((source_system, source), {}).get("result"):
                notes.append(f"Källkoden {source or '(tom)'} finns inte i {source_system} – raden togs inte med.")
                continue
            row = {col[ColumnRole.CODE]: conceptmap.next_row_id(out, tpl), col[ColumnRole.MAP_SOURCE]: source,
                   col[ColumnRole.MAP_SOURCE_DISPLAY]: found[(source_system, source)].get("display")
                   or _text(r.get("source_display")),
                   col[ColumnRole.COMMENT]: _text(r.get("comment"))}
            target = _text(r.get("target_code"))
            try:
                relation = conceptmap.relation_key(r.get("relation")) if _text(r.get("relation")) else None
            except ValueError as exc:
                relation = None
                notes.append(f"{source}: {exc}")
            if target and not found.get((target_system, target), {}).get("result"):
                notes.append(f"{source}: målkoden {target} finns inte i {target_system} – raden behöver ett mål.")
                target, relation = None, None
            if target:
                row[col[ColumnRole.MAP_TARGET]] = target
                row[col[ColumnRole.MAP_TARGET_DISPLAY]] = found[(target_system, target)].get("display") \
                    or _text(r.get("target_display"))
            if relation:
                row[col[ColumnRole.MAP_RELATION]] = conceptmap.label(relation)
            problems = conceptmap.row_problems(tpl, row) if relation else []
            notes += [f"{source}: {p}" for p in problems]
            out.append(row)
        if not out:
            raise StartError(["Ingen av källkoderna finns i källkodsystemet."] + notes)
        project = ops.create_mapping_project(self.ws, meta.title, meta, spec, out, self.author, self.namespace,
                                             self.classification, source=SOURCE)
        return self._finish(project, notes, "ConceptMap")

    async def translation(self, title: str, codesystem: str, language: str, translations: list[dict],
                          description: str | None = None) -> dict:
        self._guard()
        codesystem, language = str(codesystem or "").strip(), str(language or "").strip()
        if not codesystem or not re.fullmatch(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})*", language):
            raise StartError("Ange kodsystemets canonical URL och ett språk (BCP-47, t.ex. sv).")
        try:
            async with self.tx_client() as client:
                if await client.read_canonical("CodeSystem", codesystem) is None:
                    raise StartError(f"Kodsystemet {codesystem} finns inte på terminologitjänsten.")
                codes = await ops.codesystem_codes(client, codesystem)
        except StartError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise StartError(f"Terminologitjänsten kunde inte nås: {exc}") from exc
        name = _name(f"{codesystem.rstrip('/').rsplit('/', 1)[-1]} {language}", "Oversattning")
        meta = self._meta("CodeSystem", title, name, description, None, language)
        known = {c["code"] for c in codes}
        given = {str(t.get("code") or "").strip(): _text(t.get("translation")) for t in translations}
        notes = [f"Koden {c} finns inte i {codesystem} – översättningen togs inte med." for c in given if c not in known]
        texts = {c: t for c, t in given.items() if c in known and t}
        spec = TranslationSpec(codesystem=codesystem, origin=SOURCE)
        tpl = supplement.template(meta, spec)
        project = ops.create_translation_project(self.ws, meta.title, meta, spec, supplement.rows(tpl, codes, texts),
                                                 self.author, self.namespace, self.classification, source=SOURCE)
        missing = len(known) - len(texts)
        if missing:
            notes.append(f"{missing} av {len(known)} koder saknar översättning.")
        return self._finish(project, notes, "CodeSystem")


async def execute(run: Start, history: list[dict], client, command: list[str],
                  on_event: Callable[[str, dict], Awaitable[None] | None]) -> list[dict]:
    """Kör beskrivningen till slut (eller till en fråga). Returnerar historiken för följdsvar."""
    from anthropic.lib.tools import beta_async_tool
    from anthropic.lib.tools.mcp import async_mcp_tool

    async def emit(kind: str, data: dict) -> None:
        result = on_event(kind, data)
        if inspect.isawaitable(result):
            await result

    def answer(result: dict) -> str:
        return json.dumps(result, ensure_ascii=False, default=str)

    @beta_async_tool(name="org_projects")
    async def org_projects() -> str:
        """Organisationens egna projekt (kodverk, urval, mappningar, översättningar) – titel, typ och canonical.
        Använd för att se om det som beskrivs redan finns."""
        return answer(run.projects())

    @beta_async_tool(name="create_codesystem")
    async def create_codesystem(title: str, name: str, concepts: list[dict], description: str | None = None,
                                purpose: str | None = None) -> str:
        """Skapa ett projekt för ett nytt, eget kodverk (CodeSystem).
        concepts: [{"code": kod, "display": benämning, "definition": definition, "parent": överordnad kod eller
        utelämnad}]. Svaret visar projektet som skapades, eller vad som måste rättas."""
        return answer(await run.codesystem(title, name, concepts, description, purpose))

    @beta_async_tool(name="create_valueset")
    async def create_valueset(title: str, name: str, concepts: list[dict], description: str | None = None,
                              purpose: str | None = None) -> str:
        """Skapa ett projekt för ett urval (ValueSet) av koder ur befintliga kodsystem.
        concepts: [{"system": kodsystemets canonical URL, "code": kod, "display": benämning}]. Koderna valideras;
        de som inte finns tas inte med och blir öppna frågor."""
        return answer(await run.valueset(title, name, concepts, description, purpose))

    @beta_async_tool(name="create_conceptmap")
    async def create_conceptmap(title: str, name: str, source_system: str, target_system: str, rows: list[dict],
                                description: str | None = None, source_valueset: str | None = None) -> str:
        """Skapa ett projekt för en mappning (ConceptMap) från ett kodsystem till ett annat.
        rows: [{"source_code": källkod, "source_display": källtext, "target_code": målkod eller utelämnad,
        "target_display": måltext, "relation": "likvärdig" | "målet är bredare" | "målet är smalare" |
        "närliggande" | "ingen motsvarighet", "comment": kommentar (krävs för smalare och närliggande)}].
        Ta med alla källkoder; lämna målet tomt där du är osäker. Koderna valideras."""
        return answer(await run.conceptmap(title, name, source_system, target_system, rows, description,
                                           source_valueset))

    @beta_async_tool(name="create_translation")
    async def create_translation(title: str, codesystem: str, language: str, translations: list[dict],
                                 description: str | None = None) -> str:
        """Skapa ett projekt för en översättning (CodeSystem-supplement) av ett befintligt kodsystem.
        language: BCP-47, t.ex. "sv". translations: [{"code": kod, "translation": översatt text}] – översätt från
        kodsystemets egen text (slå upp den). Koder utan översättning blir rader att fylla i."""
        return answer(await run.translation(title, codesystem, language, translations, description))

    try:
        async with assistant.mcp_session(command) as session:
            listed = await session.list_tools()
            tools = [async_mcp_tool(t, session) for t in listed.tools if t.name in assistant.MCP_TOOLS]
            if any(t.name == "server_info" for t in listed.tools):
                run.mcp_server = await assistant._server_info(session)
            tools += [org_projects, create_codesystem, create_valueset, create_conceptmap, create_translation]
            first = not history
            content = (f"Beskrivning: {run.instruction}" if first else run.instruction)
            messages = [*history, {"role": "user", "content": content}]
            system = SYSTEM.format(org=run.organization.name, base=run.base, max_concepts=MAX_CONCEPTS)
            runner = client.beta.messages.tool_runner(
                model=MODEL, max_tokens=20000, system=system, tools=tools, messages=messages,
                output_config={"effort": run.effort}, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                max_iterations=30)
            final = None
            async for message in runner:
                final = message
                run.model = getattr(message, "model", None) or run.model
                messages.append(message.to_param())
                names = {}
                for block in message.content:
                    if block.type == "text" and block.text.strip():
                        await emit("text", {"text": block.text})
                    elif block.type == "tool_use":
                        names[block.id] = block.name
                        run.tools_used.append(block.name)
                        await emit("tool_use", {"id": block.id, "name": block.name, "input": block.input})
                response = await runner.generate_tool_call_response()
                if response is not None:
                    messages.append(response)
                    for result in response["content"]:
                        await emit("tool_result", {"id": result.get("tool_use_id"),
                                                   "name": names.get(result.get("tool_use_id")),
                                                   "is_error": bool(result.get("is_error")),
                                                   "text": assistant._result_text(result)})
    except FileNotFoundError as exc:
        raise StartError(f"MCP-servern kunde inte startas ({' '.join(command)}). Installera term-mcp eller sätt "
                         "TERM_MCP_COMMAND.") from exc
    note = None
    if final is not None and final.stop_reason == "refusal":
        note = "Claude avböjde beskrivningen."
    elif final is not None and final.stop_reason == "max_tokens":
        note = "Svaret blev avkortat – beskriv ett mindre projekt, eller läs in ett kalkylark."
    created = {"id": run.created.id, "title": run.created.title} if run.created else None
    await emit("done", {"answer": "".join(b.text for b in final.content if b.type == "text") if final else "",
                        "note": note, "project": created})
    return messages
