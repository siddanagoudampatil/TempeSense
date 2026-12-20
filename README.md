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
- **Dates and Source Coverage**: "today", "this weekend", and explicit date ranges become validated date predicates in Phoenix time, and dated answers say whether coverage for the requested days is confirmed (see [Dates and Coverage](#dates-and-coverage)).
- **Exact Counts and Grounded Answers**: "How many …" questions get the source's own server-side count instead of a listing, and every answer is rendered from the validated request and the ArcGIS response, citing the layer, filter, dates, and returned record IDs, with no extra LLM call (see [Counts and Answers](#counts-and-answers)).
- **Zero-Authentication Public REST Connectivity**: Fetches authentic feature attributes directly from official City of Tempe ArcGIS FeatureServers.

---

## Supported Municipal Services

| Tool Identifier | Municipal Domain | Public ArcGIS Endpoint | Key Query Fields |
| :--- | :--- | :--- | :--- |
| `query_tempe_general_offenses` | **Public Safety & Police Reports** | [General_Offenses FeatureServer/0](https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/General_Offenses_(Open_Data)/FeatureServer/0/query) | `PlaceName`, `ObfuscatedAddress`, `CharacterArea`, `OffenseCustom`, `PostalCode` |
| `query_tempe_street_closures` | **Traffic & Active Barricades** | [traffic_control_restrictions FeatureServer/0](https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/traffic_control_restrictions/FeatureServer/0/query) | `StreetLocation`, `LocationFrom`, `LocationTo`, `RestrictionType`, `WorkType`, `PermitStatus` |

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

### 3. Environment Configuration

Copy the example environment file and configure your LLM provider:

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

# Bypass routing by specifying an explicit tool
python3 run_municipal_agent.py --query "Show active work on Mill Ave" --tool query_tempe_street_closures
```

Each run prints an `[ANSWER]` section when ArcGIS answered, then a `[RUN OUTCOME]` section. When the original query returns no records and the relaxed query finds some, the output says so, lists each changed argument (for example `where: old -> new`), and labels the records as broader results. The CLI exits with `0` for `success` or `no_results`, `1` for any other outcome (including `outside_coverage`, `unsupported_date`, and `unsupported_question`), and `2` when the LLM is not configured.

### Query Contract

`build_query_request` in `run_municipal_agent.py` is the only way a query reaches ArcGIS. A query that breaks the contract is never sent.

- **Filter (`where`)**: `1=1`, or predicates on allowed fields combined with `AND`, `OR`, `NOT`, and parentheses. Supported predicates are `=`, `<>` (`!=` is rewritten), `<`, `<=`, `>`, `>=`, `[NOT] LIKE 'pattern'`, `[NOT] IN (...)`, `[NOT] BETWEEN x AND y`, and `IS [NOT] NULL`. Literals are single-quoted strings (`''` escapes a quote), numbers, or `TIMESTAMP 'YYYY-MM-DD HH:MM:SS'` (UTC, like the layers' date fields). Functions, subqueries, comments, semicolons, double quotes, arithmetic, and field-to-field comparisons are rejected. The validated clause is re-rendered with canonical field names before it is sent.
- **Output fields (`out_fields`)**: Every field must be in the tool's `output_fields` allowlist. `*` expands to that allowlist, so it never requests the restricted location fields, and response attributes outside the requested fields are dropped.
- **Sort (`order_by_fields`)**: Up to three `Field [ASC|DESC]` items, each in the tool's `sortable_fields`. An omitted or empty sort still defaults to `OBJECTID DESC`. A sort on any other field is no longer silently replaced with `OBJECTID DESC`: it is rejected like any other contract violation and enters the correction path. In the initial extraction the LLM gets one guardrail correction before anything is sent. In a repair the run ends as `query_rejected`, and in a relaxation the original empty result is kept.
- **Record count**: 1–50.
- **Dates**: when the question names dates, the tool's date predicate is ANDed onto the filter and the combined clause is validated again. The LLM's filter may not reference the tool's date fields in that case, so no attempt (correction, repair, or relaxation) can drop or change the requested dates.

### Dates and Coverage

Supported date inputs, all in Phoenix local time (`America/Phoenix`, UTC−7 all year) and inclusive of both ends:

| You ask | Requested days |
| :--- | :--- |
| `today` | The current Phoenix date |
| `this weekend` | Saturday and Sunday of the current week: the coming weekend Monday–Friday, the current one on Saturday or Sunday |
| `on 2026-12-05`, `12/5/2026` | That single day |
| `from 2026-12-01 to 2026-12-07`, `between 12/1/2026 and 12/7/2026`, `2026-12-01 through 2026-12-07` | Every day from the first through the last |

Other date expressions end the run as `unsupported_date` before any LLM extraction or ArcGIS request, rather than being silently ignored. The message gives a supported form to use instead:

| You ask | Message |
| :--- | :--- |
| `December 5`, `Dec 5th`, `5th of December`, `December 5, 2027` | `'December 5' is not a supported date format; write it as 2026-12-05` |
| `in 2026`, `during 2025`, `March 2026`, `in December` | `'in 2026' is not supported; ask for a range such as from 2026-01-01 to 2026-12-31` |
| `yesterday`, `tomorrow`, `next weekend`, `last week`, `this month`, `on Saturday`, `last Friday` | `'next weekend' is not a supported date phrase; use 'today', 'this weekend', or a date such as 2026-12-16` |

Invalid dates, reversed ranges, and more than one date expression are rejected the same way. Bare numbers are not dates: street numbers (`2026 E Apache Blvd`, including after "in"), ZIP codes, record IDs, and counts such as "top 10" are left in the question.

How each tool applies the days:

- **General Offenses** (`OccurrenceDatetime`): records whose occurrence time falls from Phoenix midnight of the first day up to, but not including, Phoenix midnight after the last day.
- **Street Closures** (`StartDate`, `EndDate`): closures whose date span overlaps any requested day. The layer stores both dates as Phoenix midnight. The overlap rule rests on two assumptions that Tempe does not document and that were inferred from the data: `EndDate` is **inclusive** (the last active day, so a closure ending Saturday counts for "this weekend"), and a missing `EndDate` means the closure is **ongoing**. Daily work hours (`HoursFrom`, `HoursTo`) are not considered.

The date predicate is part of every query in a dated run, including corrections, the repair, and zero-result relaxation. Relaxation may change other filters but never the requested dates.

For a dated question the agent first requests the layer's metadata (`<layer>?f=json`, counted toward the ArcGIS budget) and separates three things:

- **Reported span:** the layer's `timeInfo.timeExtent`, present on time-enabled layers. Each bound counts as the whole Phoenix day it falls on. ArcGIS reports it for any time-enabled layer, and it may only be the range of dates that happen to exist, so on its own it never confirms coverage.
- **Confirmed coverage:** the days for which the source holds every record. A reported span counts as confirmed only when the tool sets `time_extent_confirms_coverage = True`, which is allowed only when the publisher states that the time extent is that complete span. Neither Tempe tool sets it.
- **Last edit time** (`editingInfo.dataLastEditDate`): shown separately and never treated as coverage. TempeSense also never infers coverage from the dates of returned rows.

| Coverage | Meaning | What the run does |
| :--- | :--- | :--- |
| `confirmed` | Confirmed coverage includes every requested day | Queries normally; zero rows are reported as "No matching records were found" |
| `partial` | Confirmed coverage includes only some requested days | Queries all requested days and names which days are covered and which are unconfirmed |
| `outside` | Confirmed coverage includes none of the requested days | Stops before querying records: outcome `outside_coverage`, explaining that the source cannot answer for those dates |
| `unconfirmed` | Only a reported span, an edit time, nothing, or failed metadata | Queries normally and states what is known. Zero rows are reported as "The feed returned no matching records …", followed by "Coverage for … is unconfirmed, so this does not show that no such records exist." |

A reported span that ends before the requested dates is still `unconfirmed`: the records query runs, and the summary notes that the reported span does not include those dates. Neither live Tempe layer is time-enabled today, so live dated questions report coverage as `unconfirmed`.

### Counts and Answers

A clear request for one total ("how many …", "the number of …", "count …") runs in **count mode**; every other question keeps the listing behavior.

A count for each group ("How many closures per street?", "How many closures on each street?", "How many offenses by month?", "… grouped by beat") is not supported, because one total would misstate it. The run ends as `unsupported_question` before routing, so it makes no LLM call and no ArcGIS request, and suggests a total count or a listing instead, for example: `Counts for each group ('per street') are not supported. Ask for one total instead, such as "How many closures?", or ask for a listing of the records.` Without `--tool`, the result's `tool` is `null` because no tool was chosen. Grouping words in a listing ("Show closures on each of these streets") do not trigger this, and neither do questions that explicitly ask for one total ("How many thefts in total across these neighborhoods?", "the combined number of …", "overall"). Detection is rule-based; wording that is neither clearly grouped nor clearly a single total is counted as one total.

A count sends ArcGIS one `returnCountOnly=true` request built by `build_count_request`. It carries the same validated filter and date predicate a listing would use, passes the same validation boundary, and shares the run budget, guardrail correction, and repair. Listing-only parameters (`outFields`, `orderByFields`, `resultRecordCount`) are not sent, so the count covers every matching record rather than the 50-row listing limit. Then:

- **Result fields:** the count is in `count` (with `mode: "count"`); `record_count` and `records` still describe listed rows only, so for a count they are `0` and `[]`. Listings report `mode: "list"` and `count: null`. The rendered text is in `answer`. All earlier result keys are unchanged.
- **Zero:** a count of `0` is a valid answer (`success`) and is never broadened.
- **Missing or malformed count** (absent, a string, negative, a boolean): `upstream_error`, never `0`.
- **Coverage:** an exact count says how many records the feed holds for the filter, not that the feed is complete. With `partial` or `unconfirmed` coverage, the answer says the total may be incomplete for the unconfirmed days.

The `[ANSWER]` text is rendered only from the validated request and the ArcGIS response, without another LLM call. A count answer states the count, the source layer, the applied filter and dates, and a coverage caveat when one applies; ArcGIS parameter names such as `returnCountOnly` stay in the diagnostic `[STEP 3]` output. A listing answer names the source layer, the filter that was sent, and the date window, states how many records are displayed, and cites the record IDs returned (`PrimaryKey` for General Offenses, `PermitNumber` for Street Closures). Records without an ID are counted as such rather than given one. A listing that fills its record limit says the source may hold more and suggests asking "how many" for the source's total, which is not called exact because coverage may be unconfirmed. Broader results name the original filter that returned nothing.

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
pytest -v                               # 326 passed, 5 skipped
TEMPESENSE_BLOCK_NETWORK=1 pytest -v    # 327 passed, 4 skipped (as in CI)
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
| `closures_grouped_count_unsupported.json` | Street Closures | "How many closures per street this weekend?" ends as `unsupported_question` with no LLM call and no ArcGIS request, and suggests a total count or a listing (`test_counts_and_answers.py` covers the same refusal without `--tool`, before routing) |

A request matches a fixture entry only if the endpoint and every parameter value match (`where`, `orderByFields`, `outFields`, and the rest); parameter order does not matter. Identical requests receive their recorded responses in order. An unexpected request, an unused fixture response, or an unused scripted LLM reply fails the scenario; there is no network fallback. Fixtures are synthetic (record IDs start with `SYN-`) and hold no credentials, headers, prompts, or live municipal records; `test_replay.py` enforces this.

### Live Checks (Opt-In)

Four checks in `test_baseline.py` call the live City of Tempe ArcGIS services (two also reach the configured LLM gateway). They are skipped unless you opt in:

```bash
TEMPESENSE_LIVE_TESTS=1 pytest test_baseline.py -v
```

Do not combine this with `TEMPESENSE_BLOCK_NETWORK=1`; pytest refuses that combination. `python3 test_baseline.py` still runs the baseline checks without pytest and honors `TEMPESENSE_LIVE_TESTS`.

### Continuous Integration

`.github/workflows/ci.yml` runs on pushes to `main` and pull requests targeting `main`, on Python 3.10 and 3.12. After installing `requirements.txt`, it runs the offline suite with `TEMPESENSE_BLOCK_NETWORK=1`, then runs `replay_scenarios.py` twice and fails if the two outputs differ. CI needs no credentials, and live checks never run there.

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
├── .github/workflows/ci.yml    # Offline CI on Python 3.10 and 3.12
├── requirements.txt            # Project dependencies (requests, pydantic, openai, pytest)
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

1. **Define Schema & Args**: Subclass `pydantic.BaseModel` with typed query parameters (`where`, `out_fields`, `result_record_count`, `order_by_fields`).
2. **Implement Tool**: Subclass `BaseMunicipalTool` and define `name`, `endpoint`, `valid_schema_fields`, `output_fields` (allowlist for projections and filters), `sortable_fields`, `record_id_field` (the stable ID answers cite), `system_prompt`, `zero_records_hint`, and `display_records`. Neither allowlist may include `Latitude`, `Longitude`, `XCoordinate`, or `YCoordinate`.
3. **Register**: Add the tool to the registry:
   ```python
   registry.register(YourNewMunicipalTool())
   ```

The intent router will automatically ingest the new tool description and route relevant inquiries without altering core ReAct execution logic.

---

## Academic Proposal

For the full ASU CSE 598 Capstone Proposal—including formal problem definition, user personas, success criteria, and quantitative evaluation plan (TCSR, RAGAS Faithfulness & Relevancy)—see [docs/capstone_proposal.md](docs/capstone_proposal.md).

---

## License & Attribution

- **Software License**: [MIT License](LICENSE)
- **Municipal Data**: City of Tempe Open Data Portal ([data.tempe.gov](https://data.tempe.gov/))
- **Student**: Siddanagouda Patil (`spati193@asu.edu`)
