# Glasshouse

**The open ETRM core for European power. Trades, curves, positions, P&L and audit — without the black box.**

Design document, rev 3, 07/06/2026. (Rev 1 framed this as an audit-first *reference implementation*; rev 2 reframed it around commercial adoption, which is the priority: Glasshouse must be something a power-trading startup or scaleup would actually adopt and run; demonstration and pedagogy are consequences, not the identity. Rev 3 separated core laws from accelerators: the four primitives, self-verification as a pillar, capabilities over roles, product packs, and a single-process demo profile.)

---

## 1. The problem, and what Glasshouse is

A modern power-trading team — a 3-20 person startup, a BESS or VPP operator, a renewables portfolio manager — lives in a gap. On one side: spreadsheets, a hand-rolled trade table, a P&L notebook, a Streamlit dashboard, and growing dread about what happens when an investor, lender, auditor or regulator asks how a number was produced. On the other side: heavyweight vendor ETRMs with multi-year implementations, customisation lock-in, opaque internals and pricing to match, or vendor-lite SaaS that is still a black box with an API. The research behind this document found the complaints about legacy systems are proxy complaints about architecture; it also found the buying pattern has shifted to modular, hub-and-spoke stacks, which means a well-bounded open core does not need to displace anything to be adopted.

**Glasshouse is an open-source ETRM core**: a production-shaped, self-hostable, inspectable, extensible system of record for European power operations — books, counterparties, trades, amendments, official curves, positions, P&L, corrections, settlement, and an audit history good enough to hand to an auditor. Apache 2.0. PostgreSQL. A documented HTTP API. CSV in, CSV out. No vendor lock-in, no black box.

The promise to the adopter, in one sentence: *you get the six months of ETRM skeleton you were about to build in-house, plus an audit and corrections regime you would not have built — and you can read every line of it.*

The architecture, in one sentence: **a governed operational ledger for power trading, where every write is a proposal, every accepted proposal is a transition, every large artefact is hash-anchored, every operational view is replayable, and every number can be explained.** Everything else in this document is implementation of that sentence.

**What it is not**: an optimiser, a forecasting system, a tick store, a data platform, a compliance-certified reporting system, or (initially) a gas/multi-commodity system. Heavy data lives in purpose-built stores downstream; Glasshouse is the book of record.

## 2. Who adopts it, and why

- **The power-trading startup CTO** (3-20 people, strong Python team, messy spreadsheets, intraday/forward exposure). Adopts because it beats the internal hack they were about to write: a sane domain model, migrations, tests, OpenAPI, import templates, Docker deployment — and audit discipline before institutional capital or the regulator asks for it.
- **The BESS / VPP operator** — probably the strongest wedge. They already have optimisers, telemetry, settlement files and revenue reports, but no clean book-of-record layer between the spreadsheets and a vendor ETRM. Glasshouse is the open operational ledger for asset-backed power trading: the optimiser stays external; the lifecycle events that make its numbers legally meaningful land here.
- **The PPA / renewables portfolio manager**: contract structures, merchant-vs-contracted attribution, pay-as-produced logic, curve versions, and the auditability their investors and lenders increasingly demand.
- **The consultancy / system integrator**: an open core to base client implementations on. The client buys an inspectable foundation plus implementation services, not a black box — a shape that fits how this market actually buys.
- **The risk / finance controller** (the internal champion): the one who has to defend the numbers, and for whom "every number can defend itself" is not a slogan but a job description.

## 3. Why adopt instead of build?

Any good Python team can build a trade table, a curve table, and a P&L notebook. What they get from Glasshouse instead:

- a canonical domain model for European power (market areas, products, delivery periods at native 15/30-minute granularity, books, counterparties) that has already absorbed the boring decisions;
- positions and P&L by delivery period, by book, against the **official** curve as of any business date — the killer query, available on day one;
- a corrections regime they would not have built: amendments and curve corrections **supersede, never overwrite**; the original stays on the books with its standing retracted; "what did we know at 10:00 last Tuesday, and under which curve?" is a query, not a forensic project;
- lawful rejection as a first-class outcome: the system refuses to commit state that breaks the rules, and can *explain* why, in business terms;
- import/export that respects reality (CSV trades and curves in; positions, P&L and audit evidence out);
- tests, CI, OpenAPI, Docker — the boring reliability that makes Monday morning work.

The first six items are the spine. The third and fourth are the part nobody builds in-house and no vendor makes inspectable — Glasshouse's unfair advantage (see §6).

## 4. Position in the 2026 market

From the market research behind this document (June 2026): the ~USD 2bn/yr ETRM market is consolidated incumbents (ION's Endur/Allegro rollup, FIS, SAP) and a small set of cloud challengers (Molecule the only genuine multi-tenant SaaS archetype). Glasshouse does not compete on feature-completeness with any of them and should never claim to. Its wedge is what none of them are: **open, self-hostable, inspectable, extensible, European-power-native, and audit-first by architecture**. The precise claim, worded carefully: *there is no mature, audit-first, lifecycle-complete open-source ETRM core for European power* (adjacent artefacts exist — an R analytics package, Open Source Risk Engine, vendors' OSS tooling — none is this).

The 2026 feature bar the research established, and which Glasshouse treats as table stakes, not differentiators: native 15-minute Market Time Units (SDAC since 01/10/2025; 96 periods/day) alongside GB's 48 half-hours; PPA structures with merchant-vs-contracted attribution; BESS as asset-linked trading where the ETRM is the book of record and the optimiser stays external; corrections and as-of reporting; structured, exportable auditability (the direction REMIT II — Regulation (EU) 2024/1106 and its 2026 implementing layer — is pushing the whole industry; Glasshouse ships a REMIT-*shaped* export as an integration aid, explicitly not compliance-certified).

## 5. Product scope

### Core v0 — the Power Trading Core (the first real release; a small desk can run a small book on it)

- Organisations and **books** — the only partitioning concepts, and **the organisation is the tenancy boundary**: every row carries its org, isolation is structural from day one, and demo orgs, student sandboxes (v3) and client environments are all just organisations. No second "tenant" layer; legal-entity structure inside a group is later domain modelling, not partitioning. There is no separate "scenario": the simulator layer is an org factory, one organisation per student. Desks are deferred (a book-grouping label, added when someone asks). The business date is a per-organisation governed claim.
- Counterparties and minimal contract reference data (legal entity, contract type, broker/platform, settlement currency, delivery area).
- Market areas, products (base/peak/quarter-hour/half-hour blocks), delivery calendars, DST-correct period handling (periods are UTC instants; 92/100 and 46/50-period days fall out correctly).
- Trade capture and effective-dated amendment; CSV trade import with quarantine of bad rows (never silent coercion).
- Curve versions with **official standing**: registering a curve version admits its identity (market, as-of, version, input hash, shape-profile version) and grants `official`; correction supersedes without erasing. Bulk price arrays live in the app schema keyed by the registered identity.
- Positions by delivery period, by book; unrealised P&L against the official curve; recompute on correction, with both versions reconstructable.
- Audit and as-of: every lifecycle event attributable (who, under what authority, when); as-of reconstruction by timestamp; per-number evidence export (the "evidence pack": the claims, the curve identities, the rejections, the lineage for any figure).
- Authority without an RBAC subsystem: app-side auth is identity only (login maps a user to an actor string); what an actor may do is **governed capability claims in the ledger** (`may_capture_trade(actor, org, book)`, `may_correct_curve(actor, org, market)`, ...), so permission changes are audited like trades and "who could approve corrections last March?" is an as-of query. **The ledger governs capabilities; roles are convenience bundles, not first-class law** -- trader / risk / market-data operator / admin / read-only auditor ship as seeded capability bundles in app setup, and a BESS operator or PPA manager can bundle differently without touching the rule model. Maker-checker is then a two-step transformation pattern, deferred cleanly to v1.
- HTTP API with OpenAPI; CSV/JSON export; Docker Compose deployment; seed data and import templates; settle-grade CI.

**Where v0 stands (15/12/2026).** v0 is not finished. Built: organisations and books, trade capture and amendment, CSV import with quarantine, curve versions with official standing and correction, positions and valuations per delivery period (an hour, a half-hour or a quarter-hour, as the market declares), a currency per market, position limits, open orders (instructions) that hold room under a limit, as-of viewing of trades, positions and valuations, capability claims, the HTTP API, the evidence export, the governed business date, and a way in for AI agents over MCP. Not built, each with its issue: counterparties as reference data (#117), withdrawing a capability (#115), a trade ticket on the screen (#119), and exports for spreadsheets (#118). [docs/coverage.md](docs/coverage.md) is the single list of what exists, what is being built and what is planned; this section and that page must say the same thing.

**Build order within v0** (engineering sequence, not scope): the vertical needle first — one trade, one official curve, one MTM that is only admissible against an official curve, one correction that supersedes, one as-of query — then widen to the full spine around it. The needle proves the core regime early; the spine makes it adoptable. **The hosted demo ships off the needle plus imports, not off the full spine**: org/book/counterparty, one product family (fixed-price physical power), CSV trade and curve import, positions, MTM, correction, as-of, evidence drawer. Everything else in the v0 list above — richer products, amendments polish, the full capability seeding, exports — widens *after* the demo is live, so the first public artefact does not wait on the last reference-data decision.

### The hosted demo milestone (on the needle, inside v0)

A public demo on Render (§13) telling **exactly one operational story** — the Monday-morning workflow: import trades and curves, view positions and P&L by delivery period by book, correct a curve, and inspect *why* the P&L changed, down to the evidence. Server-rendered UI (§12), six screens, demo login, nightly seed/reset. The hard rule that protects scope: everything in the demo serves that one story; anything that does not, waits.

### v1 — operate a real book
Maker-checker: approval of instructions with an actor per caller (built, #113), and outside fills recorded by a separate right with breaches as facts (#114). Confirmations and an event feed through governed intents (#81). Fees and costs (#122). Realised P&L and a settlement statement (#123). Reconciliation primitives: statement import, match and break states (#120). More kinds of limit switched on by a desk (#129) and labels on trades (#128). The second and third product packs, which force the pack interface: a price tied to an index (#124), PPA pay-as-produced (#125), and BESS asset-linked trades with an asset registry and no optimisation (#126).

### v2 — surfaces and integrations
UI build-out beyond the demo's six screens (corrections workbench, counterparty/book admin, reconciliation views, the page that explains any number, #121); REMIT-shaped export, clearly labelled non-certified (#130); adapters where licensing permits (exchange and broker file formats, #127; ENTSO-E data); optimiser-output and EMS-data connectors (the BESS/VPP wedge made concrete); anomaly-detection hook on the event stream.

**Left out on purpose**, and listed as such in the coverage table: scheduling and nominations, a credit engine with collateral, accounting postings, value-at-risk, a billing system, and gas or other commodities until a pack is asked for.

### v3 — the layers above
The Educational ETRM Simulator (etrmsim) rewritten as a thin layer over Glasshouse's API (auth, pedagogy, presentation; student sandboxes map onto books/orgs); multi-commodity extensions if and when pulled; plug-in valuation engines.

**Extensibility doctrine: product packs, not commodity expansion.** The core knows about the four primitives plus books, counterparties, authority and time — and nothing about power periods, PPA structures, BESS legs, gas days or certificate vintages. Product knowledge (vocabulary, capture fields, delivery-period expansion, valuation inputs, import formats, evidence templates) lives in a clearly bounded module per product family: a **product pack**. v0 ships exactly one, `power-fixed-price`, built in-tree with the boundary observed but no plugin machinery; the pack *interface* is extracted when the second pack (PPA pay-as-produced or BESS asset-linked, v1) forces it — the same forced-by-example discipline the substrate uses. The boundary is doctrine from day one; the framework waits for the second customer of it.

## 6. Architecture

**Four primitives.** Glasshouse has four primitives: **proposals**, **transitions**, **payloads**, and **views**. Proposals ask for state to change (capture a trade, amend it, register a curve, correct one, admit an MTM, grant authority, advance the business date). Accepted proposals become transitions: the atomic historical facts — who proposed what, under which rules, at which time, with which result. Large or bulk content (curve arrays, import files, statements, evidence artefacts) is not governed row-by-row; it is hash-anchored as payloads. And everything users query — blotter, positions, P&L, curve views, audit views — is a view: worked out from the ledger and the payload store when it is asked for, now or as of a past moment. That is the whole system; the zones below are how it is implemented.

Three zones, one law: the unit of governance is the lifecycle event, not the data volume.

```
                +---------------------------------------------------+
  HTTP / CSV    |  COMPUTE (Python)                                  |
 +-----------+  |  curve store - shaping - validation - MTM - P&L    |
 |  FastAPI  |->|  results proposed back as governed claims          |
 |  adapter  |  +-------------------------+-------------------------+
 +-----+-----+                            |
       v                                  v
 +-----------------------------------------------------+
 |  COMMIT (the governed core)                          |
 |  lifecycle admission: trades, amendments, authority, |
 |  curve officialness, MTM admissibility, corrections  |
 |  that supersede; full audit; as-of reconstruction    |
 +-------------------------+---------------------------+
              | governed facts                | outbox (leased)
              v                               v
 +-------------------------------------+  +-------------------------+
 |  READ (SQL over the ledger's views) |  |  EXTERNAL EFFECTS       |
 |  blotter, positions, P&L: worked    |  |  webhooks, settlement   |
 |  out when read, now or in the past; |  |  instructions (later)   |
 |  analytics platforms downstream,    |  +-------------------------+
 |  never the control plane            |
 +-------------------------------------+
```

**The read-side law (the design's quiet superpower).** Glasshouse keeps no copy of a governed fact. The only business table in the app schema is a **hash-anchored payload**: bulk content (the curve price arrays) whose hash was admitted in a governed claim. Everything else a screen shows is worked out from the ledger when it is asked for. There is nothing to rebuild, nothing that can fall behind and nothing that can disagree with the record. (Until December 2026 the law also allowed projections, tables kept up to date by replaying the log. See "Reading from the ledger" for why they went.)

### Reading from the ledger

**What it replaces.** A projector replayed the transition log into seven tables, and the screens read those. A second path replayed the same log in memory to answer for a past moment. Each trade's row was therefore worked out in two places, the tables ran a moment behind the ledger, and a good part of the code existed to manage that: the cursor, the lock, three run modes, a readiness verdict, the `verify` leg that compared the tables with a replay, and the flag that told an agent whether the read tables showed its own trade yet.

**How it works.** Morpholog generates one SQL view for each kind of fact, and every fact in it names the change that recorded it. A read is one SQL statement over those views (`api/queries.py`).

- **Now and the past are the same statement.** Every fact behind these reads (captured trades, their terms, deliveries and their windows, markets, marks) is append only: it is admitted once and never removed. So the book as it stood at a moment is the same facts, less those recorded after it. The statement takes the moment as a parameter; with none it answers for the present. A test of the rule file fails if one of these facts ever stops being append only, because the past could then no longer be read this way.
- **When a past moment may be answered** is still Morpholog's to say. A write that began before the moment may still be in progress; the question is then refused, not answered twice.
- **A position is a running total.** At each start and end of a window the book's net MW changes by the trade's quantity. Added up in time order, that gives the position over every stretch, and each stretch is cut into the market's delivery periods only for the dates asked about. A trade delivering over a year therefore costs two steps, not 8,760 rows.
- **A fact that does not fit today's rules stops the read.** The generated views show an empty field where a stored value is not of the declared kind. A sum would quietly leave it out, so the view's own check column is asked in the same moment, and the read is refused if a fact fails it. Marks are checked as they are returned, because there can be hundreds of thousands and none is summed away.
- **The same transaction rules as before.** Facts the ledger works out itself (limits, instructions, breaches, the business day) are read through `commit/moment.py`, several at one moment where they must agree.

**What goes.** The projector and its tables, `glasshouse project` and the `--project` options, the projector's readiness verdict, the projections leg of `verify` (five legs remain), and TimescaleDB, whose only use was the position table. That removes the obstacle to PostgreSQL 19 recorded in section 15.

**What changes for a caller.** A position no longer names "the last change that touched it", which was the newest of many and explained nothing. The overview names the newest change on the record in place of the projector's cursor (`latest_change`, not `projection`). An agent's answer to an accepted proposal no longer carries `reads_show_it`: it is always true. A period in which an amendment leaves nothing delivering is no longer listed at zero; one in which purchases and sales cancel out still is.

**What it costs.** Measured on 26/12/2026 on a laptop, on 3,516 trades of which about 500 were year-long products, with copied history written straight to a throwaway database:

| Read | 36,000 marks | 360,000 marks |
|---|---|---|
| A page of trades, now | 106 ms | 411 ms |
| Every trade, now | 155 ms | 499 ms |
| Every trade, at a past moment | 157 ms | 452 ms |
| Positions, one day | 110 ms | 367 ms |
| Positions, one month | 111 ms | 356 ms |
| One trade's marks | 134 ms | 172 ms |
| The newest mark of every trade | 309 ms | 1,784 ms |

Each time is the whole read, from the call to the finished answer. On the demo book the answers were the projector's own, character for character, at the present and at 20 past moments. A test compares every read with a separate count, period by period, from Morpholog's own as-of answers. The projector took 1.2 s to take in one trade of base for a year.

- **PostgreSQL has to be told not to join by looping.** It keeps no statistics on a view's worked-out columns, guesses that each has one row, and took 15.8 s for the first line of the table. With `enable_nestloop` off for that one transaction the statement itself takes 71 ms.
- **The cost grows with the record**, where a table's does not. If a real book outgrows it, the answer is a stored copy of the same statement (`CREATE MATERIALIZED VIEW`), refreshed on a schedule and labelled with its age: a cache of one definition, never a second definition.

### Products: one trade, several delivery intervals

German peak for March 2027 is 08:00 to 20:00 on 23 weekdays: 23 separate windows, and one deal. Base is one window. Today a trade's terms hold exactly one start and one end, so peak could only be entered as 23 trades ([#173](https://github.com/jordan-dimov/glasshouse/issues/173)).

**A delivery is a fact of its own, and a trade names it.** A delivery is a market and one or more windows. Each window is whole delivery periods of the market, no two windows overlap or touch, and together they span at most a year. A trade's terms and an instruction name a delivery where they now hold a start and an end. So the commercial trade keeps one identity, one price, one entry in the audit history and one breach, however many windows it has, and the delivery periods are kept apart from it. Base, peak, off-peak and weekends differ only in their windows, and no rule knows their names.

- **Identity comes from the content, and the ledger enforces it.** A delivery's id is a digest of its organisation, its market and its windows, in one fixed form (in UTC, in order, windows that meet joined into one). Nobody picks it. The same month of peak in one organisation's market is therefore one delivery, shared by every trade and instruction that names it. An id that is not the digest of what it holds would let a trade asking for one delivery book another, so the ledger refuses one. For one window the id must be `digest(#window_v1, org, market, starts, ends)`, and for several `digest(#delivery_v1, org, market, digest_set(windows))`. `digest_set` commits to the windows as a set, so the order they are sent in makes no second delivery ([morpholog#1027](https://github.com/jordan-dimov/morpholog/issues/1027), asked for by this design and released in v0.0.24). There is no check at the doors in place of the ledger's. A description such as "DE peak, March 2027" is kept beside a delivery of several windows for people to read; it is not its identity.
- **Kept to its organisation.** The organisation is part of the digest and part of every key, so two organisations that trade the same product hold two deliveries with two ids. Every lookup, declaration and reuse names the organisation, and nothing reads across it.
- **Never changed.** A delivery and its windows are declared in one act and are never added to, retracted or corrected: only the acts that declare them admit them and none removes them, and a test of the rule file holds it so. The windows are worked out outside the ledger, by the `commodities` library that knows each exchange's hours, and then they are the record. A later release of the library cannot change an old trade: the same product worked out differently is different windows, so a different delivery with a different id. The description says which release and which convention produced the windows.
- **Who may declare several windows.** The ledger checks the shape of a delivery. It cannot check that something described as peak is peak, so declaring a delivery of two or more windows needs its own permission in each market, and an agent never has it: the permission cannot be granted to an agent, and an agent holding it from before it was declared an agent is still refused. Only these deliveries carry a description. An agent trades any delivery a person has declared, within its mandate, which already counts the energy of every window and keeps all of them inside its dates.
- **One window, as today.** A trade or instruction given a start and an end names a delivery of one window. A person's goes through the one-window act under their own right to trade or instruct; the general act refuses one window, so one window always has its digest for an id. An agent keeps what it can do today, without a general right to declare: its one-window act is allowed only to an agent holding an approved mandate, for that mandate's market and inside its dates, with the digest for an id and no description. The doors send it only together with the trade that names it, in one submission that commits whole or not at all. It cannot be part of the trade's own act, because every statement of an act reads the ledger as the act began: a trade naming a window not declared before it is refused.
- **Amending.** New terms name another delivery, which replaces the whole set. Dropping one day is a delivery without that day. The trade is still the same trade. The limit is checked over both deliveries: every instant the new one delivers and every instant the earlier terms delivered and the new ones no longer do, since taking a sale out of a day can leave the book further out there. As today, it holds on the date the amendment takes effect and on every later date the book changes.
- **Filling.** A fill takes some MW over the whole delivery of its instruction; a fill names no delivery of its own, so it cannot take only some windows. A 2 MW fill of a 5 MW peak instruction books a 2 MW trade over every window and leaves 3 MW of the same peak open, still holding room under the limit. A desk that wants only some days places an instruction for those days.
- **The limit** is still MW at every instant. It is checked at each start and end of a window, in the act or in the book, that falls where the act delivers, so a gap between two windows uses no room.
- **A mandate** counts the energy of every window, and all of them must lie inside its dates.
- **Positions and valuations** are still worked out per delivery period, over the periods of every window. A curve needs prices for those periods only.
- **Tests before it is built.** The independent check that counts every delivery period by itself runs over hourly, half-hourly and quarter-hourly markets and across both clock changes, with amendments that move, shorten and drop days, partial fills, and two organisations that hold the same product.
- **Shapes later, not now.** Every window of a delivery carries the trade's one quantity. A shaped PPA or a battery schedule needs a different MW in different windows or periods. That would be its own fact beside the windows, keyed by the delivery and the window, and the limit would still be checked where the quantity changes, which is at window edges. Nothing of it is designed further or built here.

The alternative was to copy the windows into each trade's terms. Sharing them is simpler to amend, and cheaper, because the same month of peak is in the book once and not once for each trade.

**What it costs.** Measured on 16/12/2026 on a laptop in a trial that is not merged: one capped book of 100 trades, spread over twelve months of base and of peak, and the time to check one more.

| One more trade | Windows | Delivery shared | Windows copied per trade |
|---|---|---|---|
| Base, a month | 1 | 0.31 s | 0.33 s |
| Peak, a month | 23 | 0.24 s | 0.34 s |
| Peak, a quarter | 64 | 0.47 s | 0.73 s |
| Peak, a year | 261 | 2.1 s | 3.8 s |
| Base, a year | 1 | 2.3 s | 2.5 s |

Declaring a month of peak takes 0.15 s, and a year 1.4 s, once. In a book that holds only base, recording a trade costs what it does today (0.16 s), and checking a year goes from 0.13 to 0.19 s. A year is slow in a book full of peak because the book changes more than 500 times in it. The whole rule file passes the strict check with this shape. On random books of trades, amendments and instructions, the limit agreed with an hour-by-hour count in all 565 decisions. Run directly on the trial's rules, a partial fill, a second declaration, windows that touch, an agent declaring several windows, an agent declaring one window and trading it in one submission, an id that is the digest of another window, a window outside the mandate and a trade naming a window not yet declared all behaved as described above.

It changes the shape of a trade's terms, so it is to be built before anyone keeps a ledger.

**As built (December 2026).**

- **One way in.** Every door (the command line, the agents' tools, imports, the seed and the API's question "would this be accepted") goes through one piece of code, `acts/submission.py`. It reads a delivery as `start/end`, as a product such as `peak 2027-03`, `base 2027-Q2` or `offpeak 2027`, or as the id of a delivery on the record, and works out its windows and its id. When the delivery is new, the declaration and the act that names it go to the ledger as one `transact`: both commit or neither does, and a lost answer is unknown, never a refusal, as for any act.
- **Products** are worked out by `packs/power_fixed_price/products.py` from the convention a market declares (`MarketConvention`: `eex_germany` or `ice_britain`), by the `commodities` library (now a runtime dependency). A product of one window (a month of base, one day of peak) is declared like any window, without its description; a product of several windows keeps its description beside it.
- **Two desks at once.** Two submissions declaring the same new delivery conflict in the ledger, and one is turned away with nothing recorded. That race comes with this design, so the submission asks again, up to three times, and the second time the delivery is on the record and the trade goes alone. Any other conflict is the caller's to send again, as before.
- **Asking first.** A question about a trade on a delivery not yet on the record is about two acts, the declaration and the trade. They are asked about as one decision ([morpholog#1028](https://github.com/jordan-dimov/morpholog/issues/1028), `explain_acts`, released in v0.0.24), and the answer is the trade's own unless the declaration would be refused. Asking never declares anything.
- **A refusal says what decided it.** A refusal of the two acts together is reported with the rule, the figures and the place the ledger gave in that decision. The ledger is never asked again to explain it: a second question reads a later moment and could give another reason, or none.
- **Seeing a delivery.** `GET /deliveries/{id}`, the agents' `delivery` tool, `glasshouse delivery` and a page linked from every trade and order list every window of a delivery, within one organisation. A trade or an order of several windows says how many, so a month of peak never reads as one stretch. A person with the right to declare deliveries can put a product on the record without trading it (`glasshouse declare-delivery`), so that an agent may then trade it.
- **The ledger keeps windows apart.** A delivery of several windows is refused if two of them overlap or touch (`windows_are_apart`), whatever order they are sent in; one written by hand with touching windows is written as one window.
- **Imports** read the deliveries on the record once, declare the new ones the rows name in one batch, each its own decision, then propose the rows in another batch as before. A delivery is a fact that changes nothing until something names it, so a row the ledger then refuses may leave its delivery declared, and nothing else; a preview declares nothing. A row whose delivery was not declared is not sent, and the report says what happened to the declaration, never that the trade was refused. A row with an empty `delivery`, or an instant finer than a microsecond, is quarantined on its own. On 17/12/2026, 200 rows each on a new delivery took about twice as long as on main (12 to 29 s against 6 to 10 s, on a busy laptop); 200 rows sharing one delivery took as long. A row gives its delivery as `delivery_start` and `delivery_end`, or as one `delivery` column.
- **Read side.** A trade's row gives `delivery_start` and `delivery_end` as its delivery's first start and last end, beside the delivery's id, its number of windows and its description. Positions and marks are summed over every period of every window.
- **Checked.** `tests/test_products_integration.py` captures, limits, amends, fills and values base, peak, off-peak and an ordinary window in hourly, half-hourly and quarter-hourly markets across the March and October clock changes, and compares every position and mark with periods counted independently from each exchange's published hours. It also sends a delivery's windows straight to the ledger in different orders, and loses the answer to a real commit of a trade and its new delivery (one of each is recorded, and sending it again changes nothing).

### Self-verification

Because the ledger and the payloads are mechanically checkable, the law yields a product pillar, not just a discipline: **`glasshouse verify`** (five independent legs) replays the audit log and compares it with the facts the ledger holds, re-hashes the payloads against their admitted hashes, checks the deployed model hash against what the ledger was committed under, checks the **Merkle history tree** (Morpholog's tamper-evidence: the checkpointed prefix is consistent and unrewritten, anchored by `glasshouse checkpoint`), confirms the official inspection views still name the programme, and reports orphans and missing payloads. A portable evidence pack (`glasshouse evidence-export`) recomputes the same Merkle root **offline, with no database** (`glasshouse evidence-verify`). The promise it makes is concrete and rare: *you can prove, on demand, that the operational database still agrees with the governed ledger.* No ETRM ships that; here it falls out of one sentence of discipline, and it sits alongside import, P&L, corrections and audit as a headline capability.

**One process.** With nothing to keep up to date, the web service and PostgreSQL are the whole system (`docker compose up` and you are running). The web service keeps a few Morpholog processes running as its own children, because starting one was most of the cost of a small call; each is asked whether it still fits the ledger before each use, and is replaced if it does not (`commit/resident.py`). The outbox's lease-and-retry machinery exists for *external* delivery and is reserved for it; a worker joins a deployment when there is something to deliver.

**The generated per-predicate SQL views are the read model.** Operational screens, the API, auditors and BI all read the same ones: `CREATE VIEW` per predicate with the declared column names, versioned with the model and stamped with its hash, so a read breaks loudly (at view regeneration) rather than silently when a predicate changes shape. Never raw JSONB.

**The governed commit layer is [Morpholog](https://github.com/jordan-dimov/morpholog)** — and this is deliberately an implementation detail, not the headline. Users interact with a normal HTTP API, PostgreSQL views, CSV imports and documented workflows. Morpholog is the reason the audit trail is unusually good: invalid state is structurally uncommittable; every committed event records the actor and authority; corrections supersede with full history; as-of is native. Adopters do not need to learn it on day one; their developers find it when they ask "why is this part so trustworthy?", and extend the rule model when their business demands it. (One rule is absolute and inspectable in the code: **writes to governed state only ever go through the commit layer** — no ORM writes, no exceptions.)

**The killer query** the architecture exists to serve: *show me my position and P&L by delivery period, by book, using the official curve as of this business date* — and, when challenged, *show me the evidence for that number*. P&L is why teams adopt; the audit regime is why they trust it.

### The Morpholog integration surfaces (summary; full contract in `docs/morpholog-integration-contract.md`)

Glasshouse depends on Morpholog for governed commits, and needs five integration surfaces, all agreed with upstream (06/06/2026): **batch proposal execution** (`run --batch` -- each row its own transition, never all-or-nothing), a **canonical model hash** (rules-identity over canonical source), a **schema manifest** (one artefact feeds all codegen and drift-checks), **generated per-predicate SQL views** as the inspection surface (upstream's improvement on our filtering ask), and eventually **pattern-based authority** (parked; our capability model is the forcing example). Delivered and adopted since: the model hash and schema manifest (07/06/2026), claim disciplines (09/06/2026), and `run --batch` plus the generated stdlib Python client -- codecs, envelopes, the subprocess adapter and typed models emitted by the binary itself, replacing Glasshouse's whole hand-rolled integration layer (11/06/2026). Evidence-pack manifest extension points and the hash-chained audit log are coordinated; PG18 is in upstream CI. **v0 blocks on none of the rest** -- it builds against current Morpholog and adopts each surface as it lands.

## 7. The API contract

- **As built (11/11/2026):** the read addresses, the dry run (`POST /explain`) and the browser import exist; there is no JSON address that records a trade or a curve yet (#119 adds the trade ticket). Agents read and propose through MCP (`docs/mcp.md`), under the same rules. The list of addresses is in `docs/development.md`.
- Friendly, conventional REST surface (`POST /trades`, `POST /curves`, `GET /positions`...), because adopters want a normal API. The *semantics* are admission, and the docs teach them: a write is a proposal; acceptance commits an event; rejection is a lawful, documented outcome (with a structured reason and an `explain` endpoint that answers "what would make this admissible?"), not an error.
- **Generated, typed, checked -- not magically dynamic**: the morpholog binary generates the whole typed client (`morpholog generate python-client`: codecs, envelope models, the subprocess adapter, a request model per transformation, a read model per predicate), stdlib-only, committed to the repo and drift-checked by regenerating against the live binary. Pydantic lives at the HTTP boundary, where API request models are built *from* the generated types (org from auth context, actor from session, never from a request body). The API, its validation, its OpenAPI docs and the governed rule contract come from one source; runtime-dynamic generation is deferred until ergonomics clearly demand it.
- The generated client's codecs handle the wire format both directions, including outbox intent payloads, validating and never coercing. Money and quantities are Decimal from strings, never via float.
- Typed outcomes: the client returns `Committed | Rejected` as typed envelopes and raises on operational failure — the two most likely integration bugs (rejection-vs-failure, gate-vs-question) made unrepresentable.
- **The ledger's answer is final.** Once the ledger has confirmed a commit, no later failure may turn that confirmation into a failed action, at any door. A change is accepted, refused or unknown. Unknown is said as itself and never guessed at. A change that carries an id its caller chose (a trade, an instruction, a proposed mandate) is settled by sending exactly the same again, because the ledger takes an id once: it is accepted now, or refused because the id is on the record, and then what is recorded under it is compared. Any other change is never sent again: finding it on the record confirms it, and not finding it yet does not show that it was refused. What cannot be settled goes to a person. Whether the read tables show the change yet is a separate statement beside the answer, never part of it.

## 8. Stack

Python **3.13+** (CI matrix 3.13 to 3.15; the floor is adoption-friendliness, the ceiling is what the Docker image and CI's live job run) · uv (locked) · ruff · mypy (blocking) · pytest + Hypothesis · FastAPI + Pydantic v2 · SQLAlchemy 2 Core (governed state read only via the generated per-predicate views; full on app schema) + psycopg3 · Alembic (app schema only) · structlog (JSON, run-id via contextvars) · Typer (the operator CLI; a thin `main(argv) -> int` wrapper keeps the exit-code contract testable) · **PostgreSQL 18 floor**, without extensions; data checksums (on by default at initdb) complement `glasshouse verify` at the storage layer. TimescaleDB was a dependency until December 2026, for one table of positions that no longer exists. If battery telemetry ever needs it, it belongs in an instance of its own, never under Morpholog's schema · the `morpholog` binary via multi-stage Docker (a checksum-verified upstream release, no Rust toolchain in the build; `GLASSHOUSE_MORPHOLOG_BIN` for dev) · an outbox worker as a second process, when there is something to deliver · docker-compose for the full stack · GitHub Actions running format, lint, types, tests, plus an integration job that installs the pinned morpholog release against PostgreSQL and runs the full suite live (the client drift contract, the needle lifecycle, the book at past moments) under a coverage gate.

## 9. Production readiness ladder

Honest, and part of the product: adopters need to know where they stand.

- **L0** — local dev / evaluation (compose up, seed data, run the workflows).
- **L1** — internal pilot (your data, your team, no reliance).
- **L2** — shadow book: Glasshouse runs alongside the spreadsheets or incumbent, reconciled daily. *This is the designed adoption path*, and the product supports it explicitly: import the incumbent's or the spreadsheet's exports, compare Glasshouse P&L against the existing P&L, show the breaks, resolve the mapping issues, export the reconciliation report. A startup may adopt directly; a scaleup will shadow first — the imports workbench and the reconciliation primitives (v1) exist for the scaleup.
- **L3** — operational book of record for a small portfolio.
- **L4** — controlled production with independent review of the deployment and the rule model.
- **L5** — supported enterprise deployment (with an implementation partner).

A `SCOPE.md` in the repo states plainly what Glasshouse is not (not certified for regulatory reporting; not an optimiser; not a price source; not advice) and maps features to ladder levels, so nobody mistakes ambition for certification.

## 10. Commercial engines

- **Engine B — implementation and services** (the realistic early path): A115 and partner consultancies sell implementation, migration, customisation, rule-model extension and support around the open core. Every engagement leaves the core better and a referenceable deployment behind.
- **Engine C — embedded platform**: A115 runs its own commercial products on Glasshouse — its BESS revenue verification work uses Glasshouse as the operational ledger underneath. Dogfooding is the strongest signal an open core can send: the maintainers bet their own deliverables on it.
- **Engine A — hosted SaaS**: deliberately *not* initially. Self-hostable and implementation-friendly first; a managed offering only if pull demands it.

Secondary benefits that cost nothing and are not the identity: Glasshouse is also the living companion to the ETRM System Architecture guide and the A115 curriculum, the substrate for the educational simulator (v3), and Morpholog's first real embedder. These are consequences of building it well.

## 11. Demo assets (sales, not ceremony)

- **The golden evidence pack**: a directory any developer, auditor or investor can open — admitted claims, rejected proposals, curve identities v1/v2, MTM results, the as-of report, the lineage graph. More persuasive than any UI, shipped from v0. The format is a versioned, content-addressed manifest whose hashes chain to the ledger and the payload store, so a pack is verifiable offline (`glasshouse verify-pack`) -- and it is designed once, in coordination with Morpholog's WP5 audit-pack work, because the same format is the deliverable shape of A115's verification engagements (engine C made concrete: one pack format, three products). The extension contract is pinned with upstream (06/06/2026): entries of `{role, hash, media_type, locator?}` chained to the ledger by transition ids; full offline verifiability strengthens further when Morpholog's hash-chained audit log lands (Glasshouse is its forcing pressure, and it has moved up the upstream queue). One pack, two faces: the **machine-verifiable bundle** (manifest, hashes, transition ids, model hash, payload locators) is the source of truth, and the **human-readable report** (HTML/PDF: the trades, the curve versions, the valuation explanation, what changed, the exceptions, a sign-off section) is a rendering of it -- auditors and investment committees consume the report; `verify-pack` consumes the manifest. Nobody is handed a content-addressed manifest and told it is the deliverable.
- **The Tuesday curve correction** (as an executable example): trade captured; curve v1 official; MTM admitted; curve corrected to v2; v1 superseded but not erased; MTM against v1 now rejected, with the explanation; as-of 10:00 yesterday returns the v1 world; as-of now returns v2. Ten minutes, four audiences (trader, developer, auditor, student), one story.
- **The Monday morning script**: import trades.csv and curves.csv, get positions and P&L by period by book, correct a curve, watch the P&L move *and be able to say exactly why*.

## 12. UI and operator experience

Server-rendered **Jinja2 + HTMX** (Alpine.js permitted only for tiny local interactions), no SPA, no React, no Node build step. CSS: **custom properties + a small hand-written component layer** (tokens, base, layout, and per-component files for table/badge/drawer/forms), not Tailwind -- a control room needs a small disciplined design system kept coherent in one place, not utility classes scattered through templates. For a product that is tables, filters, forms, workflow states, drill-downs and evidence views, server-rendered HTML is not the compromise; it is the correct architecture, and it keeps the UI an honest projection of the backend workflows. The product is API-first but not API-only.

**The aesthetic, named: Glasshouse Control Room.** Dense but calm; operations-grade, not SaaS-dashboard; light mode first; neutral palette with one restrained accent; compact rows, tabular numerals (`font-variant-numeric: tabular-nums`) everywhere money or quantity appears; negative values and breaks unmistakable; no gradients, mascots or decoration. The UI should whisper *you can trust me under pressure*, not *look how modern I am*.

**The six screens** (demo scope; everything else waits):
1. **Overview** — the operational landing page, answering "can I start my day?": business date, books, latest official curves, open import quarantines, recent corrections, latest P&L run, system health.
2. **Blotter** — the centrepiece: dense filterable table, sticky header, every row under its current terms with the amendment count beside the version, the full amendment trail on the read API (`/trades/{trade}/terms`) and as a per-trade page in the next slice, export-current-view. No editable cells: an amendment is a governed proposal that supersedes the terms.
3. **Curves** — market-data operations, not a generic list: version, official status, input hash, shape profile, supersedes chain; the money interaction is *select v1 and v2, see what changed and which books' P&L it touched*.
4. **Positions & P&L** — the killer query as a screen: book x delivery period x net MWh x curve used x P&L, groupable, as-of selectable, every material number one click from its evidence drawer.
5. **Imports** — the adoption workbench: upload CSV, preview, validate, quarantine with reasons, accept the good rows, download a corrected template. A prospect should be able to bring their own spreadsheet to the demo.
6. **Audit / Evidence** — a **number-defence page**, not a raw event log: for any figure, the value, the trades, the curve version, the source imports, the lifecycle events, any relevant rejections, the actor and authority, and the evidence-pack export.

**As built (11/11/2026).** The six screens exist. In the navigation the Blotter is called Trades and Positions & P&L is called Positions, because a first-time visitor knows those words; the addresses are unchanged. Three things described above are not built and have issues: the number-defence page (#121; the Audit screen today is the history of changes, a list of recent refusals, and the check and export), export of the current view (#118), and the corrected-template download (part of #120). The top bar reads `Now` or `As of …`, beside the system time in UTC, and only Trades and Positions can show the past so far (#41).

**Four UI laws.** (1) **As-of mode is global and visible**: the top bar always shows `Now` or `As of …`, with a persistent banner in historical mode — most systems bury as-of; Glasshouse leads with it. (2) **Every write surfaces one of three outcomes** — Committed, Rejected (lawful, with the explanation one click away), Failed (operational) — and the distinction is visible everywhere. (3) **No silent grid mutation in a governed system**: explicit proposal forms, server-side filters and pagination, CSV export; a heavyweight grid component only if real users later demand it, and locally, never as an excuse to go SPA. (4) **Every screen is a rendering of a public API query** -- UI views and the JSON API share one query layer, no private UI queries; the UI is the standing proof that the API suffices. (5) **Every material number is explainable in place** -- not merely clickable through to an audit page somewhere else: hover or drawer gives the quick explanation (curve version used, trade count, last correction time), one click gives the full evidence, export gives the pack. The number defends itself where it stands.

A tiny internal design system from day one (`PageHeader`, `FilterBar`, `DataTable`, `StatusBadge`, `Money`/`Quantity`/`PeriodLabel`, `AsOfBanner`, `EvidenceDrawer`, `ProposalResult`, `ImportPreview`, `CorrectionDiff`), with one restrained, consistent status palette (committed / rejected / superseded / official / draft / quarantined / break / reconciled).

## 13. Hosted demo deployment (Render)

Deployed from a **`render.yaml` Blueprint from day one**, but the demo profile is deliberately minimal:

```
Demo profile (public demo, and local dev):
  glasshouse-web      Docker web service (FastAPI + UI)
  glasshouse-db       Render Postgres 18 (managed)
  seed-reset          nightly cron job

Production-like profile (documented, exercised in CI, not the demo):
  glasshouse-web + glasshouse-worker (outbox) + Postgres
```

The worker joins a deployment when external effects force it; the demo has none. Fewer moving parts, fewer failure modes.

- One multi-stage Docker image (a fetch stage installs the pinned `morpholog` release binary, checksum-verified; Python runtime copies it in); web and worker run the same image with different commands. The pin lives in exactly one file, which CI installs from too, so the binary gating a merge is the binary that deploys.
- Migrations and the Morpholog schema bootstrap run in a **pre-deploy command**, never at app startup. It checks the programme against the claims the ledger already holds and that every managed index is in place: a deployment whose rules do not fit its ledger fails the deploy, where someone is watching, rather than at the first write.
- Internal/private-network database URL for app-to-Postgres traffic; environment groups for config shared across web and worker.
- `/healthz` (liveness) and `/readyz` (database connectivity + morpholog binary + a commit-layer round-trip). The Overview screen's health tile renders the same call, so the probe and the screen cannot disagree.
- Seed/reset as a one-off or cron job: the demo resets nightly to a known book.
- **Demo login** (simple auth): public financial-looking demos attract junk traffic and accidental misuse.
- Postgres 18 is the floor; the full suite runs green against it, in CI and locally.
- The demo is **readiness-ladder L0** and says so in its footer ("Evaluation demo · L0", linking the readiness section of SCOPE.md); no production claims anywhere.

Operational notes, each learned the hard way on the first live deploy:

- **An environment-variable change does not redeploy.** The running process keeps the old environment until the next deploy, so a configuration fix looks applied and is not.
- **Blueprint auto-sync can stall silently.** `status: in_sync` is not evidence; compare `lastSync` against the commit you expect. A variable declared in `render.yaml` that never synced is indistinguishable, from the app's side, from one that was never written.
- **A green probe proves the moment, not the day.** An intermittent condition on the managed database once left the demo healthy at noon and refusing every ledger read at 02:30. The cause is gone (the engine no longer needs the assertion that tripped on it), and the lesson stands: configuration that is only exercised by the failing case needs a test, not an observation.
- **The agents' door is off unless a token is set.** `/mcp` exists only when `GLASSHOUSE_MCP_TOKEN` is configured on the service; it is deliberately not in the Blueprint.

## 14. Guardrails

- **Commercial pull beats elegance, with one exception**: the writes-only-through-the-commit-layer rule and the supersede-never-overwrite rule are non-negotiable; they are the product.
- **Simulator pull**: the educational layer (v3) consumes Glasshouse; its conveniences (fixtures, forgiving flows, scenario magic) must never leak into the core. Core stays strict and boring.
- **Morpholog stays second-level publicly** — which also serves Morpholog's own doctrine (its identity is the general evidence-regime substrate, not "the ETRM engine"); the morpholog repo's next worked example remains the EU AI Act one. Friction discovered by Glasshouse is reported upstream as issues, never worked around silently.
- **Regulatory precision**: REMIT II is Regulation (EU) 2024/1106 with a 2026 implementing layer; secondary-sourced dates (e.g. quarterly forward-exposure reporting timing) are not made load-bearing anywhere without the primary text.
- **Performance honesty**: the commit layer is measured (~1.6s/commit on a 100k ledger; latency harness in-tree upstream) and right for book-of-record volumes; the concurrency law (govern lifecycle events, not ticks) is the stated answer to "will it scale", and the numbers are published, not hidden.
- **No graveyard**: the first release is narrow but genuinely usable (the Power Trading Core), not a demo, not an architecture sample. Estimated honestly: v0 is 2-3 weeks of focused pair-programming, not one.
- **An absent result is not a zero.** A derived business view must tell apart a fact that is absent, a result that is incomplete, and a result that is genuinely zero: "no breaches" is not "breaches could not be read", and a portfolio total over the trades that happen to have a curve is not a total over the book. The distinctions belong in the model (derived claims that name what is missing and why), not in defensive Python around it. First applied to valuations on the business date (#44: `ValuationGap` names each trade that cannot be valued that day and why).
- **A position limit is a check on each act, not a promise about the book.** A trade counts in its book from its trade date onwards, until a later version replaces it; it never changes the days before. When an act is decided, the cap standing then is applied at every time the act changes, on the act's date and on every later day, to the book as it stands on that day with everything recorded so far counted on the day it is dated. Trades may carry an earlier date (an import brings in last week's deals), so this is what keeps the check right for them. An amendment changes the book from the date it takes effect, both where its new terms deliver and where its earlier terms delivered: moving or shortening a trade can leave the book further out in the periods it leaves. The cap is in MW and holds at every instant, not on the energy of a delivery period, so it means the same in an hourly, a half-hourly and a quarter-hourly market. It applies to each side of the book on its own: the bought side (the net position plus what open buy instructions hold, as if they all filled) and the sold side (the same for sells). An act may not take either side past the cap, or further past it where it already stands past, whatever it does to the other side. It need not bring a side back: a sell instruction placed where the book is past the cap on the bought side is allowed, because it takes nothing further and lets the position be reduced. Requiring a book to come back within its cap would be a separate control. A time the act leaves as it stands is not judged. None of this keeps the book within its cap. A fill is booked whatever it breaks, and a limit breach is recorded with it exactly when it takes either side past the cap or further past it; a fill that only uses room its instruction already held records none. The cap is not dated: a lowered cap governs the next act and re-judges nothing already booked, so a book can stand over a cap it kept to when its trades were booked. Which periods stand over the current cap is a reading of the book, not one of these checks (#157). Cancelling or rejecting an instruction only frees room. An instruction holds room from the moment it is placed until it ends or its time passes; the book it is set against is read from its placed date onwards.

## 15. Open items

- ~~Smoke-test Morpholog against PostgreSQL 18~~ -- resolved upstream: PG18 joined Morpholog's CI matrix, and 18 is now the floor there and here.
- PostgreSQL 19: nothing holds Glasshouse at 18. On 01/01/2027 the full suite passed on 19.0, and on the demo book a dry run (23 ms) and a recorded trade (46 ms) took as long as on 18.7. A larger ledger is not measured there, and PostgreSQL 19.0 plans some of Morpholog's statements more slowly as indexes grow ([morpholog#964](https://github.com/jordan-dimov/morpholog/issues/964), open). The compose file, CI and the demo stay on 18 until the demo's database is moved.
- Subject/ID conventions (UUIDv7 minted app-side; symbolic identities for market vocabulary, e.g. `curve:DE_POWER:2026-06-02:v2`) — fixed early; they are the public vocabulary.
- ~~Organisation-level multi-tenancy~~ -- resolved: the organisation IS the tenancy boundary, structural from day one; single-org deployments are the assumption until pulled.
- ~~CSS approach~~ -- resolved: custom properties + small hand-written component layer, no Tailwind, no Node.
- The docs set, as it turned out: `README.md` (for a first-time visitor), `docs/coverage.md` (what it does and will do), `docs/development.md`, `docs/mcp.md`, `docs/morpholog-integration-contract.md`, `docs/operations/upgrading-morpholog.md`, `SCOPE.md`. Still to write: a domain model page, a page on corrections and audit, and `CONTRIBUTING.md` (aimed at senior energy technologists, programme alumni, integrators, and embedder authors — not drive-by OSS traffic).
