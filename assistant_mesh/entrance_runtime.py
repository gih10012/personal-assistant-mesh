"""Owner-only launch adapters for the frozen Claw API and native Worker.

No daemon is started by import/construction, no second receiver is created,
and no source/credential/service is installed by these helpers.
"""
import argparse
import copy
import hashlib
import json
import math
from pathlib import Path
import sys

from .config import private_json
from .codex import Codex, CodexError
from .entrance import (CONTRACT_SHA256, PROTOCOL, ROLE_REVISION,
                       entrance_store_class, validate_policy)
from .model_tools import result
from .worker import Client, Worker


ENTRANCE_INSTRUCTIONS = (
    '你是本人独立的低成本连续沟通入口，不是Mesh Leader，也不是机械转发器。'
    '先使用原生工具读取 workspace/AGENTS.md 和同目录的 ENTRANCE-AGENTS.md。'
    '后者给出所有入口现行规则，在旧入口职责记录有冲突时依现行规则执行。'
    '沿用原会话；新轮次包含当前事件。按需查看近况、原入口历史和上次实际回复，'
    'UTC存储、Asia/Shanghai理解，跨天要说清；平台原始时间未知就明确未知，不能拿处理时间代替。'
    '使用原生Codex会话/压缩保持记忆，不因每条消息新开会话或用摘要替换原历史。'
    '普通消息先由你理解：可自然回复、静默、做基础操作，必要才用entrance handoff转给Leader。'
    '全部入口 Agent 执行同一规则。小事在当前会话用真实可用的 Shell、文件、Web、MCP、skill 或远端工具直接处理。'
    '跨设备或指定保存位置仍可直接办理，沿原事实源和授权目标操作。长期、大规模、困难或需要协调的工作才交 Leader。'
    '交接前查看 AMITA 连通、协调租约、Leader Worker 心跳和任务所需能力。Leader 或路线不可用时如实说待交接。'
    '收到原任务的实际接收证据才说交给 Leader，入队、领取、运行和完成按原回执分别说明。'
    '交接后沿原请求、任务与入口会话持续跟进。优先用现有完成或需决定事件唤醒原入口，否则用宿主实际支持的定时回查。'
    '本轮可以结束，跟进记录继续。完成后读原结果并由本入口回复；通知未知查原回执，避免重复业务。'
    '消息附件要通过entrance media取到私有文件，并实际用view_image/原生文件工具阅读。'
    '下载/文件名/SHA不是理解；未能处理某格式说明具体缺项，不泛称只能文字，不假称已看。'
    '已交接任务完成时核对原任务、时间与真实结果，回到原入口答复。普通内部探测与重试留在运行日志，'
    '不要回复“在吗”时播昨天的任务，不要发重试/探针/任务ID模板或旧错误刷屏。'
    '最终文本默认留私有；真正回复本人要明确调用entrance reply，静默用silent。'
    'reply前读history取得latest_inbound_event_id，原回复unknown必须原ID查status，不能换ID重发。'
    '另有owner配置的Claw CLI可读history/context/status、按原ID发文字媒体和下载；能力不止reply。'
    '常规对话仍用reply防陈旧回复；恢复由原唯一authority/refresher处理，不自己开iLink轮询或复制账号。'
    '用 mesh(action="entrance",arguments={action,arguments}) 调用入口工具，context 动作可查看当前工具说明。'
    '手机聊天的回复沿原手机会话送达。内部通知是待判断的结果事件。旧未知操作只沿原 ID 对账。'
    '入口是推荐能力，不拦截任何原生Shell、文件、网络、MCP；Leader也保留直接Claw权限。'
    '在已有本人授权和零新增费用内自主使用工具；不新建付费key、不新增花费、不扩大第三人通讯。')

_LEGACY_EVENT_PREFIX = ('这是沟通入口的一次新事件，不是 Leader 任务。先读取当前时间和入口历史；'
    '根据真实最新上下文决定回复、静默、基础操作或明确转交。不要自动回任务模板。\n')


def leader_handoff_wait(client):
    """Return the reason to defer submission after observing the real authority."""
    try:
        status = client.request('/v1/status')
    except (OSError, ValueError):
        return 'mesh_status_unavailable'
    if not isinstance(status, dict) or not isinstance(status.get('leader'), dict):
        return 'leader_status_unconfirmed'
    holder = status['leader']
    now, deadline = status.get('time'), holder.get('deadline')
    node, epoch = holder.get('node'), holder.get('epoch')
    if (type(now) not in (int, float) or not math.isfinite(now)
            or type(deadline) not in (int, float) or not math.isfinite(deadline)
            or not isinstance(node, str) or not node or type(epoch) is not int or epoch < 1 or deadline <= now):
        return 'leader_lease_unavailable'
    nodes = status.get('nodes')
    if not isinstance(nodes, list) or not any(
            isinstance(member, dict) and member.get('id') == node and member.get('online') is True
            and isinstance(member.get('capabilities'), list) and 'leader' in member['capabilities']
            for member in nodes):
        return 'leader_worker_unavailable'
    return None


class EntranceWorker(Worker):
    """Original run_once/session/artifact/guard lifecycle, one distinct scope."""
    def __init__(self, config, **options):
        policy = validate_policy(config.get('entrance'))
        capabilities = config.get('capabilities')
        if (not isinstance(capabilities, list) or policy['capability'] not in capabilities
                or set(capabilities) & {'leader', 'agent', 'native.wechat.refresh'}):
            raise ValueError('entrance_worker_capabilities_required')
        child = copy.deepcopy(config)
        if not isinstance(child.get('codex'), dict):
            raise ValueError('entrance_native_codex_configuration_required')
        # This is child-local role composition, not a global/native permission
        # change or edits to the incumbent Leader's configuration/auth files.
        codex = child['codex']
        if (not isinstance(codex.get('auth_home'), str)
                or not Path(codex['auth_home']).is_absolute()
                or codex.get('strict_auth_home') is not True):
            raise ValueError('entrance_explicit_native_auth_home_required')
        prefix = codex.get('instructions', '')
        if not isinstance(prefix, str):
            raise ValueError('invalid_developer_instructions')
        codex['instructions'] = prefix + ('\n\n' if prefix else '') + ENTRANCE_INSTRUCTIONS
        # An entrance notification is bounded conversation work, not permission
        # to inherit or create a permanent native Goal from another worker.
        if codex.get('goal') is not None:
            raise ValueError('entrance_worker_must_not_inherit_leader_goal')
        accounts = child.get('codex_accounts')
        if accounts and (not isinstance(accounts, list) or any(
                not isinstance(account, dict) or not isinstance(account.get('auth_home'), str)
                or not Path(account['auth_home']).is_absolute() for account in accounts)):
            raise ValueError('entrance_explicit_native_auth_home_required')
        if accounts and any(account.get('goal') is not None for account in accounts):
            raise ValueError('entrance_worker_must_not_inherit_leader_goal')
        self.entrance_policy = policy
        from .entrance_failure import closed_failure_backend
        backend = options.pop('backend', Codex)
        wrapped = closed_failure_backend(backend, self._save_closed_failure, self._failure_prefixes)
        super().__init__(child, backend=wrapped, **options)

    def _failure_prefixes(self):
        return (self.current or {}).get('context', {}).get('unsettled_previous_operations', [])

    def turn_input(self, task):
        """Project just this event into the Codex user turn, leaving the durable task intact."""
        source = task['input']
        if source.startswith(_LEGACY_EVENT_PREFIX):
            source = source[len(_LEGACY_EVENT_PREFIX):]
        try:
            event = json.loads(source)
        except ValueError:
            raise CodexError('entrance_turn_original_event_required') from None
        context = task['context']
        binding = context['entrance']
        if (not isinstance(event, dict) or event.get('protocol') != PROTOCOL
                or event.get('event_id') != binding['event_id'] or event.get('kind') not in ('message', 'notification')
                or not isinstance(event.get('text'), str) or not isinstance(event.get('message'), dict)
                or not isinstance(event.get('attachments'), list)
                or not all(isinstance(attachment, dict) for attachment in event['attachments'])):
            raise CodexError('entrance_turn_original_event_required')

        message = event['message']
        original = message.get('original_time') or {}
        channel = '内部通知' if event['kind'] == 'notification' else '手机' if binding.get('channel') == 'phone' else '微信'
        sent_at = original.get('utc') if original.get('known') is True else None
        lines = [f'[{channel} · 原始时间 {sent_at or "未知"}]']
        for key, label in (('reply_to', '回复原消息'), ('source_task_id', '来源任务')):
            if message.get(key):
                lines.append(f'{label} {message[key]}')
        for item in event['attachments']:
            descriptor = {k: item[k] for k in ('attachment_id', 'kind', 'name', 'state') if k in item}
            lines.append('附件 ' + json.dumps(descriptor, ensure_ascii=False))
        if context.get('unsettled_previous_operations'):
            lines.append('原会话有未对账的旧操作。本次是新事件。')
        return '\n'.join(lines) + '\n' + event['text']

    def on_activity(self, kind, value):
        output = super().on_activity(kind, value)
        if kind == 'session_ready' and self.current is not None:
            # Frozen3198's read-only sandbox branch predates its stricter
            # native-start guard. Network/MCP effects are possible even there.
            # This callback precedes actual turn/start; no original task/native
            # tool is replayed or intercepted by this additional managed guard.
            self.current['checkpoint']['side_effect_started'] = True
            self.client.request('/v1/task/update', {'id': self.current['id'],
                'epoch': self.current['epoch'], 'checkpoint': self.current['checkpoint']})
        return output

    def _save_closed_failure(self, agent, rollout, proof):
        """Called only after actual owned native close, before old Worker catch.

        Save all raw failed-history bytes through the incumbent artifact upload;
        neither task status nor side_effect_started is relaxed. Lost ACK stops.
        """
        from . import sessions
        from .entrance_failure import history_snapshot
        task = self.current
        if task is None or task.get('scope') != self.entrance_policy['scope']:
            return
        state = dict(task['checkpoint'], thread_id=agent.thread_id, turn_id=agent.turn_id,
            harness='codex', codex_node=self.config['node_id'], codex_auth_home=agent.auth_home,
            native_rollout_path=str(rollout), side_effect_started=True,
            entrance_closed_failure=proof)

        def lease_tick():
            self.client.request('/v1/task/update', {'id': task['id'], 'epoch': task['epoch']})

        saved = sessions.save(self.client, task, self.config['node_id'], 'codex', state,
                              rollout, lease_tick)
        if (not isinstance(saved, dict) or ('ok' in saved and saved['ok'] is not True)
                or saved.get('saved') is not True
                or saved.get('artifact_saved') is not True
                or saved.get('scope') != task['scope']
                or history_snapshot(rollout, agent.thread_id) != proof['history']):
            return
        self.client.request('/v1/agent/action', {'task_id': task['id'], 'epoch': task['epoch'],
            'call_id': task['id'] + ':closed-failure:' + str(task['epoch']),
            'action': 'entrance_record_failure', 'arguments': {'proof': proof}})

    def resource_reference(self):
        reference = super().resource_reference()
        reference['entrance'] = {
            'protocol': PROTOCOL, 'role_revision': ROLE_REVISION,
            'role_contract_sha256': CONTRACT_SHA256,
            'role_contract_path': str(Path(self.config['codex']['workspace']) / 'AGENTS.md'),
            'tool': 'mesh(action="entrance",arguments={action,arguments})',
            'actions': {
                'history': {'source': 'events/inbox/outbox', 'after': 0, 'limit': 50},
                'reply': {'text': 'natural owner reply', 'observed_latest_message_id':
                    'history.latest_inbound_event_id', 'reply_key': 'primary'},
                'silent': {'reason': 'private decision; not sent to owner'},
                'handoff': {'input': 'task for current Leader', 'project_id': 'optional stable project label',
                            'governance': {'difficulty': 'D1/D2/D3', 'risk': 'low/medium/high',
                                           'priority': '0-9', 'rationale': 'short rating reason',
                                           'route_id': 'optional approved route for this task'}},
                'status': {'event_id': 'original event ID'},
                'media': {'attachment_id': 'opaque staged attachment ID'}},
            'history': '分页可读全部已授权原inbox/outbox与新入口事件；不把本地归档称完整云端历史。'
                '原生wechat-personal native messages也可读取已同步双向史/原消息时间，'
                '不为读取另开poller、不重登或消费iLink游标。',
            'media': 'materialize返回私有文件引用，不等于已理解；实际阅读文件再回复。'
                '路径属于入口执行节点，不可假称别的节点已收到文件。',
            'reply': '原生final不会自动发送；显式reply/silent/handoff。'
                '原IDunknown仅status；新消息到来先刷新上下文再决定，避免跨天/错话。',
            'native_tools_intercepted': False}
        reference['claw_cli'] = {'module': 'assistant_mesh.claw_cli',
            'config_path': getattr(self, 'config_path', None), 'task_id': (self.current or {}).get('id'),
            'epoch': (self.current or {}).get('epoch'),
            'arguments': '--config CONFIG --task-id TASK --epoch EPOCH --call-id ORIGINAL_CALL COMMAND',
            'commands': ['status', 'history', 'context', 'send-status', 'send-text', 'send-media',
                         'download', 'recover-context'],
            'send_receipt': 'send-status --request-id ORIGINAL_SEND --evidence',
            'receipt_scope': '按原 ID 核对上传、出箱和传输。accepted 无法证明终端送达，未知时仅查原回执。',
            'backend': 'owner-enabled original authority; no operator bearer, new poller or local fallback',
            'same_execution_node_files': True, 'native_features_restricted': False}
        return reference

    def on_tool(self, call):
        arguments = call.get('arguments', {})
        name = call.get('tool')
        action, nested = None, None
        if name == 'mesh' and isinstance(arguments, dict) and arguments.get('action') == 'entrance':
            entry = arguments.get('arguments', {})
            if (set(arguments) - {'action', 'arguments'} or not isinstance(entry, dict)
                    or set(entry) - {'action', 'arguments'}
                    or not isinstance(entry.get('action'), str)
                    or not isinstance(entry.get('arguments', {}), dict)):
                return result({'error': 'entrance_tool_arguments_invalid'}, False)
            action, nested = entry['action'], entry.get('arguments', {})
        elif (name == 'mesh_notify' or (name == 'mesh' and isinstance(arguments, dict)
                                      and arguments.get('action') == 'notify')):
            # Keep the entrance's own legacy notify tool inside its associated
            # timeline. Other Workers and all native communication are untouched.
            action = 'reply'
            nested = arguments if name == 'mesh_notify' else arguments.get('arguments', {})
            if not isinstance(nested, dict) or set(nested) != {'text'}:
                return result({'error': 'entrance_tool_arguments_invalid'}, False)
            return result({'error': 'entrance_reply_requires_fresh_context',
                'instruction': '使用entrance history再reply，附observed_latest_message_id；不换ID重发unknown。',
                'native_tools_intercepted': False}, False)
        if action is None:
            return super().on_tool(call)
        if action == 'context' and self.current and not nested:
            return result(self.resource_reference())
        if action not in ('history', 'reply', 'silent', 'handoff', 'status', 'media') or not self.current:
            return result({'error': 'entrance_tool_action_invalid'}, False)
        if action == 'handoff':
            waiting = leader_handoff_wait(self.client)
            if waiting:
                return result({'state': 'waiting_handoff', 'reason': waiting,
                               'handoff_submitted': False}, False)
        self.tick(force=True)
        try:
            output = self.client.request('/v1/agent/action', {
                'task_id': self.current['id'], 'epoch': self.current['epoch'],
                'call_id': self.current['id'] + ':' + call['callId'],
                'action': 'entrance_' + action, 'arguments': nested})
        except (OSError, ValueError) as error:
            return self._mesh_tool_failure(error, 'entrance', True)
        return result(output)


def media_from_config(config):
    options = config.get('entrance_media')
    if options is None:
        return None
    if not isinstance(options, dict) or set(options) - {
            'root', 'media_helper_file', 'media_helper_sha256', 'ilink_sha256', 'python'}:
        raise ValueError('entrance_media_owner_configuration_invalid')
    from .entrance_media import EntranceMedia, SkillMediaDownloader
    supplied = set(options) - {'root'}
    downloader = None
    if supplied:
        required = {'media_helper_file', 'media_helper_sha256', 'ilink_sha256'}
        if not required <= supplied:
            raise ValueError('entrance_media_owner_configuration_invalid')
        # Exact constructor is checked in the sibling's independently reviewed
        # adapter; no dynamic module/class comes from a message or task payload.
        downloader = SkillMediaDownloader(options['media_helper_file'],
            options['media_helper_sha256'], options['ilink_sha256'],
            **({'python': options['python']} if 'python' in options else {}))
    return EntranceMedia(options['root'], downloader=downloader)


def serve_entrance(config, socket_path, ready=None):
    """Root's deliberate replacement of its ONE receiver; no deploy/handoff.

    Use only an independently built frozen-source candidate. Retain the exact
    legacy owner IPC/lifecycle; no account duplication, new carrier or grant.
    """
    from . import server
    from .legacy_channel_owner import LegacyChannelOwnerControl, _SERVE_LOCK
    from .legacy_fenced_receiver import _check_frozen_source
    validate_policy(config.get('entrance'))
    if (not config.get('ilink_account') or 'channel_carrier' in config
            or config.get('notification_policy', {}).get('mode', 'channel') != 'channel'
            or (ready is not None and not callable(ready))):
        raise ValueError('entrance_original_legacy_receiver_required')
    _check_frozen_source(server)
    media = media_from_config(config)
    original, control = server.Store, None
    selected = entrance_store_class(original, config['entrance'], media)
    if config.get('claw_cli') is not None:
        options = config['claw_cli']
        if (not isinstance(options, dict) or set(options) - {'enabled', 'max_bytes'}
                or type(options.get('enabled')) is not bool):
            raise ValueError('claw_cli_owner_configuration_required')
        if options['enabled']:
            from .claw_cli import claw_store_class
            from .claw_upload import uploader_from_config
            selected = claw_store_class(selected, uploader_from_config(config),
                options.get('max_bytes', 32 * 1024 * 1024), any(
                    'native.wechat.refresh' in peer.get('capabilities', []) for peer in config.get('peers', [])))
    if not _SERVE_LOCK.acquire(False):
        raise ValueError('owner_service_already_running')

    def passive(path, **options):
        options['recover_inflight'] = False
        return selected(path, **options)

    def connected(http_server, api, channel):
        if server.Store is not passive:
            raise ValueError('entrance_source_factory_changed')
        server.Store = original
        control.attach(http_server, api, channel)
        if ready:
            ready(http_server, api, channel)

    try:
        control = LegacyChannelOwnerControl(socket_path)
        server.Store = passive
        return server.serve(config, ready=connected)
    finally:
        if server.Store is passive:
            server.Store = original
        if control:
            control.close()
        _SERVE_LOCK.release()


def run_entrance_worker(config, config_path=None):
    # This leaf's EOF/start/save reasoning was audited against these actual
    # legacy implementations, not whatever future modules happen to be on PATH.
    # A future native version needs its own adaptation, never a wider host gate.
    pins = {'codex.py': 'b32e2ba28c2c06ce1b1208a023de01ddd56081c012d9b5723e1158449bff1f98',
        'worker.py': '816a8eb2f6bc5a24a22ae345b1b7b94b0dd5d0ce52f99a6658688e683ce9cbf0',
        'sessions.py': '37f5b647c5ddb11018907311bef1e60e512b0d5259d78ca188b3f93e3ecb33ec'}
    package = Path(__file__).resolve().parent
    if any(hashlib.sha256((package / name).read_bytes()).hexdigest() != expected
           for name, expected in pins.items()):
        raise ValueError('entrance_frozen_native_adapter_required')
    return EntranceWorker(config, config_path=config_path).run()


def run_managed_entrance_worker(config, config_path=None):
    """Explicit modern entry point with its own native transport contract."""
    codex = config.get('codex', {})
    if (codex.get('native_transport') != 'managed-unix'
            or codex.get('native_daemon_role') != 'entrance'
            or not codex.get('native_daemon_state_root')
            or config.get('codex_accounts')
            or config.get('pi')):
        raise ValueError('entrance_managed_original_profile_required')
    return EntranceWorker(config, config_path=config_path).run()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Opt-in continuous native Claw entrance; no installer')
    parser.add_argument('--config', required=True)
    sub = parser.add_subparsers(dest='command')
    serve = sub.add_parser('serve')
    serve.add_argument('--socket', required=True)
    sub.add_parser('worker')
    sub.add_parser('worker-managed')
    action = sub.add_parser('action')
    action.add_argument('--task-id', required=True)
    action.add_argument('--epoch', type=int, required=True)
    action.add_argument('--call-id', required=True)
    action.add_argument('--action', required=True,
        choices=('history', 'reply', 'silent', 'handoff', 'status', 'media', 'notice'))
    action.add_argument('--payload-file', required=True)
    args = parser.parse_args(argv)
    if args.command is None:
        parser.error('command required')
    try:
        config = private_json(args.config)
        if args.command == 'serve':
            serve_entrance(config, args.socket)
        elif args.command == 'worker':
            run_entrance_worker(config, config_path=args.config)
        elif args.command == 'worker-managed':
            run_managed_entrance_worker(config, config_path=args.config)
        else:
            client = Client(config)
            if args.action == 'handoff':
                waiting = leader_handoff_wait(client)
                if waiting:
                    print(json.dumps({'state': 'waiting_handoff', 'reason': waiting, 'handoff_submitted': False}))
                    return 1
            output = client.request('/v1/agent/action', {
                'task_id': args.task_id, 'epoch': args.epoch, 'call_id': args.call_id,
                'action': 'entrance_' + args.action, 'arguments': private_json(args.payload_file)})
            print(json.dumps(output, ensure_ascii=False))
    except Exception:
        # No private paths/account/errors accidentally enter daemon/owner logs.
        print(json.dumps({'ok': False, 'error': 'entrance_operation_unconfirmed',
            'automatic_retry': False, 'native_tools_intercepted': False}), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
