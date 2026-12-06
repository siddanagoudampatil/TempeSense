# TempeSense

**Autonomous Civic Intelligence & Multi-Tool ArcGIS Agent for the City of Tempe**  
*ASU CSE 598: Agentic AI Capstone Project*

> **Final code is on the `Team-Branch` branch.** `main` holds the original baseline (commit `baddb80`), which the evaluation uses as baseline B1.

---

## Overview

**TempeSense** is an autonomous ReAct (Reasoning + Acting) agent that translates natural language inquiries from residents into grounded, schema-validated queries against live City of Tempe public ArcGIS REST APIs.

Modern municipal open-data portals are partitioned across disparate services with masked columns, spatial codes, and complex SQL parameters. TempeSense bridges this gap using:
- **Dynamic Intent Routing**: Autonomously classifies user inquiries and selects the matching municipal dataset from an extensible Tool Registry.
- **Anti-Hallucination Guardrails**: Cross-references LLM-generated SQL clauses against in-memory schema whitelists to eliminate column hallucinations before network dispatch.
- **Autonomous Error Recovery**: Employs a diagnostic self-correction loop that relaxes queries and explores alternative candidate fields when an initial search returns zero records.
- **Zero-Authentication Public REST Connectivity**: Fetches authentic feature attributes directly from official City of Tempe ArcGIS FeatureServers.
- **Scope Gate**: Refuses requests to unmask the City's masked addresses and politely declines topics with no matching dataset, before any LLM call.
- **Multi-Domain Planner**: Splits a question that covers both datasets (e.g., closures *and* thefts) into one sub-question per tool and combines the results.
- **Deterministic Date Resolution**: The LLM only names a time window ("this_weekend", "yesterday"); code converts it to exact Arizona-time timestamps.
- **Grounded Plain-English Answers**: Every record ID, date and count in the answer is copied from the returned records and re-checked, with no LLM in this step.

---

## Supported Municipal Services

| Tool Identifier | Municipal Domain | Public ArcGIS Endpoint | Key Query Fields |
| :--- | :--- | :--- | :--- |
| `query_tempe_general_offenses` | **Public Safety & Police Reports** | [General_Offenses FeatureServer/0](https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/General_Offenses_(Open_Data)/FeatureServer/0/query) | `PlaceName`, `ObfuscatedAddress`, `CharacterArea`, `OffenseCustom`, `PostalCode` |
| `query_tempe_street_closures` | **Traffic & Active Barricades** | [traffic_control_restrictions FeatureServer/0](https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/traffic_control_restrictions/FeatureServer/0/query) | `StreetLocation`, `LocationFrom`, `LocationTo`, `RestrictionType`, `WorkType`, `PermitStatus` |

Questions about other City services (e.g., recycling, code compliance) are declined with a short message instead of being routed to the wrong dataset.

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
|  [Stage 0: Scope Gate & Planner]                                                  |
|  - Refuses requests to unmask addresses; declines topics with no tool             |
|  - Splits two-topic questions into one sub-question per tool                      |
|                                                                                   |
|  [Stage 1: Intent Routing]                                                        |
|  - Evaluates query against Tool Registry descriptions                             |
|  - Maps intent to target service (e.g., query_tempe_street_closures)              |
|                                                                                   |
|  [Stage 2: Schema Reasoning & Validation]                                         |
|  - Reasons over candidate fields (corridors, cross streets, work types)           |
|  - Pydantic v2 argument validation (bounded counts, sanitized ordering)           |
|  - Validation errors are sent back to the LLM to fix (up to 3 attempts)           |
|  - Schema Guardrail: Validates SQL tokens against official field whitelist        |
|  - Date windows ("this_weekend") resolved by code in Arizona time                 |
|                                                                                   |
|  [Stage 3: Acting & Autonomous Exploration]                                       |
|  - Dispatches HTTP GET query to City of Tempe ArcGIS REST API                     |
|  - Repair Loop: ArcGIS errors are sent back to the LLM (up to 2 attempts)         |
|  - Self-Correction: Relaxes restrictive filters if zero records return            |
|    (relaxed results are labelled for the user)                                    |
|                                                                                   |
|  [Stage 4: Ingestion & Presentation]                                              |
|  - Parses authentic GeoJSON feature attributes                                    |
|  - Formats verified records in clean, domain-tailored tabular console view        |
|  - Plain-English answer with record IDs, built only from returned records         |
+-----------------------------------------------------------------------------------+
                                           |
                                           v
                  +-------------------------------------------------+
                  |         City of Tempe ArcGIS REST API           |
                  |         HTTP 200 OK | Verified Records          |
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
git checkout Team-Branch

# Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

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

Our evaluation used ASU Research Computing with `llama4-scout-17b` at temperature 0. The City of Tempe data is public, so no city key is needed.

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

# Two-domain inquiry -> planner runs both tools and combines the answers
python3 run_municipal_agent.py --query "Any construction closures on Mill Ave this weekend, and were there recent thefts nearby?"

# Privacy-protected inquiry -> refused by the scope gate
python3 run_municipal_agent.py --query "What is the exact house number for 7XX W 5th St?"
```

Each run prints its steps (tool chosen, validated query, retries, records) and ends with an `[ANSWER]`.

Example output (actual run; the scope gate runs before any LLM call):

```
[INPUT QUERY]: "What is the exact house number for 7XX W 5th St?"

[STEP 0: SCOPE GATE] REFUSED: I can't provide exact house numbers or coordinates for police
incidents. The City masks them (for example 7XX E APACHE BLVD) to protect privacy, and I don't
try to reverse that. I can still search by the masked block, street, or area.
```

---

## Testing & Verification

TempeSense includes a deterministic offline test suite covering schema validation, anti-hallucination guardrails, registry operations, heuristic intent routing, live REST connectivity, mocked ReAct execution, date windows, recovery, the scope gate, the planner, the narrator, and the evaluation harness:

```bash
# Run the full test suite via pytest
python3 -m pytest -q

# Original baseline tests only
pytest test_baseline.py -v
```

*Expected result*: `273 passed in ~3s` (no API key needed; the LLM is mocked).

| Test file | Tests | Covers |
| :--- | :--- | :--- |
| `test_baseline.py` | 13 | Original schema, guardrail, registry and routing tests |
| `test_extraction_robustness.py` | 7 | Malformed LLM output is sent back and fixed instead of crashing |
| `test_dates_and_recovery.py` | 36 | Arizona-time date windows, repair loop, zero-record recovery |
| `test_agent_guards.py` | 101 | Refusals, out-of-scope, masked blocks, unrequested date filters |
| `test_planner.py` | 12 | Splitting two-domain questions |
| `test_rolling_windows.py` | 18 | Rolling windows such as `last_90_days` and `next_2_weeks` |
| `test_narrator.py` | 41 | Plain-English answers and the grounding check |
| `test_eval_harness.py` | 38 | The evaluation harness |
| `test_report_tool.py` | 7 | The HTML test report below |

### Readable Test Report

The terminal output of pytest is hard to scan, so `tools/test_report.py` runs the same suite and writes one HTML page you can open in a browser:

```bash
python tools/test_report.py --open            # run all tests and open reports/test_report.html
python tools/test_report.py -- -k planner     # pass extra arguments to pytest after --
```

The page shows a map of every test grouped by file (one square per test, coloured by result; click a square to jump to it), each file as an expandable section with readable test names, search and pass/fail filters, the source code of each test, and the full traceback of any failure. It also prints a per-file summary in the terminal. It uses only the Python standard library, and its exit code is pytest's. A sample report from the final commit is in [`reports/test_report.html`](reports/test_report.html).

---

## Project Structure

```
├── run_municipal_agent.py      # Core ReAct engine, Tool Registry, and service implementations
├── scope_guard.py              # Scope gate: refusals, out-of-scope topics, masked-block checks
├── planner.py                  # Splits two-domain questions into one sub-question per tool
├── date_windows.py             # Named time windows -> exact Arizona-time timestamps
├── narrator.py                 # Plain-English answers with record IDs + grounding check
├── test_*.py                   # Offline test suite (273 tests)
├── tools/test_report.py        # Runs the tests and writes a readable HTML report
├── reports/test_report.html    # Sample test report
├── eval/                       # Evaluation harness: questions, gold queries, systems, metrics, report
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
2. **Implement Tool**: Subclass `BaseMunicipalTool` and define `name`, `endpoint`, `valid_schema_fields`, `system_prompt`, `zero_records_hint`, and `display_records`.
3. **Register**: Add the tool to the registry:
   ```python
   registry.register(YourNewMunicipalTool())
   ```

4. **Connect to the rest of the pipeline**: add the tool's record-ID field to `ID_FIELDS` in `narrator.py` and to `TOOLS` in `eval/config.py`, and remove its topic from `UNSUPPORTED_DOMAINS` in `scope_guard.py` (otherwise the scope gate keeps declining those questions). `planner.py` only knows the two current tools, so two-domain splitting needs cue words for the new one.

The intent router will automatically ingest the new tool description and route relevant inquiries without altering core ReAct execution logic.

---

## Evaluation

The evaluation harness in [`eval/`](eval/README.md) runs the **same questions** through three systems and scores them against ground truth pulled live from the City's ArcGIS layers.

| System | Description |
| :--- | :--- |
| **B0** | Zero-shot LLM: writes one query with no schema, validation or retries |
| **B1** | The original baseline on `main` (commit `baddb80`), unmodified |
| **Ours** | `Team-Branch` |

| Dataset | Questions | What it tests |
| :--- | :--- | :--- |
| **A**: data questions | 22 | Resident questions about offenses and closures, each with a hand-written gold query |
| **B**: regression questions | 12 | Stakeholder-reported bugs: masked addresses, refusals, out-of-scope, two-domain questions |

Because City data changes daily, the harness stores the correct *query* rather than a fixed answer and runs it live. Relative dates ("yesterday", "this weekend") resolve against one fixed clock for both the agent and the gold query.

```bash
git worktree add ../baseline-b1 baddb80      # B1 code
python -m eval.gold                          # build gold answers (internet only, no LLM key)
python -m eval.run --systems ours,b1,b0 --datasets A,B --repeats 3 --b1-path ../baseline-b1
python -m eval.report eval/results/<timestamp>
```

Results for our system (Nov 13 run, 3 repeats; full report in [`eval/RESULTS.md`](eval/RESULTS.md)):

| Metric | Dataset A | Dataset B |
| :--- | :--- | :--- |
| Tool-call success rate | 100% | 100% |
| Hallucinated-field rate | 0% | 0% |
| Correct tool chosen | 100% | 100% |
| Record-set F1 vs. gold | 0.91 | 1.00 |
| Refusal / out-of-scope correct | n/a | 100% |
| Two-domain questions correct | n/a | 0% (planner added Nov 30, after this run) |
| LLM calls per question | 3.86 | 2.08 |

---

## Known Limitations

- **Two of four services**: Code Compliance and Solid Waste are not built yet; those questions are declined.
- **Stale street closures layer**: the City has not updated it since June 15, 2026, so questions about current closures correctly return no records. Evaluation pins closure questions to June 17, 2026.
- **50-record cap**: no pagination ("show more") yet.
- **Rule-based scope gate and planner**: predictable and testable, but unusual wording can slip past them.
- **Small evaluation set**: 34 team-written questions.

---

## External Code, Models & Services

- **LLM**: `llama4-scout-17b` via ASU Research Computing (OpenAI-compatible API); any OpenAI-compatible provider works
- **Data**: City of Tempe ArcGIS REST FeatureServers (General Offenses, Traffic Control Restrictions), public and unauthenticated
- **Libraries**: `openai`, `pydantic`, `requests`, `python-dotenv`, `pytest`

---

## Academic Proposal

For the full ASU CSE 598 Capstone Proposal—including formal problem definition, user personas, success criteria, and quantitative evaluation plan (TCSR, RAGAS Faithfulness & Relevancy)—see [docs/capstone_proposal.md](docs/capstone_proposal.md).

---

## Team & Contributions

| Student | GitHub | Specific contributions | Evidence |
| :--- | :--- | :--- | :--- |
| Rahul Burjanroppa | [rburjanr](https://github.com/rburjanr) | Validation feedback loop, date windows, query repair and zero-record recovery, evaluation harness (B0/B1/ours), scope gate, planner, narrator and grounding check, most of the test suite. Milestone 1 Sections 1–2, team coordination and stakeholder communication. | [6c50267](https://github.com/siddanagoudampatil/TempeSense/commit/6c50267), [68030b6](https://github.com/siddanagoudampatil/TempeSense/commit/68030b6), [7807f99](https://github.com/siddanagoudampatil/TempeSense/commit/7807f99), [2bcd082](https://github.com/siddanagoudampatil/TempeSense/commit/2bcd082) |
| Zichen Zhao | zichen | Date handling for General Offenses and its tests. Milestone 1 Section 5 (refined baseline). Notes from the first stakeholder meeting. | [d2fb77e](https://github.com/siddanagoudampatil/TempeSense/commit/d2fb77e), [Milestone 1 report](https://docs.google.com/document/d/1VVLKH56LPPo_R7LSSBQ6aSyKe3Ag2-eo/edit?usp=sharing) |
| Shashwat (Shash) | [ShashwatSC](https://github.com/ShashwatSC) | Stronger grounding checks in the narrator for record claims. Milestone 1 Section 3 (agentic system design). | [609b983](https://github.com/siddanagoudampatil/TempeSense/commit/609b983), [Milestone 1 report](https://docs.google.com/document/d/1VVLKH56LPPo_R7LSSBQ6aSyKe3Ag2-eo/edit?usp=sharing) |
| Meng-shin | ryan91021 | Milestone 1 Section 4 (technical challenges). Summary of the first stakeholder meeting and the workflow figure used in Section 2. Created an additional dataset and completed the analysis for Milestone 2 Section 3. Designed and created the final project poster.| [Milestone 1 report](https://docs.google.com/document/d/1VVLKH56LPPo_R7LSSBQ6aSyKe3Ag2-eo/edit?usp=sharing), [Milestone 2 report](https://docs.google.com/document/d/1cjaRlTHk9tTsB2UsUGqGjXeFyk_G4JeW/edit?usp=sharing&ouid=109010755831402380098&rtpof=true&sd=true), [Poster](https://docs.google.com/presentation/d/1oLd42TabxrMQKpiapp8Bk8mBbOIDuobC/edit?usp=sharing&ouid=109010755831402380098&rtpof=true&sd=true)|
| Tristan Ma | [tristanma3](https://github.com/tristanma3) | Designed the evaluation methodology (Milestone 1, Section 6) that the evaluation harness follows. Pair-programmed with Shash on the narrator's grounding check: street, work-type and offense-type claims are now verified against the returned records, with new tests. Built the HTML test report (`tools/test_report.py`) with its tests. Reviewed Milestone 1 sections before submission. Updated the README: setup, testing, evaluation, limitations and contribution table. | [Milestone 1 report](https://docs.google.com/document/d/1VVLKH56LPPo_R7LSSBQ6aSyKe3Ag2-eo/edit?usp=sharing), [609b983](https://github.com/siddanagoudampatil/TempeSense/commit/609b983) (with Shash), [test_report.py](https://github.com/siddanagoudampatil/TempeSense/blob/Team-Branch/tools/test_report.py), [329c9f6](https://github.com/siddanagoudampatil/TempeSense/commit/329c9f6) |

---

## License & Attribution

- **Software License**: [MIT License](LICENSE)
- **Municipal Data**: City of Tempe Open Data Portal ([data.tempe.gov](https://data.tempe.gov/))
- **Student**: Siddanagouda Patil (`spati193@asu.edu`)
