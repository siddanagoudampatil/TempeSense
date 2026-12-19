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
- **Reported Outcomes**: Every run reports what happened (`success`, `no_results`, `query_rejected`, `query_failed`, `upstream_error`, `llm_unavailable`, or `budget_exhausted`) together with its LLM and ArcGIS call counts.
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

Each run ends with a `[RUN OUTCOME]` section. When the original query returns no records and the relaxed query finds some, the output says so, lists each changed argument (for example `where: old -> new`), and labels the records as broader results. The CLI exits with `0` for `success` or `no_results`, `1` for any other outcome, and `2` when the LLM is not configured.

### Query Contract

`build_query_request` in `run_municipal_agent.py` is the only way a query reaches ArcGIS. A query that breaks the contract is never sent.

- **Filter (`where`)**: `1=1`, or predicates on allowed fields combined with `AND`, `OR`, `NOT`, and parentheses. Supported predicates are `=`, `<>` (`!=` is rewritten), `<`, `<=`, `>`, `>=`, `[NOT] LIKE 'pattern'`, `[NOT] IN (...)`, `[NOT] BETWEEN x AND y`, and `IS [NOT] NULL`. Literals are single-quoted strings (`''` escapes a quote) or numbers. Functions, subqueries, comments, semicolons, double quotes, arithmetic, and field-to-field comparisons are rejected. The validated clause is re-rendered with canonical field names before it is sent.
- **Output fields (`out_fields`)**: Every field must be in the tool's `output_fields` allowlist. `*` expands to that allowlist, so it never requests the restricted location fields, and response attributes outside the requested fields are dropped.
- **Sort (`order_by_fields`)**: Up to three `Field [ASC|DESC]` items, each in the tool's `sortable_fields`. An omitted or empty sort still defaults to `OBJECTID DESC`. A sort on any other field is no longer silently replaced with `OBJECTID DESC`: it is rejected like any other contract violation and enters the correction path. In the initial extraction the LLM gets one guardrail correction before anything is sent. In a repair the run ends as `query_rejected`, and in a relaxation the original empty result is kept.
- **Record count**: 1–50.

### Run Budget

Each run shares one budget: 5 LLM calls, 3 ArcGIS requests, and a 120-second deadline. The routing call counts too.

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

The default test suite is offline and deterministic. It uses a scripted LLM and a fake ArcGIS transport (`offline_fakes.py`) to cover the query contract, run outcomes, the shared budget, registry operations, and heuristic intent routing:

```bash
pytest -v
```

*Expected result*: `124 passed, 4 skipped`.

The four skipped tests call the live City of Tempe ArcGIS services (and the configured LLM gateway). Run them explicitly with:

```bash
TEMPESENSE_LIVE_TESTS=1 pytest test_baseline.py -v
```

`python3 test_baseline.py` still runs the baseline checks without pytest and honors the same variable.

---

## Project Structure

```
├── run_municipal_agent.py      # Core ReAct engine, query contract, run budget, Tool Registry, and services
├── offline_fakes.py            # Scripted LLM and fake ArcGIS transport for tests and the demo
├── demo_offline.py             # Offline demo of run outcomes and call counts
├── test_baseline.py            # Baseline checks (live network checks are opt-in)
├── test_query_contract.py      # Query contract, response handling, and budget tests
├── test_agent_outcomes.py      # End-to-end run outcome tests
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
2. **Implement Tool**: Subclass `BaseMunicipalTool` and define `name`, `endpoint`, `valid_schema_fields`, `output_fields` (allowlist for projections and filters), `sortable_fields`, `system_prompt`, `zero_records_hint`, and `display_records`. Neither allowlist may include `Latitude`, `Longitude`, `XCoordinate`, or `YCoordinate`.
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
