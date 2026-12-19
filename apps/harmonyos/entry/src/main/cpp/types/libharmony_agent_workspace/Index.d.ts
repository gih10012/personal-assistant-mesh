export function readFile(root: string, path: string, maxBytes?: number): ArrayBuffer;
export function writeFile(root: string, path: string, data: ArrayBuffer): void;
export function tryWorkLock(filesDir: string): number;
export function workJournal(filesDir: string, scheduled: boolean): string;
export function workJournal(filesDir: string, scheduled: boolean, contents: string): void;
