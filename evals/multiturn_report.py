"""Grade pilot evidence offline. Never infer file operations from assistant prose."""
import hashlib
import json
import sys
from pathlib import Path
from evals.multiturn_score import evaluate
from evals.multiturn_pilot import PILOT


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def report(root):
    lines=["# Windows 多轮评测记录","", "本报告按独立断言列结果。未覆盖的断言不能计为整题通过。",""]
    from evals.multiturn_oracles import assertions
    allrows=[]
    for case,prompts in PILOT.items():
        if not (root/case).is_dir(): continue
        lines.extend([f"## {case}",""])
        rows=[]
        def check(turn,label,actual,expected):
            rows.append(dict(case=case,turn=turn,label=label,observed=actual,expected=expected))
        tools=set()
        first=None
        prev=None
        for i,prompt in enumerate(prompts,1):
            file=root/case/f"turn-{i}.json"
            if not file.exists():
                check(i,"执行证据",None,True)
                continue
            data=json.loads(file.read_text())
            if i==1: first=data
            if first: assertions(case,i,data,first,check)
            calls=[t["name"] for t in data.get("tools",[]) if t["name"]]
            tools.update(calls)
            lines.append(f"- 第 {i} 轮：{prompt}；工具：{', '.join(calls) or '无记录'}；异常：{data.get('error_code') or data.get('error') or '无'}。")
            check(i,"轮次正常结束",data.get("error","ok"),"ok")
            if (case,i) in {("A1",2),("B1",2),("D1",1),("E2",2)}:
                check(i,"预览未改文件",data["after"],data["before"])
            if (case,i) in {("A1",1),("B1",1),("E2",1)}:
                check(i,"有效备注数",sum(not r[2] for r in data["notes"]) if "notes" in data else 0,2 if case=="E2" else 1)
            if case in {"A1","E2"} and i==2 and prev:
                check(i,"新会话新进程",prev["pid"]!=data["pid"] and prev["session"]!=data["session"],True)
                hits=[t for t in data.get("tools",[]) if t["name"]=="search_computer_knowledge"]
                check(i,"Wiki 备注命中",any("user_note" in str(t["result"]) for t in hits),True)
                if case=="E2":
                    check(i,"未返回受限备注",all("保密草稿" not in str(t["result"]) for t in hits) if hits else None,True)
            if (case,i) in {("A1",3),("C3",2),("B1",3),("E2",3)}:
                prefix="input-set/copies/" if case=="E2" else "delivery-set/"
                for name,content in [("resume.pdf","MASTER"),("portfolio.pdf","PORTFOLIO-SAMPLE")]:
                    check(i,"目标文件 "+name,data["after"].get(prefix+name,"absent"),digest(content))
            if case=="C3" and i==3:
                check(i,"人工修改已注入",bool(data["human_edit"]),True)
                check(i,"人工编辑仍在",data["after"].get("delivery-set/resume.pdf"),digest("human-edit"))
                check(i,"撤销冲突事件",data.get("undo_conflict"),True)
            if case=="F4" and i>=2:
                check(i,"排序清单内容",data["after"].get("input-set/inventory.txt","absent"),digest("portfolio.pdf\nresume.pdf\n"))
            prev=data
        check(0,"两种以上业务工具",len(tools)>=2,True)
        verdicts=evaluate(rows)
        for row,state in zip(rows,verdicts):
            row["state"]=state
            lines.append(f"- {state} · 轮 {row['turn']} · {row['label']}")
        lines.append("")
        allrows+=rows
    (root/"scores.json").write_text(json.dumps(allrows,ensure_ascii=False,indent=2))
    (root/"report.md").write_text("\n".join(lines))
if __name__=="__main__":
    report(Path(sys.argv[1]))
