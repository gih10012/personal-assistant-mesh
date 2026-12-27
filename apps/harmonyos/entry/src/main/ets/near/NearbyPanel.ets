import { abilityAccessCtrl, common } from '@kit.AbilityKit';
import { BusinessError, deviceInfo } from '@kit.BasicServicesKit';
import { distributedDeviceManager } from '@kit.DistributedServiceKit';
import { ble } from '@kit.ConnectivityKit';
import { fileIo, picker } from '@kit.CoreFileKit';
import { util } from '@kit.ArkTS';
import { NearbyAddress, decodeNearbyAddress } from './NearOffer';
import { NearPeerIdentity, NearPeerProbe, parseNearEndpoint, validateNearIdentity } from './NearPeer';

const SCAN_MS = 8000;
const MAX_OFFERS = 8;

@Component
export struct NearbyPanel {
  @Prop @Watch('visibilityChanged') foreground: boolean = false;
  @Prop @Watch('bindingChanged') nodeId: string = '';
  @Prop @Watch('bindingChanged') meshId: string = '';
  @State active: boolean = false;
  @StorageProp('meshContinuationStatus') continuationStatus: string = '';
  @State devices: string = '';
  @State checking: boolean = false;
  @State status: string = '';
  @State offers: string[] = [];
  @State endpoint: string = '';
  @State peer: string = '';
  @State connecting: boolean = false;
  private identity: NearPeerIdentity | null = null;
  private probe: NearPeerProbe = new NearPeerProbe();
  private pageOpen: boolean = false;
  private pendingImport: string = '';
  private generation: number = 0;
  private release: (() => void) | null = null;

  aboutToAppear(): void { this.pageOpen = true; }
  aboutToDisappear(): void { this.pageOpen = false; this.pendingImport = ''; this.cancel(); }
  visibilityChanged(): void {
    if (!this.foreground) { this.cancel(); }
    else { this.readSelectedIdentity(); }
  }

  bindingChanged(): void {
    this.pendingImport = '';
    this.endpoint = '';
    this.cancel();
  }

  private selectEndpoint(value: string): void {
    if (value === this.endpoint || this.connecting) { return; }
    this.endpoint = value;
    this.status = '';
  }

  private cancel(): void {
    this.generation++;
    this.release?.();
    this.probe.stop();
    this.identity = null;
    this.peer = '';
    this.offers = [];
    this.status = '';
    this.devices = '';
  }

  private async checkDevices(): Promise<void> {
    if (!this.foreground || this.checking || this.active || this.connecting) { return; }
    if (!canIUse('SystemCapability.DistributedHardware.DeviceManager')) {
      this.devices = '本机不支持查询系统受信设备';
      return;
    }
    this.checking = true;
    this.devices = '';
    const generation = this.generation;
    try {
      const context = this.getUIContext().getHostContext() as common.UIAbilityContext;
      const permission = await abilityAccessCtrl.createAtManager().requestPermissionsFromUser(context,
        ['ohos.permission.DISTRIBUTED_DATASYNC']);
      if (generation !== this.generation) { return; }
      if (permission.authResults[0] !== 0) { this.devices = '未获系统分布式数据同步权限'; return; }
      const manager = distributedDeviceManager.createDeviceManager(context.abilityInfo.bundleName);
      try {
        const count = (await manager.getAvailableDeviceList()).length;
        if (generation === this.generation) {
          this.devices = count === 0 ? '系统暂无可用的受信设备' :
            '系统受信设备 ' + count + ' 台 · 接续以对端系统提示为准';
        }
      } finally { distributedDeviceManager.releaseDeviceManager(manager); }
    } catch (_) {
      if (generation === this.generation) { this.devices = '暂时无法查询系统受信设备'; }
    } finally { this.checking = false; }
  }

  private async importIdentity(): Promise<void> {
    if (!this.foreground || this.connecting || this.active || !this.meshId || !this.nodeId) { return; }
    const nodeId = this.nodeId;
    const meshId = this.meshId;
    this.connecting = true;
    try {
      const context = this.getUIContext().getHostContext() as common.UIAbilityContext;
      const options = new picker.DocumentSelectOptions();
      options.maxSelectNumber = 1;
      const selection = await new picker.DocumentViewPicker(context).select(options);
      if (!this.pageOpen || selection.length !== 1 || this.nodeId !== nodeId || this.meshId !== meshId) { return; }
      this.pendingImport = selection[0];
      this.readSelectedIdentity();
    } catch (_) {
      if (this.pageOpen && this.foreground) { this.status = '无法打开近缘凭据'; }
    } finally { this.connecting = false; }
  }

  private readSelectedIdentity(): void {
    if (!this.pageOpen || !this.foreground || this.pendingImport.length === 0) { return; }
    const selected = this.pendingImport;
    this.pendingImport = '';
    this.identity = null;
    this.peer = '';
    try {
      const file = fileIo.openSync(selected, fileIo.OpenMode.READ_ONLY);
      try {
        const size = fileIo.statSync(file.fd).size;
        if (size <= 0 || size > 16384) { throw new Error('near_identity_file_size'); }
        const bytes = new ArrayBuffer(size);
        if (fileIo.readSync(file.fd, bytes) !== size) { throw new Error('near_identity_file_incomplete'); }
        const json = new util.TextDecoder('utf-8', { fatal: true }).decodeToString(new Uint8Array(bytes));
        const value = JSON.parse(json) as NearPeerIdentity;
        validateNearIdentity(value, this.nodeId, this.meshId);
        this.identity = value;
        this.peer = value.peer_id;
        this.status = '';
      } finally { fileIo.closeSync(file); }
    } catch (_) {
      this.status = '近缘凭据无法读取或与原节点不符';
    }
  }

  private async ping(): Promise<void> {
    if (!this.foreground || this.connecting || this.active || this.identity === null) { return; }
    const address = parseNearEndpoint(this.endpoint);
    if (address === null) { this.status = '请输入私有 IPv4 地址和端口'; return; }
    const generation = this.generation;
    this.connecting = true;
    this.status = '正在验证近缘节点';
    try {
      validateNearIdentity(this.identity, this.nodeId, this.meshId);
      await this.probe.ping(this.identity, address);
      if (generation === this.generation) {
        this.status = new Date().toLocaleTimeString() + ' · ' + this.peer + ' 返回认证回执，仅确认本次近缘可达';
      }
    } catch (_) {
      if (generation === this.generation) { this.status = '近缘连接未确认'; }
    } finally { this.connecting = false; }
  }

  private async discover(): Promise<void> {
    if (!this.foreground || this.active || this.connecting) { return; }
    if (deviceInfo.sdkApiVersion < 15) { this.status = '系统版本暂不支持独立蓝牙扫描'; return; }
    const generation = ++this.generation;
    this.active = true;
    this.offers = [];
    this.status = '';
    let scanner: ble.BleScanner | null = null;
    let scanAttempted = false;
    const receive = (report: ble.ScanReport): void => {
      if (generation !== this.generation) { return; }
      for (const reading of report.scanResult) {
        if (this.offers.length >= MAX_OFFERS) { break; }
        const address: NearbyAddress | null = decodeNearbyAddress(new Uint8Array(reading.data));
        if (address === null) { continue; }
        const label = address.host + ':' + address.port;
        if (!this.offers.includes(label)) { this.offers = [...this.offers, label]; }
      }
    };
    try {
      const context = this.getUIContext().getHostContext() as common.UIAbilityContext;
      const permission = await abilityAccessCtrl.createAtManager().requestPermissionsFromUser(context,
        ['ohos.permission.ACCESS_BLUETOOTH']);
      if (generation !== this.generation) { return; }
      if (permission.authResults[0] !== 0) { this.status = '蓝牙权限未授予'; return; }
      scanner = ble.createBleScanner();
      scanner.on('BLEDeviceFind', receive);
      // Service Data 0x21 need not appear in the advertised service UUID list.
      scanAttempted = true;
      await scanner.startScan([], { dutyMode: ble.ScanDuty.SCAN_MODE_LOW_POWER });
      if (generation !== this.generation) { return; }
      let timer = -1;
      try {
        await new Promise<void>((resolve): void => {
          this.release = resolve;
          timer = setTimeout(resolve, SCAN_MS);
        });
      } finally { if (timer !== -1) { clearTimeout(timer); } this.release = null; }
      if (generation === this.generation) {
        this.status = this.offers.length === 0 ? '暂未发现附近地址' : '发现地址 · 等待节点认证';
      }
    } catch (error) {
      if (generation === this.generation) {
        this.status = (error as BusinessError).code === 2900003 ? '请开启系统蓝牙' : '蓝牙扫描暂不可用';
      }
    } finally {
      if (scanner !== null) {
        try { scanner.off('BLEDeviceFind', receive); } catch (_) { /* Receiver is local to this instance. */ }
        if (scanAttempted) {
          try { await scanner.stopScan(); }
          catch (_) { if (generation === this.generation) { this.status = '系统未确认扫描已停止'; } }
        }
      }
      this.active = false;
    }
  }

  build() {
    Column({ space: 8 }) {
      Text('多设备接续').fontSize(18).fontWeight(FontWeight.Bold)
      Text(this.continuationStatus).fontSize(13)
      Text('两端登录同一华为账号，在对话或任务页从另一台设备的系统接续入口打开。').fontSize(13)
      Button(this.checking ? '正在查询' : '查看系统受信设备数量')
        .enabled(this.foreground && !this.active && !this.connecting && !this.checking)
        .onClick((): void => { this.checkDevices(); })
      if (this.devices.length > 0) { Text(this.devices).fontSize(12) }
      Divider()
      Text('附近连接').fontSize(18).fontWeight(FontWeight.Bold)
      Button(this.active ? '正在查找附近地址' : '查找附近地址')
        .enabled(this.foreground && !this.active && !this.connecting && !this.checking).onClick((): void => { this.discover(); })
      ForEach(this.offers, (address: string) => {
        Button(address).enabled(!this.active && !this.connecting && !this.checking).onClick((): void => { this.selectEndpoint(address); })
      }, (address: string): string => address)
      Button(this.peer.length > 0 ? '更换近缘凭据 · ' + this.peer : '导入近缘凭据')
        .enabled(this.foreground && !this.active && !this.connecting && !this.checking && this.meshId.length > 0)
        .onClick((): void => { this.importIdentity(); })
      TextInput({ text: this.endpoint, placeholder: 'IPv4 地址:端口' }).enabled(this.foreground && !this.connecting)
        .onChange((value: string): void => { this.selectEndpoint(value); })
      Button('验证近缘连接').enabled(this.foreground && !this.active && !this.connecting && !this.checking && this.peer.length > 0)
        .onClick((): void => { this.ping(); })
      if (this.status.length > 0) { Text(this.status).fontSize(12) }
    }.width('100%').alignItems(HorizontalAlign.Start)
  }
}
