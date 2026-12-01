# Inläsningstjänsten (`term-inlasning`)

En av tre fristående komponenter i [term-assistant](../README.md). Den läser in
kodverk och urval från Excel, CSV eller PDF en gång, mappar kolumnerna mot FHIR
med AI-stöd och gör resultatet till en **mall**. Mallen är sedan specifikationen
för en skräddarsydd administrationsvy där kodverket förvaltas vidare:
redaktionell kedja, releasekandidater och releaser, byte av vilken egenskap en
kolumn står för och nya kolumner.

Releaser publiceras som versionerade FHIR-paket (`.tgz`) till en paketkatalog
eller via FHIR-API. Tjänsten pratar inte med MCP-servern eller paketbyggaren.
Paketbyggaren läser paketkatalogen, och alla tre pratar med terminologitjänsten
via FHIR.

Designen beskrivs i [../docs/arkitektur.md](../docs/arkitektur.md).

## Kom igång

```bash
cd inlasning
pip install -e '.[dev,ai]'
pytest
```

### Administrationsvyn (webbapp)

```bash
term-inlasning admin --workspace ./arbetsyta
# öppna http://127.0.0.1:8000
```

0. **Starta från en beskrivning** (alternativ till inläsning): beskriv vad som behövs, så skapar
   Claude projektet – se *Starta ett projekt från en beskrivning* nedan.
1. **Ny inläsning**: ladda upp Excel, CSV eller PDF och välj **namnrymd** (canonical URL, OID-rot,
   utgivare) och **informationsklass**. Du ser bedömningen per flik (avvisad med tips,
   urval, familj, referenslista …) och ett mallförslag per kodverk eller urval.
2. **Skapa projekt**: raderna kopieras in, en gång. Textkataloger viks in som vanliga kolumner,
   och härledda kolumner (t.ex. `KV_X.KOD.RBK`) räknas fram i stället för att lagras.
3. **Underhåll**: tabellvyn och formuläret byggs från mallen, med kryss för användningskontext,
   rullistor, datum och överordnad kod. Varje ändring loggas med användarnamn.
4. **Kolumner**: byt vad en kolumn står för (egenskap, designation, kontext …) eller lägg till
   nya. Befintliga egenskaper från registret föreslås först. Raderna behöver inte migreras.
5. **Avveckling och ersättning**: ett begrepp avvecklas (inaktivt) i stället för att tas bort,
   valfritt med en ersättande kod och relation. Det ger egenskapen `replacedBy` och en
   ConceptMap (`<namn>_ERSATTNINGAR`) i releasen.
6. **Redaktionell kedja**: ändringar kan gå som förslag som en annan person granskar.
   AI-granskning (Claude) föreslår rättelser som alltid granskas av en annan person än den som startade den (fyra ögon) och sparas med proveniens.
7. **Releaser**: en releasekandidat (`X.Y.Z-rc.N`) byggs till FHIR. Den profilvalideras och
   kontrolleras mot namnrymden (URL-mönster, OID) och mot reglerna, där borttag av släppta koder
   spärras om policyn kräver det. Den jämförs också med senaste release. Godkännandet kräver
   fyra ögon. Releasen laddas ner som **FHIR-paket** (`.tgz`) eller publiceras till ett mål;
   målen spärras efter informationsklass.
8. **Urval**: "Kontrollera urvalet" flaggar inaktiva, okända och ersatta koder, med källor
   både i lokalt förvaltade kodverk och i terminologitjänsten (`$validate-code`, `$lookup`,
   `$translate`). Förslag på ersättare byts in med ett klick.

Projekten lagras som JSON i arbetsytan och går att versionshantera med git.
Inloggning och roller beskrivs i [Inloggning och behörighet](#inloggning-och-behörighet).

**Inställningar** (`<arbetsyta>/settings.json`, visas under *Inställningar*):

```json
{
  "namespaces": [{"key": "region", "label": "Regionens kodverk", "base_url": "https://terminologi.example.se/fhir",
                  "oid_root": "1.2.752.xxx.yy", "require_oid": true, "publisher": "Region X",
                  "package_prefix": "se.regionx.kodverk"}],
  "classifications": [{"key": "öppen", "label": "Öppen", "confidentiality": "U", "rank": 0},
                      {"key": "intern", "label": "Intern", "confidentiality": "N", "rank": 1},
                      {"key": "begränsad", "label": "Begränsad", "confidentiality": "R", "rank": 2}],
  "targets": [{"key": "ontoserver", "label": "Inläsning Ontoserver", "kind": "package-dir",
               "directory": "/srv/ontoserver/paket", "max_classification": "intern"},
              {"key": "publik", "label": "Publik testserver", "kind": "fhir-api",
               "base_url": "https://tx-nordics.fhir.org/fhir", "max_classification": "öppen"}],
  "editorial": {"review_manual_edits": true, "four_eyes_release": true, "block_rc_with_open_proposals": true}
}
```

| Miljövariabel | Betydelse |
|---|---|
| `FHIR_VERSION` | `R4` (standard) eller `R5` för hela lösningen: paketens `fhirVersions`, ConceptMap (`equivalence`/`relationship`), validering |
| `TX_BASE_URL`, `TX_TOKEN` | terminologitjänst för uppslag, kontroll av urval och API-publicering |
| `TX_PUBLISH=1` | slår på publicering via FHIR-API (paketmål kräver det inte) |
| `FHIR_VALIDATOR_JAR` | sökväg till HL7:s `validator_cli.jar`; används då vid "Validera paketet" och `term-inlasning validate-package` |
| `ANTHROPIC_API_KEY` | för AI-granskning (eller `ant auth login`) |

### Inloggning och behörighet

Verktyget har tre lägen (`auth.mode` i `settings.json`):

| Läge | Inloggning | Används till |
|---|---|---|
| `demo` (standard) | användarval i sidhuvudet (`TERM_DEV_USERS="anna,bertil"`), ingen riktig inloggning | demo, test, Codespaces med privata portar |
| `oidc` | OpenID Connect direkt mot organisationens IdP (Entra ID, Keycloak, Ineras IdP …) | drift |
| `proxy` | en inloggningsproxy framför verktyget (oauth2-proxy, Apache mod_auth_openidc, en API-gateway) skickar användare och grupper i huvuden | drift när det redan finns en sådan proxy |

**Roller.** Behörigheten styrs av fem roller som läggs ihop:

| Roll | Får |
|---|---|
| `läsare` | se projekt, releaser, förslag och logg, ladda ner paket |
| `redaktör` | läsa in, skapa och ändra projekt, skapa releasekandidater, ta in förslag från terminologitjänsten |
| `granskare` | godkänna eller avslå ändringsförslag och releasekandidater. Fyra ögon gäller fortfarande: man kan inte godkänna sitt eget |
| `publicerare` | publicera godkända releaser |
| `administratör` | hela verktyget: inställningar, organisationer och rolltilldelning |

En användare får rollerna från fyra källor:

1. **Grupper i IdP:n** via `auth.role_mapping`. Det är det enkla sättet i drift: lägg användaren
   i rätt grupp i katalogen, så följer behörigheten med, och den försvinner när personen slutar.
2. **Lokal tilldelning** under **Användare och roller** (kräver `administratör`). Där syns alla
   som loggat in, med grupper och de roller grupperna ger. Varje ändring loggas i
   `<arbetsyta>/behorighet.log.jsonl`; tilldelningarna sparas i `<arbetsyta>/roller.json`.
3. **`auth.default_roles`**, roller som alla inloggade får, till exempel `["läsare"]`.
4. **Organisationen** – arbetsroller som organisationsadministratören gett personen (se nedan).

I demoläget har en användare utan lokal tilldelning alla roller, så att demon fungerar
direkt. Tilldela en roll lokalt (t.ex. bara `läsare` till cecilia) för att visa hur
behörigheten begränsar.

**Exempel: OIDC mot Keycloak** (grupper i claim `groups`):

```json
"auth": {
  "mode": "oidc",
  "oidc": {"issuer": "https://login.example.org/realms/vard", "client_id": "term-admin",
           "roles_claim": "groups", "public_url": "https://kodverk.example.org"},
  "role_mapping": {"kodverk-lasare": ["läsare"],
                   "kodverk-redaktorer": ["läsare", "redaktör"],
                   "kodverk-granskare": ["läsare", "granskare"],
                   "kodverk-publicerare": ["läsare", "publicerare"],
                   "kodverk-administratorer": ["läsare", "administratör"]}
}
```

**Entra ID:** använd *app roles* i appregistreringen i stället för grupper (`"roles_claim":
"roles"`, issuer `https://login.microsoftonline.com/<tenant>/v2.0`). Då slipper man att
gruppclaimet ersätts med en länk när användaren är med i många grupper, och rollerna tilldelas
under *Enterprise applications → Users and groups*. `role_mapping` blir då till exempel
`{"Kodverk.Redaktor": ["läsare", "redaktör"]}`. `roles_claim` tar punktnotation, t.ex.
`realm_access.roles` för Keycloaks realmroller.

Hemligheter läses bara från miljövariabler, aldrig från `settings.json`:

| Variabel | Betydelse |
|---|---|
| `TERM_SESSION_SECRET` | signeringsnyckel för sessionscookien, minst 32 tecken (`python -c 'import secrets; print(secrets.token_urlsafe(48))'`) |
| `TERM_OIDC_CLIENT_SECRET` | klienthemligheten (utelämnas för en publik klient med PKCE) |
| `TERM_PROXY_SECRET` | delad hemlighet som proxyn skickar i `X-Proxy-Secret` |
| `TERM_PRODUCTION=1` | drift: demoläget och http-adresser vägras, verktyget startar inte med en osäker konfiguration |

**Säkerhet i drift:**

- Inloggningen följer OIDC authorization code-flödet med PKCE, `state` och `nonce`. ID-tokenet
  valideras mot IdP:ns nycklar (JWKS) med kontroll av signatur, utgivare, mottagare och
  giltighetstid. Bara asymmetriska algoritmer godtas, aldrig `none` eller HS256.
- Sessionen ligger i en signerad cookie (`HttpOnly`, `SameSite=Lax`, `Secure` med https) och
  gäller i `auth.session_minutes` (standard 480). Rollerna räknas om vid varje begäran, så en
  ändrad tilldelning gäller direkt. En ändrad gruppmedlemskap i IdP:n gäller vid nästa inloggning.
- Behörigheten kontrolleras på servern för varje rutt. Att knappar döljs i vyn är bara bekvämlighet.
- Formulär som skickas från en annan webbplats avvisas (Origin/Referer-kontroll). Sidorna får
  inte bäddas in i andra sidor (`X-Frame-Options`, `frame-ancestors`).
- I proxyläget godtas användarhuvudet bara från adresserna i `auth.trusted_proxies` (standard
  bara localhost) och, om `TERM_PROXY_SECRET` är satt, bara med rätt hemlighet. Verktyget ska
  då bara nås via proxyn. I demo- och OIDC-läget ignoreras sådana huvuden helt.
- Administratören kan inte ta bort sin egen lokala administratörsroll.
- Kör alltid bakom https i drift (TLS i proxyn eller lastbalanseraren) och sätt `public_url`.

**Prova lokalt** med en mockad IdP (Keycloak), se [`../mock-idp`](../mock-idp/README.md).

### Organisationer och ägarskap

Varje användare arbetar för en organisation, och varje projekt – kodverk, urval, mappning,
översättning – ägs av en organisation. Bara organisationens medlemmar ser och ändrar dess projekt;
för andra finns projektet inte (404). Verktygets `administratör` kan läsa alla projekt för support
men inte ändra dem.

Ägarskapet uttrycks med FHIR:s egna mekanismer:

| Mekanism | Vad |
|---|---|
| `Organization` | organisationen, med HSA-id (`urn:oid:1.2.752.29.4.19`) eller organisationsnummer (`urn:oid:2.5.4.97`) enligt HL7 Sveriges basprofil |
| `PractitionerRole` | att en användare arbetar för organisationen: `practitioner` (användarnamnet som identifierare i `user_identifier_system`), `organization`, och `code` med rollen i organisationen plus arbetsrollerna |
| `Provenance.agent.onBehalfOf` | i varje release: för vilken organisation personerna arbetat |
| `publisher` | resurserna ges ut av organisationen när namnrymden inte anger någon utgivare |
| canonical URL | namnrymder hör till en organisation (`namespaces[].organization`); bara den organisationens projekt får välja dem, och en release spärras om en resurs ligger i en annan organisations namnrymd |

Registret ligger i `<arbetsyta>/organisationer.json` som en FHIR-Bundle och kan hämtas under
**Organisationer** (hela) eller **min organisation** (den egna). Ändringar loggas i
`organisationer.log.jsonl`.

**Roller i organisationen:**

| Roll | Får |
|---|---|
| organisationsadministratör | lägga till och ta bort medlemmar i den egna organisationen och ge dem arbetsroller (`läsare`, `redaktör`, `granskare`, `publicerare` – aldrig `administratör`). Organisationen måste alltid ha minst en |
| användare | arbeta med organisationens projekt enligt sina arbetsroller |

Verktygets `administratör` skapar organisationer, utser den första organisationsadministratören
och kan flytta personer mellan organisationer. En person arbetar för en organisation i taget.

**Varifrån organisationen kommer:**

1. Ett lokalt medlemskap (`PractitionerRole` i registret) går först.
2. Annars en grupp i IdP:n via `auth.organization_mapping`, t.ex.
   `{"region-b-kodverk": {"organization": "region-b"}, "region-b-admin": {"organization": "region-b", "admin": true}}`.
3. Med `auth.default_membership: true` arbetar den som saknar båda för standardorganisationen
   (`default_organization`) som användare. Det passar när bara en organisation använder verktyget.
   Standard är av; då kommer den som saknar organisation inte åt några projekt.

I demoläget arbetar den som saknar medlemskap för standardorganisationen som
organisationsadministratör. Projekt och namnrymder som fanns före organisationerna hör till
standardorganisationen, som skapas automatiskt med namnet från första namnrymdens utgivare.

### Claude per organisation: vem betalar och ambitionsnivå

Varje organisation använder Claude med egna inloggningsuppgifter, så att förbrukningen hamnar i
organisationens egen Anthropic-workspace (med workspacens utgiftsgräns och hastighetsgränser) eller
i organisationens eget Anthropic-konto. Det gäller AI-assistenten, projektstarten, AI-granskningen
och AI-stödet vid inläsning.

| Inloggning | Hur | Lagras i verktyget |
|---|---|---|
| **Federation** (rekommenderas) | En kortlivad identitetstoken från driftmiljön växlas mot en åtkomsttoken via en federationsregel hos Anthropic. SDK:n förnyar den själv. | Bara id:n: Anthropic-konto, regel, workspace, ev. servicekonto och sökvägen till identitetstoken |
| **Nyckel** (reserv) | Nyckeln ligger i en hemlighetshanterare och når verktyget som `env:TERM_ANTHROPIC_…` eller `file:/run/secrets/…` | Bara referensen – nyckeln passerar aldrig webbgränssnittet, loggen eller arbetsytan |
| **Gemensam** | `ANTHROPIC_API_KEY` för hela verktyget | Används bara om `ai.shared_credentials` tillåter det: ja i demo och test, nej när `TERM_PRODUCTION=1` |

Verktygets administratör lägger upp uppgifterna under **Organisationer → Inloggning till Claude**
och kan **testa anslutningen** (federation växlar en token, en nyckel läser modellistan – inga
tokens förbrukas). Organisationsadministratören väljer **ambitionsnivå** (`output_config.effort`:
låg, medel, hög, mycket hög, högsta) och kan stänga av AI under **min organisation**, inom taket
`ai.max_effort`. Proveniensen anger för varje AI-bidrag vilken workspace och vilken ambitionsnivå som
användes. Ändringar loggas i `<arbetsyta>/ai.log.jsonl`; inställningarna ligger i `ai.json`.

**Driftsätta med federation:**

1. Skapa hos Anthropic en workspace per organisation och sätt dess utgiftsgräns och hastighetsgränser.
   En organisation som vill betala själv gör det i sitt eget Anthropic-konto.
2. Ge verktyget en identitetstoken per organisation, t.ex. ett projicerat Kubernetes-servicekontotoken
   per organisation (eget servicekonto, egen fil under `ai.identity_token_dir`) eller en token från
   organisationens egen IdP.
3. Registrera identitetsutfärdaren (issuer) hos Anthropic och skapa en federationsregel per organisation
   som matchar *just den organisationens* identitet, med `oauth_scope: workspace:inference`, rätt
   servicekonto och organisationens workspace. Regler och utfärdare kan skötas som kod via
   Anthropics Admin API.
4. Fyll i regelns id, Anthropic-kontots id, workspacen och identitetstokenens fil under
   **Organisationer** och testa anslutningen.

Säkerhet:

- Med en egen identitet per organisation är det Anthropic som hindrar att en organisations anrop
  debiteras en annan – inte bara verktygets kod. Bara verktygets administratör kan ändra uppgifterna,
  och identitetstoken och nyckelfiler måste ligga under `ai.identity_token_dir` resp. `ai.secret_dir`.
- Åtkomsttoken delas av alla anrop i processen och förnyas strax innan den går ut. Anthropic godtar
  som standard en identitetstoken med `jti` bara en gång, så identitetstoken måste ha roterats innan
  verktyget behöver en ny åtkomsttoken (eller startas om): låt regelns `token_lifetime_seconds` vara
  minst lika lång som identitetstokenens rotationsintervall.
- I drift används ingen gemensam nyckel som reserv: en organisation utan egna uppgifter kan inte
  använda Claude, så ingen annans konto debiteras av misstag. Verktyget varnar vid start om
  `ANTHROPIC_API_KEY` ligger kvar i miljön.

```json
"ai": {"default_effort": "medium", "max_effort": "high",
       "identity_token_dir": "/var/run/secrets/anthropic", "secret_dir": "/run/secrets"}
```

### Starta ett projekt från en beskrivning

**Nytt projekt** (`/ny`, kräver `redaktör`) är ett alternativ till att läsa in ett kalkylark.
Beskriv vad som behövs, till exempel *"Ett kodverk för typ av vårdkontakt: fysiskt besök,
telefon, video, chatt och hembesök, med definitioner"* eller *"Ett urval av civilstånd ur HL7 v3
för ett vårdregister"*. Claude arbetar med MCP-serverns läsande verktyg (samma som AI-assistenten
i projektet) och fem egna verktyg:

| Verktyg | Gör |
|---|---|
| `org_projects` | visar organisationens egna projekt, så att Claude ser vad som redan finns |
| `create_codesystem` | kodverk (CodeSystem) med nya, egna koder, definitioner och ev. hierarki |
| `create_valueset` | urval (ValueSet) av koder ur befintliga kodsystem |
| `create_conceptmap` | mappning (ConceptMap) från ett kodsystem till ett annat |
| `create_translation` | översättning (CodeSystem-supplement) av ett befintligt kodsystem |

- **Återanvänd först.** Claude letar först hos organisationen och på terminologitjänsten. Finns
  något som motsvarar beskrivningen föreslår Claude det i stället för att skapa nytt, och kan
  ställa en fråga innan projektet skapas. Dialogen fortsätter tills ett projekt har skapats.
- **Kontrollerat.** Koder ur befintliga kodsystem valideras mot terminologitjänsten (eller
  organisationens egna kodverk) innan projektet skapas. Okända koder tas inte med och blir öppna
  frågor i projektet. Ett nytt kodverk får inte krocka med en befintlig canonical URL.
- **Organisationens.** Projektet ägs av användarens organisation och hamnar under en av dess
  namnrymder. Högst 300 koder; större kodverk läses hellre in från ett kalkylark.
- **Proveniens.** Den första releasen får en Provenance där Claude (Device) är författare och
  personen registrerare, med beskrivningen (SHA-256), terminologitjänsten, verktygsanropen och de
  kontrollerade koderna som underlag. Därefter granskas och släpps projektet som vanligt.

### Mappningar (ConceptMap)

Ett mappningsprojekt har en rad per mappning: källkod, relation, målkod och kommentar. En källkod
kan ha flera mål.

- **Skapa:** **Ny mappning** utgår från en källa (ValueSet eller CodeSystem) och ett målkodsystem
  på terminologitjänsten, och lägger upp en rad per källkod. Ett utkast från MCP-servern kan
  också tas in via **Förslag och utkast**.
- **Redigera:** kodfälten söker i käll- eller målkodsystemet medan du skriver, och den valda
  kodens text fylls i.
- **Relationer:** likvärdig, målet är bredare, målet är smalare, närliggande och ingen
  motsvarighet. De blir `equivalence` i R4 och `relationship`/`noMap` i R5. "Målet är smalare"
  och "närliggande" kräver kommentar, och saknas den stoppas releasekandidaten.
- **Kontrollera mappningen:** kontrollerar käll- och målkoder mot terminologitjänsten (okända,
  inaktiva, avvikande text) och listar källkoder som saknar mappning.
- **Release:** redaktionell kedja, fyra ögon och paket fungerar som för andra projekt. Om ett
  utkast med samma id ligger på terminologitjänsten ersätts det vid publicering, och
  förslagstaggen tas bort.

### Översättningar (CodeSystem-supplement)

Ett översättningsprojekt har en rad per kod i kodsystemet som översätts: koden och
kodsystemets egen text, som är låsta, samt översättningen och en kommentar.

- **Skapa:** **Ny översättning** utgår från ett kodsystem på terminologitjänsten och ett språk
  (BCP-47, t.ex. `sv`), och lägger upp en rad per kod. Ett översättningsutkast från MCP-servern
  kan också tas in, och då får även oöversatta koder en rad.
- **Release:** blir ett CodeSystem-supplement i samma form som HL7 Sveriges språkpaket
  (`content = supplement`, `supplements`, `language`, översättningen som `display` och
  `designation`). Koder utan översättning tas inte med.
- **Kontrollera översättningen:** hittar koder som inte finns i kodsystemet och originaltexter
  som ändrats sedan översättningen, och räknar nya koder.
- **Hämta nya koder:** lägger till rader för koder som tillkommit i kodsystemet.
- **Status:** sidan visar hur många koder som är översatta.

### AI-assistenten i projektet

Fliken **AI-assistent** i ett projekt (kräver rollen redaktör) låter dig instruera Claude att
arbeta med projektet, till exempel:

- "Föreslå mål för de rader som saknar målkod." (mappning)
- "Granska relationerna och föreslå kommentarer där målet är smalare eller närliggande."
- "Översätt de koder som saknar översättning." (översättning)
- "Föreslå definitioner där de saknas." (kodverk)

Assistenten slår upp, söker (även med ECL i SNOMED CT) och validerar mot terminologitjänsten
genom MCP-servern. Varje steg visas medan det sker. Ändringarna läggs som **förslag** under
*Förslag* och granskas där innan något ändras. Fyra ögon gäller: förslagen godkänns av en annan
granskare än den som startade assistenten. Den som startade den kan bara avvisa dem. Nya målkoder kontrolleras mot
terminologitjänsten innan ett förslag sparas, och mappningsreglerna gäller som vid manuell
redigering.

Ett godkänt förslag från assistenten blir FHIR Provenance i releasens paket
(`other/provenance.json`). Modellen anges som författare och den som startade assistenten
som registrerare. Underlaget följer med: instruktionen, terminologitjänsten, kodsystemversioner
och verktygsanrop. Ett projekt som tagits in från ett utkast får också en Provenance för
utkastet i sin första release.

```bash
pip install -e '.[assistent]'               # anthropic[mcp] och markdown
pip install -e ../mcp-server                # MCP-servern (term-mcp), eller sätt TERM_MCP_COMMAND
export ANTHROPIC_API_KEY=…                  # som miljövariabel eller Codespaces-hemlighet
```

MCP-servern startas med `TX_BASE_URL` från administrationsverktyget, så att båda arbetar mot
samma terminologitjänst. `TX_SNOMED_EDITION` och eventuella OAuth-variabler följer med.

### Förslag och utkast

**Förslag och utkast** är startpunkten för urval, mappningar och översättningar som tagits fram
med AI-stöd:

- **Ta in fil:** en FHIR-Bundle (.json), en enskild resurs eller ett FHIR-paket (.tgz), till
  exempel utkasten som hämtas från terminologiassistenten. Filen visas med en rad per resurs,
  och urval (ValueSet), mappningar (ConceptMap) och översättningar (CodeSystem-supplement) tas
  in som projekt. Ett ECL-urval tas in som kodlista ur utkastets expansion. Paket läses i minnet
  med gränser för storlek och antal filer.
- **På terminologitjänsten:** utkast som ligger på terminologitjänsten med förslagstaggen
  `urn:term-assistant:arbetsflode#forslag` listas också och kan tas in.
- En resurs som redan har tagits in visas som "taget in", oavsett om den kom från en fil eller
  från tjänsten.

Publicering till terminologitjänsten kräver `TX_PUBLISH=1`.

### Terminologitjänst

`TX_BASE_URL` anger vilken terminologitjänst urvalskontrollen och API-publiceringen
går mot, t.ex. tx-nordics eller den mockade HAPI-servern (`../mock-tx`). MCP-servern
är en egen komponent: se [../mcp-server](../mcp-server/README.md).

### Inläsning från kommandoraden

```bash
python examples/make_examples.py          # syntetiska exempelfiler

# 0. Kvalitetsgrind: duger filen? (Excel, CSV eller PDF; exit 1 = avvisad)
term-inlasning assess examples/lista_utan_koder.pdf

# 1. Föreslå mallar för alla kodverk och urval i filen (plus Claude med --ai)
term-inlasning analyze examples/kodverk_familj.xlsx --base-url http://example.org/fhir -o mallar.json

# 2. Granska/redigera mallarna och bekräfta: registret lär sig rubrikerna
term-inlasning confirm mallar.json

# 3. Bygg FHIR-resurser (Bundle med CodeSystem/ValueSet, status draft)
term-inlasning build examples/kodverk_familj.xlsx --template mallar.json -o bundle.json
term-inlasning build examples/lab_urval.xlsx --template lab.json --validate   # koder mot TX_BASE_URL

# 4. Jämför versioner, med kontroll mot mallens releasepolicy
term-inlasning diff v1.json v2.json --template mallar.json
```

### Välj mål före inläsning

I förslaget väljer du för varje kolumn vad den står för, med exempelvärden
bredvid. Befintliga egenskaper står först i listan, följda av designationstyper,
värdemängdsroller och "ny egenskap". Valen sparas i egenskapsregistret, så att
samma rubrik gissas rätt nästa gång. Kryssa i "Låt Claude granska förslagen"
för att få en AI-granskning av tolkningarna innan du väljer.

Förvaltningskolumner (Status, Tillagd, Borttagetdatum, Ersätts av, Senast ändrad …)
har fasta mål under "Livscykel och förvaltning" och blir aldrig egna egenskaper.
I ett eget kodverk blir de FHIR:s standardegenskaper (`status`, `inactive`,
`effectiveDate`, `retirementDate`) och tillägget `codesystem-replacedby`. I ett
urval styr de vilka koder som ingår. Förslaget visar också kodverkets metadata
(utgivare, beskrivning, kontakt, OID, licens) med var i filen värdet hittades.
Se [arkitekturen](docs/arkitektur.md#livscykel-och-förvaltning-lifecyclepy).

### Typfall

| Fil | Bedömning | Resultat |
|---|---|---|
| `lista_utan_koder.pdf` – listor med bara benämningar | **avvisad** | Minimikraven (en kod per rad, benämning, rubrikrad, ett kodverk per flik) och specifika tips: tre separata listor, lämna Excel/CSV i stället för PDF |
| `lab_urval.xlsx` – NPU/SWE-koder i flera flikar | **godkänd med anmärkningar** | Flikarna känns igen som *urval* ur NPU och SWE-tillägg och blir ValueSet, ett per grupp ("Grupp"/"Kategori"). Den stora fliken blir referenslista. `NPU1059` flaggas som felskriven, med förslaget `NPU10599` från en annan flik där samma analys finns |
| `vardemangdsdefinition.xlsx` – kodsystem per rad, regel, inkludera, version, källa | **godkänd med anmärkningar** (URL för ICD-10-SE ska anges) | Värdemängdsdefinition. Kolumnerna blir `compose.include/exclude`, filter (`is-a`, ECL) och kommentarstillägg i stället för nya egenskaper. SNOMED-versioner blir utgåve-URI:er |
| `eget_kodverk.xlsx` – litet eget kodverk med "Om kodverket"-flik och förvaltningskolumner | **godkänd** | Metadata (namn, titel, version, utgivare, kontakt, beskrivning, syfte, licens, OID) hämtas ur fliken, med källa. Status, Tillagd, Borttagetdatum och Ersätts av blir standardegenskaper och `codesystem-replacedby`. Senast ändrad och Ändringsorsak stannar i arbetskopian. Inga nya egenskaper |
| `kodverk_familj.xlsx` – flikar med samma struktur | **godkänd** | En mall för hela familjen och ett CodeSystem per flik. Kryssen under "Används av" blir designations, och deras `use` pekar på ett genererat kontextkodverk. Text-ID:n som går att räkna fram ur koden blir `derived`. Katalogen ger OID och ägare, historiken ger version, och regeln "koder får inte tas bort" blir releasepolicy. Textkatalogen ger designations med textroller (RBK/HLP) |

Exempel på utdata från `analyze` för ett enkelt kodverk (`examples/vardkontaktorsak.xlsx`):

```
Kod                → code
Benämning          → display
Beskrivning        → definition
Överordnad kod     → parent          (värdena finns i kodkolumnen)
Benämning (en)     → designation     language=en
Synonymer          → designation     SNOMED 900000000000013009 (synonym)
Giltig fr.o.m.     → lifecycle       effectiveDate   (fast mål, ingen egen egenskap)
Inaktiv            → lifecycle       inactive
Anmärkning         → property        comment
Sorteringsordning  → property (NY)   sorteringsordning  ? fråga till terminologen
Ansvarig enhet     → property (NY)   ansvarigEnhet      ? fråga till terminologen
Tom                → ignore
```

Efter `confirm` mappas *Sorteringsordning* och *Ansvarig enhet* automatiskt i nästa
ark med samma rubriker. Det är så registret konvergerar.

## Struktur

```
src/term_inlasning/
  config.py              terminologitjänst (TX_BASE_URL m.fl.) och FHIR-version
  fhir/client.py         FHIR-terminologiklient (egen kopia – komponenten är fristående)
  cli.py                 kommandorad (term-inlasning)
  importer/
    workbook.py          Excel/CSV: rubrikrad, nyckel–värde-huvud, grupprubriker, fotnoter
    pdf.py               PDF-utskrifter av kalkylark (kolumner ur ordpositioner)
    assess.py            kvalitetsgrind: bladtyper, utfall, tips, familjer, relationer, katalog
    external.py          igenkänning av NPU, SWE, SNOMED CT, LOINC, ATC, ICD-10, KVÅ
    plan.py              importplan för hela arbetsboken (en mall per familj/urval)
    lifecycle.py         regler för förvaltningskolumner (status, tillagd, borttagen, ersätts av …)
    metadata.py          metadata om kodverket: var den hittas, när den krävs
    profiling.py         kolumnprofiler (typ, unikhet, kardinalitet, hierarki, kryss)
    registry.py          egenskapsregistret: alias, inlärning, sammanslagning
    suggest.py           heuristiska förslag -> mall
    ai.py                granskning av förslaget med Claude (strukturerad output)
    mapping.py           mallen = inläsningsspec + spec för administrationsvyn
    transform.py         mall + rader -> FHIR CodeSystem
    subset.py            urval -> ValueSet, validering av koder mot tjänsten
    build.py             alla resurser för en mall (familj, genererade kodverk, textkatalog)
    release.py           releasekandidat, release, diff, releasepolicy
  admin/
    app.py               webbappen (Starlette + Jinja2, serverrenderad)
    orgs.py              organisationer och medlemskap (FHIR Organization, PractitionerRole)
    ai_access.py         Claude per organisation: federation, nyckelreferens, ambitionsnivå
    start.py             starta ett projekt från en beskrivning (Claude + MCP)
    ops.py               projekt, celler, kolumnändringar, avveckling, releaser
    store.py             arbetsyta på disk (JSON) och ändringslogg
    templates/, static/  sidor och stil
```
