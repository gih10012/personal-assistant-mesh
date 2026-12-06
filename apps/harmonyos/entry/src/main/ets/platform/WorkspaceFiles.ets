import { common } from '@kit.AbilityKit';
import { util } from '@kit.ArkTS';
import { fileIo } from '@kit.CoreFileKit';
import { cryptoFramework } from '@kit.CryptoArchitectureKit';
import workspace from 'libharmony_agent_workspace.so';
import { Blob, requireValue } from '../core/Protocol';
import { ProviderDispatch, Workload, validateWorkDispatch, workspaceAction } from '../core/WorkProtocol';

export const WORKSPACE_PERMISSION = 'owner-workspace-v1';

export async function digestBytes(bytes: Uint8Array): Promise<string> {
  const md: cryptoFramework.Md = cryptoFramework.createMd('SHA256');
  await md.update({ data: bytes });
  const result: cryptoFramework.DataBlob = await md.digest();
  let hex = '';
  for (let i = 0; i < result.data.length; i++) { hex += result.data[i].toString(16).padStart(2, '0'); }
  return hex;
}

// The caller owns the workspace execution lock and supplies its current
// window/permission check. Native code resolves the exact path below filesDir.
export async function executeWorkspaceFiles(context: common.Context, nodeId: string,
  dispatch: ProviderDispatch, allowed: () => boolean): Promise<Blob> {
  validateWorkDispatch(dispatch, nodeId);
  requireValue(workspaceAction(dispatch.selection?.action ?? '') && allowed(), 'mesh_work_workspace_binding_revoked');
  const recipe = dispatch.selection?.workload as Workload;
  const path = recipe.path as string;
  const root = context.filesDir + '/agent-workspace';
  if (!fileIo.accessSync(root)) { fileIo.mkdirSync(root); }
  const codec = new util.Base64Helper();
  let output: Uint8Array;
  if (dispatch.selection?.action === 'file.read.workspace') {
    output = new Uint8Array(workspace.readFile(root, path, recipe.max_bytes as number));
  } else {
    const blob = recipe.input as Blob;
    const input = codec.decodeSync(blob.base64);
    requireValue(input.length === blob.bytes && codec.encodeToStringSync(input) === blob.base64 &&
      await digestBytes(input) === blob.sha256, 'mesh_work_workspace_input_changed');
    requireValue(allowed(), 'mesh_work_workspace_binding_revoked');
    workspace.writeFile(root, path, input.slice().buffer);
    output = new util.TextEncoder().encodeInto(JSON.stringify({ path: path, bytes: blob.bytes, sha256: blob.sha256 }));
  }
  return { bytes: output.length, sha256: await digestBytes(output), base64: codec.encodeToStringSync(output) };
}
