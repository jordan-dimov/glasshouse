# Coverage: what a full ETRM does, and where Glasshouse stands

An ETRM (energy trading and risk management system) is the system a trading desk runs its book on. This page lists what a full one does and says, for each function, where Glasshouse stands today. It is kept honest in the same way as [SCOPE.md](../SCOPE.md): nothing here is a promise of a date.

The four states:

- **Has**: it works on the main branch today. A note says where it is narrow.
- **Building**: work is under way now.
- **Planned**: an issue exists. Nothing more is claimed.
- **Will not do**: left out on purpose, with the reason.

Every new function arrives one of three ways: as rules in [the one rule file](../src/glasshouse/commit/glasshouse.morph), as facts in the ledger, or as a product pack. A desk should never need to fork the code to make Glasshouse fit.

## Trades and orders

| Function | State | Notes |
|---|---|---|
| Capture a fixed-price power trade | Has | By CSV import, command line or MCP. An agent only under a mandate. Delivery starts and ends where a delivery period of the market does. |
| Amend a trade, keeping the old version | Has | A new version beside the old one; nothing is overwritten. |
| Enter a trade on the screen | Planned | [#119](https://github.com/jordan-dimov/glasshouse/issues/119) |
| Open orders that hold room under a limit | Has | Called instructions. Placed and cancelled by people, over MCP or the command line; an agent is refused. An overdue one holds no room; its lapse is recorded by a sweep, which the hosted demo runs every minute. |
| Approval of an order by a second person | Has | The approver must hold the right and must not be whoever placed it. Recorded, not enforced on the market. |
| Recording fills from the market, and breaches | Has | A reconciling service records each fill from the command line. The fill is booked even when it breaks a rule, and the breach is recorded with it: the limit broken, no approval, the order already ended, a worse price than its limit, more than it held. A book over its limit trades only back towards flat. Risk answers each breach, never the trader behind it; an answer records the decision, not that it was carried out. One execution is booked once, and a repeat with other figures is reported as a conflict. No HTTP endpoint records a fill yet, and an execution id is not yet scoped to the exchange or broker that issued it. |
| Delivery periods of 60, 30 and 15 minutes | Has | Each market declares its own, once. Trades, orders, curves, positions and limits keep to it. The days the clocks change need no special handling. |
| Base, peak and off-peak as one trade | Building | [#173](https://github.com/jordan-dimov/glasshouse/issues/173). Built on a branch, not released: it waits for two Morpholog changes, the ledger holding a delivery of several windows to its id and asking about several acts at once. A trade names a delivery of one or more windows, given as start and end, as a product (peak for a month, base for a quarter), or by its id. |
| Labels on trades (strategy, desk, customer) | Planned | [#128](https://github.com/jordan-dimov/glasshouse/issues/128) |
| Counterparties with legal identity and agreements | Planned | [#117](https://github.com/jordan-dimov/glasshouse/issues/117). A counterparty is a bare name today. |
| Trades in from an exchange's or broker's own file | Planned | [#127](https://github.com/jordan-dimov/glasshouse/issues/127). Waiting for a real file to work from. |

## Prices

| Function | State | Notes |
|---|---|---|
| Price curves with versions and corrections | Has | One price per delivery period of the market. A correction adds a version; the old one and every valuation made from it are kept. |
| Each market priced in its own currency | Has | EUR, GBP, NOK, SEK, DKK, PLN, RON. Never added together. |
| A business date, so a curve can be registered every day | Has | Each organisation rolls its business date forward by an act (`roll-business-date`); valuations use that day's official curves, and a mark against another day's curve is refused. The Overview shows the date and totals only that day's values. Restating a past day under corrected prices is not built. |
| Published index prices (day-ahead and the like) | Planned | Part of [#124](https://github.com/jordan-dimov/glasshouse/issues/124). |
| Live market data feeds | Will not do | A market data platform is its own product. Prices arrive as files or through the API. |

## Position and value

| Function | State | Notes |
|---|---|---|
| Position per book and delivery period | Has | |
| Valuation against the curve, naming what it used | Has | Every value records the exact curve version and trade version. |
| The book as it stood at a past moment | Has | Trades, positions and valuations. Other screens: [#41](https://github.com/jordan-dimov/glasshouse/issues/41). |
| Prove the day's totals to an outsider | Has | A receipt anyone can check offline, with no database, over the whole record up to a checkpoint. |
| Explain any number back to its sources | Planned | [#121](https://github.com/jordan-dimov/glasshouse/issues/121) |
| Fees and costs, so value is net | Planned | [#122](https://github.com/jordan-dimov/glasshouse/issues/122) |
| Realised P&L | Planned | [#123](https://github.com/jordan-dimov/glasshouse/issues/123) |
| Figures out to Excel | Planned | [#118](https://github.com/jordan-dimov/glasshouse/issues/118). The JSON API exists today. |

## Limits and risk

| Function | State | Notes |
|---|---|---|
| A position limit per book, enforced before a trade is recorded | Has | A cap on MW at every instant, whatever the length of the market's delivery periods. Checked wherever the trade, amendment or order changes the book, on its date and every later one. The refusal names the rule, the day, the time it breaks and the figures. |
| Which delivery periods stand over the current limit | Planned | [#157](https://github.com/jordan-dimov/glasshouse/issues/157): a lowered limit applies to the next trade and re-judges nothing, and a fill is booked whatever it breaks, so a book can stand over its limit. |
| Open orders counted against the limit | Has | Buys and sells are never set against each other. |
| More kinds of limit, switched on by a desk | Planned | [#129](https://github.com/jordan-dimov/glasshouse/issues/129): trade size, market, notional value, labels. |
| A limit on exposure to one counterparty | Planned | Part of [#117](https://github.com/jordan-dimov/glasshouse/issues/117). |
| Value-at-risk, stress tests | Will not do | A risk engine is its own product. Glasshouse can feed one. |
| A credit engine with collateral and netting | Will not do | Its own product. |

## From trade to cash

| Function | State | Notes |
|---|---|---|
| Confirmations to counterparties | Planned | [#81](https://github.com/jordan-dimov/glasshouse/issues/81) |
| A feed of events for other systems | Planned | [#81](https://github.com/jordan-dimov/glasshouse/issues/81) |
| A settlement statement to check an invoice against | Planned | [#123](https://github.com/jordan-dimov/glasshouse/issues/123) |
| Invoicing, billing and payments | Will not do | A billing system is its own product. |
| Accounting postings | Will not do | Belongs in the accounting system. |
| Scheduling and nominations | Will not do | Its own product, and specific to each grid operator. |
| Imbalance settlement | Will not do, for now | Would belong to a product pack that somebody must first ask for. |
| A regulatory export, labelled not certified | Planned | [#130](https://github.com/jordan-dimov/glasshouse/issues/130). Glasshouse will not be a certified reporting system. |

## Products

| Function | State | Notes |
|---|---|---|
| Fixed-price physical power | Has | The one product today. |
| A price tied to an index | Planned | [#124](https://github.com/jordan-dimov/glasshouse/issues/124) |
| PPAs paid as produced | Planned | [#125](https://github.com/jordan-dimov/glasshouse/issues/125) |
| Trades linked to a battery | Planned | [#126](https://github.com/jordan-dimov/glasshouse/issues/126). No optimisation. |
| Gas and other commodities | Will not do, for now | European power first. A pack could add one if somebody asks. |
| Options and structured products | Will not do, for now | Not asked for by the desks this is built for. |
| Optimisation and forecasting | Will not do | Glasshouse records and checks what an optimiser decided. |

## Getting started beside what you have

| Function | State | Notes |
|---|---|---|
| CSV import with a preview and a reason for every refused row | Has | Trades and curves. A sample file is built in. |
| Reconcile daily against your spreadsheet or current system | Planned | [#120](https://github.com/jordan-dimov/glasshouse/issues/120) |
| An HTTP API | Has | Reads, a dry run, and the import. |
| Run it yourself | Has | Open source, Apache 2.0, one PostgreSQL database. |

## Control and evidence

| Function | State | Notes |
|---|---|---|
| Rules in one readable file, enforced outside the application | Has | |
| Permissions as recorded facts | Has | Granting is recorded like a trade. |
| Withdrawing a permission | Planned | [#115](https://github.com/jordan-dimov/glasshouse/issues/115). A permission cannot be taken back today. |
| A complete history of accepted changes | Has | Nothing can be edited or removed. |
| A list of refused changes | Has | Recent, and not guaranteed complete. Refusals are kept outside the checked record by design. |
| Check the record against its own history | Has | One button or one command. |
| Export the record for an outsider to verify offline | Has | For the whole ledger. One trade only: [#83](https://github.com/jordan-dimov/glasshouse/issues/83). |
| A published rule book, generated from the rules in force | Planned | [#86](https://github.com/jordan-dimov/glasshouse/issues/86) |
| Checkpoints countersigned by an outside timestamp authority | Planned | [#80](https://github.com/jordan-dimov/glasshouse/issues/80), then signatures: [#42](https://github.com/jordan-dimov/glasshouse/issues/42). |
| Sign-in for named users | Planned | Shared demo login for the screens; a token per actor for agents. What a database login may assert is [#85](https://github.com/jordan-dimov/glasshouse/issues/85). |

## Software that trades

| Function | State | Notes |
|---|---|---|
| An AI agent reads the book | Has | Through MCP. See [mcp.md](mcp.md). |
| An agent trades only under a standing mandate a person approved | Has | One book and market, side, largest order (MW), total energy (MWh), price band, delivery window, end. Proposed by one person, approved by another, suspended by one at once. The total is summed by the ledger at each trade. Refusals come back as data. See [agent-authority.md](agent-authority.md). |
| An agent's authority ends when its model changes | Has | A person records the model, another approves it; the server, not the agent, names the model in use. |
| An agent books nothing through the acts people use | Has | For actors declared as agents. The doors for software serve declared agents only. A person who gives their own credentials to an AI elsewhere is still that person to the ledger. |
| Each agent under its own name | Has | A token per actor. A token does not prove who holds it: [#85](https://github.com/jordan-dimov/glasshouse/issues/85). |

## The order of work

No dates. This is the order things are meant to be built in, and it can change.

1. Shorter delivery periods, fills and breaches ([#114](https://github.com/jordan-dimov/glasshouse/issues/114)) and the business date ([#44](https://github.com/jordan-dimov/glasshouse/issues/44)) are done.
2. What else changes the shape of the record, while no ledger is being kept: counterparties as facts ([#117](https://github.com/jordan-dimov/glasshouse/issues/117)). Withdrawing a permission ([#115](https://github.com/jordan-dimov/glasshouse/issues/115)) belongs here too.
3. What lets a desk start: figures out to Excel ([#118](https://github.com/jordan-dimov/glasshouse/issues/118)), a trade ticket ([#119](https://github.com/jordan-dimov/glasshouse/issues/119)), running beside what you have ([#120](https://github.com/jordan-dimov/glasshouse/issues/120)).
4. From trade to cash: fees ([#122](https://github.com/jordan-dimov/glasshouse/issues/122)), the settlement statement ([#123](https://github.com/jordan-dimov/glasshouse/issues/123)), then the product packs ([#124](https://github.com/jordan-dimov/glasshouse/issues/124), [#125](https://github.com/jordan-dimov/glasshouse/issues/125), [#126](https://github.com/jordan-dimov/glasshouse/issues/126)).
5. Fitting each desk: labels ([#128](https://github.com/jordan-dimov/glasshouse/issues/128)), more kinds of limit ([#129](https://github.com/jordan-dimov/glasshouse/issues/129)), the regulatory export ([#130](https://github.com/jordan-dimov/glasshouse/issues/130)).

The evidence work ([#121](https://github.com/jordan-dimov/glasshouse/issues/121), [#86](https://github.com/jordan-dimov/glasshouse/issues/86), [#41](https://github.com/jordan-dimov/glasshouse/issues/41), [#80](https://github.com/jordan-dimov/glasshouse/issues/80), [#83](https://github.com/jordan-dimov/glasshouse/issues/83)) runs alongside.

## Keeping this page true

A change that alters what Glasshouse does updates this page in the same pull request. A test checks the page's shape: every row has one of the four states, and every "Planned" or "Building" row links to an issue.
