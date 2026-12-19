import { common } from '@kit.AbilityKit';
import { screenLock } from '@kit.BasicServicesKit';
import nativeScreenShare, { NativeScreenStartProbeOptions, NativeScreenStartProbeResult }
  from 'libamita_screenshare.so';

export { NativeScreenStartProbeResult } from 'libamita_screenshare.so';

function validCode(code: number | null): boolean {
  return code === null || Number.isInteger(code) && code >= -2147483648 && code <= 2147483647;
}

function validateResult(value: NativeScreenStartProbeResult): NativeScreenStartProbeResult {
  if (value === null || Object.keys(value).length !== 6 || value.format !== 'amita-phone-screen-start-probe/1' ||
    !['started', 'canceled', 'error', 'timeout', 'stopped_before_start'].includes(value.state) ||
    !validCode(value.start_code) || !validCode(value.state_code) ||
    !validCode(value.stop_code) || !validCode(value.release_code) ||
    value.state === 'started' && value.state_code !== 0) {
    throw new Error('screen_probe_original_result_invalid');
  }
  return value;
}

// Instantiated only by the authorized original WorkScheduler host. This class
// neither advertises GUI presence nor supplies an approval or execution permit.
// The host must save its attempted WorkRecord after execute_once, then call here.
export class NativeScreenStartProbe {
  private context: common.Context;
  private sessionId: string = '';
  private operationId: string = '';
  private running: boolean = false;
  private stopped: boolean = false;
  private checkingLock: boolean = false;
  private monitor: number = -1;
  constructor(context: common.Context) { this.context = context; }

  stop(): void {
    this.stopped = true;
    if (this.sessionId.length > 0 && this.operationId.length > 0) {
      nativeScreenShare.stopProbe({ sessionId: this.sessionId, operationId: this.operationId });
    }
  }

  read(sessionId: string, operationId: string): NativeScreenStartProbeResult {
    return validateResult(JSON.parse(nativeScreenShare.readProbe({ filesDir: this.context.filesDir,
      sessionId: sessionId, operationId: operationId })) as NativeScreenStartProbeResult);
  }

  async start(sessionId: string, operationId: string, expiresAtMs: number,
    authorized: () => boolean): Promise<NativeScreenStartProbeResult> {
    if (this.running || this.stopped || !Number.isSafeInteger(expiresAtMs) || expiresAtMs <= Date.now() ||
      !authorized()) { throw new Error('screen_probe_live_original_authorization_required'); }
    this.running = true; this.sessionId = sessionId; this.operationId = operationId;
    try {
      if (await screenLock.isScreenLocked() || this.stopped || !authorized() || Date.now() >= expiresAtMs) {
        throw new Error('screen_probe_stopped_or_screen_lock_unconfirmed');
      }
      this.monitor = setInterval((): void => {
        try {
          if (this.stopped || !authorized() || Date.now() >= expiresAtMs) { this.stop(); return; }
        } catch (_) { this.stop(); return; }
        if (this.checkingLock) { return; }
        this.checkingLock = true;
        screenLock.isScreenLocked().then((locked: boolean): void => {
          if (locked) { this.stop(); }
        }).catch((): void => { this.stop(); }).finally((): void => { this.checkingLock = false; });
      }, 250);
      const options: NativeScreenStartProbeOptions = { filesDir: this.context.filesDir,
        sessionId: sessionId, operationId: operationId, timeoutMs: 10000, expiresAtMs: expiresAtMs };
      return validateResult(await nativeScreenShare.startProbe(options));
    } finally {
      if (this.monitor !== -1) { clearInterval(this.monitor); this.monitor = -1; }
      // This only cancels the original probe, including on native rejection.
      this.stop(); this.running = false;
    }
  }
}
