<template>
  <div class="login-page">
    <div class="login-bg-grid"></div>
    <div class="login-glow login-glow--a"></div>
    <div class="login-glow login-glow--b"></div>

    <div class="login-shell">
      <!-- 品牌展示区 -->
      <section class="login-hero">
        <div class="hero-brand">
          <span class="brand-mark"></span>
          <div class="brand-text">
            <span class="brand-name">chan<span class="accent">.py</span></span>
            <span class="brand-sub">缠论量化终端</span>
          </div>
        </div>

        <div class="hero-copy">
          <div class="hero-eyebrow">
            <span class="pulse-dot"></span>
            CHAN THEORY · QUANT TERMINAL
          </div>
          <h1 class="hero-title">缠论结构<br /><span>一眼看清。</span></h1>
          <p class="hero-desc">
            多级别笔、线段、中枢与买卖点计算，结合策略信号、监控预警与绩效复盘，构建确定性交易工作流。
          </p>
        </div>

        <ul class="hero-points">
          <li>
            <span class="point-icon">
              <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M4 17l5-5 4 3 7-8" /><path d="M15 7h5v5" />
              </svg>
            </span>
            <div>
              <strong>多周期结构</strong>
              <span>笔 / 线段 / 中枢 / 买卖点</span>
            </div>
          </li>
          <li>
            <span class="point-icon">
              <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2">
                <circle cx="12" cy="12" r="8" /><path d="M12 8v4l2.5 2.5" />
              </svg>
            </span>
            <div>
              <strong>实时监控</strong>
              <span>策略任务与预警推送</span>
            </div>
          </li>
          <li>
            <span class="point-icon">
              <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M4 19V9M10 19V5M16 19v-7M22 19H2" />
              </svg>
            </span>
            <div>
              <strong>绩效复盘</strong>
              <span>胜率、盈亏与归因统计</span>
            </div>
          </li>
        </ul>

        <div class="hero-chart" aria-hidden="true">
          <div class="hero-chart__head">
            <span>SH.000001</span>
            <span class="hero-chart__label">日线 · 缠论结构</span>
            <span class="hero-chart__badge">+1.28%</span>
          </div>
          <svg viewBox="0 0 360 96" preserveAspectRatio="none">
            <defs>
              <linearGradient id="loginLineFill" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="#4c8dff" stop-opacity="0.34" />
                <stop offset="100%" stop-color="#4c8dff" stop-opacity="0" />
              </linearGradient>
            </defs>
            <g stroke="rgba(148,163,184,0.16)" stroke-width="1">
              <line x1="0" y1="24" x2="360" y2="24" />
              <line x1="0" y1="52" x2="360" y2="52" />
              <line x1="0" y1="80" x2="360" y2="80" />
            </g>
            <path d="M0 78 L30 64 L55 70 L82 48 L108 58 L134 36 L160 46 L186 30 L212 42 L238 22 L264 34 L290 18 L318 26 L342 10 L360 16 L360 96 L0 96 Z" fill="url(#loginLineFill)" />
            <path d="M0 78 L30 64 L55 70 L82 48 L108 58 L134 36 L160 46 L186 30 L212 42 L238 22 L264 34 L290 18 L318 26 L342 10 L360 16" fill="none" stroke="#4c8dff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
            <circle cx="290" cy="18" r="4" fill="#22d3ee" stroke="#0b1220" stroke-width="2" />
            <circle cx="238" cy="22" r="3" fill="#f6465d" stroke="#0b1220" stroke-width="1.5" />
            <circle cx="186" cy="30" r="3" fill="#2ebd85" stroke="#0b1220" stroke-width="1.5" />
          </svg>
        </div>

        <div class="hero-foot">
          <span>A股量化工作台</span>
          <span>·</span>
          <span>数据结构化 · 信号可回溯</span>
        </div>
      </section>

      <!-- 登录表单区 -->
      <section class="login-panel">
        <div class="login-head">
          <span class="login-badge">SECURE ACCESS</span>
          <h2 class="login-title">登录终端</h2>
          <p class="login-sub">使用平台账号进入量化工作台</p>
        </div>

        <el-form ref="formRef" :model="form" :rules="rules" @submit.prevent="onLogin" class="login-form" label-position="top">
          <el-form-item label="用户名" prop="username">
            <el-input
              v-model="form.username"
              placeholder="请输入用户名"
              :prefix-icon="User"
              size="large"
            />
          </el-form-item>
          <el-form-item label="密码" prop="password">
            <el-input
              v-model="form.password"
              type="password"
              placeholder="请输入密码"
              :prefix-icon="Lock"
              size="large"
              show-password
              @keyup.enter="onLogin"
            />
          </el-form-item>
          <el-button type="primary" size="large" class="login-btn" :loading="loading" @click="onLogin">
            登 录
          </el-button>
        </el-form>

        <div class="login-hint">
          <div class="login-hint__title">
            <span>测试账号</span>
            <span class="login-hint__sub">点击快速填充</span>
          </div>
          <div
            class="login-hint__row"
            v-for="u in testUsers"
            :key="u.username"
            role="button"
            tabindex="0"
            @click="fillUser(u)"
            @keyup.enter="fillUser(u)"
          >
            <span class="login-hint__user">
              <span class="login-hint__avatar">{{ u.username.charAt(0).toUpperCase() }}</span>
              <span class="mono">{{ u.username }} / {{ u.password }}</span>
            </span>
            <span class="login-hint__role">{{ u.role }}</span>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { User, Lock } from '@element-plus/icons-vue'
import { ElMessage, type FormInstance, type FormRules } from 'element-plus'
import { useAuthStore } from '@/stores/auth'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()

const formRef = ref<FormInstance>()
const loading = ref(false)

const form = reactive({
  username: 'admin',
  password: 'admin123',
})

const rules: FormRules = {
  username: [{ required: true, message: '请输入用户名', trigger: 'blur' }],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }],
}

const testUsers = [
  { username: 'admin', password: 'admin123', role: '管理员（全权限）' },
  { username: 'trader', password: 'trader123', role: '交易员（无系统管理）' },
  { username: 'viewer', password: 'viewer123', role: '观察者（仅K线/自选）' },
]

function fillUser(u: { username: string; password: string }) {
  form.username = u.username
  form.password = u.password
}

async function onLogin() {
  if (!formRef.value) return
  await formRef.value.validate(async (valid) => {
    if (!valid) return
    loading.value = true
    try {
      await auth.login(form.username, form.password)
      ElMessage.success('登录成功')
      const redirect = (route.query.redirect as string) || '/kline'
      router.push(redirect)
    } catch {
      // 错误已由 axios 拦截器处理
    } finally {
      loading.value = false
    }
  })
}
</script>

<style scoped>
.login-page {
  position: fixed;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 32px 20px;
  background:
    radial-gradient(900px 520px at 18% 10%, color-mix(in srgb, var(--accent-base) 18%, transparent), transparent 60%),
    radial-gradient(760px 520px at 88% 88%, color-mix(in srgb, #8b5cf6 12%, transparent), transparent 62%),
    var(--bg-base);
  overflow: auto;
}

.login-bg-grid {
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(color-mix(in srgb, var(--accent-base) 6%, transparent) 1px, transparent 1px),
    linear-gradient(90deg, color-mix(in srgb, var(--accent-base) 6%, transparent) 1px, transparent 1px);
  background-size: 44px 44px;
  mask-image: radial-gradient(ellipse 74% 64% at 50% 48%, #000 24%, transparent 78%);
  pointer-events: none;
}

.login-glow {
  position: absolute;
  border-radius: 50%;
  filter: blur(80px);
  opacity: 0.5;
  pointer-events: none;
}
.login-glow--a {
  width: 340px;
  height: 340px;
  left: 8%;
  top: 12%;
  background: color-mix(in srgb, var(--accent-base) 34%, transparent);
  animation: floatGlow 9s ease-in-out infinite;
}
.login-glow--b {
  width: 300px;
  height: 300px;
  right: 10%;
  bottom: 10%;
  background: color-mix(in srgb, #8b5cf6 30%, transparent);
  animation: floatGlow 11s ease-in-out infinite reverse;
}
@keyframes floatGlow {
  0%, 100% { transform: translate3d(0, 0, 0) scale(1); }
  50% { transform: translate3d(16px, -18px, 0) scale(1.08); }
}

.login-shell {
  position: relative;
  z-index: 1;
  width: min(980px, 100%);
  display: grid;
  grid-template-columns: 1.08fr 0.92fr;
  background: linear-gradient(150deg, var(--bg-surface-2), var(--bg-surface) 60%);
  border: 1px solid var(--border-subtle);
  border-radius: 22px;
  box-shadow: var(--shadow-lg), var(--shadow-highlight);
  overflow: hidden;
  animation: riseIn 0.55s var(--ease-out) both;
}

/* 左侧品牌区 */
.login-hero {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 22px;
  padding: 38px 38px 30px;
  background:
    radial-gradient(520px 320px at 20% 0%, color-mix(in srgb, var(--accent-base) 16%, transparent), transparent 64%),
    linear-gradient(160deg, color-mix(in srgb, var(--bg-surface-2) 92%, #000), var(--bg-base));
  border-right: 1px solid var(--border-subtle);
  overflow: hidden;
}
.login-hero::after {
  content: "";
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(rgba(148, 163, 184, 0.05) 1px, transparent 1px),
    linear-gradient(90deg, rgba(148, 163, 184, 0.05) 1px, transparent 1px);
  background-size: 30px 30px;
  mask-image: linear-gradient(180deg, #000 10%, transparent 80%);
  pointer-events: none;
}
.login-hero > * { position: relative; z-index: 1; }

.hero-brand {
  display: flex;
  align-items: center;
  gap: 10px;
}
.hero-brand .brand-mark {
  width: 34px;
  height: 34px;
  border-radius: 10px;
  font-size: 15px;
}
.hero-brand .brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.15;
}
.hero-brand .brand-name {
  font-family: var(--font-mono);
  font-size: 16px;
  font-weight: 700;
  color: var(--text-primary);
  letter-spacing: -0.02em;
}
.hero-brand .brand-name .accent { color: var(--accent-hover); }
.hero-brand .brand-sub {
  font-size: 10.5px;
  color: var(--text-muted);
  letter-spacing: 0.12em;
  margin-top: 2px;
}

.hero-eyebrow {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-family: var(--font-mono);
  font-size: 10.5px;
  letter-spacing: 0.16em;
  color: var(--accent-hover);
  margin-bottom: 12px;
}
.pulse-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent-cyan);
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--accent-cyan) 18%, transparent);
  animation: pulseDot 2s ease-in-out infinite;
}
@keyframes pulseDot {
  0%, 100% { opacity: 1; box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent-cyan) 18%, transparent); }
  50% { opacity: 0.65; box-shadow: 0 0 0 7px color-mix(in srgb, var(--accent-cyan) 6%, transparent); }
}

.hero-title {
  font-size: 34px;
  line-height: 1.18;
  font-weight: 800;
  letter-spacing: -0.03em;
  color: var(--text-primary);
  margin-bottom: 12px;
}
.hero-title span {
  background: linear-gradient(100deg, var(--accent-hover), var(--accent-cyan));
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}
.hero-desc {
  font-size: 13px;
  line-height: 1.75;
  color: var(--text-secondary);
  max-width: 360px;
}

.hero-points {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-top: 2px;
}
.hero-points li {
  display: flex;
  align-items: center;
  gap: 12px;
}
.point-icon {
  width: 32px;
  height: 32px;
  border-radius: 9px;
  display: grid;
  place-items: center;
  flex-shrink: 0;
  color: var(--accent-hover);
  background: var(--accent-dim);
  border: 1px solid var(--accent-border);
}
.hero-points li > div {
  display: flex;
  flex-direction: column;
  line-height: 1.3;
}
.hero-points strong {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
}
.hero-points span {
  font-size: 11px;
  color: var(--text-muted);
}

.hero-chart {
  margin-top: auto;
  padding: 12px 14px 8px;
  border-radius: 14px;
  background: color-mix(in srgb, var(--bg-base) 72%, transparent);
  border: 1px solid var(--border-subtle);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.03);
}
.hero-chart__head {
  display: flex;
  align-items: center;
  gap: 10px;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-secondary);
  margin-bottom: 6px;
}
.hero-chart__label { color: var(--text-muted); }
.hero-chart__badge {
  margin-left: auto;
  color: var(--rise);
  background: var(--rise-dim);
  border: 1px solid var(--rise-border);
  border-radius: var(--r-full);
  padding: 1px 8px;
  font-weight: 600;
  font-size: 10px;
}
.hero-chart svg {
  display: block;
  width: 100%;
  height: 86px;
  overflow: visible;
}
.hero-foot {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 10.5px;
  color: var(--text-disabled);
  letter-spacing: 0.06em;
}

/* 右侧表单区 */
.login-panel {
  display: flex;
  flex-direction: column;
  justify-content: center;
  padding: 40px 38px 32px;
}
.login-head { margin-bottom: 24px; }
.login-badge {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 8px;
  border-radius: var(--r-full);
  background: var(--accent-dim);
  border: 1px solid var(--accent-border);
  color: var(--accent-hover);
  font-family: var(--font-mono);
  font-size: 9.5px;
  font-weight: 600;
  letter-spacing: 0.12em;
  margin-bottom: 12px;
}
.login-title {
  font-size: 23px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--text-primary);
  margin-bottom: 6px;
}
.login-sub {
  font-size: 12.5px;
  color: var(--text-muted);
}

.login-form :deep(.el-form-item) { margin-bottom: 18px; }
.login-form :deep(.el-form-item__label) {
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: 6px;
  line-height: 1.2;
  padding: 0;
}
.login-form :deep(.el-input__wrapper) {
  min-height: 44px;
  padding: 0 13px;
  border-radius: 10px;
  background: var(--bg-input) !important;
}
.login-form :deep(.el-input__inner) {
  font-family: var(--font-ui);
  font-size: 13.5px;
}
.login-form :deep(.el-input__prefix) { color: var(--text-muted); }
.login-btn {
  width: 100%;
  height: 44px;
  margin-top: 4px;
  font-size: 14px;
  letter-spacing: 0.12em;
  border-radius: 10px;
}

.login-hint {
  margin-top: 24px;
  padding-top: 18px;
  border-top: 1px solid var(--border-subtle);
}
.login-hint__title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11px;
  color: var(--text-secondary);
  font-weight: 600;
  letter-spacing: 0.06em;
  margin-bottom: 8px;
}
.login-hint__sub {
  font-size: 10px;
  font-weight: 400;
  color: var(--text-disabled);
  letter-spacing: 0;
}
.login-hint__row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding: 7px 8px;
  border-radius: 8px;
  cursor: pointer;
  font-size: 11.5px;
  color: var(--text-secondary);
  border: 1px solid transparent;
  transition: background var(--dur-fast) ease, border-color var(--dur-fast) ease,
    color var(--dur-fast) ease, transform var(--dur-fast) ease;
}
.login-hint__row:hover {
  background: var(--bg-surface-hover);
  border-color: var(--border-subtle);
  color: var(--text-primary);
  transform: translateX(2px);
}
.login-hint__user {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.login-hint__avatar {
  width: 22px;
  height: 22px;
  border-radius: 6px;
  display: grid;
  place-items: center;
  flex-shrink: 0;
  font-size: 10px;
  font-weight: 700;
  color: var(--accent-hover);
  background: var(--accent-dim);
  border: 1px solid var(--accent-border);
}
.login-hint__role {
  font-size: 10.5px;
  color: var(--text-disabled);
  white-space: nowrap;
}

@media (max-width: 860px) {
  .login-shell { grid-template-columns: 1fr; max-width: 460px; }
  .login-hero { display: none; }
  .login-panel { padding: 32px 26px 26px; }
}
</style>
