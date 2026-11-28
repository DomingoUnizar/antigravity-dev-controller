import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parent))
from engine import block, control, hook, locate, neutral, start
from storage import DB, HOME, connection, history, initialize, load, set_status, summary


def main():
    parser=argparse.ArgumentParser(description="Antigravity 自主开发控制器")
    sub=parser.add_subparsers(dest="cmd",required=True)
    h=sub.add_parser("hook")
    h.add_argument("phase",choices=["stop","pre","tool"])
    sub.add_parser("service")
    sub.add_parser("panel")
    sub.add_parser("list")
    create=sub.add_parser("start")
    create.add_argument("project")
    create.add_argument("plan")
    for name in ["pause","resume","rebind","stop","status","history","extend"]:
        p=sub.add_parser(name)
        p.add_argument("id")
        if name=="extend":
            p.add_argument("--calls",type=int,default=0)
            p.add_argument("--minutes",type=int,default=0)
    args=parser.parse_args()
    if args.cmd=="hook":
        payload={}
        try:
            payload=json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
            result=hook(args.phase,payload)
        except Exception as exc:
            # Fail closed for a recognized controlled conversation; let unrelated chats proceed.
            result=neutral(args.phase)
            if DB.exists():
                try:
                    with connection(True) as db:
                        r=locate(db,args.phase,payload)
                        if r and r["status"] in {"armed","running","paused"}:
                            reason="控制器异常："+type(exc).__name__+" "+str(exc)[:300]
                            set_status(db,r,"paused",reason)
                            result=block(args.phase,reason)
                except Exception:
                    if str(payload.get("lastUserInput","")).strip().startswith(("AGDEV START ","AGDEV WAKE ")):
                        result=block(args.phase,"控制器状态暂时不可用")
            print("Controller: "+type(exc).__name__,file=sys.stderr)
        # ASCII JSON is valid UTF-8 and is stable across Windows console code pages.
        sys.stdout.buffer.write(json.dumps(result,ensure_ascii=True).encode("ascii")+b"\n")
        return
    if args.cmd=="service":
        from service import serve
        serve()
        return
    if args.cmd=="panel":
        from panel import show
        show()
        return
    initialize()
    if args.cmd=="start":
        result=summary(start(args.project,json.loads(Path(args.plan).read_text(encoding="utf-8-sig"))))
    elif args.cmd in ("pause","resume","rebind","stop","extend"):
        result=summary(control(args.id,args.cmd,getattr(args,"calls",0),getattr(args,"minutes",0)))
    else:
        with connection() as db:
            if args.cmd=="list":
                result=[summary(json.loads(row[0])) for row in db.execute("SELECT data FROM runs ORDER BY rowid DESC")]
            elif args.cmd=="history":
                result=history(db,args.id,200)
            else:
                result=summary(load(db,args.id))
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    try:
        main()
    except (ValueError,OSError,KeyError,RuntimeError) as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(2)
