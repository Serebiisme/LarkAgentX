import { useId } from 'react'

/** Lark AI 标志：蓝青渐变圆角方标 + 飞翼剪影 + AI 星芒 */
export function Mark({ className, size = 24 }: { className?: string; size?: number }) {
  const id = useId().replace(/:/g, '')
  return (
    <svg viewBox="0 0 64 64" width={size} height={size} aria-hidden="true" className={className}>
      <defs>
        <linearGradient id={`la-bg-${id}`} x1="8" y1="6" x2="58" y2="58" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="#1d4ed8" />
          <stop offset="55%" stopColor="#2563eb" />
          <stop offset="100%" stopColor="#06b6d4" />
        </linearGradient>
        <linearGradient id={`la-w-${id}`} x1="16" y1="18" x2="48" y2="48" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="#ffffff" />
          <stop offset="100%" stopColor="#dbeafe" />
        </linearGradient>
      </defs>
      <rect x="4" y="4" width="56" height="56" rx="16" fill={`url(#la-bg-${id})`} />
      <path fill={`url(#la-w-${id})`} d="M16 37.5L44.5 18.5C46 17.5 47.7 19.1 46.8 20.6L34.2 46.2C33.4 47.8 31.1 47.7 30.4 46L27.1 38.2L17.2 40.3C15.4 40.7 14.5 38.5 16 37.5Z" />
      <path fill="#5eead4" d="M23.5 13.5C24.3 18.2 25.1 19 29.8 19.8C25.1 20.6 24.3 21.4 23.5 26.1C22.7 21.4 21.9 20.6 17.2 19.8C21.9 19 22.7 18.2 23.5 13.5Z" />
    </svg>
  )
}

/** 页脚的通栏大字： 首屏同款点阵填充 */
export function FooterName({ className }: { className?: string }) {
  const id = useId().replace(/:/g, '')
  return (
    <svg viewBox="0 0 1000 206" aria-hidden="true" className={className} style={{ color: 'var(--fg-3)' }}>
      <defs>
        <pattern id={`d${id}`} width="5" height="5" patternUnits="userSpaceOnUse">
          <circle cx="2.5" cy="2.5" r="1.25" fill="currentColor" />
        </pattern>
        <linearGradient id={`g${id}`} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="currentColor" stopOpacity=".1" />
          <stop offset="100%" stopColor="currentColor" stopOpacity="0" />
        </linearGradient>
      </defs>
      {[`url(#g${id})`, `url(#d${id})`].map((fill) => (
        <text key={fill} x="0" y="150" textLength={1000} lengthAdjust="spacing" fill={fill} style={{ fontFamily: 'var(--font-sans)', fontSize: 188, fontWeight: 700, letterSpacing: '-0.04em' }}>
          Lark AI
        </text>
      ))}
    </svg>
  )
}
