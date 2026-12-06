import type { RouteRecordRaw } from 'vue-router'

const Layout = () => import('@/components/layout/AppShell.vue')

export const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/login/LoginView.vue'),
    meta: { layout: 'blank', public: true },
  },
  {
    path: '/403',
    name: 'forbidden',
    component: () => import('@/views/error/ForbiddenView.vue'),
    meta: { layout: 'blank', public: true },
  },
  {
    path: '/',
    redirect: '/kline',
  },
  {
    path: '/',
    component: Layout,
    children: [
      {
        path: 'kline',
        name: 'kline',
        component: () => import('@/views/kline/KLineView.vue'),
        meta: { title: 'K线分析', perm: 'menu:kline', navKey: 'kline' },
      },
      {
        path: 'watchlist',
        name: 'watchlist',
        component: () => import('@/views/watchlist/WatchlistView.vue'),
        meta: { title: '自选', perm: 'menu:watchlist', navKey: 'watchlist' },
      },
      {
        path: 'bsp',
        name: 'bsp',
        component: () => import('@/views/bsp/BspView.vue'),
        meta: { title: '买卖点', perm: 'menu:bsp', navKey: 'bsp' },
      },
      {
        path: 'strategy',
        name: 'strategy',
        component: () => import('@/views/strategy/StrategySignalView.vue'),
        meta: { title: '策略信号', perm: 'menu:strategy', navKey: 'strategy' },
      },
      {
        path: 'monitor',
        name: 'monitor',
        component: () => import('@/views/monitor/MonitorView.vue'),
        meta: { title: '监控', perm: 'menu:monitor', navKey: 'monitor' },
      },
      {
        path: 'performance',
        name: 'performance',
        component: () => import('@/views/performance/PerformanceView.vue'),
        meta: { title: '绩效', perm: 'menu:performance', navKey: 'performance' },
      },
      {
        path: 'portfolio',
        name: 'portfolio',
        component: () => import('@/views/portfolio/PortfolioView.vue'),
        meta: { title: '持仓', perm: 'menu:portfolio', navKey: 'portfolio' },
      },
      {
        path: 'screener',
        name: 'screener',
        component: () => import('@/views/screener/ScreenerView.vue'),
        meta: { title: '选股', perm: 'menu:screener', navKey: 'screener' },
      },
      {
        path: 'signals',
        name: 'signals',
        component: () => import('@/views/signals/SignalsView.vue'),
        meta: { title: '信号中心', perm: 'menu:signals', navKey: 'signals' },
      },
      {
        path: 'data',
        name: 'data',
        component: () => import('@/views/data/DataCenterView.vue'),
        meta: { title: '数据中心', perm: 'menu:data', navKey: 'data' },
      },
      {
        path: 'review',
        name: 'review',
        component: () => import('@/views/review/ReviewView.vue'),
        meta: { title: '大盘复盘', perm: 'menu:review', navKey: 'review' },
      },
      {
        path: 'alerts',
        name: 'alerts',
        component: () => import('@/views/alerts/AlertsView.vue'),
        meta: { title: '预警中心', perm: 'menu:alerts', navKey: 'alerts' },
      },
      {
        path: 'tasks',
        name: 'tasks',
        component: () => import('@/views/tasks/TasksView.vue'),
        meta: { title: '任务中心', navKey: 'tasks' },
      },
      {
        path: 'system',
        name: 'system',
        component: () => import('@/views/system/SystemView.vue'),
        meta: { title: '权限管理', perm: 'menu:system', navKey: 'system' },
      },
    ],
  },
  {
    path: '/:pathMatch(.*)*',
    redirect: '/kline',
  },
]
