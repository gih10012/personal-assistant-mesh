import { AbilityConstant, common, Want, wantConstant } from '@kit.AbilityKit';
import { ContinuationPosition, decodePosition, encodePosition, positionFor } from './ContinuationPosition';

const POSITION_KEY: string = 'org.personalassistant.mesh.position';
const FIRST_COMPATIBLE_VERSION: number = 1000022;

// EntryAbility is a singleton. Only its OS continuation callbacks import a
// position. An ordinary exported Want cannot trigger navigation via this key.
export class MeshContinuation {
  private static context: common.UIAbilityContext | null = null;
  private static outgoing: ContinuationPosition | null = null;
  private static incoming: string = '';
  private static requested: boolean | null = null;
  private static changing: boolean = false;
  private static sequence: number = 0;

  static attach(context: common.UIAbilityContext | null): void {
    MeshContinuation.context = context;
    MeshContinuation.outgoing = null;
    MeshContinuation.incoming = '';
    MeshContinuation.requested = null;
    MeshContinuation.changing = false;
    if (context !== null) {
      AppStorage.setOrCreate<number>('meshContinuationReceived', MeshContinuation.sequence);
      MeshContinuation.updateState();
    }
  }

  static publish(meshId: string, panel: string, eventId: string = '', taskId: string = ''): void {
    MeshContinuation.outgoing = positionFor(meshId, panel, eventId, taskId);
    MeshContinuation.updateState();
  }

  private static async updateState(): Promise<void> {
    const context = MeshContinuation.context;
    const desired = MeshContinuation.outgoing !== null;
    if (context === null || MeshContinuation.changing || MeshContinuation.requested === desired) { return; }
    MeshContinuation.changing = true;
    try {
      if (!canIUse('SystemCapability.Ability.AbilityRuntime.Mission')) {
        AppStorage.setOrCreate<string>('meshContinuationStatus', '本机不支持系统接续');
        return;
      }
      await context.setMissionContinueState(desired ? AbilityConstant.ContinueState.ACTIVE :
        AbilityConstant.ContinueState.INACTIVE);
      if (context !== MeshContinuation.context) { return; }
      AppStorage.setOrCreate<string>('meshContinuationStatus', desired ?
        '本机已开启当前页面接续' : '系统接续适用于对话和任务页');
    } catch (_) {
      if (context === MeshContinuation.context) {
        AppStorage.setOrCreate<string>('meshContinuationStatus', '系统未确认本机接续状态');
      }
    } finally {
      if (context === MeshContinuation.context) {
        MeshContinuation.requested = desired;
        MeshContinuation.changing = false;
        if (desired !== (MeshContinuation.outgoing !== null)) { MeshContinuation.updateState(); }
      }
    }
  }

  static send(params: Record<string, Object>): AbilityConstant.OnContinueResult {
    const position = MeshContinuation.outgoing;
    if (position === null) { return AbilityConstant.OnContinueResult.REJECT; }
    const version = params['version'];
    if (typeof version === 'number' && version > 0 && version < FIRST_COMPATIBLE_VERSION) {
      return AbilityConstant.OnContinueResult.MISMATCH;
    }
    params[wantConstant.Params.SUPPORT_CONTINUE_PAGE_STACK_KEY] = false;
    params[wantConstant.Params.SUPPORT_CONTINUE_SOURCE_EXIT_KEY] = false;
    params[POSITION_KEY] = encodePosition(position, Date.now());
    return AbilityConstant.OnContinueResult.AGREE;
  }

  static receive(want: Want, launch: AbilityConstant.LaunchParam): boolean {
    if (launch.launchReason === AbilityConstant.LaunchReason.PREPARE_CONTINUATION) { return true; }
    if (launch.launchReason !== AbilityConstant.LaunchReason.CONTINUATION) { return false; }
    MeshContinuation.incoming = '';
    const raw = want.parameters?.[POSITION_KEY];
    if (typeof raw === 'string' && decodePosition(raw, Date.now()) !== null) {
      MeshContinuation.incoming = raw;
      AppStorage.setOrCreate<number>('meshContinuationReceived', ++MeshContinuation.sequence);
    }
    // Never interpret a cross-device Want as a local approval or control action.
    return true;
  }

  static cancelPending(): void { MeshContinuation.incoming = ''; }

  static take(meshId: string, visible?: (position: ContinuationPosition) => boolean): ContinuationPosition | null {
    if (!meshId || !MeshContinuation.incoming) { return null; }
    const position = decodePosition(MeshContinuation.incoming, Date.now());
    // Let the receiving device catch up through its own authorized feed.
    // Keep the original expiry while waiting, without fetching any remote ID.
    if (position !== null && position.meshId === meshId && visible !== undefined && !visible(position)) {
      return null;
    }
    MeshContinuation.incoming = '';
    return position !== null && position.meshId === meshId ? position : null;
  }
}
