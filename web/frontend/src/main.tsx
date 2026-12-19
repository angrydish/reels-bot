import React, { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Bookmark, ChevronDown, Clapperboard, CircleUserRound, Dices, Maximize, MessagesSquare, Minimize, Music2, Play, Trophy, Volume2, VolumeX } from 'lucide-react'
import './style.css'
import { demoVoters, Profile, reactions, VoteButton, Voters } from './Voters'

type MiniApp = {
  ready(): void
  expand(): void
  isVersionAtLeast(version: string): boolean
  disableVerticalSwipes(): void
  platform: string
  isFullscreen?: boolean
  requestFullscreen?(): void
  setHeaderColor(color: string): void
}
const telegram = (window as Window & { Telegram?: {WebApp: MiniApp} }).Telegram?.WebApp
telegram?.ready()
telegram?.expand()
if (telegram?.isVersionAtLeast('7.7')) telegram.disableVerticalSwipes()
if (telegram?.isVersionAtLeast('8.0') && ['android', 'android_x', 'ios'].includes(telegram.platform)) {
  telegram.setHeaderColor('#101114')
  if (!telegram.isFullscreen) telegram.requestFullscreen?.()
}

const chats = [
  {id: 'work', name: 'После работы'},
  {id: 'friends', name: 'Свои люди'},
]
const posts = [
  {id: 0, chat: chats[0], author: 'Саша', title: 'Когда в пятницу закрыл последний таск', src: '/ride.mp4',
    poster: '/ride.jpg', slides: [] as string[], votes: [18, 5, 6, 1]},
  {id: 1, chat: chats[1], author: 'Лера', title: 'Режим «Не беспокоить»', src: '/night.m4a',
    poster: '/cat0.jpg', slides: ['/cat0.jpg', '/cat1.jpg'], votes: [9, 32, 7, 0]},
  {id: 2, chat: chats[0], author: 'Даня', title: 'Кто перемотал субботу?', src: '/night.m4a',
    poster: '/weekend0.jpg', slides: ['/weekend0.jpg', '/weekend1.jpg'], votes: [5, 11, 2, 1]},
  {id: 3, chat: chats[1], author: 'Саша', title: 'Быстрая зарядка', src: '/night.m4a',
    poster: '/energy0.jpg', slides: ['/energy0.jpg', '/energy1.jpg'], votes: [7, 8, 6, 2]},
]
const tabs = ['Лента', 'Рейтинг', 'Избранное', 'Профиль']
const icons = [Clapperboard, Trophy, Bookmark, CircleUserRound]
type Post = typeof posts[number]
type Actions = {saved: boolean, vote: number, save(): void, react(i: number): void, inspect(i: number): void}
const time = (t: number) => `0:${String(Math.floor(t)).padStart(2, '0')}`

function Card({post, active, muted, toggleSound, actions}: {
  post: Post, active: boolean, muted: boolean, toggleSound(): void, actions: Actions
}) {
  const media = useRef<HTMLVideoElement>(null)
  const [slide, setSlide] = useState(0)
  const [playing, setPlaying] = useState(false)
  const [elapsed, setElapsed] = useState(0)
  const [duration, setDuration] = useState(0)
  const [failed, setFailed] = useState(false)
  const album = post.slides.length > 0
  function play() {
    void media.current?.play().catch(() => setPlaying(false))
  }
  useEffect(() => {
    const el = media.current!
    function sync() {
      if (active && !document.hidden) play()
      else el.pause()
    }
    sync()
    document.addEventListener('visibilitychange', sync)
    return () => { document.removeEventListener('visibilitychange', sync); el.pause() }
  }, [active])
  function toggle() {
    if (failed) { setFailed(false); media.current?.load() }
    if (media.current?.paused) play()
    else media.current?.pause()
  }
  return <article aria-label={post.title} style={{'--poster': `url("${post.slides[slide] ?? post.poster}")`} as React.CSSProperties}>
    <video ref={media} muted={muted} loop playsInline preload="none" src={post.src}
      poster={post.poster} className={album ? 'soundtrack' : ''}
      onTimeUpdate={e => setElapsed(e.currentTarget.currentTime)}
      onLoadedMetadata={e => setDuration(e.currentTarget.duration)}
      onPlaying={() => setPlaying(true)} onPause={() => setPlaying(false)}
      onError={() => setFailed(true)} />
    {album && <div className="slides" onScroll={e => {
      const el = e.currentTarget
      setSlide(Math.round(el.scrollLeft / el.clientWidth))
    }}>
      {post.slides.map((src,i) => <button key={src} onClick={toggle} aria-label={`Слайд ${i+1}, воспроизведение`}>
        <img src={src} alt={i ? 'В чат скинули новый мем' : 'Уже засыпаю…'} />
      </button>)}
    </div>}
    {!album && <button className="surface" onClick={toggle} aria-label={playing ? 'Пауза' : 'Смотреть'} />}
    {(!playing || failed) && <button className="play" onClick={toggle} aria-label="Воспроизвести">
      {failed ? 'Повторить' : <Play fill="white" size={32}/>}
    </button>}
    {album && <div className="dots">{post.slides.map((s,i) =>
      <i key={s} className={slide === i ? 'current' : ''}/>)}</div>}
    <aside>
      {reactions.map((emoji,i) => {
        const count = post.votes[i]+Number(actions.vote === i)
        return <VoteButton key={emoji} index={i} count={count} selected={actions.vote === i}
          onVote={() => actions.react(i)} onInspect={() => actions.inspect(i)}/>
      })}
      <button onClick={actions.save} aria-pressed={actions.saved} aria-label="Сохранить">
        <Bookmark fill={actions.saved ? 'currentColor' : 'none'}/>
      </button>
    </aside>
    <section>
      <strong><b>{post.author[0]}</b>{post.author}<small>· {post.chat.name}</small></strong>
      <p>{post.title}</p>
      <small><Music2 size={14}/> Ночной маршрут · Видик</small>
    </section>
    <footer>
      <input type="range" min="0" max={duration || 1} step=".01" value={elapsed}
        style={{'--progress': `${duration ? elapsed/duration*100 : 0}%`} as React.CSSProperties}
        aria-label="Перемотка" onChange={e => { if (duration) media.current!.currentTime = Number(e.target.value) }}/>
      <small>{time(elapsed)}</small>
      <button aria-label="Звук" aria-pressed={!muted} onClick={() => {
        media.current!.muted = !muted
        toggleSound()
        if (!muted || playing) return
        play()
      }}>{muted ? <VolumeX/> : <Volume2/>}</button>
    </footer>
  </article>
}

function App() {
  const [tab, setTab] = useState(0)
  const [chat, setChat] = useState('')
  const [best, setBest] = useState(false)
  const [index, setIndex] = useState(0)
  const [muted, setMuted] = useState(true)
  const [clean, setClean] = useState(false)
  const [votes, setVotes] = useState(posts.map(() => -1))
  const [saved, setSaved] = useState(posts.map(() => false))
  const [sheet, setSheet] = useState<{id:number, filter:number} | null>(null)
  const visible = posts.filter(p => !chat || p.chat.id === chat)
  const people = visible.map(p => ({id: p.id, author: p.author, voters: demoVoters(p.votes, votes[p.id], p.id)}))
  const savedCount = visible.filter(p => saved[p.id]).length
  const feed = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const el = feed.current
    if (!el) return
    let height = el.clientHeight
    const resize = new ResizeObserver(() => {
      if (height === el.clientHeight) return
      const current = Math.round(el.scrollTop / height)
      height = el.clientHeight
      el.scrollTop = current * height
    })
    resize.observe(el)
    return () => resize.disconnect()
  }, [tab, chat])
  const score = (p: Post) => p.votes.reduce((a,b) => a+b) + Number(votes[p.id] !== -1)
  const ranked = [...visible].sort((a,b) => score(b)-score(a))
  const authors = new Map<string, number>()
  for (const post of visible) authors.set(post.author, (authors.get(post.author) ?? 0) + score(post))
  const order = best ? ranked : visible
  function open(i: number) {
    setTab(0)
    setIndex(i)
    requestAnimationFrame(() => {
      if (feed.current) feed.current.scrollTop = feed.current.clientHeight * i
    })
  }
  return <main className={clean ? 'clean' : ''}>
    <div className="viewport">
      <label className={`scope ${tab === 0 ? 'onFeed' : ''}`}>
        <MessagesSquare size={16}/>
        <span>{chats.find(c => c.id === chat)?.name ?? 'Все беседы'}</span>
        <ChevronDown size={16}/>
        <select aria-label="Беседа" value={chat} onChange={e => {
          setChat(e.target.value)
          setIndex(0)
          setSheet(null)
        }}>
          <option value="">Все беседы</option>
          {chats.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
        </select>
      </label>
      {tab === 0 ? <>
        <div className="feed" key={chat} ref={feed} onScroll={e => {
          const el = e.currentTarget
          setIndex(Math.round(el.scrollTop / el.clientHeight))
        }}>
          {order.map(post => <Card key={post.id} post={post} active={order[index] === post}
            muted={muted} toggleSound={() => setMuted(!muted)} actions={{
              saved: saved[post.id], vote: votes[post.id],
              inspect: filter => setSheet({id:post.id, filter}),
              save: () => setSaved(saved.map((v,i) => i === post.id ? !v : v)),
              react: n => setVotes(votes.map((v,i) => i === post.id ? (v === n ? -1 : n) : v)),
            }}/>)}
        </div>
        <header>
          {['Новые','Лучшие'].map((title,i) => <button key={title} aria-pressed={best === !!i}
            onClick={() => {setBest(!!i); open(0)}}>{title}</button>)}
          <button aria-label="Случайный пост" disabled={order.length < 2}
            onClick={() => open((index+1+Math.floor(Math.random()*(order.length-1)))%order.length)}><Dices/></button>
        </header>
        <button className="focusToggle" aria-label={clean ? 'Показать панели' : 'Скрыть панели'}
          onClick={() => setClean(!clean)}>{clean ? <Minimize size={19}/> : <Maximize size={19}/>}</button>
      </> : <div className="page" key={`${tab}-${chat}`}>
        <em>Демо</em><h1>{tabs[tab]}</h1>
        {tab === 1 && <>
          <div className="leaders"><strong>Авторы · получено реакций</strong>
            {[...authors].sort((a,b) => b[1]-a[1]).map(([name,total], i) =>
              <p key={name}>{i+1}. {name}<span>{total}</span></p>)}
          </div>
          <h2>Публикации</h2>
        </>}
        {tab === 3 && <Profile posts={people} saved={savedCount}/>}
        {tab === 2 && savedCount === 0 && <p>{chat ? 'В этой беседе нет сохранённых публикаций. ' : ''}Нажми на закладку в ленте, чтобы добавить сюда первый мем.</p>}
        {tab !== 3 && ranked.filter(p => tab === 1 || saved[p.id]).map((p,i) =>
          <button key={p.id} onClick={() => open(order.indexOf(p))}>
            {tab === 1 && <b>{i+1}</b>}<img src={p.poster} alt=""/>
            <div><strong>{p.author}</strong><p>{p.title}</p><small>{p.chat.name} · Реакции: {score(p)}</small></div>
          </button>)}
      </div>}
    </div>
    <nav>{icons.map((Icon,i) => <button key={i} aria-pressed={tab===i}
      onClick={() => i === 0 ? open(0) : setTab(i)}><Icon size={22}/>{tabs[i]}</button>)}</nav>
    {sheet && <Voters posts={people} id={sheet.id} initial={sheet.filter} close={() => setSheet(null)}/>}
  </main>
}

createRoot(document.getElementById('root')!).render(<App/>)
