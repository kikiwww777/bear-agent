"""Real Windows + model + history + local Undo smoke test in a temporary workspace."""
import json
from pathlib import Path
import tempfile
from backend.agents.loop import create_agent, run_task
from backend.runtime.history_store import HistoryStore
from backend.runtime.interface import boundary_validator
from backend.runtime.undo_service import execute_undo


def main():
    with tempfile.TemporaryDirectory(prefix='bear-undo-demo-') as directory:
        root = Path(directory)
        work = root / 'work'
        work.mkdir()
        source = work / 'private-report.txt'
        source.write_text('original content', encoding='utf-8')
        target = work / 'backup'
        target.mkdir()
        store = HistoryStore(root / 'runtime' / 'history.db')
        try:
            agent = create_agent(history_store=store, privacy_roots=[str(work)],
                                 path_confirmation_callback=lambda path: path,
                                 confirmation_callback=lambda summary, context: True)
            session = 'undo-demo'
            result = run_task(agent, [f'请调用 copy_files，把 "{source}" 复制到 "{target}"。'], thread_id=session)
            copied = target / source.name
            assert copied.read_bytes() == source.read_bytes(), 'COPY_FAILED'
            operation = next(row['id'] for row in store.list_operations(conversation_id=session)['items']
                             if row['tool'] == 'copy_files')
            result = run_task(agent, [f'请调用 list_history、get_operation_detail 和 get_restore_preview，查看操作 {operation}。只检查，不执行撤销。'], thread_id=session)
            calls = [call['name'] for message in result['messages']
                     for call in getattr(message, 'tool_calls', [])]
            assert {'list_history', 'get_operation_detail', 'get_restore_preview'}.issubset(calls), calls
            confirmations = []
            def confirm(preview):
                confirmations.append(preview)
                return True
            undo = execute_undo(store, operation, confirm=confirm,
                                validate=boundary_validator(store, [str(work)]))
            assert not copied.exists() and source.read_text(encoding='utf-8') == 'original content'
            requests = agent._bear_privacy['guard'].verified_requests(session)
            assert requests, 'MISSING_REQUEST_GUARD'
            report = {'status': 'passed', 'model_tool_calls': calls, 'undo_status': undo['status'],
                      'source_preserved': source.exists(), 'copy_removed': not copied.exists(),
                      'local_confirmations': len(confirmations), 'verified_model_requests': len(requests)}
            destination = Path('evals/results/undo-e2e-20261117')
            destination.mkdir(parents=True, exist_ok=True)
            (destination / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps(report, ensure_ascii=True, indent=2))
            store.end_conversation(session)
        finally:
            store.close()


if __name__ == '__main__':
    main()
