import { translate, type TranslationMessage } from '../../i18n/index.js'
import { readMessageEvent } from './parseEvent.js'
import { readServerSentEvents } from './sse.js'
import type {
  ApiErrorBody,
  CreateMessageRequest,
  FileObject,
  FilePurpose,
  MessageStreamEvent,
} from './types.js'

/** 构建期 API 地址，默认 https://api.deepseek.com；本地开发支持开发服务器代理 */
export const API_ORIGIN = __API_ORIGIN__
/** Anthropic 兼容接口的前缀 */
const ANTHROPIC_BASE_URL = `${API_ORIGIN}/anthropic/v1`
/** 引用 Files API 上传的图片、调用 Anthropic 兼容 Files API 时必须携带 */
const FILES_BETA = 'files-api-2025-04-14'

export type ApiErrorKind =
  /** 非 2xx 响应 */
  | 'http'
  /** 流中返回的错误帧（如等待生成超时），随后连接关闭 */
  | 'stream'
  /** 请求没有到达服务端（断网、跨域被拦截等） */
  | 'network'
  /** 流在 message_stop 之前结束 */
  | 'interrupted'
  /** 响应不符合协议（如非 SSE 响应） */
  | 'protocol'

export class ApiError extends Error {
  readonly localMessage?: TranslationMessage

  constructor(
    readonly kind: ApiErrorKind,
    message: string | TranslationMessage,
    readonly status?: number
  ) {
    super(typeof message === 'string' ? message : translate(message.key, message.params))
    this.name = 'ApiError'
    this.localMessage = typeof message === 'string' ? undefined : message
  }
}

const isErrorBody = (value: unknown): value is ApiErrorBody =>
  typeof value === 'object' &&
  value !== null &&
  'error' in value &&
  typeof (value as ApiErrorBody).error?.message === 'string'

const readErrorResponse = async (
  response: Response,
  kind: 'http' | 'protocol' = 'http',
  fallback = response.statusText
): Promise<ApiError> => {
  const text = await response.text().catch(() => '')
  let message = text || fallback
  try {
    const body: unknown = JSON.parse(text)
    if (isErrorBody(body)) {
      message = body.error.message
    }
  } catch {
    // 非 JSON 响应体直接展示原文
  }
  return new ApiError(kind, message, response.status)
}

export const request = async (url: string, init: RequestInit): Promise<Response> => {
  let response: Response
  try {
    response = await fetch(url, init)
  } catch (error) {
    if (init.signal?.aborted) {
      throw error
    }
    throw new ApiError('network', error instanceof Error ? error.message : String(error))
  }
  if (!response.ok) {
    throw await readErrorResponse(response)
  }
  return response
}

const anthropicHeaders = (apiKey: string, beta: boolean): Record<string, string> => ({
  // DeepSeek 兼容接口的鉴权方式，也可使用 Authorization: Bearer。
  'x-api-key': apiKey,
  // Files API 和通过 file_id 引用图片时必传；纯文本聊天无需携带。
  ...(beta ? { 'anthropic-beta': FILES_BETA } : {}),
})

/** 用 GET /models 校验 API Key（不产生费用） */
export const verifyApiKey = async (apiKey: string, signal?: AbortSignal): Promise<void> => {
  await request(`${API_ORIGIN}/models`, {
    method: 'GET',
    headers: { Authorization: `Bearer ${apiKey}` },
    signal,
  })
}

/** 读取文件为纯 base64（去掉 data URL 前缀） */
const fileToBase64 = (blob: Blob, signal?: AbortSignal): Promise<string> =>
  new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('上传已取消', 'AbortError'))
      return
    }
    const reader = new FileReader()
    reader.onerror = () => reject(reader.error ?? new Error('读取图片失败'))
    reader.onload = () => {
      const result = typeof reader.result === 'string' ? reader.result : ''
      const comma = result.indexOf(',')
      resolve(comma >= 0 ? result.slice(comma + 1) : '')
    }
    reader.readAsDataURL(blob)
  })

/**
 * POST /anthropic/v1/files 上传图片（不设过期时间，会话里的历史附件一直可用）。
 * 只收图片：前端压到 ~1MB 后以 JSON + base64 提交，后端按 file_id 存盘。
 */
export const uploadFile = async (
  apiKey: string,
  file: File,
  purpose: FilePurpose | null,
  signal?: AbortSignal
): Promise<FileObject> => {
  const data = await fileToBase64(file, signal)
  const response = await request(`${ANTHROPIC_BASE_URL}/files`, {
    method: 'POST',
    headers: { ...anthropicHeaders(apiKey, true), 'content-type': 'application/json' },
    body: JSON.stringify({
      filename: file.name,
      media_type: file.type,
      data,
      ...(purpose ? { purpose } : {}),
    }),
    signal,
  })
  return (await response.json()) as FileObject
}

/** DELETE /anthropic/v1/files/{file_id} */
export const deleteFile = async (apiKey: string, fileId: string): Promise<void> => {
  await request(`${ANTHROPIC_BASE_URL}/files/${encodeURIComponent(fileId)}`, {
    method: 'DELETE',
    headers: anthropicHeaders(apiKey, true),
  })
}

const hasFile = (body: CreateMessageRequest) =>
  body.messages.some(
    (message) =>
      typeof message.content !== 'string' &&
      message.content.some((block) => block.type === 'image' || block.type === 'document')
  )

/**
 * POST /anthropic/v1/messages（stream: true），逐个产出流式事件，收到 message_stop 时结束。
 * ping、保活注释与无法解析的内容不产出；中止请求时抛出 signal 的 AbortError。
 */
export async function* streamMessage(
  apiKey: string,
  body: CreateMessageRequest,
  signal: AbortSignal,
  sessionId?: string
): AsyncGenerator<MessageStreamEvent> {
  const response = await request(`${ANTHROPIC_BASE_URL}/messages`, {
    method: 'POST',
    headers: {
      ...anthropicHeaders(apiKey, hasFile(body)),
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
      // BFF 用会话 ID 关联反馈：同一会话的差评会注入后续回答。
      ...(sessionId ? { 'x-chat-session': sessionId } : {}),
    },
    body: JSON.stringify({ ...body, stream: true }),
    signal,
  })
  const contentType = response.headers.get('Content-Type') ?? ''
  if (!response.body || !contentType.includes('text/event-stream')) {
    throw await readErrorResponse(response, 'protocol', '')
  }
  for await (const { event: eventName, data } of readServerSentEvents(response.body, signal)) {
    let payload: unknown
    try {
      payload = JSON.parse(data)
    } catch {
      if (eventName !== 'error') {
        continue
      }
    }
    if (isErrorBody(payload)) {
      throw new ApiError('stream', payload.error.message)
    }
    if (eventName === 'error') {
      throw new ApiError('stream', data)
    }
    const event = readMessageEvent(payload)
    if (!event) {
      continue
    }
    yield event
    if (event.type === 'message_stop') {
      return
    }
  }
  // 服务端没有提供错误内容时保持为空，不推测断流原因。
  throw new ApiError('interrupted', '')
}

/** 回答评价：up = 满意，down = 不满意 */
export type FeedbackRating = 'up' | 'down'

export type FeedbackItem = {
  sessionId: string
  messageId: string
  rating: FeedbackRating
  comment: string
  createdAt: number
  updatedAt: number
}

type FeedbackWireItem = {
  session_id: string
  message_id: string
  rating: FeedbackRating
  comment?: string
  created_at?: number
  updated_at?: number
}

const toFeedbackItem = (wire: FeedbackWireItem): FeedbackItem => ({
  sessionId: wire.session_id,
  messageId: wire.message_id,
  rating: wire.rating,
  comment: wire.comment ?? '',
  createdAt: wire.created_at ?? 0,
  updatedAt: wire.updated_at ?? 0,
})

const feedbackHeaders = (apiKey: string): Record<string, string> => ({
  'Content-Type': 'application/json',
  ...(apiKey ? { 'x-api-key': apiKey } : {}),
})

export type PutFeedbackInput = {
  sessionId: string
  messageId: string
  rating: FeedbackRating
  comment?: string
  question?: string
  answer?: string
}

/** POST /feedback：记录或更新一条评价（同一 message 以最后一次为准）。 */
export const putFeedback = async (
  apiKey: string,
  input: PutFeedbackInput,
  signal?: AbortSignal
): Promise<FeedbackItem> => {
  const response = await request(`${API_ORIGIN}/feedback`, {
    method: 'POST',
    headers: feedbackHeaders(apiKey),
    body: JSON.stringify({
      session_id: input.sessionId,
      message_id: input.messageId,
      rating: input.rating,
      comment: input.comment ?? '',
      question: input.question ?? '',
      answer: input.answer ?? '',
    }),
    signal,
  })
  const body = (await response.json()) as { item: FeedbackWireItem }
  return toFeedbackItem(body.item)
}

/** GET /feedback?session_id=…：读取会话内的全部评价。 */
export const fetchFeedback = async (
  apiKey: string,
  sessionId: string,
  signal?: AbortSignal
): Promise<FeedbackItem[]> => {
  const response = await request(
    `${API_ORIGIN}/feedback?session_id=${encodeURIComponent(sessionId)}`,
    { headers: feedbackHeaders(apiKey), signal }
  )
  const body = (await response.json()) as { items?: FeedbackWireItem[] }
  return (body.items ?? []).map(toFeedbackItem)
}

/** DELETE /feedback：撤销一条评价。 */
export const deleteFeedback = async (
  apiKey: string,
  sessionId: string,
  messageId: string,
  signal?: AbortSignal
): Promise<void> => {
  await request(
    `${API_ORIGIN}/feedback?session_id=${encodeURIComponent(sessionId)}&message_id=${encodeURIComponent(messageId)}`,
    { method: 'DELETE', headers: feedbackHeaders(apiKey), signal }
  )
}
