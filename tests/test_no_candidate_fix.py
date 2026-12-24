import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rollback_agent.pipeline import Pipeline
from rollback_agent.ledger import EvidenceLedger

PATCH = "<<<<<<< SEARCH a.py\nx=1\n=======\nx=2\n>>>>>>> REPLACE"

class ReadLoopModel:
    name="fake"; mode="native"; supports_tools=True
    def __init__(self): self.calls=0; self.tool_sets=[]
    def complete(self, messages, budget, tools=None, tool_choice=None):
        self.calls+=1
        names=[t["function"]["name"] for t in (tools or [])]
        self.tool_sets.append(names)
        budget.record_call(10,10,estimated=True)
        if names==["edit"]:
            return {"content":"","finish_reason":"tool_calls","tool_calls":[
                {"id":f"c{self.calls}","type":"function","function":
                 {"name":"edit","arguments":json.dumps({"patch":PATCH})}}]}
        return {"content":"","finish_reason":"tool_calls","tool_calls":[
            {"id":f"c{self.calls}","type":"function","function":
             {"name":"read_file","arguments":json.dumps({"path":"a.py"})}}]}

class TestNoCandidateFix(unittest.TestCase):
    def _pipe(self, model):
        d=tempfile.mkdtemp(); repo=os.path.join(d,"repo"); os.makedirs(repo)
        open(os.path.join(repo,"a.py"),"w").write("x=1\n")
        pipe=Pipeline(repo,"task",os.path.join(d,"out"),model)
        pipe.work_repo=repo
        os.makedirs(pipe.out,exist_ok=True)
        pipe.ledger=EvidenceLedger(os.path.join(pipe.out,"ledger.jsonl"))
        return pipe
    def test_forced_edit_breaks_read_loop(self):
        m=ReadLoopModel(); pipe=self._pipe(m)
        patch,mode=pipe._ask_patch("任务",1,1)
        self.assertEqual(patch,PATCH); self.assertEqual(mode,"native")
        self.assertEqual(m.tool_sets[-1],["edit"])
        self.assertLessEqual(m.calls,6)
    def test_repeat_read_intercepted(self):
        pipe=self._pipe(ReadLoopModel())
        first=pipe._execute_read_file({"path":"a.py"})
        second=pipe._execute_read_file({"path":"a.py"})
        self.assertIn("x=1",first); self.assertIn("重复读已拦截",second)
    def test_compact_keeps_file_header(self):
        # 最近 2 条保留全文，更旧折叠且保留文件头防重复读
        msgs=[{"role":"tool","content":f"[{c}.py L1-9]\n"+"x"*300}
              for c in "abcd"]
        out=Pipeline._compact_history(msgs)
        self.assertIn("a.py",out[0]["content"])
        self.assertIn("不要重复读",out[0]["content"])
        self.assertIn("x"*300,out[3]["content"])

if __name__=="__main__": unittest.main()
