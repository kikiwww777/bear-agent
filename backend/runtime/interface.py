"""Local UI commands and model-safe, read-only history tools."""
import json
import os
from pathlib import Path
import uuid
from backend.runtime.effects import active_operation
from backend.runtime.history_store import HistoryStore
from backend.runtime.undo_service import (
    get_restore_preview, execute_undo, conversation_preview, restore_conversation,
    turn_preview, restore_turn,
)


def open_default_store():
    base = Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local' / 'share')) / 'Bear' / 'runtime'
    base.mkdir(parents=True, exist_ok=True)
    store = HistoryStore(base / 'runtime.db')
    if store.db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        store.close()
        raise RuntimeError('HISTORY_INTEGRITY_CHECK_FAILED')
    store.backup()
    return store


def boundary_validator(store, roots):
    from backend.utils.path_permissions import get_permission
    vault = store.path.parent / 'vault'
    def validate(source, target):
        for path in (source, target):
            path = path.resolve()
            if path.parent == vault:
                continue
            if not any(path == root or root in path.parents for root in map(lambda r: Path(r).resolve(), roots)):
                return False
            if get_permission(str(path)) != 'ALLOW':
                return False
            evaluation = os.environ.get('BEAR_EVAL_ROOT')
            if evaluation and not path.is_relative_to(Path(evaluation).resolve()):
                return False
        return True
    def permission(path):
        candidate = Path(path).resolve()
        return any(candidate == root or root in candidate.parents
                   for root in map(lambda r: Path(r).resolve(), roots))
    validate.permission = permission
    return validate


def local_command(store, session, text, roots):
    """Return True if handled; this path never sends the command to an LLM."""
    command, _, argument = text.partition(' ')
    if command == ':chats':
        page = store.list_conversations(limit=30)
        for item in page['items']:
            summary = item.get('title') or item.get('last_user_message') or '（空聊天）'
            if isinstance(summary, str) and summary.startswith(('"', '{', '[')):
                try:
                    summary = json.loads(summary)
                except json.JSONDecodeError:
                    pass
            if not isinstance(summary, str):
                summary = json.dumps(summary, ensure_ascii=False)
            print(item['id'], item['status'], item['turn_count'], summary[:100])
        return True
    if command == ':show':
        conversation = store.get_conversation(argument.strip())
        if not conversation:
            raise ValueError('UNKNOWN_CONVERSATION')
        page = store.list_messages(conversation['id'], limit=100, include_local=True)
        for message in page['items']:
            content = message['local_content'] if message['local_content'] is not None else message['content']
            if isinstance(content, (dict, list)):
                content = json.dumps(content, ensure_ascii=False)
            print(f"[{message['sequence']}] {message['role']}: {content}")
        if page['next_cursor']:
            print('还有更早消息；请按序号分页读取。')
        return True
    if command == ':turns':
        if not argument.strip():
            raise ValueError('需要 conversation_id')
        for turn in store.list_turns(argument.strip()):
            message = turn['user_message'] or 'null'
            try:
                message = json.loads(message)
            except (json.JSONDecodeError, TypeError):
                pass
            if not isinstance(message, str):
                message = json.dumps(message, ensure_ascii=False)
            print(turn['sequence'], turn['id'], turn['status'],
                  f"operations={turn['operation_count']}", message[:120])
        return True
    if command == ':history':
        for item in store.list_operations(limit=30)['items']:
            events = store.events(item['id'])
            print(item['id'], item['conversation_id'], item['tool'], events[-1]['kind'])
        return True
    if command == ':check':
        print(json.dumps(inspect_operation(store, argument.strip()), ensure_ascii=False, indent=2))
        return True
    if command == ':vault':
        vault = store.path.parent / 'vault'
        entries = list(vault.iterdir()) if vault.exists() else []
        print('恢复区条目数：', len(entries))
        for entry in entries[:30]:
            print(entry.name, entry.stat().st_size)
        return True
    if command == ':vault-clear':
        import re
        from backend.runtime.effects import fingerprint
        from backend.runtime.windows_restore import protected_remove
        if not re.fullmatch('[0-9a-f]{32}', argument.strip()):
            raise ValueError('INVALID_VAULT_ENTRY_ID')
        target = store.path.parent / 'vault' / argument.strip()
        expected = fingerprint(target, content=True)
        if expected and input('永久清除该恢复条目后无法还原，确认？(y/n)：').strip().lower() == 'y':
            operation, _ = store.begin_operation(session, 'vault_dispose', uuid.uuid4().hex)
            store.append(operation, 'vault_dispose_started', {'entry_id': target.name})
            protected_remove(target, expected, lambda s, d: s.parent == store.path.parent / 'vault')
            store.append(operation, 'succeeded', {'vault_disposed': target.name})
        return True
    if command in {':preview', ':undo', ':restore-preview', ':restore', ':undo-turn', ':undo-turn-preview'}:
        argument = argument.strip()
        if not argument:
            raise ValueError('需要操作 ID 或会话 ID；使用 :history 查看')
        if command.startswith(':restore'):
            preview = conversation_preview(store, argument)
        elif command.startswith(':undo-turn'):
            preview = turn_preview(store, argument)
        else:
            preview = get_restore_preview(store, argument)
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        if command in {':undo', ':restore'}:
            execute = restore_conversation if command == ':restore' else execute_undo
            print(execute(store, argument,
                          confirm=lambda p: input('确认执行上述恢复？(y/n)：').strip().lower() == 'y',
                          validate=boundary_validator(store, roots)))
        elif command == ':undo-turn':
            print(restore_turn(store, argument,
                               confirm=lambda p: input('确认按逆序撤销本轮全部文件操作？(y/n)：').strip().lower() == 'y',
                               validate=boundary_validator(store, roots)))
        return True
    if command == ':permission':
        from backend.tools.set_path_permission import set_path_permission
        path, permission = argument.rsplit(' ', 1)
        path = path.strip().strip('"')
        if input(f'本地权限变更：{path} -> {permission}，确认？(y/n)：').strip().lower() == 'y':
            operation, _ = store.begin_operation(session, 'set_path_permission', uuid.uuid4().hex)
            token = active_operation.set((store, operation))
            try:
                print(set_path_permission.invoke({'path': path, 'permission': permission}))
                store.append(operation, 'succeeded', {})
            finally:
                active_operation.reset(token)
        return True
    return False


def inspect_operation(store, operation_id):
    """Report filesystem observations for unknown Effects without replaying any action."""
    from backend.runtime.effects import fingerprint
    events = store.events(operation_id)
    finished = {e['payload']['effect_id'] for e in events
                if e['kind'] in {'effect_succeeded', 'effect_failed', 'effect_skipped'}}
    result = []
    for event in events:
        if event['kind'] == 'effect_started' and event['payload']['effect_id'] not in finished:
            effect = event['payload']
            observation = dict(effect)
            for key in ('before_path', 'after_path'):
                try:
                    observation[key + '_state'] = fingerprint(effect.get(key), content=True)
                except OSError:
                    observation[key + '_state'] = 'cannot_read'
            result.append(observation)
    return {'operation_id': operation_id, 'unknown_effects': result,
            'automatic_retry': False, 'manual_inspection_required': bool(result)}


def history_tools(store, privacy):
    from langchain_core.tools import StructuredTool
    from backend.privacy.model_tools import _session
    def get_conversation_messages(limit: int = 20, before_sequence: int | None = None) -> str:
        """Read older model-visible messages from this chat only, in bounded pages."""
        conversation_id = _session.get()
        if not conversation_id:
            return json.dumps({'error': 'CONVERSATION_CONTEXT_REQUIRED'})
        page = store.list_messages(conversation_id, limit=limit,
                                   before_sequence=before_sequence, include_local=False)
        items = [{key: item[key] for key in
                  ('sequence', 'role', 'content', 'tool_call_id', 'source')}
                 for item in page['items']]
        return json.dumps({'items': items, 'next_cursor': page['next_cursor']},
                          ensure_ascii=False)
    def list_history(conversation_id: str | None = None, limit: int = 20, cursor: str | None = None) -> str:
        """Read local operation identifiers and tool names, with pagination. No file paths."""
        result = store.list_operations(conversation_id=conversation_id, limit=limit, cursor=cursor)
        # No request payloads, summaries, exception strings, paths or file names.
        return json.dumps({'items': [{k: row[k] for k in ('id', 'conversation_id', 'tool', 'created_at_ns')}
                                      for row in result['items']], 'next_cursor': result['next_cursor']})
    def get_operation_detail(operation_id: str, offset: int = 0, limit: int = 20) -> str:
        """Read a limited, privacy-filtered operation preview. Execution requires local UI."""
        preview = get_restore_preview(store, operation_id)
        result = []
        for item in preview['items'][max(0, offset):max(0, offset) + max(1, min(limit, 100))]:
            safe = {k: item[k] for k in ('effect_id', 'kind', 'status', 'reason')}
            for key in ('before_path', 'after_path'):
                path = item.get(key)
                if not path or Path(path).parent == store.path.parent / 'vault':
                    continue
                try:
                    safe[key.replace('_path', '_ref')] = privacy['registry'].register_path(
                        _session.get(), path, 'directory' if Path(path).is_dir() else 'file') if privacy else None
                except ValueError:
                    safe['restricted'] = True
            result.append(safe)
        return json.dumps({'operation_id': operation_id, 'items': result,
                           'total': len(preview['items']), 'local_confirmation_required': True})
    def get_restore_preview_tool(operation_id: str) -> str:
        """Check whether an operation has conflicts. Never execute restoration."""
        preview = get_restore_preview(store, operation_id)
        return json.dumps({'operation_id': operation_id,
                           'counts': {status: sum(i['status'] == status for i in preview['items'])
                                      for status in ('clean', 'compatible', 'conflict', 'unrecoverable', 'skipped')},
                           'local_confirmation_required': True})
    def history_overview(limit: int = 20) -> str:
        """Read recent local operation identifiers. File data remains local."""
        return list_history(limit=limit)
    def search_history(tool: str, limit: int = 20, cursor: str | None = None) -> str:
        """Search operation history by exact tool name, using a bounded page."""
        page = store.list_operations(tool=tool, limit=limit, cursor=cursor)
        return json.dumps({'items': [{k: row[k] for k in ('id', 'conversation_id', 'tool', 'created_at_ns')}
                                     for row in page['items']], 'next_cursor': page['next_cursor']})
    return [StructuredTool.from_function(get_conversation_messages),
            StructuredTool.from_function(list_history), StructuredTool.from_function(get_operation_detail),
            StructuredTool.from_function(get_restore_preview_tool, name='get_restore_preview'),
            StructuredTool.from_function(history_overview), StructuredTool.from_function(search_history)]
