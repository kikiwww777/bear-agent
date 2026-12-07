import subprocess,uuid,sys
from pathlib import Path
from evals.multiturn_pilot import PILOT, RESTART
from concurrent.futures import ThreadPoolExecutor
root=Path("/home/liliya/测试专用")/("multiturn-"+uuid.uuid4().hex[:10])
root.mkdir()
Path("/tmp/bear-current-pilot").write_text(str(root))
def run(case):
    (root/case).mkdir()
    for phase in ([1,2] if case in RESTART or case in {"A1-subject","A1-random"} else [1]):
        cmd='& "C:\\Users\\Bangj\\Tools\\Python311\\python.exe" "\\\\wsl.localhost\\Ubuntu\\home\\liliya\\bear-agent\\evals\\multiturn_pilot.py" '+case+' "\\\\wsl.localhost\\Ubuntu'+str(root/case).replace('/','\\')+'" '+str(phase)
        with open("/tmp/bear-pilot-"+case+".log","ab") as f:
            subprocess.run(["powershell.exe","-NoProfile","-Command",cmd],stdout=f,stderr=f,timeout=480)
with ThreadPoolExecutor(4) as pool:
    list(pool.map(run,sys.argv[1:] or PILOT))
