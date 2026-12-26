"""Validate protected settings without printing their values or writing credentials."""

import os
import re
from urllib.parse import urlsplit


def validate(env):
    origin = env.get('PRODUCTION_URL', '')
    try:
        url = urlsplit(origin)
        valid = (url.scheme == 'https' and url.hostname and url.username is None
                 and origin == f'https://{url.netloc}' and not re.search(r'[\s\\]', origin)
                 and url.port != 0)
    except ValueError:
        valid = False
    if not valid:
        raise SystemExit('PRODUCTION_URL must be an HTTPS origin without a trailing slash.')

    values = {}
    for line in env.get('MIGRATION_ENV_FILE', '').split('\n'):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        key, separator, value = line.rstrip('\r').partition('=')
        if not separator or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) or key in values:
            raise SystemExit('Migration secret must use unique KEY=value lines')
        values[key] = value
    required = ['DJANGO_SECRET_KEY', 'DB_HOST', 'DB_NAME', 'DB_USER', 'DB_PASSWORD', 'DB_PORT']
    missing = [key for key in required if not values.get(key, '').strip()]
    if missing:
        raise SystemExit('Missing migration settings: ' + ', '.join(missing))
    if values.get('DJANGO_DEBUG', '').lower() != 'false':
        raise SystemExit('Migration settings require DJANGO_DEBUG=False')
    if values.get('DB_SSLMODE') not in ('require', 'verify-ca', 'verify-full'):
        raise SystemExit('Migration settings must require database TLS')
    if values.get('DB_SSLROOTCERT'):
        raise SystemExit('Certificate mounts are not configured; do not use container-inaccessible paths')
    if values.get('DJANGO_DEFAULT_USER_PASSWORD'):
        raise SystemExit('Removed default-password setting is not permitted')


if __name__ == '__main__':
    validate(os.environ)
