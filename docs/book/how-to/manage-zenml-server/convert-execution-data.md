---
description: >-
  Store the execution data of existing snapshots, runs and steps once per
  distinct text, and delete the stored texts that nothing uses.
---

# Convert existing execution data

With [deduplicated execution data](../../getting-started/deploying-zenml/deploy-with-docker.md#deduplicated-execution-data), each distinct pipeline configuration, environment and source code text is stored once. Records written before that still hold their own copies. The `zenml execution-payloads` commands convert those existing records, so that a self-hosted database shrinks without losing anything.

The commands work directly on the SQL database of the ZenML server. Run them from a machine with this ZenML release installed and with the database URL configured, the same way the server is configured, for example:

```shell
export ZENML_STORE_URL="mysql://user:password@db-host:3306/zenml"
```

Every response of the server is the same before and after the conversion.

## Before you start

Do these steps in this order:

1. **Upgrade every process.** Every ZenML server and every client that connects to the database directly (with a `mysql://` URL instead of through the server) must run a release that can read the converted records, which is this release or a later one. Start an upgraded server once: this upgrades the database, which the commands need. The `ZENML_STORE_EXECUTION_PAYLOADS_ENABLED` setting does not need to be on to convert, and converted records stay readable when it is off.
2. **Stop every ZenML server and every client that connects to the database directly.** They stay stopped until you are done with `convert`, `prune` and `OPTIMIZE TABLE` below. A process that keeps running can change a record while `convert` works on it, which makes `convert` stop with an error, or start using a stored text again while `prune` deletes it, which would leave that record pointing to a text that no longer exists.
3. **Take a backup of the database.** After `convert`, the only way back to the previous storage is to restore that backup. For example, with MySQL:

```shell
mysqldump --single-transaction --hex-blob --databases zenml > zenml-before-convert.sql
```

## Check how much is left to convert

```shell
zenml execution-payloads status
```

This prints, for each kind of text, how many records still hold their own copy, and how many distinct texts are stored. It only reads, so you can run it at any time, also while servers are running.

## Convert

Run `convert` and `prune` only while every server and direct client is stopped. If a record changes while it is being converted, `convert` stops with an error and leaves that record as it was; stop the process that still writes, and run `convert` again.

```shell
zenml execution-payloads convert
```

`convert` works in small batches and keeps every finished batch. You can stop it at any time, for example with `Ctrl+C`, and run it again later: it continues with the records that are not converted yet. When it finishes, `zenml execution-payloads status` shows `0 pending` for every kind of text.

## Delete unused texts

A text that no record uses any more, for example after runs were deleted or after `convert` was stopped halfway, stays stored until you prune it. With every server and direct client still stopped, count those texts first, then delete them:

```shell
zenml execution-payloads prune --dry-run
zenml execution-payloads prune
```

`prune` only deletes from the database. Backups you took earlier still contain every text they held.

## Give the disk space back

MySQL keeps the space of the removed copies inside its table files, and reuses it for new data. To return that space to the disk, run `OPTIMIZE TABLE` on the converted tables once `convert` and `prune` are done, before you start the servers again:

```sql
OPTIMIZE TABLE pipeline_snapshot, step_configuration, step_run, pipeline_run, execution_payload;
```

`OPTIMIZE TABLE` rebuilds each table, which takes time and needs free disk space about the size of the largest table.

When everything is done, start the servers and clients again.
