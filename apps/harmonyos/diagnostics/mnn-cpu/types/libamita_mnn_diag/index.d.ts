import { resourceManager } from '@kit.LocalizationKit';

interface DiagnosticResult {
  ok: boolean;
  reason: string;
  elapsedMs: number;
  processPeakRssKiB: number;
}

/** Internal: load the pinned files packaged as immutable signed raw resources. */
export function runBundledFixture(appPrivateFilesDir: string,
  appResources: resourceManager.ResourceManager): Promise<DiagnosticResult>;
