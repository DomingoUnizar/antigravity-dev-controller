import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

import evidence as ev
from storage import (DB, binding, budget, connection, elapsed, event, initialize, load, rundir,
                     save, set_status, summary)


def start(root, plan):
    initialize()
    root = Path(root).resolve()
    limits = ev.validate(plan, root)
    r = dict(id=uuid.uuid4().hex[:16], root=str(root), plan=plan, limits=limits, status="armed",
             conv=None, epoch=0, calls=0, since=0, seconds=0, reason="等待在项目对话发送启动口令",
             rounds=0, retries=0, stalls=0, accepted=None, red=None, last=[], seen=[], due=None,
             lease=None, chain=0, inject=True, pre=None, prevStop=None, lastInput="", lastAt=time.time())
    with connection() as db:
        if db.execute("SELECT 1 FROM runs WHERE root=? AND status!='stopped'",(os.path.normcase(str(root)),)).fetchone():
            raise ValueError("此项目已有运行，可在控制面板中暂停、恢复或停止")
    try:
        ev.baseline(r)
        with connection(True) as db:
            if db.execute("SELECT 1 FROM runs WHERE root=? AND status!='stopped'",(os.path.normcase(str(root)),)).fetchone():
                raise ValueError("另一运行已先开启，请回到面板查看")
            event(db,r,"armed",{"baseline":r["base"],"protected":list(r["pins"])+list(r["externalPins"])})
            save(db,r)
    except Exception:
        directory=rundir(r).resolve()
        if directory.is_dir() and directory.parent==(ev.HOME/"runs").resolve() and directory.name==r["id"]:
            shutil.rmtree(directory)
        raise
    return r


def queue(r, why, delay=3):
    r["due"] = dict(id=uuid.uuid4().hex[:12], state="queued", at=time.time()+delay, why=why)
    r["chain"] = 0


def control(rid, action, add_calls=0, add_minutes=0):
    with connection(True) as db:
        r = load(db,rid)
        if action=="pause" and r["status"] in ("armed","running"):
            set_status(db,r,"paused","手动暂停")
        elif action=="stop" and r["status"]!="stopped":
            set_status(db,r,"stopped","手动停止")
        elif action in {"resume","rebind"} and r["status"]=="paused":
            if budget(r):
                raise ValueError("请先在面板明确追加预算，再恢复")
            ev.guard(r)
            if action=="rebind" and r["conv"]:
                db.execute("INSERT OR REPLACE INTO retired VALUES(?,?,?)",(r["conv"],r["id"],r["lastInput"]))
                r.update(conv=None,bindToken=uuid.uuid4().hex[:12])
            r.update(status="running" if r["conv"] else "armed", since=time.time() if r["conv"] else 0,
                     reason="从上次验收恢复" if r["conv"] else "等待启动口令", retries=0, stalls=0,
                     chain=0, inject=True, pre=None, prevStop=None, epoch=r["epoch"]+1, lastAt=time.time(),
                     waiting=False,backgroundPolls=0)
            if r["conv"]:
                queue(r,"手动恢复")
            event(db,r,action)
            save(db,r)
        elif action=="extend":
            if r["status"]=="stopped" or min(add_calls,add_minutes)<0 or max(add_calls,add_minutes)==0:
                raise ValueError("仅能为未停止的运行追加正数额度")
            r["limits"]["calls"] += add_calls
            r["limits"]["minutes"] += add_minutes
            event(db,r,"extend",{"calls":add_calls,"minutes":add_minutes})
            save(db,r)
        elif action not in ("pause","stop") or (action=="pause" and r["status"]!="paused"):
            raise ValueError("当前状态不支持此操作")
        return r


def context(r):
    s = summary(r)
    failed = [f'{c["id"]} {c["issue"]} {c["output"][-420:]}' for c in r["last"] if not c["ok"]]
    protected = list(r["pins"])
    instruction = ("逐项实现尚未通过的行为，从真实入口复现，保留原测试强度。"
                   if not r["accepted"] else
                   "现有任务已验收。只在总体目标内检查用户路径、边界输入和回归。发现有意义的问题时，"
                   "先只新增能被既有 test 命令发现的回归测试，保持实现不变，让控制器在结束本轮时记录真实的断言失败。"
                   "下一轮再修实现。没有可复现缺陷就结束本轮让控制器计数，勿反复润色。")
    if r["red"]:
        instruction = "已独立复现回归。保留新增测试，修复实际实现并从真实入口验证。"
    task_lines = s["tasks"]
    # Always keep pending tasks first in a compact hand-off.
    task_lines.sort(key=lambda x:x.startswith("[通过]"))
    return (f'总体目标：{s["goal"]}\n项目：{r["root"]}\n任务：\n'+"\n".join(task_lines)[:3400]+
            "\n验收命令："+", ".join(c["id"]+" ("+c["kind"]+")" for c in r["plan"]["checks"])+
            "\n最近验收："+("；".join(failed)[:1500] or ("已通过" if r["last"] else "尚未运行"))+
            "\n固定验收文件："+", ".join(protected[:10])+
            f'\n检查点：{r["accepted"] or r.get("partial") or r["base"]}；已调用 {r["calls"]}/{r["limits"]["calls"]}。'+
            "\n"+instruction+" 下一步直接执行；不要修改控制器、验收策略、凭据或权限配置。只能引用实际观察到的结果。")


def pathkey(path):
    if path.lower().startswith("file:"):
        uri = urlparse(path)
        path = ("//"+uri.netloc if uri.netloc else "") + unquote(uri.path)
        if re.match(r"^/[a-z]:",path,re.I):
            path = path[1:]
    return os.path.normcase(str(Path(path).resolve()))


def neutral(phase):
    return {"decision":"allow"} if phase=="tool" else ({"decision":"stop"} if phase=="stop" else {})


def block(phase, reason):
    if phase=="pre":
        return {"terminationBehavior":"terminate","injectSteps":[{"errorMessage":{"userMessage":reason}}]}
    if phase=="tool":
        return {"decision":"deny","reason":reason}
    return {"decision":"stop","reason":reason}


def locate(db, phase, p):
    cid = p.get("conversationId","")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}",cid):
        return None
    user_input = p.get("lastUserInput","") or ""
    marker = re.search(r"(?m)^\s*AGDEV START ([0-9a-f]{16})(?:\s|$)",user_input)
    row = db.execute("SELECT data FROM runs WHERE conv=? ORDER BY rowid DESC LIMIT 1",(cid,)).fetchone()
    retired=(db.execute("SELECT run,lastInput FROM retired WHERE conv=?",(cid,)).fetchone()
             if not row or json.loads(row[0])["status"]=="stopped" else None)
    if marker and phase in {"pre","stop"} and (not row or json.loads(row[0])["status"]=="stopped"):
        candidate = db.execute("SELECT data FROM runs WHERE id=? AND status='armed'",(marker[1],)).fetchone()
        if candidate:
            r = json.loads(candidate[0])
            if (retired and retired[0]==r["id"]) or (r.get("bindToken") and binding(r) not in user_input.splitlines()):
                return None if not retired else {"id":retired[0],"lastInput":retired[1],"status":"stopped","reason":"运行已转移到新对话"}
            mounted = {pathkey(w) for w in (p.get("workspacePaths") or []) if isinstance(w,str)}
            if pathkey(r["root"]) not in mounted:
                r["reason"]="启动口令到了，但当前对话未挂载所选目录。请使用项目内的本地工作区对话。"
                event(db,r,"binding-rejected",{"workspaces":list(mounted)})
                save(db,r)
                return None
            r.update(conv=cid,status="running",since=time.time(),reason="已连接 Antigravity",lastAt=time.time())
            event(db,r,"bound",{"conversation":cid,"surface":p.get("modelName","")})
            save(db,r)
            return r
    if retired and (not row or signature(user_input.strip())==retired[1] or retired[0] in user_input.split()):
        return {"id":retired[0],"lastInput":retired[1],"status":"stopped","reason":"运行已转移到新对话"}
    return json.loads(row[0]) if row else None


def signature(*parts):
    return hashlib.sha256(json.dumps(parts,ensure_ascii=True).encode()).hexdigest()


def host_messages(cid):
    # Read only the selected desktop conversation, from the app-owned location.
    # A model quoting a ticket in its own output cannot acknowledge delivery.
    if not re.fullmatch(r"[a-f0-9-]{36}",cid or "",re.I):
        return []
    log=Path.home()/".gemini"/"antigravity"/"brain"/cid/".system_generated"/"logs"/"transcript.jsonl"
    try:
        with log.open("rb") as stream:
            stream.seek(0,2)
            start=max(0,stream.tell()-131072)
            stream.seek(start)
            if start:
                stream.readline()
            lines=stream.read().splitlines()
    except OSError:
        return []
    out=[]
    for line in lines[-100:]:
        try:
            row=json.loads(line)
        except (ValueError,UnicodeDecodeError):
            continue
        if isinstance(row,dict):
            out.append(row)
    return out


def delivered(r, rows):
    due=r["due"]
    if not due:
        return False
    marker="content=AGDEV WAKE "+r["id"]+" "+due["id"]
    return any(row.get("type")=="SYSTEM_MESSAGE" and row.get("source")=="SYSTEM" and
               marker in str(row.get("content","")) for row in rows)


def host_problem(value):
    if re.search(r"quota|resource.?exhausted|rate.?limit|too many requests|\b429\b|额度|配额",value,re.I):
        return "服务额度或速率限制"
    if re.search(r"permission|prohibit|forbidden|unauth|access.?denied|approval|policy.block|\b40[13]\b|权限|授权|审批",value,re.I):
        return "权限或授权阻塞"
    if re.search(r"cancel|interrupt|user.stop|user_abort|aborted.by.user|手动停止",value,re.I):
        return "用户或宿主已中断"
    return ""


def tool_gate(db,r,p):
    call=p.get("toolCall") or {}
    name=call.get("name","")
    args=call.get("args") or {}
    if name=="ask_permission":
        set_status(db,r,"paused","智能体请求权限，请在 Antigravity 审阅并手动恢复")
        return {"decision":"allow"}  # The host still owns the actual permission request.
    if elapsed(r)>=r["limits"]["minutes"]*60:
        set_status(db,r,"paused","本次运行时间预算已用完")
        return block("tool",r["reason"])
    reason=""
    if name in {"write_to_file","replace_file_content","multi_replace_file_content","write_file","edit_file"}:
        target=args.get("TargetFile") or args.get("path") or args.get("file_path")
        if target:
            root=Path(r["root"])
            path=(root/target).resolve()
            art=Path.home()/".gemini"/"antigravity"/"brain"/r["conv"]
            if path.is_relative_to(root):
                rel=path.relative_to(root).as_posix()
                protected={n.casefold() for n in r["pins"]}
                scope=r["plan"]["scope"]
                if rel.casefold() in protected or rel.lower().startswith(".git/") or rel.lower()==".agents/hooks.json":
                    reason="此文件已固定。请保留验收基线，新增独立回归测试或修复实际实现。"
                elif "." not in scope and not any(path.is_relative_to(root/s) for s in scope):
                    reason="此路径超出已登记的项目范围"
            elif not (path.is_relative_to(art) and not path.is_relative_to(art/".system_generated")):
                reason="此文件不在本次开发的项目范围内"
    if name=="run_command":
        command=str(args.get("CommandLine") or args.get("command") or "").lower().replace("\\","/")
        if any(word in command for word in ("antigravitydevcontroller","agdev_store","setup_controller.py",
                                            ".gemini/config/hooks.json",".gemini/config/sidecars/local-persistent-development")) or re.search(
                                                r"controller\.py[\"']?\s+(?:stop|pause|resume|rebind|extend|hook|start)\b",command):
            reason="手动控制和验收状态由项目操作者管理"
    if reason:
        event(db,r,"tool-denied",{"tool":name,"reason":reason})
        return block("tool",reason)
    return neutral("tool")


def hook(phase, p):
    if not DB.exists():
        return neutral(phase)
    with connection(True) as db:
        r = locate(db,phase,p)
        if not r:
            return neutral(phase)
        msg = (p.get("lastUserInput") or "").strip()
        msg_hash = signature(msg)
        if r["status"]=="stopped":
            if msg_hash==r["lastInput"] or msg.startswith(("AGDEV WAKE "+r["id"],binding(r))):
                return block(phase,r["reason"])
            return neutral(phase)
        if r["status"]=="paused":
            return block(phase,r["reason"])
        if msg in ("暂停自主开发","停止自主开发") and phase in ("pre","stop"):
            r["lastInput"]=msg_hash
            set_status(db,r,"paused" if msg.startswith("暂停") else "stopped",msg)
            return block(phase,msg)
        mounted = {pathkey(w) for w in (p.get("workspacePaths") or []) if isinstance(w,str)}
        if pathkey(r["root"]) not in mounted:
            set_status(db,r,"paused","宿主工作区已变更，请恢复原工作区")
            return block(phase,r["reason"])
        r["lastAt"]=time.time()
        if phase=="tool":
            reply=tool_gate(db,r,p)
            save(db,r)
            return reply
        if phase=="pre":
            current = signature(msg_hash,p.get("invocationNum"),p.get("initialNumSteps"),r["rounds"])
            if current==r["pre"]:
                return r.get("preReply",{})
            if budget(r):
                set_status(db,r,"paused",budget(r))
                return block(phase,r["reason"])
            due=r["due"]
            if due and (msg.startswith("AGDEV WAKE "+r["id"]+" "+due["id"]) or
                        (due["state"]!="queued" and delivered(r,host_messages(r["conv"])))):
                event(db,r,"wake-ack",{"ticket":due["id"]})
                r["due"]=None
                r["inject"]=True
            elif due and due["state"] in ("sending","sent") and msg_hash!=r["lastInput"]:
                # A fresh human turn also takes ownership of the outstanding handoff.
                r["due"]=None
                r["inject"]=True
            elif due and due["state"]=="queued":
                # The host continued on its own before a wakeup was sent.
                r["due"]=None
                r["inject"]=True
            r.update(calls=r["calls"]+1, pre=current, lastInput=msg_hash)
            reply={}
            if r["inject"] or r["calls"]%24==0:
                reply={"injectSteps":[{"systemMessage":{"systemMessage":context(r)}}]}
                r["inject"]=False
            r["preReply"]=reply
            event(db,r,"invocation",{"number":r["calls"],"context":bool(reply)})
            save(db,r)
            return reply
        reason=str(p.get("terminationReason") or "").lower()
        error=str(p.get("error") or "")
        key=signature(r["pre"],msg_hash,p.get("executionNum"),reason,error,p.get("fullyIdle"))
        if r["prevStop"] and r["prevStop"]["key"]==key:
            return r["prevStop"]["reply"]
        problem=host_problem(reason+" "+error)
        if problem:
            set_status(db,r,"paused",problem)
            return block(phase,problem)
        if error or reason in {"error","model_error","max_steps_exceeded"}:
            r["retries"]+=1
            if r["retries"]>r["limits"]["retries"]:
                set_status(db,r,"paused","异常重试次数已用完："+reason)
                return block(phase,r["reason"])
            queue(r,"从异常后的检查点恢复",min(60,4*2**min(r["retries"]-1,4)))
            event(db,r,"retry",{"attempt":r["retries"],"termination":reason,"delayUntil":r["due"]["at"]})
            reply=neutral("stop")
            r["prevStop"]={"key":key,"reply":reply}
            save(db,r)
            return reply
        if reason not in ("model_stop","no_tool_call","model_requested_stop","completed","end_turn"):
            set_status(db,r,"paused","宿主结束原因需要检查："+(reason or "缺失"))
            return block(phase,r["reason"])
        if p.get("fullyIdle") is not True:
            if p.get("fullyIdle") is not False:
                set_status(db,r,"paused","宿主没有给出完整的空闲状态")
                return block(phase,r["reason"])
            r.update(reason="等待 Antigravity 的后台任务结束",waiting=True)
            event(db,r,"background-pending")
            r["prevStop"]={"key":key,"reply":neutral(phase)}
            save(db,r)
            return neutral(phase)
        if r["lease"]:
            # Another Stop owns verification. Its durable result controls any continuation.
            return neutral(phase)
        token=uuid.uuid4().hex
        r.update(lease={"token":token,"at":time.time()},waiting=False,backgroundPolls=0)
        r["lastInput"]=msg_hash
        event(db,r,"stop",{"termination":reason,"execution":p.get("executionNum"),"idle":True})
        save(db,r)
    deadline=ev.DEADLINE.set(time.monotonic()+550)
    try:
        return verify_stop(r,token,key)
    finally:
        ev.DEADLINE.reset(deadline)


def verify_stop(r,token,key):
    def cancelled():
        with connection() as db:
            current=load(db,r["id"])
            return (current["lease"] or {}).get("token")!=token or elapsed(current)>=current["limits"]["minutes"]*60
    try:
        ev.guard(r)
        tree=ev.snapshot(r)
        results=[]
        for check in r["plan"]["checks"]:
            if cancelled():
                break
            results.append(ev.run_check(r,check,cancelled))
        ev.guard(r)
        if tree!=ev.snapshot(r):
            raise ValueError("验收期间项目内容发生变更，证据与检查点不一致")
        with connection(True) as db:
            current=load(db,r["id"])
            if (current["lease"] or {}).get("token")!=token:
                return neutral("stop")
            r=current
            r.update(lease=None,rounds=r["rounds"]+1,last=results,retries=0)
            event(db,r,"verification",{"tree":tree,"checks":results,"round":r["rounds"]})
            if len(results)!=len(r["plan"]["checks"]):
                set_status(db,r,"paused","运行时间预算已用完，验收中断")
                return neutral("stop")
            made_progress=assess(db,r,tree,results)
            r["stalls"]=0 if made_progress else r["stalls"]+1
            if budget(r) or r["stalls"]>=r["limits"]["stalls"]:
                set_status(db,r,"paused",budget(r) or f'连续 {r["stalls"]} 轮没有新的可验证进展')
                reply=neutral("stop")
            elif r["chain"]>=1:
                queue(r,"按检查点继续当前目标")
                event(db,r,"handoff",{"ticket":r["due"]["id"]})
                reply=neutral("stop")
            else:
                r["chain"]+=1
                reply={"decision":"continue","reason":context(r)}
                event(db,r,"continue",{"round":r["rounds"]})
            r["prevStop"]={"key":key,"reply":reply}
            save(db,r)
            return reply
    except Exception as exc:
        with connection(True) as db:
            current=load(db,r["id"])
            if (current["lease"] or {}).get("token")==token:
                current.update(lease=None,last=[])
                message="独立验收中止："+str(exc)[:450]
                if isinstance(exc,(OSError,subprocess.TimeoutExpired)) and not isinstance(exc,PermissionError):
                    current["retries"]+=1
                    if current["retries"]<=current["limits"]["retries"] and not budget(current):
                        queue(current,"重试中断的独立验收",min(60,4*2**min(current["retries"]-1,4)))
                        current.update(reason=message,prevStop={"key":key,"reply":neutral("stop")})
                        event(db,current,"verifier-retry",{"attempt":current["retries"],"reason":message})
                        save(db,current)
                        return neutral("stop")
                set_status(db,current,"paused",message)
        return neutral("stop")


def assess(db,r,tree,results):
    passed={c["id"] for c in results if c["ok"]}
    fresh=passed-set(r["seen"])
    r["seen"]=sorted(set(r["seen"]) | passed)
    green=all(c["ok"] for c in results)
    if green and (not r["accepted"] or r["red"]):
        parent=r["accepted"] or r.get("partial") or r["base"]
        if r["red"]:
            changes=ev.changed(r,r["red"]["tree"],tree)
            if not any(not ev.matches(n,r["plan"]["testGlobs"]) for _,n in changes):
                r["reason"]="回归测试转绿，但缺少实现变更"
                return False
        r["pins"].update(ev.pins(r))
        checkpoint=ev.commit(r,tree,"Accepted round "+str(r["rounds"]),parent)
        event(db,r,"checkpoint",{"commit":checkpoint,"parent":parent,"finding":r["red"]})
        if r["red"]:
            r.setdefault("findings",[]).append(r["red"] | {"checkpoint":checkpoint})
        r.update(accepted=checkpoint,red=None,reason="任务已验收，继续在目标范围内寻找可复现问题")
        return True
    if not green and r["accepted"] and not r["red"]:
        changes=ev.changed(r,r["accepted"],tree)
        new_tests=[Path(n).stem.casefold() for _,n in changes]
        failures=[c for c in results if not c["ok"]]
        if (changes and all(k=="A" and ev.matches(n,r["plan"]["testGlobs"]) for k,n in changes)
                and all(c["kind"]=="test" and c["assertion"] for c in failures)
                and any(stem in c["output"].casefold() for stem in new_tests for c in failures)):
            r["red"]={"tree":tree,"files":[n for _,n in changes],"round":r["rounds"]}
            r["pins"].update(ev.pins(r))
            event(db,r,"regression-reproduced",r["red"])
            r["reason"]="新回归已独立复现，等待修复"
            return True
    r["reason"]="继续寻找可复现的目标内缺陷" if green else "仍有验收未通过"
    if fresh and not r["accepted"]:
        parent=r.get("partial") or r["base"]
        if ev.changed(r,parent,tree) and set(r["seen"])<=passed:
            r["partial"]=ev.commit(r,tree,"Partial progress; pending checks remain",parent)
            event(db,r,"partial-checkpoint",{"commit":r["partial"],"passed":sorted(passed)})
        return True
    return False
