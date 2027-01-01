# Upgrading Morpholog: the database runbook

How a new Morpholog release reaches each database Glasshouse uses. The code half of an upgrade is in [How Glasshouse uses Morpholog](../morpholog-integration-contract.md). This page covers the data half.

## The rule that shapes everything

**A binary and the governed schema it writes must move together.** Migrations only go forward and are embedded in the binary (`morpholog migrate`). `init` provisions a missing schema and never alters an existing one. A binary refuses a schema that is behind it or ahead of it by name, before its first query, on every command that opens the database. A proposal reports the refusal as `not_committed`.

**`seed --reset` has its own check, because it drops the schema instead of opening it.** It refuses a database that a newer release has written: one whose Morpholog migration, app schema revision or rules it does not know. Every release lists the rule versions before it (`src/glasshouse/commit/rule_versions.py`), which is how it can tell. Nothing is changed, and the job exits 1. A deliberate rollback says so with `--allow-downgrade` (see [Rollback](#rollback)).

Releases from before this check (any commit without `--allow-downgrade`) are not held back. Their reset succeeds, reports `consistent` and leaves a database the newer release cannot use. Rehearsed on 13/12/2026 with the v0.0.20 release against migration 35.

Both directions stop **governed operations**: writes and every ledger read (the audit tail, `verify`, the curves and audit screens). Screens that read only the views may still answer, so `/readyz` is the signal to trust, not whether pages load. No process may run an older binary against a database a newer one has migrated, and a window in which one does is an outage to declare, not a detail to hide.

## The databases

| Database | Owner | Lifetime | Upgrade path |
|---|---|---|---|
| Local dev DB (the compose `db` service, port 5432) | the developer | disposable | Run `glasshouse provision` with the new binary (it migrates), or drop the volume and start again. |
| Test DB (whatever `GLASSHOUSE_TEST_DATABASE_URL` names) | the developer | disposable | None. The live suite drops and re-`init`s the governed schema on every run. |
| CI `services:` Postgres (integration job, canary) | GitHub Actions | per run | None. Every run starts empty and `init`s with the pinned binary. |
| Render `glasshouse-db` (demo) | the maintainer | persistent, rebuilt nightly by `seed --reset` | The procedure below. **Ask before touching it.** |

The Render database is written by two services from the **same image**: `glasshouse-web`, whose `preDeployCommand` runs `glasshouse provision` (`init` if absent, then `migrate`, then the sealed views), and the `glasshouse-seed-reset` cron at 02:30 UTC. The cron drops the governed schema and re-`init`s it with **its own** binary. So if only one of the two is redeployed, the next reset or the next deploy puts the database and one of its writers on different versions, and one of them refuses to work.

## The sequence upstream states

Upstream's `docs/install.md` carries the whole sequence, and it is the shape every procedure below follows:

```sh
# 1. stop every process on the database: sessions, workers, the service
morpholog audit checkpoint --database-url "$DATABASE_URL" > before-upgrade.json      # 2. with the OLD binary; keep it away from the database
pg_dump -Fc --exclude-table-data=morpholog.audit_order_txn "$DATABASE_URL" > before-upgrade.dump   # 2b. back up, the checkpoint included
morpholog migrate --check --database-url "$DATABASE_URL"           # 3. ask: exit 1 if behind or ahead
morpholog migrate --database-url "$DATABASE_URL"                   # 4. bring the schema forward
morpholog audit verify --anchor-file before-upgrade.json --database-url "$DATABASE_URL"   # 5. the record agrees with itself, and its history is unchanged
morpholog check --strict --database-url "$DATABASE_URL" glasshouse.morph             # 5b. the programme fits the stored claims
morpholog provision indexes glasshouse.morph --database-url "$DATABASE_URL" --json   # 6. indexes and statistics
morpholog provision indexes glasshouse.morph --database-url "$DATABASE_URL" --check  # 6b. nothing outstanding
# 7. start every process on the new binary
```

Stopping first is not ceremony: a process that checked the database once at start keeps writing until it is restarted, and a backup taken while processes write does not hold what they wrote after it. `glasshouse provision` runs steps 4, 5b, 6 and 6b (and the views) in order; step 5b matters because a programme that does not fit the claims the ledger holds answers wrongly, not slowly, so it refuses the deploy by name before any write resumes. The demo procedure below accepts one departure from step 1, stated where it happens.

## Procedure (demo database)

This is an **owned outage**, not a rolling upgrade. The demo is L0, and engineering zero downtime around a forward-only migration is not worth it here. Declare the window, keep every old consumer off the migrated schema as far as the platform allows, and say plainly where it does not.

Render's deploy history for both services shows no GitHub commit trigger ever firing (every deploy is a Blueprint sync, a manual API call or a platform restart), so both services are deployed by hand. Do it well clear of 02:30 UTC.

1. **Merge** the re-pin PR once CI is green on main.
2. **Look before changing anything.** From a machine with the new binary and the database URL:
   ```sh
   morpholog migrate --check --database-url "$DATABASE_URL"   # exit 1 lists what is pending
   ```
3. **Back up, and prove the backup** by following [Restore](#restore) to the end: the restored copy matches the live tables row for row, and the release that is live now runs on it. **Nothing on the live services changes until both have passed.** A fault found after the deploy is found too late, because by then the backup is the only copy.
4. **Open the window**, well clear of 02:30 UTC. Leave enough time to finish step 6 before the reset. Do not suspend the cron at this point: a suspended Render service refuses deploys, and step 6 has to deploy it.
5. **Deploy web**, pinned to the exact commit: `render deploys create <web-id> --commit "$(git rev-parse origin/main)" --wait --confirm`. The pre-deploy `provision` runs `migrate`; check its log for `migrated (...)`. **The one skew this procedure accepts**: on Render the migration runs while the old web instance still serves, so for the length of the deploy an old binary sits on the migrated schema. Governed writes and ledger reads fail. For the demo that is the declared outage. A deployment that cannot accept it must stop the old web before migrating and run the migration as its own step from the new image, then start the new consumers.
6. **Deploy the cron**: `render deploys create <cron-id> --wait --confirm`. Cron services refuse `--commit` (HTTP 400) and build the branch head, so confirm the head is the commit web took. That check is a **manual L0 guard**, not a guarantee that both services run the same image. The production shape is build once and deploy the identical image digest to every consumer, which matters more than any migration tooling. If this deploy fails, go to [If only one service deploys](#if-only-one-service-deploys).
7. **Verify, read-only, then close the window**: `morpholog audit verify --database-url "$DATABASE_URL" --views-schema morpholog_views` must report replay `consistent`, tree `intact` and views `intact`. Then run `glasshouse verify` (all five legs) and `/readyz` (all verdicts `ok`), and confirm the deployed commit with `render deploys list <service-id>` for both services (`/healthz` does not name the commit yet).
8. **Optionally re-seed now** instead of waiting for 02:30: `render jobs create <cron-id> --start-command "uv run python -m glasshouse.cli seed --reset"`. It reports only after all five verify legs pass.

`render deploys create` exits 0 on an API 404/400, so read its output rather than trusting the exit code.

## If only one service deploys

Do not close the window until `render deploys list <service-id>` shows both services live on the same commit. Until then the next 02:30 UTC reset is the deadline: an old cron with the version check refuses to run, so the demo goes without its nightly reset, and one from before the check rebuilds the database at its own version.

| What happened | What a reset without the check would do | What to do |
|---|---|---|
| Web is new, the cron is still old | Rebuild the database at the old version. The new web service then fails until it is redeployed. | Fix the cron deploy and retry. If it cannot be done before 02:30 UTC, **suspend the cron**. |
| Web's deploy failed after `provision` had migrated, and the cron is still old | Rebuild the database at the old version, which is the one the old web service needs. | Fix and retry, or go back by running the reset now with `--allow-downgrade` (an older release does not know the option: leave it out). |
| The cron is new, web is still old (the order for a model change) | Rebuild the database at the new version. The old web service keeps failing. | Fix the web deploy and retry, or follow [Rollback](#rollback). |

To suspend the cron, use the Render dashboard or the API (`POST /v1/services/<cron-id>/suspend`). Check that no reset is already running, because suspending may not stop one. When the fix is ready, resume the cron well clear of 02:30 UTC and deploy it at once. Suspending and resuming have not been tried on this project yet, so confirm each on the dashboard.

If an old reset has already run under a new web service, nothing is lost on the demo: deploy the cron, then run its reset job (step 8).

## Rollback

Migrations are forward-only, so rolling back rebuilds the schema at the old version, never downgrades it. It keeps the same no-skew rule as the upgrade, in reverse: take consumers off the new schema, rebuild the schema compatible with the old binary, then start the old consumers. It is also forced by the platform: the old web's pre-deploy `provision` runs the old binary's `migrate`, which refuses a migrated schema by name, so Render aborts an old web deploy while the schema is still new.

1. **Accept the web outage** from here on (the new web is about to lose its schema).
2. **Rebuild the schema with the old version.** Either restore the step-3 dump (see [Restore](#restore)), or deploy the previous commit to the cron (it builds the branch head, so revert on main first) and run its reset job with the override: `render jobs create <cron-id> --start-command "uv run python -m glasshouse.cli seed --reset --allow-downgrade"`. If the previous commit is from before the version check, leave `--allow-downgrade` out: it does not know the option and needs no permission. Never add the option to the nightly job in `render.yaml`. The old binary drops the governed schema, re-`init`s it at its own version, seeds and verifies. For the demo the reset is the simpler path, because nothing in it is irreplaceable.
3. **Deploy the previous commit to web.** Its `provision` now meets a schema it knows.
4. **Verify** as in step 7 above, with the cron on the same commit.

## Restore

A backup counts only once it has been restored, compared and run. All of this happens **before** any live service changes.

These steps are for a dump of a release without read tables (from [#183](https://github.com/jordan-dimov/glasshouse/pull/183)). A dump from before it carries TimescaleDB's catalogue and tables that a plain restore loses: use this page as it stood at 9bf5f0e, with that release.

**1. Take the dump and the rows to compare it with**, while nobody is writing:

```sh
export PGTZ=UTC
rows() {  # rows <database url> <directory>
  mkdir -p "$2"
  for t in morpholog.claims morpholog.audit public.curve_payload_period; do
    psql "$1" -v ON_ERROR_STOP=1 -qc "COPY (SELECT * FROM $t t ORDER BY t::text COLLATE \"C\") TO STDOUT" > "$2/$t" || return 1
  done
}
pg_dump -Fc --exclude-extension=timescaledb --exclude-table-data=morpholog.audit_order_txn "$DATABASE_URL" > demo.dump
rows "$DATABASE_URL" live
```

The demo's database still has the TimescaleDB extension, which nothing uses. A dump that carries it cannot be restored where the extension has another version (`column "schema_name" of relation "chunk" does not exist`, 30/12/2026), so the dump leaves it out. `pg_dump` has had that option since PostgreSQL 17.

**2. Restore into a new, empty database.** Work in a checkout of the release that is **live now**, not the one about to be deployed, with `GLASSHOUSE_MORPHOLOG_BIN` naming that release's binary and `GLASSHOUSE_DATABASE_URL` naming the new database:

```sh
pg_restore --no-owner --no-acl --exit-on-error -d "$GLASSHOUSE_DATABASE_URL" demo.dump
uv run python -m glasshouse.cli provision
uv run python -m glasshouse.cli verify
```

The dump leaves out the rows of `morpholog.audit_order_txn`, notes about open transactions. Restored onto another server, from a release before v0.0.25, they can make later changes fail with `audit_order_txn_pkey` ([morpholog#1104](https://github.com/jordan-dimov/morpholog/issues/1104)). If a dump has them, run `DELETE FROM morpholog.audit_order_txn` on the copy before anything writes to it.

**3. Compare every row.** `verify` shows that the copy agrees with itself. Only this shows that it is what the live database held:

```sh
rows "$GLASSHOUSE_DATABASE_URL" restored
diff -r live restored && wc -l live/*     # no differences, and the counts you expect
```

**4. Run that release on the copy**: start the application against it, check that every verdict on `/readyz` is `ok`, and open Overview, Trades, Positions and Curves.

Restoring onto Render itself (into the live database, or a new one swapped in by URL) has **not** been rehearsed. Until it has, the reset job is the rollback path for the demo, and the dump is the safety net for anything the reset cannot rebuild.

## Release-specific notes

Only for releases a database may still have to cross. The demo was on v0.0.25 on 30/12/2026, and notes for earlier releases are in this file's git history.

- **v0.0.26 (no migration, same rules)**: an ordinary deploy, and the one upgrade here that can simply be undone by deploying the previous commit. Only the indexes change: `provision` builds 17 and drops 51 that only v0.0.25 used. Until the new web instance takes over, the old one answers correctly but may be slower. Going back, the old release's `provision` puts its own indexes back. Rehearsed both ways on a ledger seeded by v0.0.25: its 115 changes decide the same, a checkpoint saved before still verifies, and no claim or audit row changed. A receipt made by v0.0.25 has to be checked with v0.0.25. Do not run `provision indexes --check` when a service starts: it fails while the other release's indexes are there.
- **v0.0.25 (migrations 042 to 045)**: the rules did not change with it. On its own it is an ordinary deploy: `provision` took a ledger seeded on v0.0.24 forward, its 115 changes decide the same, and a checkpoint saved before still verifies. Run the migration as the owner of the ledger's schema. A ledger that has held several versions of the rules also needs `morpholog provision baseline <files>`, with every version of the rule file that wrote claims it still holds. `glasshouse provision` does not run it: it stops after the migration and names the versions it needs. Run the baseline, then `provision` again. A reset needs none of this.
- **v0.0.24 with deliveries of several windows (migrations 039 to 041, Alembic 0008, rules `409aa712`)**: a trade's terms and an instruction changed shape (they name a delivery), so deploy it in the order for a [model change](#model-changes), with a reset. A ledger from an earlier release cannot be kept. Every view gains the column `_morpholog_shape_matches`, so `SELECT *` on one returns one column more.
- **v0.0.23 (migrations 036 to 038, rules `39f9f26e`)**: deploy it in the order for a [model change](#model-changes), because the rules changed too. No fact changed shape, so a kept ledger can also be upgraded in place: `provision` took a ledger seeded by the previous release forward in about 3 s, its 84 changes rehearse the same, and a checkpoint saved before still verifies.
  - Before migrating a kept ledger, run `morpholog migrate --check`. It lists any claim held twice because one figure was written two ways (`1` and `1.0`), which migration 038 merges. If `audit verify` then says `respelt`, run `rehearse`: a decision made while both stood may have been wrong.
  - The views of the facts the ledger works out change their columns. `provision` drops those five and the catalogue and creates them again in one transaction, with the permissions their owner had granted. It replaces every other view in place. It leaves every view as it was, and says why, in three cases. The ledger is already migrated by then and the app reads nothing through the old views, so rehearse on a copy first. The cases: a view of your own reads one of them (drop yours, run `provision`, create it again); one of them belongs to another login (run `provision` as that login); or someone other than the owner passed a permission on (revoke it, run `provision`, grant it from the owner).
- **One limit rule for each side of the book (December 2026, rules `f29f6028`, no new Morpholog release)**: a change of rules only, so deploy it in the order for a [model change](#model-changes). No fact changed shape. A rehearsal over the demo's 84 recorded changes decides every one the same way.
- **v0.0.22 (migrations 033 to 035)**: `provision` runs the migrations and reshapes the indexes, in 2.8 s on the demo's ledger. Arithmetic became exact, so run `rehearse` on a copy of any kept ledger first and read every row that is not `same`.

## Model changes

A change to a predicate's shape is not a migration: morpholog has no claim migration, so rows admitted under the old declaration are skew to the new binary (the named decode refuses them, the arity guard counts them). Every Glasshouse database today is fresh-`init` and the demo's nightly reset re-provisions, so a reshape costs nothing yet, but the usual order above is wrong for it: web's pre-deploy `provision` would refuse the old ledger, or leave the running web instance reading rows of the old shape.

**Order for a model change**: [back up and prove the backup](#restore), deploy the cron, run the one-off `seed --reset` (the governed schema is dropped and re-initialised at the new shape, then seeded and verified), then deploy web. Rehearse it on a copy of the live database with the same commands in the same order, the reset first: anything run before it, `provision` included, changes what the reset finds. Declare the window; there is no zero-downtime path across a reshape until upstream has a claim migration story.

## A new PostgreSQL version

Render upgrades a database in place only to the versions it lists, and on 01/01/2027 that did not include 19. Until it does, the move is to a new database.

**The demo.** Its book is rebuilt every night, so nothing is carried over. Keep clear of 02:30 UTC.

1. Take a dump and prove it, as in [Restore](#restore).
2. Merge the change to `render.yaml` that names the new database. If Render does not sync the blueprint by itself, create the database in the dashboard or through the API with the same name and settings: the next sync adopts it. `render blueprints validate render.yaml` then plans no new database.
3. Set `GLASSHOUSE_DATABASE_URL` on the cron service to the new database's internal address, and deploy the cron service.
4. Load the book: `render jobs create <cron-id> --start-command "uv run python -m glasshouse.cli seed --reset"`. The site still runs on the old database.
5. Set the same address on the web service and deploy it. In this order the site never shows an empty book.
6. Verify as in step 7 of the upgrade, and check with `select version()` that it is the new database that answers.
7. Delete the old database only after that, once `pg_stat_activity` shows the web service has left it (the old instance drains for about two minutes). Until then, going back is setting the old address again.

**A ledger someone keeps.** Stop the writers, then follow [Restore](#restore) into the new database before the services are pointed at it. Use the new version's `pg_restore`: 18's refuses a server of 19 (`aborting because of server version mismatch`).

```sh
docker run --rm -i --network host postgres:19.0 \
  pg_restore --no-owner --no-acl --exit-on-error -d "$GLASSHOUSE_DATABASE_URL" < demo.dump
```

Rehearsed on 01/01/2027 with a dump of the demo, 18.7 to 19.0: every row was equal, the saved checkpoint verified, and the live release ran on the copy. The demo was moved the same evening in the order above, with no failed health check.
