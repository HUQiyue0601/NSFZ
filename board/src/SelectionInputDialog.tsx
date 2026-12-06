import { useEffect, useId, useState } from 'react'
import type { SelectedRect, SelectionSubmission } from './agent'
import './SelectionInputDialog.css'

export interface SelectionInputDialogProps {
  selectedRect: SelectedRect
  anchor: { x: number; y: number }
  onSubmit: (payload: SelectionSubmission) => void
  onCancel: () => void
}

const DIALOG_WIDTH = 340
const DIALOG_HEIGHT = 230

export function SelectionInputDialog({
  selectedRect,
  anchor,
  onSubmit,
  onCancel,
}: SelectionInputDialogProps) {
  const fieldId = useId()
  const [requirement, setRequirement] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onCancel()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onCancel])

  const left = clamp(anchor.x, 12, window.innerWidth - DIALOG_WIDTH - 12)
  const top = clamp(anchor.y, 12, window.innerHeight - DIALOG_HEIGHT - 12)

  const submit = () => {
    const userRequirement = requirement.trim()
    if (!userRequirement) {
      setError('请先写下想让 Agent 讲解或动画化的内容')
      return
    }
    onSubmit({ selectedRect, userRequirement })
  }

  return (
    <form
      className="sid-dialog"
      style={{ left, top, width: DIALOG_WIDTH }}
      onSubmit={(event) => {
        event.preventDefault()
        submit()
      }}
      onPointerDown={(event) => event.stopPropagation()}
    >
      <div className="sid-title">框选区域的需求</div>
      <p className="sid-meta">
        页面坐标 {Math.round(selectedRect.x)}, {Math.round(selectedRect.y)} ·{' '}
        {Math.round(selectedRect.w)} × {Math.round(selectedRect.h)}
      </p>
      <label className="sid-label" htmlFor={fieldId}>
        想生成什么动画和讲解
      </label>
      <textarea
        id={fieldId}
        className="sid-input"
        autoFocus
        rows={4}
        placeholder="例如：用动画说明板块边界是怎么相对运动的"
        value={requirement}
        onChange={(event) => {
          setRequirement(event.target.value)
          if (error) setError('')
        }}
      />
      {error ? <p className="sid-error">{error}</p> : null}
      <div className="sid-actions">
        <button className="sid-btn sid-btn-ghost" type="button" onClick={onCancel}>
          取消
        </button>
        <button className="sid-btn sid-btn-primary" type="submit">
          提交
        </button>
      </div>
    </form>
  )
}

function clamp(value: number, min: number, max: number) {
  if (max < min) return min
  return Math.min(Math.max(value, min), max)
}
