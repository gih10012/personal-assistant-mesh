interface DiagnosticResult {
  ok: boolean;
  reason: string;
  elapsedMs: number;
  processPeakRssKiB: number;
}

/** Only after the diagnostic app has verified and staged the fixed five-file fixture. */
export function runVerifiedFixture(appPrivateFilesDir: string): Promise<DiagnosticResult>;
