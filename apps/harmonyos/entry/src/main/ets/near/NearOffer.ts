const SERVICE_DATA_128 = 0x21;
const UUID = [0x75, 0xdd, 0xe1, 0x77, 0x18, 0x12, 0xb9, 0xbc,
  0xab, 0x4c, 0x0f, 0x65, 0xdf, 0x4a, 0x99, 0x2f];

export interface NearbyAddress {
  host: string;
  port: number;
}

export function decodeNearbyAddress(advertisement: Uint8Array): NearbyAddress | null {
  let offer: NearbyAddress | null = null;
  for (let position = 0; position < advertisement.length;) {
    const length = advertisement[position++];
    if (length === 0) { break; }
    const end = position + length;
    if (end > advertisement.length) { return null; }
    if (advertisement[position] === SERVICE_DATA_128 && length >= 1 + UUID.length &&
        UUID.every((byte: number, index: number): boolean => advertisement[position + 1 + index] === byte)) {
      if (length !== 1 + UUID.length + 7 || offer !== null) { return null; }
      const start = position + 1 + UUID.length;
      const first = advertisement[start + 1];
      const second = advertisement[start + 2];
      const port = advertisement[start + 5] * 256 + advertisement[start + 6];
      const local = first === 10 || (first === 172 && second >= 16 && second <= 31) || (first === 192 && second === 168);
      if (advertisement[start] !== 1 || !local || port === 0) { return null; }
      const host = advertisement.slice(start + 1, start + 5).join('.');
      offer = { host: host, port: port };
    }
    position = end;
  }
  return offer;
}
