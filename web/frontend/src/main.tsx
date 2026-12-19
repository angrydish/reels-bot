import React, { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Bookmark, ChevronDown, Clapperboard, CircleUserRound, Dices, Maximize, MessagesSquare, Minimize, Music2, Play, Trophy, Volume2, VolumeX } from 'lucide-react'
import './style.css'
import { demoVoters, Profile, reactions, VoteButton, Voters } from './Voters'
import { api, Post, User, useTimeline, Voter } from './live'

type MiniApp = {
  initData: string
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

const demoChats = [
  {id: 'work', name: 'После работы'},
  {id: 'friends', name: 'Свои люди'},
]
const demoPosts = [
  {id: 0, chat: demoChats[0], author: 'Саша', title: 'Когда в пятницу закрыл последний таск', src: '/ride.mp4',
    poster: '/ride.jpg', slides: [] as string[], votes: [18, 5, 6, 1]},
  {id: 1, chat: demoChats[1], author: 'Лера', title: 'Режим «Не беспокоить»', src: '/night.m4a',
    poster: '/cat0.jpg', slides: ['/cat0.jpg', '/cat1.jpg'], votes: [9, 32, 7, 0]},
  {id: 2, chat: demoChats[0], author: 'Даня', title: 'Кто перемотал субботу?', src: '/night.m4a',
    poster: '/weekend0.jpg', slides: ['/weekend0.jpg', '/weekend1.jpg'], votes: [5, 11, 2, 1]},
  {id: 3, chat: demoChats[1], author: 'Саша', title: 'Быстрая зарядка', src: '/night.m4a',
    poster: '/energy0.jpg', slides: ['/energy0.jpg', '/energy1.jpg'], votes: [7, 8, 6, 2]},
]
const tabs = ['Лента', 'Рейтинг', 'Избранное', 'Профиль']
const icons = [Clapperboard, Trophy, Bookmark, CircleUserRound]
type Actions = {saved: boolean, vote: number, save(): void, react(i: number): void, inspect(i: number): void}
const time = (t: number) => `${Math.floor(t/60)}:${String(Math.floor(t%60)).padStart(2, '0')}`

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
  const file = post.files?.[slide]
  const videoSlide = album && file?.kind === 'video'
  const src = videoSlide ? file.src : post.src
  const poster = videoSlide ? '' : post.slides[slide] ?? post.poster
  function play() {
    void media.current?.play().catch(() => setPlaying(false))
  }
  useEffect(() => {
    const el = media.current!
    function sync() {
      if (active && src && !file?.large && !document.hidden) play()
      else el.pause()
    }
    sync()
    document.addEventListener('visibilitychange', sync)
    return () => { document.removeEventListener('visibilitychange', sync); el.pause() }
  }, [active,src,file?.large])
  useEffect(()=>{setElapsed(0);setDuration(0);setFailed(false)},[src,active])
  function toggle() {
    if (failed) { setFailed(false); media.current?.load() }
    if (media.current?.paused) play()
    else media.current?.pause()
  }
  return <article aria-label={post.title} style={{'--poster': poster && active ? `url("${poster}")` : 'none'} as React.CSSProperties}>
    <video ref={media} muted={muted} loop playsInline preload="none" src={active && !file?.large && src || undefined}
      poster={!album && post.poster || undefined} className={album && !videoSlide ? 'soundtrack' : ''}
      onTimeUpdate={e => setElapsed(e.currentTarget.currentTime)}
      onLoadedMetadata={e => setDuration(e.currentTarget.duration)}
      onPlaying={() => setPlaying(true)} onPause={() => setPlaying(false)}
      onError={() => setFailed(true)} />
    {album && <div className="slides" style={{position:'absolute',inset:0}} onScroll={e => {
      const el = e.currentTarget
      setSlide(Math.round(el.scrollLeft / el.clientWidth))
    }}>
      {post.slides.map((src,i) => <button key={src} onClick={toggle} aria-label={`Слайд ${i+1}, воспроизведение`}>
        {post.files?.[i].kind !== 'video' && (!post.files || active && Math.abs(i-slide)<=1) &&
          <img src={src} alt={`Слайд ${i+1}`} onError={()=>setFailed(true)}/>}
      </button>)}
    </div>}
    {!album && <button className="surface" onClick={toggle} aria-label={playing ? 'Пауза' : 'Смотреть'} />}
    {post.link && (failed || file?.large) ? <a className="play" href={post.link}>Открыть оригинал</a> :
    src && (!playing || failed) && <button className="play" onClick={toggle} aria-label="Воспроизвести">
      {failed ? 'Повторить' : <Play fill="white" size={32}/>}
    </button>}
    {album && <div className="dots">{post.slides.map((s,i) =>
      <i key={s} className={slide === i ? 'current' : ''}/>)}</div>}
    <aside>
      {reactions.map((emoji,i) => {
        const count = post.votes[i]+Number(!post.files && actions.vote === i)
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
      {post.link ? <a href={post.link}>К публикации ↗</a> : <small><Music2 size={14}/> Ночной маршрут · Видик</small>}
    </section>
    {src && !file?.large && <footer>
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
    </footer>}
  </article>
}

function App({user}: {user: User|null}) {
  const [tab, setTab] = useState(0)
  const [chat, setChat] = useState('')
  const [best, setBest] = useState(false)
  const [index, setIndex] = useState(0)
  const [muted, setMuted] = useState(true)
  const [clean, setClean] = useState(false)
  const [days,setDays] = useState(0)
  const live = useTimeline(user, chat, tab, best, days)
  const {selected,setSelected} = live
  const chats = user ? live.chats : demoChats
  const posts: Post[] = user ? live.posts : demoPosts
  const [votes, setVotes] = useState(demoPosts.map(() => -1))
  const [saved, setSaved] = useState(demoPosts.map(() => false))
  const [rows,setRows] = useState<Voter[]>([])
  const [sheet, setSheet] = useState<{id:number, filter:number} | null>(null)
  const visible = posts.filter(p => !chat || p.chat.id === chat)
  const people = user ? [] : visible.map(p => ({id: p.id, author: p.author, voters: demoVoters(p.votes, votes[p.id], p.id)}))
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
  const score = (p: Post) => p.votes.reduce((a,b) => a+b) + Number(!user && votes[p.id] !== -1)
  const ranked = user ? visible : [...visible].sort((a,b) => score(b)-score(a))
  const authors = new Map<string, number>()
  for (const post of visible) authors.set(post.author, (authors.get(post.author) ?? 0) + score(post))
  const order = selected && user && !live.error ? [visible.find(p=>p.id===selected.id) ?? selected,
    ...visible.filter(p=>p.id!==selected.id)] : best ? ranked : visible
  const current = order[index]?.id
  useEffect(()=>{
    if (!user || tab!==0 || !current) return
    const refresh = ()=>{ if (!document.hidden) void live.votes(current) }
    const timer = window.setInterval(refresh,20000)
    document.addEventListener('visibilitychange',refresh)
    return ()=>{clearInterval(timer);document.removeEventListener('visibilitychange',refresh)}
  },[user,tab,current])
  useEffect(()=>{
    if (user && tab===0 && live.more && index>=order.length-3) void live.load()
  },[user,tab,index,order.length,live.more])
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
          setSelected(null)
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
          {!order.length && <div className="empty">{live.error || 'Пока нет публикаций'}</div>}
          {order.map((post,i) => user && Math.abs(i-index)>1 ? <article key={post.id}/> :
            <Card key={post.id} post={post} active={order[index] === post}
            muted={muted} toggleSound={() => setMuted(!muted)} actions={{
              saved: post.saved ?? saved[post.id], vote: post.vote ?? votes[post.id],
              inspect: async filter => {
                if (user) {
                  const result = await live.votes(post.id)
                  if (!result) return
                  setRows(result)
                }
                setSheet({id:post.id, filter})
              },
              save: () => user ? live.save(post) : setSaved(saved.map((v,i) => i === post.id ? !v : v)),
              react: n => user ? live.votes(post.id, post.vote===n ? -1 : n) :
                setVotes(votes.map((v,i) => i === post.id ? (v === n ? -1 : n) : v)),
            }}/>)}
        </div>
        <header>
          {['Новые','Лучшие'].map((title,i) => <button key={title} aria-pressed={best === !!i}
            onClick={() => {setSelected(null);setBest(!!i); open(0);if(user && best===!!i) void live.load(true)}}>{title}</button>)}
          <button aria-label="Случайный пост" disabled={!user && order.length < 2}
            onClick={() => {
              if(user) {setSelected(null);void live.load(true,true);open(0)}
              else open((index+1+Math.floor(Math.random()*(order.length-1)))%order.length)
            }}><Dices/></button>
        </header>
        <button className="focusToggle" aria-label={clean ? 'Показать панели' : 'Скрыть панели'}
          onClick={() => setClean(!clean)}>{clean ? <Minimize size={19}/> : <Maximize size={19}/>}</button>
      </> : <div className="page" key={`${tab}-${chat}`}>
        {!user && <em>Демо</em>}<h1>{tabs[tab]}</h1>
        {live.error && <p>{live.error}</p>}
        {user && (tab===1 || tab===3) && <select aria-label="Период" value={days} onChange={e=>setDays(+e.target.value)}>
          <option value="0">За всё время</option><option value="7">За неделю</option><option value="30">За месяц</option>
        </select>}
        {tab === 1 && <>
          <div className="leaders"><strong>Авторы · получено реакций</strong>
            {(user ? live.stats?.authors ?? [] : [...authors].sort((a,b) => b[1]-a[1])).map(([name,total], i) =>
              <p key={i}>{i+1}. {name}<span>{total}</span></p>)}
          </div>
          <h2>Публикации</h2>
        </>}
        {tab === 3 && (!user || live.stats) && <Profile posts={people} saved={savedCount} user={user} stats={live.stats}/>}
        {tab === 2 && !live.error && (user ? !visible.length : savedCount === 0) && <p>{chat ? 'В этой беседе нет сохранённых публикаций. ' : ''}Нажми на закладку в ленте, чтобы добавить сюда первый мем.</p>}
        {tab !== 3 && ranked.filter(p => tab === 1 || p.saved || saved[p.id]).map((p,i) =>
          <button key={p.id} onClick={() => {if(user) setSelected(p);open(user ? 0 : order.indexOf(p))}}>
            {tab === 1 && <b>{i+1}</b>}{p.poster && <img loading="lazy" src={p.poster} alt=""/>}
            <div><strong>{p.author}</strong><p>{p.title}</p><small>{p.chat.name} · Реакции: {score(p)}</small></div>
          </button>)}
        {tab!==3 && live.more && <button onClick={()=>live.load()}>Показать ещё</button>}
      </div>}
    </div>
    <nav>{icons.map((Icon,i) => <button key={i} aria-pressed={tab===i}
      onClick={() => {setSelected(null);i === 0 ? open(0) : setTab(i)}}><Icon size={22}/>{tabs[i]}</button>)}</nav>
    {sheet && !live.error && <Voters posts={people} id={sheet.id} initial={sheet.filter} close={() => setSheet(null)}
      user={user} liveRows={rows}/>}
  </main>
}

const root = createRoot(document.getElementById('root')!)
async function start() {
  const {mode} = await api<{mode:string}>('/health')
  const user = mode==='demo' ? null : await api<User>('/api/session','POST',telegram?.initData)
  root.render(<App user={user}/>)
}
start().catch(e=>root.render(<main><div className="empty">{e.message}</div></main>))
