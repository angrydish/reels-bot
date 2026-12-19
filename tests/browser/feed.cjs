// Use the compiled Web image and original demo media. No Telegram credentials.
const {chromium} = require('playwright-core')
const assert = require('node:assert/strict')

async function check(browser) {
  const page = await browser.newPage({viewport:{width:375,height:812}, isMobile:true, hasTouch:true})
  const errors = [], writes = [], feeds = []
  page.on('pageerror', error => errors.push(error.message))
  page.setDefaultTimeout(15000)
  const chat = {id:'-101', name:'Друзья'}
  const posts = [1,-1,-2].map((id,i) => ({
    id, chat, author:'Саша', title:'instagram', link:'https://example.com',
    votes:[0,0,0,0], vote:-1, saved:false,
    files:[{src:`/ride.mp4?clip=${i}`, kind:'video'}],
  }))
  const origin = process.env.WEB_ORIGIN
  await page.route('**/*', route => {
    const url = new URL(route.request().url())
    if (url.origin !== origin) return route.abort()
    const reply = json => route.fulfill({json})
    switch (url.pathname) {
      case '/health': return reply({mode:'live'})
      case '/api/session': return reply({id:123,name:'Нина'})
      case '/api/feed':
        feeds.push(url.searchParams.get('sort'))
        return reply({posts,unseen:3,cursor:'',more:false,chats:[chat]})
      case '/api/stats':
        return reply({watched:1,metrics:[0,0,0],authors:[],fans:[],recipients:[],poop:[]})
      default:
        if (url.pathname.endsWith('/progress')) {
          writes.push(url)
          return reply({first:writes.length===1})
        }
        return route.continue()
    }
  })
  await page.goto(origin)
  await page.waitForFunction(()=>document.querySelectorAll('video')[1]?.buffered.length)
  assert.equal(feeds[0], 'personal')
  const [current, next] = await page.locator('video').elementHandles()
  assert(await current.evaluate(el=>!el.muted && !el.paused))
  assert(await next.evaluate(el=>el.paused && el.currentTime===0))
  await page.locator('sup:text-is("2")').waitFor()
  assert.equal(writes[0].searchParams.get('watched'),'true')
  assert(writes.every(url=>url.pathname==='/api/posts/1/progress'))
  await page.locator('.feed').evaluate(el=>el.scrollTop=el.clientHeight)
  await page.waitForFunction(el=>el.isConnected && el.currentTime>.2, next)
  await page.getByText('Профиль').tap()
  await page.getByText('История просмотров · 1').waitFor()
  assert.equal(feeds.at(-1),'history')
  assert.deepEqual(errors,[])
}

async function main() {
  const browser = await chromium.launch({
    executablePath:process.env.CHROME_BIN,
    args:['--autoplay-policy=no-user-gesture-required'],
  })
  try { await check(browser) } finally { await browser.close() }
  console.log('Mobile feed, sound, next video buffer, progress and history: OK')
}
main().catch(error=>{console.error(error); process.exitCode=1})
