# Developing Glasshouse

The technical companion to the [README](../README.md): setup, tests, the command-line tools, provisioning, configuration and logs.

## Reading order

1. [The coverage table](coverage.md): what a full ETRM does and where Glasshouse stands on each function, with the issue for everything planned.
2. [DESIGN.md](../DESIGN.md): the founding design document. What Glasshouse is, who adopts it, the architecture, the readiness ladder.
3. [SCOPE.md](../SCOPE.md): what Glasshouse is not, stated plainly.
4. [The rule file](../src/glasshouse/commit/glasshouse.morph): every fact the ledger may hold and every way it may change.
5. [Agents over MCP](mcp.md): how an AI agent connects, with two walk-throughs.
6. [The Morpholog integration contract](morpholog-integration-contract.md): how Glasshouse uses the engine underneath, the decisions that still bind, and how to take a new release or change a rule.
7. [Upgrading Morpholog](operations/upgrading-morpholog.md): the database runbook.

This page has two halves. The first is how to run and change Glasshouse: setup, checks, the command line, the API, configuration, provisioning and upgrading. The second is how it behaves: currencies, instructions, refusals and viewing the past.

## Setup

Requires Python 3.13+, [uv](https://docs.astral.sh/uv/), and Docker for a PostgreSQL (18 is the floor, with no extension; the compose file and the demo run 19, and CI runs both).

The [morpholog](https://github.com/jordan-dimov/morpholog) binary is a checksummed download, not a build: no Rust toolchain, and it is the exact release CI and the deployed image use. The install script picks the artefact for your machine and covers linux x86_64, linux arm64 and macOS on Apple Silicon. On an Intel Mac, build morpholog from source (its README) and point `GLASSHOUSE_MORPHOLOG_BIN` at the result; nothing else differs.

```bash
./scripts/install-morpholog.sh ~/.local/bin   # the pinned release
export GLASSHOUSE_MORPHOLOG_BIN=~/.local/bin/morpholog
docker compose up -d                          # PostgreSQL 19 on localhost:5432
uv sync --dev
uv run glasshouse seed --reset  # the demo book (destructive; local databases only in dev)
uv run uvicorn glasshouse.api.app:app --reload
```

The screens are under <http://localhost:8000/ui> and the API's OpenAPI page is at <http://localhost:8000/docs>.

If you already run a PostgreSQL on port 5432, the compose database cannot bind it. Change the left-hand side of the `ports` entry in `docker-compose.yml` (for example `"5433:5432"`) and set `GLASSHOUSE_DATABASE_URL=postgresql://glasshouse:glasshouse@localhost:5433/glasshouse`.

## Checks

```bash
uv run ruff format . && uv run ruff check . && uv run mypy
uv run pytest
```

`pytest` runs the pure tests always, and the live integration tests when the morpholog binary and a database are reachable (`GLASSHOUSE_TEST_DATABASE_URL`). CI runs both on every pull request, the live leg against the pinned morpholog release.

## The command line

Run as `uv run glasshouse <command>`; every command has `--help`.

| Command | What it does |
|---|---|
| `provision` | Non-destructive first boot, safe on every deploy: initialise and migrate the ledger's schema, check the rules fit the ledger, migrate the app schema, build the managed indexes, apply the inspection views. |
| `seed` | Load the demo book and verify it. `--reset` wipes first; it is refused in production, in dev on anything but a local database, and on a database a newer release has written (`--allow-downgrade` overrides that last one, for a [deliberate rollback](operations/upgrading-morpholog.md#rollback)). A plain `seed` refuses a ledger that already has history. |
| `import-trades` | Import a trades CSV (`book,trade,trade_date,counterparty,market,direction,quantity,price,delivery_start,delivery_end`, or one `delivery` column in place of the last two: `start/end` or a product such as `peak 2027-03`). The new deliveries the rows name are declared first, in one batch, then the rows go in another, each its own decision. Bad rows are quarantined and explained, never coerced. `--preview` commits nothing. |
| `import-curves` | Import a curves CSV (`market,as_of,version,period_start,price`), one price per delivery period of the market. Prices are in the currency of the market named. |
| `declare-delivery` | Put a delivery on the record without trading it (`start/end` or a product such as `peak 2027-03`), so that an agent may trade it. Prints its id. |
| `delivery` | Every window of a delivery, by its id. |
| `set-limit` | Set or replace a book's cap on its net position, in MW at any time. |
| `verify` | Check that the operational database still agrees with the ledger (five independent checks). The exit code says whether it does. |
| `checkpoint` | Record a tamper-evidence checkpoint over the audit log. |
| `mcp` | Serve the book to an AI agent over MCP, on standard input and output. `--actor` names who the agent acts as. See [mcp.md](mcp.md). |
| `evidence-export` | Write the audit history to a file a third party can verify. |
| `evidence-verify` | Verify such a file offline, with no database. |
| `prove-totals` | Write a proof of the business-day totals: an audit receipt, the record it was taken over, the rule file and a README. |
| `apply-views` | Apply the SQL inspection views on their own (`provision` already does). |

### Offering an act

An act is described once, in `src/glasshouse/acts/acts.toml`. The agents' tools and the commands are made from that description and the rulebook when the program starts. To offer another act, describe it:

```toml
[declare_market]
doors = { agents = "declare_market", command = "declare-market" }
done = "{market} in {org} is priced in {currency}"
help = """
Declare a market and the currency its prices and valuations are in."""
parameters.currency = "EUR, GBP, NOK, SEK, DKK, PLN or RON"
```

- Say only what the rulebook does not: the words, the doors, the values a caller may not choose (`fixed`), and the choices where a rule holds a closed list. Names, kinds and units come from the rulebook. A description that repeats or contradicts it stops the program from starting.
- An act nobody described is offered nowhere. The tests also list what each door offers, so add the new name there.
- A fixed value is `@today`, `@org` or `@model` (what the door holds), or made from what the caller gives (`{trade}/v1`). A caller who tries to give one is refused.
- A value that has to be read from the ledger first, such as an amended trade's next version, cannot be described. Write that act's command by hand.

## The API

Interactive documentation is served at `/docs` on a running server. Every read takes `org`, because every answer is about one organisation.

| Address | What it returns |
|---|---|
| `GET /orgs`, `/overview` | The organisations, and one organisation's books, values per currency and system state. |
| `GET /trades`, `/trades/{trade}/terms` | Trades as they stand, and every version of one trade. |
| `GET /positions` | Net MW per book, market and delivery period, with each period's start and end. |
| `GET /valuations` | Each valuation, naming the curve and trade version it used. |
| `GET /markets`, `/curves`, `/curves/diff` | Markets, curve versions, and what changed between two versions. |
| `GET /instructions` | Open orders and what each holds under its book's limit. |
| `GET /deliveries/{id}` | Every window of a delivery a trade or an order names, within the organisation. |
| `GET /audit` | Every accepted change, newest first. |
| `GET /refusals` | Recent refused proposals. Not complete; see below. |
| `POST /explain` | Whether a change would be accepted, and if not, every rule of the act that refuses it. Records nothing. |
| `/mcp` | The same book for AI agents, when a token is configured. See [mcp.md](mcp.md). |

`/trades`, `/positions` and `/valuations` also take `as_of`. There is no JSON address that records a trade yet: trades arrive by import, by the command line or through an agent.

## Configuration and logs

Configuration is environment-only, prefixed `GLASSHOUSE_`:

- `GLASSHOUSE_DATABASE_URL` (default: the compose database on localhost).
- `GLASSHOUSE_MORPHOLOG_BIN`: path to the morpholog binary.
- `GLASSHOUSE_ENVIRONMENT`: `dev`, `demo` or `production`.
- `GLASSHOUSE_DEMO_PASSWORD`: unset means no login, for local development. Set, it puts the shared demo login (HTTP Basic, username `demo`) in front of everything but the health probes, and in the demo environment browser writes refuse to run without it.
- `GLASSHOUSE_MCP_TOKEN`: unset means agents cannot connect over HTTP at all. Set (12 characters or more), the MCP server is served at `/mcp` to callers who send it as a bearer token. See [mcp.md](mcp.md).
- `GLASSHOUSE_MCP_ACTOR`: the actor a caller with that token acts as (default `agent`).
- `GLASSHOUSE_MCP_TOKENS`: more callers, each its own named actor, as a JSON object of actor and token: `{"risk-manager": "a-long-secret"}`. Each token must be 12 characters or more and belong to one actor only. A token does not prove who holds it.

Operational logs go to stderr, leaving stdout as the command line's data channel (an import report, a verdict). `dev` renders a readable console line; `demo` and `production` render JSON lines for a log aggregator. The operational log is separate from the audit history in the ledger.

## Provisioning

`glasshouse provision` is the whole sequence and is idempotent; the deployed service runs it as its pre-deploy step. Use it rather than running the steps by hand: their order is part of what keeps a database safe. It brings the ledger's schema up to date, checks that the rules fit what the ledger holds, and only then touches the app schema, the indexes and the inspection views. A ledger these rules cannot serve is refused before anything of the running release's is touched.

`glasshouse verify`'s `views` check fails until the views step has run, by design: the inspection views are part of what it checks. The app needs them too: it reads limits, instructions, breaches, mandates and the business date through them, and says the ledger cannot be read until they are there. Trades, positions and marks are read through them as well.

## Upgrading

Pull, then run `glasshouse provision`. It applies any schema change and is safe to run every time.

A change to the rule file is different. If it changes the shape of a fact the ledger already holds, an existing ledger no longer fits the rules and `provision` refuses it by name. A change that needs a new fact beside an old one is not caught: the old ledger still fits, and the missing fact shows only later. Add a field to the old fact instead, so that the check sees it. Two such changes have been made so far, as clean breaks, because no ledger was being kept anywhere: the only one was the demo's, which is re-seeded every night.

- **Currencies (November 2026).** A valuation gained a `currency` field and every market must now be declared with its currency. A database from before this has no upgrade path. Re-seed it: `uv run glasshouse seed --reset`.

- **Delivery periods (December 2026).** Every market must now be declared with the length of its delivery periods: one fact, `Market`, in place of `MarketCurrency`. A database from before this has no upgrade path: `provision` refuses it and names the old fact. Re-seed it the same way.

- **No read tables (December 2026).** Trades, positions and marks are read from the ledger, so `provision` drops the tables that held copies of them and nothing has to be brought up to date. The rules did not change, so an existing ledger is kept. `glasshouse project` and the `--project` options are gone. TimescaleDB is no longer used; a database that has the extension keeps it until its operator removes it.

- **PostgreSQL 19 (January 2027).** The compose database is now 19 and starts empty on a volume of its own, because 19 does not start on 18's files: seed it again. The old volume stays until you remove it (`docker volume ls`).

- **Instructions (November 2026).** New facts only; nothing existing changed shape, so an older database still fits. But the right to place instructions is granted by the seed, so re-seed to try them.

A clean break will not be acceptable once someone keeps a ledger. From the first kept ledger onwards, a change to the shape of a recorded fact needs an upgrade path that keeps the old record readable, and a change without one should not be merged.

## Delivery periods

A market is declared once, with its currency (below) and the length of its delivery periods in minutes: 60, 30 or 15 (`declare_market` in the rule file). The length is never changed.

- A trade, an amendment or an instruction names a delivery: one or more windows, each of which starts and ends where a delivery period of its market does (DESIGN.md section 6, "Products"). A product is a shape and a period, such as `peak 2027-03`, and its windows are worked out from the exchange's hours by the `commodities` library, for a market that declares its convention. Shapes: `base`, `peak` (Monday to Friday), `offpeak`, `peak-mon-sun`, and in a British market the four-hour blocks `efa1` to `efa6`. Periods: `2027`, `2027-summer`, `2027-winter` (October to the next March), `2027-Q2`, `2027-03`, `2027-W10` (an ISO week), `2027-W10-weekend`, `2027-03-01`. Anything else is refused by `window_is_whole_periods`. Periods are counted in UTC from 1970, so every hour, half-hour and quarter-hour of every European market is one.
- A curve has one price for each period, with no gaps. A curve in periods of another length is refused before it is stored, and a curve in a CSV is quarantined with the reason.
- A position is in MW per period. A valuation multiplies MW by the length of the period in hours, because prices are per MWh.
- A position limit is in MW at every instant, so it means the same in every market. A trade that breaks it in one half-hour is refused, and the refusal names that half-hour.
- The days the clocks change are longer or shorter by themselves: a British day has 46, 48 or 50 half-hours. Times may be given in any zone; they are turned into UTC before any arithmetic. `tests/api/test_book_integration.py` checks the positions of every half-hour of two years against the settlement periods in the [`commodities`](https://pypi.org/project/commodities/) library.

What it costs, measured on 15/12/2026 on a laptop, before and after the change (one capped book of 100 one-month trades; the median of three runs of each):

| | Hourly, before | Hourly | Half-hourly | Quarter-hourly |
|---|---|---|---|---|
| Record a one-month trade | 132 ms | 133 ms | 133 ms | 133 ms |
| Check a one-year trade against the limit | 469 ms | 459 ms | 466 ms | 469 ms |

Recording a trade costs the same whatever the period, because the rules look only at the times the book changes, not at every period. Positions are not stored: they are added up when they are read.

This is the length of one delivery period, not a product. Base and peak blocks, gate closures and auctions are not modelled.

## Currencies

A market's declaration also names the currency it is priced in. That declaration is the only place a currency comes from. A trade's price and a curve's prices are per MWh in their market's currency, and a valuation states its currency, which the ledger checks against the market's. A trade or a curve in a market that has not been declared is refused.

Every price and valuation is returned with a `currency` field, by the API, the MCP tools and the screens. Nothing is added across currencies: the overview gives one total per currency. There is no conversion and no exchange rate.

The list of currencies is closed and lives in the rule file: EUR, GBP, NOK, SEK, DKK, PLN and RON, the currencies European power markets are priced in. Adding one is a change to the rule file.

The CSV files have no currency column. A row takes the currency of the market it names.

## The business date

Each organisation has one business date: the day its valuations are for. It is a fact in the ledger, rolled forward by `roll_business_date` (CLI `roll-business-date --org --date --actor`, by whoever holds `MayRollBusinessDate`), never back, and every roll is in the audit history. It is not the clock: the clock is the decision time the ledger stamps, and the two are never mixed.

- A valuation uses the official curve for the business date, and the terms in force on it. The ledger refuses a mark against another day's curve (`valued_against_official_curve_and_terms_in_force`), and refuses any mark before a business date exists (`business_date_is_set`).
- A desk registering a curve every day has several official curves at once, one per date; the business date picks one.
- Correcting a curve re-marks the trades only when it is the business date's curve. Correcting a day already rolled past changes that day's prices and leaves today's marks alone.
- The Overview and `GET /overview` show the date (`business_date`, null before the first roll), and total only the values struck for it, per currency; every other trade is counted by reason (awaiting a value, no curve for the day, not yet in force). The ledger decides which marks those are (`ValuationOnBusinessDate`, `ValuationGap`), and the date and the rows are read at one moment. After a roll, a trade valued only on an earlier day is not counted, and Positions marks its value "not current".
- Correcting a past day's prices does not restate that day: its marks stay as they were struck.
- The totals are the ledger's own read, `BusinessDayTotal` (one row per organisation, business date and currency), worked out from the same definition as `ValuationOnBusinessDate`, so the per-trade rows and the total cannot pick different inputs.

### Proving the totals

A proof is an audit receipt (Morpholog's `audit receipt`): under the rule file (named by its hash), over the record up to a checkpoint, `BusinessDayTotal` gives these rows. `glasshouse prove-totals <dir>` (or the Overview's "Download a proof of these totals", a zip) records a checkpoint, exports the record up to it, issues the receipt, verifies it before handing it over, and writes a README with the one command a third party runs, with no database:

```
morpholog audit verify-receipt glasshouse.morph --receipt receipt.json --pack evidence-pack.ndjson
```

It passes only if the record is intact and complete, the checkpoint and rule file are the receipt's, and recomputing the read gives the same answer. What it is not:

- Not a proof of the present: it is taken at its checkpoint, and a write after it is not in it. `--tree-size N` proves at an earlier checkpoint; a moment never checkpointed cannot be proved.
- Not narrow: the record is the whole ledger up to the checkpoint and the answer covers every organisation in it. Receipts need a complete record, because selected rows prove themselves genuine but not that none are missing (per-key completeness is morpholog#380). Treat a proof as confidential, as the Audit screen's evidence pack.

## Instructions

An instruction is an intention to buy or sell that has not happened yet, such as an order sent to market. From the moment it is placed it holds room under its book's position limit, so a trade or another instruction cannot take that room. `/instructions?org=...` lists them; the Positions screen shows what is held; agents place and cancel them through MCP ([mcp.md](mcp.md)).

- Open buys count towards the bought side of the limit and open sells towards the sold side. They are never set against each other.
- Each side is judged on its own, with what open instructions hold counted as if they filled. A trade that would take a side past the cap, or further past it, is refused by `position_within_limit`, an instruction by `instruction_fits_under_limit`. The figures are how far that side would reach and how far it may.
- An instruction holds its room until it is cancelled, rejected or filled, or until its `valid_until` passes: the room rule reads the act's decision time (`decided_at`, passed down as `now`), so time passing frees the room by itself, and a preview is judged at the instant it is asked. Its lapse still has to be recorded: `lapse_overdue_instructions` records every lapse in a book in one act (CLI `lapse-instructions`, MCP tool of the same name), and the demo profile runs it every minute for books with something overdue (`glasshouse/sweep.py`).
- A book can require approval (`require_approval`). An instruction there is approved or rejected by someone who holds `MayApprove` in the book and did not place it. The approval is recorded; it is not enforced on the market.
- A fill the market reports is recorded by a reconciling service (`MayRecordFills`, CLI `record-fill`). It books the trade and reduces what the instruction holds, and is booked even when it breaks a rule, with each breach recorded in the same act: `limit` (only when it takes a side past the cap or further past it, not when it uses room its instruction already held), `unapproved`, `after_end`, `price`, `overfill`. `GET /breaches` and the Positions screen list the unanswered ones; `answer-breach` answers one (`MayAnswerBreach`, never the trader who placed the instruction). An answer is a decision, not its execution: an `unwind` or `cap_raised` answer leaves the breach off the unanswered list whether or not the unwind or the new cap has happened, so the list is "breaches nobody has looked at", never "breaches resolved". Following a decision through to the act that carries it out is not built yet.
- A book over its cap may not get further over on either side, and need not come back: a trade or instruction that leaves a side where it stands, or brings it back, is admitted as long as the other side does not go past the cap or further past it. Requiring a book to come back would be a separate control.

## Refusals

A refusal names the rule that decided it. With it come the act's other rules that fail too, each with its figures, so everything can be put right at once: in an import's preview and report, at the command line, and for agents and `/explain` under `also_refused`. Putting them all right may still not be enough, because the rules on the record itself are checked only once every rule of the act holds. The list can be shorter than what is wrong: a trade proposed on a delivery nobody has declared names only the first (ask with `/explain` or a preview for them all), and nothing is listed after "already on the record".

`/refusals?org=...` returns the most recent proposals the rules refused for an organisation, with the rule and the figures. The Audit screen shows the same list. It is not the audit history and it is not complete: the engine writes a refusal at most once, after the proposal is rolled back, so one can be missing. Each answer says so and says how many it reaches back (`limit`, 20 unless asked, 200 at most).

## Viewing the past

`/trades`, `/positions` and `/valuations` take `as_of`, an ISO 8601 instant (no offset means UTC), and answer as the book stood then. The Trades and Positions screens have the same control in the top bar, and changing the time keeps the filters you had. The other screens show current data and say so.

The past is read by the same query as the present, over the same facts, leaving out those recorded later (DESIGN.md section 6, "Reading from the ledger"). Two things follow:

- An answer, once given, does not change. A moment is refused with a 409 while a write that started before it is still in progress, because that write's rows could still land before it. Morpholog makes that call, not a timer here. Ask again shortly. A future moment is a 422.
- It shows the past as today's code reads it. If the way positions are computed ever changes, an old moment will be computed the new way.

It costs about what the present does; the times are in DESIGN.md.
