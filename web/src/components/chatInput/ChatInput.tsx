import clsx from 'clsx'
import { memo, useLayoutEffect, useRef } from 'react'
import {
  IconPaperclipOutline16,
  IconSendOutline16,
  IconStopFill16,
  IconThinkOutline14,
} from '../base/icons.js'
import { setThinking, useSettings } from '../../services/settings.js'
import { useIsMobile } from '../../app/viewport.js'
import { sendMessage, stopReply, useChatStore } from '../../services/chat/store.js'
import {
  EMPTY_DRAFT,
  addDraftFiles,
  removeDraftAttachment,
  retryDraftAttachment,
  setDraftText,
  useDrafts,
} from '../../services/chat/drafts.js'
import { useUploads } from '../../services/attachments.js'
import { stopReadAloud } from '../../services/speech/readAloud.js'
import { Tooltip } from '../base/Tooltip.js'
import { showToast } from '../base/toastState.js'
import { ensureApiKey } from '../settings/settingsDialogState.js'
import { useTranslate } from '../../i18n/index.js'
import { DraftAttachments } from './DraftAttachments.js'
import styles from './ChatInput.module.css'

/** 支持直接粘贴/上传的图片类型（与 BFF 的 Files API 白名单一致） */
const IMAGE_ACCEPT = 'image/png,image/jpeg,image/webp,image/gif'

/** 能效 Agent 输入框：文本 + 图片 + 深度思考开关 + 发送/停止。 */
export const ChatInput = memo(function ChatInput({ sessionId }: { sessionId: string | null }) {
  return <Input key={sessionId === null ? 'new' : `session:${sessionId}`} sessionId={sessionId} />
})

const Input = ({ sessionId }: { sessionId: string | null }) => {
  const t = useTranslate()
  const draft = useDrafts((state) => state.drafts.get(sessionId) ?? EMPTY_DRAFT)
  const { text, attachments } = draft
  const setText = (value: string) => setDraftText(sessionId, value)
  const uploadTasks = useUploads((state) => state.tasks)
  const streaming = useChatStore(
    (state) => sessionId !== null && Object.hasOwn(state.streaming, sessionId)
  )
  const thinking = useSettings((state) => state.thinking)
  const importingHistory = useChatStore((state) => state.importingHistory)
  const isMobile = useIsMobile()
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const togglesRef = useRef<HTMLDivElement>(null)

  useLayoutEffect(() => {
    const toggles = togglesRef.current
    if (!toggles) {
      return
    }

    const updateLabels = () => {
      toggles.classList.remove(styles.collapsedToggles)
      toggles.classList.toggle(styles.collapsedToggles, toggles.scrollWidth > toggles.clientWidth)
    }

    updateLabels()
    const observer = new ResizeObserver(updateLabels)
    observer.observe(toggles)
    return () => observer.disconnect()
  }, [t])

  const uploading = attachments.some(
    (item) => !uploadTasks[item.id] || uploadTasks[item.id].status === 'uploading'
  )
  const failed = attachments.some((item) => uploadTasks[item.id]?.status === 'error')
  const hasContent = text.trim().length > 0 || attachments.length > 0
  const canSend = !importingHistory && !streaming && hasContent && !uploading && !failed

  const addFiles = (files: File[]) => {
    if (files.length === 0) {
      return
    }
    const images = files.filter((file) => file.type.startsWith('image/'))
    if (images.length < files.length) {
      showToast(t('imageOnly'))
    }
    if (images.length === 0 || !ensureApiKey()) {
      return
    }
    const apiKey = useSettings.getState().apiKey
    if (!apiKey) {
      return
    }
    void addDraftFiles(sessionId, images, apiKey).then((error) => {
      if (error) {
        showToast(t(error.key, error.params))
      }
    })
  }

  const send = () => {
    if (!canSend) {
      return
    }
    if (!ensureApiKey() || !sendMessage(sessionId)) {
      return
    }
    stopReadAloud()
    if (isMobile) {
      textareaRef.current?.blur()
    } else {
      textareaRef.current?.focus()
    }
  }

  const apiKey = useSettings((state) => state.apiKey)

  return (
    <div
      className={clsx(styles.wrapper, sessionId === null ? styles.home : styles.session)}
      onClick={(event) => {
        if (event.target === event.currentTarget) {
          textareaRef.current?.focus({ preventScroll: true })
        }
      }}
    >
      <DraftAttachments
        items={attachments}
        onRetry={(id) => {
          if (apiKey) {
            retryDraftAttachment(sessionId, id, apiKey)
          }
        }}
        onRemove={(id) => removeDraftAttachment(sessionId, id)}
      />
      <div className={styles.textareaWrapper}>
        <textarea
          ref={textareaRef}
          className={styles.textarea}
          placeholder={
            attachments.length > 0 ? t('chatInputPlaceholderImage') : t('chatInputPlaceholderChat')
          }
          rows={2}
          autoFocus={!isMobile}
          disabled={importingHistory}
          value={text}
          onChange={(event) => setText(event.target.value)}
          onPaste={(event) => {
            const files = Array.from(event.clipboardData?.items ?? [])
              .filter((item) => item.kind === 'file' && item.type.startsWith('image/'))
              .map((item) => item.getAsFile())
              .filter((file): file is File => file !== null)
            if (files.length > 0) {
              // 截图粘贴优先当作图片，不再把文件名/富文本塞进输入框
              event.preventDefault()
              addFiles(files)
            }
          }}
          onMouseDown={(event) => {
            if (isMobile && event.button === 0 && document.activeElement !== event.currentTarget) {
              event.preventDefault()
              event.currentTarget.focus({ preventScroll: true })
            }
          }}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault()
              send()
            }
          }}
        />
        <div className={styles.mirror} aria-hidden>
          {`${text}\n`}
        </div>
      </div>
      <div className={styles.functionRow}>
        <div ref={togglesRef} className={styles.toggles}>
          <Tooltip content={t('attachImageTooltip')}>
            <button
              type="button"
              className={styles.toggle}
              aria-label={t('attachImage')}
              onClick={() => {
                if (ensureApiKey()) {
                  fileInputRef.current?.click()
                }
              }}
            >
              <IconPaperclipOutline16 />
              <span className={styles.toggleLabel}>{t('attachImage')}</span>
            </button>
          </Tooltip>
          <Tooltip content={t('deactivatedThinkTooltip')}>
            <button
              type="button"
              className={clsx(styles.toggle, thinking && styles.selected)}
              aria-label={t('thinkingSwitch')}
              aria-pressed={thinking}
              onClick={() => setThinking(!thinking)}
            >
              <IconThinkOutline14 />
              <span className={styles.toggleLabel}>{t('thinkingSwitch')}</span>
            </button>
          </Tooltip>
        </div>
        <input
          ref={fileInputRef}
          type="file"
          accept={IMAGE_ACCEPT}
          multiple
          hidden
          onChange={(event) => {
            addFiles(Array.from(event.target.files ?? []))
            event.target.value = ''
          }}
        />
        <div className={styles.right}>
          {streaming && sessionId ? (
            <button
              type="button"
              className={styles.sendButton}
              aria-label={t('chatInputStopButtonTooltip')}
              onClick={() => {
                stopReadAloud()
                stopReply(sessionId)
              }}
            >
              <IconStopFill16 />
            </button>
          ) : (
            <button
              type="button"
              className={clsx(styles.sendButton, !canSend && styles.disabled)}
              aria-label={t('send')}
              aria-disabled={!canSend}
              onClick={send}
            >
              <IconSendOutline16 />
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
