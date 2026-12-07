# Security policy

AI Data Analyst runs SQL and Python code that an AI writes, so security is part of
the design, not an extra. This page explains how to report a problem, what happens
after you report it, and how the app protects you.

## Supported versions

Security fixes go into the `main` branch and ship in the next release.

| Version | Supported |
| --- | --- |
| Latest release | Yes |
| `main` branch | Yes |
| Older releases | No |

If you use an older release, please upgrade to the latest one.

## Reporting a vulnerability

**Please do not open a public issue, pull request or discussion for a security
problem.** A public report shows everyone how to attack the app before a fix
exists.

Report it privately with GitHub's private vulnerability reporting instead:

1. Open the repository's **Security** tab.
2. Click **Report a vulnerability**.
3. Fill in the form and submit it.

You can also open the form directly:
<https://github.com/MITRAKER/ai-data-analyst/security/advisories/new>

The report stays private between you and the maintainer while the problem is
fixed.

Examples of what to report:

- SQL other than a single read-only `SELECT` that gets past the SQL guard.
- SQL that reads or writes files, or changes DuckDB's settings.
- AI-written Python that gets around the sandbox checks or its limits.
- A way to read the API key, the Postgres password or other secrets.
- A way to make the Postgres import change the database, connect to another
  server, or import a table it should refuse.
- A weakness in the CI or release workflows, for example a way to run code with
  the workflows' permissions.

The known limits described under [Security model](#security-model) are not new
vulnerabilities. A way around one of the protection layers is.

## What to include in a report

- What the problem is, and what an attacker could do with it.
- The version or commit you tested.
- Steps to reproduce it, ideally with the smallest input that shows the problem:
  a CSV file, a SQL query, a question for the agent or a piece of Python code.
- Any logs or error output.
- Your idea for a fix, if you have one.
- Whether you want to be credited, and under which name.

Please remove API keys and personal data from everything you send. Made-up data
or `data/sample_sales.csv` works well for examples.

## What to expect

This is a personal project, so responses are best effort. The aim is to:

- acknowledge your report within 7 days;
- tell you whether the problem is confirmed, and what the plan is;
- keep you informed while the fix is in progress;
- credit you in the published advisory, unless you prefer not to be named.

The fix ships in a new release. A GitHub security advisory describes the problem,
and `CHANGELOG.md` lists the fix under "Security". Please keep the details private
until then.

## Security model

The AI writes SQL and Python, and the app runs them. The AI can make mistakes.
Text inside an uploaded file can also try to trick it into doing something
harmful; this is called prompt injection. So the app treats every query and every
piece of code from the AI as untrusted, and checks it with several independent
layers. This is called defense in depth: if one layer fails, the next one still
protects you.

### SQL

1. **Parsed, not pattern-matched.** DuckDB's own parser splits the SQL into
   statements and reports the type of each one. Only a single `SELECT` statement
   is allowed. A text check could be fooled by `SELECT 1; DROP TABLE sales`. The
   parser sees two statements, so the query is refused.
2. **No access to files.** DuckDB runs with external file access disabled, so SQL
   cannot read or write files on the server, for example with
   `read_csv('/etc/passwd')` or `COPY ... TO`. DuckDB's configuration is locked,
   so SQL cannot turn that setting back on.
3. **Capped results.** Every result is capped at a maximum number of rows. A flag
   in the result says when rows were cut off, so one query cannot return millions
   of rows. DuckDB also runs with a memory limit, and a query that runs too long
   is stopped.

### Python

4. **Checked before it runs.** The app parses the code into a syntax tree (AST)
   and inspects it before anything runs. Imports must be on an allow-list, such as
   `pandas`, `numpy` and `math`, and a name imported from one of them must not be
   private (`from random import _os` is refused). Dangerous built-ins, such as
   `open`, `eval`, `exec` and `__import__`, are banned. So are file and network
   methods, such as `read_csv` and `to_csv`, and the doors to Python's internals,
   such as frames and the `builtins` module.
5. **Run in a separate, locked-down process.** The code runs in a new process of
   the same Python interpreter, never inside the server itself. It starts in an
   empty working directory, and its environment holds no secrets. Just before the
   code starts, that process limits itself: CPU time, memory, no writing to files,
   no new file descriptors at all (so it cannot open a file or a network
   connection, even after closing one it already has), and no new processes or
   threads. A wall-clock time limit stops it from the outside.
6. **Watched while it runs.** An audit hook
   ([PEP 578](https://peps.python.org/pep-0578/)) in that process refuses opening
   files, starting programs, sending signals, sockets, `ctypes`, asking another
   Python process to run a script, changing the limits, and importing modules
   that could get around them. Once the code starts, it cannot load any module
   written in C that was not loaded before, not even one built into Python
   itself. The process never loads the modules that start a second Python
   interpreter inside it (a subinterpreter), because code there would run
   without the hook. Python also removes the hook when it shuts down, so the
   process ends at once when the code is done, without that shutdown. If the
   code blocks that way out, the hook ends the process itself, just before
   Python would remove it. Only the code's printed output and error messages
   come back.

A check of the syntax tree can never be complete, because Python is a very
flexible language. So layers 5 and 6 do not rely on it: the tests run code that
the check would refuse, and check that it still fails. For example, that code
closes a file descriptor to open a file, tries to send a signal to the server or
to make a module built into Python, or leaves code behind to run after the hook
is gone.

### The web UI

The web page shows what the agent wrote, and the agent read your data. So the
web UI treats every answer from the network as untrusted, too, and it keeps
other websites out:

7. **One way in.** The browser talks only to the web UI's own server. That
   server passes on only the eight calls the page needs: list, upload and
   describe datasets, check whether the agent is ready, ask a question, and,
   for Postgres, read the settings, import the tables and remove the
   snapshots. `POST /query`, which runs any SQL it gets, is not one of them.
   The import passes on no body: which database and which tables come only
   from the API's own settings, never from the page. In Docker Compose, the
   API publishes no port, so only the web UI's server can reach it, and the
   API needs no CORS settings.
8. **Only for the app's own page.** Every website you visit runs code in the
   same browser as the app. The web UI's server (`frontend/src/lib/guard.ts`)
   refuses the two tricks such a site could use:
   - A *cross-site request*: the other site's page makes your browser send an
     upload, a question, an import or a removal to the app. It can't read the
     answer, but it could replace a dataset with fake numbers, spend your API
     credits, or keep your database busy with imports. The browser names the
     sender in the `Sec-Fetch-Site` and `Origin` headers, so the server
     refuses any of these from another origin (403). A question must also be
     sent as JSON (415 otherwise): a page from another site may send JSON only
     with the server's permission, which it never gets.
   - *DNS rebinding*: the other site points its own host name at `127.0.0.1`,
     so the browser treats the app as part of that site, and its page could
     read your data. Each request still carries that name in its `Host`
     header, so the server answers only to `localhost`, `127.0.0.1` and
     `[::1]` (421 otherwise). It checks every page, prefetches included, and
     every route except `/api/health`, which only says that the server is up.
     Static files, such as the page's scripts, hold no data, so they are not
     checked. To open the app under another name, add that name to
     `ALLOWED_HOSTS`. Behind a reverse proxy, the proxy must pass the `Host`
     header on as the browser sent it, port included (in nginx,
     `proxy_set_header Host $http_host;`, in Apache, `ProxyPreserveHost On`),
     because the server compares it with the `Origin` header.

   The API refuses both tricks too (`BrowserCheck` in `backend/app/main.py`),
   wherever it runs. That matters with `make run`, where your browser can reach
   it: a POST or a DELETE from another website's page gets 403, and any host
   name but `localhost`, `127.0.0.1` and `[::1]` gets 421, on every route but
   `/health`, which only says that the server is up. `ALLOWED_HOSTS` adds names
   to both servers. In Docker Compose, `compose.yaml` adds `api`, the name the
   web UI's server calls the API by; the API's Docker image reads no `.env`
   file, so pass any other name with `docker run -e ALLOWED_HOSTS=...`.
9. **Checked before use.** The page checks the shape of every response and every
   streamed event at run time before it uses them. Uploads and questions that
   are too large are refused by the web UI's server, from their
   `Content-Length`, before anything is passed on.
10. **Text, never HTML.** Answers, SQL, code and table cells are always shown as
    text. The page has its own small Markdown renderer, which builds page
    elements and never HTML strings, so markup in an answer shows up as
    characters and never runs. Charts get the same care: Plotly reads a few
    HTML tags in a chart's text, such as links and styles, so the page escapes
    `&`, `<` and `>` in every string of a chart before Plotly draws it. A CSV
    cell can't put a link on the page.
11. **A strict Content-Security-Policy.** Every page, including the
    page-not-found page, gets a new random nonce, and only scripts that carry
    it may run. The API's routes send JSON, never a page, so their policy
    allows nothing at all. Other headers stop other sites from showing the page
    in a frame (clickjacking) and stop browsers from guessing content types.
    Charts need inline styles, so styles are less strict than scripts.

### Your Postgres database

The app can import tables from your own Postgres database (see `.env.example`).
The agent never runs SQL on Postgres: the app copies the tables you choose into
DuckDB as read-only snapshots, and the agent analyzes the copies. A read-only
transaction alone would not be enough: a read-only `SELECT` can still end other
sessions (`pg_terminate_backend`), send notifications (`pg_notify`) and take
locks, and prompt injection could talk the agent into writing such SQL. The
code is in `backend/app/postgres.py`.

12. **Settings from the environment only.** `POSTGRES_URL` comes from the
    environment or the `.env` file, never from a web request. So nobody can make
    the app connect to another server, and the password never passes through
    the browser. Error messages never show the host, the user or the password,
    and the log shows the password as `***`.
13. **Verified TLS by default.** The connection uses TLS and checks the server's
    certificate and host name (`sslmode=verify-full`), against the certificate
    authorities that the `certifi` package lists. So nobody on the network can
    read the rows or pretend to be your database. Some cloud databases, such as
    Amazon RDS, sign their certificates with their own certificate authority:
    download its file, and add `sslrootcert=/path/to/ca.pem` to the URL. In
    Docker Compose, put the file next to `compose.yaml`, and mount it with a
    `compose.override.yaml`, which Compose reads by itself:

    ```yaml
    services:
      api:
        volumes:
          - ./ca.pem:/certs/ca.pem:ro
    ```

    and use `sslrootcert=/certs/ca.pem`. Turn TLS off (`sslmode=disable`) only
    for a database on your own computer or private network. `sslmode=prefer`
    and `sslmode=allow` fall back to no TLS without a word, for example when
    someone on the network answers that the server has none, and the password
    then travels in the clear. So `GET /postgres` reports them as `off`, like
    `disable`.
14. **A few fixed queries, in one read-only snapshot.** Postgres runs only the
    app's own queries. Table and column names are always quoted, never pasted
    in, and only Postgres's own functions are used (`search_path` is
    `pg_catalog`), so a function in your schema can't stand in for one of them.
    No code that someone else wrote runs either. A type counts as Postgres's own
    only when it lives in `pg_catalog`, where only a superuser can create one,
    whatever its name: anyone who may create objects in a schema can create an
    enum named `bool` there. A domain counts as the type at the bottom of its
    chain of domains, up to 16 deep. A column of any other type, such as an
    enum, is written as text by the type's output function and never cast,
    because the type's owner may define a cast that runs any SQL, inside the
    import and as its role. The settings (the `search_path`, the time limits,
    and how text, dates, times and numbers are written) are set again before
    every table, and checked after it. A view that you list, or a row-level
    security policy, runs its own SQL while the rows are read: if it changed
    them, values may have been read wrong, and the import stops. Text always
    comes as UTF-8, even when the role's own setting asks for another
    encoding, and the import stops as soon as Postgres sends anything else.
    One `REPEATABLE READ READ ONLY` transaction reads every table, so all of
    them come from the same moment, and nothing can be written. Each query may
    run for 1 minute, wait 5 seconds for a lock, and sit idle for 2 minutes.
15. **A role that may only read.** The app refuses to import as a superuser,
    as a role with the powers `CREATEROLE`, `CREATEDB`, `BYPASSRLS` or
    `REPLICATION`, or as a member of a powerful role, such as
    `pg_signal_backend` (ends other sessions), `pg_maintain` (may lock any
    table), `pg_checkpoint` (may make the server write everything to disk at
    once), `pg_database_owner` (the database's owner) or a cloud's admin role,
    such as `rds_superuser`. It also refuses a role that
    owns anything in the database, such as a table, a schema or a type: an
    owner may change or drop what it owns, and with it what depends on it,
    such as a column of its type. And it refuses a role that holds any right
    beyond reading anywhere in the database: on a table, view, sequence or
    column, any right but `SELECT`; on a schema or on the database, `CREATE`;
    on a large object, `UPDATE`; and anywhere, the right to grant its rights
    to others. Rights given to `PUBLIC` count too. The whole database counts,
    not only the tables you import, because a change reaches a table in many
    ways: a delete from a parent table deletes rows of its partitions,
    Postgres writes through a view into its table, and a foreign key may
    delete rows in another table. Every role counts that the login is a member
    of, because a member may use its rights or become it with `SET ROLE`. So
    does the login itself when it acts as another role
    (`options=-c role=analyst`), because it may switch back at any time.
    Row-level security still applies to the role.
16. **Only the tables you trust.** Without `POSTGRES_TABLES`, the app imports
    only tables that belong to the database's owner or to a role in
    `POSTGRES_OWNERS`, and never views. A view runs its own SQL when it is
    read, so a view is imported only when you list it. The same goes for the
    row-level security policies of a table: their SQL runs as the role that
    reads the table, so they are as trusted as the table's owner.
17. **Limits.** At most 20 tables per import. Per table, at most 1,000,000
    rows, 10,000,000 cells and 50 MB of text, and 40,000,000 cells and 200 MB
    of text for all the tables together. An import may take 4 minutes; then
    its query is cancelled. Imports run one at a time, at least 15 seconds
    apart.
18. **All or nothing.** The rows wait in a staging area first. The new
    snapshots then replace the old ones in one DuckDB transaction, or nothing
    changes. Each snapshot's note says where and when it was taken, and what
    changed on the way, such as values DuckDB can't store.

Postgres checks the role's rights itself, so give the app a role that may only
read the tables it needs. Run this in `psql` as an administrator, with your
database's name and your tables. `\password` asks for the new role's password
(make it long and random), so it never lands in your shell's history:

```sql
CREATE ROLE analyst LOGIN;
\password analyst
ALTER ROLE analyst SET default_transaction_read_only = on;
GRANT CONNECT ON DATABASE shop TO analyst;
GRANT USAGE ON SCHEMA public TO analyst;
GRANT SELECT ON public.orders, public.customers TO analyst;
-- Or only some columns: GRANT SELECT (id, total, created_at) ON public.orders TO analyst;
```

Keep the role on its own: it must own nothing, and hold no right beyond
reading anywhere in the database, and so must every role that it is a member
of. Rights given to `PUBLIC` count for every role. On Postgres 14 or older,
`PUBLIC` may create tables in the schema `public`, so the import refuses every
role there until you run `REVOKE CREATE ON SCHEMA public FROM PUBLIC;`, which
is the default since Postgres 15. When the import names an object where
`PUBLIC` holds a right beyond reading, every role may use that right: revoke
it.

The import reads every row of a table. On a busy production database, import
from a replica, or list a view that sums the rows up.

### What these layers do not do

These layers reduce the risk. They are not a perfect sandbox. All the limits are
set by the app itself, inside your normal operating system: there is no
container or virtual machine around the code. Code that found a way past all of
them, for example through a bug in Python itself, would run as the same
operating-system user as the server, on the same machine. The root user is
exempt from the limit on new processes, so do not run the app as root. The
Docker image runs it as an ordinary user.

That is a reasonable trade-off when you run the app on your own computer, with
your own data and your own API key. A multi-user deployment should add
container-level isolation around the code runner, for example gVisor or
Firecracker (a lightweight virtual machine), with no network access.

Also keep in mind:

- **No login.** Neither the web UI nor the API has authentication or rate
  limits. Anyone who can reach them can upload data, import your Postgres
  tables, read every dataset and ask the agent questions, which spends your
  API credits. Layer 8 keeps other
  websites from doing this through your browser, but not a program that can
  reach the server itself. Run them on your own computer, or put authentication
  in front of them before other people can reach them. Docker Compose publishes
  the web UI on `127.0.0.1` only, so other computers on your network can't open
  it.
- **Size limits.** Uploads, SQL text, query results and the number of datasets
  all have size limits, so one request cannot make the app grow without bound.
- **A limited agent loop.** The agent stops after a fixed number of steps, so a
  confused agent cannot loop, and spend money, forever.
- **Code in your database still runs.** A view that you list, and the
  row-level security policies of a table, run their own SQL as the import's
  role while the rows are read. Layer 14 stops the import when that code
  leaves the settings changed, but not when it changes them and changes them
  back, and it can't see what else the code does with the role's rights, such
  as calling a function that runs with its owner's rights
  (`SECURITY DEFINER`). So list only views whose code you trust: like the
  tables' owners, they decide what lands in the snapshot.
- **Your rows go to Anthropic.** To answer, the agent sends column names, a few
  sample rows and query results to the Claude API, for a Postgres snapshot just
  as for a CSV file. Import only tables that you may share with it. Text in a
  table can also hold prompt injection, like text in a CSV file: the agent
  can't reach Postgres, and its SQL and Python go through the layers above.
- **Non-root containers.** Both Docker images run their app as an ordinary
  user, not as root. The installed code belongs to root, so the apps cannot
  change their own code. In Docker Compose, both containers are also read-only,
  have no Linux capabilities, and can't gain new rights. CI starts the images
  on every pull request and checks all of this.

## Secrets

- The app reads `ANTHROPIC_API_KEY` from the environment, or from a `.env` file.
  To create one, copy `.env.example` to `.env` and add your key. `.env` is listed
  in `.gitignore`, so git ignores it. `POSTGRES_URL` holds your database's
  password, so it belongs there too.
- Never commit keys, tokens or passwords: not in code, tests, notebooks,
  screenshots or issue reports. The tests use a fake Claude client and never need
  a key.
- The detect-secrets and detect-private-key hooks look for keys, tokens,
  passwords and private keys before each commit, and CI runs them on every file
  of every pull request. GitHub's secret scanning also checks the repository and
  its whole history; it knows the format of Anthropic API keys. Turn on **push
  protection** (repository **Settings** > **Advanced Security**) so GitHub
  blocks a push that contains one. These checks are a safety net, not a
  guarantee.
- The Docker image never contains your key. Pass it in when you start a container
  with `-e ANTHROPIC_API_KEY`. With no value after the name, Docker copies the key
  from your shell, so it does not appear in the command either.

### If a key leaks

1. **Revoke it immediately** in the Anthropic Console (now called the Claude
   Console), on the API keys page: <https://platform.claude.com/settings/keys>.
   Assume someone copied the key as soon as it was exposed, because automated
   tools scan public repositories for keys all the time. Then create a new key and
   put it in your `.env` file.
2. **Then remove it from the git history.** Deleting the key in a new commit is
   not enough, because older commits still contain it. Follow GitHub's guide
   [Removing sensitive data from a repository](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository).
   Revoking the key is what protects you. Cleaning the history stops the old key
   from staying in the repository.
3. **Check your usage** in the Console for requests you did not make.

If you find someone else's key in this repository, do not use it. Report it
privately, as described in [Reporting a vulnerability](#reporting-a-vulnerability).

## Automated security checks

- **Ruff's `S` rules**, the Bandit security checks, run in pre-commit and in CI.
- **CodeQL** analyzes the Python code, the TypeScript code and the GitHub
  Actions workflows on every pull request and once a week. Findings appear in
  the **Security** tab.
- **pip-audit** checks the Python dependencies for known vulnerabilities in CI.
  Run it yourself with `make security`.
- **npm audit** does the same for the web UI's packages, and
  `npm audit signatures` checks that each one carries the npm registry's
  signature. Install scripts are turned off, so a package can't run code when
  it is installed.
- **Dependabot** opens weekly pull requests to update the Python and npm
  packages, the GitHub Actions and the Docker base images. It waits until a new version is 7
  days old, because a hacked release is usually found and removed within days.
  Security updates, for a version with a known vulnerability, do not wait, but
  only when **Dependabot security updates** is turned on (repository
  **Settings** > **Advanced Security**).
- **zizmor** checks the GitHub Actions workflows for security mistakes, such as
  script injection or tokens with too many permissions, before each commit and
  in CI.
- **Least privilege in CI.** Every workflow gives its token only the permissions
  it needs, mostly read-only. The Demo workflow splits its work in two: the job
  that holds the API key may only read, and the job that pushes the new GIF to
  a branch never sees the key and runs no code from the repository or from a
  package. The workflows use only GitHub's own actions;
  everything else is plain shell commands. To build the image for ARM computers,
  the release job also runs Docker's own build tools from container images:
  BuildKit, and the QEMU installer `tonistiigi/binfmt`, which needs full rights
  on the runner and is therefore pinned to one exact build by its digest.
- **detect-secrets** and **detect-private-key** scan for secrets, as described
  above.
- **Release images** come with a provenance record (how and from what the image
  was built) and an SBOM (the list of every package in it).
