<script setup lang="ts">
/**
 * 首页便当格 · 主卡：左右双区均衡布局（左侧问候/准确全阶段摘要/全局搜索/快捷动作，
 * 右侧「今日项目简报」微舱承接每日早晨 AI 进度分析与提醒），底部铺展 4 项核心指标。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import type {
  DashboardBriefingSnapshot,
  DashboardProgress,
  DashboardRelease,
  DashboardStats,
  DashboardToolItem,
  StageKey,
} from '../types'
import { STAGE_DEFS } from '../types'
import PrismIcon from '../../shared/components/PrismIcon.vue'
import { useCountUp } from '../composables/useCountUp'

const props = defineProps<{
  greeting?: string | null
  username?: string | null
  dateLine?: string | null
  stats?: DashboardStats | null
  release?: DashboardRelease | null
  progress?: DashboardProgress | null
  briefing?: DashboardBriefingSnapshot | null
  tools?: DashboardToolItem[] | null
  focus?: StageKey | null
  isDemo?: boolean | null
  homeMode?: 'simple' | 'full'
  modeSwitching?: boolean
}>()

const emit = defineEmits<{
  (e: 'createRequirement'): void
  (e: 'writeDaily'): void
  (e: 'openQuickJot'): void
  (e: 'openMorningBriefing'): void
  (e: 'focusStage', key: StageKey | null): void
  (e: 'rename', name: string): void
  (e: 'openRequirement', id: string): void
  (e: 'navigate', navIndex: number): void
  (e: 'update:homeMode', mode: 'simple' | 'full'): void
}>()

// ── 称呼就地修改：点名字进入编辑，回车保存、Esc 取消 ──
const editingName = ref(false)
const nameDraft = ref('')
const nameInput = ref<HTMLInputElement | null>(null)

async function startRename(): Promise<void> {
  nameDraft.value = props.username || ''
  editingName.value = true
  await nextTick()
  nameInput.value?.focus()
  nameInput.value?.select()
}

function commitRename(): void {
  if (!editingName.value) return
  editingName.value = false
  const name = nameDraft.value.trim()
  if (name && name !== (props.username || '')) emit('rename', name)
}

function cancelRename(): void {
  editingName.value = false
}

// ── 指标 ──
function stageCount(key: string): number {
  return props.progress?.stages?.find((stage) => stage.key === key)?.count ?? 0
}

const testPoints = computed(() => {
  const rows = (props.progress?.board ?? []).filter((row) => row.group !== 'online')
  const total = rows.reduce((sum, row) => sum + (row.tp_total ?? 0), 0)
  const done = rows.reduce((sum, row) => sum + (row.tp_done ?? 0), 0)
  return { total, done, percent: total ? Math.round((done / total) * 100) : 0 }
})

const activeTotal = useCountUp(computed(() => props.progress?.active_total ?? 0))
const releaseDone = useCountUp(computed(() => props.release?.done ?? 0))
const releaseTotal = computed(() => props.release?.total ?? 0)
const releasePercent = computed(() => {
  const tot = releaseTotal.value
  const dn = props.release?.done ?? 0
  return tot > 0 ? Math.min(100, Math.round((dn / tot) * 100)) : 0
})
const dailyDone = useCountUp(computed(() => props.stats?.daily_done ?? 0))
const dailyTotal = computed(() => props.stats?.daily_total ?? 5)
const tpPercent = useCountUp(computed(() => testPoints.value.percent))
const dailyPending = computed(() => {
  if (typeof props.stats?.daily_pending === 'boolean') return props.stats.daily_pending
  const note = props.stats?.daily_note
  return note === '今日未填写' || note === '今日日报待写'
})

/** 全阶段准确摘要：包含分析、开发、测试、待上线，与「在推进」总数严格一致。 */
const summary = computed(() => {
  const release = stageCount('release')
  const testing = stageCount('testing')
  const develop = stageCount('develop')
  const analysis = stageCount('analysis')
  const parts: string[] = []
  if (release) parts.push(`${release} 个待上线`)
  if (testing) parts.push(`${testing} 个在测试`)
  if (develop) parts.push(`${develop} 个在开发`)
  if (analysis) parts.push(`${analysis} 个待分析`)
  if (!parts.length) {
    const online = props.progress?.online_month ?? 0
    return online
      ? `手上的需求都推进完了，本月已上线 ${online} 个。新需求可以直接在下方添加。`
      : '手上暂时没有在推进的需求。新需求可以直接在下方添加。'
  }
  const left = Math.max(0, (props.release?.total ?? 0) - (props.release?.done ?? 0))
  const tail = left ? ` · 本月还有 ${left} 项待上线` : ''
  return `当前在推进：${parts.join('、')}${tail}。`
})

// ── 右侧「今日项目简报」微舱数据 ──
const briefingScheduleText = computed(() => {
  const b = props.briefing
  if (!b) return '每日 09:00'
  if (!b.enabled) return '提醒已关'
  return `${b.weekdays_only ? '工作日' : '每日'} ${b.time || '09:00'}`
})

const briefingRiskBadge = computed(() => {
  const b = props.briefing
  const overdue = b?.overdue_count ?? 0
  const imminent = b?.imminent_count ?? 0
  if (overdue > 0) return { text: `超期 ${overdue} 项`, tone: 'danger' }
  if (imminent > 0) return { text: `3天内上线 ${imminent} 项`, tone: 'warn' }
  const left = Math.max(0, (props.release?.total ?? 0) - (props.release?.done ?? 0))
  if (left > 0) return { text: `本月待收官 ${left} 项`, tone: 'info' }
  return { text: '节奏平稳', tone: 'ok' }
})

const briefingInsight = computed(() => {
  const b = props.briefing
  const ai = String(b?.ai_text || '').trim()
  if (ai) {
    const compact = ai.replace(/\s*\n+\s*/g, '  ')
    return { isAi: true, text: compact, model: b?.ai_model || '内网 AI' }
  }
  const bullet = b?.local_bullets?.[0] || b?.headline || summary.value
  return { isAi: false, text: String(bullet || ''), model: '' }
})

const topFocusItems = computed(() => (props.briefing?.top_focus ?? []).slice(0, 2))

// ── 全局搜索：需求 / 工具 / 常用命令，↑↓ 选择，回车打开 ──
type Hit = { kind: 'req' | 'tool' | 'cmd'; key: string; label: string; sub: string; run: () => void }

const query = ref('')
const searchOpen = ref(false)
const activeHit = ref(0)
const searchInput = ref<HTMLInputElement | null>(null)

const commands = computed<Hit[]>(() => [
  { kind: 'cmd', key: 'cmd-brief', label: '早安项目简报（AI 进度分析与提醒设置）', sub: '命令', run: () => emit('openMorningBriefing') },
  { kind: 'cmd', key: 'cmd-jot', label: '随手记（记录今日做了什么）', sub: 'Alt+Shift+D', run: () => emit('openQuickJot') },
  { kind: 'cmd', key: 'cmd-new', label: '新建需求', sub: '命令', run: () => emit('createRequirement') },
  { kind: 'cmd', key: 'cmd-daily', label: '写日报', sub: '命令', run: () => emit('writeDaily') },
])

const hits = computed<Hit[]>(() => {
  const q = query.value.trim().toLowerCase()
  const reqs: Hit[] = (props.progress?.board ?? [])
    .filter((item) => item.id && (!q || `${item.title || ''} ${item.code || ''} ${item.system || ''}`.toLowerCase().includes(q)))
    .slice(0, 6)
    .map((item) => ({
      kind: 'req',
      key: `req-${item.id}`,
      label: String(item.title || item.code || ''),
      sub: STAGE_DEFS.find((s) => s.key === item.group)?.label || String(item.status || ''),
      run: () => emit('openRequirement', String(item.id)),
    }))
  const tools: Hit[] = (props.tools ?? [])
    .filter((tool) => !q || `${tool.zh} ${tool.ds || ''}`.toLowerCase().includes(q))
    .slice(0, 5)
    .map((tool) => ({ kind: 'tool', key: `tool-${tool.i}`, label: tool.zh, sub: '工具', run: () => emit('navigate', tool.i) }))
  const cmds = commands.value.filter((cmd) => !q || cmd.label.toLowerCase().includes(q))
  return q ? [...reqs, ...tools, ...cmds] : [...cmds, ...tools.slice(0, 4), ...reqs.slice(0, 3)]
})

function openSearch(): void {
  searchOpen.value = true
  activeHit.value = 0
}

function closeSearch(): void {
  window.setTimeout(() => { searchOpen.value = false }, 120)
}

function runHit(hit?: Hit): void {
  if (!hit) return
  hit.run()
  query.value = ''
  searchOpen.value = false
  searchInput.value?.blur()
}

function onSearchKey(event: KeyboardEvent): void {
  const count = hits.value.length
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    activeHit.value = count ? (activeHit.value + 1) % count : 0
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    activeHit.value = count ? (activeHit.value - 1 + count) % count : 0
  } else if (event.key === 'Enter') {
    event.preventDefault()
    runHit(hits.value[activeHit.value])
  } else if (event.key === 'Escape') {
    query.value = ''
    searchOpen.value = false
    searchInput.value?.blur()
  }
}

function onGlobalKey(event: KeyboardEvent): void {
  const target = event.target as HTMLElement | null
  const typing = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable)
  if (event.key === '/' && !typing) {
    event.preventDefault()
    searchInput.value?.focus()
  }
}

onMounted(() => window.addEventListener('keydown', onGlobalKey))
onBeforeUnmount(() => window.removeEventListener('keydown', onGlobalKey))
</script>

<template>
  <section class="hero" data-testid="home-hero">
    <div class="hero-bg" aria-hidden="true">
      <span class="aurora a1"></span>
      <span class="aurora a2"></span>
      <span class="hero-grid"></span>
    </div>

    <!-- 顶栏：日期状态 + 简洁/完整视图切换 -->
    <div class="hero-eyebrow">
      <span class="hero-eyebrow-meta">
        <span class="sync-dot" aria-hidden="true" />
        {{ props.dateLine }}
        <span v-if="props.isDemo" class="hero-demo">示例数据</span>
      </span>
      <div class="hero-mode-seg" :class="{ switching: props.modeSwitching }" role="group" aria-label="首页视图模式">
        <button
          class="hero-mode-btn"
          :class="{ active: props.homeMode === 'simple' }"
          type="button"
          :disabled="props.modeSwitching"
          title="简洁视图：仅保留主卡、常用工具与项目进度"
          @click="emit('update:homeMode', 'simple')"
        >简洁</button>
        <button
          class="hero-mode-btn"
          :class="{ active: (props.homeMode || 'full') === 'full' }"
          type="button"
          :disabled="props.modeSwitching"
          title="完整视图：展示日历、阶段进度、日报与上线概览"
          @click="emit('update:homeMode', 'full')"
        >完整</button>
      </div>
    </div>

    <!-- 中部双栏主体：左侧问候/搜索/动作（紧凑居中），右侧早安项目简报舱 -->
    <div class="hero-body">
      <div class="hero-main">
        <div class="hero-greet-block">
          <h1 class="hero-title">
            {{ props.greeting || '你好' }}，<input
              v-if="editingName"
              ref="nameInput"
              v-model="nameDraft"
              class="hero-name-input"
              maxlength="20"
              aria-label="修改称呼"
              @keydown.enter.prevent="commitRename"
              @keydown.esc.prevent="cancelRename"
              @blur="commitRename"
            /><button
              v-else
              class="hero-name"
              type="button"
              title="点击修改称呼（也可在 设置 → 外观 中修改）"
              data-action="rename"
              @click="startRename"
            >{{ props.username || 'Lihp' }}<PrismIcon class="hero-name-pen" name="edit" :size="15" /></button>
          </h1>
          <p class="hero-summary">{{ summary }}</p>
        </div>

        <div class="search" :class="{ open: searchOpen }" data-testid="home-search">
          <PrismIcon class="search-icon" name="magnifier" :size="16" />
          <input
            ref="searchInput"
            v-model="query"
            class="search-input"
            type="text"
            placeholder="搜需求、工具或命令…"
            aria-label="搜索需求、工具或命令"
            @focus="openSearch"
            @blur="closeSearch"
            @input="activeHit = 0"
            @keydown="onSearchKey"
          />
          <kbd class="search-key">/</kbd>
          <ul v-if="searchOpen && hits.length" class="search-pop" role="listbox">
            <li
              v-for="(hit, index) in hits"
              :key="hit.key"
              class="search-hit"
              :class="{ on: index === activeHit, [hit.kind]: true }"
              role="option"
              :aria-selected="index === activeHit"
              @mousedown.prevent="runHit(hit)"
              @mouseenter="activeHit = index"
            >
              <span class="hit-kind">{{ hit.kind === 'req' ? '需求' : hit.kind === 'tool' ? '工具' : '命令' }}</span>
              <span class="hit-label">{{ hit.label }}</span>
              <span class="hit-sub">{{ hit.sub }}</span>
            </li>
          </ul>
        </div>

        <div class="hero-actions">
          <button class="hero-primary" type="button" data-action="create-requirement" @click="emit('createRequirement')">
            <PrismIcon name="plus" :size="15" />
            <span>新建需求</span>
          </button>
          <button
            class="hero-ghost hero-jot-btn"
            type="button"
            data-action="quick-jot"
            title="唤出随手记浮窗（Alt+Shift+D）"
            @click="emit('openQuickJot')"
          >
            <PrismIcon name="edit" :size="14" />
            <span>随手记</span>
          </button>
          <button
            class="hero-ghost"
            :class="{ pending: dailyPending }"
            type="button"
            data-action="write-daily"
            @click="emit('writeDaily')"
          >
            <PrismIcon name="calendar" :size="15" />
            <span>{{ dailyPending ? '今天还没写日报' : '写日报' }}</span>
          </button>
        </div>
      </div>

      <!-- 右侧：今日项目简报 / 内网 AI 晨报舱 -->
      <aside class="hero-pod" data-testid="hero-briefing-pod">
        <div class="pod-head">
          <span class="pod-title">
            <PrismIcon name="spark" :size="14" class="pod-spark" />
            <strong>今日项目简报</strong>
          </span>
          <button
            type="button"
            class="pod-schedule"
            :class="{ off: props.briefing && !props.briefing.enabled }"
            title="点击配置每日早晨项目进度提醒时间与开关"
            @click="emit('openMorningBriefing')"
          >
            <PrismIcon name="clock" :size="11" />
            <span>{{ briefingScheduleText }}</span>
          </button>
        </div>

        <div class="pod-progress-row">
          <div class="pod-prog-meta">
            <span>本月上线进度 <b>{{ releaseDone }}/{{ releaseTotal }}</b></span>
            <span class="pod-risk" :class="briefingRiskBadge.tone">{{ briefingRiskBadge.text }}</span>
          </div>
          <div class="pod-track" aria-hidden="true">
            <span class="pod-fill" :style="{ width: `${releasePercent}%` }" />
          </div>
        </div>

        <p class="pod-insight" :title="briefingInsight.text">
          <em v-if="briefingInsight.isAi" class="ai-chip">AI</em>
          {{ briefingInsight.text }}
        </p>

        <div v-if="topFocusItems.length" class="pod-focus-list">
          <button
            v-for="f in topFocusItems"
            :key="f.id"
            type="button"
            class="pod-focus-item"
            :class="{ static: Boolean(props.isDemo) }"
            :disabled="Boolean(props.isDemo)"
            :title="props.isDemo ? `示例项：${f.title}` : `点击查看：${f.title}`"
            @click="!props.isDemo && emit('openRequirement', f.id)"
          >
            <span class="pf-tag" :class="f.reason_tone || 'primary'">{{ f.reason_tag }}</span>
            <span class="pf-title">{{ f.title }}</span>
          </button>
        </div>

        <button
          type="button"
          class="pod-open-btn"
          data-action="open-morning-briefing"
          @click="emit('openMorningBriefing')"
        >
          <span>查看 AI 晨报与提醒设置</span>
          <span class="pod-arrow" aria-hidden="true">→</span>
        </button>
      </aside>
    </div>

    <!-- 底部 4 宫格指标条：等宽铺满底栏，信息清晰且稳住整卡视觉重心 -->
    <div class="kpis">
      <button class="kpi kpi-dev" type="button" :class="{ on: !props.focus }" @click="emit('focusStage', null)">
        <span class="kpi-top"><i class="kpi-dot" /><span>在推进</span></span>
        <strong>{{ activeTotal }}<small> 项</small></strong>
      </button>
      <button class="kpi kpi-online" type="button" :class="{ on: props.focus === 'online' }" @click="emit('focusStage', 'online')">
        <span class="kpi-top"><i class="kpi-dot" /><span>本月上线</span></span>
        <strong>{{ releaseDone }}<small>/{{ releaseTotal }} 项</small></strong>
      </button>
      <div class="kpi kpi-tp static" :title="`推进中需求测试点通过 ${testPoints.done}/${testPoints.total}`">
        <span class="kpi-top"><i class="kpi-dot" /><span>测试点通过率</span></span>
        <strong>{{ testPoints.total ? tpPercent : '—' }}<small v-if="testPoints.total">%</small></strong>
      </div>
      <button
        class="kpi kpi-daily"
        type="button"
        :class="{ warn: dailyPending }"
        :title="`本周工作日已记 ${props.stats?.daily_done ?? 0}/${dailyTotal} 天 · ${props.stats?.daily_note || ''}`"
        @click="emit('writeDaily')"
      >
        <span class="kpi-top"><i class="kpi-dot" /><span>本周日报</span></span>
        <strong>{{ dailyDone }}<small>/{{ dailyTotal }} 天</small></strong>
      </button>
    </div>
  </section>
</template>

<style scoped>
.hero {
  container-type: inline-size;
  position: relative;
  isolation: isolate;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 14px;
  padding: 18px 22px 18px;
  border-radius: 16px;
  background: var(--surface, #FDFDFF);
  border: 1px solid var(--border);
  box-shadow: 0 2px 10px rgba(38, 36, 56, 0.045), inset 0 1px 0 rgba(255, 255, 255, 0.98);
  min-width: 0;
  transition: box-shadow 240ms cubic-bezier(0.22, 1, 0.36, 1), border-color 200ms ease;
}

.hero:hover {
  border-color: rgba(108, 88, 217, 0.36);
  box-shadow: 0 8px 20px rgba(108, 88, 217, 0.10), inset 0 1px 0 rgba(255, 255, 255, 0.98);
}

.hero-bg {
  position: absolute;
  inset: 0;
  z-index: -1;
  overflow: hidden;
  border-radius: inherit;
  pointer-events: none;
}

.aurora {
  position: absolute;
  border-radius: 50%;
}

.a1 {
  width: 520px;
  height: 360px;
  left: -140px;
  top: -190px;
  background: radial-gradient(circle, rgba(139, 122, 232, 0.16) 0%, rgba(139, 122, 232, 0) 70%);
}

.a2 {
  width: 540px;
  height: 340px;
  right: -120px;
  bottom: -200px;
  background: radial-gradient(circle, rgba(14, 165, 233, 0.10) 0%, rgba(14, 165, 233, 0) 70%);
}

.hero-grid {
  position: absolute;
  inset: 0;
  background-image: radial-gradient(var(--border-strong) 1px, transparent 1.2px);
  background-size: 22px 22px;
  mask-image: radial-gradient(ellipse at 85% 30%, var(--text) 0%, transparent 60%);
  -webkit-mask-image: radial-gradient(ellipse at 85% 30%, var(--text) 0%, transparent 60%);
  opacity: 0.42;
}

.hero-eyebrow {
  margin: 0;
  font-size: 12px;
  letter-spacing: 0.3px;
  color: var(--text-muted);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.hero-eyebrow-meta {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.sync-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #10B981;
  box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.16);
  flex-shrink: 0;
}

.hero-mode-seg {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 999px;
  background: rgba(235, 230, 248, 0.96);
  border: 1px solid rgba(108, 88, 217, 0.24);
  flex-shrink: 0;
}

.hero-mode-seg.switching {
  opacity: 0.78;
}

.hero-mode-btn {
  border: 0;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 600;
  line-height: 1;
  padding: 5px 12px;
  border-radius: 999px;
  cursor: pointer;
  transition: background 150ms ease, color 150ms ease, box-shadow 150ms ease;
}

.hero-mode-btn:hover:not(:disabled) {
  color: var(--text-strong);
}

.hero-mode-btn.active {
  background: var(--primary);
  color: var(--surface);
  box-shadow: 0 2px 8px rgba(108, 88, 217, 0.28);
}

.hero-mode-btn:disabled {
  cursor: wait;
}

.hero-demo {
  font-size: 11px;
  font-weight: 600;
  color: var(--primary);
  background: var(--primary-soft);
  border-radius: 6px;
  padding: 1px 6px;
}

/* 主体双栏区域 */
.hero-body {
  flex: 1;
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
  align-items: stretch;
  min-width: 0;
}

@container (min-width: 620px) {
  .hero-body {
    grid-template-columns: minmax(0, 1.28fr) minmax(248px, 0.92fr);
    gap: 18px;
  }
}

.hero-main {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 12px;
  min-width: 0;
}

.hero-greet-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.hero-title {
  margin: 0;
  font-size: 30px;
  line-height: 1.18;
  font-weight: 800;
  letter-spacing: -0.5px;
  color: var(--text-strong);
}

.hero-name {
  font: inherit;
  color: inherit;
  letter-spacing: inherit;
  background: none;
  border: none;
  padding: 0 4px;
  margin: 0 -4px;
  border-radius: 10px;
  cursor: text;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.hero-name:hover {
  background: var(--primary-soft);
}

.hero-name-pen {
  opacity: 0;
  color: var(--text-muted);
  transition: opacity 0.15s ease;
}

.hero-name:hover .hero-name-pen,
.hero-name:focus-visible .hero-name-pen {
  opacity: 1;
}

.hero-name-input {
  font: inherit;
  color: inherit;
  letter-spacing: inherit;
  width: 7em;
  max-width: 60%;
  padding: 0 6px;
  border: 2px solid var(--primary);
  border-radius: 10px;
  background: var(--surface);
  outline: none;
}

.hero-summary {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.5;
  color: var(--text-muted);
}

/* 全局搜索 */
.search {
  position: relative;
  display: flex;
  align-items: center;
  gap: 8px;
  height: 42px;
  padding: 0 12px 0 13px;
  border-radius: 12px;
  background: var(--surface);
  border: 1px solid var(--border);
  box-shadow: 0 1px 3px var(--shadow-l1);
  transition: border-color 160ms ease, box-shadow 160ms ease;
  z-index: 20;
}

.search.open {
  border-color: var(--primary);
  box-shadow: 0 0 0 3px var(--primary-soft);
}

.search-icon {
  color: var(--text-muted);
  flex: none;
}

.search-input {
  flex: 1;
  min-width: 0;
  border: none;
  outline: none;
  background: transparent;
  font-size: 13.5px;
  color: var(--text-strong);
}

.search-key {
  flex: none;
  min-width: 20px;
  height: 20px;
  display: grid;
  place-items: center;
  border-radius: 6px;
  border: 1px solid var(--border);
  font-size: 11px;
  color: var(--text-muted);
  background: var(--surface-soft);
}

.search-pop {
  position: absolute;
  left: 0;
  right: 0;
  top: calc(100% + 6px);
  margin: 0;
  padding: 6px;
  list-style: none;
  border-radius: 14px;
  background: var(--surface);
  border: 1px solid var(--border);
  box-shadow: 0 16px 36px var(--shadow-l2);
  max-height: 300px;
  overflow-y: auto;
}

.search-hit {
  display: grid;
  grid-template-columns: 40px minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-radius: 10px;
  cursor: pointer;
  font-size: 13px;
}

.search-hit.on {
  background: var(--primary-soft);
}

.hit-kind {
  font-size: 11px;
  font-weight: 700;
  color: var(--primary);
}

.search-hit.tool .hit-kind {
  color: var(--accent-cyan);
}

.search-hit.cmd .hit-kind {
  color: var(--success);
}

.hit-label {
  color: var(--text-strong);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.hit-sub {
  font-size: 11px;
  color: var(--text-muted);
}

.hero-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.hero-primary,
.hero-ghost {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 34px;
  padding: 0 16px;
  border-radius: 999px;
  font-size: 13px;
  cursor: pointer;
  transition: transform 200ms cubic-bezier(0.22, 1, 0.36, 1), box-shadow 200ms cubic-bezier(0.22, 1, 0.36, 1), border-color 180ms ease, filter 160ms ease, background 180ms ease;
}

.hero-primary {
  background: linear-gradient(125deg, var(--primary-grad-start), var(--primary-grad-end));
  color: var(--on-primary);
  border: 1px solid rgba(255, 255, 255, 0.25);
  font-weight: 600;
  box-shadow: 0 5px 15px rgba(108, 88, 217, 0.26), inset 0 1px 0 rgba(255, 255, 255, 0.32);
}

.hero-primary:hover {
  transform: translateY(-1px);
  filter: brightness(1.04);
  box-shadow: 0 8px 20px rgba(108, 88, 217, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.42);
}

.hero-primary:active,
.hero-ghost:active {
  transform: scale(0.97);
}

.hero-ghost {
  background: var(--surface);
  color: var(--text-strong);
  border: 1px solid var(--border);
  font-weight: 500;
  box-shadow: 0 2px 6px rgba(38, 36, 56, 0.04);
}

.hero-ghost:hover {
  transform: translateY(-1px);
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary-active);
  box-shadow: 0 6px 14px rgba(108, 88, 217, 0.14);
}

.hero-ghost.pending {
  color: #B45309;
  border-color: #FCD34D;
  background: #FEF3C7;
  font-weight: 600;
}

/* 右侧：今日项目简报微舱 */
.hero-pod {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 14px;
  border-radius: 14px;
  background: linear-gradient(145deg, rgba(244, 241, 253, 0.88) 0%, rgba(253, 253, 255, 0.94) 100%);
  border: 1px solid rgba(108, 88, 217, 0.22);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.92);
  min-width: 0;
}

.pod-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.pod-title {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 13px;
  color: var(--text-strong);
}

.pod-spark {
  color: var(--primary);
}

.pod-schedule {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid rgba(108, 88, 217, 0.24);
  background: var(--surface);
  color: var(--primary);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  transition: background 150ms ease, border-color 150ms ease;
}

.pod-schedule:hover {
  background: var(--primary-soft);
  border-color: var(--primary);
}

.pod-schedule.off {
  color: var(--text-muted);
  border-color: var(--border);
}

.pod-progress-row {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.pod-prog-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 11.5px;
  color: var(--text-muted);
}

.pod-prog-meta b {
  color: var(--text-strong);
  font-variant-numeric: tabular-nums;
}

.pod-risk {
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 10.5px;
  font-weight: 700;
}

.pod-risk.danger {
  background: var(--danger-bg, #FCECEF);
  color: var(--danger, #C45371);
}

.pod-risk.warn {
  background: var(--warning-bg, #FAF3E6);
  color: var(--warning, #A5772A);
}

.pod-risk.info {
  background: var(--primary-soft, #EEE9FF);
  color: var(--primary, #6C58D9);
}

.pod-risk.ok {
  background: var(--success-bg, #E5F4F1);
  color: var(--success, #247F75);
}

.pod-track {
  height: 6px;
  border-radius: 999px;
  background: rgba(108, 88, 217, 0.12);
  overflow: hidden;
}

.pod-fill {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--primary) 0%, #0EA5E9 100%);
  transition: width 420ms cubic-bezier(0.2, 0.8, 0.2, 1);
}

.pod-insight {
  margin: 0;
  font-size: 12px;
  line-height: 1.45;
  color: var(--text);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.ai-chip {
  font-style: normal;
  display: inline-block;
  padding: 0 5px;
  margin-right: 4px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 800;
  background: var(--primary);
  color: var(--on-primary);
  vertical-align: 1px;
}

.pod-focus-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.pod-focus-item {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 4px 7px;
  border-radius: 8px;
  border: 1px solid rgba(216, 211, 234, 0.78);
  background: rgba(255, 255, 255, 0.82);
  cursor: pointer;
  text-align: left;
  min-width: 0;
  transition: border-color 150ms ease, background 150ms ease;
}

.pod-focus-item:not(.static):hover {
  border-color: var(--primary);
  background: var(--surface);
}

.pod-focus-item.static {
  cursor: default;
}

.pf-tag {
  flex-shrink: 0;
  padding: 1px 5px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 700;
  background: var(--primary-soft);
  color: var(--primary);
}

.pf-tag.danger {
  background: var(--danger-bg, #FCECEF);
  color: var(--danger, #C45371);
}

.pf-tag.warn {
  background: var(--warning-bg, #FAF3E6);
  color: var(--warning, #A5772A);
}

.pf-tag.info {
  background: var(--info-bg, #EAF2F5);
  color: #0891B2;
}

.pf-title {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-strong);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pod-open-btn {
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 8px;
  border: 1px solid rgba(108, 88, 217, 0.24);
  background: rgba(255, 255, 255, 0.86);
  color: var(--primary);
  font-size: 12px;
  font-weight: 700;
  cursor: pointer;
  transition: background 150ms ease, border-color 150ms ease;
}

.pod-open-btn:hover {
  background: var(--primary);
  color: var(--on-primary);
  border-color: var(--primary);
}

.pod-arrow {
  transition: transform 150ms ease;
}

.pod-open-btn:hover .pod-arrow {
  transform: translateX(2px);
}

/* 底部 4 宫格指标条 */
.kpis {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

@container (min-width: 560px) {
  .kpis {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}

.kpi {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
  border-radius: 11px;
  border: 1px solid var(--border);
  background: rgba(253, 253, 255, 0.92);
  cursor: pointer;
  text-align: left;
  transition: transform 180ms cubic-bezier(0.22, 1, 0.36, 1), border-color 160ms ease, box-shadow 180ms ease;
}

.kpi-top {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-muted);
  white-space: nowrap;
}

.kpi-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}

.kpi-dev .kpi-dot { background: #6C58D9; }
.kpi-online .kpi-dot { background: #059669; }
.kpi-tp .kpi-dot { background: #0891B2; }
.kpi-daily .kpi-dot { background: #059669; }
.kpi-daily.warn .kpi-dot { background: #D97706; }

.kpi:not(.static):hover {
  transform: translateY(-1px);
  border-color: var(--primary);
  box-shadow: 0 4px 12px rgba(108, 88, 217, 0.12);
}

.kpi strong {
  font-size: 17px;
  font-weight: 800;
  color: var(--text-strong);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.kpi strong small {
  font-size: 11px;
  font-weight: 500;
  color: var(--text-muted);
}

.kpi:not(.static):hover,
.kpi.on {
  border-color: var(--primary);
  background: var(--surface);
}

.kpi.static {
  cursor: default;
}

.kpi.warn strong {
  color: var(--warning);
}

@media (prefers-reduced-motion: reduce) {
  .hero-primary,
  .hero-ghost,
  .kpi,
  .pod-fill {
    transition: none !important;
  }
  .hero-primary:hover,
  .hero-ghost:hover,
  .kpi:not(.static):hover {
    transform: none !important;
  }
}

:global(body.motion-disabled .hero-primary),
:global([data-motion="disabled"] .hero-primary),
:global(body.motion-disabled .hero-ghost),
:global([data-motion="disabled"] .hero-ghost),
:global(body.motion-disabled .kpi),
:global([data-motion="disabled"] .kpi) {
  transition: none !important;
}
</style>
