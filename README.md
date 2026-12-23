# TempeSense

**Autonomous Civic Intelligence & Multi-Tool ArcGIS Agent for the City of Tempe**  
*ASU CSE 598: Agentic AI Capstone Project*

---

## Overview

**TempeSense** is an autonomous ReAct (Reasoning + Acting) agent that translates natural language inquiries from residents into grounded, schema-validated queries against live City of Tempe public ArcGIS REST APIs.

Modern municipal open-data portals are partitioned across disparate services with masked columns, spatial codes, and complex SQL parameters. TempeSense bridges this gap using:
- **Dynamic Intent Routing**: Autonomously classifies user inquiries and selects the matching municipal dataset from an extensible Tool Registry.
- **Query Contract Guardrails**: Every ArcGIS query — the initial extraction, the guardrail correction, the repair after a query error, and the zero-result relaxation — passes one validation boundary before dispatch. It checks the filter against a supported grammar, every output and sort field against per-tool allowlists, and the record count. `Latitude`, `Longitude`, `XCoordinate`, and `YCoordinate` are never requested or returned.
- **Bounded Error Recovery**: At most one guardrail correction, one repair after a query error, and one zero-result relaxation, all within a shared per-run budget of LLM calls, ArcGIS requests, and a deadline for starting requests (see [Run Budget](#run-budget)). Upstream failures (5xx and other non-400 HTTP errors, network errors, malformed responses) end the run without an LLM repair.
- **Reported Outcomes**: Every run reports what happened (`success`, `no_results`, `query_rejected`, `query_failed`, `upstream_error`, `llm_unavailable`, `budget_exhausted`, `unsupported_date`, `unsupported_question`, or `outside_coverage`) together with its LLM and ArcGIS call counts.
- **Dates and Source Coverage**: "today", "yesterday", "this weekend", and explicit date ranges become validated date predicates in Phoenix time, and dated answers say whether coverage for the requested days is confirmed (see [Dates and Coverage](#dates-and-coverage)).
- **Exact Counts and Grounded Answers**: "How many …" questions get the source's own server-side count instead of a listing, and every answer is rendered from the validated request and the ArcGIS response, citing the layer, filter, dates, and returned record IDs, with no extra LLM call (see [Counts and Answers](#counts-and-answers)).
- **Zero-Authentication Public REST Connectivity**: Fetches authentic feature attributes directly from official City of Tempe ArcGIS FeatureServers.

---

## Supported Municipal Services

| Tool Identifier | Municipal Domain | Public ArcGIS Endpoint | Key Query Fields |
| :--- | :--- | :--- | :--- |
| `query_tempe_general_offenses` | **Public Safety & Police Reports** | [General_Offenses FeatureServer/0](https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/General_Offenses_(Open_Data)/FeatureServer/0/query) | `PlaceName`, `ObfuscatedAddress`, `CharacterArea`, `OffenseCustom`, `PostalCode` |
| `query_tempe_street_closures` | **Traffic & Active Barricades** | [traffic_control_restrictions FeatureServer/0](https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/traffic_control_restrictions/FeatureServer/0/query) | `StreetLocation`, `LocationFrom`, `LocationTo`, `RestrictionType`, `WorkType`, `PermitStatus` |
| `query_tempe_building_permits` | **Permits Issued by Building Safety** | [building_permits FeatureServer/0](https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/building_permits/FeatureServer/0/query) | `OriginalAddress1`, `Type`, `PermitTypeDesc`, `StatusCurrent`, `OriginalZip` |

---

## Architecture

```
                  +-------------------------------------------------+
                  |            Natural Language Inquiry             |
                  | "Is University Dr closed for construction?"     |
                  +-------------------------------------------------+
                                           |
                                           v
+-----------------------------------------------------------------------------------+
| TEMPESENSE REACT ENGINE                                                           |
|                                                                                   |
|  [Stage 1: Intent Routing]                                                        |
|  - Evaluates query against Tool Registry descriptions                             |
|  - Maps intent to target service (e.g., query_tempe_street_closures)              |
|                                                                                   |
|  [Stage 2: Schema Reasoning & Validation]                                         |
|  - Reasons over candidate fields (corridors, cross streets, work types)           |
|  - Pydantic v2 argument validation (bounded record counts)                        |
|  - Query Contract: filter grammar, output/sort field allowlists, one correction   |
|                                                                                   |
|  [Stage 3: Acting & Autonomous Exploration]                                       |
|  - Dispatches only validated requests, within the shared per-run budget           |
|  - One repair after a query error; upstream failures stop the run                 |
|  - One validated relaxation if zero records return                                |
|                                                                                   |
|  [Stage 4: Ingestion & Presentation]                                              |
|  - Keeps only the requested feature attributes                                    |
|  - Formats records in a domain-tailored tabular console view                      |
|  - Reports the run outcome with LLM and ArcGIS call counts                        |
+-----------------------------------------------------------------------------------+
                                           |
                                           v
                  +-------------------------------------------------+
                  |         City of Tempe ArcGIS REST API           |
                  |         Feature records or a reported failure   |
                  +-------------------------------------------------+
```

---

## Quickstart

### 1. Prerequisites
- Python 3.10 or higher

### 2. Installation

```bash
# Clone repository
git clone https://github.com/siddanagoudampatil/TempeSense.git
cd TempeSense

# Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt
```

### 3. Try It Without Credentials

Everything below runs offline, with no API key, LLM, or network access:

```bash
python3 demo_offline.py                    # outcomes and call counts for three scripted runs
python3 -m webapp --demo                   # chat UI on synthetic data: http://127.0.0.1:8000
python3 -m evaluation replay               # re-score the saved evaluation offline
python3 -m evaluation intents --model none # the chat's interpretation cases, rules only
TEMPESENSE_BLOCK_NETWORK=1 pytest -q       # full offline suite
```

### 4. Environment Configuration (Live Queries)

A model key is only needed to ask live questions or to evaluate a real model. Copy the example environment file and configure your LLM provider:

```bash
cp .env.example .env
```

TempeSense is provider-agnostic and works with any OpenAI-compatible API:

```ini
# Example: Google Gemini via OpenAI-compatible endpoint
OPENAI_API_KEY=your_api_key_here
OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
OPENAI_MODEL=gemini-3.1-flash-lite

# Example: ASU Research Computing
# OPENAI_BASE_URL=https://openai.rc.asu.edu/v1
# OPENAI_MODEL=llama4-scout-17b
```

---

## Usage

### Run Natural Language Inquiries

The agent dynamically identifies intent and routes to the appropriate municipal dataset:

```bash
# Public Safety Inquiry -> routes to General Offenses
python3 run_municipal_agent.py --query "Retrieve the five most recent general offenses reported in the downtown sector."

# Traffic & Construction Inquiry -> routes to Active Street Closures
python3 run_municipal_agent.py --query "Is University Dr closed for construction this weekend?"

# Authorized work at an address or on a street -> routes to Building Permits
python3 run_municipal_agent.py --query "What demolition permits were issued on Mill Ave?"

# Bypass routing by specifying an explicit tool
python3 run_municipal_agent.py --query "Show active work on Mill Ave" --tool query_tempe_street_closures
```

Each run prints an `[ANSWER]` section when ArcGIS answered, then a `[RUN OUTCOME]` section. When the original query returns no records and the relaxed query finds some, the output says so, lists each changed argument (for example `where: old -> new`), and labels the records as broader results. The CLI exits with `0` for `success` or `no_results`, `1` for any other outcome (including `outside_coverage`, `unsupported_date`, and `unsupported_question`), and `2` when the LLM is not configured.

### Chat UI

A local browser chat UI, served by FastAPI, asks the same agent as the CLI. The CLI is unchanged.

```bash
pip install -r requirements.txt     # adds fastapi, uvicorn and httpx
python3 -m webapp --demo            # credential-free demo: synthetic data, no model
python3 -m webapp                   # live: City of Tempe ArcGIS and the model in .env
python3 -m webapp --demo --port 8765
```

Open http://127.0.0.1:8000. The server listens on 127.0.0.1 only. The model key stays in the server's environment: the page talks only to `/api/chat`, `/api/reset` and `/api/info`, and no response carries the key. Each answer shows the grounded answer text, the source layer, the validated filter, the requested dates and how they were matched, the record IDs, the count for count questions, the LLM and ArcGIS call counts, and any coverage or broader-results caveat. Below that is a table of the returned fields. Dates in the table are Phoenix time for offenses and closures, and the calendar day for permits.

**Demo mode** runs the real agent with the evaluation's synthetic ArcGIS server, a fixed clock (Wednesday 2026-12-16, so "this weekend" is 2026-12-19 to 2026-12-20), and label-derived replies in place of a model, like the evaluation's oracle. It needs no credentials. What it answers:

- The example questions in `webapp/demo_examples.json` and every labeled evaluation question, also after a leading greeting: "Hi, show closures on University Drive this weekend." runs the same synthetic query as the example.
- Everything the rules decide without a model: greetings, thanks, "What can you do?", requests to use another API or URL, questions about people the sources do not record, grouped counts, real-time crew questions, and count, date and category follow-ups.
- A Tempe question without a synthetic example ("Show thefts on Rural Road.") gets the list of examples. Wording that only a model could interpret ("Who won the World Cup?", "Mill Ave") gets a short scope reply naming the three sources. Neither sends anything to ArcGIS.

**The two-turn example:**

1. "Show closures on University Drive this weekend." lists 2 closures (SYN-TCP-102, SYN-TCP-101) for 2026-12-19 to 2026-12-20, with 2 LLM calls and 2 ArcGIS requests (layer metadata, then the listing).
2. "How many are there?" reports "City of Tempe Active Street Closures & Barricades reports 2 matching records. Filter: StreetLocation LIKE '%UNIVERSITY%'. Dates: this weekend (2026-12-19 to 2026-12-20), Phoenix time. …", with **0 LLM calls**. The count request goes to the same layer with the same `where`, `returnCountOnly=true`, and no `outFields`, `orderByFields` or `resultRecordCount`.

**The ASU multi-turn example** (demo mode, which answers it from the evaluation's synthetic offenses):

| You ask | What runs | Answer |
| :--- | :--- | :--- |
| "Any offenses near ASU?" | Routed and extracted by the model (2 LLM calls): `CharacterArea LIKE '%ASU%'` | The 5 most recent ASU-area offenses |
| "yesterday?" | Same layer and filter, dates set to yesterday (2026-12-15); 0 LLM calls | SYN-OFF-1003, with the date and the unconfirmed-coverage caveat |
| "today?" | The window is replaced, not added to: today (2026-12-16) only | SYN-OFF-1014, SYN-OFF-1001 |
| "only thefts" | `(CharacterArea LIKE '%ASU%') AND OffenseCustom LIKE '%THEFT%'`, still today | SYN-OFF-1001 |
| "How many are there?" | A `returnCountOnly` request with the same `where`; 0 LLM calls | 1 |

Against the live layers, "yesterday?" after "any offenses near ASU?" sends the same ASU filter with `OccurrenceDatetime >= TIMESTAMP '<yesterday> 07:00:00' AND OccurrenceDatetime < TIMESTAMP '<today> 07:00:00'`: Phoenix midnight is 07:00 UTC all year.

**How a message is read** (`intents.py`): before any routing or ArcGIS request, each message gets one of five intents.

| Intent | Examples | Decided by | What happens |
| :--- | :--- | :--- | :--- |
| Conversation | "Hi", "Thanks", "What can you do?" | Rules | A predefined reply; 0 LLM calls, 0 ArcGIS requests |
| Data question | "Any offenses near ASU?", "Hi, show closures on Mill Ave", "Show recent offenses across Tempe" | Rules when a source's topic words appear; otherwise the model | The agent routes and answers it as before; a leading greeting is dropped first |
| Follow-up | "yesterday?", "only thefts", "narrow it to car break-ins", "how many of those?" | Rules for counts, dates and categories; otherwise the model | The previous query with one change (below) |
| Ambiguous | "Mill Ave", "anything going on near campus?" | The model | A focused question back; nothing is sent |
| Out of scope | "Who won the World Cup?", "Use a weather API …", "Who committed the burglary on Apache?" | Rules for other APIs, URLs and people; otherwise the model | A predefined scope or limitation reply with an example; nothing is sent |

- **The model only classifies.** When the rules cannot decide, the model gets one call and must answer with a JSON intent (`data` with a registered source name, `follow_up` with `count`, `dates` or `narrow`, `ambiguous`, `unanswerable`, `out_of_scope` or `conversation`). Each field is validated. Malformed JSON, an unknown intent, an unregistered source (a URL included), or a `dates` follow-up without a supported date in the message becomes the fixed clarifying question, never a query and never a default offenses listing. The model's own clarifying question is shown only if it is one short question; every other reply is predefined. Dates always come from the date rules.
- **Only registered layers are reached.** The endpoint comes from the tool registry, never from user text or model output, and `ArcGISClient` refuses any request to a URL outside `ToolRegistry.registered_urls()` (each layer's query URL and its metadata URL) before sending it.
- **Record text is data.** Answers are rendered from the returned records, counts and coverage metadata by the deterministic renderer, the page shows record values as text, and no returned record text is put into a model prompt: follow-up prompts carry only the validated filter.
- **Replies keep the context.** Greetings, thanks, scope replies and clarifications leave the previous answer's context in place, so "Show closures on University Drive this weekend." → "Thanks" → "Who won the World Cup?" → "How many are there?" still counts the closures.

**How follow-ups work** (`conversation.py`):

- After each new question, the session keeps one context: the answer's validated source, filter, resolved date window and mode (listing or count), if the question was answered (`success` or `no_results`). The filter is kept without the date predicate, so a new date replaces the old window instead of being ANDed onto it. A listing also keeps its fields, sort and record limit.
- Supported follow-ups, all run through `MunicipalAgent.run_follow_up` and the same validated request builders (`build_query_request`, `build_count_request`):

  | Follow-up | Examples | Model call? |
  | :--- | :--- | :--- |
  | Count | "How many are there?", "How many of them?", "Count them", "What's the total?" | No |
  | Dates | "yesterday?", "what about today?", "and for 2026-12-14?", "how many yesterday?" (also switches to a count) | No |
  | Offense category | "only thefts", "just the burglaries", "shoplifting only", "only car break-ins"; General Offenses only | No |
  | Other narrowing | "only the ones at homes", "just those near Mill Ave" | One: the model proposes one condition, which is validated before dispatch |

- Dates come only from the date rules above, resolved by the server's Phoenix clock when the follow-up is asked. A count of an earlier answer keeps that answer's days even if the clock has moved on. Offense categories use the same `OffenseCustom` labels as the extraction prompt (see [Offense Categories](#offense-categories)), with specific categories matched first, so "car break-ins" is not read as every theft.
- A category needs a cue such as "only" or "just"; without one, "How many thefts?" or "thefts yesterday?" is a new question about all of Tempe. Any message that names its own subject, such as "How many closures are on Mill Ave?", is a new question: it is routed and answered normally and replaces the context.
- An edited listing that finds nothing reports `no_results` without relaxation, since broader records would answer a different question. A count follow-up leaves the context unchanged; an edit replaces it with the edited query.
- The app asks a clarifying question and sends nothing to ArcGIS when there is no earlier answer, when the previous answer showed broader results, when a date is unsupported, when a category does not apply to the current source ("only thefts" after a closures answer), or when an edit would constrain a field the filter already uses ("only burglaries" after "only thefts": add or replace is a guess). A model-proposed condition is refused the same way if it uses a field outside the tool's allowlist (including the restricted location fields), touches a date field, or the model answers that the message is unclear. In every case the last valid context is kept.
- Sessions are isolated by a random ID that the page keeps in memory for the tab. The server keeps at most 200 sessions in memory, dropping the least recently used, and keeps nothing on disk. **Reset conversation** clears the session's context.

This was checked in Google Chrome (headless, driven by Playwright) against the demo: both turns, the broader-results clarification, switching to permits and counting them, reset, the real-time crew refusal, a second tab without context, and no console errors. A second Chrome check covered the interpretation step: "Hi", "Who won the World Cup?" and "Use a weather API …" render as plain replies with no record table; "Hi, show closures on University Drive this weekend." lists the same 2 closures as the example; the ASU conversation with "Thanks" before the count shows a "Follow-up" line on each edit and on the count; and Reset clears the page and the context, so "How many are there?" and "yesterday?" then get clarifications. The same two turns were run once in live mode through the web endpoint. The live layer had no University Drive closures for 2026-12-26 to 2026-12-27, so the first turn returned `no_results` and the follow-up reported 0 with 0 LLM calls.

Not in scope: deployment, accounts and persistent chat history. Follow-ups narrow or re-date the previous answer; they do not switch datasets, replace an area or category already in the filter, or widen a filter.

### Query Contract

`build_query_request` in `run_municipal_agent.py` is the only way a query reaches ArcGIS. A query that breaks the contract is never sent.

- **Filter (`where`)**: `1=1`, or predicates on allowed fields combined with `AND`, `OR`, `NOT`, and parentheses. Supported predicates are `=`, `<>` (`!=` is rewritten), `<`, `<=`, `>`, `>=`, `[NOT] LIKE 'pattern'`, `[NOT] IN (...)`, `[NOT] BETWEEN x AND y`, and `IS [NOT] NULL`. Literals are single-quoted strings (`''` escapes a quote), numbers, or `TIMESTAMP 'YYYY-MM-DD HH:MM:SS'` (UTC, like the layers' date fields). Functions, subqueries, comments, semicolons, double quotes, arithmetic, and field-to-field comparisons are rejected. The validated clause is re-rendered with canonical field names before it is sent.
- **Output fields (`out_fields`)**: A comma-separated string or a JSON array of field names; both go through the same checks. Every field must be in the tool's `output_fields` allowlist, duplicates are dropped, and array entries must be strings (an entry is one field name, so `"A,B"` inside an array is rejected). `*` on its own expands to that allowlist, so it never requests the restricted location fields, and response attributes outside the requested fields are dropped.
- **Record IDs**: every listing projects the layer's record ID (`PrimaryKey` for General Offenses, `PermitNumber` for Street Closures, `PermitNum` for Building Permits), added if the model leaves it out. This applies to the initial request, the correction, the repair and the relaxation, because they all pass this boundary. If ArcGIS returns a listed record whose ID is missing or blank, the run ends as `upstream_error` ("missing PermitNumber for 1 of 3 record(s), so they cannot be cited") instead of listing records it cannot cite. Count requests send no fields and are unchanged.
- **Sort (`order_by_fields`)**: Up to three `Field [ASC|DESC]` items, each in the tool's `sortable_fields`. An omitted or empty sort still defaults to `OBJECTID DESC`. A sort on any other field is no longer silently replaced with `OBJECTID DESC`: it is rejected like any other contract violation and enters the correction path. In the initial extraction the LLM gets one guardrail correction before anything is sent. In a repair the run ends as `query_rejected`, and in a relaxation the original empty result is kept.
- **Record count**: 1–50.
- **Dates**: when the question names dates, the tool's date predicate is ANDed onto the filter and the combined clause is validated again. The LLM's filter may not reference the tool's date fields in that case, so no attempt (correction, repair, or relaxation) can drop or change the requested dates.

### Offense Categories

The General Offenses extraction prompt maps a few everyday phrases to the layer's own `OffenseCustom` labels. The labels were checked against the synthetic fixtures and the live layer's distinct category values:

| Phrase | Filter | Labels it matches |
|---|---|---|
| Car break-ins, theft from a car | `(OffenseCustom LIKE '%FROM MOTOR VEHICLE%' OR OffenseCustom LIKE '%FROM VEHICLE%')` | `THEFT FROM MOTOR VEHICLE`, `[23F] THEFT/BURGLARY FROM VEHICLE`, `BURGLARY FROM VEHICLE` |
| Stolen cars, vehicle theft | `OffenseCustom LIKE '%MOTOR VEHICLE THEFT%'` | `[240] MOTOR VEHICLE THEFT` (not thefts *from* vehicles) |
| Shoplifting | `OffenseCustom LIKE '%SHOPLIFT%'` | `[23C] SHOPLIFTING`, which does not contain "THEFT" |
| Theft in general | `OffenseCustom LIKE '%THEFT%'` | Every label containing "THEFT" |

This is prompt guidance only: the model's filter still passes the query contract before anything is sent.

### Building Permits

M7 adds one Tempe Open Data source, **Permits Issued by Building Safety** ([catalog page](https://data.tempe.gov/datasets/55b38626464d48cb94e81cb8227d6fde), [layer metadata](https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/building_permits/FeatureServer/0?f=json), CC-BY-4.0). The catalog describes it as permits extracted from the City's Accela Civic Platform, transformed to the Building and Land Data Specification (BLDS), and published weekly by hand.

**Why this layer:** it answers a question the other two cannot: *what work the city authorized* at an address or on a street, of what kind, with what status and when it was issued. Street Closures answers *whether a road or lane is actually closed or restricted, and when*. The two often mention the same road, so routing keeps them apart:

| Question | Tool |
|---|---|
| "Is there a permit for construction work on Mill Ave?", "What demolition permits were issued on Mill Ave?" | Building Permits |
| "Is Mill Ave closed for construction?", "Are lanes blocked on University Drive this weekend?" | Street Closures |

The routing prompt sends closed, blocked or restricted roads, barricades and detours to Street Closures even when construction is mentioned, and so are questions about where work is happening now or is under way, because restrictions are dated. Permitted, approved or authorized work goes to Building Permits. The keyword fallback, used only when the routing call fails or names no known tool, checks closure words first (`closed`, `closure`, `lane`, `barricade`, `detour`, …), then permit words (`permit`, `demolition`, `remodel`, `building safety`, `approv…`, `authoriz…`, `sign off`), then bare `construction` (Street Closures). So "What did Building Safety approve on 2026-12-15?" reaches Building Permits even when the routing reply is malformed, and "Is Mill Ave closed for the approved demolition?" stays with Street Closures.

**Authorized work is not work under way.** Three kinds of question are kept apart:

| Question | What answers it |
|---|---|
| What work was authorized? ("What has Building Safety approved on Rural Road?") | Building Permits. Every permits answer ends: "A permit records work the city authorized; it does not show whether work is under way or where crews are now." |
| Is a road or lane restricted, and when? ("Are crews blocking lanes on Mill Ave right now?") | Street Closures: scheduled restrictions with their dates. A question that names a closure, blocked lane, barricade, detour or restriction goes here even when it mentions crews. |
| Where are crews working at this moment? ("Where are city crews working right now?", "Are road crews on site on Mill Ave at the moment?") | No layer. A question with a crew word (`crew`, `worker`, `workmen`) and a presence word (`right now`, `currently`, `at the moment`, `as we speak`, `real time`, `on site`), and no restriction word, ends as `unsupported_question` before routing, with no LLM call or ArcGIS request. The message explains that closures are scheduled restrictions and permits are authorizations, and suggests a question either layer can answer. |

**What was verified against the live layer** (read-only, 2026-12-23):

- **Record ID:** `PermitNum` is unique and never blank across all 21,062 records. Listings always project it.
- **Server-side filtering and counts:** `Query` capability, JSON, advanced queries with `orderByFields`, `maxRecordCount` 2000, and `returnCountOnly` work. Invalid fields return an ArcGIS 400, which takes the existing repair path.
- **Dates:** `IssuedDateDtm` is a calendar day with no time zone, stored as midnight UTC (in a sample of the latest 2,000 rows, 1,990 are exactly 00:00 UTC, and each of the 2,000 has a UTC date that matches its text `IssuedDate`). A Phoenix-time window would shift each day by seven hours, so this tool uses a `CalendarDateFilter` that matches whole UTC calendar days: "from 2026-12-08 to 2026-12-12" becomes `IssuedDateDtm >= TIMESTAMP '2026-12-08 00:00:00' AND IssuedDateDtm < TIMESTAMP '2026-12-13 00:00:00'`. "Today" and "this weekend" are still resolved on the Phoenix calendar. Date questions mean the **issue date**, and dated answers say "by issue date" rather than "Phoenix time". The issue date is never null in the live layer.
- **Coverage:** the layer is not time-enabled, so it reports no time span, and the catalog publishes no coverage statement. Dated answers report coverage as `unconfirmed`, like the other two layers. The weekly manual publishing means recent permits may be missing until the next publish.

**Allowlist:** projections and filters may use `PermitNum`, `Description`, `Type`, `PermitTypeDesc`, `PermitType`, `PermitClass`, `StatusCurrent`, `OriginalAddress1`, `OriginalZip`, `ProjectName`, the date fields `IssuedDateDtm`, `AppliedDateDtm`, `CompletedDateDtm` and `ExpiresDateDtm`, `TotalSqFt`, `EstProjectCost`, `HousingUnits` and `OBJECTID`. The layer's `Latitude` and `Longitude`, the contractors' phone, e-mail and address fields, and the text copies of the date fields (`IssuedDate`, `AppliedDate`, …) are left out, so date questions go only through the typed date filter. Sorts may use `OBJECTID`, `IssuedDateDtm`, `AppliedDateDtm` and `PermitNum`.

**Supported questions:** listings and exact counts by street or address, kind of work (`Type`), permit program (`PermitTypeDesc`), status and ZIP code, with the date forms below applied to the issue date. Grouped counts ("permits per street") are refused, as for the other tools.

**Offline demo** (no key or network):

```bash
python3 replay_scenarios.py --show permits_listing_routed
python3 replay_scenarios.py --show permits_count_dated_calendar_days
```

```
[ANSWER]
  Displaying 1 record(s) from City of Tempe Permits Issued by Building Safety matching the filter OriginalAddress1 LIKE '%MILL%' AND Type LIKE '%Demolition%'. Record IDs (PermitNum): SYN-BP-202.
...
[DATE FILTER]
  Requested dates:  2026-12-01 to 2026-12-07, Phoenix time, inclusive
  Applied as:       IssuedDateDtm >= TIMESTAMP '2026-12-01 00:00:00' AND IssuedDateDtm < TIMESTAMP '2026-12-08 00:00:00'
[ANSWER]
  City of Tempe Permits Issued by Building Safety reports 4 matching records. Filter: none (all records). Dates: 2026-12-01 to 2026-12-07, by issue date. Coverage for 2026-12-01 to 2026-12-07 is unconfirmed, so the total may be incomplete.
```

### Dates and Coverage

Supported date inputs, all in Phoenix local time (`America/Phoenix`, UTC−7 all year) and inclusive of both ends:

| You ask | Requested days |
| :--- | :--- |
| `today` | The current Phoenix date |
| `yesterday` | The Phoenix date before today ("the day before yesterday" and "since yesterday" are rejected) |
| `this weekend` | Saturday and Sunday of the current week: the coming weekend Monday–Friday, the current one on Saturday or Sunday |
| `on 2026-12-05`, `12/5/2026` | That single day |
| `from 2026-12-01 to 2026-12-07`, `between 12/1/2026 and 12/7/2026`, `2026-12-01 through 2026-12-07` | Every day from the first through the last |

Other date expressions end the run as `unsupported_date` before any LLM extraction or ArcGIS request, rather than being silently ignored. The message gives a supported form to use instead:

| You ask | Message |
| :--- | :--- |
| `December 5`, `Dec 5th`, `5th of December`, `December 5, 2027` | `'December 5' is not a supported date format; write it as 2026-12-05` |
| `in 2026`, `during 2025`, `March 2026`, `in December` | `'in 2026' is not supported; ask for a range such as from 2026-01-01 to 2026-12-31` |
| `tomorrow`, `next weekend`, `last week`, `this month`, `on Saturday`, `last Friday`, `since yesterday` | `'next weekend' is not a supported date phrase; use 'today', 'yesterday', 'this weekend', or a date such as 2026-12-16` |

Invalid dates, reversed ranges, and more than one date expression are rejected the same way. Bare numbers are not dates: street numbers (`2026 E Apache Blvd`, including after "in"), ZIP codes, record IDs, and counts such as "top 10" are left in the question.

How each tool applies the days:

- **General Offenses** (`OccurrenceDatetime`): records whose occurrence time falls from Phoenix midnight of the first day up to, but not including, Phoenix midnight after the last day.
- **Building Permits** (`IssuedDateDtm`): permits issued on any requested day, matched as whole UTC calendar days because the layer stores each issue date as midnight UTC (see [Building Permits](#building-permits)).
- **Street Closures** (`StartDate`, `EndDate`): closures whose date span overlaps any requested day. The layer stores both dates as Phoenix midnight. The overlap rule rests on two assumptions that Tempe does not document and that were inferred from the data: `EndDate` is **inclusive** (the last active day, so a closure ending Saturday counts for "this weekend"), and a missing `EndDate` means the closure is **ongoing**. Daily work hours (`HoursFrom`, `HoursTo`) are not considered.

The date predicate is part of every query in a dated run, including corrections, the repair, and zero-result relaxation. Relaxation may change other filters but never the requested dates.

For a dated question the agent first requests the layer's metadata (`<layer>?f=json`, counted toward the ArcGIS budget) and separates three things:

- **Reported span:** the layer's `timeInfo.timeExtent`, present on time-enabled layers. Each bound counts as the whole Phoenix day it falls on. ArcGIS reports it for any time-enabled layer, and it may only be the range of dates that happen to exist, so on its own it never confirms coverage.
- **Confirmed coverage:** the days for which the source holds every record. A reported span counts as confirmed only when the tool sets `time_extent_confirms_coverage = True`, which is allowed only when the publisher states that the time extent is that complete span. No Tempe tool sets it.
- **Last edit time** (`editingInfo.dataLastEditDate`): shown separately and never treated as coverage. TempeSense also never infers coverage from the dates of returned rows.

| Coverage | Meaning | What the run does |
| :--- | :--- | :--- |
| `confirmed` | Confirmed coverage includes every requested day | Queries normally; zero rows are reported as "No matching records were found" |
| `partial` | Confirmed coverage includes only some requested days | Queries all requested days and names which days are covered and which are unconfirmed |
| `outside` | Confirmed coverage includes none of the requested days | Stops before querying records: outcome `outside_coverage`, explaining that the source cannot answer for those dates |
| `unconfirmed` | Only a reported span, an edit time, nothing, or failed metadata | Queries normally and states what is known. Zero rows are reported as "The feed returned no matching records …", followed by "Coverage for … is unconfirmed, so this does not show that no such records exist." |

A reported span that ends before the requested dates is still `unconfirmed`: the records query runs, and the summary notes that the reported span does not include those dates. None of the three live Tempe layers is time-enabled today, so live dated questions report coverage as `unconfirmed`.

### Counts and Answers

A clear request for one total ("how many …", "the number of …", "count …", "give me a count of …", "tally …", "the crime total for …") runs in **count mode**; every other question keeps the listing behavior. "A number of thefts" (meaning several) and "a total closure" (a full road closure) stay listings.

A count for each group ("How many closures per street?", "How many closures on each street?", "How many offenses by month?", "… grouped by beat", "Break down theft counts by area") is not supported, because one total would misstate it. The run ends as `unsupported_question` before routing, so it makes no LLM call and no ArcGIS request, and suggests a total count or a listing instead, for example: `Counts for each group ('per street') are not supported. Ask for one total instead, such as "How many closures?", or ask for a listing of the records.` Without `--tool`, the result's `tool` is `null` because no tool was chosen. Grouping words in a listing ("Show closures on each of these streets") do not trigger this, and neither do questions that explicitly ask for one total ("How many thefts in total across these neighborhoods?", "the combined number of …", "overall"). Detection is rule-based; wording that is neither clearly grouped nor clearly a single total is counted as one total.

A count sends ArcGIS one `returnCountOnly=true` request built by `build_count_request`. It carries the same validated filter and date predicate a listing would use, passes the same validation boundary, and shares the run budget, guardrail correction, and repair. Listing-only parameters (`outFields`, `orderByFields`, `resultRecordCount`) are not sent, so the count covers every matching record rather than the 50-row listing limit. Listing-only values in the model's reply are ignored for counts rather than validated, so an out-of-range record limit does not cost a correction call. Then:

- **Result fields:** the count is in `count` (with `mode: "count"`); `record_count` and `records` still describe listed rows only, so for a count they are `0` and `[]`. Listings report `mode: "list"` and `count: null`. The rendered text is in `answer`. All earlier result keys are unchanged.
- **Zero:** a count of `0` is a valid answer (`success`) and is never broadened.
- **Missing or malformed count** (absent, a string, negative, a boolean): `upstream_error`, never `0`.
- **Coverage:** an exact count says how many records the feed holds for the filter, not that the feed is complete. With `partial` or `unconfirmed` coverage, the answer says the total may be incomplete for the unconfirmed days.

The `[ANSWER]` text is rendered only from the validated request and the ArcGIS response, without another LLM call. A count answer states the count, the source layer, the applied filter and dates, and a coverage caveat when one applies; ArcGIS parameter names such as `returnCountOnly` stay in the diagnostic `[STEP 3]` output. A listing answer names the source layer, the filter that was sent, and the date window, states how many records are displayed, and cites the record ID of every displayed record (`PrimaryKey` for General Offenses, `PermitNumber` for Street Closures); a response with a missing ID is an `upstream_error`, so no ID is ever invented. A listing that fills its record limit says the source may hold more and suggests asking "how many" for the source's total, which is not called exact because coverage may be unconfirmed. Broader results name the original filter that returned nothing.

Count example (offline, `python3 replay_scenarios.py --show closures_count_weekend_unconfirmed`):

```text
[STEP 3: VALIDATED COUNT EXECUTION]
  Endpoint:            https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/traffic_control_restrictions/FeatureServer/0/query
  where:               (StreetLocation LIKE '%UNIVERSITY%') AND StartDate < TIMESTAMP '2026-12-21 07:00:00' AND (EndDate >= TIMESTAMP '2026-12-19 07:00:00' OR EndDate IS NULL)
  returnCountOnly:     true (no fields, sort, or record limit sent)
  HTTP Status:         200
  Count Reported:      12

[ANSWER]
  City of Tempe Active Street Closures & Barricades reports 12 matching records. Filter: StreetLocation LIKE '%UNIVERSITY%'. Dates: this weekend (2026-12-19 to 2026-12-20), Phoenix time. Coverage for 2026-12-19 to 2026-12-20 is unconfirmed, so the total may be incomplete.
```

Listing example (offline, `python3 replay_scenarios.py --show offenses_success`):

```text
[ANSWER]
  Displaying 2 record(s) from City of Tempe General Offenses (Open Data) matching the filter CharacterArea LIKE '%DT%' AND OffenseCustom LIKE '%THEFT%'. Record IDs (PrimaryKey): SYN-OFF-0001, SYN-OFF-0002. The listing reached its limit of 2 record(s), so the source may hold more matching records; ask "how many" for the source's total.
```

### Run Budget

Each run shares one budget: 5 LLM calls, 4 ArcGIS requests, and a 120-second deadline. The routing call counts too, and so does the coverage metadata request for dated questions.

The deadline is a budget for *starting* requests. No LLM or ArcGIS request starts after it passes, and each request's configured timeout (60 s for the LLM, 15 s for ArcGIS) is capped by the time left. It is not a hard limit on total run time: a single HTTP call already in flight can overrun it. The `requests` timeout limits each connect and read, not the whole download.

### Offline Demo

Runs the agent against a scripted LLM and a fake ArcGIS transport (no network or API key needed) and prints the outcome and call counts for a successful run, a rejected query, and an upstream failure:

```bash
python3 demo_offline.py            # summary table
python3 demo_offline.py --verbose  # plus each run's full agent log
```

```
Scenario                     | Outcome         | LLM calls | ArcGIS requests | Records
-----------------------------+-----------------+-----------+-----------------+--------
Successful run               | success         |         1 |               1 |       2
Rejected query               | query_rejected  |         2 |               0 |       0
Upstream failure (HTTP 503)  | upstream_error  |         1 |               1 |       0
```

---

## Testing & Verification

All default checks are offline and deterministic: no API key, LLM, or network access is needed.

### Offline Test Suite

A scripted LLM and a fake ArcGIS transport (`offline_fakes.py`) cover the query contract, run outcomes, the shared budget, registry operations, heuristic intent routing, and the replay scenarios below:

```bash
pytest -v                               # 759 passed, 5 skipped
TEMPESENSE_BLOCK_NETWORK=1 pytest -v    # 760 passed, 4 skipped (as in CI)
```

With `TEMPESENSE_BLOCK_NETWORK=1`, `conftest.py` blocks outbound DNS lookups and connections for the whole test process (`network_guard.py`), and one extra test confirms the block is active. The guard works inside Python's `socket` module; it is not an OS-level sandbox.

### Replay Scenarios

Each fixture in `fixtures/replay/` replays a full CLI run through the real agent: scripted LLM replies, the exact ArcGIS requests the agent must send with the response for each, and the expected outcome and console output. Run them all with the network blocked:

```bash
python3 replay_scenarios.py
python3 replay_scenarios.py --show closures_weekend_outside_coverage   # one scenario's full CLI output
```

Dated scenarios use a fixed clock (Wednesday 2026-12-16 10:00 Phoenix time, so "this weekend" is 2026-12-19 to 2026-12-20); fixtures without a `now` value use the same fixed time. A fixture with `"time_extent_confirms_coverage": true` stands in for a publisher that establishes its time extent as coverage.

It prints one `PASS`/`FAIL` line per scenario (outcome, call counts, and a digest of the requests sent) and exits `1` on any failure. The output is identical from run to run.

| Fixture | Tool | What it replays |
| :--- | :--- | :--- |
| `offenses_success.json` | General Offenses | LLM routing; a lowercase filter and two-field sort canonicalized before sending; coordinates in the response dropped |
| `closures_zero_result_relaxation.json` | Street Closures | The original query returns nothing; the relaxed query's records are labeled as broader results |
| `offenses_upstream_failure.json` | General Offenses | HTTP 503 ends the run as `upstream_error` after one request, with no LLM repair |
| `closures_query_error_retry.json` | Street Closures | ArcGIS rejects the query once (code 400); the repair resends the identical request and the second response succeeds |
| `closures_weekend_outside_coverage.json` | Street Closures | "Is University Drive closed for construction this weekend?" with confirmed coverage ending 2026-12-12 and a more recent edit: the CLI explains the source cannot answer for those dates and sends no records query |
| `closures_weekend_reported_span_only.json` | Street Closures | The same question with the same span ending 2026-12-12, but only as a generic reported span: the records query and relaxation still run, and the CLI says the feed returned no matching records and that coverage is unconfirmed |
| `closures_weekend_no_records.json` | Street Closures | The same question with confirmed coverage that includes the weekend: original and relaxed queries keep the weekend predicate, and the CLI reports that no matching records were found |
| `closures_weekend_relaxation_keeps_dates.json` | Street Closures | The relaxed query changes another filter, keeps the weekend predicate, and its records are labeled as broader results |
| `offenses_partial_coverage.json` | General Offenses | An explicit range only partly inside confirmed coverage: covered and unconfirmed days are named |
| `offenses_coverage_metadata_unavailable.json` | General Offenses | The metadata request returns HTTP 503: coverage is unconfirmed and the dated query still runs |
| `closures_today_edit_time_only.json` | Street Closures | Metadata with a recent edit but no time extent: the feed returned no matching records, and coverage is unconfirmed |
| `offenses_count_above_50.json` | General Offenses | "How many …" is answered by one `returnCountOnly` request reporting 137, above the 50-record listing limit, with no listing fetched |
| `closures_count_zero_no_relaxation.json` | Street Closures | The source counts 0; the run reports it as the answer and sends no relaxed query |
| `offenses_count_malformed.json` | General Offenses | The count arrives as a string: `upstream_error`, never read as 0 |
| `closures_count_weekend_unconfirmed.json` | Street Closures | A dated count for this weekend with unconfirmed coverage: the count keeps the weekend predicate, and the answer says the total may be incomplete |
| `permits_listing_routed.json` | Building Permits | LLM routing to the permits layer; the model asks for two fields as a JSON array and the request still projects `PermitNum` first; the answer names the layer and cites the permit number |
| `permits_count_dated_calendar_days.json` | Building Permits | A dated count: the issue-date predicate uses UTC calendar-day boundaries, the answer says "by issue date", and coverage is unconfirmed |
| `permits_vs_closures_same_road.json` | Street Closures | "Is Mill Ave closed for construction?" routes to Street Closures, though the permits data also has Mill Ave records |
| `permits_missing_permit_number.json` | Building Permits | The listing response omits `PermitNum`: `upstream_error` instead of records that cannot be cited |
| `closures_grouped_count_unsupported.json` | Street Closures | "How many closures per street this weekend?" ends as `unsupported_question` with no LLM call and no ArcGIS request, and suggests a total count or a listing (`test_counts_and_answers.py` covers the same refusal without `--tool`, before routing) |

A request matches a fixture entry only if the endpoint and every parameter value match (`where`, `orderByFields`, `outFields`, and the rest); parameter order does not matter. Identical requests receive their recorded responses in order. An unexpected request, an unused fixture response, or an unused scripted LLM reply fails the scenario; there is no network fallback. Fixtures are synthetic (record IDs start with `SYN-`) and hold no credentials, headers, prompts, or live municipal records; `test_replay.py` enforces this.

### Live Checks (Opt-In)

Four checks in `test_baseline.py` call the live City of Tempe ArcGIS services (two also reach the configured LLM gateway). They are skipped unless you opt in:

```bash
TEMPESENSE_LIVE_TESTS=1 pytest test_baseline.py -v
```

Do not combine this with `TEMPESENSE_BLOCK_NETWORK=1`; pytest refuses that combination. `python3 test_baseline.py` still runs the baseline checks without pytest and honors `TEMPESENSE_LIVE_TESTS`.

### Model Evaluation

`python -m evaluation` scores the agent on five separately reported sets of hand-labeled questions: 37 development cases (`evaluation/cases.json`) and 12 paraphrases (`evaluation/paraphrases.json`) for the original two tools, plus 18 Building Permits development cases (`evaluation/permits_cases.json`), 8 Building Permits paraphrases (`evaluation/permits_paraphrases.json`), and 13 routing development cases (`evaluation/routing_cases.json`) that separate authorized work, road restrictions and real-time crew locations. All run against fixed synthetic ArcGIS data (`evaluation/data/`, 23 offenses, 14 closures and 16 permits, all `SYN-` IDs) and a fixed Phoenix clock (2026-12-16 10:00). The original development cases cover:

| Category | Cases | What they test |
|---|---|---|
| Listing | 11 | Both tools; places, areas, ZIP codes, offense and work types; paraphrases beyond the keyword rules |
| Count | 7 | Total counts, including less common wording ("Tally up…", "crime total…") |
| Date | 7 | Today, this weekend, explicit dates and ranges, and unsupported forms ("last week", "December 24") |
| Grouped | 4 | Per-street, by-month and "break down … by area" counts that must be refused |
| Ambiguous | 4 | Questions with more than one acceptable reading, each listed in `also_accept` |
| Coverage | 4 | Reported span only, confirmed coverage that ends before the dates, partial coverage, metadata unavailable |

The **paraphrase set** is a separate set of 12 questions for real-model runs: listings, counts, a dated question, an ambiguous one and a grouped count, all worded differently from the development cases. Its expected answers were fixed before any model run, and its results are reported apart from the development set. Prompts and rules should not be tuned against it. It is not blind to the CLI rules: it was written by the same author, after the count-wording fixes.

The **Building Permits sets** were written and labeled before the permits prompt was tuned. The 18 development cases cover listings (4), counts (2), dates (3), zero matches (3: a day with no permits, a zero count that is never broadened, a made-up place), unsupported questions (2: "last month" and a per-street count), and four permit-versus-closure pairs that mention the same road (Mill Ave and University Drive), two labeled for each tool. The 8 paraphrases are held out for the final model run and include a closure question about the same kind of road work ("roadblocks on Rural Road this weekend"). The synthetic permits store issue dates as midnight UTC, like the live layer, and include rows on both ends of the dated windows.

Each case labels the expected tool, answer mode (`list`, `count` or `grouped_count`), the meaning of the filter and the outcome, plus dates, coverage status and answer text where they apply.

**Scoring rules** (fixed in `evaluation/scoring.py` before any model run):

- **Routing:** the model's routing reply named the expected tool. A keyword fallback after a failed routing call counts as wrong. Questions refused before routing are not scored.
- **Mode:** the run's answer mode matches the label. Modes come from CLI rules, not the model.
- **Filter agreement on synthetic data:** a filter agrees when it selects exactly the same synthetic records as the gold filter or a listed alternative, so equivalent forms such as `PostalCode = '85284'` and `PostalCode IN ('85284')` both agree. This measures agreement on the synthetic dataset, not equivalence in meaning: a filter with a different meaning agrees whenever the small dataset cannot tell the two apart. Counterexample rows keep known confusions apart. For example, SYN-OFF-1021 to 1023 make sure an offense-type filter (`OffenseCustom LIKE '%DRUG%' OR … '%MOTOR VEHICLE THEFT%'`) no longer agrees with "incidents in ZIP 85284" by coincidence. The agent's own date predicate is left out. *Initial* scores the model's first reply (a reply the query contract rejects is wrong); *final* scores the filter actually sent after any correction.
- **Outcome:** the run's outcome matches the label.
- **End-to-end pass:** tool, mode, final filter, outcome and every labeled detail hold: dates, coverage, answer text, the exact count, and for listings that every returned record matches and at least one is returned when any exists. Ambiguous cases pass on any accepted reading.

**Commands:**

```bash
python3 -m evaluation replay                      # offline: re-score every recording in evaluation/recordings/
python3 -m evaluation replay --show N06           # one case's full CLI output from the recording
python3 -m evaluation run --model env --max-llm-calls 200                   # real model, development set
python3 -m evaluation run --model env --max-llm-calls 80 --set paraphrase   # real model, paraphrase set
python3 -m evaluation run --model env --max-llm-calls 100 --set permits     # real model, Building Permits development set
python3 -m evaluation run --model env --max-llm-calls 45 --set permits-paraphrase
python3 -m evaluation run --model env --max-llm-calls 60 --set routing
python3 -m evaluation run --model oracle [--set paraphrase|permits|permits-paraphrase|routing]  # regenerate a label-derived recording
```

`replay` feeds each recorded LLM reply and ArcGIS response back through the real agent with the M2 replay transport, with the network blocked and no key. It fails if a run sends a request that was not recorded, leaves a recorded reply unused, or scores differently from the recording. `run --model env` stops before a case could take the total past `--max-llm-calls`, records replies and synthetic responses only (no prompts, keys or headers), and reports wall-clock latency separately from the scored results.

**Results:**

**Real model: `gemma4-31b-it`** on ASU Research Computing's OpenAI-compatible endpoint, with the same 37 development and 12 paraphrase cases, labels, synthetic data, clock, scoring rules and budgets (200 and 80 LLM calls) for both milestones. Labels were frozen before M5 and were not changed for cases the model got wrong. The provider returned no errors in any of these runs.

- **M6 recordings:** `evaluation/recordings/model-gemma4-31b-it-m6-*.json` (2026-12-23). `python3 -m evaluation replay` re-scores these offline, and CI runs it.
- **M5 recordings:** published at commit `2ae4eb8` and kept unchanged in `evaluation/recordings/m5/`. Replay checks only the top level of `evaluation/recordings/`, so these are no longer replayed by default. Under M6 code the M5 development recording still replays and matches, but the M5 paraphrase recording does not: in P03 the model left `PermitNumber` out, and M6 now adds it, so the request sent differs from the recorded one.

| Model result | M5 development | M6 development | M5 paraphrase | M6 paraphrase |
|---|---|---|---|---|
| Routing | 33/33 | 33/33 | 11/11 | 11/11 |
| Mode (CLI rules) | 37/37 | 37/37 | 12/12 | 12/12 |
| Filter agreement on synthetic data, initial reply | 28/30 | 29/30 | 9/11 | 11/11 |
| Filter agreement on synthetic data, final | 29/30 | 29/30 | 8/11 | 11/11 |
| Outcome | 37/37 | 37/37 | 11/12 | 12/12 |
| End-to-end pass | **36/37** | **36/37** | **8/12** | **12/12** |
| LLM calls | 70 (1.89 per case) | 64 (1.73 per case) | 26 (2.17 per case) | 22 (1.83 per case) |
| ArcGIS requests | 39 | 39 | 12 | 13 |
| Latency per case (wall clock, not scored) | median 5.5 s, max 20.8 s | median 5.5 s, max 11.0 s | median 7.6 s, max 11.5 s | median 5.0 s, max 8.3 s |

**What changed between M5 and M6:**

| Case | M5 | M6 | Why |
|---|---|---|---|
| L05 "Have there been car break-ins downtown?" | fail | **pass** | Category guidance: the filter now names thefts from vehicles instead of every theft |
| P01 "Has anyone had their car broken into near Rural Road lately?" | fail | **pass** | Same category guidance |
| P06 "Count up the shoplifting cases at Tempe Marketplace." | fail | **pass** | Shoplifting guidance: `%SHOPLIFT%` instead of `%THEFT%` |
| P03 "Which streets have lanes blocked off for water line work?" | fail | **pass** | Record IDs are always projected, so the listed records are cited and checkable |
| P11 "List incidents on Mill Avenue between 2026-12-14 and 2026-12-16." | fail | **pass** | The model's JSON-array `out_fields` was accepted; in M5 it cost a correction that then asked for more than 50 records |
| L09 "Are sewer crews blocking any lanes?" | pass | **fail** | The model's filter was identical in both runs: `WorkType LIKE '%Sewer%' AND RestrictionType NOT LIKE '%Closure%'`, which leaves out full closures. M5 passed by accident, because that reply was rejected for `out_fields: null` and the correction dropped the `RestrictionType` clause. M6 sent the model's own filter, which does not match the label. |

LLM calls fell on both sets because replies with array `out_fields` no longer need a correction. L07, L11, D02, D03, D04, V04, P05 and P10 each used one call fewer. A04 used one more: the model asked for 100 records, which the 50-record listing limit, unchanged in M6, sent to a correction.

**Cases used to guide the M6 fixes:** L05, P01 and P06 (category guidance); P03 and the M5 re-run's L07 (record IDs); P03 and P11 (JSON-array `out_fields`). Three of the five paraphrase improvements (P01, P03, P06) come from paraphrase cases that guided the fixes, so the paraphrase set is no longer an unbiased held-out measure for these changes, and its 12/12 should not be read as a general accuracy figure.

**M7: Building Permits and the original sets re-run** with the same model, endpoint, clock, scoring rules and budgets (2026-12-23). Recordings: `evaluation/recordings/model-gemma4-31b-it-m7-2026-12-23.json`, `…-m7-paraphrase-…` and `…-m7-permits-…`, plus the permits paraphrase run in `m7-initial/`. The M6 recordings above stay unchanged and still replay under M7 code, so `replay` checks both.

| Model result | Permits development | Permits paraphrase (held out) | Original development, M6 → M7 | Original paraphrase, M6 → M7 |
|---|---|---|---|---|
| Routing | 17/17 | 6/7 (1 keyword fallback) | 33/33 → 31/33 (1 keyword fallback) | 11/11 → 10/11 |
| Mode (CLI rules) | 18/18 | 8/8 | 37/37 → 37/37 | 12/12 → 12/12 |
| Filter agreement on synthetic data, initial reply | 16/16 | 5/7 | 29/30 → 27/30 | 11/11 → 9/11 |
| Filter agreement on synthetic data, final | 16/16 | 6/7 | 29/30 → 27/30 | 11/11 → 10/11 |
| Outcome | 18/18 | 8/8 | 37/37 → 36/37 | 12/12 → 12/12 |
| End-to-end pass | **18/18** | **6/8** | **36/37 → 34/37** | **12/12 → 11/12** |
| LLM calls | 36 | 16 | 64 → 64 | 22 → 23 |
| ArcGIS requests | 24 | 10 | 39 → 38 | 13 → 13 |
| Latency per case (wall clock, not scored) | median 11.0 s, max 43.2 s | median 8.8 s, max 35.9 s | median 7.9 s, max 64.2 s | median 6.1 s, max 21.2 s |

- **Permits development, before and after tuning:** the first run scored 16/18 (filter agreement 14/16, 35 LLM calls). B08 "What permits were issued today?" and B10 "What permits were issued on 2026-12-13?" both added `StatusCurrent = 'Issued'`, reading "issued" as the current status. The prompt now says that "issued" in a question means the permit was issued, and status is filtered only when asked about. The re-run scored 18/18, so B08 and B10 guided the fix and the 18/18 is not a held-out figure.
- **Permits paraphrase failures:**
  - **Q04** "Got any roadblocks on Rural Road this weekend?" was routed to Street Closures, as labeled. Its first filter added `RestrictionType LIKE '%Closure%'`, which found nothing, and the relaxed query found the labeled records. So the outcome passed, but the first filter sent disagrees with the label.
  - **Q06** "What did Building Safety approve on 2026-12-15?" got a routing reply naming the right tool under a misspelled key (`tool__name`). The keyword fallback had no word for it then and chose General Offenses.
  - This held-out 6/8 is the result to cite for the permits paraphrases. Its recording is kept unchanged in `evaluation/recordings/m7-initial/` because the routing review changed the keyword fallback, so Q06's recorded fallback no longer replays (see below).
- **Original sets:**
  - **N05** "How many permits involve paving work?" was labeled for Street Closures before the permits layer existed and now routes to Building Permits. The labels are unchanged, so it counts as a failure, though the new routing is a defensible reading.
  - **P02** "Where is the city doing sewer work right now?" now routes to Building Permits instead of Street Closures.
  - **V03** failed on a provider timeout during extraction (`llm_unavailable`), and L04's routing call also timed out but its keyword fallback chose the right tool. These were the only provider errors.
  - **L09** fails as it did in M6.

**M7 routing review re-run, after tuning** (2026-12-23, same model, endpoint, budgets and labels; recordings `evaluation/recordings/model-gemma4-31b-it-m7-review-*.json`). The review added the real-time crew refusal, the permits answer caveat, a routing-prompt rule for work under way, and the Building Safety fallback words. These were designed from the failures above (Q06, P02, N05), so **none of these figures is a held-out measure**. The original held-out results stay as reported above. The routing set was written for this review, with labels fixed before its model run but after the rules were designed.

| Set | End-to-end | Routing | Filter agreement, initial / final | LLM calls | ArcGIS requests | Provider errors | Latency per case (not scored) |
|---|---|---|---|---|---|---|---|
| Routing (new, 13) | **13/13** | 10/10 | 10/10 / 10/10 | 20 | 10 | none | median 5.4 s, max 13.2 s |
| Permits development (18) | **18/18** | 17/17 | 16/16 / 16/16 | 35 | 24 | none | median 5.1 s, max 8.9 s |
| Permits paraphrase (8), no longer held out | **7/8** | 7/7 | 6/7 / 6/7 | 15 | 10 | none | median 6.4 s, max 20.3 s |
| Original development (37) | **35/37** | 32/33 | 28/30 / 28/30 | 64 | 39 | none | median 4.2 s, max 12.8 s |
| Original paraphrase (12) | **12/12** | 11/11 | 11/11 / 11/11 | 22 | 13 | none | median 6.3 s, max 9.9 s |

- **Routing set:** the three real-time crew questions were refused before routing with no LLM or ArcGIS call. Every Building Permits answer carried the caveat.
- **Changed from the first M7 run:**
  - Q06 now routes to Building Permits through the model and passes. The model happened to spell the routing key correctly this time; the fallback fix is covered by a regression test instead.
  - P02 "Where is the city doing sewer work right now?" routes to Street Closures and passes.
  - V03 and L04 had no timeouts this time.
- **Still failing:**
  - **N05** routes to Building Permits against its original label (see the note below).
  - **L09** has the same filter as in M6.
  - **Q04** still adds a closure-type condition to "roadblocks".

#### Label notes

Labels are never changed after a model run; notes like this one explain a label without changing the benchmark. They live here rather than in the case files because each recording stores a hash of its case file, and editing that file would invalidate every recording of the set.

- **N05 "How many permits involve paving work?"** (development set, labeled Street Closures in M5). When it was labeled, Street Closures was the only layer with permits: its records are traffic-control permits, 13 of them (of 76) with work type `Paving` on 2026-12-23. Building Safety's layer can also answer it: 363 of its permits are in the `Paving Permit` program, mostly private-site paving such as driveways and site improvements. The question names neither source, so both readings are defensible, and the original label no longer covers the only reasonable answer. N05 keeps its label and still counts as a failure when routed to Building Permits. A Building Safety version of the question, which is unambiguous, is in the routing set (R04).

**Earlier model run:** a run with `gemini-3.1-flash-lite` was affected by provider 503s, 429 rate limits and timeouts. It also exposed a defect: count questions were corrected when the model added a listing-only `result_record_count` above 50. That is now fixed (listing-only arguments are ignored for counts), so the Gemini recordings no longer replay and were replaced by the `gemma4-31b-it` runs.

**Oracle recordings, kept separate from the model results** (`evaluation/recordings/oracle.json`, `oracle-paraphrase.json`, `oracle-permits.json`, `oracle-permits-paraphrase.json`, `oracle-routing.json`): replies taken from the labels themselves. They check that labels, synthetic data, CLI rules and scorer agree. They are **not** a model measurement, and their scores say nothing about model accuracy.

| Oracle check | Development set | Paraphrase set | Permits development | Permits paraphrase |
|---|---|---|---|---|
| Routing (cases routed by the model) | 33/33 | 11/11 | 17/17 | 7/7 |
| Mode (CLI rules) | 37/37 | 12/12 | 18/18 | 8/8 |
| Filter agreement on synthetic data, initial and final | 30/30 | 11/11 | 16/16 | 7/7 |
| Outcome | 37/37 | 12/12 | 18/18 | 8/8 |
| End-to-end pass | 37/37 (34/34 clear, 3/3 ambiguous) | 12/12 (11/11 clear, 1/1 ambiguous) | 18/18 | 8/8 |
| Cases handled by CLI rules alone | 4/4 (grouped refusals) | 1/1 | 1/1 | 1/1 |
| LLM calls / ArcGIS requests | 63 / 39 | 22 / 13 | 35 / 24 | 14 / 9 |

The routing set's oracle recording (`oracle-routing.json`) passes 13/13: 10/10 routed, 10/10 filter agreement, and the 3 real-time crew questions handled by CLI rules alone, with 20 LLM calls and 10 ArcGIS requests.

### Chat Interpretation

`evaluation/intent_cases.json` holds 34 fresh paraphrases for the chat's interpretation step, labeled before the step was tuned: 7 conversation, 8 data, 8 follow-up, 5 ambiguous and 6 out-of-scope. Each runs as one chat turn through `conversation.answer_turn`, from a labeled previous answer (none, an ASU offenses listing, or a University Drive closures listing), on the synthetic ArcGIS server, and is scored on intent, outcome (reply, answer or clarify) and, for data questions, the source reached.

```bash
python3 -m evaluation intents --model none   # rules only, offline; model-only cases end as clarifications
python3 -m evaluation intents --model env    # the configured model decides what the rules leave open
```

| Run | Score | Conversation | Data | Follow-up | Ambiguous | Out of scope |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Baseline, rules only | 23/34 | 7/7 | 8/8 | 3/8 | 5/5 | 0/6 |
| Baseline, rules + `gemma4-31b-it` | 33/34 | 7/7 | 8/8 | 7/8 | 5/5 | 6/6 |
| Development, rules only | 24/34 | 7/7 | 8/8 | 4/8 | 5/5 | 0/6 |
| Development, rules + `gemma4-31b-it` (after tuning, not held out) | 33/34 | 7/7 | 8/8 | 7/8 | 5/5 | 6/6 |

The baselines are saved in `evaluation/intent_results/`. In the baseline model run, the rules decided 20 cases (19 passed) and the model 14 (all passed), with 38 LLM calls and 22 synthetic ArcGIS requests, all to registered layers. The one failure, I19 "narrow it to car break-ins" after the ASU answer, was a rule error: without "only" or "just" the rules read it as a new car break-in question and dropped the ASU area. The development rules add "narrow/limit/filter/restrict (it) to" as refinement cues, so I19 guided that change and the development rows are not held-out results. In the rules-only runs, data questions reach the right source by heuristic routing but no query runs, because extraction needs the model. In the development model run, I19 passed and I20 "only ones at apartment complexes" failed because of a **provider timeout**, not a rule or label change: the model's narrowing call timed out, so the turn ended as a clarification instead of an answer (it passed in the baseline). The same score therefore hides one fix (I19) and one provider failure (I20). That run made 35 LLM calls and 19 synthetic ArcGIS requests, all to registered layers. The saved file reports 34 calls because it was recorded before refused model edits counted their call; I20's timed-out call is the missing one. Chat turns now report that call (1 LLM, 0 ArcGIS). `test_intents.py` checks that every case the rules decide matches its label.

### Live-Data Drift Check

`drift_check.py` reads the public metadata of all three Tempe layers and compares it with `contracts/arcgis_layers.json`: the name and type of every field a tool outputs, sorts or filters by date, plus the capabilities TempeSense relies on (`Query`, JSON responses, advanced queries with `orderByFields`, a `maxRecordCount` of at least 50, and UTC date fields).

```bash
python3 drift_check.py                   # exit 0 no drift, 1 drift, 2 a layer temporarily unavailable
python3 drift_check.py --print-contract  # print a candidate contract from live metadata; never writes it
```

- **Drift (exit 1):** a missing field, a changed type, a lost capability, a changed time zone, or a layer that is gone or no longer public (HTTP 404, ArcGIS error 400/498/499). Each line says what changed and what it breaks.
- **Unavailable (exit 2):** a 5xx, timeout, network error or malformed body after one retry. The contract is not checked for that layer and the result is a warning, not a failure.
- The contract is never rewritten. After reviewing drift, update the tools and the contract together.

`.github/workflows/drift.yml` runs it daily (13:17 UTC) and on manual dispatch. It is separate from offline CI: drift fails that workflow only, and an unavailable layer only warns. `test_drift_check.py` covers the comparison offline with matching metadata, missing and changed fields, lost capabilities, and unavailable or gone layers.

### Continuous Integration

`.github/workflows/ci.yml` runs on pushes to `main` and pull requests targeting `main`, on Python 3.10 and 3.12. After installing `requirements.txt`, it runs the offline suite with `TEMPESENSE_BLOCK_NETWORK=1`, then runs `replay_scenarios.py` twice and `python -m evaluation replay` twice, and fails if either pair of outputs differs or a replay fails. CI needs no credentials, and live checks and the drift check never run there.

### Limitations

- **One model, one run per set and milestone.** The model results come from single runs of `gemma4-31b-it`: small samples (37, 12, 18, 8 and 13 cases), not a stable accuracy estimate. A re-run of the M5 code on the same day scored 35/37 on the development set, so differences of one case are within run-to-run variation. The first M7 run and the review re-run differ by up to two cases on the same set, partly from provider timeouts.
- **No held-out set is left for the M7 routing changes.** The permits paraphrases guided the review (Q06), so their 7/8 re-run is not held out; only the first-run 6/8 is.
- **The paraphrase set guided M6.** P01, P03, P06 and P11 informed the M6 fixes, so the paraphrase score no longer measures held-out wording.
- **`out_fields: null` is still rejected** and costs a correction call. Only strings and JSON arrays are accepted.
- **Offense category guidance is narrow.** It covers car break-ins, stolen vehicles, shoplifting and theft in general. The synthetic burglary labels (`BURGLARY - RESIDENTIAL`, `BURGLARY - COMMERCIAL`) do not appear among the live layer's distinct values, which use labels such as `[220] BURGLARY FORCE`.
- **Rule-based modes.** Count and grouped-count detection use fixed wording rules. Wording outside them is answered as a listing, or as one total when the grouping is unclear.
- **Filter agreement is not meaning.** A filter that selects the same synthetic records as the gold filter agrees even if it means something different. Counterexample rows rule out known confusions, not every possible one.
- **Synthetic evaluation data.** Scores show how the agent handles the labeled questions against small synthetic tables, not how well it answers against the full live data.
- **Coverage is rarely confirmed.** No Tempe layer publishes an explicit coverage statement, so dated answers from live data carry an "unconfirmed" caveat.
- **Building Permits dates mean the issue date only.** Applied, completed and expiry dates can be listed but not asked about by date. Permits are published weekly by hand, so the most recent days may be missing.
- **Permits and closures overlap in wording.** "How many permits involve paving work?" (N05) fits both layers (see [Label notes](#label-notes)). Questions about work happening now with no closure or crew word are routed by the model, which the routing prompt steers to Street Closures; if one reaches Building Permits, its answer still says that a permit is not evidence of work under way.
- **Real-time crew detection is a fixed wording rule.** It needs a crew word and a presence word. "Is anyone working on University Drive in real time?" has no crew word, so it is routed like any other question.
- **A zero-match case's filter agreement is weak.** Its gold filter selects no synthetic record by design (B18), so any filter that also selects nothing agrees; the outcome check carries that case.
- **The deadline is not a hard ceiling.** One in-flight HTTP call can run past the 120-second budget.
- **The chat UI is a local, single-process app.** Sessions live in memory: a restart forgets them, and a session dropped from the 200-session limit starts over. There is no authentication, so it should not be exposed beyond 127.0.0.1. Follow-ups are recognized by fixed rules (a count, a supported date, an offense category after "only" or "just", or another narrowing after such a cue), so other wording runs as a new question. Follow-ups cannot switch datasets or replace a condition already in the filter; those need a full question.
- **Demo mode answers labeled questions only.** With no model, it cannot route, extract or interpret new wording: a Tempe question without an example gets the list of examples, and other wording gets a scope reply, even when a model would have asked a clarifying question instead.
- **"Recent" is record order, not event date.** "Show recent offenses across Tempe" sends `where 1 = 1` with `orderByFields OBJECTID DESC`, which is newest-first by record ID. The prompt asks for that sort, and `OccurrenceDatetime DESC` is never chosen, so the listing does not show that the records are the most recent occurrences.
- **The interpretation rules are word lists.** Topic words, pleasantries and the people rule are fixed; a data question without any topic word costs one model call to classify, and the rules were written by the same author as the intent labels (see [Chat Interpretation](#chat-interpretation)).

---

## Project Structure

```
├── run_municipal_agent.py      # Core ReAct engine, query contract, run budget, Tool Registry, and services
├── dates_and_coverage.py       # Phoenix date windows, tool date filters, and coverage assessment
├── offline_fakes.py            # Scripted LLM and fake ArcGIS transport for tests and the demo
├── demo_offline.py             # Offline demo of run outcomes and call counts
├── test_baseline.py            # Baseline checks (live network checks are opt-in)
├── test_query_contract.py      # Query contract, response handling, and budget tests
├── test_agent_outcomes.py      # End-to-end run outcome tests
├── replay_scenarios.py         # Replay transport, fixture loader, and replay runner
├── test_replay.py              # Replay scenarios, matching rules, fixture hygiene, network guard
├── test_dates_and_coverage.py  # Date parsing and boundaries, date predicates, coverage, dated runs
├── test_counts_and_answers.py  # Count detection, count requests and runs, grounded answers
├── network_guard.py            # In-process block on outbound network access
├── conftest.py                 # Enables the guard when TEMPESENSE_BLOCK_NETWORK=1
├── fixtures/replay/            # Synthetic replay scenarios (JSON)
├── evaluation/                 # Model evaluation: `python -m evaluation run|replay`
│   ├── cases.json              # 37 hand-labeled development questions and expected behavior
│   ├── paraphrases.json        # 12 separately reported paraphrases for real-model runs
│   ├── permits_cases.json      # 18 Building Permits development questions, labeled before tuning
│   ├── permits_paraphrases.json # 8 held-out Building Permits paraphrases for the final model run
│   ├── routing_cases.json      # 13 routing cases: authorized work, restrictions, real-time crews
│   ├── scoring.py              # Scoring rules and the deterministic report
│   ├── harness.py              # Runs, records and replays cases through the real agent
│   ├── synthetic.py            # Synthetic ArcGIS server over evaluation/data/
│   ├── where_eval.py           # Evaluates validated filters against synthetic records
│   ├── data/                   # Synthetic offenses, closures and permits (JSON)
│   └── recordings/             # Saved runs that `replay` re-scores offline (m5/: published M5 runs;
│                               #   m7-initial/: the held-out permits paraphrase run before the routing review)
├── test_evaluation.py          # Labels, filter evaluator, scoring rules, replay determinism
├── test_listing_ids_and_fields.py # Record IDs in listings, JSON-array out_fields, offense categories
├── test_building_permits.py    # Building Permits contract, calendar-day dates, routing against closures
├── conversation.py             # One chat turn: interpretation, follow-up edits, session context, bounded session store
├── webapp/                     # Local chat UI: `python -m webapp [--demo]`
│   ├── app.py                  # FastAPI endpoints and the answer view
│   ├── demo.py                 # Demo backend: synthetic ArcGIS, label-derived replies, fixed clock
│   ├── demo_examples.json      # The demo's example questions and their labels
│   └── static/index.html       # The chat page (no build step)
├── test_webapp.py              # Web endpoints: two-turn workflow, clarifications, sessions, demo
├── test_follow_ups.py          # Date, category and narrowing follow-ups through the web endpoint
├── intents.py                  # The chat's interpretation step: rules, the validated model intent, predefined replies
├── test_intents.py             # Interpretation and scope through the web endpoint, and the demo's gate
├── drift_check.py              # Compares live layer metadata with the stored contract
├── contracts/arcgis_layers.json# Fields and capabilities TempeSense relies on
├── test_drift_check.py         # Offline drift comparison and failure classification
├── .github/workflows/ci.yml    # Offline CI on Python 3.10 and 3.12
├── .github/workflows/drift.yml # Daily and manual live-data drift check
├── requirements.txt            # Project dependencies (requests, pydantic, openai, pytest, fastapi, uvicorn, httpx)
├── .env.example                # LLM configuration template
├── README.md                   # Developer-first overview and run instructions
├── docs/
│   └── capstone_proposal.md    # Complete academic capstone proposal (Sections 1–7)
└── assets/
    └── baseline_run_screenshot.png
```

---

## Adding a New Municipal Tool

The architecture uses an open Tool Registry pattern, making it straightforward to onboard additional City of Tempe datasets (e.g., Code Compliance, Landfill Diversion):

1. **Define Schema & Args**: Subclass `ListingQueryArgs`, which holds the shared `where`, `out_fields`, `result_record_count` and `order_by_fields` arguments, and set the tool's default `out_fields`.
2. **Implement Tool**: Subclass `BaseMunicipalTool` and define `name`, `endpoint`, `valid_schema_fields`, `output_fields` (allowlist for projections and filters), `sortable_fields`, `record_id_field` (the stable ID answers cite), `date_filter` (`InstantDateFilter`, `CalendarDateFilter`, `SpanDateFilter`, or `None` for no date questions), `system_prompt`, `zero_records_hint`, and `display_records`. Neither allowlist may include `Latitude`, `Longitude`, `XCoordinate`, or `YCoordinate`.
3. **Register**: Add the tool to the registry:
   ```python
   registry.register(YourNewMunicipalTool())
   ```
4. **Route, contract and evaluate**: Add a routing rule that separates it from overlapping tools, its layer to `contracts/arcgis_layers.json`, synthetic records to `evaluation/data/`, and labeled cases before tuning the prompt.

The intent router will automatically ingest the new tool description and route relevant inquiries without altering core ReAct execution logic.

---

## Academic Proposal

For the full ASU CSE 598 Capstone Proposal—including formal problem definition, user personas, success criteria, and quantitative evaluation plan (TCSR, RAGAS Faithfulness & Relevancy)—see [docs/capstone_proposal.md](docs/capstone_proposal.md).

---

## License & Attribution

- **Software License**: [MIT License](LICENSE)
- **Municipal Data**: City of Tempe Open Data Portal ([data.tempe.gov](https://data.tempe.gov/))
- **Student**: Siddanagouda Patil (`spati193@asu.edu`)
