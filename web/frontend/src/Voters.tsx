import React, { useEffect, useRef, useState } from 'react'
import { ArrowLeft, X } from 'lucide-react'
import { Reaction } from './Reaction'
import type { Stats, User, Voter } from './live'

export const reactions = ['🔥', '😂', '❤️', '💩']
const me = 'Саша'
const names = ('Лера Даня Настя Артём Маша Рома Полина Марк Стас Вика Артёмий Алёна Матвей Оля ' +
  'Тимур Жанна Антон Женя Кристина Егор Света Лёша Катя Кирилл Таня Вова Аня Макс Вера Дима ' +
  'Соня Лев Юля Денис Нина Петя Ира Руслан Лиза Андрей Ксюша Ваня Глеб Яна Костя Миша Зоя Илья Рита').split(' ')

type Vote = {name: string, reaction: number, id?: number, username?: string}
type DemoPost = {id: number, author: string, voters: Vote[]}
export function demoVoters(counts: number[], vote: number, postId: number) {
  const rows: Vote[] = []
  for (const [reaction, count] of counts.entries()) {
    for (let i=0; i<count; i++) {
      // Only demo names; skip the author of the second post.
      rows.push({name: names[rows.length + postId], reaction})
    }
  }
  if (vote >= 0) rows.unshift({name: me, reaction: vote})
  return rows
}

export function VoteButton({index, count, selected, onVote, onInspect}: {
  index: number, count: number, selected: boolean, onVote(): void, onInspect(): void
}) {
  const timer = useRef<number | undefined>(undefined)
  const start = useRef([0, 0])
  const suppress = useRef(false)
  function cancel() {
    window.clearTimeout(timer.current)
    timer.current = undefined
  }
  useEffect(() => cancel, [])
  function inspect() {
    cancel()
    suppress.current = true
    onInspect()
  }
  return <button aria-pressed={selected} aria-label={`${reactions[index]} ${count}`}
    title="Удерживай, чтобы увидеть участников"
    onPointerDown={e => {
      if (!e.isPrimary || e.button !== 0) return
      cancel()
      suppress.current = false
      start.current = [e.clientX, e.clientY]
      timer.current = window.setTimeout(inspect, 480)
    }}
    onPointerMove={e => {
      if (timer.current !== undefined && Math.hypot(e.clientX-start.current[0], e.clientY-start.current[1]) > 10) {
        suppress.current = true
        cancel()
      }
    }}
    onPointerLeave={cancel} onPointerCancel={cancel} onPointerUp={cancel}
    onContextMenu={e => { e.preventDefault(); if (!suppress.current || e.button === 2) inspect() }}
    onClick={e => { if (!suppress.current || e.detail === 0) onVote() }}>
    <span><Reaction index={index}/></span>{count}
  </button>
}

export function Voters({posts, id, initial, close,user,liveRows}: {
  posts: DemoPost[], id:number, initial: number, close(): void, user: User|null,liveRows:Voter[]
}) {
  const sheet = useRef<HTMLDialogElement>(null)
  const [filter, setFilter] = useState(initial)
  const [person, setPerson] = useState('')
  const [profile,setProfile] = useState<Vote>()
  const rows: Vote[] = user ? liveRows : posts.find(post => post.id === id)?.voters ?? []
  useEffect(() => {
    const el = sheet.current!
    el.showModal()
    return () => el.close()
  }, [])
  const visible = rows.filter(v => filter === -1 || v.reaction === filter)
  return <dialog ref={sheet} className="voters" aria-label={person || 'Реакции'}
    onCancel={e => { if (person) { e.preventDefault(); setPerson('') } else close() }}
    onClick={e => { if (e.target === e.currentTarget) close() }}>
    <div>
      <div className="sheetTitle">
        {person && <button aria-label="Назад" onClick={() => setPerson('')}><ArrowLeft/></button>}
        <h2>{person || 'Реакции'}</h2><button aria-label="Закрыть" onClick={close}><X/></button>
      </div>
      {person && user && profile && <div className="person">
        <img width="80" height="80" src={`/api/posts/${id}/avatar/${profile.id}`} alt=""
          onError={e=>e.currentTarget.hidden=true}/>
        <p><Reaction index={profile.reaction}/> Реакция на публикацию</p>
        {profile.username && <a href={`https://t.me/${encodeURIComponent(profile.username)}`}>@{profile.username} ↗</a>}
      </div>}
      {person && !user && <div className="person">
        <em>Демо</em>
        <p>Публикаций: {posts.filter(p=>p.author===person).length}</p>
        <strong>Реакции в ленте</strong>
        {posts.map((post,i) => {
          const vote = post.voters.find(v=>v.name===person)
          return vote && <p key={i}><Reaction index={vote.reaction}/> На пост автора {post.author}</p>
        })}
      </div>}
      <div hidden={!!person}>
      <div className="filters">
        {[-1,0,1,2,3].map(i => <button key={i} aria-pressed={filter === i}
          aria-label={i < 0 ? 'Все' : reactions[i]} onClick={() => setFilter(i)}>
          {i < 0 ? <span>Все</span> : <Reaction index={i}/>}
          {i < 0 ? rows.length : rows.filter(v => v.reaction === i).length}
        </button>)}
      </div>
      <ul key={filter}>
        {visible.map(v => <li key={v.id ?? v.name}><button onClick={() => {setPerson(v.name);setProfile(v)}}>
          <b style={{background:`hsl(${v.name.charCodeAt(0)*23%360} 70% 76%)`}}>{v.name[0]}</b>
          {v.name}{(user ? v.id===user.id : v.name===me) && <small>Это ты</small>}<Reaction index={v.reaction}/>
        </button></li>)}
      </ul>
      {!visible.length && <p>Пока никто не поставил эту реакцию</p>}
      </div>
    </div>
  </dialog>
}

export function Profile({posts, saved, user, stats}: {posts: DemoPost[], saved:number,user:User|null,stats?:Stats}) {
  const received = posts.filter(p => p.author === me).flatMap(p => p.voters)
  const sent = posts.filter(p => p.voters.some(v => v.name === me))
  const others = received.filter(v => v.name !== me)
  function leaders(title: string, people: string[], live?:[string,number][]) {
    const totals = new Map<string,number>()
    for (const name of people) totals.set(name, (totals.get(name) ?? 0)+1)
    const top = live ?? [...totals].sort((a,b) => b[1]-a[1]).slice(0,3)
    return <div className="leaders"><strong>{title}</strong>
      {top.length ? top.map(([name,count],i) => <p key={i}>{name}<span>{count}</span></p>) : <p>Пока нет голосов</p>}
    </div>
  }
  return <>
    <strong><b>{(user?.name ?? me)[0]}</b>{user?.name ?? me} · это ты</strong>
    <div className="metrics">{['Получено','Поставлено','Сохранено'].map((label,i) =>
      <div key={label}><strong>{(stats?.metrics ?? [received.length,sent.length,saved])[i]}</strong>{label}</div>)}</div>
    {leaders('Мои главные фанаты',others.map(v=>v.name),stats?.fans)}
    {leaders('Кому я ставлю реакции',sent.map(p=>p.author).filter(name=>name!==me),stats?.recipients)}
    {leaders('Кто чаще ставит мне 💩',others.filter(v=>v.reaction===3).map(v=>v.name),stats?.poop)}
    {!user && <p>Демо. Голоса и закладки действуют до перезагрузки страницы.</p>}
  </>
}
