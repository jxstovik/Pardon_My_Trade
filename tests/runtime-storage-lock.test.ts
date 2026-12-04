import assert from "node:assert/strict";
import test from "node:test";
import { existsSync, mkdtempSync, readdirSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir, hostname } from "node:os";
import { join } from "node:path";
import Database from "better-sqlite3";
import { acquireMigrationLock, loadRuntimeConfig, prepareRuntimeStorage } from "../src/config/runtime-config.js";
import { closeSync } from "node:fs";

function migratedWorkspace() {
  const dir = mkdtempSync(join(tmpdir(), "pmt-lock-"));
  const legacy = new Database(join(dir, "pmt.db")); legacy.exec("CREATE TABLE t(id TEXT PRIMARY KEY)"); legacy.close();
  const db = new Database(join(dir, "pmt.sqlite"));
  db.exec("CREATE TABLE pmt_runtime_migrations(migration_name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)");
  db.prepare("INSERT INTO pmt_runtime_migrations VALUES(?,?)").run("legacy-pmt-db-v1", new Date().toISOString());
  db.close();
  return dir;
}

test("already-migrated legacy pmt.db never needs the migration lock (stale lock no longer bricks startup)", async () => {
  const dir = migratedWorkspace();
  try {
    writeFileSync(join(dir, "pmt.sqlite.migration.lock"), ""); // the Nov 12 orphan shape
    await prepareRuntimeStorage(loadRuntimeConfig({ PMT_DATA_DIR: dir } as NodeJS.ProcessEnv));
    assert.ok(existsSync(join(dir, "pmt.sqlite.migration.lock")), "untouched: not needed");
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test("migration lock reclaims a dead same-host owner but refuses a live one", () => {
  const dir = mkdtempSync(join(tmpdir(), "pmt-lock-"));
  const lock = join(dir, "x.lock");
  try {
    writeFileSync(lock, JSON.stringify({ pid: 2 ** 22 + 12345, host: hostname(), startedAt: "2026-11-12T08:00:00Z" }));
    closeSync(acquireMigrationLock(lock));
    assert.ok(readdirSync(dir).some((name) => name.startsWith("x.lock.stale-")), "stale lock archived, not deleted");
    assert.throws(() => acquireMigrationLock(lock), /held by a live process/);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test("empty legacy lock is reclaimed only after the stale threshold", () => {
  const dir = mkdtempSync(join(tmpdir(), "pmt-lock-"));
  const lock = join(dir, "y.lock");
  try {
    writeFileSync(lock, "");
    assert.throws(() => acquireMigrationLock(lock, 60_000));
    const old = (Date.now() - 3600_000) / 1000; utimesSync(lock, old, old);
    closeSync(acquireMigrationLock(lock, 60_000));
  } finally { rmSync(dir, { recursive: true, force: true }); }
});
