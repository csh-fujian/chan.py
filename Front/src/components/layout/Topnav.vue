<template>
  <nav class="topnav">
    <router-link to="/kline" class="topnav__brand">
      <span class="brand-mark"></span>
      <span class="brand-text">
        <span class="brand-name">chan<span class="accent">.py</span></span>
        <span class="brand-sub">缠论量化终端</span>
      </span>
    </router-link>

    <div class="nav-groups">
      <el-dropdown
        v-for="g in visibleGroups"
        :key="g.key"
        trigger="hover"
        placement="bottom-start"
        popper-class="nav-dropdown-popper"
        :show-timeout="60"
        :hide-timeout="120"
        @command="onNavigate"
      >
        <button
          type="button"
          class="nav-group__trigger"
          :class="{ 'is-active-group': activeGroupKey === g.key }"
          :aria-label="g.label"
        >
          <el-icon><component :is="g.icon" /></el-icon>
          <span>{{ g.label }}</span>
          <el-icon class="nav-caret"><ArrowDown /></el-icon>
        </button>
        <template #dropdown>
          <el-dropdown-menu class="nav-dropdown">
            <el-dropdown-item
              v-for="item in g.items"
              :key="item.key"
              :command="item.to"
              class="nav-dropdown__item"
              :class="{ 'is-active': isActive(item.key) }"
            >
              <el-icon><component :is="item.icon" /></el-icon>
              <span class="nav-dropdown__item-text">
                <span class="nav-dropdown__item-label">{{ item.label }}</span>
                <span class="nav-dropdown__item-desc">{{ item.desc }}</span>
              </span>
            </el-dropdown-item>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
    </div>

    <div class="topnav__actions">
      <el-tooltip :content="themeStore.theme === 'dark' ? '切换明亮主题' : '切换暗色主题'" placement="bottom">
        <button
          class="topnav__theme-btn"
          type="button"
          aria-label="切换主题"
          @click="themeStore.toggle()"
        >
          <el-icon v-if="themeStore.theme === 'dark'"><Sunny /></el-icon>
          <el-icon v-else><Moon /></el-icon>
        </button>
      </el-tooltip>

      <el-dropdown trigger="click" @command="onUserCommand">
        <div class="topnav__user">
          <span class="user-avatar">{{ avatarText }}</span>
          <span class="user-meta">
            <span class="user-name">{{ auth.user?.nickname || '未登录' }}</span>
            <span class="user-role">{{ roleLabel }}</span>
          </span>
          <el-icon class="user-chevron"><ArrowDown /></el-icon>
        </div>
        <template #dropdown>
          <el-dropdown-menu>
            <el-dropdown-item command="profile" :icon="User" disabled>
              {{ auth.user?.username || '账号' }}
            </el-dropdown-item>
            <el-dropdown-item command="logout" :icon="SwitchButton" divided>退出登录</el-dropdown-item>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
    </div>
  </nav>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { Component } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import {
  ArrowDown,
  User,
  SwitchButton,
  Sunny,
  Moon,
  TrendCharts,
  Star,
  Aim,
  Cpu,
  Monitor,
  Promotion,
  Collection,
  Bell,
  PieChart,
  Wallet,
  DataAnalysis,
  DataLine,
  List,
  Setting,
} from '@element-plus/icons-vue'
import { useAuthStore } from '@/stores/auth'
import { useThemeStore } from '@/stores/theme'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()
const themeStore = useThemeStore()

interface NavItem {
  key: string
  label: string
  desc: string
  to: string
  icon: Component
  /** 登录即可见，不校验 menu:* 权限 */
  loginVisible?: boolean
}

interface NavGroup {
  key: string
  label: string
  icon: Component
  items: NavItem[]
}

const navGroups: NavGroup[] = [
  {
    key: 'market',
    label: '行情分析',
    icon: DataLine,
    items: [
      { key: 'kline', label: 'K线分析', desc: '多周期缠论走势与结构', to: '/kline', icon: TrendCharts },
      { key: 'watchlist', label: '自选', desc: '分组管理自选标的', to: '/watchlist', icon: Star },
      { key: 'bsp', label: '买卖点', desc: '全市场缠论买卖点', to: '/bsp', icon: Aim },
      { key: 'strategy', label: '策略信号', desc: '选股任务与策略信号', to: '/strategy', icon: Cpu },
    ],
  },
  {
    key: 'opportunity',
    label: '机会发现',
    icon: Monitor,
    items: [
      { key: 'monitor', label: '监控', desc: '实时跟踪信号触发', to: '/monitor', icon: Monitor },
      { key: 'signals', label: '信号中心', desc: '聚合信号与评估', to: '/signals', icon: Collection },
      { key: 'screener', label: '选股', desc: '内置策略与运行历史', to: '/screener', icon: Promotion },
      { key: 'alerts', label: '预警中心', desc: '价格与形态预警规则', to: '/alerts', icon: Bell },
    ],
  },
  {
    key: 'review',
    label: '复盘交易',
    icon: Wallet,
    items: [
      { key: 'performance', label: '绩效', desc: '胜率与盈亏统计', to: '/performance', icon: PieChart },
      { key: 'portfolio', label: '持仓', desc: '账户交易与持仓分析', to: '/portfolio', icon: Wallet },
      { key: 'review', label: '大盘复盘', desc: '指数走势与市场复盘', to: '/review', icon: DataAnalysis },
    ],
  },
  {
    key: 'system',
    label: '数据中心',
    icon: Setting,
    items: [
      { key: 'data', label: '数据中心', desc: '数据源健康与同步', to: '/data', icon: DataLine },
      { key: 'tasks', label: '任务中心', desc: '后台任务实时状态', to: '/tasks', icon: List, loginVisible: true },
      { key: 'system', label: '权限管理', desc: '用户、角色与系统配置', to: '/system', icon: Setting },
    ],
  },
]

const visibleGroups = computed(() =>
  navGroups
    .map((g) => ({
      ...g,
      items: g.items.filter((m) => m.loginVisible || auth.hasMenu(m.key)),
    }))
    .filter((g) => g.items.length > 0),
)

const activeGroupKey = computed(() => {
  const navKey = route.meta.navKey as string | undefined
  return navGroups.find((g) => g.items.some((i) => i.key === navKey))?.key ?? ''
})

const roleLabel = computed(() => {
  const role = auth.user?.role
  if (role === 'admin') return '管理员'
  if (role === 'trader') return '交易员'
  if (role === 'viewer') return '观察者'
  return '已登录'
})

function isActive(key: string) {
  return route.meta.navKey === key
}

const avatarText = computed(() => {
  const name = auth.user?.nickname || auth.user?.username || '?'
  return name.charAt(0)
})

function onNavigate(to: string) {
  if (to && route.path !== to) router.push(to)
}

function onUserCommand(cmd: string) {
  if (cmd === 'logout') {
    auth.logout()
    router.push('/login')
  }
}
</script>

<style scoped>
.topnav__brand {
  cursor: pointer;
  border-radius: 10px;
  padding: 2px 4px;
  margin-left: -4px;
  transition: opacity var(--dur-fast) ease;
}
.topnav__brand:hover { opacity: 0.88; }

.nav-group__trigger.is-active-group {
  color: var(--accent-hover);
  background: linear-gradient(180deg, var(--accent-dim), color-mix(in srgb, var(--accent-base) 6%, transparent));
  border-color: var(--accent-border);
  font-weight: 600;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.04);
}
.nav-group__trigger.is-active-group .el-icon { color: var(--accent-hover); }
</style>
