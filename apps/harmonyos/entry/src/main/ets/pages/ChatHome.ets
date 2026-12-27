import { CHAT_MAX_FILES, CHAT_MAX_TEXT_BYTES, ChatApproval, ChatAttachment, ChatRow, ChatView,
  chatReceiptLabel, chatStatusLabel, initialChatView, navigableRow } from '../chat/ChatState';

const INK: string = '#172923';
const SECONDARY: string = '#536760';
const CANVAS: string = '#F4F7F3';
const ACCENT: string = '#185C4A';
const DIVIDER: string = '#DBE4DC';

@Component
export struct ChatHome {
  @Prop @Watch('onConversationChanged') view: ChatView = initialChatView();
  @Prop @Watch('onHistoryChanged') history: boolean = false;
  onLive: () => void = (): void => {};
  @Prop foreground: boolean = false;
  @Prop ready: boolean = false;
  @Prop notice: string = '';
  @Prop picking: boolean = false;
  @Prop saving: boolean = false;
  @Prop deciding: boolean = false;
  @Prop taskId: string = '';
  @Prop @Watch('onConversationChanged') anchor: string = '';
  onTask: (taskId: string) => void = (_: string): void => {};
  onVisible: (eventId: string) => void = (_: string): void => {};
  onAnchored: () => void = (): void => {};
  @Prop attachments: ChatAttachment[] = [];
  @Prop draft: string = '';
  onDraft: (text: string) => void = (_: string): void => {};
  onSettings: () => void = (): void => {};
  onRetry: () => void = (): void => {};
  onSend: () => void = (): void => {};
  onPick: () => void = (): void => {};
  onDiscard: (attachment: ChatAttachment) => void = (_: ChatAttachment): void => {};
  onExport: (attachment: ChatAttachment) => void = (_: ChatAttachment): void => {};
  onDecide: (approval: ChatApproval, decision: string) => void = (_: ChatApproval, __: string): void => {};
  private scroller: Scroller = new Scroller();
  private following: boolean = true;
  private scrollTimer: number = -1;

  aboutToAppear(): void { this.onConversationChanged(); }
  aboutToDisappear(): void {
    if (this.scrollTimer !== -1) { clearTimeout(this.scrollTimer); this.scrollTimer = -1; }
  }

  onHistoryChanged(): void {
    this.following = !this.history;
    this.onConversationChanged();
  }

  onConversationChanged(): void {
    if (!this.following && this.anchor === '') { return; }
    if (this.scrollTimer !== -1) { clearTimeout(this.scrollTimer); }
    this.scrollTimer = setTimeout((): void => {
      this.scrollTimer = -1;
      if (this.anchor !== '') {
        const index = this.view.rows.findIndex((row: ChatRow): boolean =>
          row.event_id === this.anchor && navigableRow(row));
        if (index >= 0) {
          this.following = false;
          this.scroller.scrollToIndex(index, false, ScrollAlign.CENTER);
        }
        this.onAnchored();
      } else if (this.following && this.view.rows.length > 0) { this.scroller.scrollEdge(Edge.Bottom); }
    }, 60);
  }

  private visibleRows(first: number, last: number): void {
    this.following = !this.history && last >= this.view.rows.length + this.view.approvals.length - 2;
    if (this.history) {
      const target = this.view.rows.findIndex((row: ChatRow): boolean => row.locationTarget === true);
      if (target >= 0 && target >= first && target <= last) {
        this.onVisible(this.view.rows[target].event_id);
        return;
      }
    }
    for (let i = Math.min(last, this.view.rows.length - 1); i >= Math.max(first, 0); i--) {
      const row = this.view.rows[i];
      if (navigableRow(row)) { this.onVisible(row.event_id); return; }
    }
    this.onVisible('');
  }

  private selectedProgress(): string {
    const row = this.view.rows.find((item: ChatRow): boolean => item.task_id === this.taskId);
    return chatReceiptLabel(row?.progress ?? '') || '等待原任务回执';
  }

  private fileSize(bytes: number): string {
    return bytes < 1024 ? bytes + ' B' : bytes < 1024 * 1024 ?
      (bytes / 1024).toFixed(1) + ' KB' : (bytes / (1024 * 1024)).toFixed(1) + ' MB';
  }

  private timestamp(value: number | null): string {
    if (value === null) { return '时间未知'; }
    const time: Date = new Date(value);
    const today: boolean = time.toDateString() === new Date().toDateString();
    return today ? time.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) :
      time.toLocaleDateString() + ' ' + time.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  @Builder
  private header() {
    Row({ space: 12 }) {
      Column({ space: 3 }) {
        Text('AMITA').fontSize(26).fontWeight(FontWeight.Bold).fontColor(INK)
        Text(this.history ? '接续历史 · 只读快照' : chatStatusLabel(this.view)).fontSize(12).fontColor(SECONDARY).maxLines(2)
      }.alignItems(HorizontalAlign.Start).layoutWeight(1)
      if (!this.history) {
        Button('设置').fontSize(14).height(40).fontColor(ACCENT).backgroundColor('#E5EEE7')
          .onClick((): void => { this.onSettings(); })
      }
    }.width('100%').padding({ left: 20, right: 18, top: 15, bottom: 12 })
  }

  @Builder
  private message(row: ChatRow) {
    Row() {
      Column({ space: 7 }) {
        if (row.locationTarget) {
          Text('接续位置').fontSize(12).fontWeight(FontWeight.Bold).fontColor(ACCENT)
        }
        if (row.text.length > 0) {
          Text(row.text).fontSize(16).lineHeight(24).fontColor(INK).copyOption(CopyOptions.LocalDevice)
        }
        if ((row.historyAttachments ?? 0) > 0) {
          Text('附件 ' + row.historyAttachments + ' 个，请在原对话查看').fontSize(12).fontColor(SECONDARY)
        }
        ForEach(row.attachments, (attachment: ChatAttachment) => {
          Button(attachment.name + ' · ' + this.fileSize(attachment.bytes), { type: ButtonType.Normal })
            .fontSize(13).fontColor(ACCENT).backgroundColor('#E7EFE8').borderRadius(9)
            .enabled(!this.saving && this.foreground).height(40).onClick((): void => { this.onExport(attachment); })
        }, (attachment: ChatAttachment): string => attachment.attachment_id)
        Row({ space: 7 }) {
          Text(this.timestamp(row.created_at_ms)).fontSize(11).fontColor(SECONDARY)
          if (row.sending) {
            Text(row.role === 'user' ? '待发送' : '生成中').fontSize(11).fontColor(ACCENT)
          } else if (chatReceiptLabel(row.progress) !== '') {
            Text(chatReceiptLabel(row.progress)).fontSize(11).fontColor(ACCENT)
          }
          if (!this.history && row.task_id) {
            Button('查看任务').fontSize(12).height(30).backgroundColor('#E5EEE7').fontColor(ACCENT)
              .onClick((): void => { this.onTask(row.task_id ?? ''); })
          }
        }
      }.alignItems(HorizontalAlign.Start).constraintSize({ maxWidth: '91%' })
        .padding({ left: 14, right: 14, top: 10, bottom: 8 }).borderRadius(16)
        .backgroundColor(row.role === 'user' ? '#D9ECE0' : row.role === 'system' ? '#E9EFE7' : '#FFFFFF')
    }.justifyContent(row.role === 'user' ? FlexAlign.End : FlexAlign.Start).width('100%')
  }

  @Builder
  private approvalCard(approval: ChatApproval) {
    Column({ space: 9 }) {
      Text(approval.attempted ? '决定待核对' : approval.stale ? '审批状态待同步' : '需要确认')
        .fontWeight(FontWeight.Bold).fontSize(14).fontColor(INK)
      Text(approval.prompt).fontSize(14).fontColor(INK).copyOption(CopyOptions.LocalDevice)
      Row({ space: 9 }) {
        if (approval.attempted || approval.stale) {
          Button('只查原回执').fontSize(13).height(38).backgroundColor('#E6EDE6').fontColor(INK)
            .enabled(this.foreground && this.view.syncedMeshId !== '' && !this.deciding)
            .onClick((): void => { this.onDecide(approval, 'check'); })
        } else {
          Button('拒绝').fontSize(13).height(38).backgroundColor('#E6EDE6').fontColor(INK)
            .enabled(this.foreground && this.view.syncedMeshId !== '' && !this.deciding)
            .onClick((): void => { this.onDecide(approval, 'decline'); })
          Button('允许').fontSize(13).height(38).backgroundColor(ACCENT)
            .enabled(this.foreground && this.view.syncedMeshId !== '' && !this.deciding)
            .onClick((): void => { this.onDecide(approval, 'accept'); })
        }
      }
    }.alignItems(HorizontalAlign.Start).width('100%').padding(13).backgroundColor('#FFF5D8').borderRadius(13)
  }

  @Builder
  private composer() {
    Column({ space: 8 }) {
      if (this.view.queued > 0 || this.notice !== '' || this.view.problem !== '') {
        Row({ space: 8 }) {
          Text(this.notice !== '' ? this.notice : this.view.queued > 0 ? this.view.queued + ' 条消息已存本机' : '')
            .fontSize(12).fontColor(SECONDARY).layoutWeight(1)
          if (this.view.problem !== '' || (this.view.queued > 0 && !this.view.reachable)) {
            Button(this.ready ? '重试同步' : '重试读取').enabled(this.foreground)
              .fontSize(12).height(31).fontColor(ACCENT).backgroundColor('#E5EEE7')
              .onClick((): void => { this.onRetry(); })
          }
        }.width('100%')
      }
      if (this.attachments.length > 0) {
        Scroll() {
          Row({ space: 7 }) {
            ForEach(this.attachments, (attachment: ChatAttachment) => {
              Button(attachment.name + ' ×').fontSize(12).height(33).fontColor(INK)
                .backgroundColor('#E5EEE7').constraintSize({ maxWidth: 180 })
                .accessibilityText('移除附件 ' + attachment.name)
                .onClick((): void => { this.onDiscard(attachment); })
            }, (attachment: ChatAttachment): string => attachment.attachment_id)
          }
        }.scrollable(ScrollDirection.Horizontal).scrollBar(BarState.Off).width('100%')
      }
      Row({ space: 8 }) {
        Button('+').fontSize(24).fontWeight(FontWeight.Medium).fontColor(ACCENT).width(42).height(42)
          .backgroundColor('#E5EEE7').accessibilityText('添加附件')
          .enabled(this.ready && this.foreground && !this.picking && this.attachments.length < CHAT_MAX_FILES)
          .onClick((): void => { this.onPick(); })
        TextArea({ text: this.draft, placeholder: '发消息给 AMITA' }).layoutWeight(1)
          .enabled(this.ready)
          .fontSize(15).fontColor(INK).placeholderColor(SECONDARY).backgroundColor('#F0F5EF')
          .constraintSize({ minHeight: 43, maxHeight: 115 }).borderRadius(18).maxLength(CHAT_MAX_TEXT_BYTES)
          .onChange((value: string): void => { this.onDraft(value); })
        Button('发送').fontSize(14).backgroundColor(ACCENT).height(42)
          .enabled(this.ready && this.foreground && !this.picking && (this.draft.trim().length > 0 || this.attachments.length > 0))
          .onClick((): void => {
            this.following = true;
            this.onSend();
          })
      }.width('100%').alignItems(VerticalAlign.Bottom)
    }.width('100%').padding({ left: 13, right: 13, top: 11, bottom: 14 })
      .border({ width: { top: 1 }, color: DIVIDER }).backgroundColor('#FFFFFF')
  }

  build() {
    Column() {
      this.header()
      if (this.taskId !== '') {
        Row({ space: 10 }) {
          Column({ space: 3 }) {
            Text('任务 · ' + this.selectedProgress()).fontWeight(FontWeight.Bold).fontColor(INK).fontSize(15)
            Text(this.taskId).fontSize(12).fontColor(SECONDARY).copyOption(CopyOptions.LocalDevice)
          }.alignItems(HorizontalAlign.Start).layoutWeight(1)
          if (!this.history) {
            Button('返回对话').height(34).fontSize(13).fontColor(ACCENT).backgroundColor('#E5EEE7')
              .onClick((): void => { this.onTask(''); })
          }
        }.width('100%').padding(12).backgroundColor('#FFFFFF')
      }
      if (this.view.approvalsIncomplete) {
        Text('审批列表尚未同步完整').fontSize(12).fontColor(SECONDARY)
      }
      if (this.view.rows.length === 0 && this.view.approvals.length === 0) {
        Column({ space: 9 }) {
          Text('有什么需要帮忙？').fontSize(22).fontWeight(FontWeight.Medium).fontColor(INK)
          if (this.view.mode === 'unconfigured') {
            Button('配置设备').fontColor(ACCENT).backgroundColor('#E5EEE7').height(42)
              .onClick((): void => { this.onSettings(); })
          }
        }.width('100%').layoutWeight(1).justifyContent(FlexAlign.Center).padding(22)
      } else {
        List({ space: 9, scroller: this.scroller }) {
          ForEach(this.view.rows, (row: ChatRow) => {
            ListItem() { this.message(row) }
          }, (row: ChatRow) => row.event_id + '|' + this.history + '|' + row.locationTarget + '|' + row.source + '|' + row.progress + '|' + row.sending)
          ForEach(this.view.approvals, (approval: ChatApproval) => {
            ListItem() { this.approvalCard(approval) }
          }, (approval: ChatApproval): string => approval.interaction_id + '|' + approval.attempted + '|' + approval.stale)
        }.layoutWeight(1).width('100%').padding({ left: 14, right: 14, top: 6, bottom: 12 })
          .scrollBar(BarState.Off)
          .onScrollIndex((first: number, last: number): void => { this.visibleRows(first, last); })
      }
      if (this.history) {
        Button('返回最新对话').height(42).margin(12).fontSize(14).backgroundColor(ACCENT)
          .onClick((): void => { this.onLive(); })
      } else {
        this.composer()
      }
    }.height('100%').width('100%').backgroundColor(CANVAS)
  }
}
