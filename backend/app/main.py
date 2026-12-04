"""The web API (FastAPI).

Endpoints:
  GET  /health                     -> is the server up?
  POST /datasets                   -> upload a CSV, get its schema back
  GET  /datasets                   -> list uploaded datasets
  GET  /datasets/{name}            -> schema, row count and sample rows
  POST /query                      -> run one read-only SQL query
  GET  /agent/status               -> can the agent answer questions?
  POST /ask                        -> ask the AI agent a question
  POST /ask/stream                 -> the same, with each step sent as it happens
  GET  /postgres                   -> can tables be imported from Postgres? The last import
  POST /postgres/import            -> import (or refresh) snapshots of the Postgres tables
  DELETE /postgres/snapshots       -> remove the snapshots of Postgres tables

The agent calls the same DataStore methods as its "tools".

Browsers never call this API directly. The web UI's server forwards their
requests (see frontend/src/app/api/), so the API needs no CORS settings and
can stay on a private network. Like the web UI's server, it still refuses
requests that another website could make a browser send (`BrowserCheck`),
for when it runs on its own, with `make run`.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated, Final, TypedDict
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field, StringConstraints

from app import __version__
from app.agent.charts import Chart
from app.agent.events import AgentEvent, error_event
from app.agent.llm import AgentConfigError, LLMClient, llm_client_from_env
from app.agent.orchestrator import DataAnalystAgent
from app.config import load_dotenv
from app.datastore import MAX_UPLOAD_BYTES, DatasetError, DatasetInfo, DataStore, QueryPayload
from app.invariants import InvariantError
from app.postgres import (
    SNAPSHOT_NOTE,
    ImportBusyError,
    ImportResult,
    PostgresConfigError,
    PostgresError,
    PostgresImporter,
    PsycopgConnector,
    Tls,
    settings_from_env,
    sql_name,
    tls_status,
)
from app.sql_guard import MAX_SQL_CHARS, UnsafeSQLError

logger = logging.getLogger(__name__)

MAX_QUERY_ROWS = 5_000
MAX_QUESTION_CHARS = 2_000
MAX_DATASETS_PER_QUESTION = 50

# The host names the API always answers to: this computer's own. Docker Compose
# adds "api", the name the web UI's server calls it by, with ALLOWED_HOSTS.
LOCAL_HOSTS: Final = ("localhost", "127.0.0.1", "[::1]")
# A host name, or an IPv6 address in brackets, and an optional port.
HOST_HEADER: Final = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9._-]+)(?::\d{1,5})?", re.IGNORECASE)


class QueryRequest(BaseModel):
    """Pydantic validates the JSON body: wrong types or out-of-range values -> 422."""

    sql: str = Field(
        max_length=MAX_SQL_CHARS,
        examples=["SELECT region, SUM(revenue) FROM sales GROUP BY 1"],
    )
    max_rows: int = Field(200, ge=1, le=MAX_QUERY_ROWS)


class AskRequest(BaseModel):
    """A question for the agent, optionally limited to some datasets."""

    # Spaces around the question are removed first, so "   " is too short (422).
    question: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=3, max_length=MAX_QUESTION_CHARS),
    ]
    datasets: list[str] | None = Field(
        None,
        max_length=MAX_DATASETS_PER_QUESTION,
        description="Limit to these datasets (default: all).",
    )


class AskResponse(TypedDict):
    """The agent's answer, its charts and every step it took."""

    ok: bool
    answer: str
    charts: list[Chart]
    steps: list[AgentEvent]


class AgentStatus(TypedDict):
    """Whether the agent can answer questions, and if not, why."""

    ready: bool
    detail: str


class PostgresStatus(TypedDict):
    """Whether tables can be imported from Postgres, what from, and the last import.

    It never holds the host, port, user or database of POSTGRES_URL.
    """

    configured: bool
    detail: str  # why tables can't be imported, if they can't
    tls: Tls | None  # how the connection is protected
    tables: list[str]  # POSTGRES_TABLES, as SQL writes them
    schemas: list[str]  # where tables are found, without POSTGRES_TABLES
    last_import: ImportResult | None  # since the server started


class RemovedSnapshots(TypedDict):
    """The snapshots that were removed."""

    removed: list[str]


@dataclass(frozen=True, slots=True)
class Services:
    """What the routes need: the datastore, the model client, Postgres and the host names."""

    store: DataStore
    llm: LLMClient | None
    llm_problem: str = ""
    hosts: frozenset[str] = frozenset(LOCAL_HOSTS)
    postgres: PostgresImporter | None = None
    postgres_problem: str = "POSTGRES_URL is not set."


def services(request: Request) -> Services:
    """The Services object that create_app() stored on the app."""
    found = request.app.state.services
    if not isinstance(found, Services):
        raise InvariantError("create_app() must set app.state.services")
    return found


def allowed_hosts(setting: str) -> frozenset[str]:
    """This computer's names, plus the comma-separated names in `setting` (ALLOWED_HOSTS)."""
    extra = (name.strip().lower() for name in setting.split(","))
    return frozenset((*LOCAL_HOSTS, *(name for name in extra if name)))


def sent_from_other_site(request: Request, host: str) -> bool:
    """Did a browser send this request from another website's page?

    Browsers send `Sec-Fetch-Site` to localhost and https addresses, and
    `Origin` with every POST ("null" when hidden, which is refused).
    """
    site = request.headers.get("sec-fetch-site")
    origin = request.headers.get("origin")
    return (site is not None and site != "same-origin") or (
        origin is not None and urlsplit(origin).netloc.lower() != host
    )


class BrowserCheck:
    """Refuses a request that another website could make the user's browser send.

    Every route but /health depends on this check. Browsers never need to call
    the API: the web UI's server does, from Node.js. Still, the API may run on
    its own, with `make run`, and a browser on this computer could then reach
    it. So, like the web UI's server (frontend/src/lib/guard.ts), the API
    refuses:

    - a host name it doesn't know (421). Another website could point its own
      name at this computer (DNS rebinding), and its page could then read the
      answers;
    - a POST that a browser sent from another website's page (403). That page
      can't read the answer, but it could upload a dataset, or spend your API
      credits. The browser names the sender in `Sec-Fetch-Site` and `Origin`.
      The interactive docs at /docs send same-origin requests, and programs
      such as curl or the web UI's server send neither header, so they pass.
    """

    def __init__(self, request: Request) -> None:
        host = request.headers.get("host", "").lower()
        found = HOST_HEADER.fullmatch(host)
        if found is None or found.group(1) not in services(request).hosts:
            raise HTTPException(
                421,
                "The API only answers to localhost. To call it by another name, add that "
                "name to the API's ALLOWED_HOSTS.",
            )
        # Reading needs no more checks: another website's page can't read the answer.
        if request.method not in {"GET", "HEAD"} and sent_from_other_site(request, host):
            raise HTTPException(403, "Requests from other websites are not allowed.")


# /health holds no data, so it answers to any host name: a health check may
# call the API by its IP address. Every other route checks the request first.
probes = APIRouter()
router = APIRouter(dependencies=[Depends(BrowserCheck)])


@probes.get("/health")
def health() -> dict[str, str]:
    """Is the server up?"""
    return {"status": "ok"}


@router.post("/datasets", status_code=201)
def upload_dataset(request: Request, file: UploadFile) -> DatasetInfo:
    """Upload a CSV file and get its schema back."""
    filename = file.filename or ""
    if not filename.lower().endswith(".csv"):
        raise HTTPException(400, "Please upload a .csv file.")
    # Read at most one byte more than allowed: enough to know the file is too big.
    content = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"File is larger than {MAX_UPLOAD_BYTES // 2**20} MB.")
    try:
        return services(request).store.load_csv(filename, content)
    except DatasetError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/datasets")
def list_datasets(request: Request) -> dict[str, list[str]]:
    """List uploaded datasets."""
    return {"datasets": services(request).store.list_tables()}


@router.get("/datasets/{name}")
def get_dataset(name: str, request: Request) -> DatasetInfo:
    """Schema, row count and sample rows of one dataset."""
    try:
        return services(request).store.describe(name)
    except DatasetError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/query")
def query(body: QueryRequest, request: Request) -> QueryPayload:
    """Run one read-only SQL query."""
    try:
        return services(request).store.run_query(body.sql, body.max_rows)
    except UnsafeSQLError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/agent/status")
def agent_status(request: Request) -> AgentStatus:
    """Can the agent answer questions? If not, `detail` says why."""
    found = services(request)
    if found.llm is None:
        return AgentStatus(ready=False, detail=found.llm_problem)
    return AgentStatus(ready=True, detail="")


@router.get("/postgres")
def postgres_status(request: Request) -> PostgresStatus:
    """Can tables be imported from Postgres? If not, `detail` says why."""
    importer = services(request).postgres
    if importer is None:
        return PostgresStatus(
            configured=False,
            detail=services(request).postgres_problem,
            tls=None,
            tables=[],
            schemas=[],
            last_import=None,
        )
    settings = importer.settings
    return PostgresStatus(
        configured=True,
        detail="",
        tls=tls_status(settings.url),
        tables=[table.label for table in settings.tables],
        schemas=[sql_name(schema) for schema in settings.schemas],
        last_import=importer.last_result,
    )


@router.post("/postgres/import")
def import_postgres(request: Request) -> ImportResult:
    """Copy the chosen Postgres tables into DuckDB, as snapshots named pg_<table>.

    Importing again refreshes the snapshots: the new ones replace all the old
    ones at once. If one table can't be imported, nothing changes, and the
    error names the table.
    """
    found = services(request)
    if found.postgres is None:
        raise HTTPException(503, f"Postgres import unavailable: {found.postgres_problem}")
    try:
        result = found.postgres.run(found.store)
    except ImportBusyError as exc:
        raise HTTPException(409, str(exc)) from exc
    except PostgresError as exc:
        raise HTTPException(502, str(exc)) from exc
    except DatasetError as exc:  # a name that a CSV file has, or too many datasets
        raise HTTPException(409, str(exc)) from exc
    logger.info(
        "Imported %d Postgres tables, removed %d older snapshots",
        len(result["tables"]),
        len(result["removed"]),
    )
    return result


@router.delete("/postgres/snapshots")
def delete_snapshots(request: Request) -> RemovedSnapshots:
    """Remove every snapshot of a Postgres table. Uploaded CSV files stay."""
    removed = services(request).store.drop_marked(SNAPSHOT_NOTE)
    return RemovedSnapshots(removed=removed)


class AgentRun:
    """A question that passed every check, ready for the agent to answer.

    /ask and /ask/stream declare `Annotated[AgentRun, Depends()]`, so FastAPI
    builds an AgentRun from the request before the endpoint runs. A question
    the agent can't answer gets a plain HTTP error here, and a stream never
    starts for it.
    """

    def __init__(self, body: AskRequest, request: Request) -> None:
        found = services(request)
        if found.llm is None:
            raise HTTPException(503, f"Agent unavailable: {found.llm_problem}")
        if body.datasets:
            unknown = sorted(set(body.datasets) - set(found.store.list_tables()))
            if unknown:
                raise HTTPException(404, f"Unknown dataset(s): {unknown}")
        self._agent = DataAnalystAgent(found.store, found.llm)
        self._question = body.question
        self._datasets = body.datasets

    def events(self) -> Iterator[AgentEvent]:
        """Run the agent, one event per step. The last one is an answer or an error."""
        return self._agent.run(self._question, self._datasets)


@router.post("/ask")
def ask(run: Annotated[AgentRun, Depends()]) -> AskResponse:
    """Run the agent to completion and return every step plus the final answer."""
    return summarize(list(run.events()))


@router.post("/ask/stream", response_class=EventSourceResponse)
def ask_stream(run: Annotated[AgentRun, Depends()]) -> Iterator[ServerSentEvent]:
    """Run the agent and send each step as a Server-Sent Event, as it happens.

    Each event is named after its type (`tool_call`, `answer`, ...), and its
    data is the event as JSON, the same as one item of `steps` from /ask. The
    last event is always `answer` or `error`. While the agent waits for Claude,
    FastAPI sends a `: ping` comment every 15 seconds, so that no proxy closes
    the quiet connection. If the client disconnects, the agent stops after the
    step it is on, so it doesn't keep spending API credits.
    """
    try:
        for event in run.events():
            yield ServerSentEvent(data=event, event=event["type"])
    except Exception:
        # Fault boundary: the stream has started, so an HTTP error is no longer
        # possible. Log the bug for us, and still end with an `error` event.
        logger.exception("The agent failed during /ask/stream")
        failed = error_event("The agent failed unexpectedly. Please try again.")
        yield ServerSentEvent(data=failed, event="error")


def summarize(events: list[AgentEvent]) -> AskResponse:
    """Turn the agent's events into the /ask response."""
    if not events:
        raise InvariantError("the agent must yield at least one event")
    final, steps = events[-1], events[:-1]
    if final["type"] == "answer":
        return AskResponse(ok=True, answer=final["text"], charts=final["charts"], steps=steps)
    if final["type"] == "error":
        return AskResponse(ok=False, answer=final["message"], charts=final["charts"], steps=steps)
    raise InvariantError(f"the last event must be an answer or an error, got {final['type']}")


def llm_from_env() -> tuple[LLMClient | None, str]:
    """The selected provider client, or None and the reason it can't be built."""
    try:
        client = llm_client_from_env()
    except AgentConfigError as exc:
        return None, str(exc)
    return client, ""


def postgres_from_env() -> tuple[PostgresImporter | None, str]:
    """The Postgres importer, or None and the reason it can't be built."""
    try:
        settings = settings_from_env()
    except PostgresConfigError as exc:
        return None, str(exc)
    if settings is None:
        return None, "POSTGRES_URL is not set."
    return PostgresImporter(settings, PsycopgConnector()), ""


def create_app(
    store: DataStore | None = None,
    llm: LLMClient | None = None,
    postgres: PostgresImporter | None = None,
) -> FastAPI:
    """Build the app. Tests pass an in-memory store and fakes.

    Args:
        store: Where datasets live. Default: DuckDB at DUCKDB_PATH (or in memory).
        llm: The model client. Default: the provider selected by LLM_PROVIDER.
        postgres: Imports Postgres tables. Default: from POSTGRES_URL, if it is set.
    """
    if store is None:
        store = DataStore(os.getenv("DUCKDB_PATH", ":memory:"))
    llm_problem = ""
    if llm is None:
        llm, llm_problem = llm_from_env()
    postgres_problem = ""
    if postgres is None:
        postgres, postgres_problem = postgres_from_env()
    app = FastAPI(title="AI Data Analyst", version=__version__)
    hosts = allowed_hosts(os.getenv("ALLOWED_HOSTS", ""))
    app.state.services = Services(
        store=store,
        llm=llm,
        llm_problem=llm_problem,
        hosts=hosts,
        postgres=postgres,
        postgres_problem=postgres_problem,
    )
    app.include_router(probes)
    app.include_router(router)
    return app


load_dotenv()
app = create_app()
