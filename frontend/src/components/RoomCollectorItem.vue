<script setup lang="ts">
/** 采集器清单里的一行：采谁、在采什么、采了多少。 */
import { computed } from 'vue'

import { fmtFull, num } from '@/lib/format'
import type { Room, RoomTotal } from '@/types'
import CdnImg from './CdnImg.vue'

const props = defineProps<{ room: Room; selected: boolean }>()
defineEmits<{ (e: 'select'): void; (e: 'remove'): void }>()

const name = computed(() => props.room.uname || props.room.label || '')
const totals = computed<RoomTotal>(() => props.room.totals || {
  danmaku: 0, sc: 0, events: 0, sc_amount: 0, sessions: 0,
  viewers: 0, interactions: 0,
})
const testSource = computed(() => props.room.uid === 0)
const collectLive = computed(() => props.room.collect_live !== false)
const collectDyn = computed(() => props.room.collect_dynamics !== false)
const statusText = computed(() => {
  if (testSource.value) return '测试源'
  return props.room.running ? (props.room.waiting ? '等开播' : '采集中') : '未采集'
})
</script>

<template>
  <div class="collector" :class="{ on: selected }" @click="$emit('select')">
    <CdnImg :src="room.face" kind="cface" alt="up 主头像" />
    <span v-if="!room.face" class="cface"></span>
    <div class="cmain">
      <div class="crow">
        <b>{{ name }}</b>
        <span class="dot" :class="{ on: room.running }"
              :title="testSource ? '本地测试源（不连接 B 站）'
                : (room.running ? (room.waiting ? '已启动，等开播' : '采集中') : '未采集')">
          <i></i>{{ statusText }}
        </span>
        <span class="cid">{{ testSource ? 'ROOM ' + room.id : 'UID ' + (room.uid || '—') + ' · ROOM ' + room.id }}</span>
        <button class="cx" title="删除采集器（保留已采集数据）"
                @click.stop="$emit('remove')">✕</button>
      </div>
      <div class="cgoals">
        <template v-if="testSource">
          <span class="goal live">
            <em>测试源</em>本地视频 · 复用 <b>{{ num(totals.sessions) }}</b> 场直播数据
            · 最近 <b>{{ room.last_live_at ? fmtFull(room.last_live_at) : '—' }}</b>
          </span>
        </template>
        <template v-else>
          <span v-if="collectLive" class="goal live">
            <em>直播间</em>累计开播 <b>{{ num(totals.sessions) }}</b> 次
            <span v-if="totals.sessions_approx" class="off" title="历史数据没有开播事件，按采集批次统计">近似</span>
            · 最近开播 <b>{{ room.last_live_at ? fmtFull(room.last_live_at) : '—' }}</b>
            <template v-if="room.running">
              · <b>{{ room.waiting ? '等开播' : '采集中' }}</b>
            </template>
            <template v-if="room.live_only"> · <span class="off">只在开播时采</span></template>
          </span>
          <span v-else class="goal live"><em>直播间</em><span class="off">已关闭</span></span>

          <span v-if="collectDyn" class="goal dyn">
            <em>动态</em>累计 <b>{{ num(room.dyns) }}</b> 条 ·
            <template v-if="room.dyn_next_ts">下次检查 <b>{{ fmtFull(room.dyn_next_ts) }}</b></template>
            <template v-else>无自动检查计划</template>
            <template v-if="room.dyn_last_ts || room.dyn_last_at">
              · 上次 <b>{{ fmtFull(room.dyn_last_ts || room.dyn_last_at) }}</b>
            </template>
            <template v-else> · 还没拉过</template>
          </span>
          <span v-else class="goal dyn"><em>动态</em><span class="off">已关闭</span></span>
        </template>
      </div>
    </div>
  </div>
</template>
