"""Bounded Telegram journal. Keep normalized links, never raw updates or captions."""
import json
from dataclasses import dataclass
from types import SimpleNamespace

from reels_bot.core import normalize_url


def topic(message):
    return message.message_thread_id if getattr(message, 'is_topic_message', False) else None


def author_name(message):
    return (message.sender_chat.title if message.sender_chat else
            message.from_user.full_name if message.from_user else 'Участник')[:100]


def snapshot(message, author):
    user = None if getattr(message, 'sender_chat', None) else getattr(message, 'from_user', None)
    return dict(author=author, uid=getattr(user, 'id', None), username=getattr(user, 'username', None), topic=topic(message),
                title=getattr(getattr(message, 'chat', None), 'title', None))


def restore_message(chat, source, data):
    return SimpleNamespace(chat_id=chat, message_id=abs(source), sender_chat=None,
                           from_user=SimpleNamespace(id=data['uid'], full_name=data['author'], username=data.get('username')),
                           chat=SimpleNamespace(title=data['title']), message_thread_id=data['topic'],
                           is_topic_message=bool(data['topic']))


@dataclass
class Job:
    message: object
    urls: list[str]
    delete_original: bool

    @property
    def key(self):
        return self.message.chat_id, self.message.message_id


@dataclass
class MusicJob:
    message: object
    url: str
    author: str

    @property
    def key(self):
        return self.message.chat_id, -self.message.message_id


def enqueue(db, job):
    if isinstance(job, MusicJob):
        data = snapshot(job.message, job.author)
        data.update(uid=None, username=None, urls=[job.url])
    else:
        data = snapshot(job.message, author_name(job.message))
        data['urls'] = job.urls
    with db:
        return db.execute('''INSERT OR IGNORE INTO tg_jobs
            SELECT ?,?,? WHERE (SELECT count(*) FROM tg_jobs)<6''',
            (*job.key, json.dumps(data))).rowcount


def restore_job(chat, source, payload):
    data = json.loads(payload)
    urls = data['urls']
    if (not isinstance(urls, list) or not 1 <= len(urls) <= 3
            or not all(isinstance(url, str) and normalize_url(url) == url for url in urls)):
        raise ValueError('Invalid job')
    message = restore_message(chat, source, data)
    if source < 0:
        return MusicJob(message, urls[0], data['author'])
    # Telegram may have delivered an edit while we were offline.
    return Job(message, urls, False)
