import fnmatch
from contextvars import ContextVar
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from storage import DEFAULT_LIMITS, HOME, rundir


HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TESTS = ["test_*.py", "*_test.py", "*.test.*", "*.spec.*", "tests/*", "test/*", "*/tests/*", "*/test/*"]
CONFIGS = [".gitignore", ".gitattributes", "package.json", "pyproject.toml", "pytest.ini",
           "tox.ini", "setup.cfg", "jest.config.*", "vitest.config.*", "playwright.config.*",
           "conftest.py", "tsconfig*.json"]
IGNORE = [".git/", ".venv/", "venv/", "node_modules/", "__pycache__/", "*.pyc", ".pytest_cache/",
          ".mypy_cache/", ".ruff_cache/", "dist/", "build/", "coverage/", ".coverage", ".next/",
          "Saved/", "Intermediate/", "DerivedDataCache/", ".godot/", ".env", ".env.*", "*.pem", "*.key",
          "*.pfx", "*.p12", ".ssh/", ".aws/"]
ASSERTION = r"AssertionError|AssertionFailedError|assertion failed|(?s:\bexpected\b.{0,400}\b(?:received|actual|got)\b)"
DEADLINE=ContextVar("verification_deadline",default=None)


def remaining(limit):
    end=DEADLINE.get()
    if end is None:
        return limit
    seconds=end-time.monotonic()
    if seconds<=0:
        raise TimeoutError("整轮验收已到达宿主时间上限")
    return min(limit,seconds)


def matches(name, patterns):
    return any(fnmatch.fnmatchcase(name.casefold(), p.casefold()) or
               name.casefold().startswith(p.rstrip("/").casefold()+"/") for p in patterns)


def relative(value):
    p = Path(value)
    if not isinstance(value, str) or not value.strip() or p.drive or p.root or ".." in p.parts or value.startswith(":"):
        raise ValueError(f"需要项目内的相对路径：{value}")
    return value.replace("\\", "/")


def validate(plan, root):
    if not root.is_dir() or root == Path(root.anchor) or HOME.is_relative_to(root) or root.is_relative_to(HOME):
        raise ValueError("请选择独立的项目目录")
    if not isinstance(plan.get("goal"), str) or not 1 <= len(plan["goal"].strip()) <= 2500:
        raise ValueError("总体目标须为 1–2500 字")
    limits = DEFAULT_LIMITS | plan.get("limits", {})
    if set(limits) != set(DEFAULT_LIMITS) or any(type(v) != int or v < (0 if k=="retries" else 1) for k,v in limits.items()):
        raise ValueError("预算必须是有效的整数")
    checks = plan["checks"]
    if not isinstance(checks, list) or not 2 <= len(checks) <= 32:
        raise ValueError("至少分别设置一项测试和实际运行验收")
    ids = set()
    for c in checks:
        cid = c["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", cid) or cid in ids:
            raise ValueError("检查 ID 须唯一，只含英文、数字、下划线或短横线")
        ids.add(cid)
        if c["kind"] not in {"test","runtime"} or not isinstance(c["argv"],list) or not c["argv"]:
            raise ValueError(f"{cid} 的类型或参数列表无效")
        if not all(isinstance(a,str) and "\0" not in a for a in c["argv"]):
            raise ValueError(f"{cid} 含无效命令参数")
        exe = c["argv"][0]
        if exe == "{python}":
            exe = sys.executable
            if Path(exe).name.lower() == "pythonw.exe":
                exe = str(Path(exe).with_name("python.exe"))
        elif not Path(exe).is_absolute() and ("/" in exe or "\\" in exe):
            exe = str((root / relative(exe)).resolve())
        found = shutil.which(exe)
        if not found:
            raise ValueError(f"找不到验收程序：{exe}")
        c["argv"][0] = str(Path(found).resolve())
        if not isinstance(c.get("expect"),str) or not c["expect"].strip():
            raise ValueError(f"{cid} 需要填写能证明成功的输出表达式")
        if re.compile(c["expect"], re.MULTILINE).search(""):
            raise ValueError(f"{cid} 的通过条件会匹配空输出")
        if re.compile(c.get("failurePattern", ASSERTION), re.I).search(""):
            raise ValueError(f"{cid} 的断言失败表达式会匹配空输出")
        c.setdefault("timeout", 60)
        if type(c["timeout"]) != int or not 1 <= c["timeout"] <= 480:
            raise ValueError("每项验收可用 1–480 秒")
    if {c["kind"] for c in checks} != {"test","runtime"} or sum(c["timeout"] for c in checks)>480:
        raise ValueError("需包含测试和实际运行，整组超时上限为 480 秒")
    if not 1 <= len(plan["tasks"]) <= 60:
        raise ValueError("请填写 1–60 项可验收任务")
    for task in plan["tasks"]:
        if not isinstance(task["title"],str) or not task["title"].strip() or len(task["title"])>400 or not isinstance(task["checks"],list) or not task["checks"] or not set(task["checks"])<=ids:
            raise ValueError("每项任务都需要标题和已定义的检查 ID")
    external=plan.get("trustedFiles",[])
    if not isinstance(external,list) or not all(isinstance(x,str) and Path(x).is_absolute() and Path(x).is_file() for x in external):
        raise ValueError("trustedFiles 应为已存在的独立验收文件的绝对路径")
    plan["trustedFiles"]=[str(Path(x).resolve()) for x in external]
    for key, default in (("scope", ["."]), ("protect", []), ("testGlobs", TESTS)):
        values = plan.get(key, default)
        if not isinstance(values,list) or (key!="protect" and not values):
            raise ValueError(f"请填写 {key}")
        plan[key] = [relative(x) for x in values]
    for path in plan["scope"]:
        target = (root/path).resolve()
        if not target.is_relative_to(root) or not target.exists():
            raise ValueError(f"验收范围不在项目内或尚不存在：{path}")
    return limits


def git(r, *args, raw=False):
    repo = rundir(r) / "checkpoints.git"
    env = {k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME="Antigravity Controller", GIT_COMMITTER_NAME="Antigravity Controller",
               GIT_AUTHOR_EMAIL="controller@localhost", GIT_COMMITTER_EMAIL="controller@localhost")
    command = [shutil.which("git") or "git", "--git-dir="+str(repo), "--work-tree="+r["root"],
               "-c","core.autocrlf=false","-c","core.hooksPath="+str(rundir(r)/"no-hooks"), *args]
    proc = subprocess.run(command, cwd=r["root"], env=env, capture_output=True, timeout=remaining(100), creationflags=HIDDEN)
    if proc.returncode:
        raise RuntimeError("Git: " + proc.stderr.decode("utf-8","replace")[-900:])
    return proc.stdout if raw else proc.stdout.decode("utf-8","replace").strip()


def snapshot(r):
    git(r, "--literal-pathspecs","add","-A","--",*r["plan"]["scope"])
    return git(r,"write-tree")


def files(r):
    return [os.fsdecode(s) for s in git(r,"ls-files","-z",raw=True).split(b"\0") if s]


def blob(root, name):
    path = root / name
    if not path.is_file() or not path.resolve().is_relative_to(root) or path.is_symlink():
        raise ValueError(f"固定验收文件不可用：{name}")
    with path.open("rb") as fh:
        digest=hashlib.sha256()
        while part:=fh.read(1024*1024):
            remaining(1)
            digest.update(part)
        return digest.hexdigest()


def pins(r, initial=False):
    root = Path(r["root"])
    names = files(r)
    explicit = r["plan"]["protect"]
    if initial:
        for pattern in explicit:
            if not any(matches(n,[pattern]) for n in names):
                raise ValueError(f"固定验收文件在检查点范围中没有匹配项：{pattern}")
    return {n:blob(root,n) for n in names if matches(n, explicit+r["plan"]["testGlobs"]) or
            matches(Path(n).name,CONFIGS) or matches(n,CONFIGS)}


def guard(r):
    root = Path(r["root"])
    for name,digest in r["pins"].items():
        if blob(root,name)!=digest:
            raise ValueError(f"固定验收文件发生变更：{name}")
    for name,digest in r.get("externalPins",{}).items():
        path=Path(name)
        if blob(path.parent,path.name)!=digest:
            raise ValueError(f"独立验收文件发生变更：{name}")


def commit(r, tree, note, parent=None):
    oid = git(r, "commit-tree",tree,*(["-p",parent] if parent else []),"-m",note)
    # Immutable references keep a committed snapshot reachable even after an interrupted DB transaction.
    git(r,"update-ref","refs/checkpoints/"+oid,oid)
    return oid


def baseline(r):
    repo = rundir(r)/"checkpoints.git"
    repo.parent.mkdir(parents=True,exist_ok=True)
    subprocess.run(["git","init","--bare","--quiet",str(repo)],check=True,creationflags=HIDDEN)
    (repo/"info"/"exclude").write_text("\n".join(IGNORE)+"\n",encoding="utf-8")
    tree = snapshot(r)
    r["pins"] = pins(r, True)
    r["externalPins"]={name:blob(Path(name).parent,Path(name).name) for name in r["plan"]["trustedFiles"]}
    has_fixed_test=bool(r["plan"]["protect"] or r["externalPins"] or
                        any(matches(name,r["plan"]["testGlobs"]) for name in r["pins"]))
    inline=all(any(a in {"-c","-e","--eval","-Command"} for a in c["argv"][1:]) for c in r["plan"]["checks"] if c["kind"]=="test")
    if not has_fixed_test and not inline:
        raise ValueError("请选择固定的测试文件。空项目可选择项目外的独立验收脚本，或在计划内给出固定断言")
    r["base"] = commit(r,tree,"Baseline before development")


def changed(r, before, after):
    fields = git(r,"diff-tree","-r","--name-status","--no-renames","-z",before,after,raw=True).split(b"\0")
    return [(fields[i].decode(),os.fsdecode(fields[i+1])) for i in range(0,len(fields)-1,2)]


def run_check(r, c, cancelled):
    from winjob import child_job
    started = time.monotonic()
    timeout=remaining(c["timeout"])
    limit = 1024*1024
    tail = bytearray()
    digest = hashlib.sha256()
    size = 0
    env = {k:v for k,v in os.environ.items() if not k.startswith(("ANTIGRAVITY_", "AGDEV_"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", NO_COLOR="1")
    worker = Path(__file__).with_name("check_worker.py")
    proc = subprocess.Popen([sys.executable,"-I","-X","utf8",str(worker)],cwd=r["root"],env=env,
                            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,creationflags=HIDDEN)
    def receive():
        nonlocal size
        while block := proc.stdout.read(65536):
            digest.update(block)
            size += len(block)
            tail.extend(block)
            if len(tail)>limit:
                del tail[:-limit]
    thread = threading.Thread(target=receive,daemon=True)
    issue = ""
    try:
        with child_job(proc):
            thread.start()
            proc.stdin.write(json.dumps(c["argv"],ensure_ascii=True).encode("ascii"))
            proc.stdin.close()
            while proc.poll() is None:
                if cancelled():
                    issue = "验收已取消"
                    break
                if time.monotonic()-started >= timeout:
                    issue = "验收超时"
                    break
                time.sleep(.12)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        if thread.ident:
            thread.join(timeout=5)
        proc.stdout.close()
        if not proc.stdin.closed:
            proc.stdin.close()
    output = bytes(tail).decode("utf-8","replace").replace("\r\n","\n")
    if size>limit:
        issue = issue or "输出超过 1 MiB，需缩短验收输出"
    ok = not issue and proc.returncode==0 and bool(re.search(c["expect"],output,re.MULTILINE))
    if not ok and not issue:
        issue = "退出码非零" if proc.returncode else "缺少约定的成功输出"
    return {"id":c["id"], "kind":c["kind"], "ok":ok, "exit":proc.returncode,
            "seconds":round(time.monotonic()-started,2),"sha256":digest.hexdigest(),"issue":issue,
            "assertion": bool(issue=="退出码非零" and re.search(c.get("failurePattern",ASSERTION),output,re.I)),
            "output":output[-1600:]}
