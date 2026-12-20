<script setup lang="ts">
import { computed } from 'vue'
import Icon from './Icon.vue'
import { assessFailureEvidence, localFailureChecklist, storedModelAdvisory } from './failureAnalysis'
import type { Run, VerificationCase } from './api'

const props = defineProps<{ run: Run; check: VerificationCase; statusLabel: string; statusTone: string }>()
const assessment = computed(() => assessFailureEvidence(props.run, props.check))
const failure = computed(() => assessment.value === 'confirmed')
const reviewTitle = computed(() => failure.value ? '失败分析' : '断言详情')
const checklist = computed(() => localFailureChecklist(props.run, props.check))
const advisory = computed(() => storedModelAdvisory(props.run, props.check))
const requirement = computed(() => props.run.metadata?.requirement_refs?.find(row => row.case_id === props.check.id))
const priorities: Record<string, string> = { HIGH: '高', MEDIUM: '中', LOW: '低' }
const categories: Record<string, string> = {
  CALCULATION: '数值计算', EXPORT: '文件导出', LAYOUT: '页面布局', OTHER: '其他',
  PERSISTENCE: '数据保存', SEARCH: '搜索与筛选', WORKFLOW: '操作流程',
}
const evidenceNotice = computed(() => {
  if (failure.value || assessment.value === 'none') return ''
  if (assessment.value === 'pending') return '运行仍在进行，先等待可核对的结果。'
  if (assessment.value === 'blocked') return '本项受阻，不能确认结果；请查看事件记录。'
  if (assessment.value === 'partial') return '当前只记录了部分结果，不据此推断失败原因。'
  return '缺少可核对的失败证据，不据此推断失败原因。'
})
</script>

<template>
  <section class="failure-review" :data-failure="failure" aria-labelledby="failure-review-title">
    <div class="failure-review-heading">
      <div class="surface-title"><Icon :name="failure ? 'alert' : 'file'" :size="17"/><h3 id="failure-review-title">{{ reviewTitle }}</h3></div>
      <span class="badge" :data-tone="statusTone">{{ statusLabel }}</span>
    </div>
    <div class="assertions">
      <strong class="assertion-title">{{ check.title }}</strong>
      <dl>
        <dt>预期结果</dt>
        <dd>{{ check.expected || '未记录' }}</dd>
        <dt>实际结果</dt>
        <dd :class="{ 'observed-failure': failure }">{{ check.actual || '未记录' }}</dd>
        <template v-if="requirement">
          <dt>对应需求 · {{ requirement.requirement_id }}</dt>
          <dd class="mono">{{ requirement.source }}:{{ requirement.start_line }}–{{ requirement.end_line }}</dd>
        </template>
      </dl>
    </div>
    <p v-if="evidenceNotice" class="review-note">{{ evidenceNotice }}</p>
    <template v-if="failure">
      <div v-if="checklist.length" class="review-hypothesis">
        <h4><Icon name="target" :size="15"/>排查建议（本地）</h4>
        <ol><li v-for="entry in checklist" :key="entry">{{ entry }}</li></ol>
        <p>这些是待验证的方向，不是已确认的根因。</p>
      </div>
      <div v-if="advisory" class="review-advisory" aria-label="已保存的模型辅助标签">
        <h4><Icon name="pulse" :size="15"/>模型辅助标签</h4>
        <p><span class="badge">优先级：{{ priorities[advisory.priority] }}</span><span class="badge">{{ categories[advisory.category] }}</span></p>
        <p>来源：本轮已保存的模型输出。仅供排查，不改变浏览器的验收结论。</p>
      </div>
    </template>
  </section>
</template>
