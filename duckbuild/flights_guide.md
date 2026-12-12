# Writing Flights

Flights are MotherDuck's Python jobs. Duckbuild deploys them from the repository, runs them in jobs, watches their runs, and lets jobs build only what they loaded. This guide covers what Duckbuild reads from a flight. MotherDuck's own guide covers writing the Python.

## Files

Each flight is a directory in the project's flights directory (`flights` unless the project sets another). Any directory with a `flight.metadata.json` is a flight.

```text
flights/
  orders/
    flight.metadata.json
    main.py
    requirements.txt
    chart.mmd
```

- `main.py` is the flight's code. `requirements.txt` and `chart.mmd` (its Mermaid chart) are optional. A file that's missing means the flight has none.
- `flight.metadata.json` can set `name` (the directory's name otherwise), `config`, `max_runtime_sec`, `instance_type`, `access_token_name` and `flight_secret_names`. A field it leaves out keeps whatever MotherDuck has.
- It can also set three keys of Duckbuild's own: `run_grantees` (who may run it besides its owner: `role:<name>`, `user:<name>` or `organization`), and `run_on_deploy` and `run_on_pull_request`, both true unless set false.
- What runs a flight is set in Duckbuild, not in the file: a job with a Run Flights step, which can build right after it, or a schedule of the flight's own on its page, which is its cron in MotherDuck and in UTC. A schedule in the file is ignored.
- A merge or release job usually deploys the flights, runs the ones whose code, requirements or config changed, and then builds. `run_on_deploy` false leaves a flight out of that.

## The Database

Read the database to write to from config, never from a name in the code:

```python
DB = os.environ["TARGET_DATABASE"]
```

Each deploy sets that key (`TARGET_DATABASE` unless the environment names another) to the environment's database, over the flight's own `config`. The same code then writes to production, to a developer's database, or to a pull request's clone.

When a pull request changes a flight, a CI job with a Run Flights step runs it against a clone of the database, then builds the models downstream from what it loaded. It sets `DUCKBUILD_PULL_REQUEST` to the pull request's number. A flight can check it to load less, for example a day instead of a month.

The job's check links each run and shows the rows each table got beside production's last successful run. It also warns about progress lines that won't be read as intended. Once they've all passed, later pushes don't run them again until the code, requirements, config or settings of one changes. Then they all run again, against a fresh clone.

## Failing

A flight that fails must exit non-zero, for example by letting an exception escape `main()`. Duckbuild alerts on a run that fails, and only a run that succeeds counts as landed.

## Saying What It Loaded

A scheduled job can build only what landed: each scheduled run builds the dbt sources that read the tables the environment's flights loaded rows into since its last successful run, its own flights' included, and what's downstream of them. A merge or release job adds what its own flights loaded to the models that changed. To know which tables those are, Duckbuild reads MotherDuck's `@flight-run` progress lines from the flight's log. Print one when a step starts and one when it ends, each on its own flushed line. A logger's prefix before the marker is fine if it's only times, numbers and a level, such as `2026-05-31 10:22:01 INFO @flight-run load ok`:

```python
print("@flight-run load running", flush=True)
count = con.execute(f'INSERT INTO "{DB}".main.orders SELECT * FROM staged').fetchone()[0]
print(f"@flight-run load ok rows={count} effect=table:main.orders", flush=True)
```

- `effect=table:<name>` names a table the step wrote. Name several in one field, comma-separated: `effect=table:main.orders,table:main.items`. Quote the value if it has a space.
- A name without a database is in the environment's database, so `main.orders` is enough. Tables in other databases are left out, since dbt doesn't read them through the environment's share.
- `rows=<n>` on the same line says how many rows the step added or changed. Print `rows=0` when it found nothing new. A table is left out of the build when every finished step that names it printed `rows=0` or was `skipped`. When nothing the flights wrote got rows, the job's run builds none of their sources.
- Without `rows=`, Duckbuild assumes the table got rows. The same goes for a count above 0 on a line naming several tables, since it can't tell which got them. Print a step per table when that matters.
- A step's `running` line doesn't count; the `ok`, `failed` or `skipped` line does.

Effects are read only from a whole log. Duckbuild keeps the last 2,000 lines of a long one, and then reads no effects at all, so keep the log shorter than that.

Without effects, Duckbuild looks in MotherDuck's query history, where it's on the plan, for the statements that wrote a table. Those give no row counts. When it can't tell what a flight wrote, the job builds everything it builds.
