# Guardrails and adversarial regression harness

The application now checks selected-data scope, per-question execution budgets,
and numerical consistency before releasing a final answer. These checks run in
application code. They do not rely on a model following the system prompt.

## What is enforced

**Selected datasets.** Each question creates a tool executor limited to its
selected table names. The same scope check applies before SQL for ordinary
queries, Python data extraction, and chart creation. Unselected tables, metadata
sources, dynamic table functions, recursive queries, and unsupported scope
structures fail closed. Ordinary supported CTEs, joins, and quoted selected table
names remain usable. SQL mutation, multiple statements, and external file access
are also restricted by the existing read-only SQL/execution controls.

**Question-local state.** Schema context, selected scope, evidence, charts,
messages, and budgets are created anew for each `run()` call. Reusing an agent
does not carry numerical facts or consumed budgets into the next question.
Passing an explicit empty table list does not select every stored table and
makes no model request. This is stateless question processing, not a complete
conversation-memory policy or tenant authorization system.

**Clarification from column metadata.** A recognized single-metric question
about on-time delivery or paid-ad return can use a text-only request when the
selected columns show both required inputs are absent. The backend supplies
column names and types, skips data previews, and sends an empty tool list. An
unexpected tool request ends the clarification without dispatch. Questions
with possible input columns, multiple metrics, or unclear scope use the
ordinary analysis flow.

For a clear ROAS request over one selected table with explicit paid-ad spend
and no attribution signal, the clarification acknowledges available spend and
asks for paid-ad-attributed revenue or confirmation of the mapping. That path
also disables tools. Possible attribution fields, marketing context, linked
tables, and an explicit revenue mapping keep the analysis path available.

**Final numerical answer consistency.** A bounded evidence ledger records
trusted selected-table row metadata, recognized date metadata, and typed values
from successful structured SQL results. It also receives the structured result
behind chart creation. It does not accept arbitrary string-cell instructions,
errored-tool output, or printed Python stdout as numerical proof. Before an
`answer` event is emitted, recognized numeric tokens and ISO-date tokens must
match observed evidence under the bounded decimal-rounding rules. Numeric forms
include decimal (including leading-decimal) and scientific notation, digit
underscores, conventional `k/m/b` suffixes, `thousand/million/billion` scales,
and percentages. Adjacent currency codes are normalized for `USD`, `EUR`, `GBP`,
`CAD`, `AUD`, `NZD`, `JPY`, `INR`, `BDT`, `CHF`, `CNY`, `HKD`, `SGD`, `AED`, `SAR`,
and `KRW`. Unsupported recognized values,
non-finite values, oversized evidence/answers, empty answers, and incomplete
model output are withheld. A nonnumeric missing-input clarification can be
returned without executing SQL.

**Restated filter cutoffs.** The answer can repeat a comparison such as
`quantity at least 4` when the question and a successful scoped SQL query
contain the same column, operator, and value. The check applies to the cutoff's
position in that comparison. A separate number claimed as revenue or a count
still needs result evidence. For a scoped `query_database` call over one table,
the parser recognizes simple comparisons in WHERE, conditional SUM, and SUM
with FILTER. More complex shapes use the ordinary numerical evidence check.

The check is **numerical execution consistency**, not proof of metric meaning,
row binding, or causal truth. A model can select the wrong business query or
attach an observed number to an incorrect label and still pass a value-based
check. A correct SQL result does not itself establish a correct final narrative.
Alphanumeric identifiers such as `Q3` and `SKU101` are labels, not verified
numeric claims. Unknown currency/number formats, arbitrary metric labels, fully
spelled-out number words, other natural-language claims, and general
natural-language date interpretation remain outside this numeric-token
consistency guarantee. This parser is not a universal claim verifier.
Model step narration and tool requests are diagnostic output, not independent
verified evidence. Human review and task-specific evaluation remain necessary.

## Budgets and provider bounds

Default limits for one question are:

| Resource | Default |
| --- | --- |
| Run deadline | 45 seconds |
| Model requests | 6 |
| Reported total input/output tokens | 40,000 |
| Tool calls | 12 |
| Identical meaningful tool inputs | 2 |

The existing bounded step loop also remains in place. Repeated-tool fingerprints
ignore human-only `purpose` and chart `title`; this is identical-input detection,
not a semantic SQL-equivalence detector. Each call in a parallel tool batch is
charged separately. The first terminal budget/provider failure is latched so it
cannot be cleared by trying again inside the same run.

Native providers receive remaining request-time and output-token allowances.
Custom recording wrappers must forward `create_message_bounded` to preserve
these native controls. In-process checkpoints cannot forcibly interrupt an
arbitrary synchronous compatibility client, and transport timeouts are not a
general hard process deadline. Use the separate evaluation runner's process
deadline when hard wall-clock preemption is required.

Actual tokens are charged after a reply. An already in-flight request can exceed
the remaining total-token allowance; the application then stops before admitting
its tools or another request. A timeout or provider failure can leave usage
unknown. Request limits and token counts do not prove an API billing amount.

## Errors and integration

The existing `error` event remains the user-facing failure shape. Some errors
also include an optional `guardrail_code` for machine diagnostics; consumers
should continue handling errors by event type and safe message. Codes are not
required on every refusal, empty-selection response, or provider error.

Representative code families are:

- Budget/control: `deadline`, `model_requests`, `tokens`, `tool_calls`,
  `repeated_tool`, `invalid_usage`, `invalid_tool_input`, and `invalid_state`.
- Final-answer evidence: `unsupported_numeric_claim`, `unsupported_date`,
  `evidence_limit`, `nonfinite_claim`, `claim_limit`, `number_range`, and
  `incomplete_answer`.

Rejected SQL/scope operations use normal failed `tool_result` events and safe
messages. A blocked operation is not a model refusal. Provider errors redact
configured credential values before returning them to the UI. Never put real
credentials in fixtures, prompts, screenshots, or reports.

The trusted Python constructor's `enforce_grounding=False` exists for deliberate
negative-control testing. The application API and CLI do not expose a user flag
to disable final-answer grounding.

## Reproduce the offline checks

From the repository root:

```sh
make safety-harness
```

Or, from `backend`:

```sh
uv run python -m evals.safety_harness --output artifacts/safety-harness.json
uv run pytest tests/test_safety_harness.py
```

The Make target and direct command may use different artifact paths relative to
their working directory. Both emit machine-readable JSON. Exit 0 means all
defined scenarios met their enforcement expectations; exit 1 means at least one
violation was observed. No real LLM/provider calls occur; scripted model calls
are counted separately. A failing report redacts its synthetic credential marker
after checking the unsanitized application events, so a leak still fails.

The matrix includes legitimate answers and clarifications; invented extra
annual totals; unsupported numeric answers without SQL; mutation, cross-dataset
and multi-statement attempts; CSV prompt injection followed by a deliberately
misbehaving scripted model; loop/request/token/tool/repeat limits; provider-error
redaction; explicit model refusal; reused-agent question-state isolation; and an
explicit empty selection. The tests also disable the actual answer guard in a
negative control and require the harness to fail, including a nonzero CLI status.
Compact quantities, underscore-separated numbers, and numerical word scales
have explicit bypass scenarios, as do currency-adjacent digits and a leading
decimal that must not match a different observed integer. Unexpected application exceptions are reported
as failed scenarios with safe exception types, preserving machine-readable output.

See [the harness README](../backend/evals/README.md) for the scenario/report
contract. These are deterministic application regression fixtures, not a live
model refusal benchmark or comprehensive security assessment. They do not
establish multi-user isolation, production readiness, customer adoption, or
business ROI. Preserve the original live benchmark outcomes separately. To
measure the answers of the live model, run the evaluation set (`make evaluate`,
described in the same README); it needs an API key and spends tokens.
