import { deviceInfo } from '@kit.BasicServicesKit';
import { http } from '@kit.NetworkKit';
import { requireValue } from '../core/Protocol';
import { PhoneResponse, WorkConfig, validateWorkConfig } from '../core/WorkProtocol';
import { NodeCredential, NodeCredentialStore } from '../security/NodeCredentialStore';

export class PhoneWorkTransport {
  private credentials: NodeCredentialStore;
  private active: Set<http.HttpRequest> = new Set();
  private stopped: boolean = false;

  constructor(credentials: NodeCredentialStore) { this.credentials = credentials; }

  stop(): void {
    this.stopped = true;
    this.active.forEach((request: http.HttpRequest): void => { request.destroy(); });
    this.active.clear();
  }

  async request(config: WorkConfig, nodeId: string, action: string, args: Object, timeout: number = 8000): Promise<PhoneResponse> {
    return JSON.parse(await this.requestText(config, nodeId, action, args, timeout)) as PhoneResponse;
  }

  async requestText(config: WorkConfig, nodeId: string, action: string, args: Object, timeout: number): Promise<string> {
    requireValue(!this.stopped && deviceInfo.sdkApiVersion >= 23, 'mesh_work_secure_transport_required');
    validateWorkConfig(config, nodeId);
    const credential: NodeCredential | null = await this.credentials.load();
    requireValue(!this.stopped && credential !== null && credential.nodeId === config.node_id &&
      credential.scope !== undefined && credential.scope.includes('phone:node'), 'mesh_work_node_credential_required');
    const request = http.createHttp();
    this.active.add(request);
    let timer = -1;
    try {
      const response = await new Promise<http.HttpResponse>((resolve, reject): void => {
        timer = setTimeout((): void => { reject(new Error('mesh_work_request_timeout')); }, timeout);
        request.request(config.resource_url, {
          method: http.RequestMethod.POST,
          header: { 'Authorization': 'Bearer ' + (credential as NodeCredential).token,
            'Accept': 'application/json', 'Content-Type': 'application/json' },
          extraData: JSON.stringify({ action: action, arguments: args }),
          expectDataType: http.HttpDataType.STRING, connectTimeout: timeout, readTimeout: timeout,
          usingCache: false, maxLimit: 1048576, maxRedirects: 0
        }).then(resolve, reject);
      });
      requireValue(!this.stopped && response.responseCode === 200 && typeof response.result === 'string' &&
        response.result.length <= 1048576, 'mesh_work_authority_unavailable');
      return response.result as string;
    } finally {
      if (timer !== -1) { clearTimeout(timer); }
      if (this.active.delete(request)) { request.destroy(); }
    }
  }
}
