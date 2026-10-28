const {test}=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('vm'),ts=require('typescript');

function load(){
 const filename=path.resolve(__dirname,'../miniprogram/services/credit-labels.ts');
 const module={exports:{}};
 const code=ts.transpileModule(fs.readFileSync(filename,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText;
 vm.runInNewContext(code,{module,exports:module.exports});
 return module.exports;
}

test('用量流水显示具体用途，覆盖面试准备与学习计划',()=>{
 const {operationLabel}=load();
 assert.equal(operationLabel('/api/interview'),'面试准备');
 assert.equal(operationLabel('/api/learning-plan'),'学习计划');
 assert.equal(operationLabel('/api/match'),'岗位匹配');
 assert.equal(operationLabel('/api/chat/completions'),'智能对话（含摘要与意图识别）');
 assert.equal(operationLabel('knowledge_index'),'文件索引');
});

test('未知路径兜底为模型处理，空值不显示用途',()=>{
 const {operationLabel}=load();
 assert.equal(operationLabel('/api/whatever'),'模型处理');
 assert.equal(operationLabel(undefined),'');
 assert.equal(operationLabel(''),'');
});

test('非用量流水按 kind 命名，用量流水才看 operation',()=>{
 const {entryLabel}=load();
 assert.equal(entryLabel({kind:'checkin'}),'签到奖励');
 assert.equal(entryLabel({kind:'admin_grant'}),'管理员发放');
 assert.equal(entryLabel({kind:'usage',operation:'/api/interview'}),'面试准备');
 assert.equal(entryLabel({kind:'usage'}),'模型用量');
 assert.equal(entryLabel({kind:'usage',operation:'/api/unknown'}),'模型处理');
});
