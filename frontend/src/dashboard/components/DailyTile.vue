<script setup lang="ts">
/**
 * 便当格 · 本周日报：展示周一至周五 5 个工作日的日报记录状态，支持按天直达查看/补写与随手记。
 */
import { computed } from 'vue'
import PrismIcon from '../../shared/components/PrismIcon.vue'
import type { DailyWeekItem, DashboardStats } from '../types'

const props = defineProps<{
  stats?: DashboardStats | null
}>()

const emit = defineEmits<{
  (e: 'writeDaily', date?: string): void
  (e: 'openQuickJot'): void
}>()

function formatIso(d: Date): string {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

function buildFallbackWeek(doneCount: number): DailyWeekItem[] {
  const now = new Date()
  const todayIso = formatIso(now)
  const jsDay = now.getDay() // 0=Sun..6=Sat
  const diffToMon = jsDay === 0 ? -6 : 1 - jsDay
  const monday = new Date(now.getFullYear(), now.getMonth(), now.getDate() + diffToMon)
  const shorts = ['一', '二', '三', '四', '五']
  return shorts.map((short, idx) => {
    const cur = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + idx)
    const iso = formatIso(cur)
    const md = `${String(cur.getMonth() + 1).padStart(2, '0')}/${String(cur.getDate()).padStart(2, '0')}`
    const isToday = iso === todayIso
    const done = idx < doneCount
    let state: DailyWeekItem['state'] = 'upcoming'
    if (done) state = 'done'
    else if (iso < todayIso) state = 'missed'
    else if (isToday) state = 'today'
    return {
      date: iso,
      md,
      label: `周${short}`,
      short,
      done,
      is_today: isToday,
      state,
      count: 0,
      summary: '',
    }
  })
}

const done = computed(() => props.stats?.daily_done ?? 0)
const total = computed(() => Math.max(1, props.stats?.daily_total ?? 5))

const weekDays = computed<DailyWeekItem[]>(() => {
  const raw = props.stats?.daily_week
  if (Array.isArray(raw) && raw.length > 0) {
    return raw
  }
  return buildFallbackWeek(done.value)
})

const todayDate = computed(() => {
  if (props.stats?.daily_today_date) return props.stats.daily_today_date
  const hit = weekDays.value.find((d) => d.is_today)
  return hit ? hit.date : formatIso(new Date())
})

const pending = computed(() => {
  if (typeof props.stats?.daily_pending === 'boolean') {
    return props.stats.daily_pending
  }
  const note = props.stats?.daily_note
  return note === '今日未填写' || note === '今日日报待写'
})

const todayDone = computed(() => {
  if (typeof props.stats?.daily_today_done === 'boolean') {
    return props.stats.daily_today_done
  }
  const note = props.stats?.daily_note
  return note === '今日已完成' || Boolean(note && note.startsWith('今日已记')) || note === '今日日报已记'
})

const todayCount = computed(() => props.stats?.daily_today_count ?? 0)
const todaySummary = computed(() => String(props.stats?.daily_today_summary || '').trim())
const missedCount = computed(() => {
  if (typeof props.stats?.daily_missed === 'number') return props.stats.daily_missed
  return weekDays.value.filter((d) => d.state === 'missed').length
})

const todayBadgeText = computed(() => {
  if (todayDone.value) {
    return todayCount.value > 0 ? `今日已记 ${todayCount.value} 条` : '今日日报已记'
  }
  if (pending.value) {
    return '今日待写'
  }
  return '周末休息'
})

const statusHint = computed(() => {
  if (pending.value) {
    if (missedCount.value > 0) {
      return `今天还未写日报，本周另有 ${missedCount.value} 天漏记（点对应日期可补写）`
    }
    return '今天还没有记录工作进展，可随手记一笔或直接写日报'
  }
  if (todayDone.value) {
    if (missedCount.value > 0) {
      return `今日已记录 · 本周有 ${missedCount.value} 个工作日未记，点对应日期可补写`
    }
    if (done.value >= total.value) {
      return '本周 5 个工作日日报已全部记满'
    }
    if (todaySummary.value) {
      return `今日记录：${todaySummary.value}`
    }
    return '今日日报已记录 · 后续工作日尚未到来'
  }
  if (missedCount.value > 0) {
    return `本周工作日已记 ${done.value}/${total.value} 天，点未记日期可补写`
  }
  if (done.value >= total.value) {
    return '本周 5 个工作日日报已全部记满 · 周末愉快'
  }
  return '按周一至周五统计工作日日报记录情况'
})

function dayStatusText(day: DailyWeekItem): string {
  if (day.done) {
    return day.count && day.count > 0 ? `${day.count}条` : '已记'
  }
  if (day.state === 'today') return '待写'
  if (day.state === 'missed') return '补写'
  return '未到'
}

function dayTooltip(day: DailyWeekItem): string {
  const datePart = day.md ? `${day.label} (${day.md})` : day.label
  if (day.done) {
    const countPart = day.count ? `已记录 ${day.count} 条` : '已记录日报'
    const preview = day.summary ? `：${day.summary}` : ''
    return `${datePart} · ${countPart}${preview}（点击查看或补充）`
  }
  if (day.state === 'today') {
    return `${datePart} · 今天尚未记录日报（点击去写）`
  }
  if (day.state === 'missed') {
    return `${datePart} · 当天未记录日报（点击补写）`
  }
  return `${datePart} · 工作日尚未到来（点击可提前记录计划）`
}
</script>

<template>
  <section class="tile daily-card" :class="{ pending, 'all-done': done >= total }" data-testid="daily-tile">
    <div class="daily-inner">
      <header class="daily-head">
        <div class="daily-title-group">
          <span class="daily-icon-box" aria-hidden="true">
            <PrismIcon name="daily" :size="16" />
          </span>
          <strong class="daily-title">本周日报</strong>
          <span class="week-count-pill" :title="`本周 5 个工作日已记录 ${done} 天`">
            已记 <b>{{ done }}</b>/{{ total }} 天
          </span>
          <span class="today-badge" :class="{ ok: todayDone, warn: pending, rest: !todayDone && !pending }">
            <i v-if="pending" class="badge-dot" aria-hidden="true" />
            <PrismIcon v-else-if="todayDone" name="check" :size="11" />
            <span>{{ todayBadgeText }}</span>
          </span>
        </div>

        <div class="daily-actions">
          <button
            type="button"
            class="act-jot"
            title="唤出随手记浮窗（Alt+Shift+D）"
            @click="emit('openQuickJot')"
          >
            + 随手记
          </button>
          <button
            type="button"
            class="act-open"
            :class="{ warn: pending }"
            :title="pending ? '打开今日日报进行填写' : '打开今日日报查看或补充'"
            @click="emit('writeDaily', todayDate)"
          >
            {{ pending ? '去写 →' : '日报 →' }}
          </button>
        </div>
      </header>

      <div class="week-strip" role="group" aria-label="本周周一至周五日报状态">
        <button
          v-for="day in weekDays"
          :key="day.date"
          type="button"
          class="day-pill"
          :class="[day.state, { 'is-today': day.is_today }]"
          :title="dayTooltip(day)"
          @click="emit('writeDaily', day.date)"
        >
          <span class="day-top">
            <span class="day-short">{{ day.short }}</span>
            <span class="day-full">{{ day.label }}</span>
            <small v-if="day.md" class="day-md">{{ day.md }}</small>
            <em v-if="day.is_today" class="today-chip">今</em>
          </span>

          <span class="day-status">
            <PrismIcon v-if="day.done" name="check" :size="12" class="check-ic" />
            <span class="status-compact">
              <template v-if="day.done">已记</template>
              <template v-else-if="day.state === 'today'">待写</template>
              <template v-else-if="day.state === 'missed'">补写</template>
              <template v-else>—</template>
            </span>
            <span class="status-wide">{{ dayStatusText(day) }}</span>
          </span>
        </button>
      </div>

      <p class="daily-foot" :title="statusHint">
        {{ statusHint }}
      </p>
    </div>
  </section>
</template>

<style scoped>
.daily-card {
  container-type: inline-size;
  width: 100%;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
}

.daily-inner {
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 10px;
  min-width: 0;
}

.daily-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  min-width: 0;
}

.daily-title-group {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  min-width: 0;
}

.daily-icon-box {
  width: 26px;
  height: 26px;
  border-radius: 8px;
  display: grid;
  place-items: center;
  background: var(--primary-soft, #EEE9FF);
  color: var(--primary, #6C58D9);
  flex-shrink: 0;
}

.daily-card.pending .daily-icon-box {
  background: var(--warning-bg, #FAF3E6);
  color: var(--warning, #A5772A);
}

.daily-title {
  font-size: 14px;
  font-weight: 700;
  color: var(--text-strong, #262438);
  white-space: nowrap;
}

.week-count-pill {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  color: var(--text, #3D3952);
  background: var(--surface-soft, #F2EEFB);
  border: 1px solid var(--border, #DFD9F0);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.week-count-pill b {
  color: var(--primary, #6C58D9);
  font-weight: 800;
}

.daily-card.pending .week-count-pill b {
  color: var(--warning, #A5772A);
}

.today-badge {
  display: none;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}

.today-badge.ok {
  background: var(--success-bg, #E5F4F1);
  color: var(--success, #247F75);
  border: 1px solid var(--success-border, #A8D0B6);
}

.today-badge.warn {
  background: var(--warning-bg, #FAF3E6);
  color: var(--warning, #A5772A);
  border: 1px solid var(--warning-border, #F2D2AE);
}

.today-badge.rest {
  background: var(--surface-soft, #F2EEFB);
  color: var(--text-muted, #615D73);
  border: 1px solid var(--border, #DFD9F0);
}

.badge-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.daily-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
  margin-left: auto;
}

.act-jot {
  padding: 3px 8px;
  border-radius: 999px;
  border: 1px solid rgba(108, 88, 217, 0.24);
  background: var(--primary-soft, #EEE9FF);
  color: var(--primary, #6C58D9);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
  transition: background 160ms ease, color 160ms ease, border-color 160ms ease, transform 160ms ease;
}

.act-jot:hover {
  background: var(--primary, #6C58D9);
  color: var(--on-primary, #FFFFFF);
  border-color: var(--primary, #6C58D9);
}

.act-open {
  padding: 3px 7px;
  border-radius: 8px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--primary, #6C58D9);
  font-size: 12px;
  font-weight: 700;
  cursor: pointer;
  white-space: nowrap;
  transition: background 150ms ease, color 150ms ease;
}

.act-open:hover {
  background: var(--primary-soft, #EEE9FF);
}

.act-open.warn {
  color: var(--warning, #A5772A);
  background: var(--warning-bg, #FAF3E6);
  border-color: var(--warning-border, #F2D2AE);
}

.act-open.warn:hover {
  border-color: var(--warning, #A5772A);
}

/* 周一至周五 5 格胶囊 */
.week-strip {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 6px;
  min-width: 0;
}

.day-pill {
  min-width: 0;
  padding: 6px 4px;
  border-radius: 10px;
  border: 1px solid var(--border, #DFD9F0);
  background: var(--surface, #FDFDFF);
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 3px;
  cursor: pointer;
  transition: transform 160ms cubic-bezier(0.22, 1, 0.36, 1), border-color 160ms ease, background 160ms ease, box-shadow 160ms ease;
}

.day-pill:hover,
.day-pill:focus-visible {
  transform: translateY(-1px);
  border-color: var(--primary, #6C58D9);
  box-shadow: 0 4px 10px rgba(108, 88, 217, 0.12);
}

.day-pill:focus-visible {
  outline: 2px solid var(--primary, #6C58D9);
  outline-offset: 1px;
}

/* 4 种明确语义态：已记 / 今日待写 / 过去漏记 / 尚未到来 */
.day-pill.done {
  background: var(--primary-soft, #EEE9FF);
  border-color: rgba(108, 88, 217, 0.32);
}

.day-pill.done.is-today {
  border-color: var(--primary, #6C58D9);
  box-shadow: inset 0 0 0 1px rgba(108, 88, 217, 0.22);
}

.day-pill.today {
  background: var(--warning-bg, #FAF3E6);
  border-color: var(--warning-border, #F2D2AE);
}

.day-pill.missed {
  background: rgba(250, 243, 230, 0.55);
  border-style: dashed;
  border-color: var(--warning-border, #F2D2AE);
}

.day-pill.upcoming {
  background: rgba(242, 238, 251, 0.52);
  border-style: dashed;
  border-color: var(--border, #DFD9F0);
}

.day-top {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  min-width: 0;
  white-space: nowrap;
}

.day-short {
  font-size: 12px;
  font-weight: 700;
  color: var(--text-strong, #262438);
  line-height: 1.2;
}

.day-pill.upcoming .day-short {
  color: var(--text-muted, #615D73);
  font-weight: 600;
}

.day-full,
.day-md {
  display: none;
}

.today-chip {
  font-style: normal;
  font-size: 10px;
  font-weight: 700;
  line-height: 1.2;
  padding: 0 3px;
  border-radius: 4px;
  background: var(--primary, #6C58D9);
  color: var(--on-primary, #FFFFFF);
}

.day-pill.today .today-chip {
  background: var(--warning, #A5772A);
}

.day-status {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  font-size: 11px;
  font-weight: 700;
  line-height: 1.2;
  white-space: nowrap;
}

.day-pill.done .day-status {
  color: var(--primary, #6C58D9);
}

.day-pill.today .day-status,
.day-pill.missed .day-status {
  color: var(--warning, #A5772A);
}

.day-pill.upcoming .day-status {
  color: var(--disabled-text, #9C98AC);
  font-weight: 500;
}

.status-wide {
  display: none;
}

.daily-foot {
  margin: 0;
  font-size: 12px;
  line-height: 1.35;
  color: var(--text-muted, #615D73);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.daily-card.pending .daily-foot {
  color: var(--warning, #A5772A);
}

/* 中宽卡片（440px~679px）：保留上下双行但展示完整周几、月日与条数 */
@container (min-width: 440px) {
  .today-badge {
    display: inline-flex;
  }

  .week-strip {
    gap: 8px;
  }

  .day-pill {
    padding: 7px 6px;
    border-radius: 11px;
  }

  .day-short {
    display: none;
  }

  .day-full {
    display: inline;
    font-size: 12px;
    font-weight: 700;
    color: var(--text-strong, #262438);
  }

  .day-pill.upcoming .day-full {
    color: var(--text-muted, #615D73);
    font-weight: 600;
  }

  .day-md {
    display: inline;
    font-size: 11px;
    color: var(--text-muted, #615D73);
    font-variant-numeric: tabular-nums;
  }

  .status-compact {
    display: none;
  }

  .status-wide {
    display: inline;
  }
}

/* 大宽卡片（>=680px，如看板整行模式下占 8 列）：单行横向铺展，彻底消除右侧留白 */
@container (min-width: 680px) {
  .day-pill {
    flex-direction: row;
    justify-content: space-between;
    padding: 9px 12px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .day-pill,
  .act-jot,
  .act-open {
    transition: none !important;
  }
  .day-pill:hover,
  .day-pill:focus-visible {
    transform: none !important;
  }
}

:global(body.motion-disabled .day-pill),
:global([data-motion="disabled"] .day-pill),
:global(body.motion-disabled .act-jot),
:global([data-motion="disabled"] .act-jot) {
  transition: none !important;
}

:global(body.motion-disabled .day-pill:hover),
:global([data-motion="disabled"] .day-pill:hover) {
  transform: none !important;
}
</style>
