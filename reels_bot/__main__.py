"""Start the bot with python -m reels_bot."""
import logging
import os

from .bot import LOG, main


if __name__ == '__main__':
    if os.getenv('VIDIK_ENABLED') == 'true':
        os.umask(0o007)  # SQLite WAL may be reopened by the Web group.
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    LOG.setLevel(logging.INFO)
    main()
