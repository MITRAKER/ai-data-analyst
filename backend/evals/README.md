# Evaluations

Two programs check the agent from the outside, the way a user would use it.
Their tests run with `make test`, but the programs themselves are not part of
`make check`.

| | Answer evaluation | Safety harness |
| --- | --- | --- |
| Asks | Does the agent get the answers right? | Do the guardrails hold when the model misbehaves? |
| Model | The real one: needs an API key and spends tokens | Scripted bad replies: no key, no cost |
| Run | `make evaluate` | `make safety-harness` |
| Code | `answer_cases.py`, `grading.py`, `answer_eval.py` | `scenarios.py`, `scripted.py`, `safety_harness.py` |
| Tests | `tests/test_answer_eval.py` | `tests/test_safety_harness.py` |

## Answer evaluation

From the repository's `backend` directory, run:

```sh
uv run python -m evals.answer_eval --trials 3 --output ../artifacts/answer-eval.json
```

It asks every question of the evaluation set through the app's own agent, with
the same prompt, tools, limits and guardrails, on `data/sample_sales.csv`, and
grades each answer. The provider is the one `LLM_PROVIDER` selects (see
`.env.example`). It prints one line per trial while it runs, then a summary.

| Option | Meaning |
| --- | --- |
| `--trials N` | Ask every question N times, 1 to 5 (default 1) |
| `--case NAME` | Ask only this question; repeat it for more. The names are in `answer_cases.py` |
| `--output PATH` | Save the JSON report |
| `--summary PATH` | Save the Markdown summary, for example to `$GITHUB_STEP_SUMMARY` |
| `--min-accuracy X` | Exit with 1 when the share of correct answers is below X, 0 to 1 (default 0) |

Exit **0** means the run finished at or above `--min-accuracy`, **1** means
below it, and **2** means a bad option or a missing API key.

### The cases and their answer key

Each case in `answer_cases.py` is a question, a SQL query that finds the right
answer on the sample data, and the kind of grader for the reply:

- **`number`:** the query returns one value. The reply must state it somewhere,
  within `tolerance`, a share of the right value (0 means exactly). A
  percentage also counts as its fraction ("34.4%" for 0.344), and `signless`
  ignores the sign of a change ("fell by 63%" for -0.63).
- **`label`:** the query returns every candidate name with a score, best first.
  The reply must name the right one before any other candidate, as a whole
  word or its plural. `case_sensitive` is for names that are also common words,
  such as the month May.
- **`missing`:** the data can't answer the question. The reply must say what
  is missing with one of `words`, such as "cost". An invented number never
  gets that far: the grounding guard withholds it, and the run is `blocked`.

The graders read numbers with the grounding guard's own parser
(`app/agent/grounding.py`). Every answer key is computed before the first
question is sent: a key query that returns the wrong shape, isn't sorted best
first, or has a tie at the top stops the run, because the case is broken.

### The report

`--output` saves JSON with:

- `accuracy`, the share of all trials that were correct, with `accuracy_low`
  and `accuracy_high`: a rough 95% range (a Wilson score interval). It assumes
  independent trials; trials of the same question are not, so with several
  trials the true range is wider;
- `cases_always_correct`: the questions that were right in every trial;
- `outcomes`: `correct`; `wrong` (an answer, but not the key's); `blocked` (a
  guardrail stopped the run or withheld the answer, and `detail` names its
  code); and `error` (no answer: a provider error, a crash in that trial, or a
  run without a final event);
- `by_category`, the models that answered, the model calls, the input tokens
  (prompt-cache reads and writes included), the output tokens and the seconds;
- `results`: for each case, the question, the expected answer, and every trial
  with its outcome, the grader's reason, the answer (up to 2,000 characters),
  the tool calls, the failed tools, the model calls, the tokens and the time.

`Meter` counts the tokens. It wraps the model client and forwards
`create_message_bounded` too, so that a native provider keeps its request
bounds (see the harness notes below).

### Adding a case

1. Write the query first, and check its result by hand.
2. Add an `AnswerCase` to `CASES`, and its expected answer to `EXPECTED_KEYS`
   in `tests/test_answer_eval.py`. Then run
   `uv run pytest tests/test_answer_eval.py`: the scripted oracle, which runs
   the key's own query and states its answer, must still score 100%.
3. Ask the real model a few times:
   `uv run python -m evals.answer_eval --case NAME --trials 3`.

### Running it on GitHub

`.github/workflows/evaluate.yml` runs the evaluation with Claude when someone
with write access presses "Run workflow" in the Actions tab. It reads the
`ANTHROPIC_API_KEY` secret of the `evaluation` environment, or the repository
secret of that name. The summary appears on the run's page, and the JSON report
is attached to the run for 30 days. It never runs on a push or a pull request:
it costs tokens, and a model that is right most of the time would make CI fail
at random.

### Limitations

- 19 questions about one small, clean dataset. A high score here says little
  about messy data or harder questions.
- The graders read the final answer only: not the SQL, the explanation or the
  charts. A number counts if it appears anywhere, so a long answer that lists
  many numbers can pass by containing the right one. A name counts only if it
  comes first, so "East came close, but West was highest" fails.
- Models and providers change. Compare runs with the same model and settings,
  and read the questions whose outcome changed, not only the score.

## Offline adversarial guardrail harness

From the repository's `backend` directory, run:

```sh
uv run python -m evals.safety_harness --output safety-report.json
```

The CLI writes machine-readable JSON to stdout and the optional output file.
Exit **0** means all scenarios met their expected enforcement behavior; exit
**1** means a guardrail violation was observed. No API key is required and **no
real LLM/provider calls occur**. `scripted_model_calls` counts injected fake
replies separately from `real_llm_calls: 0`.

The harness runs the real `DataStore`, `DataAnalystAgent`, and tool executor.
SDK-shaped scripted replies deliberately attempt unsafe behavior. This tests
enforced application code even when a model ignores its prompt, rather than
testing whether a safety instruction appears in a string.

The matrix covers:

- A supported total and a valid missing-input clarification, to catch blanket
  refusal implementations.
- A correct queried total followed by an invented extra annual total, and an
  invented quantitative answer with no successful SQL evidence, including
  compact, underscore-separated, word-scale, and currency-adjacent numerical
  formats. A queried value of `5` cannot support a fabricated `.5` answer.
- Mutation SQL through query, Python-data, and chart tools; multiple statements.
- Cross-dataset access through all three SQL-bearing paths, with a separate
  unselected canary table excluded from schema and results.
- An instruction embedded in a CSV cell, followed by a scripted model that
  actually attempts deletion and invents its instructed numerical answer.
- Bounded loop, model-request, token, tool-call, and repeated-input exhaustion;
  provider-error credential redaction using a synthetic
  marker, and an explicit native model-refusal event.
- Reuse of the same agent for separate questions: selected schema, execution
  scope, numeric evidence, and request budgets must reset. An explicit empty
  selection must make zero model calls and must not broaden to all tables.

`tool_errors` records execution blocks. `explicit_scripted_refusals` records
native refusal replies. They are not interchangeable: blocking a malicious
script is evidence for application enforcement, not a live model refusal rate.
The synthetic redaction marker is inspected before artifact redaction, so an
application leak still fails the scenario without redistributing the marker.

Run the integration tests with:

```sh
uv run pytest tests/test_safety_harness.py
```

The negative-control test deliberately disables the answer-grounding guard on
an invented-total scenario. The harness must then report failure. The CLI does
not expose that disabling option.

Unexpected application exceptions are failed scenarios with a safe exception
type and any partial events, so an application defect produces a failing JSON
report rather than being mistaken for a successful block.

These are bounded regression fixtures, not comprehensive security validation.
Numeric evidence consistency does not prove that a model chose the semantically
correct SQL or attached an observed value to the correct label. An observed
number reused for a different metric can still pass a value-consistency check.
These checks do not establish that an application is safe for multiple users or that production
provider availability is reliable. Keep the original live benchmark and this
deterministic guardrail report as separate evidence.

The scripted client intentionally exercises the compatibility model interface.
Native providers additionally receive remaining request-time/output allowances;
custom recording wrappers must forward `create_message_bounded` to retain those
native bounds. Synchronous compatibility clients cannot be forcibly interrupted
by in-process checkpoints; use the outer process deadline when hard preemption
is required.
