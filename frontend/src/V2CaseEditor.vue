<script setup lang="ts">
import { nextTick, ref } from 'vue'
import { parseList, v2, v2Case, errorText, write } from './v2Api'
import type { Assertion, CaseDefinition, CaseVersion, Step, Target } from './v2Api'

const emit = defineEmits<{ saved: [item: CaseVersion] }>()
const dialog = ref<HTMLDialogElement>()
const projectId = ref('')
const existing = ref<CaseVersion>()
const title = ref('')
const refs = ref('')
const oracle = ref('')
const preconditions = ref('')
const cleanup = ref('')
const steps = ref<StepEdit[]>([])
const assertions = ref<AssertionEdit[]>([])
const error = ref('')
const saving = ref(false)
let seq = 0
const actions: Record<string,string> = {open:'打开页面',fill:'填写',select:'选择',click:'点击',wait:'等待可见 / 文本',reload:'刷新',resize:'调整视口',read_table:'读取表格',download:'下载 CSV',api:'调用已登记接口'}
const kinds: Record<string,string> = {text:'文本等于',text_contains:'文本包含',visible:'可见性',row_count:'行数',money_cents:'金额（分）',persisted_text:'刷新持久文本',repeated_submission:'重复提交数量',csv_header:'CSV 表头',csv_rows:'CSV 内容',no_overflow:'窄屏无溢出',api_status:'接口状态码',api_field:'接口字段'}
const roles = ['button','textbox','checkbox','radio','combobox','listbox','option','link','heading','table','row','cell','columnheader','rowheader','status','alert','dialog','tab','switch','spinbutton','list','listitem','menuitem','searchbox','img','article']
const stepNeedsTarget = (a:string) => ['fill','select','click','wait','read_table','download'].includes(a)
const assertionNeedsTarget = (a:string) => ['text','text_contains','visible','row_count','money_cents','persisted_text','repeated_submission'].includes(a)
const textKinds = ['text','text_contains','persisted_text']
interface LocatorEdit { locator: 'test_id'|'role'; testId: string; role: string; name: string }
interface StepEdit extends LocatorEdit { id: string; action: string; valueText: string; path: string; method: string; timeout: number | '' }
interface AssertionEdit extends LocatorEdit { id: string; kind: string; expectedText: string; stepId: string; field: string; timeout: number | '' }
function locator(target?:Target):LocatorEdit {
 return target && 'role' in target ? {locator:'role',role:target.role,name:target.name,testId:''} : {locator:'test_id',testId:target && 'test_id' in target ? target.test_id : '',role:'button',name:''}
}
function decodeStep(s:Step):StepEdit {
 return {...locator(s.target), id:s.step_id || 's'+(++seq), action:s.action, valueText:typeof s.value==='string' ? s.value : s.value===undefined ? '' : JSON.stringify(s.value),path:s.path||'', method:s.method||'GET', timeout:s.timeout_ms??''}
}
function decodeAssertion(a:Assertion):AssertionEdit {
 return {...locator(a.target),id:a.assertion_id||'a'+(++seq),kind:a.kind,expectedText: textKinds.includes(a.kind) && typeof a.expected==='string'?a.expected : a.expected===undefined ? '' : JSON.stringify(a.expected),stepId:a.step_id||'',field:typeof a.field==='string'?a.field:a.field ? JSON.stringify(a.field):'',timeout:a.timeout_ms??''}
}
function nextId(prefix:string, rows:{id:string}[]) { let newId:string; do { newId=prefix+(++seq) } while(rows.some(s=>s.id===newId)); return newId }
function addStep() {
 steps.value.push(decodeStep({step_id:nextId('s',steps.value),action:'open'}))
}
function addAssertion() {
 assertions.value.push(decodeAssertion({assertion_id:nextId('a',assertions.value),kind:'text',expected:''}))
}
function move<T>(list:T[], index:number, delta:number) {
 const target=index+delta
 if(target<0||target>=list.length) return
 const previous=list[index]; list[index]=list[target]; list[target]=previous
}
function removeStep(index:number) {
 const id=steps.value[index].id
 steps.value.splice(index,1)
 for(const a of assertions.value) if(a.stepId===id) a.stepId=''
}
function selectAction(row:StepEdit) {
 row.valueText = row.action==='resize' ? '{"width":390,"height":844}' : ''
 row.path=''; row.method='GET'
}
function selectKind(row:AssertionEdit) {
 row.expectedText= ['visible','no_overflow'].includes(row.kind) ? 'true' : ['row_count','money_cents','repeated_submission','api_status'].includes(row.kind) ? '' : row.kind==='csv_header' || row.kind==='csv_rows' ? '[]' : ''
 row.field=''
}
function asTarget(row: LocatorEdit):Target {
 return row.locator==='role' ? {role:row.role, name:row.name.trim()} : {test_id:row.testId.trim()}
}
function parseJson(text:string,label:string): unknown {
 try { return JSON.parse(text) } catch { throw new Error(label+'：请输入有效 JSON（数值不加引号）。') }
}
function normalizeStep(row:StepEdit):Step {
 const step:Step = { step_id: row.id, action: row.action }
 if (stepNeedsTarget(row.action)) step.target=asTarget(row)
 if (['fill','select'].includes(row.action) || row.action==='wait' && row.valueText!=='') step.value=row.valueText
 if (row.action==='resize') step.value=parseJson(row.valueText,'视口尺寸')
 if (row.action==='open' && row.path.trim()) step.path=row.path.trim()
 if (row.action==='api') {
  step.path=row.path.trim(); step.method=row.method
  if (row.valueText.trim() && !['GET','HEAD'].includes(row.method)) step.value=parseJson(row.valueText,'接口请求体')
 }
 if (row.timeout!=='') step.timeout_ms=Number(row.timeout)
 return step
}
function normalizeAssertion(row:AssertionEdit):Assertion {
 const a:Assertion={assertion_id:row.id,kind:row.kind,expected:textKinds.includes(row.kind) ? row.expectedText : parseJson(row.expectedText,'断言预期')}
 if (assertionNeedsTarget(row.kind)) a.target=asTarget(row)
 if (row.stepId) a.step_id=row.stepId
 if (row.kind==='api_field') a.field=row.field.trim().startsWith('[')?parseList(row.field,'字段路径') as (string|number)[]:row.field.trim()
 if (row.timeout!=='') a.timeout_ms=Number(row.timeout)
 return a
}
function loadRefs(raw:string):CaseDefinition['requirement_refs'] {
 return raw.trim().startsWith('[') ? parseList(raw,'需求引用') as CaseDefinition['requirement_refs'] : raw.split('\n').map(s=>s.trim()).filter(Boolean)
}
async function open(id:string,row?:CaseDefinition|CaseVersion,edit=false) {
 projectId.value=id
 existing.value=edit && row && 'case_id' in row ? row : undefined
 title.value=row?.title||''
 refs.value=row?.requirement_refs.some(v=>typeof v!=='string') ? JSON.stringify(row.requirement_refs,null,2) : row?.requirement_refs.join('\n') || ''
 oracle.value=typeof row?.oracle_source==='object' && row.oracle_source!==null ? JSON.stringify(row.oracle_source,null,2) : row?.oracle_source||''
 preconditions.value=row?.preconditions.join('\n')||''
 cleanup.value=row?.cleanup||'浏览器会话隔离，仅使用授权的合成数据。'
 steps.value=row?.steps.map(decodeStep)||[]
 assertions.value=row?.assertions.map(decodeAssertion)||[]
 if (!row) { addStep();addAssertion() }
 error.value=''
 await nextTick();dialog.value?.showModal()
}
async function save() {
 if(saving.value)return
 saving.value=true;error.value=''
 try {
  const payload:CaseDefinition={project_id:projectId.value,title:title.value.trim(),requirement_refs:loadRefs(refs.value),preconditions:preconditions.value.split('\n').filter(s=>s.trim()),steps:steps.value.map(normalizeStep),assertions:assertions.value.map(normalizeAssertion),oracle_source:oracle.value.trim().startsWith('{')?parseJson(oracle.value,'独立预期来源') as Record<string,unknown>:oracle.value,cleanup:cleanup.value}
  const result=existing.value
   ? await write<CaseVersion>(v2Case(existing.value.case_id),{...payload,base_case_version:existing.value.case_version},'PUT')
   : await write<CaseVersion>(v2+'/cases',payload)
  dialog.value?.close();emit('saved',result)
 }catch(err){error.value=errorText(err)}
 finally{saving.value=false}
}
defineExpose({open})
</script>

<template>
 <dialog ref="dialog" class="v2-dialog v2-wide-dialog" aria-labelledby="v2-case-title" @cancel="saving && $event.preventDefault()">
  <form @submit.prevent="save">
   <header class="v2-dialog-head"><div><p class="eyebrow">TEST CASE / DRAFT</p><h2 id="v2-case-title">{{ existing ? '编辑新草稿版本' : '创建用例草稿' }}</h2></div><button type="button" class="button button-quiet" :disabled="saving" @click="dialog?.close()">关闭</button></header>
   <div class="v2-dialog-body">
    <p class="v2-muted">保存始终创建草稿，不会自动批准或执行。修改已有用例会生成新的版本。</p>
    <label>用例标题<input v-model="title" maxlength="160" required /></label>
    <div class="v2-form-grid">
     <label>需求引用（每行一条，可用 JSON 数组记录原文及出处）<textarea v-model="refs" rows="3" placeholder="R1：业务需求文档第 3 条"></textarea></label>
     <label>独立预期来源（不是页面实际值）<textarea v-model="oracle" rows="3" placeholder="需求原文中的规则、人工计算公式或独立数据"></textarea></label>
     <label>前置条件（每行一条）<textarea v-model="preconditions" rows="2"></textarea></label>
     <label>清理策略<textarea v-model="cleanup" rows="2"></textarea></label>
    </div>
    <section class="v2-editor-section">
     <div class="v2-row v2-between"><h3>执行步骤</h3><button type="button" class="button button-quiet" @click="addStep">添加步骤</button></div>
     <div v-for="(step,index) in steps" :key="step.id" class="v2-subpanel v2-editor-row">
      <div class="v2-row v2-between"><strong>步骤 {{index+1}} · {{step.id}}</strong><div class="v2-row"><button type="button" class="button button-quiet" :disabled="index===0" :aria-label="'上移步骤 '+(index+1)" @click="move(steps,index,-1)">↑</button><button type="button" class="button button-quiet" :disabled="index===steps.length-1" :aria-label="'下移步骤 '+(index+1)" @click="move(steps,index,1)">↓</button><button type="button" class="button button-quiet" :aria-label="'删除步骤 '+(index+1)" @click="removeStep(index)">删除</button></div></div>
      <div class="v2-form-grid">
       <label>步骤动作<select v-model="step.action" @change="selectAction(step)"><option v-for="(label,key) in actions" :value="key" :key="key">{{label}}</option></select></label>
       <label>超时毫秒（可选，50–5000）<input type="number" min="50" max="5000" v-model.number="step.timeout"/></label>
       <template v-if="stepNeedsTarget(step.action)">
        <label>定位方式<select v-model="step.locator"><option value="test_id">test_id</option><option value="role">角色及精确名称</option></select></label>
        <label v-if="step.locator==='test_id'">目标 test_id<input v-model="step.testId" required /></label>
        <template v-else><label>角色<select v-model="step.role"><option v-for="role in roles" :key="role">{{role}}</option></select></label><label>可访问名称<input v-model="step.name" required/></label></template>
       </template>
       <label v-if="step.action==='open'||step.action==='api'">登记目标内路径<input v-model="step.path" :required="step.action==='api'" placeholder="留空打开已选入口"/></label>
       <label v-if="step.action==='api'">接口方法<select v-model="step.method"><option v-for="method in ['GET','HEAD','POST','PUT','PATCH','DELETE']" :key="method">{{method}}</option></select></label>
       <label v-if="['fill','select','wait'].includes(step.action)">输入或等待文本<input v-model="step.valueText"/></label>
       <label v-if="step.action==='resize'||step.action==='api'&&!['GET','HEAD'].includes(step.method)">参数（JSON）<textarea v-model="step.valueText" rows="2"></textarea></label>
      </div>
     </div>
     <p v-if="!steps.length" class="v2-muted">没有自定义步骤；可直接在入口页面执行断言。</p>
    </section>
    <section class="v2-editor-section">
     <div class="v2-row v2-between"><h3>独立验收断言</h3><button type="button" class="button button-quiet" @click="addAssertion">添加断言</button></div>
     <div v-for="(item,index) in assertions" :key="item.id" class="v2-subpanel v2-editor-row">
      <div class="v2-row v2-between"><strong>断言 {{index+1}} · {{item.id}}</strong><div class="v2-row"><button type="button" class="button button-quiet" :disabled="index===0" :aria-label="'上移断言 '+(index+1)" @click="move(assertions,index,-1)">↑</button><button type="button" class="button button-quiet" :disabled="index===assertions.length-1" :aria-label="'下移断言 '+(index+1)" @click="move(assertions,index,1)">↓</button><button type="button" class="button button-quiet" :aria-label="'删除断言 '+(index+1)" @click="assertions.splice(index,1)">删除</button></div></div>
      <div class="v2-form-grid">
       <label>断言类型<select v-model="item.kind" @change="selectKind(item)"><option v-for="(label,key) in kinds" :value="key" :key="key">{{label}}</option></select></label>
       <label>执行时机<select v-model="item.stepId"><option value="">全部步骤完成后</option><option v-for="(step,i) in steps" :key="step.id" :value="step.id">步骤 {{i+1}}：{{actions[step.action]}}</option></select></label>
       <template v-if="assertionNeedsTarget(item.kind)">
        <label>定位方式<select v-model="item.locator"><option value="test_id">test_id</option><option value="role">角色及精确名称</option></select></label>
        <label v-if="item.locator==='test_id'">断言目标 test_id<input v-model="item.testId" required /></label>
        <template v-else><label>角色<select v-model="item.role"><option v-for="role in roles" :key="role">{{role}}</option></select></label><label>可访问名称<input v-model="item.name" required/></label></template>
       </template>
       <label v-if="item.kind==='api_field'">字段路径（a.b 或 JSON 数组）<input v-model="item.field" required /></label>
       <label>预期值 {{item.kind==='money_cents'?'（整数分，例如 5500）': textKinds.includes(item.kind)?'（原始文字）':'（JSON）'}}<textarea v-model="item.expectedText" rows="2" :required="!textKinds.includes(item.kind)"></textarea></label>
       <label>超时毫秒（可选）<input type="number" min="50" max="5000" v-model.number="item.timeout"/></label>
      </div>
     </div>
    </section>
    <p v-if="error" role="alert" class="v2-error">{{error}}</p>
   </div>
   <footer class="v2-dialog-actions"><button type="button" class="button button-quiet" :disabled="saving" @click="dialog?.close()">取消</button><button class="button button-main" :disabled="saving">{{saving?'正在保存…':'保存草稿'}}</button></footer>
  </form>
 </dialog>
</template>
