import clsx from 'clsx'
import { useEffect, useRef, useState } from 'react'
import { useTranslate } from '../../i18n/index.js'
import {
  loadSessionFeedback,
  rateAnswer,
  retractRating,
  useFeedbackStore,
} from '../../services/chat/feedback.js'
import { Button } from '../base/Button.js'
import { IconButton } from '../base/IconButton.js'
import { showToast } from '../base/toastState.js'
import styles from './FeedbackActions.module.css'

/** 16px 线性图标；down 直接旋转 180°，保证两个按钮视觉重量一致。 */
const ThumbIcon = ({ down = false }: { down?: boolean }) => (
  <svg
    width="16"
    height="16"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="1.6"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden="true"
    style={down ? { transform: 'rotate(180deg)' } : undefined}
  >
    <path d="M7 10v12" />
    <path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z" />
  </svg>
)

/**
 * 每条已完成回答下的 👍/👎。点差评会立即记一条评价，并展开可选原因；
 * 原因会随下一次请求进入 BFF，作为该会话后续回答的调整依据。
 */
export const FeedbackActions = ({
  sessionId,
  messageId,
  question,
  answer,
  disabled,
}: {
  sessionId: string
  messageId: string
  question: string
  answer: string
  disabled?: boolean
}) => {
  const t = useTranslate()
  const item = useFeedbackStore((state) => state.bySession[sessionId]?.[messageId])
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  useEffect(() => {
    void loadSessionFeedback(sessionId)
  }, [sessionId])

  useEffect(() => {
    if (!open) {
      return
    }
    setDraft(item?.comment ?? '')
    textareaRef.current?.focus()
    const onPointerDown = (event: MouseEvent) => {
      if (!wrapRef.current?.contains(event.target as Node)) {
        setOpen(false)
      }
    }
    document.addEventListener('mousedown', onPointerDown)
    return () => document.removeEventListener('mousedown', onPointerDown)
    // 只在展开时同步一次草稿，输入过程中不被外部状态覆盖
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])

  const choose = async (rating: 'up' | 'down') => {
    if (saving || disabled) {
      return
    }
    if (item?.rating === rating) {
      setSaving(true)
      try {
        await retractRating(sessionId, messageId)
        setOpen(false)
        showToast({ key: 'feedbackRetracted' })
      } catch {
        showToast({ key: 'feedbackFailed', type: 'error' })
      } finally {
        setSaving(false)
      }
      return
    }
    setSaving(true)
    try {
      await rateAnswer({ sessionId, messageId, rating, comment: item?.comment, question, answer })
      if (rating === 'down') {
        setOpen(true)
      } else {
        setOpen(false)
        showToast({ key: 'feedbackSaved' })
      }
    } catch {
      showToast({ key: 'feedbackFailed', type: 'error' })
    } finally {
      setSaving(false)
    }
  }

  const submitComment = async () => {
    if (saving) {
      return
    }
    setSaving(true)
    try {
      await rateAnswer({
        sessionId,
        messageId,
        rating: 'down',
        comment: draft,
        question,
        answer,
      })
      setOpen(false)
      showToast({ key: 'feedbackSaved' })
    } catch {
      showToast({ key: 'feedbackFailed', type: 'error' })
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className={styles.wrap} ref={wrapRef}>
      <IconButton
        icon={<ThumbIcon />}
        tooltip={t('feedbackHelpful')}
        tooltipPlacement="bottom"
        aria-pressed={item?.rating === 'up'}
        disabled={disabled || saving}
        className={clsx(item?.rating === 'up' && styles.activeUp)}
        onClick={() => void choose('up')}
      />
      <IconButton
        icon={<ThumbIcon down />}
        tooltip={t('feedbackNotHelpful')}
        tooltipPlacement="bottom"
        aria-pressed={item?.rating === 'down'}
        disabled={disabled || saving}
        className={clsx(item?.rating === 'down' && styles.activeDown)}
        onClick={() => void choose('down')}
      />
      {open ? (
        <div className={styles.panel} role="dialog" aria-label={t('feedbackReasonTitle')}>
          <div className={styles.title}>{t('feedbackReasonTitle')}</div>
          <textarea
            ref={textareaRef}
            className={styles.textarea}
            value={draft}
            maxLength={2000}
            placeholder={t('feedbackReasonPlaceholder')}
            aria-label={t('feedbackReasonPlaceholder')}
            onChange={(event) => setDraft(event.target.value)}
          />
          <div className={styles.panelActions}>
            <Button variant="outlined" size="s" onClick={() => setOpen(false)}>
              {t('cancel')}
            </Button>
            <Button size="s" disabled={saving} onClick={() => void submitComment()}>
              {t('feedbackSubmit')}
            </Button>
          </div>
        </div>
      ) : null}
    </div>
  )
}
