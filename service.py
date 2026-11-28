import json
import datetime
import os
import shutil
import subprocess
import time
from pathlib import Path

from engine import delivered, host_messages, host_problem, queue
from evidence import HIDDEN
from storage import HOME, budget, connection, elapsed, event, initialize, load, save, set_status


def agentapi():
    # The installed agentapi.bat invokes this same shipped subcommand. Passing an argv
    # directly preserves spaces and Unicode without expanding a command-shell string.
    exe = Path(os.environ["LOCALAPPDATA"])/"Programs"/"antigravity"/"resources"/"bin"/"language_server.exe"
    if exe.is_file():
        return [str(exe),"agentapi"]
    path=shutil.which("agentapi")
    if not path:
        raise RuntimeError("官方后台环境中找不到 agentapi")
    return [path]


def pending_block(r,rows):
    if not rows:
        return ""
    row=rows[-1]
    try:
        stamp=datetime.datetime.fromisoformat(row["created_at"]).timestamp()
    except (KeyError,TypeError,ValueError):
        return ""
    if stamp<max(r["since"],r["lastAt"]-1):
        return ""
    state=str(row.get("status","")).upper()
    if state in {"PENDING_APPROVAL","WAITING_FOR_PERMISSION","WAITING_FOR_APPROVAL","NEEDS_APPROVAL"}:
        return "宿主正在等待权限审批"
    if row.get("type")=="ERROR_MESSAGE" and row.get("source") in {"SYSTEM","SYSTEM_SDK"}:
        return host_problem(str(row.get("error","")))
    return ""


def service_one(rid):
    now=time.time()
    with connection(True) as db:
        r=load(db,rid)
        if r["status"]!="running":
            return
        due=r["due"]
        if elapsed(r)>=r["limits"]["minutes"]*60 or (budget(r) and now-r["lastAt"]>45):
            set_status(db,r,"paused",budget(r))
            return
        if r["lease"]:
            if now-r["lease"]["at"]>590:
                set_status(db,r,"paused","上次独立验收意外中断，等待从检查点恢复")
            return
        if not due:
            idle=now-r["lastAt"]
            if idle>12 and now-r.get("watched",0)>12:
                r["watched"]=now
                problem=pending_block(r,host_messages(r["conv"]))
                if problem:
                    set_status(db,r,"paused",problem)
                    return
                save(db,r)
            polls=r.get("backgroundPolls",0)
            if r.get("waiting") and polls<3 and idle>60*2**polls:
                r["backgroundPolls"]=polls+1
                queue(r,"仅查看已运行的后台任务；请勿重新启动该任务。任务结束后交由控制器验收。")
                event(db,r,"background-review",{"attempt":polls+1})
                save(db,r)
            elif idle>900:
                set_status(db,r,"paused","15 分钟未收到宿主事件。请检查权限提示或中断的对话")
            return
        if due["state"] in {"sending","sent"}:
            if delivered(r,host_messages(r["conv"])):
                event(db,r,"wake-ack",{"ticket":due["id"],"source":"Antigravity transcript"})
                r.update(due=None,inject=True)
                save(db,r)
                return
            if now-due["at"]>110:
                set_status(db,r,"paused","已请求续接但宿主尚未确认；请查看目标对话后恢复")
            return
        if due["at"]>now:
            return
        if budget(r):
            set_status(db,r,"paused",budget(r))
            return
        due.update(state="sending",at=now)
        ticket=due["id"]
        event(db,r,"wake-dispatch",{"ticket":ticket})
        save(db,r)
    message=f"AGDEV WAKE {rid} {ticket}\n{due['why']}。请按已保存的总体目标、任务和独立验收记录继续。"
    try:
        proc=subprocess.run([*agentapi(),"send-message",r["conv"],message],capture_output=True,
                            encoding="utf-8",errors="replace",timeout=22,creationflags=HIDDEN)
        error=proc.stderr.strip() or proc.stdout.strip() if proc.returncode else ""
        if proc.returncode and not error:
            error="agentapi exit "+str(proc.returncode)
    except (OSError,subprocess.TimeoutExpired,RuntimeError) as exc:
        error="续接投递未确认："+str(type(exc).__name__)
    with connection(True) as db:
        r=load(db,rid)
        if not r["due"] or r["due"]["id"]!=ticket or r["status"]!="running":
            return
        if error:
            set_status(db,r,"paused",host_problem(error) or "宿主续接失败："+error[-380:])
            return
        r["due"].update(state="sent",at=time.time())
        event(db,r,"wake-sent",{"ticket":ticket})
        save(db,r)


def serve():
    initialize()
    heartbeat=HOME/"service.heartbeat"
    last=0
    while True:
        if time.monotonic()-last>12 or not last:
            heartbeat.touch()
            last=time.monotonic()
        with connection() as db:
            ids=[row[0] for row in db.execute("SELECT id FROM runs WHERE status='running'")]
        for rid in ids:
            service_one(rid)
        time.sleep(2)
