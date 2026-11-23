import { create } from 'zustand'
import {
  deleteFeedback,
  fetchFeedback,
  putFeedback,
  type FeedbackItem,
  type FeedbackRating,
} from '../api/client.js'
import { useSettings } from '../settings.js'

/** 一条回答的评价；按 session + message 缓存，避免每条回答单独请求。 */
type FeedbackState = {
  bySession: Record<string, Record<string, FeedbackItem>>
  loaded: Record<string, boolean>
  loading: Record<string, boolean>
}

export const useFeedbackStore = create<FeedbackState>(() => ({
  bySession: {},
  loaded: {},
  loading: {},
}))

const token = () => useSettings.getState().apiKey ?? ''

/** 首次渲染某会话时拉一次全量评价；失败静默，不阻塞对话。 */
export const loadSessionFeedback = async (sessionId: string): Promise<void> => {
  const state = useFeedbackStore.getState()
  if (state.loaded[sessionId] || state.loading[sessionId]) {
    return
  }
  useFeedbackStore.setState((current) => ({
    loading: { ...current.loading, [sessionId]: true },
  }))
  try {
    const items = await fetchFeedback(token(), sessionId)
    useFeedbackStore.setState((current) => ({
      bySession: {
        ...current.bySession,
        [sessionId]: Object.fromEntries(items.map((item) => [item.messageId, item])),
      },
      loaded: { ...current.loaded, [sessionId]: true },
    }))
  } catch {
    // 反馈接口不可用时保持空状态；用户仍可提交，提交失败会提示。
  } finally {
    useFeedbackStore.setState((current) => ({
      loading: { ...current.loading, [sessionId]: false },
    }))
  }
}

export const getFeedback = (sessionId: string, messageId: string): FeedbackItem | undefined =>
  useFeedbackStore.getState().bySession[sessionId]?.[messageId]

const setItem = (sessionId: string, messageId: string, item: FeedbackItem | null) => {
  useFeedbackStore.setState((state) => {
    const current = Object.assign({}, state.bySession[sessionId])
    if (item) {
      current[messageId] = item
    } else {
      delete current[messageId]
    }
    return { bySession: { ...state.bySession, [sessionId]: current } }
  })
}

export type RateAnswerInput = {
  sessionId: string
  messageId: string
  rating: FeedbackRating
  comment?: string
  question?: string
  answer?: string
}

/** 提交/更新评价：先乐观更新，失败回滚并抛给调用方提示。 */
export const rateAnswer = async (input: RateAnswerInput): Promise<void> => {
  const previous = getFeedback(input.sessionId, input.messageId)
  const now = Date.now()
  setItem(input.sessionId, input.messageId, {
    sessionId: input.sessionId,
    messageId: input.messageId,
    rating: input.rating,
    comment: input.comment ?? previous?.comment ?? '',
    createdAt: previous?.createdAt ?? now,
    updatedAt: now,
  })
  try {
    const saved = await putFeedback(token(), input)
    setItem(input.sessionId, input.messageId, saved)
  } catch (error) {
    setItem(input.sessionId, input.messageId, previous ?? null)
    throw error
  }
}

/** 撤销评价（再次点同一按钮时）。 */
export const retractRating = async (sessionId: string, messageId: string): Promise<void> => {
  const previous = getFeedback(sessionId, messageId)
  if (!previous) {
    return
  }
  setItem(sessionId, messageId, null)
  try {
    await deleteFeedback(token(), sessionId, messageId)
  } catch (error) {
    setItem(sessionId, messageId, previous)
    throw error
  }
}
