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
  private static attachment: number = 0;
  private static confirmed: boolean | null = null;
  private static pending: boolean = false;
  private static changing: boolean = false;
  private static sequence: number = 0;

  static attach(context: common.UIAbilityContext | null): void {
    MeshContinuation.attachment++;
    MeshContinuation.context = context;
    MeshContinuation.outgoing = null;
    MeshContinuation.incoming = '';
    MeshContinuation.confirmed = null;
    MeshContinuation.pending = false;
    MeshContinuation.changing = false;
    if (context !== null) {
      AppStorage.setOrCreate<number>('meshContinuationReceived', MeshContinuation.sequence);
      AppStorage.setOrCreate<string>('meshContinuationStatus', '系统未确认本机接续状态');
      MeshContinuation.updateState();
    }
  }

  static foreground(context: common.UIAbilityContext): void {
    if (context === MeshContinuation.context) { MeshContinuation.updateState(); }
  }

  static detach(context: common.UIAbilityContext): void {
    if (context === MeshContinuation.context) { MeshContinuation.attach(null); }
  }

  static publish(meshId: string, panel: string, eventId: string = '', taskId: string = ''): void {
    // Polling may republish the same visible row. Only a real change or
    // foreground transition should retry a failed system request.
    const previous = MeshContinuation.outgoing;
    const next = positionFor(meshId, panel, eventId, taskId);
    if (previous?.meshId === next?.meshId && previous?.panel === next?.panel &&
      previous?.eventId === next?.eventId && previous?.taskId === next?.taskId) { return; }
    MeshContinuation.outgoing = next;
    MeshContinuation.updateState();
  }

  private static async updateState(): Promise<void> {
    const context = MeshContinuation.context;
    const desired = MeshContinuation.outgoing !== null;
    if (context === null) { return; }
    if (MeshContinuation.changing) { MeshContinuation.pending = true; return; }
    if (MeshContinuation.confirmed === desired) { return; }
    const attachment = MeshContinuation.attachment;
    MeshContinuation.changing = true;
    try {
      if (!canIUse('SystemCapability.Ability.AbilityRuntime.Mission')) {
        AppStorage.setOrCreate<string>('meshContinuationStatus', '本机不支持系统接续');
        return;
      }
      await context.setMissionContinueState(desired ? AbilityConstant.ContinueState.ACTIVE :
        AbilityConstant.ContinueState.INACTIVE);
      if (attachment !== MeshContinuation.attachment) { return; }
      MeshContinuation.confirmed = desired;
      AppStorage.setOrCreate<string>('meshContinuationStatus', desired ?
        '本机已开启当前页面接续' : '系统接续适用于对话和任务页');
    } catch (_) {
      if (attachment === MeshContinuation.attachment) {
        MeshContinuation.confirmed = null;
        AppStorage.setOrCreate<string>('meshContinuationStatus', '系统未确认本机接续状态');
      }
    } finally {
      if (attachment === MeshContinuation.attachment) {
        MeshContinuation.changing = false;
        if (MeshContinuation.pending) {
          MeshContinuation.pending = false;
          MeshContinuation.updateState();
        }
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
    // Keep the original expiry while the receiver resolves the hint.
    if (position !== null && position.meshId === meshId && visible !== undefined && !visible(position)) {
      return null;
    }
    MeshContinuation.incoming = '';
    return position !== null && position.meshId === meshId ? position : null;
  }
}
