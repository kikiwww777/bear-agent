import argparse
import json
from backend.agents.loop import create_agent, chat_loop

def run_cli():
    """启动 CLI 交互模式。"""
    from backend.runtime.interface import open_default_store
    from backend.runtime.checkpoint_store import CheckpointStore
    store = open_default_store()
    try:
        checkpoints = CheckpointStore(store.path)
        try:
            agent = create_agent(history_store=store, checkpointer=checkpoints.checkpointer)
            chat_loop(agent)
        finally:
            checkpoints.close()
    finally:
        store.close()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bear Agent")
    parser.add_argument(
        "--refresh-computer-knowledge",
        action="store_true",
        help="采集脱敏电脑概况并写入本地 computer-state 仓库",
    )
    parser.add_argument(
        "--compile-computer-wiki",
        action="store_true",
        help="采集脱敏电脑概况后显式运行 OpenWiki 更新",
    )
    parser.add_argument(
        "--knowledge-root",
        action="append",
        default=None,
        help="授权目录，可重复指定；未指定时只采集机器和磁盘概况",
    )
    args = parser.parse_args()
    if args.refresh_computer_knowledge or args.compile_computer_wiki:
        from backend.services.computer_knowledge_runtime import refresh_computer_knowledge

        print(json.dumps(refresh_computer_knowledge(
            roots=args.knowledge_root,
            compile_wiki=args.compile_computer_wiki,
        ), ensure_ascii=False, indent=2))
        raise SystemExit(0)
    run_cli()
