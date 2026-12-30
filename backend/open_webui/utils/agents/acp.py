"""ACP v1 over the terminal's native JSONL carrier."""

import asyncio
import contextlib
import json
import os
import time

from . import reasoning_effort


# --- OpenSHA patch: run watchdog (dead or wedged agent) ----------------------------
# An agent process that ends or wedges without finishing its turn reported nothing:
# the machine bridge sends `exit` when it sees the process go (and the carrier fails
# pending writers), but a hung process whose spawned child holds its stdout (or one
# that wedges waiting on its provider) stays "running" forever, so the prompt below
# awaits it for hours and every device kept showing "Working…" on a message that is
# done:false with no error (live on leo-desktop→futro, 2026-12-29/30: a Cowork session
# died at its final step in a provider 502 burst and spun for ~14 h). While a prompt
# is pending this watchdog races it with two checks:
#   - liveness: GET /agents/sessions/{sid} says running:false, or the machine no
#     longer knows the session (restart) — the agent is provably gone; abort at once.
#   - inactivity: no ACP message at all for WATCHDOG_IDLE_SECS (10 min). A silent
#     in-flight tool call or a pending approval card (user deciding, ask_user/open
#     question) suspends that rule; tool-call life still
#     counts, so real waits don't trip it. Abort when silence lasts that long anyway.
# Both raise; the error lands in the message (done + error) through the normal agent
# error path, so the reply stops instead of hanging. Env-tunable, 0 disables a rule.
def _watchdog_secs(name: str, default: float) -> float:
    raw = os.environ.get(name, '')
    try:
        return max(float(raw), 0) if raw else default
    except ValueError:
        return default


WATCHDOG_POLL_SECS = _watchdog_secs('OPENSHA_AGENT_WATCHDOG_POLL_SECS', 20)
WATCHDOG_IDLE_SECS = _watchdog_secs('OPENSHA_AGENT_WATCHDOG_IDLE_SECS', 600)
WATCHDOG_STUCK_SECS = _watchdog_secs('OPENSHA_AGENT_WATCHDOG_STUCK_SECS', 2400)
WATCHDOG_POLL_FAILURES = _watchdog_secs('OPENSHA_AGENT_WATCHDOG_POLL_FAILURES', 5)
# --- end OpenSHA patch ------------------------------------------------------------


class Client:
    def __init__(self, transport, handle):
        self.transport, self.handle = transport, handle
        self.messages = transport.read_messages()
        self.sequence = 0
        # OpenSHA run watchdog: touched on every ACP message received, so the
        # inactivity rule measures what the agent actually sent, not this client.
        self.on_message = None

    async def send(self, message):
        await self.transport.write(json.dumps({'jsonrpc': '2.0', **message}) + '\n')

    async def request(self, method, params, timeout=60):
        self.sequence += 1
        request_id = self.sequence
        async with asyncio.timeout(timeout):
            await self.send({'id': request_id, 'method': method, 'params': params})
            async for message in self.messages:
                if self.on_message:
                    self.on_message()
                if message.get('id') == request_id and 'method' not in message:
                    if 'error' in message:
                        raise ValueError(message['error'].get('message', 'Agent request failed'))
                    return message.get('result', {})
                await self.handle(message)
        raise ValueError('Agent ended before replying')


# --- OpenSHA patch: slim stored agent tool payloads -------------------------------
# The raw ACP update (rawOutput/content) can hold megabytes per tool call (base64
# screenshots, full command stdout), and OWUI persisted it twice (provider_data +
# result), which made agent chats grow to tens of MB. Every later save of the message
# then rewrites that row under the SQLite write lock (LK, 2026-12-29: the lock burst
# behind "database is locked" send rejections). The approval flow only checks
# provider_data presence + status (utils/tool_permissions.py), and the app reads
# rawOutput.metadata for its agent count, so keep identity fields and that metadata.
def _slim_tool_payload(update: dict) -> dict:
    slim = {k: v for k, v in update.items() if k not in ('rawOutput', 'content')}
    metadata = (update.get('rawOutput') or {}).get('metadata') if isinstance(update.get('rawOutput'), dict) else None
    if metadata is not None:
        slim['rawOutput'] = {'metadata': metadata}
    return slim


def _cap_tool_result(result, limit: int = 262144):
    if isinstance(result, str):
        return result if len(result) <= limit else result[:limit] + f'\n…[truncated {len(result) - limit} chars]'
    if isinstance(result, list):
        per = max(limit // max(len(result), 1), 4096)
        return [_cap_tool_result(x, per) for x in result]
    if isinstance(result, dict):
        return {k: _cap_tool_result(v, limit) for k, v in result.items()}
    return result
# --- end OpenSHA patch ------------------------------------------------------------


def answer_value(value):
    if isinstance(value, dict):
        return value.get('text', '') if value.get('type') == 'other' else value.get('label', '')
    return value


async def elicit(output, params, request):
    """Present ACP's flat form schema through the existing ask-user card."""
    if params.get('mode') != 'form':
        return {'action': 'decline'}
    properties = params.get('requestedSchema', {}).get('properties', {})
    required = params.get('requestedSchema', {}).get('required', [])
    questions, choices = [], {}
    for key, spec in properties.items():
        if key.endswith('_custom') and key[:-7] in properties:
            continue
        options = spec.get('oneOf') or [{'const': v, 'title': str(v)} for v in spec.get('enum', [])]
        if spec.get('type') == 'boolean':
            options = [{'const': True, 'title': 'Yes'}, {'const': False, 'title': 'No'}]
        choices[key] = {str(o.get('title', o.get('const'))): o.get('const') for o in options}
        if key not in required:
            choices[key]['(Skip)'] = None
        description = spec.get('description') or spec.get('title') or key
        if spec.get('type') == 'array':
            description += ' (enter a JSON array)'
        questions.append(
            {
                'id': key,
                'header': spec.get('title') or key,
                'question': f'{params.get("message", "")}\n{description}'.strip(),
                'options': [{'label': label, 'description': ''} for label in choices[key]],
            }
        )
    if not questions:
        return {'action': 'decline'}
    resolution = await output.approve('ask_user', {'questions': questions}, request)
    if resolution['action'] != 'answer' or resolution.get('timed_out'):
        return {'action': 'decline'}
    content = {}
    for key, value in (resolution.get('answers') or {}).items():
        if key not in properties:
            continue
        text = answer_value(value)
        if text == '(Skip)' and key not in required:
            continue
        if text in choices.get(key, {}):
            content[key] = choices[key][text]
        elif key + '_custom' in properties:
            content[key + '_custom'] = text
            content[key] = next((v for v in choices[key].values() if v is not None), '')
        elif properties[key].get('type') in {'integer', 'number', 'boolean', 'array'}:
            try:
                content[key] = json.loads(text)
            except (ValueError, TypeError):
                return {'action': 'decline'}
        else:
            content[key] = text
    return {'action': 'accept', 'content': content}


async def run(transport, output, prompt, images, options, *, auth_method=None, veto=None):
    session_id = None
    streaming = False
    tools = {}
    config_options = []

    async def handle(message):
        nonlocal config_options
        method, params = message.get('method'), message.get('params') or {}
        if params.get('sessionId') and session_id and params['sessionId'] != session_id:
            if 'id' in message:
                await client.send({'id': message['id'], 'error': {'code': -32602, 'message': 'Wrong agent session'}})
            return
        if 'id' in message and method:
            if method == 'session/request_permission':
                # OpenSHA patch: the raw toolCall (and the whole JSON-RPC message) can carry the
                # tool's megabyte payload; the card needs the input only, like the tool items.
                tool_call = params.get('toolCall') or {}
                resolution = await output.approve(
                    'agent_tool',
                    tool_call.get('rawInput') or {},
                    _slim_tool_payload(tool_call) or None,
                )
                accepted = resolution['action'] == 'approve' and not resolution.get('timed_out')
                kind = 'allow_once' if accepted else 'reject_once'
                choice = next((o for o in params.get('options', []) if o.get('kind') == kind), None)
                result = {
                    'outcome': {'outcome': 'selected', 'optionId': choice['optionId']}
                    if choice
                    else {'outcome': 'cancelled'}
                }
            elif method == 'elicitation/create':
                result = await elicit(output, params, message)
            else:
                await client.send(
                    {'id': message['id'], 'error': {'code': -32601, 'message': f'Unsupported client method: {method}'}}
                )
                return
            await client.send({'id': message['id'], 'result': result})
        elif method == 'session/update':
            update = params.get('update') or {}
            kind = update.get('sessionUpdate')
            if kind == 'config_option_update':
                config_options = update.get('configOptions', [])
            if not streaming:
                return
            if kind in {'agent_message_chunk', 'agent_thought_chunk'}:
                content = update.get('content') or {}
                if content.get('type') == 'text':
                    await output.text(content.get('text', ''), reasoning=kind == 'agent_thought_chunk')
            elif kind in {'tool_call', 'tool_call_update'}:
                call_id = update['toolCallId']
                tool = tools.setdefault(call_id, {})
                tool.update(update)
                await output.tool(
                    call_id,
                    tool.get('title') or tool.get('kind', 'agent_tool'),
                    tool.get('rawInput') or {},
                    provider_data=_slim_tool_payload(tool) or None,  # OpenSHA patch: no raw payload
                    result=_cap_tool_result(tool.get('rawOutput', tool.get('content', []))),  # OpenSHA patch: capped
                    done=tool.get('status') in {'completed', 'failed'},
                )
            elif kind == 'plan':
                await output.tool(
                    'agent_plan',
                    'Plan',
                    {'entries': update.get('entries', [])},
                    provider_data=update,
                    result=update.get('entries', []),
                    done=True,
                )

    client = Client(transport, handle)
    # OpenSHA run watchdog: the inactivity clock below measures the agent's own traffic.
    watchdog_activity = {'last_message': time.monotonic()}
    client.on_message = lambda: watchdog_activity.update(last_message=time.monotonic())

    async def watch_agent():
        """OpenSHA run watchdog: raises while a prompt is pending when the agent is
        provably gone (process ended, session dropped from the machine) or has gone
        silent far longer than a healthy wait (a silent in-flight tool call and a
        pending approval card suspend the silence rule; a dead process does not)."""
        failures = 0
        while True:
            await asyncio.sleep(WATCHDOG_POLL_SECS)
            ready = transport.session_id
            try:
                info = await transport.request('GET', f'/agents/sessions/{ready}') if ready else {}
                failures = 0
            except ValueError as exc:
                # 404: the machine no longer knows this session — it ended or reboots.
                raise ValueError(
                    'The agent session is gone from its machine without finishing this reply. '
                    'Send again to continue from where it stopped.'
                ) from exc
            except Exception:
                # Unreachable right now; a few missed probes keep trying, and the
                # carrier's own disconnect rule (60 s) aborts sooner on a hard loss.
                failures += 1
                if failures >= WATCHDOG_POLL_FAILURES:
                    raise ValueError(
                        'The agent environment has been unreachable; the reply cannot continue. '
                        'Send again once the machine is back online.'
                    )
                continue
            if info.get('running') is False:
                raise ValueError(
                    'The agent process ended without finishing this reply. '
                    'Send again to continue from where it stopped.'
                )
            idle = time.monotonic() - watchdog_activity['last_message']
            tool_in_flight = any(
                (t.get('status') or 'in_progress') not in {'completed', 'failed'} for t in tools.values()
            )
            approval_pending = any(
                i.get('type') == 'function_call' and i.get('status') == 'pending' for i in output.items
            )
            limit = WATCHDOG_STUCK_SECS if tool_in_flight else WATCHDOG_IDLE_SECS
            if not approval_pending and idle >= limit:
                minutes = int(idle // 60)
                reason = 'a long-lived tool call alone' if tool_in_flight else 'no activity at all'
                raise ValueError(
                    f'The agent stopped responding ({reason}, {minutes} min without a sign of life). '
                    'Send again to continue from where it stopped.'
                )

    try:
        initialized = await client.request(
            'initialize',
            {
                'protocolVersion': 1,
                'clientInfo': {'name': 'open_webui', 'version': '1'},
                'clientCapabilities': {
                    'fs': {'readTextFile': False, 'writeTextFile': False},
                    'terminal': False,
                    'elicitation': {'form': {}},
                },
            },
        )
        if initialized.get('protocolVersion') != 1:
            raise ValueError('Agent requires an unsupported ACP version')
        if auth_method:
            await client.request('authenticate', {'methodId': auth_method})
        capabilities = initialized.get('agentCapabilities') or {}
        params = {'cwd': options['cwd'], 'mcpServers': []}
        if (capabilities.get('mcpCapabilities') or {}).get('http'):
            # The chat's connectors, through the machine's tunnel.
            params['mcpServers'] = [
                {
                    'type': 'http',
                    'name': server['name'],
                    'url': options['open_webui_url'] + server['path'],
                    'headers': [{'name': 'Authorization', 'value': f'Bearer {options["open_webui_token"]}'}],
                }
                for server in options.get('mcp_servers') or []
            ]
        if options.get('resume'):
            session_id = options['resume']
            params['sessionId'] = session_id
            if 'resume' in capabilities.get('sessionCapabilities', {}):
                session = await client.request('session/resume', params)
            elif capabilities.get('loadSession'):
                session = await client.request('session/load', params)
            else:
                raise ValueError('This agent no longer supports resuming this conversation')
        else:
            session = await client.request('session/new', params)
            session_id = session['sessionId']
        if capabilities.get('loadSession') or 'resume' in capabilities.get('sessionCapabilities', {}):
            output.state['session_id'] = session_id
        await output.flush(force=True)
        config_options = session.get('configOptions', config_options)
        config = next(
            (c for c in config_options if c.get('category') == 'model' or c.get('id') == 'model'),
            None,
        )
        if not config and not session.get('models') and options.get('resume_state', {}).get('model_config'):
            config = {'id': options['resume_state']['model_config']}
        if config:
            output.state['model_config'] = config['id']
            configured = await client.request(
                'session/set_config_option',
                {'sessionId': session_id, 'configId': config['id'], 'value': options['model']},
            )
            config_options = configured.get('configOptions', config_options)
        elif session.get('models') or options.get('resume'):
            await client.request('session/set_model', {'sessionId': session_id, 'modelId': options['model']})
        else:
            raise ValueError('Agent did not advertise model selection for this session')
        effort = reasoning_effort(options)
        if effort is not None:
            config = next((c for c in config_options if c.get('category') == 'thought_level'), None)
            values = [
                value['value']
                for group in (config or {}).get('options', [])
                for value in (group['options'] if 'group' in group else [group])
            ]
            if not config or effort not in values:
                raise ValueError('Agent does not support the selected reasoning effort for this model')
            await client.request(
                'session/set_config_option',
                {'sessionId': session_id, 'configId': config['id'], 'value': effort},
            )
        await output.flush(force=True, persist=True)
        if images and not capabilities.get('promptCapabilities', {}).get('image'):
            raise ValueError('This agent does not support image prompts')
        content = []
        if options.get('instructions'):
            content.append(
                {'type': 'text', 'text': options['instructions'], 'annotations': {'audience': ['assistant']}}
            )
        content.append({'type': 'text', 'text': prompt})
        for image in images:
            prefix, data = image.split(',', 1)
            content.append({'type': 'image', 'mimeType': prefix[5:].split(';')[0], 'data': data})
        streaming = True

        async def prompt_watched(watch_params):
            """session/prompt raced against the run watchdog: a finish or a real
            failure wins; a dead/wedged agent aborts the reply with an error instead
            of hanging it forever."""
            prompt_task = asyncio.create_task(client.request('session/prompt', watch_params, timeout=None))
            watchdog_task = asyncio.create_task(watch_agent())
            try:
                done, _ = await asyncio.wait({prompt_task, watchdog_task}, return_when=asyncio.FIRST_COMPLETED)
                if watchdog_task in done and not watchdog_task.cancelled() and watchdog_task.exception() is not None:
                    # The watchdog has first claim: its abort explains the failure directly.
                    prompt_task.cancel()
                    raise watchdog_task.exception()
                if prompt_task in done and not prompt_task.cancelled():
                    exc = prompt_task.exception()
                    if exc is not None:
                        raise exc
                    return prompt_task.result()
                prompt_task.cancel()
                raise ValueError('The agent stopped responding before finishing this reply.')
            finally:
                for task in (prompt_task, watchdog_task):
                    task.cancel()
                await asyncio.gather(prompt_task, watchdog_task, return_exceptions=True)

        # OpenSHA stop veto (LK, 2026-12-30): after each turn, the veto checks whether the stop is
        # premature — a milestone yield, summarize-and-wait, unfinished asked-for work — and continues
        # the SAME session with the veto instructions while it is. Everything streams into the same
        # reply, so every block is visible in the steps line. The check is fail-open: a broken veto
        # allows the stop and never traps a reply.
        while True:
            result = await prompt_watched({'sessionId': session_id, 'prompt': content})
            if result.get('usage'):
                usage = result['usage']
                output.usage = {
                    'input_tokens': usage.get('inputTokens', 0),
                    'output_tokens': usage.get('outputTokens', 0),
                    'total_tokens': usage.get('totalTokens', 0),
                }
            if result.get('stopReason') == 'cancelled':
                break
            if veto is None:
                break
            try:
                next_text = await veto.check_stop(result.get('stopReason'))
            except Exception:
                # The controller handles and logs its own failures; allowing the stop is fail-open.
                next_text = None
            if not next_text:
                break
            content = [{'type': 'text', 'text': next_text, 'annotations': {'audience': ['assistant']}}]
        if result.get('stopReason') == 'cancelled':
            raise ValueError('Agent cancelled the turn')
    except asyncio.CancelledError:
        if session_id:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    client.send({'method': 'session/cancel', 'params': {'sessionId': session_id}}), 5
                )
        raise
