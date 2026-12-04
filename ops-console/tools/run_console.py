"""Hidden-console entrypoint with bounded diagnostics, including import errors."""
import argparse
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import runpy
import sys
import traceback


class LogStream:
    encoding = 'utf-8'

    def __init__(self, logger):
        self.logger = logger

    def write(self, value):
        text = value.rstrip('\r\n')
        if text:
            self.logger.info(text)
        return len(value)

    def flush(self):
        for handler in self.logger.handlers:
            handler.flush()

    def isatty(self):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--startup-log', required=True, type=Path)
    parser.add_argument('server_args', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    args.startup_log.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger('ops-console-process')
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(args.startup_log, maxBytes=2 * 1024 * 1024,
                                  backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(message)s'))
    logger.addHandler(handler)
    original = sys.stdout, sys.stderr, sys.argv[:]
    stream = LogStream(logger)
    sys.stdout = sys.stderr = stream
    server = Path(__file__).resolve().parents[1] / 'server.py'
    sys.path.insert(0, str(server.parent))
    sys.argv = [str(server), *args.server_args]
    try:
        runpy.run_path(str(server), run_name='__main__')
        return 0
    except SystemExit as error:
        if error.code is not None and error.code != 0:
            logger.error('Ops Console exited: %s', error.code)
        return error.code if isinstance(error.code, int) else 0 if error.code is None else 1
    except BaseException:
        traceback.print_exc(file=stream)
        return 1
    finally:
        stream.flush()
        sys.stdout, sys.stderr, sys.argv = original
        logger.removeHandler(handler)
        handler.close()


if __name__ == '__main__':
    raise SystemExit(main())
