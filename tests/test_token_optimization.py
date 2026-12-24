import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rollback_agent.pipeline import Pipeline, MAX_TOOL_TURNS, MAX_READ_FILES
from rollback_agent.ledger import EvidenceLedger

PATCH = "<<<<<<< SEARCH a.py\nx=1\n=======\nx=2\n>>>>>>> REPLACE"

class ReadLoopModel:
    name="fake"; mode="native"; supports_tools=True
    def __init__(self): self.calls=0; self.tool_sets=[]; self.seen=[]
    def complete(self, messages, budget, tools=None, tool_choice=None):
        self.calls+=1
        names=[t["function"]["name"] for t in (tools or [])]
        self.tool_sets.append(names)
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        budget.record_call(10,10,estimated=True)
        if names==["edit"]:
            return {"content":"","finish_reason":"tool_calls","tool_calls":[
                {"id":f"c{self.calls}","type":"function","function":
                 {"name":"edit","arguments":json.dumps({"patch":PATCH})}}]}
        # 每轮并行读 2 个不同文件，测总量限读
        return {"content":"","finish_reason":"tool_calls","tool_calls":[
            {"id":f"c{self.calls}a","type":"function","function":
             {"name":"read_file","arguments":json.dumps({"path":f"f{self.calls}a.py"})}},
            {"id":f"c{self.calls}b","type":"function","function":
             {"name":"read_file","arguments":json.dumps({"path":f"f{self.calls}b.py"})}}]}

class TestTokenOptimization(unittest.TestCase):
    def _pipe(self, model):
        d=tempfile.mkdtemp(); repo=os.path.join(d,"repo"); os.makedirs(repo)
        for n in ["a.py","f1a.py","f1b.py","f2a.py","f2b.py"]:
            open(os.path.join(repo,n),"w").write("x=1\n")
        pipe=Pipeline(repo,"task",os.path.join(d,"out"),model)
        pipe.work_repo=repo
        os.makedirs(pipe.out,exist_ok=True)
        pipe.ledger=EvidenceLedger(os.path.join(pipe.out,"ledger.jsonl"))
        return pipe

    def test_constants(self):
        self.assertEqual(MAX_TOOL_TURNS, 2)
        self.assertEqual(MAX_READ_FILES, 2)

    def test_forced_edit_by_turn3_and_read_limit_and_map_stripped(self):
        m=ReadLoopModel(); pipe=self._pipe(m)
        content=("任务说明：\ntask\n\n# 仓库地图（只读索引）\n"
                 + "mapline\n"*50 + "\n\n--- a.py L1-1 ---\nx=1\n")
        patch,mode=pipe._ask_patch(content,1,1)
        self.assertEqual(patch,PATCH)
        self.assertEqual(m.calls,3)               # 2 探索 + 第3轮强制 edit
        self.assertEqual(m.tool_sets[-1],["edit"])
        self.assertIn("仓库地图",m.seen[0])        # 首轮全量地图
        self.assertNotIn("mapline",m.seen[1])      # 后续轮剥地图
        self.assertIn("a.py",m.seen[1])            # 锚点窗口保留
        self.assertIn("读文件上限",m.seen[2])      # 第3、4次读被限读短拒

    def test_strip_map_no_window_keeps_feedback_tail(self):
        out=Pipeline._strip_map("任务\n\n# 仓库地图\n"+"m\n"*100+"反馈尾部XYZ")
        self.assertIn("反馈尾部XYZ",out)
        self.assertIn("省略",out)

    def test_context_first_full_then_slim(self):
        pipe=self._pipe(ReadLoopModel())
        self.assertEqual(pipe._context_for_ask("FULL","SLIM"),"FULL")
        self.assertEqual(pipe._context_for_ask("FULL","SLIM"),"SLIM")
        self.assertEqual(pipe._context_for_ask("FULL","SLIM"),"SLIM")

if __name__=="__main__": unittest.main()
