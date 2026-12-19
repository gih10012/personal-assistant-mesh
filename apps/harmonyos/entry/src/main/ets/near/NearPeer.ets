import { util } from '@kit.ArkTS';
import { socket } from '@kit.NetworkKit';
import { decode64, digest } from '../update/UpdateCrypto';
import { NearbyAddress } from './NearOffer';

const PROTOCOL = 'amita-near/1';
const TIMEOUT_MS = 5000;
const MAX_REPLY = 1024;

export interface NearPeerIdentity {
  mesh_id: string;
  node_id: string;
  peer_id: string;
  peer_pin: string;
  ca_certificate: string;
  certificate: string;
  private_key: string;
}

interface NearPing {
  protocol: string;
  mesh_id: string;
  source_node_id: string;
  target_node_id: string;
  request_id: string;
  kind: string;
}

interface NearReply {
  protocol: string;
  mesh_id: string;
  source_node_id: string;
  target_node_id: string;
  request_id: string;
  status: string;
}

export function validateNearIdentity(value: NearPeerIdentity, node: string, mesh: string): void {
  const id = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
  if (Object.keys(value).length !== 7 || !id.test(mesh) || !id.test(node) ||
      value.node_id !== node || value.mesh_id !== mesh || typeof value.peer_id !== 'string' ||
      !id.test(value.peer_id) || value.peer_id === node || typeof value.peer_pin !== 'string' ||
      !/^[0-9a-f]{64}$/.test(value.peer_pin) ||
      !isPem(value.ca_certificate, 'CERTIFICATE') || !isPem(value.certificate, 'CERTIFICATE') ||
      !isPem(value.private_key, 'PRIVATE KEY')) { throw new Error('near_original_identity_required'); }
}

function isPem(value: string, type: string): boolean {
  return typeof value === 'string' && value.length <= 4096 &&
    value.startsWith('-----BEGIN ' + type + '-----') && value.trimEnd().endsWith('-----END ' + type + '-----');
}

export function parseNearEndpoint(label: string): NearbyAddress | null {
  const parts = label.trim().split(':');
  if (parts.length !== 2 || !/^[1-9][0-9]{0,4}$/.test(parts[1])) { return null; }
  const octets = parts[0].split('.');
  if (octets.length !== 4 || !octets.every((part: string): boolean => /^(0|[1-9][0-9]{0,2})$/.test(part) && Number(part) <= 255)) {
    return null;
  }
  const first = Number(octets[0]);
  const second = Number(octets[1]);
  const port = Number(parts[1]);
  if (port > 65535 || !(first === 10 || (first === 172 && second >= 16 && second <= 31) ||
      (first === 192 && second === 168))) { return null; }
  return { host: parts[0], port: port };
}

async function certificatePin(tls: socket.TLSSocket): Promise<string> {
  const certificate = await tls.getRemoteCertificate();
  if (certificate.data.length === 0 || certificate.data.length > 8192) { throw new Error('near_peer_certificate_required'); }
  if (certificate.encodingFormat === 0) { return digest(certificate.data); }
  if (certificate.encodingFormat !== 1) { throw new Error('near_certificate_encoding'); }
  const pem = new util.TextDecoder('utf-8', { fatal: true }).decodeToString(certificate.data);
  const match = /-----BEGIN CERTIFICATE-----\s+([A-Za-z0-9+/=\r\n]+)\s+-----END CERTIFICATE-----/.exec(pem);
  if (match === null) { throw new Error('near_certificate_encoding'); }
  return digest(decode64(match[1].replace(/\s/g, '')));
}

export class NearPeerProbe {
  private tls: socket.TLSSocket | null = null;
  private fail: (() => void) | null = null;

  stop(): void { this.fail?.(); }

  async ping(identity: NearPeerIdentity, address: NearbyAddress): Promise<void> {
    if (this.tls !== null || parseNearEndpoint(address.host + ':' + address.port) === null) {
      throw new Error('near_private_endpoint_required');
    }
    const tls = socket.constructTLSSocketInstance();
    this.tls = tls;
    const requestId = util.generateRandomUUID().replace(/-/g, '');
    const payload: NearPing = { protocol: PROTOCOL, mesh_id: identity.mesh_id, source_node_id: identity.node_id,
      target_node_id: identity.peer_id, request_id: requestId, kind: 'ping' };
    const body = new util.TextEncoder().encodeInto(JSON.stringify(payload));
    const framed = new Uint8Array(body.length + 4);
    new DataView(framed.buffer).setUint32(0, body.length);
    framed.set(body, 4);
    let timer = -1;
    let open = true;
    try {
      await new Promise<void>((resolve, reject): void => {
        let sent = false;
        const buffer = new Uint8Array(MAX_REPLY + 4);
        let received = 0;
        const fail = (): void => {
          if (open) { open = false; reject(new Error('near_connection_unconfirmed')); }
        };
        this.fail = fail;
        timer = setTimeout(fail, TIMEOUT_MS);
        tls.on('error', fail);
        tls.on('close', fail);
        tls.on('message', (message: socket.SocketMessageInfo): void => {
          if (!open) { return; }
          try {
            const bytes = new Uint8Array(message.message);
            if (!sent || received + bytes.length > buffer.length) { throw new Error('near_reply_bounds'); }
            buffer.set(bytes, received);
            received += bytes.length;
            if (received < 4) { return; }
            const length = new DataView(buffer.buffer).getUint32(0);
            if (length <= 0 || length > MAX_REPLY || received > length + 4) { throw new Error('near_reply_bounds'); }
            if (received !== length + 4) { return; }
            const json = new util.TextDecoder('utf-8', { fatal: true }).decodeToString(buffer.subarray(4, received));
            const reply = JSON.parse(json) as NearReply;
            if (Object.keys(reply).length !== 6 || reply.protocol !== PROTOCOL || reply.mesh_id !== identity.mesh_id ||
                reply.source_node_id !== identity.peer_id || reply.target_node_id !== identity.node_id ||
                reply.request_id !== requestId || reply.status !== 'pong') { throw new Error('near_reply_binding'); }
            open = false;
            resolve();
          } catch (_) { fail(); }
        });
        const connect = async (): Promise<void> => {
          await tls.bind({ address: '0.0.0.0', family: 1 });
          if (!open) { return; }
          await tls.connect({ address: { address: address.host, family: 1, port: address.port }, timeout: TIMEOUT_MS,
            skipRemoteValidation: false, secureOptions: { ca: [identity.ca_certificate], cert: identity.certificate,
              key: identity.private_key, protocols: [socket.Protocol.TLSv13], isBidirectionalAuthentication: true } });
          if (!open) { return; }
          if (await tls.getProtocol() !== socket.Protocol.TLSv13 || await certificatePin(tls) !== identity.peer_pin) {
            throw new Error('near_peer_identity_required');
          }
          if (!open) { return; }
          sent = true;
          await tls.send(framed.buffer);
        };
        connect().catch(fail);
      });
    } finally {
      open = false;
      this.fail = null;
      if (timer !== -1) { clearTimeout(timer); }
      tls.close().catch((): void => {});
      this.tls = null;
    }
  }
}
