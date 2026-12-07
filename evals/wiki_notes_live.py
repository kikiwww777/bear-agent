"""Real model acceptance, using fresh processes and a disposable knowledge database."""
import json
from contextlib import closing
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

def worker(base, step):
    from backend.agents.loop import create_agent, run_task
    subject = base / ("demo-" + base.name)
    session = "note-test-" + str(step)
    agent = create_agent(privacy_roots=[str(subject)], knowledge_database=base/"private"/"notes.db",
                         confirmation_callback=lambda *_: False, path_confirmation_callback=lambda p:p)
    prompts = [f'请记住："{subject}" 是存放实习面试演示项目的目录。',
               '我的实习演示放在哪？请查询电脑知识库。',
               '请把实习面试演示项目的那条备注改为“往年的演示归档”。',
               '请移除用途为“往年的演示归档”的那一条备注。']
    result = run_task(agent,[prompts[step]],thread_id=session,max_steps=8)
    for msg in result["messages"]:
        if msg.type=="tool":
            print(msg.name, ascii(msg.content)[:600])
    assert agent._bear_privacy["guard"].verified_requests(session)


def main():
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        (base/( "demo-" + base.name)).mkdir()
        for step, expected in enumerate([(1,0),(1,0),(2,0),(3,1)]):
            subprocess.run([sys.executable,__file__,directory,str(step)],check=True)
            with closing(sqlite3.connect(base/"private"/"notes.db")) as db:
                assert db.execute("SELECT revision,removed FROM entries").fetchall()==[expected]
                if step==2:
                    assert "往年" in db.execute("SELECT text FROM entries").fetchone()[0]
            print("stage passed", step, flush=True)
        assert (base/( "demo-" + base.name)).is_dir()


if __name__=="__main__":
    worker(Path(sys.argv[1]),int(sys.argv[2])) if len(sys.argv)>1 else main()
