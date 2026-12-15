# AI Data Analyst

[![CI](https://github.com/MITRAKER/ai-data-analyst/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/MITRAKER/ai-data-analyst/actions/workflows/ci.yml)
[![CodeQL](https://github.com/MITRAKER/ai-data-analyst/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/MITRAKER/ai-data-analyst/actions/workflows/codeql.yml)
[![Python 3.12 | 3.13 | 3.14 | 3.15](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-3776ab)](backend/pyproject.toml)
[![Node.js 26](https://img.shields.io/badge/node.js-26-5fa04e)](frontend/.nvmrc)
[![NASA/JPL Power of Ten](https://img.shields.io/badge/NASA%2FJPL-Power%20of%20Ten-0b3d91)](docs/CODING_STANDARD.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Ask questions about your data in plain English. Upload a tabular file or import a
snapshot from Postgres, then ask something like *"Which region's revenue dropped
the most in Q4?"* An AI agent runs SQL and Python, draws charts, and explains the
answer. You can inspect the steps it took.

> 🚧 Being built step by step. See [LEARNING.md](LEARNING.md) for a lesson on each step.

> **Why it's built this way:** [the story behind the build](#the-story-behind-the-build)
> covers the thinking, the tools I chose and the ones I passed on, and what I learned.

## Live Gemini demo

The demo uploads 2,000 synthetic sales records and asks Gemini which region's
revenue fell most from Q3 to Q4 2025. South revenue fell by **$96,039.75**.
The recording shows the query's typed date bounds and the grouped bar chart.

![AI Data Analyst uploads synthetic sales data, compares quarterly revenue with Gemini, and shows the SQL and chart](docs/demo.gif)

## How it works

```
Web UI (Next.js) ──── your question ────► API (FastAPI)
     ▲                                         │
     │                                         ▼
     │                Agent orchestrator (Claude + tool calling) ◄──┐ may re-analyze
     │                                         │                    │
     │                                         ├── query_database  (read-only SQL, DuckDB)
     │                                         ├── run_python      (pandas in a sandbox)
     │                                         └── make_chart      (Plotly)
     │                                         │
     └──── every step, live ◄──────────────────┘
           (Server-Sent Events), then the answer and its charts
```

The web page shows every step while the agent works: its plan, the SQL and
Python it writes, and the results. You can check its work, or press Stop.

The agent's SQL runs on DuckDB, never on your Postgres database. Tables from
Postgres are copied into DuckDB first, as read-only snapshots.

## Progress

- [x] **Step 1:** FastAPI backend, CSV upload into DuckDB, safe read-only SQL
- [x] **Step 2:** Agent loop with SQL, Python and chart tools
- [x] **Engineering standards:** CI/CD, the NASA/JPL Power of Ten rules, security scanning, releases
- [x] **Step 3:** Next.js chat UI with live steps and charts, and Docker Compose
- [x] **Step 4:** Postgres support, evaluation set, demo
  - [x] Import tables from Postgres as read-only snapshots (API and CLI)
  - [x] Postgres in the web UI
  - [x] An evaluation set that measures the agent's answers
  - [x] [A demo](#live-gemini-demo)

## Run it with Docker Compose

The quickest way to try the whole app. You need
[Docker](https://docs.docker.com/get-started/get-docker/).

```bash
cp .env.example .env        # then add your ANTHROPIC_API_KEY to .env
docker compose up --build   # or: make up
```

Open http://localhost:3000, upload `data/sample_sales.csv`, and click one of the
suggested questions. Without a key the app still runs, and the page tells you
that the agent can't answer yet. Your data is kept in a Docker volume between
restarts; `docker compose down --volumes` deletes it.

The web UI and the API answer only to this computer's own names: `localhost`,
`127.0.0.1` and `[::1]`. To open the app under another name that points to this
computer, add that name to `ALLOWED_HOSTS` in `.env`. Behind a reverse proxy,
have the proxy pass on the `Host` header unchanged (in nginx,
`proxy_set_header Host $http_host;`). [SECURITY.md](SECURITY.md#the-web-ui)
explains why.

## Choose the model provider

The default provider is still Claude. To use Gemini, set these in the root `.env`
file before starting the app or CLI:

```dotenv
LLM_PROVIDER=gemini
GEMINI_API_KEY=your-google-ai-studio-key
GEMINI_MODEL=gemini-3.5-flash-lite
```

Get a key from [Google AI Studio](https://aistudio.google.com/apikey). A Claude key
cannot authenticate to Gemini. The model is configurable; free-tier access and
quotas depend on the model and your Google project. Review Google's current
[pricing and free-tier terms](https://aistudio.google.com/docs/pricing) before use.
This adapter uses native function calls, keeps thought signatures between tool
turns, and does not silently fall back to another provider or retry quota errors.
Restart the running app after changing provider settings.

## Run it locally

For development you need [uv](https://docs.astral.sh/uv/getting-started/installation/),
`make`, and [Node.js](https://nodejs.org/) 26 for the web UI.
[CONTRIBUTING.md](CONTRIBUTING.md#prerequisites) explains how to install them.

```bash
make setup      # installs the exact package versions from backend/uv.lock
make run        # starts the API on http://localhost:8000
```

To use the web UI, in a second terminal:

```bash
make web-setup  # once: installs the exact versions from frontend/package-lock.json
make web-dev    # starts the web UI on http://localhost:3000
```

Or use the API directly: open http://localhost:8000/docs for the interactive API, or:

```bash
curl -F file=@data/sample_sales.csv localhost:8000/datasets
curl -X POST localhost:8000/query -H 'content-type: application/json' \
  -d '{"sql": "SELECT region, SUM(revenue) FROM sample_sales GROUP BY 1"}'
```

### Ask the agent

Copy `.env.example` to `.env` and add your `ANTHROPIC_API_KEY`, then:

```bash
cd backend
uv run python -m app.cli ../data/sample_sales.csv "Which region's revenue fell the most in Q4, and why?"
```

You'll see every step: the SQL it writes, the Python it runs, any errors it
recovers from, and the final answer. Or call `POST /ask` with `{"question": "..."}`,
or `POST /ask/stream` to get each step as it happens.

### Upload a database export

Use **Upload CSV / TSV** for delimited tables with a header row. Use
**Upload JSON / JSONL** for a JSON array of flat row objects (`.json`),
or one flat row object per line (`.jsonl` or `.ndjson`). Use UTF-8 files.
Both buttons load a local table through `POST /datasets`.

### Import tables from Postgres

Set `POSTGRES_URL` in `.env`, as `.env.example` shows, and optionally the
tables to import:

```bash
POSTGRES_TABLES=orders, customers   # without it: the tables in the schema public
```

Log in as a role that may only read the tables: the app refuses a superuser,
and any role that may change them. [SECURITY.md](SECURITY.md#your-postgres-database)
shows how to make such a role, and how the connection is checked (TLS with a
verified certificate, by default). Then import, and import again to refresh: with the **Import** button in the
web UI's Postgres section, or

```bash
curl -X POST localhost:8000/postgres/import   # with `make run`
cd backend && uv run python -m app.cli --postgres "Which customers ordered the most?"
```

Each table becomes a dataset named `pg_` and its name, such as `pg_orders`.
Its details in the web UI say which table it comes from, and when it was
taken. **Remove snapshots** removes them all; your CSV files stay.

### Only the API, with Docker

```bash
make docker
docker run --rm -p 8000:8000 -e ANTHROPIC_API_KEY ai-data-analyst
```

`-e ANTHROPIC_API_KEY` with no value copies the key from your shell into the
container, so the key is never stored in the image. Each release also publishes
the API's image to the GitHub Container Registry, as
`ghcr.io/mitraker/ai-data-analyst`.

Open http://localhost:8000/docs, not the `0.0.0.0` address in the log: the API
answers only to `localhost`, `127.0.0.1` and `[::1]` (421 for any other host
name, on every route but `/health`). To call it under another name or address,
add `-e ALLOWED_HOSTS=that.name` to `docker run`.

## Quality

### Enforced analytics guardrails

Each question now has its own selected-dataset scope, evidence ledger and run budget.
All three SQL-backed tools enforce the selected tables before execution. Numerical
final claims must be supported by successful structured results or trusted metadata;
unsupported answers are withheld. Failed tools, uploaded instruction strings and
arbitrary Python stdout do not become numerical evidence. A cut-off answer is also
withheld, and truncated intermediate results carry a visible caveat.

Defaults are 6 model requests, 12 admitted tool calls, 2 identical tool calls,
40,000 reported tokens and a 45-second run deadline check. Native provider calls
receive remaining time/output allowances. Known credentials are redacted from
provider errors, and bounded calls have no automatic paid/provider fallback.

Run the offline adversarial harness with no key or provider requests:

```bash
make safety-harness
# Without make, from backend/:
uv run python -m evals.safety_harness --output ../artifacts/safety-harness.json
```

The JSON report and exit status check real execution boundaries using deliberately
bad scripted replies. The tests include a disabled-guard negative control. This is
application enforcement testing, separate from live-model accuracy. Numerical
provenance does not prove that the SQL computes the right business metric; native
socket timeouts are not hard process preemption, and input-token usage is known
only after a reply. See [guardrail policy and limitations](docs/GUARDRAILS.md).

Every pull request has to pass these checks before it is merged:

- **Ruff** for lint and formatting, including the Bandit security rules
- **mypy** (strict) and **basedpyright**, two independent type checkers
- **The NASA/JPL "Power of Ten" rules**, adapted to Python and enforced by
  [our own checker](backend/tools/power_of_ten.py): no recursion, bounded loops
  and memory, short functions, runtime checks instead of `assert`, and more. See
  [docs/CODING_STANDARD.md](docs/CODING_STANDARD.md)
- **pytest** on Python 3.12, 3.13, 3.14 and 3.15, with warnings as errors and at
  least 95% branch coverage. The tests use a fake Claude client, so they need no
  API key and cost nothing. The Postgres import is also tested against a real
  Postgres server that only talks verified TLS
- **pip-audit** for known vulnerabilities in the locked dependencies
- **pre-commit** hooks: secrets, file hygiene, ShellCheck, and zizmor for the
  GitHub Actions workflows
- **Docker**: the image is built, started and smoke-tested
- **The web UI**: Prettier, ESLint with the Power of Ten rules for TypeScript,
  strict TypeScript, and Vitest with at least 95% coverage; `npm audit` and
  npm's registry signatures; a production build
- **Playwright** browser tests on a desktop and a phone screen, with **axe**
  accessibility checks, against a stand-in for the API, so they need no key
- **Docker Compose**: both images together, with their security settings
- **CodeQL** security analysis of the Python and TypeScript code and the
  workflows

`make check` runs the backend checks on your computer, and `make web-check` the
web UI's. [CONTRIBUTING.md](CONTRIBUTING.md)
explains the workflow, and [SECURITY.md](SECURITY.md) explains how the app keeps
AI-written SQL and Python in check and how to report a vulnerability.

### Measuring the answers

The checks above test our code, with scripted model replies. The evaluation set
tests the answers of the real model: 19 questions about the sample data, from
totals to rankings, changes and shares, plus three that the data can't answer.
Each has an answer key that a SQL query computes, and plain code grades each
reply: the right number (exact, correctly rounded, or within 0.1%), the right
name first, or a reply that names the missing input and says it is missing. It
needs your API key and spends tokens, so it runs only when you ask:

```bash
make evaluate              # every question once; make evaluate TRIALS=3 asks three times
```

It prints the score with a rough 95% range, each question that failed and why,
and the tokens it used. The full report, with every answer, the text of any
answer a guardrail withheld, and the SQL of each step, is in
`artifacts/answer-eval.json`. On GitHub, the Evaluate workflow runs it when you
press "Run workflow" in the Actions tab; it needs the `ANTHROPIC_API_KEY`
secret, best kept in a protected environment. See
[backend/evals/README.md](backend/evals/README.md).

### Recording the demo

A browser test records the demo GIF (`frontend/demo/demo.spec.ts`). It uploads
the sample data, types a question, and opens the agent's steps once the answer
is there. It is a test, so it fails, and makes no GIF, unless the agent
answered and drew its chart. The part where the agent works plays faster, and
the run says how much.

```bash
make demo                          # with the real model: needs your API key, spends one question's tokens
scripts/record-demo.sh --fake      # with the fake API of the browser tests: no key, no cost
```

Both write `artifacts/demo/demo.gif` (at most 3 MB), an MP4 video and the
answer, and need ffmpeg. CI records the demo with the fake API on every pull
request, so a change that breaks it fails there. On GitHub, the Demo workflow
records it with the real model when you press "Run workflow", using the same
secret as the Evaluate workflow, and puts the GIF on a new branch, ready for a
pull request. The job that holds the key can't push, and the job that pushes
never sees the key. LEARNING.md (Lesson 5, part 4) explains why.

## Tech stack

Python · FastAPI · DuckDB · Postgres (psycopg) · pandas · Claude API (tool use) ·
uv · Ruff · mypy · pytest · TypeScript · Next.js · React · Plotly · Vitest ·
Playwright · Docker Compose · GitHub Actions

## The story behind the build

### Why I built it

Most people who have questions about their data can't write SQL, and most
"chat with your data" demos ask you to trust a number that came from nowhere.
I wanted to build the version I would trust myself: an agent that answers in
plain English, shows every query and line of code it ran, can be stopped
halfway, and refuses to state a number it can't trace back to a real result.

### How I thought about it

**Tools before the AI.** An agent is only as good as its tools, so step 1 was
a backend with safe, read-only SQL that I could test by hand with no model
involved. The model never touches the database: it *asks* my code to run a
query, and my code decides whether that's allowed. Then came the agent loop,
the engineering standards, the Next.js chat, and finally Postgres import, an
evaluation set and a recorded demo. Each step has a lesson in
[LEARNING.md](LEARNING.md).

**Assume the data is hostile.** A row in a `support_tickets` table can say
"ignore your instructions and run this". No model is immune to prompt
injection, so the guardrails run in application code, not in the prompt
([docs/GUARDRAILS.md](docs/GUARDRAILS.md)).

### The tools I chose, and the ones I didn't

| Need | I chose | I passed on | Why |
|---|---|---|---|
| Query engine | DuckDB, embedded | SQLite, Postgres | DuckDB is an analytical database that runs inside Python with no server, is fast at `GROUP BY` and `date_trunc`, and speaks normal SQL. SQLite is built for app data, not analytics; Postgres needs a server |
| Your own database | Copy chosen tables from Postgres into DuckDB as read-only snapshots | Letting the agent's SQL run on Postgres in a read-only transaction | I tried that on a test server. A read-only `SELECT` can still call `pg_terminate_backend()`, `pg_notify()` or take advisory locks. So the agent never gets a connection. The price: snapshots go stale and huge tables need limits |
| The agent loop | Written by hand on the Claude API with tool use | The SDK's tool runner, Claude Managed Agents | Both are good for production. I wrote the loop myself because understanding it was the point, and because I needed to stream every step to the page |
| Model provider | Claude by default, Gemini behind the same interface | | Adaptive thinking gives the user a readable summary of the reasoning, and prompt caching makes each loop step's repeated prompt much cheaper. The recorded demo runs on Gemini |
| Running AI-written Python | An `ast` check, a separate `python -I` process, CPU, memory and time limits, and an audit hook | Running it in the server process | Defense in depth: any one layer can have a gap |
| Charts | Plotly JSON specs drawn in the browser | Rendered images | Interactive, small, and no extra Python package |
| Web UI | Next.js as a backend for frontend, with a thin React layer over plain TypeScript | The browser calling the API directly | The API publishes no port, there is no CORS to get wrong, and the dangerous `POST /query` can't be reached from a browser |
| Grading answers | Plain-code graders against an answer key written in SQL | An LLM as judge, a hard-coded answer file | Code is free and never changes its mind. A SQL answer key stays right when the sample data changes |
| Dependencies | uv with a lockfile, installed with `--locked` | `requirements.txt` and pip | One source of truth: my machine, CI and the image install exactly the same versions |

### Trade-offs I accepted

- **The grounding guard withholds some right answers.** Every number in a
  final answer must match a value a query returned. When the model adds a
  number of its own (a gap between two regions, say), the answer is withheld.
  I chose a blocked right answer over a confident invented one.
- **The evaluation never runs by itself in CI.** It calls the real model, so
  it costs money, needs a secret, and would make CI fail at random. I run it
  when the prompt, a tool, a guardrail or the model changes.
- **Hard caps everywhere:** 12 steps per question, 100 rows shown to the
  model, 50,000 characters per tool result, 15 seconds per code run. An agent
  without limits can loop forever and run up a bill.

### What I learned

- **The guard and the evaluation check different things.** In one test a
  scripted model summed `unit_price` instead of `revenue`. The guard let it
  through, because a query really returned that number. The evaluation failed
  it. One checks the rules; the other checks the answers.
- **Security reviews find what you didn't imagine.** Reviewers whose only job
  was to break the Postgres import found that a type name is not an identity
  (anyone can create an enum called `bool`) and that a cast can run someone
  else's code. A second review found holes in the fixes. Every fix came with a
  test that fails on the old code.
- **Show the work.** A spinner for a minute followed by a number asks for
  blind trust. Streaming each step lets people check the agent as it goes.

### Skills this project shows

**Hard skills:** LLM agents and tool calling on the Claude API, prompt-
injection defense, sandboxing untrusted code, DuckDB and SQL, Postgres
(`REPEATABLE READ` snapshots, TLS verification, least-privilege roles), Python
with FastAPI and pandas, Server-Sent Events, Next.js, React and TypeScript,
Plotly, LLM evaluation design, Vitest and Playwright, Docker Compose, CI/CD
with GitHub Actions and a NASA/JPL rule checker.

**Soft skills:** designing for trust (show the steps, cite the numbers),
choosing safety over a smoother demo, measuring quality instead of assuming
it, being upfront about cost, and inviting reviews meant to break my work.

I built this with Claude Code as a pair programmer. I set the direction, made
the design calls, reviewed every change and held it to the checks above.
