import { closeSync, openSync, readFileSync, rmSync, statSync, writeSync } from "node:fs";
import { readdir, rename, rm } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { hostname } from "node:os";
import { dirname, join } from "node:path";

function pidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

export interface BasketballLock {
  token: string;
  setStage(stagePath: string | undefined): void;
  release(): Promise<void>;
}

/**
 * Exclusive lock with dead-PID same-host stale lock recovery, orphaned `.stage-*`
 * cleanup, and synchronous `SIGINT`/`SIGTERM` cleanup handlers.
 */
export async function acquireBasketballLock(
  lockPath: string,
  busyMessage: string,
  options: { staleAfterMs?: number; cleanOrphanedStages?: boolean } = {}
): Promise<BasketballLock> {
  const staleAfterMs = options.staleAfterMs ?? 15 * 60_000;
  const token = randomUUID();
  let acquired = false;

  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      const fd = openSync(lockPath, "wx", 0o600);
      writeSync(fd, JSON.stringify({ token, pid: process.pid, host: hostname(), startedAt: new Date().toISOString() }));
      closeSync(fd);
      acquired = true;
      break;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
      let owner: { pid?: number; host?: string } = {};
      try { owner = JSON.parse(readFileSync(lockPath, "utf8") || "{}"); } catch { owner = {}; }
      const ageMs = Date.now() - statSync(lockPath).mtimeMs;
      const sameHost = owner.host === undefined || owner.host === hostname();
      const deadOwner = typeof owner.pid === "number" && sameHost && !pidAlive(owner.pid);
      const abandonedEmpty = owner.pid === undefined && ageMs > staleAfterMs;
      if ((deadOwner || abandonedEmpty) && attempt === 0) {
        const stamp = new Date().toISOString().replace(/[:.]/g, "");
        try {
          await rename(lockPath, `${lockPath}.stale-${stamp}`);
          continue;
        } catch (renameErr) {
          if ((renameErr as NodeJS.ErrnoException).code === "ENOENT") continue;
        }
      }
      throw new Error(busyMessage);
    }
  }

  if (!acquired) throw new Error(busyMessage);

  if (options.cleanOrphanedStages !== false) {
    const dir = dirname(lockPath);
    try {
      const entries = await readdir(dir);
      await Promise.all(
        entries
          .filter(name => name.startsWith(".stage-"))
          .map(name => rm(join(dir, name), { recursive: true, force: true }))
      );
    } catch {
      // Best-effort cleanup of orphaned stage directories.
    }
  }

  let stagePath: string | undefined;
  const cleanupSync = () => {
    if (stagePath) {
      try { rmSync(stagePath, { recursive: true, force: true }); } catch {}
      stagePath = undefined;
    }
    try {
      const saved = JSON.parse(readFileSync(lockPath, "utf8")) as { token?: string };
      if (saved.token === token) rmSync(lockPath, { force: true });
    } catch {}
  };

  const onSignal = (signal: NodeJS.Signals) => {
    cleanupSync();
    process.off("SIGINT", onSignal);
    process.off("SIGTERM", onSignal);
    process.kill(process.pid, signal);
  };
  process.on("SIGINT", onSignal);
  process.on("SIGTERM", onSignal);

  return {
    token,
    setStage(next: string | undefined) {
      stagePath = next;
    },
    async release() {
      process.off("SIGINT", onSignal);
      process.off("SIGTERM", onSignal);
      if (stagePath) {
        await rm(stagePath, { recursive: true, force: true });
        stagePath = undefined;
      }
      try {
        const saved = JSON.parse(readFileSync(lockPath, "utf8")) as { token?: string };
        if (saved.token === token) await rm(lockPath, { force: true });
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
      }
    }
  };
}
