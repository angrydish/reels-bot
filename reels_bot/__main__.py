"""Start the bot with python -m reels_bot."""
import logging

from .bot import LOG, main


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    LOG.setLevel(logging.INFO)
    main()
