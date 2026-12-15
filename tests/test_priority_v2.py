import unittest
from core.priority import normalize_order, validate_reviews, display_result
class PriorityV2Tests(unittest.TestCase):
 def test_legacy_preserved_without_inventing_defect(self):
  x=normalize_order({'level':'建议'})
  self.assertEqual(x['level'],'普通');self.assertEqual(x['legacy_level'],'建议');self.assertEqual(x['defect_status'],'unknown')
 def test_absent_never_has_priority(self):
  d,p=validate_reviews({'defect_review':{'status':'absent','evidence':'运行正常'},'priority_review':{'suggested_priority':'紧急','evidence':'运行正常'}},'运行正常')
  self.assertEqual(d['status'],'absent');self.assertIsNone(p['suggested_priority']);self.assertEqual(display_result(d,p),'正常')
 def test_missing_evidence_is_unknown(self):
  d,p=validate_reviews({'defect_review':{'status':'absent','evidence':'不存在'},'priority_review':{'suggested_priority':'紧急','evidence':'不存在'}},'信息不全')
  self.assertEqual(display_result(d,p),'待确认')
 def test_valid_present_priority(self):
  d,p=validate_reviews({'defect_review':{'status':'present','evidence':'备用失效'},'priority_review':{'suggested_priority':'高','evidence':'备用失效'}},'备用失效')
  self.assertEqual(display_result(d,p),'高')
if __name__=='__main__':unittest.main()

class PriorityIntegrationTests(unittest.TestCase):
 def test_normal_analysis_suppresses_emergency_push(self):
  from core.inference import PushPredictor, WorkOrder, UserProfile
  from core.llm import OrderAnalysis
  class Analyzer:
   def analyze(self,*args):
    return OrderAnalysis(status='ok',defect_review={'status':'absent','reason':'无缺陷','evidence':'运行正常'},priority_review={'suggested_priority':None,'reason':'无缺陷','evidence':'运行正常'})
  result=PushPredictor(analyzer=Analyzer()).predict(WorkOrder('normal','汽轮机','运行正常','紧急','#1'),UserProfile('u','汽轮机专工',['#1'],{'TURBINE':1},{},{},{},[]))
  self.assertEqual(result['display_result'],'待确认')
  self.assertTrue(result['triage']['needs_dispatch_review'])
  self.assertIsNone(result['effective_level'])
  self.assertEqual(result['score'],0)
 def test_migration_preserves_raw_history_and_accepts_null(self):
  import sqlite3,json,tempfile
  from pathlib import Path
  from core.sqlite_store import SQLiteOrderStore
  with tempfile.TemporaryDirectory() as tmp:
   path=Path(tmp)/'old.sqlite3'
   conn=sqlite3.connect(path)
   conn.execute("CREATE TABLE orders(event_id TEXT PRIMARY KEY,title TEXT NOT NULL,content TEXT NOT NULL,level TEXT NOT NULL CHECK(level IN ('一般','重要','紧急','建议')),order_json TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)")
   raw={'event_id':'old','title':'旧单','content':'待核实','level':'建议'}
   conn.execute('INSERT INTO orders VALUES(?,?,?,?,?,?,?)',('old','旧单','待核实','建议',json.dumps(raw),'a','a'));conn.commit();conn.close()
   store=SQLiteOrderStore(path);row=store.all_orders()[0]
   self.assertEqual(row['level'],'普通');self.assertEqual(row['legacy_level'],'建议');self.assertEqual(row['defect_status'],'unknown')
   self.assertTrue(path.with_name(path.name+'.before-priority-v2.bak').exists())
   with store.connection() as c:
    c.execute("UPDATE orders SET level=NULL WHERE event_id='old'")
    self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(),[])
   SQLiteOrderStore(path) # idempotent
 def test_api_accepts_null_and_legacy(self):
  from demo_api import OrderInput
  x=OrderInput(event_id='n',title='无异常',level='紧急',defect_status='absent')
  self.assertIsNone(x.level)
  x=OrderInput(event_id='l',title='历史',level='重要')
  self.assertEqual(x.level,'高');self.assertEqual(x.legacy_level,'重要')

class NormalDispatchTests(unittest.TestCase):
 def test_normal_record_skips_urgency_model(self):
  from types import SimpleNamespace
  from core.agent_urgency import UrgencyAgent
  agent=object.__new__(UrgencyAgent);agent.model='test'
  run=agent.run(SimpleNamespace(order={'event_id':'n','level':'紧急'},prediction={'defect_review':{'status':'absent'}}))
  self.assertIsNone(run['level']);self.assertFalse(run['immediate']);self.assertEqual(run['tool_calls'],0)
 def test_normal_record_skips_role_dispatch(self):
  from core.agent_dispatch import RoleDispatchAgent
  agent=object.__new__(RoleDispatchAgent);agent.model='test'
  users=[{'user_id':'u','name':'u','role':'汽轮机专工','responsible_units':['#1'],'current_score':0.8,'currently_pushed':True}]
  run=agent.run({'event_id':'n','level':'紧急','unit_no':'#1'}, {'defect_review':{'status':'absent'},'effective_level':None},users,lambda k:[],lambda ids:[])
  self.assertEqual(run['push_count'],0);self.assertEqual(run['tool_calls'],0);self.assertFalse(run['fast_path']['triggered'])
