import { useState } from 'react'
import './HistoryPanel.css'

export interface HistoryItem {
  id: string
  /** 片段链；缩略图取第一段。 */
  clipUrls: string[]
  explanation: string
  /** 对应卡片的 shape id（每张历史记录都必然来自白板上的卡片）。 */
  shapeId: string
}

export interface HistoryPanelProps {
  items: HistoryItem[]
  hint: string | null
  onSelect: (item: HistoryItem) => void
}

export function HistoryPanel({ items, hint, onSelect }: HistoryPanelProps) {
  const [isHovered, setIsHovered] = useState(false)

  return (
    <div 
      className={`hp-panel ${isHovered ? 'hp-expanded' : 'hp-collapsed'}`}
      aria-label="历史记录"
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
    >
      {/* 收缩时的圆形图标 */}
      <div className="hp-icon">
        <svg viewBox="0 0 24 24" width="26" height="26" stroke="currentColor" strokeWidth="2" fill="none" strokeLinecap="round" strokeLinejoin="round">
          <circle cx="12" cy="12" r="10"></circle>
          <polyline points="12 6 12 12 16 14"></polyline>
        </svg>
        {items.length > 0 && <span className="hp-badge">{items.length}</span>}
      </div>

      {/* 展开时显示的内容 */}
      <div className="hp-content">
        <header className="hp-header">
          <h2>历史记录</h2>
          <span>{items.length}</span>
        </header>
        {hint ? <p className="hp-hint">{hint}</p> : null}
        {items.length === 0 ? (
          <p className="hp-empty">还没有讲解卡片。框选一块内容并提交后，生成的动画会出现在这里。</p>
        ) : null}
        <ul className="hp-list">
          {items.map((item) => {
            const preview = item.explanation.replace(/\s+/g, ' ').trim()
            const short = preview.length > 42 ? `${preview.slice(0, 42)}…` : preview
            const thumb = item.clipUrls[0] ?? ''
            return (
              <li key={item.id}>
                <button className="hp-item" type="button" onClick={() => onSelect(item)}>
                  <span className="hp-thumb">
                    {thumb.endsWith('.png') || thumb.endsWith('.jpg') ? (
                      <img src={thumb} alt="" />
                    ) : thumb ? (
                      <video src={thumb} muted loop autoPlay playsInline />
                    ) : null}
                  </span>
                  <span className="hp-copy">
                    <span className="hp-text">{short || '未命名讲解'}</span>
                    <span className="hp-tag">
                      {item.clipUrls.length > 1
                        ? `点击飞到卡片 · ${item.clipUrls.length} 段`
                        : '点击飞到卡片'}
                    </span>
                  </span>
                </button>
              </li>
            )
          })}
        </ul>
      </div>
    </div>
  )
}