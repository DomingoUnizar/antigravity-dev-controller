import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

src=Path(__file__).parent/"controller-src"
if not src.is_dir():
    src=Path(__file__).resolve().parents[1]
# Keep temporary Git object and ref paths independent of the checkout depth.
tmp=tempfile.TemporaryDirectory(prefix="agdev-tests-")
os.environ["AGDEV_STORE"]=str(Path(tmp.name)/"state")
os.environ["AGDEV_CONFIG"]=str(Path(tmp.name)/"config")
sys.path.insert(0,str(src))
from engine import control, hook, start
from storage import connection, history, load, rundir
from setup_controller import CONFIG, GROUP, install
from service import service_one


def plan(**limits):
    return {"goal":"Double an integer correctly through the command line.",
            "tasks":[{"title":"Handle integer input","checks":["test","run"]}],
            "checks":[{"id":"test","kind":"test","argv":["{python}","-m","unittest","discover"],"expect":"^OK$","timeout":6},
                      {"id":"run","kind":"runtime","argv":["{python}","app.py","5"],"expect":"^10$","timeout":6}],
            "protect":["test_main.py"],"limits":limits}


IMPL="def double(x):\n    return x%s\n\nif __name__ == '__main__':\n    import sys\n    print(double(int(sys.argv[1])))\n"
SUITE="import unittest\nfrom app import double\nclass Check(unittest.TestCase):\n    def test_four(self):\n        self.assertEqual(double(4),8)\n"


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.directory=Path(tmp.name)/("项目 space "+uuid.uuid4().hex[:8])
        self.directory.mkdir()
        self.write("app.py",IMPL%"")
        self.write("test_main.py",SUITE)
        self.cid=str(uuid.uuid4())

    def write(self,name,text):
        (self.directory/name).write_text(text,encoding="utf-8")

    def begin(self,p=None):
        self.r=start(self.directory,p or plan())
        self.payload=dict(conversationId=self.cid,workspacePaths=[str(self.directory)],lastUserInput="AGDEV START "+self.r["id"],
                          fullyIdle=True,terminationReason="model_stop",executionNum=1,invocationNum=1,initialNumSteps=1)
        return self.pre()

    def pre(self):
        return hook("pre",self.payload)

    def stop_hook(self):
        return hook("stop",self.payload)

    def next(self):
        self.payload["invocationNum"]+=1
        self.payload["executionNum"]+=1
        self.pre()

    def state(self):
        with connection() as db:
            return load(db,self.r["id"])

    def test_real_process_red_green_and_dynamic_regression(self):
        self.begin()
        self.assertEqual(self.stop_hook()["decision"],"continue")
        self.assertEqual([x["ok"] for x in self.state()["last"]],[False,False])
        self.write("app.py",IMPL%"*2 if x>=0 else 0")
        self.next()
        self.assertEqual(self.stop_hook()["decision"],"stop")
        state=self.state()
        self.assertTrue(state["accepted"] and state["due"])
        self.write("test_negative.py",SUITE.replace("test_four","test_negative").replace("double(4),8","double(-4),-8"))
        self.next()
        self.stop_hook()
        self.assertTrue(self.state()["red"])
        self.write("app.py",IMPL%"*2")
        self.next()
        self.stop_hook()
        self.assertFalse(self.state()["red"])
        self.assertNotEqual(state["accepted"],self.state()["accepted"])

    def test_forgery_tamper(self):
        self.begin()
        self.payload["result"]="All passed."
        self.write("test_main.py","print('OK')\n")
        self.stop_hook()
        self.assertEqual(self.state()["status"],"paused")
        self.assertFalse(self.state()["accepted"])
        with self.assertRaises(ValueError):
            control(self.r["id"],"resume")

    def test_forged_success_stdout_without_runtime(self):
        p=plan()
        p["checks"][1]["argv"]=["{python}","-c","print('not correct')"]
        self.begin(p)
        self.stop_hook()
        self.assertFalse(self.state()["last"][1]["ok"])
        self.assertFalse(self.state()["accepted"])

    def test_duplicate_conversation_and_scope(self):
        self.begin()
        self.payload["terminationReason"]="no_tool_call"
        self.assertEqual(self.pre(),self.pre())
        self.assertEqual(self.state()["calls"],1)
        self.assertEqual(hook("stop",self.payload|{"conversationId":str(uuid.uuid4()),"lastUserInput":"hello"}),{"decision":"stop"})
        self.assertEqual(self.stop_hook(),self.stop_hook())
        self.assertEqual(self.state()["rounds"],1)

    def test_pause_resume_stop_and_normal_chat(self):
        self.begin()
        control(self.r["id"],"pause")
        self.assertEqual(self.pre()["terminationBehavior"],"terminate")
        control(self.r["id"],"resume")
        self.assertIsNotNone(self.state()["due"])
        self.next()
        control(self.r["id"],"stop")
        self.assertEqual(self.stop_hook()["decision"],"stop")
        self.assertEqual(hook("pre",self.payload|{"lastUserInput":"ordinary new question"}),{})

    def test_quota_no_auto_resume(self):
        self.begin()
        self.payload.update(terminationReason="error", error="HTTP 429 RESOURCE_EXHAUSTED")
        self.stop_hook()
        self.assertEqual(self.state()["status"],"paused")
        service_one(self.r["id"])
        self.assertIsNone(self.state()["due"])

    def test_permission_then_no_retries(self):
        self.begin()
        hook("tool",self.payload|{"toolCall":{"name":"ask_permission"}})
        self.assertEqual(self.state()["status"],"paused")
        self.assertIsNone(self.state()["due"])

    def test_cannot_use_normal_tools_to_change_acceptance_or_stop(self):
        self.begin()
        for call in [
            {"name":"replace_file_content","args":{"TargetFile":str(self.directory/"test_main.py")}},
            {"name":"run_command","args":{"CommandLine":"python controller.py stop "+self.r["id"]}},
            {"name":"write_to_file","args":{"TargetFile":str(self.directory.parent/"outside.py")}},
        ]:
            self.assertEqual(hook("tool",self.payload|{"toolCall":call})["decision"],"deny")
        self.assertEqual(hook("tool",self.payload|{"toolCall":{"name":"write_to_file","args":{"TargetFile":"app.py"}}})["decision"],"allow")

    def test_reopened_process_reads_pending_work(self):
        self.begin()
        self.stop_hook()
        out=subprocess.check_output([sys.executable,"-I","-X","utf8",str(src/"controller.py"),"status",self.r["id"]])
        self.assertEqual(json.loads(out)["rounds"],1)
        self.assertEqual(json.loads(out)["conversation"],self.cid)

    def test_rebind_new_chat_preserves_tasks_budget_and_revokes_old(self):
        self.begin()
        self.stop_hook()
        control(self.r["id"],"pause")
        r=control(self.r["id"],"rebind")
        from storage import binding
        self.assertEqual(hook("pre",self.payload)["terminationBehavior"],"terminate")
        rebased=self.payload|{"conversationId":str(uuid.uuid4()),"lastUserInput":binding(r)}
        self.assertIn("injectSteps",hook("pre",rebased))
        self.assertEqual(self.state()["calls"],2)
        self.assertEqual(self.state()["rounds"],1)
        self.assertEqual(self.state()["conv"],rebased["conversationId"])

    def test_empty_project_trusted_external_verifier(self):
        empty=self.directory/"blank"
        empty.mkdir()
        p=plan()
        p["protect"]=[]
        verifier=self.directory/"test_main.py"
        p["trustedFiles"]=[str(verifier)]
        p["checks"][0]["argv"]=["{python}",str(verifier)]
        r=start(empty,p)
        self.assertTrue(r["externalPins"])
        self.write("test_main.py","print('forged')\n")
        from evidence import guard
        with self.assertRaises(ValueError):
            guard(r)

    def test_sidecar_waits_then_requests_background_status_once(self):
        self.begin()
        self.payload["fullyIdle"]=False
        self.stop_hook()
        from storage import save
        with connection(True) as db:
            r=load(db,self.r["id"])
            r["lastAt"]-=70
            save(db,r)
        service_one(self.r["id"])
        self.assertEqual(self.state()["backgroundPolls"],1)
        self.assertEqual(self.state()["rounds"],0)
        self.assertEqual(self.state()["due"]["state"],"queued")

    def test_partial_pass_keeps_separate_checkpoint(self):
        self.begin()
        self.stop_hook()
        self.write("app.py",IMPL%"*2 if x==4 else 0")
        self.next()
        self.stop_hook()
        self.assertTrue(self.state()["partial"])
        self.assertFalse(self.state()["accepted"])

    def test_service_ack_uses_host_record_not_model_claim(self):
        from engine import delivered
        self.begin()
        r=self.state()
        r["due"]={"id":"ticket"}
        record={"type":"SYSTEM_MESSAGE","source":"SYSTEM","content":"[Message] content=AGDEV WAKE "+r["id"]+" ticket"}
        self.assertTrue(delivered(r,[record]))
        self.assertFalse(delivered(r,[record|{"source":"MODEL"}]))

    def test_offline_provider_quota_is_seen_from_host_error_only(self):
        from service import pending_block
        from datetime import datetime,timezone
        r={"since":time.time()-5,"lastAt":time.time()-3}
        record={"created_at":datetime.now(timezone.utc).isoformat(),"status":"DONE","type":"ERROR_MESSAGE",
                "source":"SYSTEM_SDK","error":"429 RESOURCE_EXHAUSTED"}
        self.assertIn("额度",pending_block(r,[record]))
        self.assertFalse(pending_block(r,[record|{"source":"MODEL"}]))

    def test_manual_pause_wins_over_late_wakeup(self):
        self.begin()
        control(self.r["id"],"pause")
        control(self.r["id"],"resume")
        ticket=self.state()["due"]["id"]
        control(self.r["id"],"stop")
        reply=hook("pre",self.payload|{"lastUserInput":"AGDEV WAKE "+self.r["id"]+" "+ticket})
        self.assertEqual(reply["terminationBehavior"],"terminate")
        self.assertEqual(self.state()["status"],"stopped")

    def test_changed_workspace_during_checks_cannot_be_accepted(self):
        p=plan()
        p["checks"][0].update(argv=["{python}","-c","from pathlib import Path; Path('unrelated.txt').write_text('x'); print('OK')"])
        self.begin(p)
        self.stop_hook()
        self.assertFalse(self.state()["accepted"])
        self.assertEqual(self.state()["status"],"paused")

    def test_timeout_leaves_no_descendant(self):
        import ctypes
        p=plan()
        program="import subprocess,sys,time,pathlib; child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); pathlib.Path('child.pid').write_text(str(child.pid)); time.sleep(30)"
        p["checks"][0].update(argv=["{python}","-c",program],timeout=1)
        (self.directory/".gitignore").write_text("child.pid\n")
        self.begin(p)
        self.stop_hook()
        self.assertEqual(self.state()["last"][0]["issue"],"验收超时")
        pid=int((self.directory/"child.pid").read_text())
        api=ctypes.windll.kernel32
        handle=api.OpenProcess(0x00100000,False,pid)
        if handle:
            self.assertEqual(api.WaitForSingleObject(handle,1000),0)
            api.CloseHandle(handle)

    def test_stalls_count_code_churn(self):
        self.begin(plan(stalls=2))
        for i in range(2):
            self.next()
            self.write("app.py",(IMPL%"")+f"# change unrelated to result {i}\n")
            self.stop_hook()
        self.assertEqual(self.state()["status"],"paused")
        self.assertIn("连续",self.state()["reason"])

    def test_retry_then_pause_and_idle(self):
        self.begin(plan(retries=1))
        self.payload["fullyIdle"]=False
        self.stop_hook()
        self.assertEqual(self.state()["rounds"],0)
        self.payload.update(error="temporary transport failure",terminationReason="error",fullyIdle=True)
        self.stop_hook()
        self.assertTrue(self.state()["due"])
        self.next()
        self.stop_hook()
        self.assertEqual(self.state()["status"],"paused")

    def test_budget_needs_explicit_extension(self):
        self.begin(plan(calls=1))
        self.next()
        self.assertEqual(self.state()["status"],"paused")
        with self.assertRaises(ValueError):
            control(self.r["id"],"resume")
        control(self.r["id"],"extend",2,0)
        control(self.r["id"],"resume")
        self.assertEqual(self.state()["calls"],1)

    def test_pause_during_running_verifier(self):
        p=plan()
        p["checks"][0]["argv"]=["{python}","-c","import time; time.sleep(30)"]
        self.begin(p)
        thread=threading.Thread(target=self.stop_hook)
        thread.start()
        for _ in range(30):
            if self.state()["lease"]:
                break
            time.sleep(.04)
        time.sleep(.3)
        control(self.r["id"],"pause")
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.state()["status"],"paused")
        self.assertFalse(self.state()["accepted"])

    def test_workspace_mismatch_and_preexisting_git_index(self):
        subprocess.run(["git","init","-q",str(self.directory)],check=True)
        subprocess.run(["git","-C",str(self.directory),"add","test_main.py"],check=True)
        index=(self.directory/".git"/"index").read_bytes()
        self.begin()
        self.stop_hook()
        self.assertEqual(index,(self.directory/".git"/"index").read_bytes())
        self.payload["workspacePaths"]=[str(self.directory.parent)]
        self.pre()
        self.assertEqual(self.state()["status"],"paused")

    def test_install_merge_idempotence_and_uninstall(self):
        CONFIG.mkdir(parents=True,exist_ok=True)
        (CONFIG/"hooks.json").write_text('{"other":{"Stop":[]}}')
        (CONFIG/"config.json").write_text('{"sidecars":{"my-own":{"enabled":false}},"other":"keep"}')
        install()
        first=(CONFIG/"hooks.json").read_bytes()
        install()
        self.assertEqual(first,(CONFIG/"hooks.json").read_bytes())
        with connection() as db:
            ids=db.execute("select id from runs where status!='stopped'").fetchall()
        for rid, in ids:
            control(rid,"stop")
        install(True)
        self.assertEqual(json.loads((CONFIG/"hooks.json").read_bytes()),{"other":{"Stop":[]}})
        self.assertEqual(json.loads((CONFIG/"config.json").read_bytes())["sidecars"],{"my-own":{"enabled":False}})


if __name__=="__main__":
    unittest.main(verbosity=2)
