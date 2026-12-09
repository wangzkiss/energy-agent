import clsx from 'clsx'
import { useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useAnchoredPosition, useDismiss } from './anchored.js'
import { IconCheckOutline16, IconChevronDownOutline14 } from './icons.js'
import styles from './Combobox.module.css'

/**
 * 可输入的组合框：输入框可自由编辑，右侧箭头展开候选列表。
 * 与原生 datalist 不同，候选列表不按输入值过滤——已获取的全部选项始终可见，
 * 列表与输入框同宽、最高 320px，超出在列表内滚动。点外部或 Esc 关闭。
 */
export const Combobox = ({
  value,
  options,
  onChange,
  placeholder,
  ariaLabel,
  inputClassName,
}: {
  value: string
  options: string[]
  onChange: (value: string) => void
  placeholder?: string
  ariaLabel?: string
  /** 输入框样式由使用方提供，保持与同表单其他输入框一致 */
  inputClassName?: string
}) => {
  const [open, setOpen] = useState(false)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const { anchorRef, floatingRef, position } = useAnchoredPosition<
    HTMLDivElement,
    HTMLDivElement
  >(open, { maxHeight: 320, minSpace: 160, matchAnchorWidth: true, measureKey: options })
  useDismiss(open, [anchorRef, floatingRef], () => setOpen(false), { captureEscape: true })

  const toggle = () => {
    if (!options.length) {
      return
    }
    setOpen((previous) => !previous)
  }

  return (
    <div ref={anchorRef} className={styles.root}>
      <input
        ref={inputRef}
        className={clsx(inputClassName, styles.input)}
        value={value}
        spellCheck={false}
        autoComplete="off"
        role="combobox"
        aria-label={ariaLabel}
        aria-expanded={open}
        aria-autocomplete="list"
        placeholder={placeholder}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'ArrowDown' && !open && options.length) {
            event.preventDefault()
            setOpen(true)
          }
        }}
      />
      {options.length ? (
        <button
          type="button"
          className={styles.arrow}
          aria-label={ariaLabel}
          aria-haspopup="listbox"
          aria-expanded={open}
          tabIndex={-1}
          onClick={() => {
            toggle()
            inputRef.current?.focus()
          }}
        >
          <IconChevronDownOutline14 />
        </button>
      ) : null}
      {open && options.length
        ? createPortal(
            <div
              ref={floatingRef}
              className={styles.menu}
              style={position ?? undefined}
              role="listbox"
              aria-label={ariaLabel}
            >
              {options.map((option) => (
                <div
                  key={option}
                  role="option"
                  aria-selected={option === value}
                  className={styles.option}
                  // 用 pointerdown 抢在输入框 blur 之前完成选择
                  onPointerDown={(event) => {
                    event.preventDefault()
                    setOpen(false)
                    onChange(option)
                    inputRef.current?.focus()
                  }}
                >
                  <span className={styles.optionLabel}>{option}</span>
                  {option === value ? <IconCheckOutline16 /> : null}
                </div>
              ))}
            </div>,
            document.body
          )
        : null}
    </div>
  )
}
