"""Local visual QA fixture. Isolated synthetic data, no real DB/model/API calls.
Run explicitly with python frontend/tests/fixtures_server.py (127.0.0.1:18800).
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs,unquote

D='11111111-1111-4111-8111-111111111111'
REPORT={'total_score':82,'match_level':'较为匹配','scores':{'skill':88,'experience':76,'responsibility':85,'education':80,'bonus':70},'matched_skills':['Python','RAG','LangGraph'],'missing_skills':['线上性能评测'],'strengths':['具备完整的 Agent 项目实践'],'risks':['需要补充真实评测指标'],'suggestions':['用可复现的实验展示优化效果'],'job_analysis':{'company_name':'未来科技','job_title':'AI Agent 开发实习生'}}
PLAN={'job_title':'AI Agent 开发实习生','questions':[{'question':'请介绍你如何设计 RAG 的召回、重排与引用链路。','question_type':'项目深挖','answer_points':['说明召回与重排的分工','展示评测证据']}]*5}
RUNS=[{'run_id':D,'task_type':'match','display_title':'未来科技 · AI Agent 开发实习生','status':'completed','result':REPORT,'created_at':'2026-11-13T09:00:00+08:00'}, {'run_id':D+'0','task_type':'interview','display_title':'未来科技 · AI Agent 开发实习生','status':'completed','result':PLAN,'created_at':'2026-11-13T09:00:00+08:00'}]
CHAT=[]
ACCEPTANCE={'status':'passed','corrections':1,'scope':'仅检查本次可读材料与交付要求，不代表经历已外部核实。','checks':[{'id':k,'label':t,'status':'passed'} for k,t in [('structure','交付结构'),('quotes','原文定位'),('semantic','语义核对')]],'issues':[],'evidence':[{'claim':'负责异步任务队列与失败重试。','quote':'我负责异步任务队列和失败重试，实现按用户隔离的文档处理。','source_label':'本轮提供的原文'}]}
if os.getenv('QA_SKILL_ACCEPTANCE')=='1':
 CHAT.extend([{'id':'question','role':'user','content':'请帮我检查这段项目经历的证据。'}, {'id':D,'role':'assistant','content':'## 总体判断\n项目职责已有本人陈述，仍需要补充可验证的实现依据。\n\n## 重点检查\n负责异步任务队列与失败重试。可以补充脱敏架构图、失败恢复日志或相关实现说明。\n\n## 优先补证\n先说明你的个人贡献，再给出测试方法。没有真实测量的指标保留为待补充。','skill_acceptance':ACCEPTANCE,'reply_stats':{'duration_ms':31000,'credits_used':.2}}])
practice={'id':D,'title':'未来科技 · AI Agent 开发实习生','status':'active','version':0,'answered_count':0,'question_count':5,'question':{'number':1,'text':PLAN['questions'][0]['question'],'type':'项目深挖'},'turns':[]}
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def send(self,value,code=200,headers=None):
  if isinstance(value,dict) and str(value.get('execution_id','')).startswith('run:') and 'attempts' in value:
   value={**value,'workspace':{'enabled':True,'status':'ready','generation':1,'ready_generation':1,'files':[{'id':'report-md','path':'reports/report.md','size':6144},{'id':'report-json','path':'reports/report.json','size':8192},{'id':'manifest','path':'task/manifest.json','size':512},{'id':'memory','path':'task/memory.json','size':2048}]}}
  self.send_response(code);self.send_header('Content-Type','application/json; charset=utf-8')
  for k,v in (headers or {}).items():self.send_header(k,v)
  self.end_headers();self.wfile.write(json.dumps(value,ensure_ascii=False).encode())
 def do_GET(self):
  p=unquote(urlsplit(self.path).path).removeprefix('/web-api');q=parse_qs(urlsplit(self.path).query)
  if p=='/auth/options':return self.send({'registration_enabled':True,'chat_max_input_chars':4000,'knowledge_provider':'credits','max_upload_size_mb':10,'document_batch_total_max_mb':100})
  if 'qa_session=' not in self.headers.get('Cookie',''):return self.send({'detail':'请先登录'},401)
  if p=='/auth/me':return self.send({'id':D,'username':'campus_demo','is_admin':True,'knowledge_provider':'milvus','tts_voice':'test'})
  if p=='/auth/usage':return self.send({'is_admin':True})
  if p=='/credits/me':return self.send({'balance':100,'available':100,'reserved':0,'checked_in_today':False,'rules':{'initial_points':100,'daily_checkin_points':10,'points_per_1000_tokens':1}})
  if p in ['/credits/entries','/credits/admin/users']:return self.send({'items':[],'has_more':False})
  if p=='/chat/skills':return self.send([{'id':k,'title':t,'description':desc} for k,t,desc in [('tailor-resume','岗位定向简历优化','把经历与目标岗位的要求对齐'),('resume-evidence-check','简历经历证据检查','检查指标、能力表述与经历证据'),('behavioral-interview-stories','行为面试故事整理','从真实经历整理 STAR 面试故事'),('project-interview','项目面试深挖','准备项目实现与技术取舍的回答')]])
  if p=='/chat/conversations':return self.send([{'id':D,'title':'如何准备 Agent 实习','message_count':len(CHAT),'pinned':False}] if CHAT else [])
  if p.endswith('/messages'):return self.send(CHAT)
  docs=[{'id':str(i),'filename':n,'document_type':t,'status':'ready','visibility':'private','chunk_count':23,'created_at':'2026-11-13T09:00:00+08:00'} for i,(n,t) in enumerate([('我的 Agent 开发简历.pdf','resume'),('未来科技岗位要求.md','job_description'),('RAG 工程实践.md','knowledge'),('面试复盘.docx','knowledge')])]
  if p in ['/documents/page','/knowledge/public-documents/page']:return self.send({'items':docs,'total':16,'page':int(q.get('page',['1'])[0]),'page_size':12,'pages':2})
  if p=='/documents':return self.send(docs)
  if p.endswith('/text'):return self.send({'filename':'RAG 工程实践.md','content':'# RAG 工程实践\n\n## 召回与重排\n\n关键词和向量召回互补，通过 RRF 融合后进行重排。'})
  if p=='/runs':return self.send(RUNS)
  if p=='/executions':return self.send({'items':[{'execution_id':'run:'+D,'kind':'match','title':'未来科技 · AI Agent 开发实习生','status':'completed','created_at':RUNS[0]['created_at']},{'execution_id':'practice:'+D,'kind':'practice','title':'未来科技 · AI Agent 开发实习生','status':'active','created_at':RUNS[0]['created_at'],'progress':{'done':2,'total':5}}],'has_more':False})
  if p.startswith('/executions/'):
   if '/skill:' in p:
    return self.send({'execution_id':'skill:'+D,'kind':'skill','title':'简历经历证据检查','status':'completed','stage':'已完成技能验收','created_at':RUNS[0]['created_at'],'attempts':[],'tools':[],'related':[],'result':None,'skill_acceptance':ACCEPTANCE,'answer':CHAT[-1]['content'] if CHAT else '测试交付','next_action':{'href':'/chat/'+D,'label':'返回对话'}})
   return self.send({'execution_id':'run:'+D,'kind':'match','title':'未来科技 · AI Agent 开发实习生','status':'completed','stage':'结果已保存','created_at':RUNS[0]['created_at'],'updated_at':RUNS[0]['created_at'],'attempts':[{'job_id':D,'kind':'resume','status':'completed','message':'人工确认后，已完成匹配报告','created_at':RUNS[0]['created_at']}],'tools':[{'attempt_id':D,'tool':'search_web','provider':'search','status':'completed','duration_ms':2400,'result_count':5,'created_at':RUNS[0]['created_at']}],'task_memory':{'goal':'根据简历和岗位要求评估匹配程度','next_step':'已完成','completed_steps':['resume_agent','jd_agent','match_agent','verify_agent'],'decisions':[{'job_id':D,'feedback':'请结合项目经历补充分析'}],'open_questions':[]},'related':[],'next_action':{'href':'/career/match','label':'打开岗位匹配'},'result':REPORT})
  if p.startswith('/runs/'):return self.send(RUNS[0])
  if p=='/interview-sessions':return self.send([practice])
  if p=='/interview-sessions/options':return self.send({'asr':{'available':True},'tts':{'voices':[{'id':'test','label':'温和面试官'}],'default_voice':'test'},'live_asr':{'enabled':False}})
  if p.startswith('/interview-sessions/'):return self.send(practice)
  if p=='/evaluation/datasets':return self.send([{'filename':'public_regression_20.json','name':'公共知识库 · 20 题对比','case_count':20,'required_document_scope':'public'}])
  if p=='/evaluation/experiments':return self.send([{'experiment_id':D,'experiment_name':'exp_1113_0959','status':'completed','progress':1,'started_at':1794536052,'report_path':'test.html'}])
  if p=='/evaluation/report':return self.send({'html':'<h1>评测报告 · 40/40 完成</h1>'})
  self.send({'detail':'未配置的测试接口'},404)
 def do_POST(self):
  size=int(self.headers.get('Content-Length','0'));raw=self.rfile.read(size)
  try:body=json.loads(raw)
  except ValueError:body={}
  p=urlsplit(self.path).path.removeprefix('/web-api')
  if p=='/api/auth/browser-login':return self.send({'logged_in':True},headers={'Set-Cookie':'qa_session=local-visual-test; HttpOnly; SameSite=Lax; Path=/'})
  if p=='/api/auth/browser-logout':return self.send({},headers={'Set-Cookie':'qa_session=; Max-Age=0; Path=/'})
  if p=='/chat/completions':
   self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers()
   frames=[{'conversation_id':D,'choices':[{'delta':{'content':'可以从一个完整的 RAG 项目开始，先做出最小闭环，再展示检索与引用的证据 [1]。'}}]}, {'sources':[{'citation_id':'1','document_id':D,'title':'RAG 工程实践.md','excerpt':'先完成上传、解析、召回、重排、生成、引用，再通过固定问题集验证。'}],'reply_stats':{'duration_ms':62400,'credits_used':.426}}]
   CHAT.extend([{'role':'user','content':body['message']},{'role':'assistant','content':frames[0]['choices'][0]['delta']['content'],**frames[1]}])
   for e in frames:self.wfile.write(('data: '+json.dumps(e,ensure_ascii=False)+'\n\n').encode());self.wfile.flush()
   self.wfile.write(b'data: [DONE]\n\n');return
  if p=='/interview-sessions':return self.send(practice)
  if p.endswith('/answers/stream'):
   practice['version']+=1;practice['answered_count']+=1;practice['turns'].append({'answer':body['answer'],'feedback':{'score':82,'accuracy':85,'clarity':80,'structure':81,'comment':'回答覆盖了主链路，可以补充真实的取舍与验证方法。','strengths':['清楚区分召回与重排'],'improvements':['补充指标与坏例分析'],'example_answer':'我会先建立固定评测集，再对召回与重排分别进行消融对比。'}});practice['question']['number']+=1
   self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers();self.wfile.write(('data: '+json.dumps({'type':'result','practice':practice},ensure_ascii=False)+'\n\n').encode());return
  if p.startswith('/search'):return self.send([{'document_id':D,'content':'## 从 RAG 最小闭环开始\n\n先召回，再重排，再根据证据回答。','score':.82,'chunk_metadata':{'title':'RAG 工程实践.md'}}])
  self.send({})
 def do_PUT(self):self.do_POST()
 def do_PATCH(self):self.do_POST()
 def do_DELETE(self):self.send({})
if __name__=='__main__':ThreadingHTTPServer(('127.0.0.1',18800),Handler).serve_forever()
