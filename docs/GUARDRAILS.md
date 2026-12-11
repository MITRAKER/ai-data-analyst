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
`CAD`, `AUD`, `NZD`, `JPY`, `INR`, `BDT`, `CHF`, `CNY`, `HKD`, `SGD`, `AED`,
`SAR`, and `KRW`. Emphasis underscores (`_300_`) are read as spaces, so they
can't hide a number. Signs count, read where a person reads them: the Unicode
minus sign (`−300`), its superscript, heavy, small and fullwidth forms, the
hyphen, the non-breaking hyphen, the figure dash, and an en dash that starts an
amount (`–300`) are minus signs, and a sign before a currency symbol or code in
any case, before `~`, before the emphasis or code that holds the amount, or in
emphasis of its own belongs to the amount (`-$300`, `-US$300`, `-usd 300`,
`-~5%`, `**−$300**`, `+**$300**`, `**−**$300`), so none of them can match an
observed value of the other sign. A dash after a digit, or after a percent sign,
a closing bracket or closing emphasis that ends an amount, joins two amounts
(`5–15`, `5%–15%`, `5%-15%`, `(5)-3`, `−$5–−$3`), and an en dash after a word is
a separator (`**West**–$300`). `+/-` and `+-` read as `±`.

A signed amount must match an observed value with that sign. An amount written
without a sign must match an observed value as it is written, so
`Profit was $300` can't state a loss of -300, unless words attached to the
amount say that it fell: then it may also match the negative value. Those words
are a fall word right after the amount, with no rise word before the amount in
its clause unless a verb comes between them (`a 5% drop`, `$300 lower`,
`a $300 (5%) decline`, `$300 in losses`, `Raising prices caused a 5% drop`);
one before it with only small words, or a place, a period or what fell, between
(`fell by $300`, `down 5%`, `a loss of $300`, `the decline in South was $300`,
`the decline in win rate was 5%`, `the drop from Q3 to Q4 was $300`,
`the decline versus Q3 was $300`); a fall verb with its object and `by`
(`reduced gross sales of $900 by $300`, `reduced shipping costs by $300`,
`trails West by $300`); the verb of a clause that leaves its own out
(`fell by $300, and East by $100`, for up to eight such clauses in a row); or a
label (`**Decrease:** South $300`), which holds until the end of its line, the
next colon, semicolon or full stop, a contrast such as `but` or `while`, words
that start a clause about something else (`whose sales were $100`,
`which is 5%`, `sales were $100`, `as North tops West by $100`, though not
`of which South was $100`, `as well as North ($100)` or `as expected`), a word
that says which way an amount went (`North higher by $100`, `North up $100`,
`with North higher ($100)`), or a verb that takes an amount, right after it or
with `by` (`North added $100`, `North leading by $100`,
`offset by North ($100)`, `driven by a 5% tariff`, `hit by a 5% price hike`).
A verb such as `led`, `followed` or `driven` before `by` and a name with a
capital only names who (`led by Furniture ($100)`,
`led primarily by East ($100)`), and a phrase that a comma closes
(`Furniture, hampered by low inventory, at $300`) doesn't end the label either.
A clause with a word like those is its own, so
`fell by $300, and North leads by $100`, `and leads West by $100`,
`, as North tops by $100`, `, driven by a 5% tariff`, `and above plan by $100`
and `partially offset by $100` don't make the $100 a fall, and
`and larger accounts by $100` is withheld. A word counts as a verb
because of how it ends only in lower case, since `Clothing`, `United States`
and `Spring` are names, and `higher`, `larger` or `ahead` say which way an
amount went only when they take it with `by`, or in a label: `ahead of East` is
a rank, and `Greater China` and `higher-end models` are names. So are `Fall`
with a capital, which is the season (`Revenue in Fall was $300`), and `Dip`,
`Shed`, `Sink`, `Slide` and similar words with a capital after another word
(`Spinach Dip: $300`).

A rise word right after an amount makes it no fall, whatever comes before it
(`losses were $300 higher`, `a $300 increase in North`, `$300 of growth`,
`a 5% price hike`, `a 5% markup`, `5% wage inflation`, though not
`inflation-adjusted`), except after a fall verb in the same clause, where `more`
says that it fell further (`fell by $300 more than North`), `ahead of` is a time
(`fell 5% ahead of the holiday season`, but
`eased in December, roughly 5% ahead of plan` compares) and
`in the growth rate` names what fell (`a decline of 5% in the growth rate`).
The words after an amount end at a word that starts another clause, such as
`then`, `because` or `although` (`fell by $300 because costs rose`), and
`up until June` is a time, not a rise.
A fall word after a word such as `after`, `and`, `in`, `since` or `during` is an
object, not the amount's (`profit after the loss was $300`,
`Revenue since the price cut was $300`, `Revenue and discounts were $300`),
unless it is a verb in the past tense with no `was` or `is` before the amount
(`Revenue in South fell 5%`, but not `Revenue after prices dropped was $300`) or
`of` or `by` ties it to the amount (`with a loss of $300`), and `by` after a
fall word that is no verb, or that follows a verb, belongs to another word
(`Gains outpaced losses by $300`, `outpaced the decline by $300`,
`The team increased cuts by 5%`). A fall word after a rise noun, `got`,
`having` or a word that names a thing is a verb all the same
(`The price increase cut unit sales by 8%`, `Prices got cut by 10%`,
`Free shipping cut cart abandonment by 8%`), but one after `the`, `its` or a
name with `'s` is a noun (`The decline spurs sales by 5%`). A fall verb's object
ends at `more` (but not `once more`), at `ahead` or `above` (but not
`above $500`), at a word that joins or starts a clause (`yet`, `as`, `because`,
`so`, `whilst`, `who`, `which`, `that`, though not `as well as`, `such as`,
`as expected`, `as usual`, `so far`, `once again` or `yet again`), at `after`,
`before`, `since`, `despite` and `until`
(`Unit sales fell after we adjusted prices upward by 5%`, though
`up until June` is a time), at a subject such as `we`, at `to` before a verb
(`cut costs to widen margins by 5%`, but not
`reduced sales to retailers by $300`, `to wholesale customers` or
`from Q3 to Q4`), at a word such as `could`, and at a verb: one such as `left`
(`The dip left revenue above Q3 by $300`), a past tense that doesn't end in
`-ed` (`overspent`, `overtook`), a present tense from a list of about seventy
(`helps`, `tops`, and `help` after a plural: `Price cuts help sales by 5%`,
though `reduces` and `lowers` take an object:
`Management reduces support costs by 12%`), `leads`, `wins` or `adds` after a
word that isn't `the`, and a word in `-ed` or `-ing` unless it is on a short
list of words that name or describe a thing, such as `operating`, `shipping`,
`reported` or `fixed`. `hit` and `hurt` don't end it, since they say that it
fell too (`Price cuts hurt sales by 5%`). So `cut operating costs by $300` and
`reduced the reported revenue by $300` are falls,
`Price cuts widened margins by 5%`, `We cut costs widening margins by 5%` and
`Costs fell as West tops North by 5%` are not, and a fall with a word that isn't
on the list (`reduced landscaping costs by $300`) is withheld. A verb in the
present tense that isn't on the list, or that is as often a noun (`drive`,
`fuel`, `support`), is still read as part of an object or a place, so
`Price drops in North drive sales by 5%` is released over a fall of 5%, while
one before `was` is a plural (`the decline in hard drives was $300`), and a word
joined to the next by a hyphen stays in a place
(`the decline in in-store revenue was $300`).
`negative` counts with at most two words that say what was negative
(`negative growth of 5%`, `negative adjusted EBITDA of $300`), but not with a
word that joins or a verb (`negative but rose by 5%`), and `non-negative` and
`anything but negative` are no fall. A negation, perhaps with two words after
it but not `and` or `but` (`didn't fall by $300`, `did not see a $300 drop`,
`a non-loss of $300`, `far from the $300 decline many expected`, but not
`did not rise but fell 5%`), a word that says a fall was kept away
(`avoided`, `averted`, `prevented`, `escaped`, `spared`, `dodged`,
`forestalled`, `staved off`, `instead of`, `rather than`), a level
(`fell to $300`, `down from $300`, `fell from Q3 to $300`, `dropped in at $300`,
and after a fall verb without `by`, `declined, reaching $300`, `totaling`,
`standing at`, `coming to`, `amounting to` or `dipped under $300`, though after a
fall noun they give its size: `A decline totaling $300`), a rise just
before the fall word (`gain or loss: $300`), a label that names a second way or
denies a fall (`Net loss (or profit):`, `Nothing declined:`,
`Regions spared a fall:`), a verb that takes the `by` itself
(`cut prices to grow revenue by $300`, `changed by $300`,
`the price cut raised sales by $300`), a contrast
(`losses versus a $300 profit`) and a fall word elsewhere in the sentence
(`Revenue fell, and profit was $300`) don't count, and other words for a fall
(`a difference of $300`) aren't read as one, so such an answer is withheld
unless the amount carries its minus. Failing closed withholds some right
answers: `Sales of laptops fell by $5,000, and hard drives by $3,000` and
`We cut prices on tank tops by 15%`, since `drives` and `tops` are verbs as
often as nouns; a title in capitals (`## Q3 Revenue Falls 12%`);
`far from the $20 drop in Q3`, since `far from` may deny a fall that was only
expected; `led by the West region ($5)` in a label;
`Revenue fell after the launch by 5%`; `fell up until the end of June by 5%`;
`Revenue lost via markdowns totaled $5`; `We cut prices as planned by 5%`;
`reduced sales to enterprise customers by 5%`; and
`Revenue saw an adjusted decline by 5%`. A negative value in a column whose name
says that it holds falls as positive amounts (`decline`, `revenue_drop`) may be
a rise, so no fall word can state it. The guard can't see which way a query
subtracted, so it doesn't check the words around a positive value:
`fell by $300` over a rise of 300 is released, as it always was. The system
prompt asks for a change computed as new minus old, a minus only on a value that
a query returned as negative, and, for a negative value written without its
minus, words right next to it that say it fell. A spaced sign (`- $300`),
parentheses (`($300)`), a minus right after closing emphasis (`**North**−$300`,
which reads as a separator) and an invisible character between a sign and its
amount are not read as signs; the system prompt asks for a minus directly before
the number or its currency symbol.

A month label such as `2025-05`, as `strftime(col, '%Y-%m')` returns it, must be
one that a successful result or a recognized date contained, as an ISO date
must, or one whose year and month are both observed numbers (a row with the year
2025 and the month 5). That last rule is the check the guard always made, since
it used to read `2025-05` as the numbers 2025 and 5, and it is no stronger than
it was: the two numbers may come from different columns or rows. Unlike a date,
whose year, month and day also count as observed numbers, a month label adds no
numbers. A month name with its year (`May 2025`) is read like other written
dates: it counts as that month when the month is known, and otherwise only its
year must be an observed number. `May, 2025` isn't read as a month, since the
number after the comma may be a count (`In May, 2025 units were sold`).
Unsupported recognized values, non-finite values, oversized evidence/answers,
empty answers, and incomplete model output are withheld. A nonnumeric
missing-input clarification can be returned without executing SQL.

**Restated filter cutoffs.** The answer can repeat a comparison such as
`quantity at least 4` when the question and a successful scoped SQL query
contain the same column, operator, and value. The check applies to the cutoff's
position in that comparison. A separate number claimed as revenue or a count
still needs result evidence. For a scoped `query_database` call over one table,
the parser recognizes simple comparisons in WHERE, conditional SUM, and SUM
with FILTER. More complex shapes use the ordinary numerical evidence check.

In a scoped analysis, the SQL and chart tools require the query to use a selected
dataset. The app checks scope first, then asks DuckDB which tables the query
requires. A standalone calculation cannot supply a result to the evidence ledger.

The check is **numerical execution consistency**, not proof of metric meaning,
row binding, or causal truth. A model can select the wrong business query,
attach an observed number to an incorrect label, or call a positive amount a
fall in words (`fell by $300` over a rise of 300), and still pass a value-based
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
Compact quantities, underscore-separated numbers, numerical word scales and
numbers in `_italics_` have explicit bypass scenarios, as do currency-adjacent
digits, a leading decimal that must not match a different observed integer, a
minus written before a currency symbol or as the Unicode minus sign, which must
not match an observed positive value, a month label, whose month must not
support an invented number, a rise in words or in a line's label, which must
not match an observed fall, and a profit written without the minus of an
observed loss, even after a fall elsewhere in its sentence. Unexpected
application exceptions are reported
as failed scenarios with safe exception types, preserving machine-readable output.

See [the harness README](../backend/evals/README.md) for the scenario/report
contract. These are deterministic application regression fixtures, not a live
model refusal benchmark or comprehensive security assessment. They do not
establish multi-user isolation, production readiness, customer adoption, or
business ROI. Preserve the original live benchmark outcomes separately. To
measure the answers of the live model, run the evaluation set (`make evaluate`,
described in the same README); it needs an API key and spends tokens.
