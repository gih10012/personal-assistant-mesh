import { spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { closeSync, constants, fstatSync, fsyncSync, linkSync, lstatSync, openSync,
  readFileSync, readlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { need } from './codec.mjs';

const FORMAT = 'amita-raft-storage-lock/2';
const PRIVATE_FLAGS = constants.O_NOFOLLOW | constants.O_NONBLOCK;
const MACHINE_ID = /^[a-f0-9]{32}$/;
const BOOT_ID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const PID_NAMESPACE = /^pid:\[\d+\]$/;
const DECIMAL = /^\d+$/;

function fileIdentity(info) {
  need(info.isFile() && info.uid === BigInt(process.getuid()) && (info.mode & 0o077n) === 0n,
    'private_owned_storage_lock');
  return { device: String(info.dev), inode: String(info.ino) };
}

function sameIdentity(a, b) { return a.device === b.device && a.inode === b.inode; }

function matchesPath(path, identity) {
  const info = lstatSync(path, { bigint: true, throwIfNoEntry: false });
  return info !== undefined && sameIdentity(fileIdentity(info), identity);
}

function readStartTicks(path, pid) {
  const stat = readFileSync(path, 'utf8');
  // The process name can contain spaces and parentheses. Field 22 is the
  // twentieth field after the final closing parenthesis.
  const end = stat.lastIndexOf(')');
  const ticks = stat.slice(end + 2).trim().split(/\s+/)[19];
  need(stat.startsWith(`${pid} (`) && end > 0 && DECIMAL.test(ticks ?? ''), 'storage_lock_process_identity');
  return ticks;
}

function processIdentity() {
  const machine = readFileSync('/etc/machine-id', 'utf8').trim();
  const boot = readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim();
  const pid_namespace = readlinkSync('/proc/self/ns/pid');
  need(MACHINE_ID.test(machine) && BOOT_ID.test(boot) && PID_NAMESPACE.test(pid_namespace),
    'storage_lock_local_identity');
  return { machine, boot, pid_namespace, pid: process.pid, start_ticks: readStartTicks('/proc/self/stat', process.pid) };
}

function originalProcessExited(owner, current) {
  if (owner.boot !== current.boot) return true;
  if (owner.pid_namespace !== current.pid_namespace) return false;
  try {
    return readStartTicks(`/proc/${owner.pid}/stat`, owner.pid) !== owner.start_ticks;
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    // A hidden procfs entry does not establish that the process has exited.
    try { process.kill(owner.pid, 0); }
    catch (probe) { if (probe.code === 'ESRCH') return true; throw probe; }
    return false;
  }
}

function orphanMarker(path, current) {
  let fd;
  try { fd = openSync(path, constants.O_RDONLY | PRIVATE_FLAGS); }
  catch (error) { if (error.code === 'ENOENT') return null; throw error; }
  try {
    const stat = fstatSync(fd, { bigint: true });
    const identity = fileIdentity(stat);
    need(stat.size > 0n && stat.size <= 1024n, 'storage_lock_owner_unconfirmed');
    let owner;
    try { owner = JSON.parse(readFileSync(fd, 'utf8')); }
    catch { throw new Error('raft_voter_storage_lock_owner_unconfirmed'); }
    need(owner?.format === FORMAT && Object.keys(owner).length === 7 &&
      owner.machine === current.machine && typeof owner.boot === 'string' && BOOT_ID.test(owner.boot) &&
      typeof owner.pid_namespace === 'string' && PID_NAMESPACE.test(owner.pid_namespace) &&
      Number.isInteger(owner.pid) && owner.pid > 0 && owner.pid <= 0x7fffffff &&
      typeof owner.start_ticks === 'string' && DECIMAL.test(owner.start_ticks) &&
      owner.guard && Object.keys(owner.guard).length === 2 && sameIdentity(owner.guard, current.guard) &&
      originalProcessExited(owner, current),
    'storage_lock_owner_unconfirmed');
    return identity;
  } finally { closeSync(fd); }
}

function syncDirectory(directory) {
  const fd = openSync(directory, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
  try { fsyncSync(fd); } finally { closeSync(fd); }
}

export class StorageLock {
  constructor(directory) {
    this.directory = directory;
    this.markerPath = join(directory, 'voter.lock');
    this.guardPath = join(directory, 'voter.lock.guard');
    this.marker = null;
    this.fd = openSync(this.guardPath, constants.O_RDWR | constants.O_CREAT | PRIVATE_FLAGS, 0o600);
    try {
      const guard = fstatSync(this.fd, { bigint: true });
      need(guard.nlink === 1n, 'private_owned_storage_lock');
      this.guard = fileIdentity(guard);
      // The child inherits descriptor 3 for the same open file description.
      // Its lock survives helper exit and is released when the parent closes.
      const result = spawnSync('flock', ['--exclusive', '--nonblock', '--conflict-exit-code', '75', '3'],
        { stdio: ['ignore', 'ignore', 'ignore', this.fd] });
      need(result.status !== 75, 'storage_lock_busy');
      need(result.status === 0 && matchesPath(this.guardPath, this.guard), 'storage_lock_flock_required');
      const current = { format: FORMAT, ...processIdentity(), guard: this.guard };
      const stale = orphanMarker(this.markerPath, current);
      this.publish(current, stale);
      syncDirectory(directory);
    } catch (error) {
      this.close();
      throw error;
    }
  }

  publish(current, stale) {
    const path = join(this.directory, `voter-lock.${randomUUID()}.tmp`);
    const fd = openSync(path, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | PRIVATE_FLAGS, 0o600);
    try {
      writeFileSync(fd, JSON.stringify(current));
      fsyncSync(fd);
      this.marker = fileIdentity(fstatSync(fd, { bigint: true }));
      if (stale !== null) {
        need(matchesPath(this.markerPath, stale), 'storage_lock_owner_changed');
        unlinkSync(this.markerPath);
      }
      // Link without replacing the original path. A v1 executable racing
      // to create voter.lock wins or loses atomically by the same O_EXCL rule.
      linkSync(path, this.markerPath);
    } finally {
      closeSync(fd);
      unlinkSync(path);
    }
  }

  requireHeld() {
    need(this.fd !== null && matchesPath(this.guardPath, this.guard) && matchesPath(this.markerPath, this.marker),
      'storage_lock_lost');
  }

  close() {
    if (this.fd === null) return;
    try {
      if (this.marker !== null && matchesPath(this.markerPath, this.marker)) {
        unlinkSync(this.markerPath);
        syncDirectory(this.directory);
      }
    } finally {
      closeSync(this.fd);
      this.fd = null;
    }
  }
}
