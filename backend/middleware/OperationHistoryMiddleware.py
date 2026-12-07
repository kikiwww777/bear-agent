"""Record tool outcomes locally without adding history payloads to model messages."""
import json
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.config import get_config
from backend.middleware.ObservabilityMiddleware import ObservabilityMiddleware
from backend.runtime.effects import active_operation, active_turn_id
from backend.runtime.locking import runtime_lock


class OperationHistoryMiddleware(AgentMiddleware):
    def __init__(self, store):
        self.store = store

    def wrap_tool_call(self, request, handler):
        with runtime_lock(self.store):
            return self._call(request, handler)

    def _call(self, request, handler):
        call = request.tool_call
        session = get_config().get('configurable', {}).get('thread_id')
        if not session or not call.get('id'):
            return ToolMessage(content='HISTORY_CALL_ID_REQUIRED',
                               tool_call_id=call.get('id', ''), status='error')
        self.store.begin_conversation(session)
        turn_id = get_config().get('configurable', {}).get('bear_turn_id') or active_turn_id.get()
        key = json.dumps([session, call['id']], separators=(',', ':'))
        operation, created = self.store.begin_operation(
            session, call['name'], key, turn_id=turn_id)
        if not created:
            # Old virtual references may have expired. Do not replay cached tool payloads.
            return ToolMessage(content='HISTORY_DUPLICATE_CALL_NOT_EXECUTED',
                               tool_call_id=call['id'], status='error')
        self.store.append_message(
            session, turn_id, 'assistant_tool_call',
            {'name': call['name'], 'args': call.get('args', {})},
            tool_call_id=call['id'], source='tool_call')
        token = active_operation.set((self.store, operation))
        try:
            result = handler(request)
        except Exception as exc:
            # The exception may follow a partial filesystem mutation. Preserve uncertainty.
            self.store.append(operation, 'interrupted', {'error_type': type(exc).__name__})
            self.store.append_message(
                session, turn_id, 'tool_interrupted',
                {'error_type': type(exc).__name__}, tool_call_id=call['id'],
                visibility='local_only', source='tool_result')
            raise
        finally:
            active_operation.reset(token)
        status, payload = ObservabilityMiddleware._tool_result(result)
        outcome = ObservabilityMiddleware._tool_outcome(status, payload)
        kind = {'completed': 'succeeded', 'failed': 'failed', 'partial': 'partial',
                'user_rejected': 'cancelled', 'policy_blocked': 'blocked'}[outcome]
        if payload == 'USER_REJECTED':
            kind = 'cancelled'
        elif isinstance(payload, str) and payload in {'TOOL_POLICY_BLOCKED', 'PRIVACY_REFERENCE_REJECTED',
                         'EVALUATION_SCOPE_REJECTED', 'PRIVACY_TOOL_UNAVAILABLE'}:
            kind = 'blocked'
        # Detailed filesystem facts belong to local Effect events, not model-visible returns.
        self.store.append(operation, kind, {'tool_status': status})
        message_content = getattr(result, 'content', result)
        self.store.append_message(
            session, turn_id, 'tool', message_content,
            tool_call_id=call['id'], source='tool_result')
        return result
