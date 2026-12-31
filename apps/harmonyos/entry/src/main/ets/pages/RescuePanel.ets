import { RescueCard, RescueSnapshot } from '../core/RescueStatus';

@Component
export struct RescuePanel {
  @Prop @Watch('clear') revision: number = 0;
  @State cards: RescueCard[] = [];
  @State loading: boolean = false;
  @State hint: string = '按需查看已授权设备、路径和回执';
  read: () => Promise<RescueSnapshot> = async (): Promise<RescueSnapshot> => {
    throw new Error('rescue_status_unavailable');
  };
  private serial: number = 0;
  private expiry: number = -1;

  aboutToDisappear(): void { this.clear(); }

  clear(): void {
    this.serial++;
    if (this.expiry !== -1) { clearTimeout(this.expiry); this.expiry = -1; }
    this.cards = [];
    this.loading = false;
    this.hint = '按需查看已授权设备、路径和回执';
  }

  async refresh(): Promise<void> {
    this.clear();
    const serial = this.serial;
    this.loading = true;
    this.hint = '正在读取原节点状态…';
    try {
      const view = await this.read();
      if (serial !== this.serial) { return; }
      this.cards = view.cards;
      this.hint = view.cards.length === 0 ? '当前授权范围内没有已登记设备' : '仅显示本次查询结果，到期自动清除';
      this.expiry = setTimeout((): void => {
        if (serial !== this.serial) { return; }
        this.clear();
        this.hint = '状态已过期，刷新可重新查看';
      }, view.ttlMs);
    } catch (_) {
      if (serial !== this.serial) { return; }
      this.hint = '暂时无法查看，请核对连接、设备授权和服务版本';
    } finally {
      if (serial === this.serial) { this.loading = false; }
    }
  }

  @Builder
  private device(card: RescueCard) {
    Column({ space: 5 }) {
      Text(card.label).fontColor('#172923').fontSize(16).fontWeight(FontWeight.Medium)
      Text(card.status).fontColor(card.online ? '#185C4A' : '#536760').fontSize(14)
      if (card.details.length > 0) {
        Text(card.details).fontColor('#30453D').fontSize(13).lineHeight(21).wordBreak(WordBreak.BREAK_ALL)
      }
    }.alignItems(HorizontalAlign.Start).width('100%').padding(14).backgroundColor('#F4F7F3').borderRadius(12)
  }

  build() {
    Column({ space: 9 }) {
      Row({ space: 12 }) {
        Text('救援设备').fontSize(18).fontWeight(FontWeight.Medium).fontColor('#172923').layoutWeight(1)
        Button(this.loading ? '读取中' : '刷新').fontSize(14).height(36)
          .enabled(!this.loading).fontColor('#185C4A').backgroundColor('#E5EEE7')
          .onClick((): void => { this.refresh(); })
      }.width('100%')
      Text(this.hint).fontSize(13).fontColor('#536760')
      ForEach(this.cards, (item: RescueCard): void => {
        this.device(item)
      }, (item: RescueCard): string => item.label + item.status + item.details)
    }.width('100%').alignItems(HorizontalAlign.Start).padding(14).borderRadius(16)
      .border({ width: 1, color: '#DBE4DC' })
  }
}
