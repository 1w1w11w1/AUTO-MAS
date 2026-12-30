import { managesBackendProcess } from '@/core/runtime/environment'
import { useAppInitialization } from '@/core/lifecycle/useAppInitialization'
import { enterApp } from '@/app/bootstrap/appEntry'
import { beginInitializationAnalytics } from '@/core/telemetry/analytics'
import { connectionState } from '@/core/websocket/connection'

const logger = window.electronAPI.getLogger('跳过初始化启动')

let startupPromise: Promise<void> | null = null

export function startSkippedInitializationStartup(): Promise<void> {
  if (startupPromise) {
    return startupPromise
  }

  const { beginBootstrap, finishBootstrap } = useAppInitialization()
  beginBootstrap()
  const operation = beginInitializationAnalytics()

  startupPromise = (async () => {
    const api = window.electronAPI
    let failureOutcome: 'failure' | 'cancelled' = 'failure'

    try {
      if (managesBackendProcess()) {
        const backendStatus = await api.backendStatus?.().catch(() => null)

        if (!backendStatus?.isRunning) {
          logger.info('检测到后端未运行，开始后台启动')
          const result = await api.backendStart?.()
          if (!result?.success) {
            if (result?.code === 'OPERATION_CANCELLED') failureOutcome = 'cancelled'
            throw new Error(result?.error || '后端启动失败')
          }
        } else {
          logger.info(`检测到后端已运行，PID: ${backendStatus.pid ?? 'unknown'}`)
        }
      }

      const success = await enterApp('跳过初始化直接进入首页', true)
      if (!success) {
        operation.finish({
          flow_kind: 'skip',
          runtime_mode: 'unknown',
          failed_stage: 'unknown',
          outcome: 'failure',
        })
        return
      }
      operation.finish({
        flow_kind: 'skip',
        runtime_mode: 'unknown',
        failed_stage: 'none',
        outcome: connectionState().value === 'open' ? 'success' : 'unconfirmed',
      })
    } catch (error) {
      operation.finish({
        flow_kind: 'skip',
        runtime_mode: 'unknown',
        failed_stage: 'backend',
        outcome: failureOutcome,
      })
      const errorMsg = error instanceof Error ? error.message : String(error)
      logger.error(`跳过初始化启动失败: ${errorMsg}`)
    } finally {
      finishBootstrap()
      startupPromise = null
    }
  })()

  return startupPromise
}
