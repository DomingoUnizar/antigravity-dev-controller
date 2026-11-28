import ctypes
import json
import os
import time
import tkinter as tk
from ctypes import wintypes as wt
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from engine import control, start
from storage import HOME, binding, connection, history, initialize, load, rundir, summary


STATUS={"armed":"等待连接","running":"运行中","paused":"已暂停","stopped":"已停止"}


def argv(text):
    if not text.strip():
        raise ValueError("请填写验收命令")
    if text.lstrip().startswith("["):
        return json.loads(text)
    api=ctypes.windll.shell32.CommandLineToArgvW
    api.argtypes=[wt.LPCWSTR,ctypes.POINTER(ctypes.c_int)]
    api.restype=ctypes.POINTER(wt.LPWSTR)
    n=ctypes.c_int()
    ptr=api(text.strip(),ctypes.byref(n))
    if not ptr:
        raise ValueError("Windows 命令格式无效")
    try:
        return list(ptr[:n.value])
    finally:
        free=ctypes.windll.kernel32.LocalFree
        free.argtypes=[ctypes.c_void_p]
        free.restype=ctypes.c_void_p
        free(ptr)


def show():
    initialize()
    app=tk.Tk()
    app.title("Antigravity 自主开发控制器")
    app.geometry("920x620")
    app.minsize(770,500)
    app.option_add("*Font",("Microsoft YaHei UI",10))
    container=ttk.Frame(app,padding=14)
    container.pack(fill="both",expand=True)
    tabs=ttk.Notebook(container)
    tabs.pack(fill="both",expand=True)
    dashboard=ttk.Frame(tabs,padding=10)
    form=ttk.Frame(tabs,padding=10)
    tabs.add(dashboard,text="运行与进度")
    tabs.add(form,text="开启新运行")
    tree=ttk.Treeview(dashboard,columns=("status","root","goal"),show="headings",height=5,selectmode="browse")
    for key,title,width in [("status","状态",85),("root","项目",145),("goal","总体目标",460)]:
        tree.heading(key,text=title)
        tree.column(key,width=width,stretch=key=="goal")
    tree.pack(fill="x")
    actions=ttk.Frame(dashboard)
    actions.pack(fill="x",pady=9)
    detail=tk.Text(dashboard,wrap="word",padx=8,pady=6,height=12,state="disabled")
    detail.pack(fill="both",expand=True)
    health=tk.StringVar()
    ttk.Label(dashboard,textvariable=health).pack(anchor="w",pady=4)
    def selected():
        selection=tree.selection()
        if not selection:
            raise ValueError("请先选择一次运行")
        with connection() as db:
            return load(db,selection[0])
    def safe(fn):
        def wrapped():
            try:
                fn()
            except Exception as exc:
                messagebox.showerror("控制器",str(exc),parent=app)
        return wrapped
    def render(*_):
        if not tree.selection():
            value="尚无运行。可在「开启新运行」中选择项目并填写验收标准。"
        else:
            r=selected()
            s=summary(r)
            lines=[s["goal"],s["root"],"",STATUS[s["status"]]+" · "+s["reason"],
                   f'模型调用 {s["calls"]}/{s["limits"]["calls"]}　用时 {s["minutes"]}/{s["limits"]["minutes"]} 分钟　验收 {s["rounds"]} 轮　无进展 {s["stalls"]}/{s["limits"]["stalls"]}',
                   "",*s["tasks"]]
            if s["status"]=="armed":
                lines+=["","复制启动口令，在 Antigravity 的对应项目、本地工作区对话中单独发送。",s["binding"]]
            for c in s["checks"]:
                lines+=["",f'{c["id"]}　{"通过" if c["ok"] else c["issue"]}　退出码 {c["exit"]}　{c["seconds"]} 秒',c["output"].strip()]
            lines+=["","最近验收检查点　"+(s["checkpoint"] or "尚无"),"基线　"+r["base"]]
            value="\n".join(lines)
        if detail.get("1.0","end-1c")!=value:
            detail.configure(state="normal")
            detail.delete("1.0","end")
            detail.insert("1.0",value)
            detail.configure(state="disabled")
    def refresh(choose=None):
        with connection() as db:
            rows=db.execute("SELECT data FROM runs ORDER BY rowid DESC").fetchall()
        for item,(raw,) in enumerate(rows):
            r=json.loads(raw)
            values=(STATUS[r["status"]],Path(r["root"]).name,r["plan"]["goal"])
            if tree.exists(r["id"]):
                tree.item(r["id"],values=values)
            else:
                tree.insert("",item,iid=r["id"],values=values)
        if choose or (not tree.selection() and rows):
            tree.selection_set(choose or json.loads(rows[0][0])["id"])
        hb=HOME/"service.heartbeat"
        online=hb.exists() and time.time()-hb.stat().st_mtime<40
        health.set("Antigravity 后台续接已连接" if online else "尚未收到后台心跳；请打开 Antigravity 并查看自动化中的控制器")
        render()
    def tick():
        refresh()
        app.after(2500,tick)
    def command(action):
        control(selected()["id"],action)
        refresh()
    def copy():
        app.clipboard_clear()
        app.clipboard_append(binding(selected()))
        app.update_idletasks()
        health.set("已复制启动口令")
    def extend():
        r=selected()
        c=simpledialog.askinteger("追加额度","额外模型调用次数",initialvalue=30,minvalue=0,parent=app)
        if c is None:
            return
        m=simpledialog.askinteger("追加额度","额外运行分钟数",initialvalue=30,minvalue=0,parent=app)
        if m is not None:
            control(r["id"],"extend",c,m)
            refresh()
    def rebind():
        control(selected()["id"],"rebind")
        refresh()
        copy()
        messagebox.showinfo("接到新对话","新口令已复制。在同一工作区的新对话中发送后，会接回原任务、额度和检查点。",parent=app)
    def records():
        r=selected()
        with connection() as db:
            entries=history(db,r["id"],200)
        viewer=tk.Toplevel(app)
        viewer.title("验收记录 · "+r["id"])
        area=tk.Text(viewer,wrap="word",width=95,height=27)
        area.pack(fill="both",expand=True)
        for entry in entries:
            stamp=time.strftime("%m-%d %H:%M:%S",time.localtime(entry["time"]))
            area.insert("end",stamp+"　"+entry["kind"]+"\n"+json.dumps(entry["data"],ensure_ascii=False,indent=2)+"\n\n")
        area.configure(state="disabled")
    for title,fn in [("复制启动口令",copy),("暂停",lambda:command("pause")),("恢复",lambda:command("resume")),
                     ("停止",lambda:command("stop")),("换对话",rebind),("追加额度",extend),("验收记录",records),
                     ("检查点目录",lambda:os.startfile(rundir(selected())))]:
        ttk.Button(actions,text=title,command=safe(fn)).pack(side="left",padx=2)
    tree.bind("<<TreeviewSelect>>",render)

    fields={}
    def field(row,key,title):
        ttk.Label(form,text=title).grid(row=row,column=0,sticky="w",pady=4)
        var=tk.StringVar()
        ttk.Entry(form,textvariable=var).grid(row=row,column=1,sticky="ew",padx=5)
        fields[key]=var
        return var
    form.columnconfigure(1,weight=1)
    project=field(0,"project","项目文件夹")
    def pick_root():
        value=filedialog.askdirectory(parent=app)
        if value:
            project.set(value)
    ttk.Button(form,text="选择",command=pick_root).grid(row=0,column=2)
    field(1,"goal","总体目标")
    ttk.Label(form,text="任务清单（每行一项）").grid(row=2,column=0,sticky="nw")
    tasks=tk.Text(form,height=3,wrap="word")
    tasks.grid(row=2,column=1,columnspan=2,sticky="ew",padx=5)
    field(3,"test","测试命令")
    field(4,"testExpect","测试通过时的输出表达式")
    field(5,"runtime","实际入口 / 交互验收命令")
    field(6,"runtimeExpect","运行成功时的输出表达式")
    protected=field(7,"protect","固定验收文件（用 | 分隔）")
    def choose_files():
        base=Path(project.get()).resolve()
        paths=filedialog.askopenfilenames(parent=app,initialdir=base,title="选择固定的测试或独立验收脚本")
        if paths:
            names=[Path(n).resolve() for n in paths]
            protected.set(" | ".join(n.relative_to(base).as_posix() if n.is_relative_to(base) else str(n) for n in names))
    ttk.Button(form,text="选择文件",command=safe(choose_files)).grid(row=7,column=2)
    field(8,"calls","模型调用上限").set("120")
    field(9,"minutes","运行分钟上限").set("180")
    field(10,"stalls","连续无进展上限").set("3")
    ttk.Label(form,text="命令可使用带引号的 Windows 参数；{python} 表示本机 Python。成功输出支持正则表达式。",
              wraplength=650).grid(row=11,column=0,columnspan=3,sticky="w",pady=7)
    def create(plan=None):
        if not project.get().strip():
            raise ValueError("请选择项目文件夹")
        if plan is None:
            val=lambda k: fields[k].get().strip()
            fixed=[x.strip() for x in val("protect").split("|") if x.strip()]
            plan={"goal":val("goal"),"tasks":[{"title":x.strip(),"checks":["test","runtime"]} for x in tasks.get("1.0","end").splitlines() if x.strip()],
                  "checks":[{"id":k,"kind":k,"argv":argv(val(k)),"expect":val(k+"Expect")} for k in ("test","runtime")],
                  "protect":[x for x in fixed if not Path(x).is_absolute()],
                  "trustedFiles":[x for x in fixed if Path(x).is_absolute()],
                  "limits":{k:int(val(k)) for k in ["calls","minutes","stalls"]}}
        r=start(project.get(),plan)
        tabs.select(dashboard)
        refresh(r["id"])
        copy()
        messagebox.showinfo("等待连接","启动口令已复制。请在 Antigravity 中打开所选项目的本地工作区对话，粘贴并发送。",parent=app)
    def import_plan():
        path=filedialog.askopenfilename(parent=app,title="选择可信的验收计划",filetypes=[("JSON","*.json")])
        if path:
            create(json.loads(Path(path).read_text(encoding="utf-8-sig")))
    buttons=ttk.Frame(form)
    buttons.grid(row=12,column=0,columnspan=3,sticky="w")
    ttk.Button(buttons,text="开启并复制启动口令",command=safe(create)).pack(side="left",padx=3)
    ttk.Button(buttons,text="使用 JSON 计划开启",command=safe(import_plan)).pack(side="left",padx=3)
    tick()
    app.mainloop()
