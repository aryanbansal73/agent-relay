# SQLite or PostgreSQL

The hub keeps its data in six SQLite files in the state folder. That is the default, needs no setup, and is right for one hub and a handful of machines. PostgreSQL is an option for when you want the data on another machine, your own Postgres backups and tools, or several programs reading it at once. It does not make a small hub faster.

## Move to PostgreSQL

```sh
pip install -r requirements-postgres.txt
createdb relay                      # an empty database, in UTF-8
# stop the hub first
python -m relay.recovery backup hub.backup --key KEYFILE              # see recovery.md
python -m relay --state .relay database to-postgres postgresql://localhost/relay
python -m relay --state .relay database status
# start the hub again
```

If the URL holds a password, do not type it as an argument, where other programs can see it. Use `-` and paste the URL: `python -m relay --state .relay database to-postgres -`.

The move:

- refuses to start while something answers on the hub's port, or if the destination already holds a hub;
- copies every row in one transaction per part and compares both sides, row by row, before it keeps anything;
- writes the URL to `STATE/database-url`, readable only by you, and renames the old files to `*.before-postgres`, so an older hub cannot carry on with stale data.

If it fails, the hub still uses SQLite and nothing was changed. You can run it again.

## Move back

Stop the hub and run `python -m relay --state .relay database to-sqlite`. The data in PostgreSQL stays where it is. Drop its `relay_*` schemas when you no longer want it.

Do not go back by renaming the `*.before-postgres` files: they miss everything since the move.

## Good to know

- `RELAY_DATABASE_URL` overrides the file. `RELAY_DATABASE_SCHEMA` changes the schema prefix, `relay` by default, so that two hubs can share a database.
- Traffic to a PostgreSQL server on another machine is only encrypted if the URL asks for it: add `?sslmode=verify-full`.
- `relay.recovery backup` works the same on both. The archive always holds SQLite files, and `restore` always restores to SQLite.
- One process still writes at a time per part, as with SQLite. This keeps approvals and leases safe. Running two hubs on one database is not supported.

## For developers

`relay/db.py` opens all databases. The SQL is written once, in SQLite's dialect, and translated where the two differ. `relay/dbmove.py` does the move. To run the tests on PostgreSQL:

```sh
RELAY_TEST_DATABASE_URL=postgresql://localhost/test pytest tests/test_database.py   # the move itself
RELAY_DATABASE_URL=postgresql://localhost/test RELAY_DATABASE_SCHEMA=auto pytest     # everything else
```

The second one leaves a set of schemas per test behind, so use a database you can drop.

## Speed

PostgreSQL does not make one hub faster. With 150 tasks waiting, adding one more took about 11 ms on SQLite and 22 ms on PostgreSQL, both on the same computer (measured in December 2026 in a cloud container). Reading a task took 2 to 3 ms on both. Choose PostgreSQL for backups while the hub runs, for a database on another computer, or if you already look after one.
