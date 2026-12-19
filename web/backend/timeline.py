"""Queries take only groups already verified for this request."""
import time


def voters(db, post, uid):
    rows = db.execute('''SELECT v.user id, coalesce(p.name,'Участник') name, p.username, v.reaction
        FROM votes v LEFT JOIN participants p USING(chat,user)
        WHERE v.chat=? AND v.message=? ORDER BY v.user=? DESC, v.user''',
        (post['chat'], post['message'], uid))
    return [dict(row) for row in rows]


def bounds(chats, days):
    where = f"p.chat IN ({','.join('?' for _ in chats)}) AND p.published>=?"
    return where, (*chats, int(time.time()) - days * 86400 if days else 0)


def page(db, chats, uid, sort, offset, days):
    where, args = bounds(chats, days)
    if sort == 'saved':
        where += ' AND b.user IS NOT NULL'
    order = {'best': 'score DESC,p.id DESC', 'random': 'random()'}.get(sort, 'p.id DESC')
    limit = 1 if sort == 'random' else 20
    rows = db.execute(f'''SELECT p.*, b.user IS NOT NULL saved, count(v.user) score,
        max(CASE WHEN v.user=? THEN v.reaction ELSE -1 END) vote,
        count(CASE WHEN v.reaction=0 THEN 1 END) r0, count(CASE WHEN v.reaction=1 THEN 1 END) r1,
        count(CASE WHEN v.reaction=2 THEN 1 END) r2, count(CASE WHEN v.reaction=3 THEN 1 END) r3
        FROM publications p LEFT JOIN votes v USING(chat,message)
        LEFT JOIN bookmarks b ON b.publication=p.id AND b.user=?
        WHERE {where} GROUP BY p.id ORDER BY {order} LIMIT ? OFFSET ?''',
        (uid, uid, *args, limit + 1, offset)).fetchall()
    posts = []
    for row in rows[:limit]:
        pid = row['id']
        media = db.execute('SELECT position,kind,file_size FROM attachments WHERE publication=? ORDER BY position',
                           (pid,))
        files = [{'kind': m['kind'], 'src': f"/api/posts/{pid}/media/{m['position']}",
                  'large': (m['file_size'] or 0) > 20 * 1024**2} for m in media]
        chat = str(row['chat'])
        link = f"https://t.me/c/{chat[4:]}/{row['message']}" if chat.startswith('-100') else row['url']
        posts.append(dict(id=pid, author=row['author'], authorId=row['author_id'],
                          chat=dict(id=chat, name=row['chat_title'] or 'Группа'), title=row['platform'],
                          link=link, files=files, score=row['score'], saved=bool(row['saved']),
                          vote=row['vote'], votes=[row[f'r{i}'] for i in range(4)]))
    groups = []
    for chat in sorted(chats):
        title = db.execute('SELECT chat_title FROM publications WHERE chat=? ORDER BY id DESC LIMIT 1',
                           (chat,)).fetchone()
        if title:
            groups.append({'id': str(chat), 'name': title[0] or 'Группа'})
    return dict(posts=posts, chats=groups, more=sort != 'random' and len(rows) > limit)


def summary(db, chats, uid, days):
    where, args = bounds(chats, days)
    base = f'''FROM publications p LEFT JOIN votes v USING(chat,message)
               LEFT JOIN participants u ON u.chat=p.chat AND u.user=v.user WHERE {where}'''
    counts = db.execute(f'''SELECT count(CASE WHEN p.author_id=? THEN v.user END),
        count(CASE WHEN v.user=? THEN 1 END) {base}''', (uid, uid, *args)).fetchone()
    saved = db.execute(f'''SELECT count(*) FROM bookmarks b JOIN publications p ON p.id=b.publication
        WHERE b.user=? AND {where}''', (uid, *args)).fetchone()[0]

    def leaders(person, condition, *extra, limit=3):
        key, name = ('p.author_id', 'p.author') if person == 'author' else ('v.user', 'u.name')
        rows = db.execute(f'''SELECT coalesce(max({name}),'Участник') name,count(v.user) total
            {base} AND {condition} GROUP BY {key}
            ORDER BY total DESC, {key} LIMIT ?''', (*args, *extra, limit))
        return [list(row) for row in rows]

    return dict(metrics=[*counts, saved], authors=leaders('author', 'p.author_id IS NOT NULL', limit=50),
                fans=leaders('voter', 'p.author_id=? AND v.user<>?', uid, uid),
                recipients=leaders('author', 'v.user=? AND p.author_id<>?', uid, uid),
                poop=leaders('voter', 'p.author_id=? AND v.user<>? AND v.reaction=3', uid, uid))
