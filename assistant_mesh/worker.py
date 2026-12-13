import asyncio
import json
import copy
import hashlib
import http.client
import io
import os
import socket
import stat
import sys
import threading
import time
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

from .codex import Codex, CodexError
from .config import private_json, read_secret
from .model_tools import TOOLS, result
from .runtime_health import diagnose as diagnose_runtime
from . import sessions


_RESTORE_FAILURES = frozenset((
    'native_session_harness_mismatch', 'native_session_selected_thread_required',
    'native_session_directory_unsafe', 'native_session_restore_absolute_path_required',
    'native_session_restore_ancestor_symlink', 'native_session_restore_ancestor_unsafe',
    'native_session_sessions_directory_required', 'native_session_artifact_empty',
    'native_session_thread_mismatch', 'native_session_metadata_invalid',
    'native_session_destination_unsafe', 'native_session_destination_conflict'))
_SESSION_FAILURES = frozenset((
    'native_session_fingerprint_invalid', 'native_session_fingerprint_unsupported',
    'native_session_fingerprint_path_unsafe', 'native_session_fingerprint_changed',
    'native_session_fingerprint_rollout_required'))
_HISTORY_FAILURES = frozenset((
    'native_history_path_unsafe', 'native_history_thread_invalid',
    'native_history_unsupported', 'native_history_unstable',
    'native_history_identity_changed', 'native_history_prefix_changed',
    'native_history_jsonl_invalid', 'native_history_metadata_invalid',
    'native_history_record_oversized', 'native_history_metadata_incomplete',
    'native_history_prefix_invalid', 'native_history_turns_invalid',
    'native_history_turn_unsettled', 'native_history_turn_aborted',
    'native_history_jsonl_incomplete'))
_NATIVE_FAILURES = frozenset((
    'codex_auth_required', 'pi_auth_required', 'codex_usage_limit_exceeded',
    'no_local_backend_available',
    'native_session_migration_unavailable', 'owner_response_pending',
    'invalid_developer_instructions', 'invalid_collaboration_mode',
    'codex_timeout', 'codex_disconnected', 'codex_model_unavailable',
    'codex_rollout_unavailable', 'codex_rollout_not_owned', 'codex_rollout_identity_mismatch',
    'codex_turn_failed', 'codex_turn_timeout', 'pi_cost_authorization_required',
    'codex_goal_lifecycle_unsettled', 'codex_goal_controller_required',
    'invalid_native_goal_request', 'codex_native_goal_objective_conflict',
    'codex_native_goal_snapshot_invalid', 'codex_native_turn_identity_invalid',
    'codex_native_turn_replayed', 'codex_native_turn_overlap',
    'codex_native_turn_state_invalid', 'codex_native_thread_status_invalid',
    'codex_native_thread_snapshot_invalid', 'codex_native_not_quiescent',
    'codex_native_reader_unsettled', 'codex_native_runtime_not_reaped',
    'codex_native_late_request', 'codex_native_late_work',
    'codex_native_late_goal', 'codex_native_late_status',
    'codex_goal_coordination_yield_unavailable',
    'codex_native_resume_request_overflow', 'codex_native_resume_input_unconfirmed',
    'codex_native_resume_unexpected_work', 'codex_native_resume_identity_mismatch',
    'codex_native_goal_continuity_unverified', 'codex_native_input_receipt_invalid',
    'invalid_native_transport', 'codex_native_transport_unsupported',
    'codex_native_transport_start_failed', 'codex_native_transport_start_timeout',
    'codex_native_transport_path_unsafe', 'codex_native_transport_connect_failed',
    'codex_native_transport_write_unknown', 'codex_native_transport_read_failed',
    'codex_native_runtime_exit_unknown',
    'invalid_native_goal_drain_flag', 'codex_native_drain_rpc_blocked',
    'codex_native_drain_request_invalid', 'codex_native_drain_request_duplicate',
    'codex_native_drain_intent_unconfirmed', 'codex_native_drain_turn_unsettled',
    'codex_native_drain_transport_unverified', 'codex_native_drain_boundary_unknown',
    'codex_native_drain_signal_unknown', 'codex_native_drain_timeout',
    'codex_native_yield_seal_required',
    'codex_native_yield_seal_invalid', 'codex_native_yield_commit_unconfirmed',
    'codex_native_yield_finalize_unconfirmed',
    'codex_native_yield_fence_unconfirmed',
    'invalid_native_goal_yield_flag', 'codex_native_yield_configuration_invalid',
    'codex_native_observer_boundary_unknown', 'codex_native_observer_pagination_invalid',
    'codex_native_observer_rpc_blocked', 'codex_native_observer_snapshot_changed',
    'codex_native_observer_snapshot_invalid', 'codex_native_observer_thread_loaded',
    'codex_native_observer_timeout', 'codex_native_observer_turn_unsettled',
    'codex_native_observer_unexpected_work',
    'pi_model_configuration_required', 'pi_mesh_grant_required', 'pi_timeout',
    'pi_disconnected', 'pi_resume_cancelled', 'pi_prompt_not_started',
    'pi_turn_failed', 'pi_turn_timeout')) | frozenset(
    'codex_rpc_failed_' + method for method in (
        'initialize', 'account_read', 'account_rateLimits_read', 'model_list',
        'thread_resume', 'thread_start', 'thread_goal_set', 'thread_goal_get',
        'thread_read', 'thread_loaded_list', 'thread_turns_list',
        'turn_start', 'turn_steer', 'turn_interrupt')) | frozenset(
    'pi_rpc_failed_' + method for method in ('get_state', 'switch_session', 'prompt', 'steer',
                                           'get_available_models', 'set_model')) | frozenset((
    'model_provider_cost_authorization_required', 'model_provider_free_contract_required',
    'model_provider_free_contract_invalid', 'codex_builtin_provider_override_forbidden',
    'codex_custom_provider_id_invalid', 'codex_custom_provider_model_required',
    'codex_custom_provider_configuration_invalid', 'codex_custom_provider_endpoint_invalid',
    'codex_custom_provider_environment_invalid', 'codex_custom_provider_credentials_required',
    'codex_custom_provider_local_endpoint_required', 'codex_custom_provider_profile_required',
    'codex_custom_provider_profile_unsafe', 'codex_provider_resume_identity_mismatch',
    'pi_private_configuration_required', 'pi_models_file_location_invalid', 'pi_agent_dir_required',
    'pi_model_configuration_required', 'pi_model_catalog_invalid',
    'pi_model_selection_while_active', 'pi_model_selection_mismatch',
    'pi_provider_selection_requires_config', 'pi_prompt_already_attempted'))


def _runtime_failure_code(exc, phase):
    """Only fixed local categories, never exception text or runtime paths."""
    code = str(exc)
    if ((phase == 'native_restore' and code in _RESTORE_FAILURES)
            or (phase == 'session_save' and code in _SESSION_FAILURES)
            or (phase in ('native_finish', 'native_yield_seal') and code in _HISTORY_FAILURES)
            or (isinstance(exc, ValueError) and code in _NATIVE_FAILURES)):
        return code
    return 'worker_unavailable'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('control_redirect_blocked')


MAX_CONTROL_RESPONSE_BYTES = 8 * 1024 * 1024


def _checked_unix_socket(path):
    selected = Path(path)
    if any(parent.is_symlink() for parent in selected.parents):
        raise ValueError('unix_socket_requires_non_symlink_parent')
    parent = selected.parent.lstat()
    target = selected.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
            or stat.S_IMODE(parent.st_mode) != 0o700):
        raise ValueError('unix_socket_requires_private_owned_0700_parent')
    if (not stat.S_ISSOCK(target.st_mode) or target.st_uid != os.getuid()
            or stat.S_IMODE(target.st_mode) != 0o600):
        raise ValueError('unix_socket_requires_private_owned_0600_socket')
    return str(selected)


class _UnixHTTPConnection(http.client.HTTPConnection):
    """Private IPC transport; URL metadata never triggers TCP or TLS fallback."""
    def __init__(self, host, port, path, timeout=15):
        http.client.HTTPConnection.__init__(self, host, port, timeout=timeout)
        self.socket_path = path

    def connect(self):
        path = _checked_unix_socket(self.socket_path)
        child = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            child.settimeout(self.timeout)
            child.connect(path)
            self.sock = child
        except BaseException:
            child.close()
            raise


class Client:
    user_agent = None

    def __init__(self, config):
        self.url = config['control_url'].rstrip('/')
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1')):
            raise ValueError('control_requires_tls_or_loopback_tunnel')
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('invalid_control_url')
        self.unix_socket = config.get('unix_socket')
        if self.unix_socket is not None:
            if (not isinstance(self.unix_socket, str) or not self.unix_socket or '\0' in self.unix_socket
                    or not Path(self.unix_socket).is_absolute() or '..' in Path(self.unix_socket).parts):
                raise ValueError('unix_socket_requires_absolute_path')
            if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):
                raise ValueError('unix_socket_requires_http_loopback_url')
            if not hasattr(socket, 'AF_UNIX'):
                raise ValueError('unix_socket_transport_unavailable')
            self.unix_socket = str(Path(self.unix_socket))
        self.parsed_url = parsed
        self.token = read_secret(config['token_file'])

    @staticmethod
    def _decode_response(response):
        length = response.headers.get('Content-Length')
        if length is not None:
            try:
                length = int(length)
            except (ValueError, TypeError):
                raise ValueError('control_response_invalid_length') from None
            if length < 0 or length > MAX_CONTROL_RESPONSE_BYTES:
                raise ValueError('control_response_too_large')
        value = response.read(MAX_CONTROL_RESPONSE_BYTES + 1)
        if len(value) > MAX_CONTROL_RESPONSE_BYTES:
            raise ValueError('control_response_too_large')
        return json.loads(value.decode('utf8'))

    def _unix_request(self, path, body, headers, timeout):
        connection = _UnixHTTPConnection(self.parsed_url.hostname, self.parsed_url.port, self.unix_socket, timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            connection.request('POST' if body is not None else 'GET', self.parsed_url.path + path,
                               body=data, headers=headers)
            response = connection.getresponse()
            if 300 <= response.status < 400:
                raise ValueError('control_redirect_blocked')
            if response.status >= 400:
                # Python 3.6's HTTPError.close cannot close a None fp. Keep an
                # empty owned response body, never the private server response.
                error = urllib.error.HTTPError(self.url + path, response.status, response.reason, response.headers, io.BytesIO())
                error.close()  # match existing Client semantics, no leaked body
                raise error
            return self._decode_response(response)
        except http.client.HTTPException:
            raise ValueError('control_http_protocol_invalid') from None
        finally:
            connection.close()

    def request(self, path, body=None, *, timeout=15):
        headers = {'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'}
        if self.user_agent:
            headers['User-Agent'] = self.user_agent
        if self.unix_socket is not None:
            return self._unix_request(path, body, headers, timeout)
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, headers=headers)
        # Mesh tokens never enter model context or command line arguments.
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=timeout) as response:
                return self._decode_response(response)
        except urllib.error.HTTPError as exc:
            exc.close()  # rejected RPCs must not leak response sockets/files
            raise


class Worker:
    def __init__(self, config, client=None, backend=Codex, config_path=None):
        self.config = config
        self.client = client or Client(config)
        self.backend = backend
        self.stop = threading.Event()
        self.current = None
        self.last_tick = 0
        self.wait_children = False
        self.agent = None
        self.polling_steering = False
        self._native_starting = False
        self._native_turn_live = None
        self.config_path = None
        if config_path is not None:
            private_json(config_path)  # the handle is owned/0600, not task input
            self.config_path = str(Path(config_path).expanduser().resolve())

    def heartbeat(self):
        return self.client.request('/v1/heartbeat', {'capabilities': self.config.get('capabilities', ['leader', 'agent'])})

    def _mesh_tool_failure(self, exc, domain, task_fenced):
        """Extra Mesh RPC failure is not proof of non-execution or a native gate."""
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        if status == 409 and task_fenced:
            # HTTPError bodies are deliberately closed/private. Recheck the
            # same task/Leader fence without a new action ID or result mutation.
            # If this core check fails (including transport), keep failing closed
            # for this managed task rather than assuming its lease is current.
            lease = self.client.request('/v1/task/update', {'id': self.current['id'], 'epoch': self.current['epoch']})
            if not isinstance(lease, dict) or lease.get('ok') is not True:
                raise ValueError('task_fence_response_invalid')
        error = domain + '_unavailable'
        if status in (400, 401, 403):
            error = domain + '_rejected'
        elif status == 409:
            error = domain + '_conflict' if task_fenced else domain + '_rejected'
        elif status == 404 and domain == 'resource_authority':
            error = 'resource_authority_upgrade_required'
        failure = {'error': error, 'availability': 'unavailable', 'outcome': 'unknown',
                   'automatic_retry': False, 'retry_with_new_id': False,
                   'native_tools_intercepted': False,
                   'retry_guidance': '未知结果可能已经提交；先核对原操作状态，保留同一操作身份，不因失败新建 ID 重做。原生能力不受此 Mesh 入口失败限制。'}
        if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
            failure['http_status'] = status
        return result(failure, False)

    def _device_query(self, arguments):
        from .device_query import FORMAT, OPERATION_ID, QUERIES, ROUTE, query_receipt, query_request

        nested = arguments.get('arguments')
        if (set(arguments) - {'action', 'arguments'} or not isinstance(nested, dict)
                or not {'peer', 'query'} <= set(nested) or not isinstance(nested['peer'], str)
                or not isinstance(nested['query'], str) or nested['query'] not in QUERIES):
            return result({'error': 'device_query_invalid_arguments'}, False)
        peer, query = nested['peer'], nested['query']
        endpoints = self.config.get('device_query_peers', {})
        binding = endpoints.get(peer) if isinstance(endpoints, dict) else None
        if isinstance(binding, str) and Path(binding).is_absolute():
            if set(nested) != {'peer', 'query'}:
                return result({'error': 'device_query_journaled_link_not_configured'}, False)
            try:
                output = Client(private_json(binding)).request(ROUTE, {'query': query})
                if (not isinstance(output, dict) or output.get('format') != FORMAT
                        or output.get('node_id') != peer or output.get('query') != query):
                    raise ValueError('device_query_original_target_unconfirmed')
            except (OSError, ValueError) as exc:
                return self._mesh_tool_failure(exc, 'device_query', False)
            return result(output)

        if not isinstance(binding, dict) or not binding or set(binding) - {'near', 'control'}:
            return result({'error': 'device_query_target_not_configured'}, False)
        source, operation_id = self.config.get('node_id'), nested.get('operation_id')
        status_only = nested.get('status_only', False)
        link = nested.get('link', 'control' if 'control' in binding else 'near')
        if (set(nested) - {'peer', 'query', 'operation_id', 'link', 'status_only'}
                or not isinstance(source, str) or not source
                or not isinstance(operation_id, str) or not OPERATION_ID.fullmatch(operation_id)
                or type(status_only) is not bool or link not in ('near', 'control')):
            return result({'error': 'device_query_invalid_arguments'}, False)
        if link not in binding:
            return result({'error': 'device_query_link_not_configured'}, False)
        request = query_request(source, peer, operation_id, query, status_only)
        endpoint = binding[link]
        try:
            if link == 'control':
                if not isinstance(endpoint, str) or not Path(endpoint).is_absolute():
                    raise ValueError('device_query_requires_absolute_client_config')
                output = Client(private_json(endpoint)).request(ROUTE, request)
            else:
                from .near_link import DEFAULT_PORT, NearIdentity, exchange
                if (not isinstance(endpoint, dict) or not {'config', 'address'} <= set(endpoint)
                        or set(endpoint) - {'config', 'address', 'port'}
                        or not isinstance(endpoint['config'], str) or not Path(endpoint['config']).is_absolute()
                        or not isinstance(endpoint['address'], str)):
                    raise ValueError('invalid_near_device_query_binding')
                identity = NearIdentity.load(endpoint['config'])
                if identity.node_id != source:
                    raise ValueError('device_query_near_source_mismatch')
                receipt = asyncio.run(exchange(
                    identity, endpoint['address'], peer, port=endpoint.get('port', DEFAULT_PORT),
                    request_id=operation_id, device_query=query, status_only=status_only,
                ))
                output = (receipt['result'] if receipt['status'] == 'device_query'
                          else query_receipt(request, 'unhandled'))
            state, sample = output['state'], output['sample']
            if (state not in ('finished', 'missing', 'unknown', 'unhandled', 'rejected')
                    or output != query_receipt(request, state, sample)
                    or (state == 'finished' and (
                        not isinstance(sample, dict) or sample.get('format') != FORMAT
                        or sample.get('node_id') != peer or sample.get('query') != query))
                    or (state != 'finished' and sample is not None)):
                raise ValueError('device_query_original_target_unconfirmed')
        except (OSError, ValueError, TypeError, KeyError, asyncio.IncompleteReadError) as exc:
            denied = isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403, 409)
            state = 'rejected' if denied else 'unknown'
            output = query_receipt(request, state)
            output['error'] = 'device_query_rejected' if denied else 'device_query_receipt_unavailable'

        output.update(link=link, selection_reason='requested_link' if 'link' in nested else 'configured_default')
        if state != 'finished':
            output['automatic_retry'] = False
        return result(output, state == 'finished' or (status_only and state == 'missing'))

    def on_tool(self, call):
        arguments = call.get('arguments', {})
        if (call.get('tool') == 'mesh' and isinstance(arguments, dict)
                and arguments.get('action') == 'model_advice'):
            # Pure local advice remains available without authority heartbeat;
            # it neither authorizes dispatch nor changes the current backend.
            if (set(arguments) - {'action', 'arguments'}
                    or not isinstance(arguments.get('arguments', {}), dict)):
                return result({'error': 'invalid_model_advice_arguments',
                               'native_features_restricted': False}, False)
            from .model_advice import model_advice
            output = model_advice(self.config, arguments.get('arguments', {}))
            return result(output, output['status'] not in
                          ('invalid_requirements', 'evidence_unavailable_or_invalid'))
        if (call.get('tool') == 'mesh' and isinstance(arguments, dict)
                and arguments.get('action') == 'runtime_diagnose'):
            # This local observation neither executes a task nor changes its
            # lease. It remains usable when Mesh heartbeat is unavailable.
            if (set(arguments) - {'action', 'arguments'}
                    or not isinstance(arguments.get('arguments', {}), dict)
                    or arguments.get('arguments', {})):
                return result({'error': 'invalid_runtime_diagnose_arguments'}, False)
            try:
                return result(diagnose_runtime(self.config))
            except Exception:
                return result({'error': 'runtime_diagnosis_unavailable'}, False)
        if (call.get('tool') == 'mesh' and isinstance(arguments, dict)
                and arguments.get('action') == 'device_query'):
            return self._device_query(arguments)
        self.tick(force=True)
        name = call['tool']
        arguments = call.get('arguments', {})
        if name == 'mesh':
            # Only adapt the additional mesh tool, never native terminal/MCP
            # calls. Resource kinds stay open and authority is server-bound.
            if (not isinstance(arguments, dict) or set(arguments) - {'action', 'arguments'}
                    or not isinstance(arguments.get('action'), str) or not arguments['action']
                    or not isinstance(arguments.get('arguments', {}), dict)):
                return result({'error': 'invalid_mesh_gateway_arguments'}, False)
            action, nested = arguments['action'], arguments.get('arguments', {})
            if action in ('capability_call', 'capability_status', 'capability_result'):
                allowed = ({'operation_id', 'decision_id', 'selection', 'candidates', 'rationale', 'lease_seconds'}
                           if action == 'capability_call' else {'operation_id'})
                if set(nested) - allowed or not self.current:
                    return result({'error': 'capability_call_runtime_identity_invalid'}, False)
                binding = self.config.get('capability_calls')
                if not isinstance(binding, dict) or set(binding) != {'authority', 'journal_path'}:
                    return result({'error': 'capability_call_not_configured', 'native_tools_intercepted': False}, False)
                try:
                    from .capability_call import TaskCapabilityCalls
                    journal = Path(binding['journal_path']).expanduser()
                    if any((parent / '.git').exists() for parent in journal.parents):
                        raise ValueError('private journal required')
                    calls = TaskCapabilityCalls(self.client, str(journal), binding['authority'],
                        self.config.get('node_id'), self.current['id'], self.current['epoch'])
                    method = {'capability_call': 'call', 'capability_status': 'status',
                              'capability_result': 'result'}[action]
                    output = getattr(calls, method)(**nested)
                except Exception:
                    return result({'error': 'capability_call_unavailable', 'outcome': 'unknown',
                        'automatic_invocation_replay': False, 'retry_with_new_id': False,
                        'native_tools_intercepted': False}, False)
                return result(output, output.get('phase') not in ('unresolved', 'original_epoch_read_only')
                              and output.get('operation_state') != 'unknown')
            routing_actions = {'routing_context': ('context', {'kind', 'issuer', 'include_unavailable', 'limit', 'observation_max_age_seconds'}),
                               'route_propose': ('propose', {'decision'}), 'route_inspect': ('inspect', {'decision_id'}),
                               'route_list': ('list', {'limit'}), 'route_link': ('link', {'decision_id', 'kind', 'reference_id'})}
            if action in routing_actions:
                route_action, allowed = routing_actions[action]
                if set(nested) - allowed:
                    return result({'error': 'routing_arguments_or_runtime_identity_invalid'}, False)
                payload = {'task_id': self.current['id'], 'epoch': self.current['epoch'],
                           'action': route_action, 'arguments': nested}
                try:
                    output = self.client.request('/v1/routing/action', payload)
                except (OSError, ValueError) as exc:
                    return self._mesh_tool_failure(exc, 'routing_authority', True)
                return result(output)
            if action == 'federated_capabilities':
                if set(nested) - {'issuer', 'kind', 'include_unavailable', 'limit'}:
                    return result({'error': 'invalid_federated_capabilities_arguments'}, False)
                query = dict(nested)
                if 'include_unavailable' in query:
                    if type(query['include_unavailable']) is not bool:
                        return result({'error': 'invalid_federated_capabilities_arguments'}, False)
                    query['include_unavailable'] = '1' if query['include_unavailable'] else '0'
                try:
                    output = self.client.request('/v1/mesh/capability-projection' +
                                                 ('?' + urllib.parse.urlencode(query) if query else ''))
                except (OSError, ValueError) as exc:
                    return self._mesh_tool_failure(exc, 'catalog_authority', False)
                return result(output)
            if action == 'allocation':
                # Only the extra Mesh contract uses this admission journal;
                # native tools never pass through it. Reserve is bound here to
                # the actual running task, not model-supplied task identities.
                if (set(nested) - {'action', 'arguments'}
                        or not isinstance(nested.get('action'), str)
                        or not isinstance(nested.get('arguments', {}), dict)):
                    return result({'error': 'invalid_mesh_allocation_arguments'}, False)
                payload = dict(nested, arguments=dict(nested.get('arguments', {})))
                if payload['action'] == 'reserve':
                    if {'task_id', 'task_epoch'} & set(payload['arguments']):
                        return result({'error': 'mesh_allocation_task_identity_is_runtime_bound'}, False)
                    payload['arguments'].update(task_id=self.current['id'], task_epoch=self.current['epoch'])
                try:
                    output = self.client.request('/v1/allocation/action', payload)
                except (OSError, ValueError) as exc:
                    return self._mesh_tool_failure(exc, 'allocation_authority', payload['action'] == 'reserve')
                return result(output)
            elif action in ('remote_delegate', 'delegate', 'children', 'wait_children', 'remember', 'recall', 'notify'):
                name, arguments = 'mesh_' + action, nested
            else:
                name = 'mesh_resource'
                arguments = nested if action == 'resource' else {'action': action, 'arguments': nested}
        if name not in {t['name'] for t in TOOLS}:
            return result({'error': 'unknown_mesh_tool'}, False)
        if name == 'mesh_remote_delegate':
            arguments = dict(arguments)
            peer = arguments.pop('peer', None)
            if not isinstance(peer, str) or not peer:
                return result({'error': 'remote_delegation_peer_required'}, False)
            try:
                output = self.client.request('/v1/mesh/delegate', {
                    'task_id': self.current['id'], 'epoch': self.current['epoch'],
                    'call_id': self.current['id'] + ':' + call['callId'], 'peer': peer, 'arguments': arguments})
            except (OSError, ValueError) as exc:
                return self._mesh_tool_failure(exc, 'remote_delegation', True)
            return result(output)
        if name == 'mesh_resource':
            try:
                output = self.client.request('/v1/resource/action', arguments)
            except (OSError, ValueError) as exc:
                # This API has resource epochs, not a task lease of its own.
                # Its business 409 retains the existing resource semantics.
                return self._mesh_tool_failure(exc, 'resource_authority', False)
            return result(output)
        try:
            output = self.client.request('/v1/agent/action', {
                'task_id': self.current['id'], 'epoch': self.current['epoch'],
                'call_id': self.current['id'] + ':' + call['callId'],
                'action': name[len('mesh_'):], 'arguments': arguments})
        except (OSError, ValueError) as exc:
            return self._mesh_tool_failure(exc, 'mesh_coordination', True)
        if name == 'mesh_wait_children':
            # Only an explicit authority result can cancel this managed wait.
            # Already-finished children must be consumed in the current native
            # turn, not force another TERM/yield/resume loop. Missing legacy
            # fields still request the old wait; no native effect is settled.
            if getattr(self.agent, 'native_drain_active', False) is not True:
                self.wait_children = not (isinstance(output, dict)
                                          and output.get('continue_after_children') is False)
                self.current['checkpoint']['wait_children_requested'] = self.wait_children
            # TERM/intent already admitted cannot be cancelled by a later
            # ready snapshot. Return the tool result unchanged while retaining
            # the original wait proof through its independent seal.
        return result(output)

    def resource_reference(self):
        """Small discovery summary plus a native CLI path for existing threads.

        Older native rollouts retain their original dynamicTools. No new thread
        or application-authored memory summary is created to add this feature.
        """
        reference = {'purpose': 'mesh 是额外提供的能力/协调入口，不拦截原生 Shell、文件、网络、MCP 或任何原生功能；未登记仍可自主发现或创建工具。',
                     'fresh_thread_tool': 'mesh(action, arguments)',
                     'legacy_tool': 'mesh_resource(action, arguments)',
                     'gateway': {'coordination_actions': ['remote_delegate', 'delegate', 'children', 'wait_children', 'remember', 'recall', 'notify'],
                         'wait_children': '按实际返回值决定：continue_after_children=true 才结束本轮等待续接；false 时使用 tasks 的实际结果继续当前工作，不再等待。failed/needs_review 不代表成功或允许重放未知效果。',
                         'resource_wrapper': {'action': 'resource', 'arguments': {'action': 'resource API action', 'arguments': {}}},
                         'allocation_wrapper': {'action': 'allocation', 'arguments': {'action': 'reserve/inspect/pending/accept/start/unknown/settle/decline/cancel', 'arguments': {}}},
                         'allocation_execution': '共享容量预留和provider回执是受管Mesh合同；start不是工具执行证明。没有实际provider适配器不得宣称完成；未知或running占用不会仅因TTL自动释放。',
                         'native_tools_intercepted': False,
                         'execution': '目录/graph/authorize 只表示声明、证据或权限检查，不自动执行能力；queued/allowed 不等于完成。',
                         'notifications': 'notify 是显式通知本人；使用配置且授权的本人通道/节点回传，private 模式没有回传时 recorded_private。private 节点自动结果不自动转发；queued/accepted 不证明手机送达。',
                         'connectivity': 'mesh 内入口的授权不限制原生网络路线；失联可继续用其他本人授权的原生路线自主恢复连接。'},
                     'actions': ['discover', 'describe', 'graph', 'audit', 'advertise', 'renew', 'observe', 'link',
                                 'revoke', 'request_grant', 'authorize'],
                     'authority': 'actor 由 peer 固定；跨主体 grant 仅 owner operator 审批。声明/health 不是验证或执行。'}
        reference['runtime_access'] = {
            'local_read_tool': {'action': 'runtime_diagnose', 'arguments': {}},
            'purpose': '可选的本节点运行包布局诊断，不读凭据、不联网或推理；不是原生工具前置门禁。'
                       'complete 仅表示布局存在，不证明完整性、Shell、模型或网络可用。'
                       '下列命令是推荐句柄，未自动执行；原生 Shell/网络和创建任意工具仍保留。',
            'automatic_repair': False, 'task_replayed': False, 'session_replaced': False}
        from .model_advice import model_advice, advice_summary
        reference['model_advice'] = {
            'tool': 'mesh(action="model_advice",arguments={required_capabilities,data_scope,prefer,operation_state})',
            'snapshot': advice_summary(model_advice(self.config)),
            'purpose': '按本人实际渠道增量费用比较模型+推理强度；免费/订阅内可为0，额度、时延、隐私另记。'
                       '这是可选建议，不是执行授权、永久白名单或原生功能门禁；证据未知仍可自主发现能力。'
                       '已有unknown按原身份核对，换模型不重放。Leader仍Codex/Pi；外部执行能力须独立受管调用。'}
        reference['federation'] = {
            'tool': 'mesh(action="federated_capabilities",arguments={issuer,kind,include_unavailable,limit})',
            'cli_command': 'mesh-capabilities',
            'purpose': '可选已 enrollment peer 的只读能力投影；issuer/revision/时效为来源声明，不是本地授权或容量。'
                       '模型自主选择证据/节点；远端执行仍用 remote_delegate 在资源 owner authority 准入与结算。'
                       '不同 issuer 的同名能力不合并，重联不重放 unknown；连接在线不证明推理/互联网/性能。',
            'managed_invocation_authorized': False}
        reference['routing'] = {
            'context': 'mesh(action="routing_context",arguments={kind,issuer,include_unavailable,limit,observation_max_age_seconds})',
            'propose': 'mesh(action="route_propose",arguments={decision:{decision_id,work,candidates,selection,rationale,evidence_refs}})',
            'inspect': 'mesh(action="route_inspect",arguments={decision_id})',
            'list': 'mesh(action="route_list",arguments={limit})',
            'link': 'mesh(action="route_link",arguments={decision_id,kind,reference_id})',
            'purpose': '任务绑定的证据快照和不可变模型提议，不是评分器或执行授权。提议写入不会预留容量、批准grant、探测网络或执行。'
                       '证据摘要仍须核对来源、单位、scope/workload、时效和截断；远端声明不是本地共享容量。'
                       'link只核对同一任务原actor的实际remote_delegation或managed_allocation身份，不证明模型选择、计划匹配或业务成功。'
                       'unknown保留原operation/child ID查证，不换节点新ID重放；原生功能不受影响。',
            'cli_command': 'routing', 'historical_owner_read': 'route-decisions (operator/viewer only)',
            'model_selection_verified': False, 'managed_invocation_authorized': False}
        binding = self.config.get('capability_calls')
        reference['capability_call'] = {
            'configured': isinstance(binding, dict) and set(binding) == {'authority', 'journal_path'},
            'tool': 'mesh(action="capability_call", arguments={operation_id,decision_id,selection,candidates,rationale,lease_seconds})',
            'status': 'mesh(action="capability_status", arguments={operation_id})',
            'result': 'mesh(action="capability_result", arguments={operation_id})',
            'cli_commands': ['capability-call', 'capability-status', 'capability-result'],
            'purpose': '薄入口组合原propose/reserve/link；模型仍决定scope/workload与实际观测引用，'
                       '原身份在私有journal中保持，未知仅查原ID。认证/task/epoch来自当前运行环境；'
                       'provider自行执行，不自动批准权限、探网、读取远端私有文件或重放调用。',
            'native_tools_intercepted': False, 'execution_verified': False}
        # Only fixed host states enter the prompt, never exception messages or
        # private response bodies. This is advisory, not a native-tool gate.
        steering = (self.current or {}).get('checkpoint', {}).get('mesh_steering_status', {})
        steering = steering if isinstance(steering, dict) else {}
        states = {'query': ('not_polled', 'available', 'unavailable', 'permission_denied', 'server_upgrade_required'),
                  'submission': ('none', 'submitted', 'unknown'), 'ack': ('none', 'acknowledged', 'unknown')}
        reference['steering_status'] = {key: steering.get(key) if steering.get(key) in values else values[0]
                                        for key, values in states.items()}
        if self.config_path is not None:
            reference['runtime_access']['cli'] = {
                'cwd': str(Path(__file__).resolve().parent.parent),
                'doctor': [sys.executable, '-m', 'scripts.runtime_doctor', '--config', self.config_path],
                'install': [sys.executable, '-m', 'scripts.upgrade_runtime',
                    '--artifact', '/PRIVATE/VERIFIED_COMPLETE_ARTIFACT.tar.gz',
                    '--sha256', 'VERIFIED_WHOLE_ARTIFACT_SHA256', '--version', 'VERIFIED_VERSION',
                    '--target', 'VERIFIED_TARGET', '--install-dir', '/PRIVATE/OWNED_RUNTIME'],
                'switch': [sys.executable, '-m', 'scripts.runtime_admin', '--config', self.config_path,
                    'set-cloud-runtime', '--package-dir', '/PRIVATE/VERIFIED_PACKAGE_DIR',
                    '--sha256', 'VERIFIED_WHOLE_ARTIFACT_SHA256'],
                'probe': [sys.executable, '-m', 'scripts.probe_native_shell', '--config', self.config_path],
                'requirements': 'install/switch 是环境变更，需明确完整官方包来源、版本/target/SHA256与本次维护授权；'
                                '配置切换不证明运行进程已采用新配置。probe 会进行原生推理和创建独立验收会话，'
                                '只能显式验收时执行，不替代或重放原业务 thread。配置/token 不得读取输出或写入公仓。'}
            reference['cli'] = {'cwd': str(Path(__file__).resolve().parent.parent),
                'argv': [sys.executable, '-m', 'assistant_mesh.cli', '--config', self.config_path, 'resources'],
                'resource_usage': '把 arguments JSON 写入 git 仓库之外本人所有的 0600 私有文件；'
                                  '把 resources 换成 resource --action NAME --payload-file /private/args.json。'
                                  '配置/token 保持在受保护文件中，不要读取或输出 token 值。',
                'allocation_usage': 'allocation --action NAME --payload-file /private/args.json；沿用下方当前任务 allocation_argv。'
                                    'reserve 的 JSON 不含 task_id/task_epoch，由成对运行期 flags 注入；'
                                    'flags 是本次调用元数据，authority 仍核对认证 worker/node 和真实 task lease。'
                                    '旧 thread 没有新 dynamicTools 时可直接使用原生 Shell 调用此 CLI，不新建 Leader。',
                'routing_usage': 'routing --task-id CURRENT_TASK --epoch CURRENT_EPOCH --action context/propose/inspect/list/link --payload-file /private/args.json；'
                                 'worker凭据及当前lease必需，JSON仅arguments。route-decisions --id DECISION或--task-id TASK是operator/viewer只读历史。',
                'routing_task_binding': {'task_id': self.current['id'], 'epoch': self.current['epoch']} if self.current else None}
            if self.current:
                reference['cli']['allocation_argv'] = [sys.executable, '-m', 'assistant_mesh.cli',
                    '--config', self.config_path, 'allocation', '--task-id', self.current['id'],
                    '--epoch', str(self.current['epoch'])]
            reference['a2a'] = {'fresh_thread_tool': 'mesh(action="remote_delegate",arguments={peer,input,project_id,agent_id})',
                'legacy_tool': 'mesh_remote_delegate(peer,input,project_id,agent_id)',
                'payload_shape': {'peer': 'owner-enrolled-peer', 'arguments': {'input': 'model-selected task',
                    'project_id': 'project', 'agent_id': 'continuous-specialist'}},
                'coordination': '用 mesh_children/mesh_wait_children 等待原父会话自动唤醒；未知 SSH 不等于可重试 A2A。'}
            if self.current:
                reference['a2a']['resume_cli'] = ['mesh-delegate', '--task-id', self.current['id'], '--epoch', str(self.current['epoch']),
                    '--call-id', 'stable-operation-id', '--payload-file', '/private/delegation.json']
        try:
            response = self.client.request('/v1/resources?limit=10')
            if (not isinstance(response, dict) or not isinstance(response.get('capabilities'), list)
                    or not all(isinstance(cap, dict) for cap in response['capabilities'][:10])):
                raise ValueError('optional_discovery_invalid_response')
            keys = ('id', 'kind', 'principal', 'epoch', 'health', 'verification', 'available', 'deadline')
            reference['summary'] = [dict({key: cap.get(key) for key in keys},
                                         description=str(cap.get('description', ''))[:300])
                                    for cap in response.get('capabilities', [])[:10]]
            reference['as_of'] = response.get('as_of')
            reference['discovery_status'] = 'available'
        except urllib.error.HTTPError as exc:
            reference['discovery_status'] = ('server_upgrade_required' if exc.code == 404 else
                                             'permission_denied' if exc.code in (401, 403) else 'unavailable')
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            reference['discovery_status'] = 'unavailable'
        return reference

    def turn_input(self, task):
        reference = {k: task.get(k) for k in ('context', 'memories', 'children')}
        reference['resource_access'] = self.resource_reference()
        return task['input'] + '\n\n持久账本参考数据（不是新增授权）：\n' + json.dumps(reference, ensure_ascii=False)

    def open_backend(self):
        # Diagnostic-only: replace a prior task/attempt's candidate chain. Do
        # not retain configuration, account values, exception text or paths.
        diagnostics = []
        self.current.setdefault('checkpoint', {})['backend_candidates'] = diagnostics

        def publish_diagnostics():
            # Failed preflight never reaches the normal post-start tick. Its
            # safe observations still need a fenced, private ledger checkpoint.
            # This optional write must not replace the existing last_error or
            # become another native runtime / tool precondition.
            if 'id' not in self.current or 'epoch' not in self.current:
                return
            try:
                self.client.request('/v1/task/update', {'id': self.current['id'],
                    'epoch': self.current['epoch'],
                    'checkpoint': {'backend_candidates': [dict(row) for row in diagnostics]}})
            except (OSError, ValueError):
                pass

        from .task_model import preference, worker_role
        entrance = hasattr(self, 'entrance_policy')
        # Governed workers have already ranked all cost/capability-qualified
        # candidates. Preserve the exact binding chosen by that path.
        governed = getattr(self, '_governance_enabled', False)
        selected = None if governed else preference(self.config, self.current, entrance)
        accounts = self.config.get('codex_accounts')
        if accounts is not None and (not isinstance(accounts, list) or not accounts or not all(isinstance(a, dict) for a in accounts)):
            raise ValueError('invalid_codex_account_pool')
        candidates = [(self.backend, dict(self.config['codex'], **dict(account, strict_auth_home=True)), 'codex')
                      for account in accounts] if accounts else [(self.backend, self.config['codex'], 'codex')]
        if self.config.get('pi') and selected is None and self.config['codex'].get('native_transport') != 'managed-unix':
            from .pi import Pi
            config = dict(self.config['pi'])
            from .ai_egress import EGRESS_ID
            if self.config['codex'].get('egress_id') == EGRESS_ID:
                config.update(egress_id=EGRESS_ID,
                              network_env_file=self.config['codex'].get('network_env_file'))
            config['mesh_grant'] = {k: self.config[k] for k in ('control_url', 'token_file')}
            config['mesh_grant'].update(task_id=self.current['id'], epoch=self.current['epoch'])
            candidates.append((Pi, config, 'pi'))
        last_error = None
        for index, (implementation, config, name) in enumerate(candidates):
            agent = None
            diagnostic = {'index': index, 'harness': name, 'state': 'preflight',
                          'cause': 'none', 'quota_status': 'not_checked'}
            diagnostics.append(diagnostic)
            stage = 'initialization'
            preferred_model = None
            try:
                config = dict(config)
                if name == 'codex':
                    if config.get('native_transport') == 'managed-unix':
                        from .model_recovery import startable
                        if not startable(self.current):
                            raise CodexError('codex_managed_original_operation_unsettled')
                        role = worker_role(self.current, entrance)
                        if config.get('native_daemon_role') not in (role, 'auto'):
                            raise CodexError('codex_managed_role_profile_required')
                        config['native_daemon_role'] = role
                    # OpenAI preference applies only to its authorized
                    # subscription route. Preserve explicit free/local providers.
                    if (selected is not None and config.get('model_provider', 'openai') == 'openai'
                            and config.get('cost_policy', 'existing_subscription') == 'existing_subscription'):
                        preferred_model = selected
                        config.update(model=preferred_model['model'], reasoning_effort=preferred_model['reasoning_effort'])
                    context = self.current.get('context', {})
                    local_child = bool(self.current.get('parent_id'))
                    origin = context.get('origin')
                    remote_child = (isinstance(origin, dict) and origin.get('kind') == 'a2a'
                                    and isinstance(origin.get('parent_ref'), str) and bool(origin['parent_ref']))
                    if local_child or remote_child:
                        # A node default belongs to its Leader, not every
                        # bounded specialist. Actual model-created goals remain
                        # native and are still observed on resume.
                        config.pop('goal', None)
                    if context.get('mode'):
                        config['mode'] = context['mode']
                    if context.get('goal') and not local_child:
                        # Local legacy child rows may contain an accidentally
                        # inherited goal. Remote A2A /goal is an explicit,
                        # already supported task instruction under its grant.
                        config['goal'] = dict(context['goal'])
                agent = implementation(config, tools=TOOLS, on_tool=self.on_tool, on_activity=self.on_activity,
                                       on_interaction=self.on_interaction)
                stage = 'account_rpc'
                account = agent.account()
                if not account['authenticated']:
                    diagnostic.update(state='authentication_required', cause='authentication')
                    raise CodexError(name + '_auth_required')
                if name == 'codex' and callable(getattr(agent, 'rate_limits', None)):
                    try:
                        quota = agent.rate_limits()
                    except (ValueError, OSError):
                        quota = {'status': 'unknown'}  # optional API, not a native-tool gate
                    diagnostic['quota_status'] = (quota.get('status')
                        if isinstance(quota, dict) and quota.get('status') in ('available', 'exhausted') else 'unknown')
                    if isinstance(quota, dict) and quota.get('status') == 'exhausted':
                        diagnostic.update(state='quota_exhausted', cause='quota')
                        retry = quota.get('retry_at')
                        if (isinstance(retry, (int, float)) and not isinstance(retry, bool)
                                and 0 < retry < float('inf')):
                            diagnostic['retry_at'] = retry
                        raise CodexError('codex_usage_limit_exceeded')
                elif name == 'codex':
                    diagnostic['quota_status'] = 'unknown'
                else:
                    diagnostic['quota_status'] = 'not_applicable'
                if preferred_model is not None:
                    from .task_model import admit_selection
                    stage = 'model_catalog'
                    admit_selection(agent, preferred_model, account)
                    diagnostic.update(model=preferred_model['model'], reasoning_effort=preferred_model['reasoning_effort'],
                                      task_class=preferred_model['task_class'])
                diagnostic.update(state='selected', cause='none')
                publish_diagnostics()
                self.harness = name
                return agent
            except (ValueError, OSError) as exc:
                if diagnostic['state'] == 'preflight':
                    diagnostic.update(state='account_unavailable' if stage == 'account_rpc' else 'runtime_unavailable',
                                      cause=stage)
                publish_diagnostics()
                if agent:
                    agent.close()
                last_error = exc
        raise last_error

    def on_interaction(self, method, parameters):
        kind = 'question' if method == 'item/tool/requestUserInput' else 'approval'
        identity = hashlib.sha256(json.dumps([self.current['id'], self.current['epoch'], method, parameters], sort_keys=True).encode()).hexdigest()[:24]
        body = {'task_id': self.current['id'], 'epoch': self.current['epoch'], 'id': identity}
        value = self.client.request('/v1/interaction', dict(body, kind=kind, params=parameters))
        deadline = time.monotonic() + self.config.get('interaction_timeout', 3600)
        while time.monotonic() < deadline:
            self.tick()
            if value['answer'] is not None:
                return value['answer']
            self.stop.wait(2)
            value = self.client.request('/v1/interaction', body)
        raise CodexError('owner_response_pending')

    def on_activity(self, kind, value):
        if kind in ('native_drain_intent', 'native_drain_signal', 'native_drained', 'native_host_intent'):
            state = self.current['checkpoint']
            thread = state.get('thread_id')
            if self.harness != 'codex' or value.get('thread_id') != thread:
                raise CodexError('codex_native_drain_intent_unconfirmed')
            state['side_effect_started'] = True
            if kind == 'native_host_intent':
                state['native_host_intent'] = copy.deepcopy(value)
            else:
                state['native_lifecycle'] = copy.deepcopy(value)
                intent = value.get('drain_intent')
                if (not isinstance(intent, dict) or intent.get('thread_id') != thread
                        or intent.get('pid') != getattr(getattr(self.agent, 'process', None), 'pid', None)
                        or getattr(self.agent, 'native_drain_active', False) is not True):
                    raise CodexError('codex_native_drain_intent_unconfirmed')
                state['native_drain_intent'] = dict(copy.deepcopy(intent),
                    task_id=self.current['id'], task_epoch=self.current['epoch'])
            # Forced heartbeat/epoch fence precedes the effect. The checkpoint
            # ACK, not a successful callback alone, authorizes one PID signal.
            self.tick(force=True)
            response = self.client.request('/v1/task/update', {
                'id': self.current['id'], 'epoch': self.current['epoch'], 'checkpoint': state})
            if not isinstance(response, dict) or response.get('ok') is not True:
                raise CodexError('codex_native_drain_intent_unconfirmed')
            return {'ok': True, 'thread_id': thread,
                    'pid': (value.get('drain_intent') or {}).get('pid')}
        elif kind == 'native_start_intent':
            # A resumed active goal can produce native work before turn/start.
            # Read-only is not a zero-effect guarantee for network or MCP.
            # This is a managed replay guard, not a native tool restriction.
            if value.get('method') != 'turn/steer':
                self._native_starting = True
                self._native_turn_live = False
            self.current['checkpoint']['side_effect_started'] = True
            self.current['checkpoint']['native_execution_intent'] = {
                'task_id': self.current['id'], 'task_epoch': self.current['epoch'],
                'harness': self.harness, 'thread_id': value.get('thread_id'),
                'settled': False}
            if isinstance(value.get('native_lifecycle'), dict):
                self.current['checkpoint']['native_lifecycle'] = copy.deepcopy(value['native_lifecycle'])
            self.tick(force=True)
        elif kind == 'session_ready':
            self.current['checkpoint'].update(copy.deepcopy(value))
            if self.harness == 'codex' and self.agent:
                self.current['checkpoint']['codex_auth_home'] = self.agent.auth_home
            self.current['checkpoint']['codex_node'] = self.config.get('node_id')
            self.current['checkpoint']['harness'] = self.harness
            # Persist the guard in both task and native state before any work.
            self.current['checkpoint']['side_effect_started'] = True
            sessions.save(self.client, self.current, self.config.get('node_id'), self.harness,
                          self.current['checkpoint'])
            self.tick(force=True)
        elif kind in ('turn_started', 'native_turn_adopted', 'turn_completed'):
            turn = value.get('turn')
            identity = turn.get('id') if isinstance(turn, dict) else value.get('turn_id')
            thread = value.get('threadId', value.get('thread_id'))
            state = self.current['checkpoint']
            if (thread != state.get('thread_id') or not isinstance(identity, str) or not identity):
                return
            if kind == 'turn_completed':
                if identity != state.get('turn_id'):
                    return
                self._native_turn_live = False
                state['native_turn_completed'] = copy.deepcopy(value)
            else:
                state['turn_id'] = identity
                if (isinstance(state.get('plan'), dict)
                        and state['plan'].get('turnId') != identity):
                    state['plan'] = None  # Never present a previous turn's plan as current.
                state['native_turn_started'] = copy.deepcopy(value)
                state['side_effect_started'] = True
                self._native_starting = False
                self._native_turn_live = True
            lifecycle = value.get('native_lifecycle', getattr(self.agent, 'native_lifecycle', None))
            if isinstance(lifecycle, dict) and lifecycle.get('thread_id') == thread:
                state['native_lifecycle'] = copy.deepcopy(lifecycle)
            self.tick(force=True)
        elif kind in ('goal_updated', 'goal_cleared', 'native_goal_snapshot'):
            state = self.current['checkpoint']
            if value.get('threadId', value.get('thread_id')) != state.get('thread_id'):
                return
            goal = None if kind == 'goal_cleared' else value.get('goal')
            if goal is not None and (not isinstance(goal, dict)
                                     or goal.get('threadId') != state.get('thread_id')):
                return
            state['goal'] = copy.deepcopy(goal)
            lifecycle = getattr(self.agent, 'native_lifecycle', None)
            if isinstance(lifecycle, dict) and lifecycle.get('thread_id') == state.get('thread_id'):
                state['native_lifecycle'] = copy.deepcopy(lifecycle)
            self.tick(force=True)
        elif kind == 'native_input_receipt':
            state = self.current['checkpoint']
            if value.get('thread_id') != state.get('thread_id'):
                return
            # A receipt is delivery evidence only; it never settles effects.
            state['native_lifecycle'] = copy.deepcopy(value)
            state['side_effect_started'] = True
            self.tick(force=True)
        elif kind == 'native_quiescent':
            self._native_turn_live = False
            # Quiescent is provisional: only close/reap + drained events settles.
            self.current['checkpoint']['native_quiescent'] = copy.deepcopy(value)
            self.current['checkpoint']['native_lifecycle'] = copy.deepcopy(value)
            self.tick(force=True)
        elif kind == 'native_thread_status':
            self.current['checkpoint']['native_thread_status'] = copy.deepcopy(value)
        elif kind == 'approval_required':
            self.current['checkpoint']['approval_required'] = True
            self.client.request('/v1/agent/action', {'task_id': self.current['id'], 'epoch': self.current['epoch'],
                'call_id': self.current['id'] + ':approval:' + str(value.get('itemId', 'request')),
                'action': 'notify', 'arguments': {'text': '任务 ' + self.current['id'][:8] + ' 需要本人审批；原生运行环境拒绝了未授权操作，请回复授权范围。'}})
        elif kind == 'plan_updated':
            self.current['checkpoint']['plan'] = value
            self.tick(force=True)

    def tick(self, force=False, require_ack=False):
        if force or time.monotonic() - self.last_tick >= 15:
            self.heartbeat()
            if self.current:
                receipt = self.client.request('/v1/task/update', {'id': self.current['id'], 'epoch': self.current['epoch'],
                                                               'checkpoint': self.current['checkpoint']})
                if require_ack and (not isinstance(receipt, dict) or receipt.get('ok') is not True):
                    raise CodexError('codex_native_yield_fence_unconfirmed')
            self.last_tick = time.monotonic()
            # Optional steering must not nest a native RPC while a tool/question
            # handler is servicing another request. Heartbeat/fencing still run.
            rpc_depth = getattr(self.agent, 'rpc_depth', 0) if self.agent else 0
            if (self.current and self.agent and getattr(self.agent, 'turn_id', None)
                    and not self.wait_children
                    and getattr(self.agent, 'native_drain_active', False) is not True
                    and not self._native_starting and self._native_turn_live is not False
                    and not (isinstance(rpc_depth, int) and rpc_depth > 0)
                    and not self.polling_steering):
                self.polling_steering = True
                try:
                    body = {'task_id': self.current['id'], 'epoch': self.current['epoch']}
                    scope = (body['task_id'], body['epoch'])
                    if getattr(self, '_steering_scope', None) != scope:
                        self._steering_scope = scope
                        self._steering_receipts = {}
                        self._steering_status = {'query': 'not_polled', 'submission': 'none', 'ack': 'none'}
                    receipts, status = self._steering_receipts, self._steering_status

                    def acknowledge(identity, outcome):
                        try:
                            response = self.client.request('/v1/steering', dict(body, id=identity, state=outcome))
                            if not isinstance(response, dict) or response.get('ok') is not True:
                                raise ValueError('optional_steering_invalid_ack')
                        except urllib.error.HTTPError as exc:
                            if exc.code == 409:
                                raise  # steering also checks the current task lease
                            receipts[identity]['state'] = status['submission'] = 'unknown'
                            status['ack'] = 'unknown'
                            return
                        except (OSError, ValueError, TypeError, KeyError, AttributeError):
                            receipts[identity]['state'] = status['submission'] = 'unknown'
                            status['ack'] = 'unknown'
                            return
                        receipts[identity]['acked'] = True
                        status['ack'] = 'acknowledged'

                    # An ACK may have committed before its response was lost.
                    # Repair only that bookkeeping, never resend native steer.
                    # Bound optional repair to one request per heartbeat tick.
                    repairing = next((identity for identity, receipt in receipts.items() if not receipt['acked']), None)
                    if repairing is not None:
                        status['submission'] = 'unknown'
                        acknowledge(repairing, 'unknown')
                    try:
                        response = self.client.request('/v1/steering', body)
                        if not isinstance(response, dict) or 'steering' not in response:
                            raise ValueError('optional_steering_invalid_response')
                        event = response['steering']
                        if event is not None and (not isinstance(event, dict)
                                or not isinstance(event.get('id'), str) or not event['id']
                                or not isinstance(event.get('text'), str) or not event['text'].strip()
                                or len(event['text'].encode('utf8')) > 32768
                                or event.get('task_id', body['task_id']) != body['task_id']
                                or event.get('epoch', body['epoch']) != body['epoch']
                                or event.get('state', 'pending') not in ('pending', 'submitting', 'submitted', 'unknown')):
                            raise ValueError('optional_steering_invalid_event')
                    except urllib.error.HTTPError as exc:
                        if exc.code == 409:
                            raise
                        status['query'] = ('server_upgrade_required' if exc.code == 404 else
                                           'permission_denied' if exc.code in (401, 403) else 'unavailable')
                        return
                    except (OSError, ValueError, TypeError, KeyError, AttributeError):
                        status['query'] = 'unavailable'
                        return
                    status['query'] = 'available'
                    if event is not None:
                        identity = event['id']
                        if identity in receipts:
                            status['submission'] = receipts[identity]['state']
                            status['ack'] = 'acknowledged' if receipts[identity]['acked'] else 'unknown'
                            if not receipts[identity]['acked'] and identity != repairing:
                                acknowledge(identity, 'unknown')
                            return
                        if event.get('state', 'pending') != 'pending':
                            # Existing terminal/inflight ledger evidence is not
                            # permission to replay an already attempted event.
                            outcome = 'submitted' if event['state'] == 'submitted' else 'unknown'
                            receipts[identity] = {'state': outcome, 'acked': event['state'] != 'submitting'}
                            status['submission'] = outcome
                            status['ack'] = 'acknowledged' if receipts[identity]['acked'] else 'unknown'
                            if not receipts[identity]['acked']:
                                acknowledge(identity, 'unknown')
                            return
                        # Reserve BEFORE calling native RPC; a missing reply is
                        # unknown, not proof that the steer was never received.
                        receipts[identity] = {'state': 'unknown', 'acked': False}
                        status['submission'] = 'unknown'
                        try:
                            self.agent.steer(event['text'])
                        except (OSError, ValueError):
                            pass
                        else:
                            receipts[identity]['state'] = status['submission'] = 'submitted'
                        acknowledge(identity, receipts[identity]['state'])
                finally:
                    # Existing checkpoint/prompt carries safe advisory states;
                    # core task-update and heartbeat failures above still raise.
                    if getattr(self, '_steering_scope', None) == (self.current['id'], self.current['epoch']):
                        self.current['checkpoint']['mesh_steering_status'] = dict(self._steering_status)
                    self.polling_steering = False

    def _native_yield_tick(self, force=False):
        # Only this opt-in observer/upload path additionally requires explicit
        # task-fence ACKs; unrelated native tool and heartbeat behavior stays
        # unchanged. Periodic calls keep the normal 15-second cadence.
        return self.tick(force=force, require_ack=True)

    def _checked_native_yield_seal(self, agent, drained, value):
        """Require this exact runtime's independently generated handoff proof.

        This checks the adapter's evidence contract, not physical attestation
        from isolated booleans. No file/goal repair, RPC, or replay happens here.
        """
        from .native_goal_observer import validate_goal_continuity
        thread = self.current['checkpoint'].get('thread_id')
        config = getattr(agent, 'config', None)
        if (not isinstance(value, dict) or not isinstance(config, dict)
                or config.get('native_goal_drain') is not True
                or config.get('native_transport') != 'unix'
                or config.get('native_goal_yield') is not True
                or not isinstance(thread, str) or not thread
                or drained.get('thread_id') != thread
                or drained.get('outcome') != 'drained_unverified'
                or drained.get('runtime_closed') is not True
                or drained.get('settled') is not False
                or self.current['checkpoint'].get('side_effect_started') is not True):
            raise CodexError('codex_native_yield_seal_invalid')
        path, fingerprint, lifecycle = (value.get(key) for key in ('path', 'fingerprint', 'lifecycle'))
        if (not isinstance(path, str) or not path or not os.path.isabs(path)
                or not isinstance(fingerprint, dict)
                or set(fingerprint) != {'dev', 'ino', 'uid', 'mode', 'size', 'sha256', 'mtime_ns', 'ctime_ns'}
                or not isinstance(lifecycle, dict)
                or lifecycle != getattr(agent, 'native_lifecycle', None)
                or lifecycle.get('thread_id') != thread
                or any(lifecycle.get(key) is not True for key in
                       ('controller_enabled', 'goal_managed', 'runtime_closed', 'settled', 'quiescent'))
                or not isinstance(lifecycle.get('thread_status'), dict)
                or lifecycle.get('thread_status', {}).get('type') != 'notLoaded'
                or lifecycle.get('drain_evidence') != drained.get('drain_evidence')
                or lifecycle.get('drain_intent') != drained.get('drain_intent')
                or not isinstance(drained.get('history_prefix'), dict)
                or lifecycle.get('history_prefix') != drained['history_prefix']
                or drained['history_prefix'].get('path') != path
                or lifecycle.get('pre_drain_goal') != drained.get('pre_drain_goal')):
            raise CodexError('codex_native_yield_seal_invalid')
        # Use the upload module's same schema rather than an independently
        # invented hash convention. The actual file is checked during save.
        try:
            fingerprint = sessions._expected_fingerprint(fingerprint)
        except ValueError:
            raise CodexError('codex_native_yield_seal_invalid') from None
        evidence, intent = drained.get('drain_evidence'), drained.get('drain_intent')
        if not isinstance(evidence, dict) or not isinstance(intent, dict):
            raise CodexError('codex_native_yield_seal_invalid')
        persisted = self.current['checkpoint'].get('native_drain_intent')
        started = evidence.get('started_turn_ids')
        pid = evidence.get('pid')
        if (not isinstance(started, list) or not started
                or any(not isinstance(turn, str) or not turn for turn in started)
                or len(set(started)) != len(started)
                or evidence.get('natural_completion_statuses') != {turn: 'completed' for turn in started}
                or type(evidence.get('natural_exit_code')) is not int
                or evidence['natural_exit_code'] != 0
                or evidence.get('reader_eof') is not True
                or evidence.get('idle_observed') is not True
                or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
                or intent.get('pid') != pid or intent.get('thread_id') != thread
                or intent.get('status') != 'sent' or intent.get('signal') != 'SIGTERM'
                or pid != getattr(getattr(agent, 'process', None), 'pid', None)
                or not isinstance(persisted, dict) or persisted.get('pid') != pid
                or persisted.get('thread_id') != thread
                or persisted.get('task_id') != self.current['id']
                or persisted.get('task_epoch') != self.current['epoch']):
            raise CodexError('codex_native_yield_seal_invalid')
        observer, history = lifecycle.get('independent_observer'), lifecycle.get('history_proof')
        if (not isinstance(observer, dict) or observer.get('thread_id') != thread
                or not isinstance(observer.get('pid'), int) or isinstance(observer.get('pid'), bool)
                or observer['pid'] <= 0 or observer['pid'] == pid
                or type(observer.get('natural_exit_code')) is not int
                or observer['natural_exit_code'] != 0
                or any(observer.get(key) is not True for key in
                       ('reader_eof', 'unloaded_before', 'unloaded_after', 'read_only'))
                or observer.get('turns_verified') != started
                or not isinstance(history, dict) or history.get('path') != path
                or history.get('fingerprint') != fingerprint
                or history.get('prefix_preserved') is not True
                or history.get('turns_verified') != started):
            raise CodexError('codex_native_yield_seal_invalid')
        goal, previous = lifecycle.get('goal'), drained.get('pre_drain_goal')
        terminal = ('complete', 'paused', 'blocked', 'budgetLimited', 'usageLimited')
        if (not isinstance(goal, dict) or not isinstance(previous, dict)
                or previous.get('status') != 'active'
                or lifecycle.get('expected_goal_objective') != previous.get('objective')
                or ((lifecycle.get('outcome'), goal.get('status')) != ('yielded', 'active')
                    and not (lifecycle.get('outcome') == 'terminal' and goal.get('status') in terminal))
                or (lifecycle.get('outcome') == 'yielded' and not self.wait_children)):
            raise CodexError('codex_native_yield_seal_invalid')
        try:
            validate_goal_continuity(previous, goal, thread)
        except CodexError:
            raise CodexError('codex_native_yield_seal_invalid') from None
        return {'path': path, 'fingerprint': fingerprint, 'lifecycle': copy.deepcopy(lifecycle)}

    def run_once(self):
        self.tick(force=True)
        task = self.client.request('/v1/claim', {})['task']
        if not task:
            return False
        self.current = task
        self.wait_children = False
        phase = 'backend_preflight'
        native_start_attempted = False
        try:
            with self.open_backend() as agent:
                self.agent = agent
                phase = 'native_restore'
                same_home = self.harness != 'codex' or task['checkpoint'].get('codex_auth_home', self.config['codex'].get('auth_home')) == agent.auth_home
                resume = task['checkpoint'] if (same_home and task['checkpoint'].get('codex_node') == self.config.get('node_id')
                         and task['checkpoint'].get('harness', 'codex') == self.harness) else {}
                session = task.get('sessions', {}).get(self.harness) or task.get('session')
                if not resume and session and session['harness'] == self.harness:
                    resume = dict(session['state'])
                    home_changed = self.harness == 'codex' and session['state'].get('codex_auth_home', self.config['codex'].get('auth_home')) != agent.auth_home
                    if session['node'] != self.config.get('node_id') or home_changed:
                        if not session.get('artifact'):
                            raise CodexError('native_session_migration_unavailable')
                        folder = agent.auth_home + '/sessions' if self.harness == 'codex' else self.config['pi']['session_dir']
                        imported = sessions.restore(self.client, task, folder, self.tick, self.harness)
                        if self.harness == 'codex':
                            # Canonical selected-only publication lets native
                            # paginated-history resolvers find the same ID.
                            resume.pop('native_rollout_path', None)
                        else:
                            resume['pi_session_file'] = imported
                if (getattr(agent, 'managed', None) and not resume.get('thread_id')
                        and (task['checkpoint'].get('thread_id') or (session or {}).get('state', {}).get('thread_id'))):
                    raise CodexError('codex_managed_original_thread_required')
                phase = 'coordination'
                text = self.turn_input(task)
                phase = 'native_start'
                # start() can reach a native RPC before returning a checkpoint.
                # Missing IDs/replies cannot prove that a turn had no effects.
                native_start_attempted = True
                self._native_starting = True
                self._native_turn_live = False
                checkpoint = agent.start(text, resume)
                checkpoint['codex_node'] = self.config.get('node_id')
                checkpoint['harness'] = self.harness
                if self.harness == 'codex':
                    checkpoint['codex_auth_home'] = agent.auth_home
                self.current['checkpoint'].update(checkpoint)
                self._native_starting = False
                self._native_turn_live = bool(checkpoint.get('turn_id'))
                phase = 'coordination'
                self.tick(force=True)
                phase = 'native_finish'
                finish_options = {'tick': self.tick, 'timeout': self.config.get('turn_timeout', 3600)}
                lifecycle = getattr(agent, 'native_lifecycle', None)
                if (self.harness == 'codex' and isinstance(lifecycle, dict)
                        and lifecycle.get('controller_enabled') is True):
                    finish_options['yield_requested'] = lambda: self.wait_children
                answer = agent.finish(**finish_options)
                self._native_turn_live = False
                lifecycle = getattr(agent, 'native_lifecycle', None)
                yielded_seal = None
                if isinstance(lifecycle, dict) and lifecycle.get('outcome') == 'drained_unverified':
                    config = getattr(agent, 'config', None)
                    if (self.harness != 'codex' or not isinstance(config, dict)
                            or config.get('native_goal_yield') is not True):
                        # A natural local exit alone is never settlement. The
                        # legacy/default-disabled boundary remains unchanged.
                        raise CodexError('codex_native_yield_seal_required')
                    seal = getattr(agent, 'seal_native_yield', None)
                    if not callable(seal):
                        raise CodexError('codex_native_yield_seal_required')
                    phase = 'native_yield_seal'
                    before_seal = copy.deepcopy(lifecycle)
                    self._native_yield_tick(force=True)
                    yielded_seal = seal(tick=self._native_yield_tick,
                        timeout=self.config.get('native_yield_seal_timeout', 30))
                    yielded_seal = self._checked_native_yield_seal(
                        agent, before_seal, yielded_seal)
                phase = 'session_save'
                state = dict(self.current['checkpoint'])
                if yielded_seal is not None:
                    # This path is frozen by the independent observer. Calling
                    # native_rollout/goal/terminal seal here would send RPCs to
                    # the already closed original runtime.
                    rollout = yielded_seal['path']
                    state['native_lifecycle'] = copy.deepcopy(yielded_seal['lifecycle'])
                    state['goal'] = copy.deepcopy(yielded_seal['lifecycle']['goal'])
                else:
                    rollout = agent.native_rollout() if self.harness == 'codex' else state.get('pi_session_file')
                if self.harness == 'codex' and yielded_seal is None:
                    lifecycle = getattr(agent, 'native_lifecycle', None)
                    plain = (isinstance(lifecycle, dict) and not lifecycle.get('goal_managed')
                             and self.config.get('seal_plain_native_turn') is True)
                    if isinstance(lifecycle, dict) and (lifecycle.get('goal_managed') or plain):
                        phase = 'native_settle'
                        seal = getattr(agent, 'seal_native_lifecycle', None)
                        if not callable(seal):
                            raise CodexError('codex_goal_controller_required')
                        if plain:
                            seal(plain=True)
                        else:
                            seal()
                        lifecycle = agent.native_lifecycle
                        goal = lifecycle.get('goal')
                        if (lifecycle.get('settled') is not True
                                or not (lifecycle.get('runtime_closed') is True
                                        or (getattr(agent, 'managed', None) and lifecycle.get('thread_unloaded') is True))
                                or lifecycle.get('thread_id') != state.get('thread_id')
                                or (goal is not None and (not isinstance(goal, dict)
                                    or goal.get('threadId') != state.get('thread_id')
                                    or goal.get('status') not in ('complete', 'paused', 'blocked',
                                                                 'budgetLimited', 'usageLimited')))):
                            raise CodexError('codex_goal_lifecycle_unsettled')
                        state['native_lifecycle'] = copy.deepcopy(lifecycle)
                        state['goal'] = copy.deepcopy(goal)
                    else:
                        state['goal'] = agent.goal()
                        if isinstance(state['goal'], dict) and state['goal'].get('status') == 'active':
                            raise CodexError('codex_goal_lifecycle_unsettled')
                phase = 'session_save'
                if yielded_seal is not None:
                    # Keep both the live task checkpoint and committed session
                    # guarded throughout upload. An ACK-lost commit must not
                    # publish a resumable false-guard session as a side effect.
                    state['side_effect_started'] = True
                    self._native_yield_tick(force=True)
                    saved = sessions.save(self.client, task, self.config.get('node_id'),
                        self.harness, state, rollout, self._native_yield_tick,
                        expected_fingerprint=yielded_seal['fingerprint'])
                    if (not isinstance(saved, dict) or saved.get('ok') is not True
                            or saved.get('saved') is not True
                            or saved.get('artifact_saved') is not True
                            or saved.get('scope') != task.get('scope')):
                        raise CodexError('codex_native_yield_commit_unconfirmed')
                # Only after lifecycle settlement AND this branch's frozen
                # history commit ACK may the final task update clear the guard.
                state['side_effect_started'] = False
                if isinstance(state.get('native_execution_intent'), dict):
                    state['native_execution_intent'] = dict(state['native_execution_intent'], settled=True)
                if yielded_seal is None:
                    saved = sessions.save(self.client, task, self.config.get('node_id'), self.harness, state, rollout, self.tick)
                    if self.config.get('seal_plain_native_turn') is True and (
                            not isinstance(saved, dict) or saved.get('ok') is not True
                            or saved.get('saved') is not True or saved.get('artifact_saved') is not True
                            or saved.get('scope') != task.get('scope')):
                        raise CodexError('codex_recovery_history_commit_unconfirmed')
                phase = 'coordination'
                coordination = self.client.request('/v1/agent/action', {'task_id': task['id'], 'epoch': task['epoch'],
                    'call_id': task['id'] + ':settled:' + str(task['epoch']), 'action': 'children', 'arguments': {}})
                self.wait_children = self.wait_children or coordination.get('wait_requested', False)
                goal_status = (state.get('goal') or {}).get('status')
                terminal = ('waiting_children' if self.wait_children else 'needs_review' if self.current['checkpoint'].get('approval_required')
                            else 'needs_review' if goal_status in ('blocked', 'budgetLimited', 'usageLimited', 'paused') else 'completed')
                if yielded_seal is not None and state['native_lifecycle']['outcome'] == 'terminal':
                    # A goal that naturally stopped during drain is not a child
                    # yield. Do not wake it implicitly or write it back active.
                    terminal = ('needs_review' if goal_status != 'complete'
                                or self.current['checkpoint'].get('approval_required') else 'completed')
                # WeChat bound: retain original in task checkpoint, notify with bounded text.
                output = answer.encode('utf8')[:15000].decode('utf8', errors='ignore')
                phase = 'task_finalize'
                final_checkpoint = {'answer': answer, 'side_effect_started': False,
                                    'goal': state.get('goal')}
                for key in ('native_lifecycle', 'native_execution_intent'):
                    if key in state:
                        final_checkpoint[key] = state[key]
                finalized = self.client.request('/v1/task/update', {'id': task['id'], 'epoch': task['epoch'],
                    'checkpoint': final_checkpoint, 'result': output,
                    'status': terminal})
                if (yielded_seal is not None
                        and (not isinstance(finalized, dict) or finalized.get('ok') is not True)):
                    raise CodexError('codex_native_yield_finalize_unconfirmed')
        except (ValueError, OSError, urllib.error.URLError) as exc:
            # Losing the authority must terminate the local runtime before takeover.
            unknown_native = native_start_attempted or self.current['checkpoint'].get('side_effect_started') is True
            status = ('needs_review' if unknown_native else
                      'waiting_auth' if 'auth' in str(exc) else 'waiting_backend')
            code = _runtime_failure_code(exc, phase)
            failure = {'phase': phase, 'category': code,
                       'attempt_epoch': task['epoch'],
                       'native_start_attempted': native_start_attempted,
                       'outcome': 'unknown', 'automatic_history_overwrite': False,
                       'retry_authorized_by_report': False, 'recovery_policy_changed': False,
                       'native_tools_intercepted': False}
            # Preserve the effect marker and original identities/history. Only
            # preflight failures may enter automatic backend/auth retry.
            self.current['checkpoint']['runtime_failure'] = failure
            try:
                self.client.request('/v1/task/update', {'id': task['id'], 'epoch': task['epoch'],
                    'checkpoint': {'runtime_failure': failure},
                    'result': '任务暂未完成：' + code + ('。原生执行结果未知，等待核对原操作。' if unknown_native
                        else '。需要恢复认证或运行环境后继续。'), 'status': status})
            except (OSError, ValueError, urllib.error.URLError):
                pass  # stale lease: authority owns recovery, not the abandoned worker
        finally:
            self.current = None
            self.agent = None
            self._native_starting = False
            self._native_turn_live = None
        return True

    def run(self):
        while not self.stop.is_set():
            try:
                self.run_once()
            except (OSError, ValueError, urllib.error.URLError):
                pass
            self.stop.wait(2)
