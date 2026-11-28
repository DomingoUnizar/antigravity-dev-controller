import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parent))
from storage import GROUP, HOME, connection, initialize

SRC=Path(__file__).resolve().parent
CONFIG=Path(os.environ.get("AGDEV_CONFIG") or Path.home()/".gemini"/"config")
MANIFEST=HOME/"installed.json"
SIDECAR=CONFIG/"sidecars"/GROUP/"sidecar.json"
MODULES=["storage.py","evidence.py","check_worker.py","winjob.py","engine.py","service.py","controller.py","panel.py","open_panel.pyw","setup_controller.py"]


def shortcut(path, python, script, remove=False):
    # Use the Windows shortcut format so the panel opens without a console window.
    args=os.environ | {"AGDEV_LINK":str(path),"AGDEV_PY":str(python.with_name("pythonw.exe")),"AGDEV_PANEL":str(script)}
    op=("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:AGDEV_LINK)\n"
        "if ((Test-Path -LiteralPath $env:AGDEV_LINK) -and "
        "($s.Description -ne 'Antigravity Dev Controller')) { throw 'Shortcut name already in use' }\n")
    if remove:
        op+="if (Test-Path -LiteralPath $env:AGDEV_LINK) { Remove-Item -LiteralPath $env:AGDEV_LINK }"
    else:
        op+=("$s.TargetPath=$env:AGDEV_PY\n"
             "$s.Arguments='-I -X utf8 \"'+$env:AGDEV_PANEL+'\" panel'\n"
             "$s.Description='Antigravity Dev Controller'\n"
             "$s.WorkingDirectory=(Split-Path -Parent $env:AGDEV_PANEL)\n$s.Save()")
    encoded=base64.b64encode(("$ErrorActionPreference='Stop'\n"+op).encode("utf-16le")).decode()
    subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-EncodedCommand",encoded],
                   env=dict(args),capture_output=True,check=True,creationflags=subprocess.CREATE_NO_WINDOW)


def data(obj):
    return (json.dumps(obj,ensure_ascii=False,indent=2)+"\n").encode("utf-8")


def original(path):
    return path.read_bytes() if path.exists() else None


def parse(raw):
    def unique(items):
        result={}
        for k,v in items:
            if k in result:
                raise ValueError(f"配置含重复键：{k}")
            result[k]=v
        return result
    obj=json.loads(raw.decode("utf-8-sig"),object_pairs_hook=unique) if raw is not None else {}
    if not isinstance(obj,dict):
        raise ValueError("现有配置须为 JSON 对象")
    return obj


def replace(path, before, after):
    if before==after:
        return
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        tmp=Path(f.name)
        if after is not None:
            f.write(after)
        f.flush()
        os.fsync(f.fileno())
    try:
        if original(path)!=before:
            raise RuntimeError(f"配置同时被修改，请重试：{path.name}")
        if after is None:
            path.unlink(missing_ok=True)
        else:
            os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def handler(python, script, phase, timeout):
    exe=python.as_posix()
    path=script.as_posix()
    if re.fullmatch(r"[A-Za-z0-9_./:-]+",exe) and not any(c in path for c in '"$\x60%!'):
        command=f'{exe} -I -X utf8 "{path}" hook {phase}'
    else:
        ps="& '"+str(python).replace("'","''")+"' -I -X utf8 '"+str(script).replace("'","''")+"' hook "+phase
        command="powershell.exe -NoProfile -NonInteractive -EncodedCommand "+base64.b64encode(ps.encode("utf-16le")).decode()
    return {"type":"command","command":command,"timeout":timeout}


def install(remove=False):
    initialize()
    prior=parse(original(MANIFEST))
    if remove and not prior:
        return
    if remove:
        with connection() as db:
            if db.execute("SELECT 1 FROM runs WHERE status!='stopped' LIMIT 1").fetchone():
                raise ValueError("请先在面板停止现有运行")
    python=Path(sys.executable).with_name("python.exe")
    digest=hashlib.sha256()
    for name in MODULES:
        digest.update(name.encode()+b"\0"+(SRC/name).read_bytes())
    version=HOME/"versions"/digest.hexdigest()[:14]
    script=version/"controller.py"
    hooks={"Stop":[handler(python,script,"stop",600)],
           "PreInvocation":[handler(python,script,"pre",15)],
           "PreToolUse":[{"matcher":"*","hooks":[handler(python,script,"tool",15)]}]}
    sidecar={"display_name":"自主开发控制器","description":"在已手动开启的对话中恢复检查点、接续验收轮次",
             "command":str(python),"args":["-I","-X","utf8",str(script),"service"],"restart_policy":"on-failure"}
    hooks_path=CONFIG/"hooks.json"
    config_path=CONFIG/"config.json"
    old_h,old_c,old_s=original(hooks_path),original(config_path),original(SIDECAR)
    H,C=parse(old_h),parse(old_c)
    entries=C.setdefault("sidecars",{})
    if not isinstance(entries,dict):
        raise ValueError("sidecars 配置格式异常")
    old_group=H.get(GROUP,{})
    def handlers(obj):
        return {k:v for k,v in obj.items() if k!="enabled"} if isinstance(obj,dict) else None
    if GROUP in H and (not isinstance(old_group,dict) or handlers(old_group) not in (handlers(prior.get("hooks")),hooks)):
        raise ValueError("同名 Hook 已存在且内容不同")
    if old_s and parse(old_s) not in (prior.get("sidecar"),sidecar):
        raise ValueError("同名后台配置已存在且内容不同")
    if GROUP in entries and not prior:
        raise ValueError("后台配置名称已被占用")
    if remove:
        H.pop(GROUP,None)
        entries.pop(GROUP,None)
    else:
        version.mkdir(parents=True,exist_ok=True)
        for name in MODULES:
            dest=version/name
            source=SRC/name
            if not dest.exists():
                shutil.copyfile(source,dest)
            elif dest.read_bytes()!=source.read_bytes():
                raise ValueError(f"已安装文件内容异常：{name}")
        H[GROUP]=hooks | ({"enabled":old_group["enabled"]} if "enabled" in old_group else {})
        entries.setdefault(GROUP,{"enabled":True})  # Keep host-generated projectId and the user's switch.
    def changed(old,obj):
        return old if old is not None and parse(old)==obj else data(obj)
    wanted_h=changed(old_h,H) if H or not (remove and prior.get("createdHooks")) else None
    changes=[(SIDECAR,old_s,None if remove else changed(old_s,sidecar)),
             (hooks_path,old_h,wanted_h),(config_path,old_c,changed(old_c,C))]
    backup=HOME/"backups"/str(time.time_ns())
    applied=[]
    try:
        for path,old,new in changes:
            if old==new:
                continue
            if old is not None:
                backup.mkdir(parents=True,exist_ok=True)
                (backup/path.name).write_bytes(old)
            replace(path,old,new)
            applied.append((path,new,old))
        launch=HOME/"open.cmd"
        panel=HOME/"open_panel.pyw"
        if not remove:
            replace(panel,original(panel),(SRC/"open_panel.pyw").read_bytes())
            cmd=f'@echo off\r\nstart "" "{python.with_name("pythonw.exe")}" -I -X utf8 "{panel}"\r\n'
            replace(launch,original(launch),cmd.encode("mbcs"))
        old_m=original(MANIFEST)
        manifest={"hooks":hooks,"sidecar":sidecar,"version":str(version),"createdHooks":prior.get("createdHooks",old_h is None)}
        if not os.environ.get("AGDEV_CONFIG"):
            menu=Path(os.environ["APPDATA"])/"Microsoft"/"Windows"/"Start Menu"/"Programs"
            shortcut(menu/"Antigravity 自主开发控制器.lnk",python,panel,remove)
        replace(MANIFEST,old_m,None if remove else data(manifest))
        if remove and launch.exists():
            launch.unlink()
        if remove and panel.exists() and panel.read_bytes()==(SRC/"open_panel.pyw").read_bytes():
            panel.unlink()
    except Exception:
        for path,new,old in reversed(applied):
            if original(path)==new:
                replace(path,new,old)
        raise
    print("已注销控制器；历史记录与检查点已保留" if remove else "已安装："+str(version))


if __name__=="__main__":
    install("--uninstall" in sys.argv)
