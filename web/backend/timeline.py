"""Queries take only groups already verified for this request."""
import time


def voters(db, post, uid):
    rows = db.execute('''SELECT v.user id, coalesce(p.name,'Участник') name, p.username, v.reaction
        FROM votes v LEFT JOIN participants p USING(chat,user)
        WHERE v.chat=? AND v.message=? ORDER BY v.user=? DESC, v.user''',
        (post['chat'], post['message'], uid))
    return [dict(row) for row in rows]


def bounds(chats, days, history=False):
    where = f"p.chat IN ({','.join('?' for _ in chats)})"
    cutoff = int(time.time()) - days * 86400 if days else 0
    if history:
        return where + ' AND h.watched>=?', (*chats, cutoff * 1000000)
    return where + ' AND p.published>=?', (*chats, cutoff)


def page(db, chats, uid, sort, offset, days, cursor='', mt=False, disk=None):
    where, args = bounds(chats, days)
    join = 'FROM cards p LEFT JOIN playback h ON h.publication=p.id AND h.user=?'
    unseen = db.execute(f'SELECT count(*) {join} WHERE {where} AND h.watched IS NULL',
                        (uid, *args)).fetchone()[0]
    if sort == 'saved':
        where += ' AND b.user IS NOT NULL'
    if sort == 'history':
        where, args = bounds(chats, days, history=True)
    order = {'best': 'score DESC,p.id DESC', 'random': 'random()',
             'history': 'p.watched DESC,p.id DESC'}.get(sort, 'p.id DESC')
    rank = ''
    after = ''
    if sort == 'personal':
        # A swipe changes rank. Seek past the last card, excluding activity
        # since the first page so viewed cards cannot reappear in this pass.
        start, bucket, key, last = (map(int, cursor.split(':')) if cursor else
                                    (time.time_ns() // 1000, -1, 0, 0))
        cutoff = start - 86400 * 1000000
        rank = f''', CASE WHEN h.touched IS NULL THEN 0 WHEN h.watched IS NULL THEN 1
                     WHEN h.touched < {cutoff} THEN 2 ELSE 3 END bucket,
                 CASE WHEN h.touched IS NULL THEN -p.id
                      WHEN h.watched IS NOT NULL AND h.touched < {cutoff}
                      THEN ((p.id * {start % 99991 + 100003}) % 2147483647 * 48271) % 2147483647
                      ELSE h.touched END ordering'''
        where += ' AND (h.touched IS NULL OR h.touched < ?)'
        after = 'WHERE (bucket,ordering,id) > (?,?,?)'
        args = (*args, start, bucket, key, last)
        order, offset = 'bucket,ordering,id', 0
    elif cursor:
        _, value, last = cursor.split(':')
        column = {'history':'watched', 'best':'score'}.get(sort)
        after = f'WHERE (p.{column},p.id) < (?,?)' if column else 'WHERE p.id < ?'
        args = (*args, int(value), int(last)) if column else (*args, int(last))
        offset = 0
    limit = 1 if sort == 'random' else 20
    rows = db.execute(f'''SELECT * FROM (SELECT p.*, h.watched, b.user IS NOT NULL saved, count(v.user) score,
        max(CASE WHEN v.user=? THEN v.reaction ELSE -1 END) vote,
        count(CASE WHEN v.reaction=0 THEN 1 END) r0, count(CASE WHEN v.reaction=1 THEN 1 END) r1,
        count(CASE WHEN v.reaction=2 THEN 1 END) r2, count(CASE WHEN v.reaction=3 THEN 1 END) r3
        {rank} {join} LEFT JOIN votes v USING(chat,message)
        LEFT JOIN bookmarks b ON b.publication=p.id AND b.user=?
        WHERE {where} GROUP BY p.id) p {after} ORDER BY {order} LIMIT ? OFFSET ?''',
        (uid, uid, uid, *args, limit + 1, offset)).fetchall()
    posts = []
    for row in rows[:limit]:
        pid = row['id']
        media = db.execute('SELECT position,kind,file_size,file_id FROM visible_files WHERE publication=? ORDER BY position',
                           (row['delivery'],))
        files = [{'kind': m['kind'], 'src': f"/api/posts/{pid}/media/{m['position']}",
                  'large': (m['file_size'] or 0) > 20 * 1024**2 and not mt and not (
                       disk and disk.contains(m['file_id'], m['file_size']))} for m in media]
        chat = str(row['chat'])
        link = f"https://t.me/c/{chat[4:]}/{row['live_message']}" if chat.startswith('-100') else row['url']
        shares = db.execute('''SELECT count(*) FROM deliveries
            WHERE card=? AND missing<2''', (pid,)).fetchone()[0]
        others = []
        if shares > 1:
            others = [name for name, in db.execute('''SELECT p.author FROM deliveries d
                JOIN publications p ON p.id=d.publication WHERE d.card=? AND d.missing<2
                AND NOT (p.author_id IS ? AND (p.author_id IS NOT NULL OR p.author=?))
                GROUP BY p.author_id,CASE WHEN p.author_id IS NULL THEN p.author END
                ORDER BY min(p.id) LIMIT 3''', (pid, row['author_id'], row['author']))]
        posts.append(dict(id=pid, author=row['author'], authorId=row['author_id'],
                          shares=shares, others=others,
                          watched=row['watched'] is not None,
                          chat=dict(id=chat, name=row['chat_title'] or 'Группа'), title=row['platform'],
                          link=link, files=files, score=row['score'], saved=bool(row['saved']),
                          vote=row['vote'], votes=[row[f'r{i}'] for i in range(4)]))
    groups = []
    for chat in sorted(chats):
        title = db.execute('SELECT chat_title FROM publications WHERE chat=? ORDER BY id DESC LIMIT 1',
                           (chat,)).fetchone()
        if title:
            groups.append({'id': str(chat), 'name': title[0] or 'Группа'})
    next_cursor = ''
    if sort == 'personal' and len(rows) > limit:
        tail = rows[limit-1]
        next_cursor = f"{start}:{tail['bucket']}:{tail['ordering']}:{tail['id']}"
    elif sort != 'random' and len(rows) > limit:
        tail = rows[limit-1]
        value = tail['watched'] if sort == 'history' else tail['score'] if sort == 'best' else 0
        next_cursor = f"{sort}:{value}:{tail['id']}"
    return dict(posts=posts, chats=groups, unseen=unseen, cursor=next_cursor,
                more=sort != 'random' and len(rows) > limit)


def summary(db, chats, uid, days):
    where, args = bounds(chats, days)
    base = f'''FROM cards p LEFT JOIN votes v USING(chat,message)
               LEFT JOIN participants u ON u.chat=p.chat AND u.user=v.user WHERE {where}'''
    counts = db.execute(f'''SELECT count(CASE WHEN p.author_id=? THEN v.user END),
        count(CASE WHEN v.user=? THEN 1 END) {base}''', (uid, uid, *args)).fetchone()
    saved = db.execute(f'''SELECT count(*) FROM bookmarks b JOIN cards p ON p.id=b.publication
        WHERE b.user=? AND {where}''', (uid, *args)).fetchone()[0]

    def leaders(person, condition, *extra, limit=3):
        key, name = ('p.author_id', 'p.author') if person == 'author' else ('v.user', 'u.name')
        rows = db.execute(f'''SELECT coalesce(max({name}),'Участник') name,count(v.user) total
            {base} AND {condition} GROUP BY {key}
            ORDER BY total DESC, {key} LIMIT ?''', (*args, *extra, limit))
        return [list(row) for row in rows]

    history, params = bounds(chats, days, history=True)
    watched = db.execute(f'''SELECT count(*) FROM playback h JOIN cards p ON p.id=h.publication
        WHERE h.user=? AND {history}''', (uid, *params)).fetchone()[0]
    return dict(watched=watched, metrics=[*counts, saved], authors=leaders('author', 'p.author_id IS NOT NULL', limit=50),
                fans=leaders('voter', 'p.author_id=? AND v.user<>?', uid, uid),
                recipients=leaders('author', 'v.user=? AND p.author_id<>?', uid, uid),
                poop=leaders('voter', 'p.author_id=? AND v.user<>? AND v.reaction=3', uid, uid))
