import React from 'react'

// Embedded icons also work in WebViews without a color emoji font.
const shapes = [
  <g>
    <path fill="#ff622e" d="M13 1C16 9 5 10 6 18Q3 16 4 12C-5 36 34 36 24 10Q24 15 21 15Q22 6 13 1Z"/>
    <path fill="#ffde52" d="M14 12C17 17 10 17 11 22Q9 21 9 19C4 31 27 30 18 17Q18 20 17 20Q18 16 14 12Z"/>
  </g>,
  <g>
    <circle cx="14" cy="14" r="12" fill="#ffce39"/>
    <path d="M6 11Q9 7 12 11M16 11Q19 7 22 11" fill="none" stroke="#542b16" strokeWidth="2" strokeLinecap="round"/>
    <path fill="#622520" d="M6 14H22C20 27 8 27 6 14Z"/>
    <path fill="white" d="M6 14H22L20 17H8Z"/>
    <path fill="#65c5ff" d="M6 12C-6 15 5 26 6 12M22 12C34 15 23 26 22 12"/>
  </g>,
  <path fill="#ff475d" d="M14 25C10 22 1 16 1 10C1 2 11 1 14 7C17 1 27 2 27 10C27 16 18 22 14 25Z"/>,
  <g>
    <path fill="#bc774d" d="M6 25C0 25 0 18 5 17Q2 12 9 11Q6 8 12 6Q15 5 12 2Q21 3 19 10Q26 10 23 17C28 18 28 25 22 25Z"/>
    {[10,18].map(x=><g key={x}><circle cx={x} cy="15" r="3" fill="white"/><circle cx={x} cy="15" r="1.5" fill="#34201b"/></g>)}
    <path fill="white" d="M9 20H19Q14 26 9 20Z"/>
  </g>,
]

export function Reaction({index}: {index: number}) {
  return <svg viewBox="0 0 28 28" width="26" height="26" aria-hidden>{shapes[index]}</svg>
}
