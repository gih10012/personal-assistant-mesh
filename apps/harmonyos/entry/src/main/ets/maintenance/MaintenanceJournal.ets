import { common } from '@kit.AbilityKit';
import { relationalStore } from '@kit.ArkData';
import { WorkSnapshot } from '../core/WorkProtocol';

export interface ResultCheck { attempted: number; confirmed: boolean; }
export interface ScreenProbeReceipt {
  operation_id: string; window_id: string; task_id: string; task_epoch: number;
  capability_id: string; snapshot: WorkSnapshot;
}
export interface PendingScreenProbe {
  receipt: ScreenProbeReceipt; close_pending: boolean;
}

export class MaintenanceRun {
  id: string = '';
  trigger: string = '';
  started: number = 0;
  ended: number = 0;
  outcome: string = '';
  stopRequested: boolean = false;
  activeVersion: number = 0;
  pending: boolean = false;
  errorCode: number = 0;
}

// Separate maintenance observation, never the business/operation journal.
// An unfinished row survives process death as running/unknown, never success.
export class MaintenanceJournal {
  private db: relationalStore.RdbStore;
  private constructor(db: relationalStore.RdbStore) { this.db = db; }
  static async open(context: common.Context): Promise<MaintenanceJournal> {
    const db: relationalStore.RdbStore = await relationalStore.getRdbStore(context, {
      name: 'amita_maintenance_v1.db', securityLevel: relationalStore.SecurityLevel.S2
    });
    await db.executeSql('CREATE TABLE IF NOT EXISTS maintenance_runs (id TEXT PRIMARY KEY, trigger TEXT NOT NULL, started INTEGER NOT NULL, ended INTEGER NOT NULL DEFAULT 0, outcome TEXT NOT NULL, stop_requested INTEGER NOT NULL DEFAULT 0, active_version INTEGER NOT NULL DEFAULT 0, pending INTEGER NOT NULL DEFAULT 0, error_code INTEGER NOT NULL DEFAULT 0)');
    await db.executeSql('CREATE TABLE IF NOT EXISTS maintenance_result_checks (receipt TEXT PRIMARY KEY, attempted INTEGER NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0)');
    await db.executeSql('CREATE TABLE IF NOT EXISTS maintenance_screen_probes (operation_id TEXT PRIMARY KEY, binding TEXT NOT NULL, receipt TEXT NOT NULL, pending INTEGER NOT NULL DEFAULT 0, close_pending INTEGER NOT NULL DEFAULT 0, checked INTEGER NOT NULL)');
    await db.executeSql('CREATE TABLE IF NOT EXISTS maintenance_reports (binding TEXT NOT NULL, payload TEXT PRIMARY KEY, created INTEGER NOT NULL)');
    // A separate cursor keeps earlier versions' pending payloads and retention order intact.
    await db.executeSql('CREATE TABLE IF NOT EXISTS maintenance_report_cursor (binding TEXT PRIMARY KEY, last_row INTEGER NOT NULL)');
    return new MaintenanceJournal(db);
  }
  async begin(id: string, trigger: string): Promise<void> {
    await this.db.executeSql('INSERT INTO maintenance_runs(id,trigger,started,outcome) VALUES(?,?,?,?)',
      [id, trigger, Date.now(), 'running_or_interrupted_unknown']);
  }
  async finish(id: string, outcome: string, stopped: boolean, version: number, pending: boolean, errorCode: number): Promise<void> {
    await this.db.executeSql('UPDATE maintenance_runs SET ended=?,outcome=?,stop_requested=?,active_version=?,pending=?,error_code=? WHERE id=? AND ended=0',
      [Date.now(), outcome, stopped ? 1 : 0, version, pending ? 1 : 0, errorCode, id]);
    // Only completed observation rows are bounded; unfinished/unknown survives.
    await this.db.executeSql('DELETE FROM maintenance_runs WHERE ended>0 AND id NOT IN (SELECT id FROM maintenance_runs WHERE ended>0 ORDER BY started DESC LIMIT 128)');
  }
  async recent(): Promise<MaintenanceRun[]> {
    const result: relationalStore.ResultSet = await this.db.querySql('SELECT * FROM maintenance_runs ORDER BY started DESC LIMIT 16');
    const runs: MaintenanceRun[] = [];
    try {
      while (result.goToNextRow()) {
        const run: MaintenanceRun = new MaintenanceRun();
        run.id = result.getString(result.getColumnIndex('id'));
        run.trigger = result.getString(result.getColumnIndex('trigger'));
        run.started = result.getLong(result.getColumnIndex('started'));
        run.ended = result.getLong(result.getColumnIndex('ended'));
        run.outcome = result.getString(result.getColumnIndex('outcome'));
        run.stopRequested = result.getLong(result.getColumnIndex('stop_requested')) === 1;
        run.activeVersion = result.getLong(result.getColumnIndex('active_version'));
        run.pending = result.getLong(result.getColumnIndex('pending')) === 1;
        run.errorCode = result.getLong(result.getColumnIndex('error_code'));
        runs.push(run);
      }
      return runs;
    } finally { result.close(); }
  }
  // Only device diagnostics use this bounded outbox. Never enqueue a business
  // action or the credential, and acknowledge only an exact persisted payload.
  async queueReport(binding: string, payload: string): Promise<void> {
    const now = Date.now();
    await this.db.executeSql('INSERT OR IGNORE INTO maintenance_reports(binding,payload,created) VALUES(?,?,?)',
      [binding, payload, now]);
    await this.db.executeSql('DELETE FROM maintenance_reports WHERE created<? OR rowid NOT IN (SELECT rowid FROM maintenance_reports ORDER BY rowid DESC LIMIT 128)',
      [now - 7 * 86400000]);
  }
  async pendingReports(binding: string, current: string): Promise<string[]> {
    const rows = await this.db.querySql('SELECT payload FROM maintenance_reports WHERE binding=? AND payload<>? ' +
      'ORDER BY rowid <= COALESCE((SELECT last_row FROM maintenance_report_cursor WHERE binding=?),0), rowid LIMIT 2',
      [binding, current, binding]);
    const reports: string[] = [];
    try {
      while (rows.goToNextRow()) { reports.push(rows.getString(0)); }
      return reports;
    } finally { rows.close(); }
  }
  async advanceReport(binding: string, payload: string): Promise<void> {
    await this.db.executeSql('INSERT OR REPLACE INTO maintenance_report_cursor(binding,last_row) ' +
      'SELECT binding,rowid FROM maintenance_reports WHERE binding=? AND payload=?', [binding, payload]);
  }
  async confirmReport(binding: string, payload: string): Promise<void> {
    await this.db.executeSql('DELETE FROM maintenance_reports WHERE binding=? AND payload=?', [binding, payload]);
  }
  async resultCheck(receipt: string): Promise<ResultCheck> {
    const row = await this.db.querySql('SELECT attempted,confirmed FROM maintenance_result_checks WHERE receipt=?', [receipt]);
    try {
      return row.goToFirstRow() ? { attempted: row.getLong(0), confirmed: row.getLong(1) === 1 } :
        { attempted: 0, confirmed: false };
    } finally { row.close(); }
  }
  async attemptResult(receipt: string): Promise<void> {
    await this.db.executeSql('INSERT OR IGNORE INTO maintenance_result_checks(receipt,attempted) VALUES(?,0)', [receipt]);
    await this.db.executeSql('UPDATE maintenance_result_checks SET attempted=? WHERE receipt=? AND confirmed=0',
      [Date.now(), receipt]);
  }
  async confirmResult(receipt: string): Promise<void> {
    await this.db.executeSql('UPDATE maintenance_result_checks SET confirmed=1 WHERE receipt=?', [receipt]);
  }
  async beginScreenProbe(binding: string, receipt: ScreenProbeReceipt): Promise<void> {
    // A conflict retains the original window, even if its start reply was lost.
    await this.db.executeSql('INSERT INTO maintenance_screen_probes(operation_id,binding,receipt,checked) VALUES(?,?,?,?)',
      [receipt.operation_id, binding, JSON.stringify(receipt), Date.now()]);
  }
  async saveScreenProbe(receipt: ScreenProbeReceipt): Promise<void> {
    const pending = receipt.snapshot.records.some(row => row.state !== 'settled');
    await this.db.executeSql('UPDATE maintenance_screen_probes SET receipt=?,pending=? WHERE operation_id=?',
      [JSON.stringify(receipt), pending ? 1 : 0, receipt.operation_id]);
  }
  async pendingScreenProbe(binding: string, exclude: string): Promise<PendingScreenProbe | null> {
    const row = await this.db.querySql('SELECT receipt,close_pending FROM maintenance_screen_probes WHERE binding=? AND operation_id<>? AND (pending=1 OR close_pending=1) ORDER BY checked LIMIT 1',
      [binding, exclude]);
    try {
      if (!row.goToFirstRow()) { return null; }
      return { receipt: JSON.parse(row.getString(0)) as ScreenProbeReceipt, close_pending: row.getLong(1) === 1 };
    } finally { row.close(); }
  }
  async checkScreenProbe(operationId: string): Promise<void> {
    await this.db.executeSql('UPDATE maintenance_screen_probes SET checked=? WHERE operation_id=?',
      [Date.now(), operationId]);
  }
  async closeScreenProbe(operationId: string, pending: boolean): Promise<void> {
    await this.db.executeSql('UPDATE maintenance_screen_probes SET close_pending=? WHERE operation_id=?',
      [pending ? 1 : 0, operationId]);
  }
  async close(): Promise<void> { await this.db.close(); }
}
