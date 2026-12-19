export interface NativeScreenShareOptions {
  maxWidth: number;
  maxHeight: number;
  maxBytes: number;
}

export interface NativeScreenShareState {
  state: string;
  errorCode: number;
}

export interface NativeScreenShareFrame {
  bytes: Uint8Array;
  /** Actual capture timestamp, monotonic milliseconds, not wall-clock Date.now(). */
  timestamp: number;
  width: number;
  height: number;
  revision: number;
}

export interface NativeScreenStartProbeIdentity { sessionId: string; operationId: string; }
export interface NativeScreenStartProbeStored extends NativeScreenStartProbeIdentity { filesDir: string; }
export interface NativeScreenStartProbeOptions extends NativeScreenStartProbeStored {
  timeoutMs: number;
  expiresAtMs: number;
}
export interface NativeScreenStartProbeResult {
  format: string;
  state: string;
  start_code: number | null;
  state_code: number | null;
  stop_code: number | null;
  release_code: number | null;
}

declare const nativeScreenShare: {
  start(options: NativeScreenShareOptions, onState: (state: NativeScreenShareState) => void,
    onFrame: (frame: NativeScreenShareFrame) => void, filesDir: string): void;
  stop(): void;
  startProbe(options: NativeScreenStartProbeOptions): Promise<NativeScreenStartProbeResult>;
  stopProbe(original: NativeScreenStartProbeIdentity): void;
  readProbe(original: NativeScreenStartProbeStored): string;
};
export default nativeScreenShare;
