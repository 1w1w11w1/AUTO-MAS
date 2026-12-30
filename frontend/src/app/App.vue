<script setup lang="ts">
import { TaskMode } from '@/api'
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ConfigProvider } from 'ant-design-vue'
import { renderEmpty } from '@/app/layout/renderEmpty'
import { t } from '../core/i18n'
import { useTheme } from '../core/appearance/useTheme.ts'
import { useUpdateModal } from '../core/update/useUpdateChecker.ts'
import { useAppClosing } from '../core/lifecycle/useAppClosing.ts'
import { useAudioPlayer } from '../core/services/useAudioPlayer.ts'
import { useAppInitialization } from '../core/lifecycle/useAppInitialization.ts'
import AppLayout from './layout/AppLayout.vue'
import TitleBar from './layout/TitleBar.vue'
import UpdateModal from './layout/UpdateModal.vue'
import GlobalPowerCountdown from './layout/GlobalPowerCountdown.vue'
import AppClosingOverlay from './layout/AppClosingOverlay.vue'
import { openLaunchLogWindow } from '@/core/runtime/launch'
import { startSkippedInitializationStartup } from '@/app/bootstrap/skippedInitializationStartup'
import CursorEffectLayer from './layout/CursorEffectLayer.vue'
import AppearanceDecoration from './layout/AppearanceDecoration.vue'
import AppearanceTryOnDock from './layout/AppearanceTryOnDock.vue'
import NewYearCelebration from './layout/NewYearCelebration.vue'
import ThemeTokenBridge from './layout/ThemeTokenBridge'
import SessionConnectionPrompt from './layout/SessionConnectionPrompt.vue'
import DesktopSessionPromptDialog from './layout/DesktopSessionPromptDialog.vue'
import { useCursorEffectStore } from '../core/appearance/cursorEffectStore'
import { usePerformanceStore } from '../core/appearance/performance'
import { useLocale } from '../core/i18n/useLocale.ts'
import { useDesktopMascotHost } from './lifecycle/useDesktopMascotHost'
import { useTrayTaskActions } from './lifecycle/useTrayTaskActions'
import { isBackendRuntimeUpdating } from '../modules/update/useBackendRuntimeUpdate'
import { useSchedulerStore } from '@/modules/scheduler/public/store'
import { type TaskCreateIn } from '../api'
import { isDevelopmentEnvironment as isDev } from '@/core/runtime/environment'
import { useBackendI18nStore } from '@/core/i18n/backendI18n'
import I18nResourceGate from '@/app/layout/I18nResourceGate.vue'
import { navigateTo } from '@/app/router'
import { cancelAppEntry, resumePendingEntry, retryAppEntry } from '@/app/bootstrap/appEntry'

const logger = window.electronAPI.getLogger('App组件')

// 开发工作台及其依赖只进开发构建，生产包不包含存储编辑与调试工具。
const DebugPanel =
  import.meta.env.DEV &&
  isDev &&
  (window as Window & { __AUTO_MAS_E2E__?: boolean }).__AUTO_MAS_E2E__ !== true
    ? defineAsyncComponent(() => import('../modules/devtools/components/index.vue'))
    : null

const route = useRoute()
const { antdTheme } = useTheme()
const { antdLocale } = useLocale()
const { updateVisible, updateData, latestVersion, onUpdateConfirmed } = useUpdateModal()
const { isClosing } = useAppClosing()
const { playSound } = useAudioPlayer()
const { isInitialized, isBootstrapping, isAppReady } = useAppInitialization()
const cursorEffectStore = useCursorEffectStore()
const performanceStore = usePerformanceStore()
const languageResources = useBackendI18nStore()
const pageReady = ref(false)

// 判断是否为初始化页面
const isInitializationPage = computed(() => route.name === 'Initialization')

// 判断是否为独立页面（不需要 AppLayout 的页面：日志窗口、桌面分身）
const isStandalonePage = computed(() => route.name === 'Logs' || route.name === 'DesktopSession')

const { trackStartedTask } = useSchedulerStore()
const desktopSessionTasks = window.electronAPI?.onDesktopSessionTasksStarted?.(tasks => {
  if (isStandalonePage.value) return
  for (const task of tasks) {
    trackStartedTask({
      taskId: task.taskId,
      selectedTaskId: task.queueId,
      taskLabel: task.label,
      selectedMode: TaskMode.AUTO_PROXY,
      modeLabel: t('core.scheduler.mode.autoProxy'),
    })
  }
  void navigateTo('/scheduler')
})
onBeforeUnmount(() => desktopSessionTasks?.())
useDesktopMascotHost({
  isStandalonePage,
  isInitializationPage: computed(() => isInitializationPage.value || !languageResources.ready),
  playSound,
  trackStartedTask,
})
useTrayTaskActions({
  active: computed(
    () =>
      !isStandalonePage.value &&
      (isInitializationPage.value || (isAppReady.value && performanceStore.initialized))
  ),
  canStart: () => languageResources.ready && !isBackendRuntimeUpdating(),
  onStarted: task =>
    trackStartedTask({
      ...task,
      selectedMode: TaskMode.AUTO_PROXY,
      modeLabel: t('core.scheduler.mode.autoProxy'),
    }),
})

// 日志窗口属于初始化恢复；其他独立页面自行获取资源，不依赖主窗口的内存。
watch(
  () => languageResources.ready,
  ready => {
    if (!ready || isStandalonePage.value) return
    resumePendingEntry()
    if (isDev && !isInitializationPage.value && !isInitialized.value) {
      useAppInitialization().markAsInitialized()
    }
  }
)
async function recoverInitialization() {
  cancelAppEntry()
  languageResources.cancelEntry()
  sessionStorage.setItem('disableInitializationSkip', 'true')
  useAppInitialization().resetInitializationStatus()
  await navigateTo('/initialization', { replace: true })
}

onMounted(async () => {
  logger.info('App组件已挂载')
  logger.info('主题初始化完成')
  await performanceStore.initialize()
  logger.info(`性能模式初始化完成: ${performanceStore.lowPerformanceMode ? '低性能' : '标准'}`)
  await cursorEffectStore.load()
  logger.info(`光标效果初始化完成: ${cursorEffectStore.effect}`)
  logger.info(`初始化状态:
    isInitializationPage: ${isInitializationPage.value},
    isInitialized: ${isInitialized.value}
  `)

  // 注意：版本检查服务已在 appEntry.ts 中统一启动，此处不再重复启动

  // 播放欢迎音频（非初始化页面且已初始化时）
  if (!isInitializationPage.value && isInitialized.value) {
    logger.info('准备播放欢迎音频')
    await playSound('welcome_back')
  } else {
    logger.info(
      `跳过欢迎音频播放, 原因: ${isInitializationPage.value ? '当前是初始化页面' : '应用未初始化'}`
    )
  }
})
</script>

<template>
  <ConfigProvider :theme="antdTheme" :locale="antdLocale" :render-empty="renderEmpty">
    <ThemeTokenBridge />
    <DesktopSessionPromptDialog />
    <SessionConnectionPrompt />
    <AppearanceDecoration />
    <!-- 独立页面（如日志窗口）使用全屏布局，不包含 AppLayout -->
    <div v-if="isStandalonePage" class="standalone-container">
      <!-- 桌面分身使用启动词表，交接期间也能运行。 -->
      <router-view />
    </div>
    <!-- 宿主导航只依赖本地词表。后端连接和业务词表不再遮住整个窗口。 -->
    <div v-else class="app-container">
      <TitleBar />
      <AppLayout v-if="isInitializationPage">
        <router-view />
      </AppLayout>
      <AppLayout
        v-else-if="isInitialized && languageResources.ready && performanceStore.initialized"
        @page-ready="pageReady = true"
      />
      <AppLayout v-else>
        <I18nResourceGate
          v-if="languageResources.requested && !languageResources.ready"
          @retry="retryAppEntry"
          @recover="recoverInitialization"
        />
        <a-card v-else :title="t('bootstrap.navigation.comp_home')">
          <a-alert
            :type="isBootstrapping ? 'info' : 'warning'"
            :message="
              isBootstrapping
                ? t('bootstrap.launch.starting')
                : t('bootstrap.init.backend.notRunning')
            "
          />
          <a-space style="margin-top: 16px">
            <a-button
              v-if="!isBootstrapping"
              type="primary"
              @click="startSkippedInitializationStartup()"
            >
              {{ t('bootstrap.i18n.retry') }}
            </a-button>
            <a-button @click="openLaunchLogWindow('主页')">{{
              t('bootstrap.launch.viewLog')
            }}</a-button>
          </a-space>
        </a-card>
      </AppLayout>
      <AppearanceTryOnDock v-if="languageResources.ready && performanceStore.initialized" />
    </div>

    <!-- 开发构建才带调试面板；独立小窗口（日志、桌面分身）里它会盖住内容，不挂 -->
    <DebugPanel v-if="DebugPanel && !isStandalonePage && languageResources.ready" />

    <!-- 以下组件仅在初始化完成后挂载 -->
    <template v-if="isInitialized && languageResources.ready">
      <!-- 全局更新模态框 -->
      <UpdateModal
        v-model:visible="updateVisible"
        :update-data="updateData"
        :latest-version="latestVersion"
        @confirmed="onUpdateConfirmed"
      />

      <!-- 全局电源倒计时弹窗 -->
      <GlobalPowerCountdown />
    </template>

    <!-- 应用关闭遮罩 - 始终可用 -->
    <AppClosingOverlay :visible="isClosing" />
    <CursorEffectLayer v-if="isAppReady && performanceStore.initialized" />
    <NewYearCelebration
      v-if="
        isInitialized &&
        pageReady &&
        languageResources.ready &&
        performanceStore.initialized &&
        !isInitializationPage &&
        !isStandalonePage &&
        !isClosing
      "
    />
  </ConfigProvider>
</template>

<style>
* {
  box-sizing: border-box;
}

#app {
  background: transparent;
}

.app-container {
  position: relative;
  height: 100vh;
  display: flex;
  flex-direction: column;
}

.standalone-container {
  position: relative;
  z-index: 1;
  height: 100vh;
  width: 100vw;
  overflow: hidden;
}
</style>
