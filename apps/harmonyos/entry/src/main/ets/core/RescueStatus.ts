// Decode into presentation-only data. Never cache responses in the work or chat journal.
import type { PhoneResponse, WorkConfig } from './WorkProtocol';
import { requireValue } from './Protocol';

interface Capability { capability: string; total: number; verified: number; granted: number; usable: number; }
interface Link {
  kind: string; last_used: boolean; latency_ms: number | null; throughput_bps: number | null;
  stability: number;
}
interface FileProgress {
  operation_id: string; size: number; offset: number; state: string; selection_reason: string;
}
interface Receipt { operation_id: string; state: string; capability: string; handoff: string; }
interface Device {
  label: string; kind: string; state: string; generation: number; connection: string; capabilities: Capability[];
  links: Link[]; file: FileProgress | null; receipt: Receipt | null; pending: number; previous_pending: number;
}
interface RescueResponse {
  format: string; node_id: string; session_id: string; authority_id: string; ttl_ms: number; devices: Device[];
}
interface RescueReply extends PhoneResponse { rescue: RescueResponse; }
export interface RescueCard { label: string; status: string; online: boolean; details: string; }
export interface RescueSnapshot { cards: RescueCard[]; ttlMs: number; }

const CAPABILITIES: Record<string, string> = {
  'device.query': '设备查询', 'file.read': '文件取回', 'shell': '固定命令'
};
const MEMBERS: Record<string, string> = {
  active: '已入网', invited: '待入网', paused: '已暂停', draining: '正在排空', revoked: '已撤权', left: '已退网'
};
const CONNECTIONS: Record<string, string> = {
  connected: '在线', probing: '暂时失联，等待重连', passive: '失联，等待设备主动返回',
  undiscovered: '等待发现路径', unconfirmed: '暂无已核验的操作路径', stopped: '已停止探测'
};
const LINKS: Record<string, string> = {
  usb: 'USB', wifi: 'Wi-Fi', ethernet: '有线网络', lan: '局域网', ble: '低功耗蓝牙', public: '公网',
  vps: 'VPS', relay: '中继', ssh: 'SSH', paired: '已配对连接', other: '其他连接'
};
const HANDOFF: Record<string, string> = {
  none: '', pending: '待接续', running: '原租约执行中', taken_over: '新租约已接手', needs_review: '待核对执行结果',
  waiting_backend: '等待模型服务', waiting_auth: '等待认证', paused: '已暂停', completed: '已完成', failed: '执行失败'
};
const REASONS: Record<string, string> = {
  verified_path: '已核验路径', measured_latency: '按实测时延选择', measured_transfer: '按实测传输表现选择',
  path_changed: '已切换路径'
};
const FILES: Record<string, string> = { partial: '尚未交付', finished: '校验完成，已交付', cancelled: '已取消' };

function known(labels: Record<string, string>, key: string): string {
  requireValue(typeof key === 'string' && Object.keys(labels).includes(key), 'invalid_rescue_state');
  return labels[key];
}

function fields(value: Object, expected: string): void {
  requireValue(Object.keys(value).sort().join('|') === expected, 'invalid_rescue_fields');
}

function count(value: number): boolean {
  return Number.isSafeInteger(value) && value >= 0;
}

function operation(value: string): string {
  requireValue(typeof value === 'string' && /^[0-9a-f]{32}$/.test(value), 'invalid_rescue_operation');
  return value;
}

function formatCapability(value: Capability): string {
  fields(value, 'capability|granted|total|usable|verified');
  requireValue(count(value.total) && count(value.verified) && count(value.granted) && count(value.usable) &&
    value.usable <= value.granted && value.granted <= value.verified && value.verified <= value.total,
    'invalid_rescue_counts');
  return known(CAPABILITIES, value.capability) + ' · 已核验 ' + value.verified + '/' + value.total +
    ' · 已授权 ' + value.granted + ' · 可用 ' + value.usable;
}

function formatLink(link: Link): string {
  fields(link, 'kind|last_used|latency_ms|stability|throughput_bps');
  requireValue(typeof link.last_used === 'boolean' && Number.isFinite(link.stability) &&
    link.stability >= 0 && link.stability <= 1 &&
    (link.latency_ms === null || Number.isFinite(link.latency_ms) && link.latency_ms >= 0) &&
    (link.throughput_bps === null || Number.isFinite(link.throughput_bps) && link.throughput_bps > 0),
    'invalid_rescue_link');
  let text = known(LINKS, link.kind) + (link.last_used ? '（最近使用）' : '');
  if (link.latency_ms !== null) { text += ' · ' + Math.round(link.latency_ms) + ' ms'; }
  if (link.throughput_bps !== null) { text += ' · ' + (link.throughput_bps / 1000000).toFixed(2) + ' Mbps'; }
  return text + ' · 成功率 ' + Math.round(link.stability * 100) + '%';
}

function formatFile(file: FileProgress): string {
  fields(file, 'offset|operation_id|selection_reason|size|state');
  requireValue(count(file.size) && file.size <= 24 * 1024 * 1024 && count(file.offset) &&
    file.offset <= file.size && (file.state !== 'finished' || file.offset === file.size), 'invalid_rescue_file');
  return '取回 ' + file.offset + '/' + file.size + ' 字节 · ' + known(FILES, file.state) +
    '\n' + known(REASONS, file.selection_reason) + '\n文件操作 ' + operation(file.operation_id);
}

function formatReceipt(receipt: Receipt, file: FileProgress | null): string {
  fields(receipt, 'capability|handoff|operation_id|state');
  requireValue(receipt.state === 'finished' || receipt.state === 'unknown', 'invalid_rescue_receipt');
  const id = operation(receipt.operation_id);
  const task = known(HANDOFF, receipt.handoff);
  const same = file !== null && receipt.capability === 'file.read' && file.operation_id === id;
  return known(CAPABILITIES, receipt.capability) + (receipt.state === 'finished' ? ' · 已收回执' : ' · 等待回执') +
    (task ? '\n任务 · ' + task : '') + (same ? '' : '\n原操作 ' + id);
}

function card(device: Device): RescueCard {
  fields(device, 'capabilities|connection|file|generation|kind|label|links|pending|previous_pending|receipt|state');
  requireValue(typeof device.label === 'string' && /^[A-Za-z0-9\u3400-\u9fff _-]{1,48}$/.test(device.label) &&
    device.label.trim() === device.label && (device.kind === 'formal' || device.kind === 'rescue') &&
    count(device.generation) && device.generation > 0 && count(device.pending) && count(device.previous_pending) &&
    Array.isArray(device.capabilities) && device.capabilities.length <= 3 &&
    Array.isArray(device.links) && device.links.length <= 8, 'invalid_rescue_device');
  const online = device.connection === 'connected';
  requireValue(online === (device.links.length > 0) && (device.state === 'active' ||
    device.connection === 'stopped' && device.capabilities.length === 0), 'invalid_rescue_connectivity');
  const status = (device.kind === 'formal' ? '正式成员' : '临时成员') + ' · 第 ' + device.generation +
    ' 代 · ' + known(MEMBERS, device.state) +
    ' · ' + known(CONNECTIONS, device.connection);
  const lines: string[] = device.capabilities.map((cap: Capability): string => formatCapability(cap));
  device.links.forEach((link: Link): void => { lines.push(formatLink(link)); });
  if (device.file !== null) { lines.push(formatFile(device.file)); }
  if (device.receipt !== null) { lines.push(formatReceipt(device.receipt, device.file)); }
  if (device.pending || device.previous_pending) {
    lines.push('待核对 ' + device.pending + ' · 历史代次待核对 ' + device.previous_pending);
  }
  return { label: device.label, status: status, online: online, details: lines.join('\n') };
}

export function rescueSnapshot(config: WorkConfig, response: PhoneResponse, elapsedMs: number): RescueSnapshot {
  fields(response, 'format|mesh_id|rescue');
  const value = (response as RescueReply).rescue;
  fields(value, 'authority_id|devices|format|node_id|session_id|ttl_ms');
  requireValue(response.format === 'mesh-interactive-node/1' && response.mesh_id === config.mesh_id &&
    value.format === 'amita-phone-rescue/1' && value.authority_id === config.authority_id &&
    value.node_id === config.node_id && value.session_id === config.session_id &&
    count(value.ttl_ms) && value.ttl_ms <= 15000 && count(elapsedMs) && elapsedMs < value.ttl_ms &&
    Array.isArray(value.devices) && value.devices.length <= 16, 'invalid_rescue_snapshot');
  const cards: RescueCard[] = value.devices.map((device: Device): RescueCard => card(device));
  const labels: Set<string> = new Set(cards.map((entry: RescueCard): string => entry.label));
  requireValue(labels.size === cards.length, 'duplicate_rescue_device');
  return { cards: cards, ttlMs: value.ttl_ms - elapsedMs };
}
