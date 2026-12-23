# Created by Deltaion Lee (MCMi460) on Github

# gevent's WSGI server only interleaves requests when the standard library's
# blocking I/O is patched; without this every requests/DB call stalls the hub.
# The patch must run before flask, requests and sqlalchemy are imported.
from gevent import monkey

monkey.patch_all()

import datetime
import math
import os
import pickle
import re
import secrets
import sys
import threading
import time
from urllib.parse import quote, urlencode

import requests
import xmltodict
from flask import (
    Flask,
    abort,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import and_, delete, func, insert, inspect, select, update
from sqlalchemy.exc import IntegrityError
from werkzeug.middleware.proxy_fix import ProxyFix

from api.eta import format_next_due
from api.health import health_reason_label
from api.love import FriendCodeValidityError, friend_code_to_principal_id
from api.love2 import MiiData
from api.metrics import init_db
from api.networks import NetworkType, name_to_network_type
from api.private import CLIENT_ID, CLIENT_SECRET, DISCORD_SCOPE, HOST
from api.public import NINTENDO_BOT_FC, PRETENDO_BOT_FC
from api.scheduler import Config as SchedulerConfig
from api.scheduler import Entry as SchedulerEntry
from api.scheduler import forget_friend
from api.scheduler import tier as console_tier
from api.settings import (
    REFRESH_COOLDOWN_SECONDS,
    priority_check_available,
    priority_check_remaining,
    refresh_available,
    refresh_remaining,
)
from api.util import ProgressBar, build_title_indexes, getTitle
from database import (
    Base,
    Config,
    Discord,
    DiscordFriends,
    Friend,
    FriendSchedule,
    get_db_url,
)

try:
    from api.private import BOT_API_KEY
except ImportError:
    # Optional. private.py files created before BOT_API_KEY existed leave it
    # disabled; the template defines it for new setups.
    BOT_API_KEY = ''


class UserError(Exception):
    """An error whose message is safe to return to the caller.

    Anything that is not a UserError is logged (forwarded to Discord) and
    replaced with a generic message so internals never leak.
    """

    # Marker exception: intentionally does nothing here.


app = Flask(__name__)

# Trust the reverse proxy's forwarded headers so Flask sees the scheme the
# client actually used (https), not the backend's http. Without this, Flask
# generates http:// redirects that browsers block as mixed content.
app.wsgi_app = ProxyFix(
    app.wsgi_app,
    x_for=1,
    x_proto=1,
    x_host=1,
    x_port=1,
)

app.config["SQLALCHEMY_DATABASE_URI"] = get_db_url()

db = SQLAlchemy()
db.init_app(app)

init_db(db)

# We need to manually specify our base model's metadata after
# importing all other models using it as the declarative base.
# (See above with `from database import *`)
migrate = Migrate(app, db, target_metadata=Base.metadata)


def ensure_db_migrations():
    """Applies pending migrations, or creates a fresh schema at head."""
    from alembic.config import Config as AlembicConfig
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from flask_migrate import stamp, upgrade

    migrations_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'migrations')
    config = AlembicConfig(os.path.join(migrations_dir, 'alembic.ini'))
    config.set_main_option('script_location', migrations_dir)

    script = ScriptDirectory.from_config(config)
    head = script.get_current_head()

    with app.app_context():
        engine = db.engine
        existing_tables = set(inspect(engine).get_table_names())

        if 'friends' not in existing_tables:
            Base.metadata.create_all(engine)
            stamp(directory=migrations_dir, revision=head)
            print('[DB] Created initial schema at head.')
            return

        with engine.connect() as conn:
            current = MigrationContext.configure(conn).get_current_revision()

        if current == head:
            print('[DB] Migrations up to date.')
            return
        print(f'[DB] Detected pending migrations: {current} -> {head}. Applying...')
        upgrade(directory=migrations_dir, revision='head')
        print('[DB] Migrations applied.')


if os.environ.get('AUTO_MIGRATE', '1') != '0':
    ensure_db_migrations()
else:
    # Deployments that run `flask db upgrade` as a separate step can disable
    # the import-time migration to avoid racing multiple web workers.
    print('[DB] AUTO_MIGRATE=0; skipping automatic migrations.')


from api.metrics import metrics_bp

# Register metrics blueprint
app.register_blueprint(metrics_bp)

RATELIMIT_STORAGE_URI = os.environ.get('RATELIMIT_STORAGE_URI', 'memory://')
limiter = Limiter(
    get_remote_address,
    app=app,
    storage_uri=RATELIMIT_STORAGE_URI
)

API_ENDPOINT: str = 'https://discord.com/api/v10'

local = False
port = 2277
version = (0, 32)
agent = '3DS-RPC/'
SESSION_MAX_AGE = 30 * 24 * 60 * 60  # 30 days, matching the cookie lifetime
ACTIVE_USERS_LIMIT = 200  # cap /active so one busy network can't render the whole table

frontend_uptime = datetime.datetime.now(datetime.UTC)
# Deliberately do NOT reset Config.backend_uptime here: it is owned by the
# worker process. Restarting the web frontend must not report the backends as
# offline while they are still running.


@app.errorhandler(404)
def handler404(e):
    return render_template('dist/404.html'), 404


from api.webhook import setup_error_webhook

setup_error_webhook(app.logger)

if RATELIMIT_STORAGE_URI == 'memory://':
    app.logger.warning(
        'Rate limiting uses per-process memory storage; configure '
        'RATELIMIT_STORAGE_URI (e.g. redis://) when running multiple workers.'
    )


@app.errorhandler(500)
def handler500(e):
    app.logger.exception('Unhandled 500 error')
    status = getattr(e, 'code', 500) or 500
    try:
        data = sidenav()
        data['title'] = 'Something went wrong'
        data['message'] = 'An unexpected server error occurred. Please try again later.'
        return render_template('dist/error.html', data=data), status
    except Exception:
        return f'<h1>{status} Internal Server Error</h1><p>Something went wrong.</p>', status


@app.errorhandler(Exception)
def handler_error(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException) and e.code and 400 <= e.code < 500:
        return e.get_response()
    app.logger.exception('Unhandled exception', exc_info=e)
    return handler500(e)


@app.after_request
def no_store_identity_responses(response):
    """A cached /authorize redirect replays a single-use OAuth code, which breaks
    login for anyone who hit the endpoint while that redirect was still cached.
    """
    if request.endpoint not in ('static', 'cdn_image', 'local_image_cdn'):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
    return response


disable_backend_warnings = False
if len(sys.argv) > 1 and sys.argv[1] == 'ignoreBackend' and local:
    disable_backend_warnings = True

if local:
    HOST = 'http://localhost:2277'

# Limiter limits
user_presence_limit = '3/minute'
new_user_limit = '2/minute'
cdn_limit = '60/minute'
toggler_limit = '5/minute'
console_list_limit = '3/minute'

status_limit = '60/minute'
app.view_functions['metrics.api_status'] = limiter.limit(status_limit)(app.view_functions['metrics.api_status'])


def _status_refresh_loop(refresh_interval: float) -> None:
    """Keep the public status cache warm off the request path."""
    from api.metrics import refresh_status_cache
    while True:
        try:
            with app.app_context():
                refresh_status_cache()
        except Exception:
            app.logger.exception('Failed to refresh status cache')
        time.sleep(refresh_interval)


_status_refresher_started = False
_status_refresher_lock = threading.Lock()


def start_status_refresher() -> None:
    """Start the background status refresher once per process."""
    global _status_refresher_started
    if _status_refresher_started:
        return
    with _status_refresher_lock:
        if _status_refresher_started:
            return
        _status_refresher_started = True
    from api.metrics import PUBLIC_STATUS_REFRESH_INTERVAL
    thread = threading.Thread(
        target=_status_refresh_loop,
        args=(PUBLIC_STATUS_REFRESH_INTERVAL,),
        name='status-refresher',
        daemon=True,
    )
    thread.start()


@app.before_request
def _warm_status_cache():
    """Ensure the background status refresher is running in this process."""
    start_status_refresher()

# Database files
title_database = []
titles_to_uid = []
title_uid_index = {}
title_index = {}
_titles_lock = threading.Lock()

requests.packages.urllib3.disable_warnings(requests.packages.urllib3.exceptions.InsecureRequestWarning)


# Create title cache
def cache_titles(fetch: bool = True) -> bool:
    global title_database, titles_to_uid, title_uid_index, title_index

    # Pull databases. Resolve the cache relative to the app, not the cwd, so
    # WSGI servers started from another directory find the same files.
    database_path = os.path.join(app.root_path, 'cache')
    os.makedirs(database_path, exist_ok=True)
    database_path = os.path.join(database_path, 'databases.dat')
    if os.path.isfile(database_path):
        with open(database_path, 'rb') as file:
            t = pickle.loads(file.read())
            title_database = t[0]
            titles_to_uid = t[1]
            title_uid_index, title_index = build_title_indexes(titles_to_uid, title_database)
            return True

    if not fetch:
        return False

    title_database = []
    titles_to_uid = []

    # Create progress bar
    bar = ProgressBar()

    for region in ['US', 'JP', 'GB', 'KR', 'TW']:
        response = requests.get(
            f'https://samurai.ctr.shop.nintendo.net/samurai/ws/{region}/titles?shop_id=1&limit=5000&offset=0',
            verify = False,
            timeout = 30,
        )
        response.raise_for_status()
        title_database.append(xmltodict.parse(response.text))

        # Update progress bar as database requests complete
        bar.update(.5 / 5)
        response = requests.get(
            f'https://raw.githubusercontent.com/hax0kartik/3dsdb/master/jsons/list_{region}.json',
            timeout = 30,
        )
        response.raise_for_status()
        titles_to_uid += response.json()
        bar.update(.5 / 5)

    bar.end() # End the progress bar

    # We now have an array of dictionaries in the following structure:
    # {
    #   "eshop": {
    #     "contents": {
    #       "content": [ ... ],
    #     }
    #   }
    # }
    #
    # TODO(spotlightishere): Normalize this.
    for page_index, eshop_page in enumerate(title_database):
        all_page_titles = eshop_page["eshop"]["contents"]["content"]
        for title_index, title in enumerate(all_page_titles):
            shop_title = title["title"]
            title_name = shop_title["name"]

            if "<br>" not in title_name:
                continue

            # Occasionally, some titles will contain a newline
            # alongside the HTML element "<br>".
            #
            # First, remove our newline.
            fixed_title_name = title_name.replace("\n", "")
            # Replace a leading space, newline, and <br> with a single space.
            fixed_title_name = fixed_title_name.replace(" <br>", " ")
            # A <br> with a following newline must similarly be a space.
            fixed_title_name = fixed_title_name.replace("<br>", " ")
            # # If we now have double spaces, normalize this.
            fixed_title_name = fixed_title_name.replace("  ", " ")

            title_database[page_index]["eshop"]["contents"]["content"][title_index]["title"]["name"] = fixed_title_name

    # Next, we do the same for the reverse.
    for entry_index, title_entry in enumerate(titles_to_uid):
        title_name = title_entry["Name"]
        if "<br>" not in title_name:
            continue

        # Do the same as the above.
        fixed_title_name = title_name.replace("\n", "")
        fixed_title_name = fixed_title_name.replace(" <br>", " ")
        fixed_title_name = fixed_title_name.replace("<br>", " ")
        fixed_title_name = fixed_title_name.replace("  ", " ")
        titles_to_uid[entry_index]["Name"] = fixed_title_name

    # Save databases to file
    with open(database_path, 'wb') as file:
        file.write(pickle.dumps(
            (title_database,
             titles_to_uid)
        ))
    print('[Saved database to file]')

    title_uid_index, title_index = build_title_indexes(titles_to_uid, title_database)
    return True


def ensure_titles_loaded() -> None:
    """Fetches the title database on first use if no cached copy existed."""
    if title_uid_index:
        return
    with _titles_lock:
        if title_uid_index:
            return
        cache_titles(fetch=True)


@app.before_request
def _ensure_titles():
    ensure_titles_loaded()


def game_title(title_id):
    """Looks up game metadata using the indexes built by cache_titles()."""
    return getTitle(
        title_id,
        titles_to_uid,
        title_database,
        uid_index=title_uid_index,
        title_index=title_index,
    )


# Load a cached title database at import time; defer the (blocking) download to
# the first request so `flask db` commands still work on an offline host.
# Previously this only ran under `python server.py`, which left WSGI/flask
# deployments with an empty database and every game rendered as "Unknown 3DS App".
cache_titles(fetch=False)


# Validate a friend code and return it normalized to 12 digits.
def validate_friend_code(friend_code) -> str:
    # Users (and consoles) may hand us a code with the usual separators in it,
    # such as "0148-8844-3745" or "5385 5070 0976", so strip those first.
    digits = ''.join(filter(str.isdigit, str(friend_code)))
    if not digits or len(digits) > 12:
        raise FriendCodeValidityError('an invalid friend code was passed')
    fc = digits.zfill(12)
    friend_code_to_principal_id(fc)
    return fc


# Create entry in database with friendCode
def create_user(friend_code, network: NetworkType, add_new_instance: bool):
    # Normalize any separators away, and reject friend codes that fail the 3DS
    # checksum so bad rows never enter the DB.
    try:
        friend_code = validate_friend_code(friend_code)
    except FriendCodeValidityError:
        raise UserError(f'invalid FC: {friend_code}')

    # Make sure the user isn't trying to create any registered bot friend code.
    if friend_code in (PRETENDO_BOT_FC, NINTENDO_BOT_FC):
        raise UserError('invalid FC')

    # Polling/viewing an existing console never creates a row, and must not
    # touch last_accessed.
    if not add_new_instance:
        return

    already_exists = db.session.scalar(
        select(Friend)
        .where(Friend.friend_code == friend_code)
        .where(Friend.network == network)
    )
    if already_exists:
        return

    db.session.add(Friend(
        friend_code=friend_code,
        network=network,
        online=False,
        title_id='0',
        upd_id='0',
        last_accessed=time.time(),
        account_creation=time.time(),
        last_online=time.time(),
        favorite_game=0
    ))
    try:
        db.session.commit()
    except IntegrityError:
        # Another request inserted the same console between our check and insert.
        db.session.rollback()
    except Exception:
        # Surface unexpected failures to the Discord webhook instead of hiding them.
        app.logger.exception('create_user failed for %s on %s', friend_code, network.lower_name())
        db.session.rollback()
        raise


# Templates render this dict directly; an empty mii would otherwise crash the
# page (or request the document URL) instead of showing a blank avatar.
_PLACEHOLDER_MII = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'


def mii_images(mii):
    if not mii:
        return {
            'data': '',
            'face': _PLACEHOLDER_MII,
            'body': _PLACEHOLDER_MII,
            'face-16x': _PLACEHOLDER_MII,
            'body-16x': _PLACEHOLDER_MII,
        }
    return MiiData().mii_studio_url(mii)


def oauth_redirect_uri() -> str:
    base = (HOST or request.url_root).rstrip('/')
    if not base.startswith(('http://', 'https://')):
        base = 'https://' + base
    return base + '/authorize'


def fetch_bearer_token(code: str):
    data = {
        'client_id': f'{CLIENT_ID}',
        'client_secret': f'{CLIENT_SECRET}',
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': oauth_redirect_uri(),
    }
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
    }
    r = requests.post(f'{API_ENDPOINT}/oauth2/token', data=data, headers=headers, timeout=30)
    r.raise_for_status()
    return r.json()


def refresh_bearer(token: str):
    user = user_from_token(token)
    data = {
        'client_id': f'{CLIENT_ID}',
        'client_secret': f'{CLIENT_SECRET}',
        'grant_type': 'refresh_token',
        'refresh_token': user.refresh_token,
    }
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
    }
    r = requests.post(f'{API_ENDPOINT}/oauth2/token', data=data, headers=headers, timeout=30)
    r.raise_for_status()
    token, user, pfp = create_discord_user('', r.json())
    return token, user, pfp


def user_from_token(token: str) -> Discord:
    stmt = select(Discord).where(Discord.site_session_token == token)
    result = db.session.scalar(stmt)
    if not result:
        raise UserError('invalid token!')
    # Tokens are rotated on every login, but they also need a hard upper bound
    # so a leaked one cannot be replayed forever.
    if result.generation_date and time.time() - result.generation_date > SESSION_MAX_AGE:
        raise UserError('your session has expired!')
    return result


def session_user() -> Discord | None:
    """Return the logged-in account for this request, or None if there isn't one."""
    token = request.cookies.get('token')
    if not token:
        return None
    try:
        return user_from_token(token)
    except UserError:
        return None


def clear_session_cookies(response):
    response.set_cookie('token', '', expires=0, path='/')
    response.set_cookie('user', '', expires=0, path='/')
    response.set_cookie('pfp', '', expires=0, path='/')
    return response


def set_session_cookies(response, token: str, user: str, pfp: str):
    """Sets the browser session cookies with the flags each value needs."""
    expires = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=SESSION_MAX_AGE)
    for name, value, httponly in (('token', token, True), ('user', user, False), ('pfp', pfp, False)):
        response.set_cookie(
            name,
            value,
            max_age=SESSION_MAX_AGE,
            expires=expires,
            path='/',
            httponly=httponly,
            secure=request.is_secure,
            samesite='Lax',
        )
    return response


def invalid_session_response():
    """Returned by API endpoints when the caller's site session token no longer
    maps to an account. Clearing the stale cookies makes the UI reflect the
    logged-out state before the frontend redirects to /connect.
    """
    response = make_response('failure!\nyour session is invalid!')
    return clear_session_cookies(response)


def discord_reauth_redirect(reason: str):
    """Send the user to the error page with the Reconnect button enabled."""
    response = make_response(redirect('/error?reauth=1&reason=' + quote(reason)))
    return clear_session_cookies(response)


def fetch_discord_identity(access_token: str) -> dict:
    """Raises UserError('reauth') if Discord rejects the token, so the caller can
    send the user through a fresh authorization.
    """
    new = requests.get(f'{API_ENDPOINT}/users/@me', headers={
        'Authorization': f'Bearer {access_token}',
    }, timeout=30)
    if new.status_code in (400, 401):
        raise UserError('reauth')
    new.raise_for_status()
    return new.json()


def store_discord_user(user: dict, tokens: dict, token: str) -> None:
    def apply(discord_user: Discord) -> None:
        discord_user.refresh_token = tokens['refresh_token']
        discord_user.bearer_token = tokens['access_token']
        discord_user.generation_date = time.time()
        discord_user.site_session_token = token

    discord_user = db.session.scalar(
        select(Discord)
        .where(Discord.id == int(user['id']))
    )
    if discord_user:
        apply(discord_user)
    else:
        db.session.add(Discord(
            id=user['id'],
            refresh_token=tokens['refresh_token'],
            bearer_token=tokens['access_token'],
            rpc_session_token=None,
            site_session_token=token,
            last_accessed=0,
            generation_date=time.time(),
            api_key=secrets.token_hex(16)
        ))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        discord_user = db.session.scalar(
            select(Discord)
            .where(Discord.id == user['id'])
        )
        if not discord_user:
            raise
        apply(discord_user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


def create_discord_user(code: str, response: dict | None = None):
    if not response:
        try:
            response = fetch_bearer_token(code)
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code in (400, 401):
                # The authorization code was cancelled, expired, or already used
                # (e.g. a browser replaying a cached /authorize redirect).
                raise UserError('reauth')
            raise
    user = fetch_discord_identity(response['access_token'])
    token = secrets.token_hex(20)
    store_discord_user(user, response, token)

    if user['avatar']:
        if user['avatar'].startswith('a_'):
            avatar_extension = 'gif'
        else:
            avatar_extension = 'png'
        avatar_url = f'https://cdn.discordapp.com/avatars/{user["id"]}/{user["avatar"]}.{avatar_extension}'
    else:
        avatar_url = ''

    return token, user['username'], avatar_url


def get_connected_consoles(discord_id: int):
    stmt = select(DiscordFriends).where(DiscordFriends.id == discord_id)
    result = db.session.scalars(stmt).all()
    
    return [{
        'friend_code': row.friend_code,
        'active': row.active,
        'network': row.network,
        'health': row.health,
        'health_reason': row.health_reason,
        'health_updated': row.health_updated,
    } for row in result]


def format_relative_time(epoch: int) -> str:
    """Human-friendly 'how long ago a timestamp was' string."""
    if not epoch:
        return 'Never'
    elapsed = time.time() - epoch
    if elapsed < 10:
        return 'Just now'
    if elapsed < 600:
        return f'{int(elapsed)} seconds ago'
    if elapsed < 86400:
        s = str(datetime.timedelta(seconds=int(elapsed))).split(':')
        return f'{int(s[0])}h, {int(s[1])}m ago'
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.UTC).astimezone().strftime('%b %d, %Y')


def sidenav():
    from api.metrics import get_cached_network_metrics
    
    nintendo_metrics = get_cached_network_metrics(NetworkType.NINTENDO)
    pretendo_metrics = get_cached_network_metrics(NetworkType.PRETENDO)
    
    HEARTBEAT_THRESHOLD = 10 * 60  # 10 minutes
    
    def is_online(metrics: dict | None) -> bool:
        if not metrics:
            return False
        # The backend explicitly reports its network as down (e.g. the game
        # server is unreachable), regardless of heartbeat recency.
        if metrics.get('network_status') == 'down':
            return False
        last_seen = metrics.get('last_seen', 0)
        return time.time() - last_seen < HEARTBEAT_THRESHOLD
    
    nintendo_online = is_online(nintendo_metrics)
    pretendo_online = is_online(pretendo_metrics)
    
    status = 'Operational' if nintendo_online and pretendo_online else 'Semi-Operational' if nintendo_online or pretendo_online else 'Offline'
    
    def format_uptime(seconds: float) -> str:
        if seconds <= 0:
            return 'Offline'
        td = datetime.timedelta(seconds=int(seconds))
        days = td.days
        hours, remainder = divmod(td.seconds, 3600)
        minutes, secs = divmod(remainder, 60)
        parts = []
        if days > 0:
            parts.append(f'{days} {"Day" if days == 1 else "Days"}')
        if hours > 0:
            parts.append(f'{hours} {"Hour" if hours == 1 else "Hours"}')
        if minutes > 0:
            parts.append(f'{minutes} {"Minute" if minutes == 1 else "Minutes"}')
        if secs > 0 or len(parts) == 0:
            parts.append(f'{secs} {"Second" if secs == 1 else "Seconds"}')
        return ', '.join(parts)
    
    def format_uptime_or_offline(metrics: dict | None) -> str:
        if not metrics or not is_online(metrics):
            return 'Offline'
        return format_uptime(metrics['uptime_seconds'])
    
    frontend_uptime_seconds = (datetime.datetime.now(datetime.UTC) - frontend_uptime).total_seconds()
    logged_in = session_user() is not None
    data = {
        'uptime': format_uptime(frontend_uptime_seconds),
        'nintendo-uptime-backend': f'Nintendo Backend: {format_uptime_or_offline(nintendo_metrics)}',
        'pretendo-uptime-backend': f'Pretendo Backend: {format_uptime_or_offline(pretendo_metrics)}',
        'status': status,
        'loggedIn': logged_in,
        'username': request.cookies.get('user', '') if logged_in else '',
        'pfp': request.cookies.get('pfp', '') if logged_in else '',
    }
    return data


def user_agent_check():
    user_agent = request.headers.get('User-Agent', '')
    if not user_agent.startswith(agent):
        raise UserError('this client is invalid')
    try:
        client_version = tuple(int(x) for x in user_agent[len(agent):].split('.'))
    except ValueError:
        raise UserError('this client is invalid')
    # Pad so e.g. "0.32" compares correctly against a "0.32.0" requirement.
    length = max(len(client_version), len(version))
    padded = client_version + (0,) * (length - len(client_version))
    required = version + (0,) * (length - len(version))
    if padded < required:
        raise UserError(f'this client is outdated! please update to v{".".join(map(str, version))}')


def console_api_key() -> str:
    """Returns the console API key sent by the client.

    Only the X-API-KEY header is accepted: a key in the query string leaks
    into proxy/access logs, shell history and Referer headers.
    """
    return request.headers.get('X-API-KEY') or ''


def verify_console_key(
    friend_code: int,
    network: NetworkType,
    api_key: str,
    allow_bot_key: bool = False,
) -> bool:
    """True if the key's owner has this console (friend code/network) linked.

    Trusted read-only integrations (e.g. the Discord bot) may use the shared
    ``BOT_API_KEY`` to look up any friend code.
    """
    if not api_key:
        return False

    if allow_bot_key and BOT_API_KEY and api_key == BOT_API_KEY:
        return True

    discord_user = db.session.scalar(
        select(Discord).where(Discord.api_key == api_key)
    )
    if not discord_user:
        return False

    stmt = (
        select(DiscordFriends)
        .where(DiscordFriends.id == discord_user.id)
        .where(DiscordFriends.friend_code == str(friend_code).zfill(12))
        .where(DiscordFriends.network == network)
    )
    return db.session.scalar(stmt) is not None


def get_presence(friend_code: int, network: NetworkType, is_api: bool):
    try:
        if is_api:
            # First, run 3DS-RPC client checks.
            user_agent_check()

            # Require a valid console API key for API access. Read-only
            # lookups may also use the shared bot key.
            if not verify_console_key(
                friend_code,
                network,
                console_api_key(),
                allow_bot_key=True,
            ):
                raise UserError('invalid console API key')

        # Normalize and validate before touching the database.
        friend_code = validate_friend_code(friend_code)

        config = db.session.get(Config, network)
        network_start_time = config.backend_uptime if config is not None else None
        if is_api and network_start_time is None and not disable_backend_warnings:
            raise UserError('Backend currently offline. please try again later')

        principal_id = friend_code_to_principal_id(friend_code)
        stmt = (
            select(Friend)
            .where(Friend.friend_code == friend_code)
            .where(Friend.network == network)
        )
        result = db.session.scalar(stmt)

        if not result:
            raise UserError('Friend code not recognized!\nHint: You may not have added the bot as a friend')
        if result.online:
            presence = {
                'titleID': result.title_id,
                'updateID': result.upd_id,
                'joinable': result.joinable,
                'gameDescription': result.game_description,
                'game': game_title(result.title_id),
                'disclaimer': 'all information regarding the title (User/Presence/game) is downloaded from Nintendo APIs',
            }
        else:
            presence = {}
        mii = result.mii
        if mii:
            mii = MiiData().mii_studio_url(mii)
        return {
            'Exception': False,
            'User': {
                'principalId': principal_id,
                'friendCode': friend_code,
                'online': result.online,
                'Presence': presence,
                'username': result.username,
                'message': result.message,
                'mii': mii,
                'accountCreation': result.account_creation,
                'lastAccessed': result.last_accessed,
                'lastOnline': result.last_online,
                'favoriteGame': result.favorite_game,
            }
        }
    except (UserError, FriendCodeValidityError) as e:
        return {
            'Exception': {
                'Error': str(e),
            }
        }
    except Exception:
        app.logger.exception('get_presence failed for %s', friend_code)
        return {
            'Exception': {
                'Error': 'an unexpected error occurred',
            }
        }

##################
# NON-API ROUTES #
##################


# Index page
@app.route('/')
def index():
    num = db.session.scalar(
        select(func.count())
        .select_from(Friend)
        .where(Friend.online.is_(True))
        .where(Friend.username.is_not(None))
    ) or 0
    data = sidenav()

    stmt = (
        select(Friend)
        .where(Friend.online.is_(True))
        .where(Friend.username.is_not(None))
        .order_by(Friend.last_accessed.desc())
        .limit(2)
        )
    results = db.session.scalars(stmt).all()
    data['active'] = [({
        'mii': mii_images(user.mii),
        'username': user.username,
        'game': game_title(user.title_id),
        'friendCode': user.friend_code,
        'joinable': user.joinable,
        'network': user.network.lower_name(),
    }) for user in results if user.username]

    stmt = (
        select(Friend)
        .where(Friend.username.is_not(None))
        .order_by(Friend.account_creation.desc())
        .limit(2)
        )
    results = db.session.scalars(stmt).all()

    data['new'] = [({
        'mii': mii_images(user.mii),
        'username': user.username,
        'game': game_title(user.title_id) if user.online and user.title_id != '0' else '',
        'friendCode': user.friend_code,
        'joinable': user.joinable,
        'network': user.network.lower_name(),
    }) for user in results if user.username]

    data['num'] = num

    response = make_response(render_template('dist/index.html', data=data))
    return response


# Index page
@app.route('/index.html')
def index_html():
    return index()


# Favicon
@app.route('/favicon.ico')
def favicon():
    return send_file('static/assets/img/favicon.ico')


# Settings page
@app.route('/settings')
def settings():
    token = request.cookies.get('token')
    if not token:
        return redirect('/connect')
    data = sidenav()
    try:
        result = user_from_token(token)
    except UserError:
        # The stored token no longer maps to an account (it was rotated by a
        # newer login, expired, or the row was removed). Force a fresh Discord
        # login instead of erroring out on a phantom session.
        response = make_response(redirect('/connect'))
        return clear_session_cookies(response)

    data['profileButton'] = result.show_profile_button
    data['smallImage'] = result.show_small_image
    data['rpcEnabled'] = result.rpc_enabled
    data['apiKey'] = result.api_key

    response = make_response(render_template('dist/settings.html', data=data))
    return response


@app.route('/settings.html')
def settings_redirect():
    return redirect('/settings')


# Roster page
@app.route('/roster')
def roster():
    stmt = (
        select(Friend)
        .where(Friend.username.is_not(None))
        .order_by(Friend.account_creation.desc())
        .limit(8)
    )
    results = db.session.scalars(stmt).all()

    data = sidenav()

    data['title'] = 'New Users'
    data['users'] = [({
        'mii': mii_images(user.mii),
        'username': user.username,
        'game': game_title(user.title_id),
        'friendCode': user.friend_code,
        'joinable': user.joinable,
        'network': user.network.lower_name(),
    }) for user in results if user.username]

    response = make_response(render_template('dist/users.html', data=data))
    return response


# Active page
@app.route('/active')
def active():
    stmt = (
        select(Friend)
        .where(Friend.username.is_not(None))
        .where(Friend.online.is_(True))
        .order_by(Friend.account_creation.desc())
        .limit(ACTIVE_USERS_LIMIT)
    )
    results = db.session.scalars(stmt).all()

    data = sidenav()
    data['title'] = 'Active Users'

    data['users'] = [({
        'mii': mii_images(user.mii),
        'username': user.username,
        'game': game_title(user.title_id),
        'friendCode': user.friend_code,
        'joinable': user.joinable,
        'network': user.network.lower_name(),
    }) for user in results if user.username]

    response = make_response(render_template('dist/users.html', data=data))
    return response


# Register page
@app.route('/register.html')
def register():
    network = request.args.get('network')
    if network is None:
        return make_response(render_template('dist/registerselectnetwork.html'))

    try:
        network = NetworkType[network.upper()]
        response = make_response(render_template('dist/register.html', data = {
            'botFC': '-'.join(network.friend_code()[i:i+4] for i in range(0, len(network.friend_code()), 4)),
            'network': network
        }))
        return response
    except KeyError:
        return make_response(render_template('dist/registerselectnetwork.html'))


# Register page redirect
@app.route('/register')
def register_page():
    return register()


# Connection page
@app.route('/connect')
def connect():
    data = {
        'local': local,
        'authorize_url': 'https://discord.com/oauth2/authorize?' + urlencode({
            'client_id': CLIENT_ID,
            'response_type': 'code',
            'redirect_uri': oauth_redirect_uri(),
            'scope': DISCORD_SCOPE,
        }, quote_via=quote),
    }
    return render_template('dist/connect.html', data=data)


@app.route('/discord')
def discord_connect():
    return redirect('/connect')


@app.route('/logout', methods=['POST'])
def logout():
    token = request.cookies.get('token')
    if token:
        try:
            db.session.execute(
                update(Discord)
                .where(Discord.site_session_token == token)
                .values(site_session_token=None)
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('failed to clear site session token on logout')
    response = make_response(redirect('/'))
    return clear_session_cookies(response)


# Error page
@app.route('/error')
def error_page():
    data = sidenav()
    data['title'] = request.args.get('title') or 'Something went wrong'
    data['message'] = request.args.get('reason') or 'An unexpected error occurred. Please try again.'
    data['reauth'] = request.args.get('reauth') == '1'
    return render_template('dist/error.html', data=data)


# Legacy failure page
@app.route('/failure.html')
def failure():
    return redirect('/error')


# Success page
@app.route('/success.html')
def success():
    data = {
        'url': 'user/' + request.args.get('fc'),
        'fc': request.args.get('fc'),
        'network': request.args.get('network'),
        'loggedIn': session_user() is not None,
    }
    return render_template('dist/success.html', data=data)


# Consoles page
@app.route('/consoles')
def consoles():
    if not request.cookies.get('token'):
        return redirect('/connect')
    data = {
        'consoles': [],
    }
    try:
        discord_id = user_from_token(request.cookies['token']).id
    except UserError:
        # Stale session cookie; clear it and force a fresh Discord login.
        response = make_response(redirect('/connect'))
        return clear_session_cookies(response)
    connections = get_connected_consoles(discord_id)

    # Fetch every tracked console and its schedule in one query per network
    # instead of one per console: the consoles page is the hottest authenticated
    # page. next_due_at is maintained by the worker; no scheduler replay needed.
    friends_by_console = {}
    for network_type in (NetworkType.NINTENDO, NetworkType.PRETENDO):
        codes = [c['friend_code'] for c in connections if c['network'] == network_type]
        if not codes:
            continue
        rows = db.session.execute(
            select(Friend, FriendSchedule)
            .outerjoin(
                FriendSchedule,
                and_(
                    FriendSchedule.network == Friend.network,
                    FriendSchedule.friend_code == Friend.friend_code,
                ),
            )
            .where(Friend.network == network_type)
            .where(Friend.friend_code.in_(codes))
        ).all()
        for friend, schedule in rows:
            friends_by_console[(network_type, friend.friend_code)] = (friend, schedule)

    scheduler_config = SchedulerConfig.from_env()
    for connection in connections:
        console = connection['friend_code']
        active = connection['active']
        network_type = connection['network']
        network = NetworkType(network_type)
        result, schedule = friends_by_console.get((network, console), (None, None))
        due_at = schedule.next_due_at if schedule else None
        now = time.time()
        refresh_pending = bool(result.refresh_requested) if result else False
        cooldown_remaining = refresh_remaining(result.last_refresh, now) if result else 0
        refresh_enabled = refresh_available(result.last_refresh, result.refresh_requested, now) if result else False
        priority_check_pending = bool(result.priority_check_requested) if result else False
        priority_check_cooldown_remaining = priority_check_remaining(result.last_priority_check, now) if result else 0
        tier = ''
        base_tier = ''
        priority_check_enabled = False
        if result:
            # Reuse the scheduler's own lane/dormant classification so the page
            # can never drift from what the worker will actually schedule.
            tier_entry = SchedulerEntry(
                friend_code=result.friend_code,
                pid=0,
                online=bool(result.online),
                last_online=int(result.last_online or 0),
                account_creation=int(result.account_creation or 0),
                refresh_requested=refresh_pending,
                last_accessed=int(result.last_accessed or 0),
                priority_check_requested=priority_check_pending,
            )
            tier = console_tier(tier_entry, int(now), scheduler_config)
            # Eligibility is checked without the temporary promotion: only
            # consoles that would otherwise be dormant can request a priority check.
            tier_entry.priority_check_requested = False
            base_tier = console_tier(tier_entry, int(now), scheduler_config)
            priority_check_enabled = (
                not priority_check_pending
                and base_tier == 'dormant'
                and priority_check_available(result.priority_check_requested, result.last_priority_check, now)
            )
        if not result:
            refresh_text = 'Request Mii Update'
            refresh_subtext = ''
        elif refresh_pending:
            refresh_text = 'Update Requested'
            # The 4-hour refresh cooldown begins when the worker performs the
            # update, so before completion show the fixed post-update cooldown
            # (or the active remaining time if one is already running).
            if cooldown_remaining > 0:
                if cooldown_remaining >= 3600:
                    refresh_subtext = f'Available in ~{max(1, math.ceil(cooldown_remaining / 3600))}h'
                else:
                    refresh_subtext = f'Available in ~{max(1, math.ceil(cooldown_remaining / 60))} min'
            else:
                refresh_subtext = f'Next update available ~{max(1, round(REFRESH_COOLDOWN_SECONDS / 3600, 1)):g}h after this one'
        elif cooldown_remaining > 0:
            if cooldown_remaining >= 3600:
                refresh_text = f'Available in ~{max(1, math.ceil(cooldown_remaining / 3600))}h'
            else:
                refresh_text = f'Available in ~{max(1, math.ceil(cooldown_remaining / 60))} min'
            refresh_subtext = ''
        else:
            refresh_text = 'Request Mii Update'
            refresh_subtext = ''
        priority_check_cooldown_text = ''
        if priority_check_cooldown_remaining > 0:
            if priority_check_cooldown_remaining >= 3600:
                priority_check_cooldown_text = f'Available in ~{max(1, math.ceil(priority_check_cooldown_remaining / 3600))}h'
            else:
                priority_check_cooldown_text = f'Available in ~{max(1, math.ceil(priority_check_cooldown_remaining / 60))} min'
        priority_check_subtext = ''
        if not result:
            priority_check_text = 'Request Priority Check'
        elif priority_check_pending:
            priority_check_text = 'Priority Check Requested'
            # Show when the next request becomes available underneath the
            # pending label so the owner still sees the 24-hour cooldown.
            priority_check_subtext = priority_check_cooldown_text
        elif base_tier != 'dormant':
            priority_check_text = 'Dormant only'
        elif priority_check_cooldown_remaining > 0:
            priority_check_text = priority_check_cooldown_text
        else:
            priority_check_text = 'Request Priority Check'
        if result and result.username:
            username = result.username
        elif result:
            username = 'Awaiting first sync'
        else:
            username = 'Not tracked - toggle the star to reconnect'
        data['consoles'].append({
            'fc': '-'.join(console[i:i+4] for i in range(0, 12, 4)),
            'username': username,
            'active': active,
            'network': network.lower_name(),
            'tracked': result is not None,
            'tier': tier,
            'last_updated': result.last_updated if result else 0,
            'last_updated_text': format_relative_time(result.last_updated) if result else 'Never',
            'next_update_text': format_next_due(due_at) if result else '',
            'refresh_enabled': refresh_enabled,
            'refresh_text': refresh_text,
            'refresh_subtext': refresh_subtext,
            'priority_check_enabled': priority_check_enabled,
            'priority_check_text': priority_check_text,
            'priority_check_subtext': priority_check_subtext,
            # A console the backend can't track (no Friend row, or one that has
            # never been evaluated - health_updated stays 0) has no real health
            # to report, so derive an error marker instead of a misleading "ok".
            'health': 'error' if (result is None or connection['health_updated'] == 0) else connection['health'],
            'health_reason_label': (
                'Not tracked' if result is None
                else 'Awaiting first sync' if connection['health_updated'] == 0
                else health_reason_label(connection['health_reason'])
            ),
            'health_updated': connection['health_updated'],
            'health_updated_text': format_relative_time(connection['health_updated']),
        })
    data.update(sidenav())
    response = render_template('dist/consoles.html', data=data)
    return response


# Service status page
@app.route('/status')
@limiter.limit(status_limit)
def status():
    from api.metrics import get_public_status
    data = sidenav()
    data['title'] = 'Status'
    data['service'] = get_public_status()
    response = render_template('dist/status.html', data=data)
    return response


@app.route('/status.html')
def status_redirect():
    return redirect('/status')


@app.route('/user/<string:friend_code>/')
def user_page(friend_code: str):
    network: NetworkType

    try:
        network = name_to_network_type(request.args.get('network'))

        normalised = validate_friend_code(friend_code)
        user_data = get_presence(normalised, network, False)
        if user_data['Exception']:
            return render_template('dist/404.html'), 404
        if not user_data['User']['username']:
            user_data['User']['username'] = 'Awaiting first sync'
    except Exception:
        app.logger.exception('user page failed for %s', friend_code)
        return render_template('dist/404.html'), 404

    if not user_data['User']['online'] or not user_data['User']['Presence']:
        user_data['User']['Presence']['game'] = None
    user_data['User']['favoriteGame'] = game_title(user_data['User']['favoriteGame'])
    user_data['User']['network'] = network.lower_name()
    if user_data['User']['favoriteGame']['name'] == 'Home Screen':
        user_data['User']['favoriteGame'] = None
    if not user_data['User']['mii']:
        user_data['User']['mii'] = mii_images(None)
    for i in ('accountCreation', 'lastAccessed', 'lastOnline'):
        if user_data['User'][i] == 0:
            user_data['User'][i] = 'Never'
        elif time.time() - user_data['User'][i] > 86400:
            user_data['User'][i] = datetime.datetime.fromtimestamp(user_data['User'][i], tz=datetime.UTC).astimezone().strftime('%b %d, %Y')
        elif time.time() - user_data['User'][i] > 600:
            s = str(datetime.timedelta(seconds=int(time.time() - user_data['User'][i]))).split(':')
            user_data['User'][i] = s[0] + 'h, ' + s[1] + 'm, ' + s[2] + 's ago'
        else:
            user_data['User'][i] = 'Just now'
    user_data.update(sidenav())
    response = make_response(render_template('dist/user.html', data = user_data))
    return response


@app.route('/terms')
def terms():
    return redirect('https://github.com/MCMi460/3DS-RPC/blob/main/TERMS.md')

##############
# API ROUTES #
##############


# Create entry in database with friendCode
@app.route('/api/user/create/<int:friend_code>/', methods=['POST'])
@limiter.limit(new_user_limit)
def new_user(friend_code: int, network: int = -1, user_check: bool = True):
    try:
        validate_friend_code(friend_code)

        if network == -1:
            request_arg = request.data.decode('utf-8', 'replace').split(',')[0]
            network = name_to_network_type(request_arg)
        network = NetworkType(network)

        if user_check:
            user_agent_check()

            # Require a valid console API key for API access.
            if not verify_console_key(friend_code, network, console_api_key()):
                raise UserError('invalid console API key')

        create_user(friend_code, network, True)
        return {
            'Exception': False,
        }
    except (UserError, FriendCodeValidityError) as e:
        return {
            'Exception': {
                'Error': str(e),
            }
        }
    except Exception:
        app.logger.exception('new_user failed for %s', friend_code)
        return {
            'Exception': {
                'Error': 'an unexpected error occurred',
            }
        }


# Grab presence from friendCode
@app.route('/api/user/<int:friend_code>/', methods=['GET'])
@limiter.limit(user_presence_limit)
def user_presence(friend_code: int):
    # Check if a specific network is being specified as a query parameter.
    network_name = request.args.get('network')
    if network_name:
        network = name_to_network_type(network_name)
    else:
        network = NetworkType.NINTENDO

    return get_presence(friend_code, network, True)


# Get the currently-active console for the authenticated user
@app.route('/api/user/activeConsoles', methods=['GET'])
@limiter.limit(console_list_limit)
def active_consoles():
    api_key = console_api_key()
    if not api_key:
        return {
            'Exception': {
                'Error': 'invalid console API key',
            }
        }
    discord_user = db.session.scalar(
        select(Discord).where(Discord.api_key == api_key)
    )
    if not discord_user:
        return {
            'Exception': {
                'Error': 'invalid console API key',
            }
        }

    consoles = []
    for connection in get_connected_consoles(discord_user.id):
        friend_code = connection['friend_code']
        active = connection['active']
        network_type = connection['network']
        # Only the single currently-active console is returned to the client.
        if not active:
            continue
        network = NetworkType(network_type)
        result = db.session.scalar(
            select(Friend)
            .where(Friend.friend_code == friend_code)
            .where(Friend.network == network)
        )
        if not result:
            continue

        presence = {}
        if result.online:
            presence = {
                'titleID': result.title_id,
                'updateID': result.upd_id,
                'joinable': result.joinable,
                'gameDescription': result.game_description,
                'game': game_title(result.title_id),
            }

        mii = result.mii
        if mii:
            mii = MiiData().mii_studio_url(mii)

        consoles.append({
            'friendCode': friend_code.zfill(12),
            'network': network.lower_name(),
            'active': active,
            'online': result.online,
            'username': result.username,
            'message': result.message,
            'mii': mii,
            'Presence': presence,
            'lastAccessed': result.last_accessed,
            'lastOnline': result.last_online,
            'accountCreation': result.account_creation,
            'favoriteGame': result.favorite_game,
        })

    return {
        'Exception': False,
        'consoles': consoles,
    }


# Toggle
@app.route('/api/toggle/<int:friend_code>/', methods=['POST'])
@limiter.limit(toggler_limit)
def toggler(friend_code: int):
    parts = request.data.decode('utf-8', 'replace').split(',')
    if len(parts) < 2:
        return 'failure!\nmalformed request!'
    token = parts[0].strip() or request.cookies.get('token', '')
    if parts[1].strip() not in ('0', '1'):
        return 'failure!\nmalformed request!'
    active = parts[1].strip() == '1'
    network = NetworkType.NINTENDO
    if len(parts) > 2 and parts[2]:
        network = name_to_network_type(parts[2])
    try:
        fc = validate_friend_code(friend_code)
    except FriendCodeValidityError:
        return 'failure!\nthat is not a real friendCode!'
    try:
        discord_id = user_from_token(token).id
    except UserError:
        return invalid_session_response()

    friend_stmt = (
        select(Friend)
        .where(Friend.friend_code == fc)
        .where(Friend.network == network)
    )
    friend = db.session.scalar(friend_stmt)

    if not friend:
        if not active:
            return 'failure!\nthat is not an existing friendCode!'
        # The backend automatically stopped tracking this friend (the bot
        # detected an "unfriending" and removed the Friend row). Re-register the
        # friend code so the backend picks it back up, then fall through to
        # re-activate the console below. If the user never re-friended the bot,
        # the backend will drop it again after the grace period.
        try:
            create_user(friend_code, network, True)
        except Exception:
            return 'failure!\nthat is not an existing friendCode!'
        friend = db.session.scalar(friend_stmt)
        if not friend:
            return 'failure!\nthat is not an existing friendCode!'

    link = db.session.scalar(
        select(DiscordFriends)
        .where(DiscordFriends.id == discord_id)
        .where(DiscordFriends.friend_code == fc)
        .where(DiscordFriends.network == network)
    )

    if not link:
        # A console may only be linked to a single account, per network.
        owner = db.session.scalar(
            select(DiscordFriends)
            .where(DiscordFriends.friend_code == fc)
            .where(DiscordFriends.network == network)
            .where(DiscordFriends.id != discord_id)
        )
        if owner:
            return 'failure!\nthat console is already linked to another account!'
        all_links = db.session.scalars(
            select(DiscordFriends).where(DiscordFriends.id == discord_id)
        ).all()
        if len(all_links) >= 10:
            return 'failure!\nyou can\'t have more than ten consoles added at one time!'

    if active:
        db.session.execute(
            update(DiscordFriends)
            .where(DiscordFriends.active.is_(True))
            .where(DiscordFriends.id == discord_id)
            .values(active = False)
        )
    if link:
        db.session.execute(
            update(DiscordFriends)
            .where(DiscordFriends.friend_code == fc)
            .where(DiscordFriends.network == network)
            .where(DiscordFriends.id == discord_id)
            .values(active=active)
        )
    else:
        db.session.execute(
            insert(DiscordFriends)
            .values(id=discord_id, friend_code=fc, active=active, network=network)
        )
    try:
        db.session.commit()
    except IntegrityError:
        # A concurrent request linked the same console first.
        db.session.rollback()
        return 'failure!\nthat console could not be linked!'
    return 'success!'


# Delete
@app.route('/api/delete/<int:friend_code>/', methods=['POST'])
@limiter.limit(toggler_limit)
def deleter(friend_code: int):
    try:
        fc = validate_friend_code(friend_code)
    except FriendCodeValidityError:
        return 'failure!\nthat is not a real friendCode!'
    parts = request.data.decode('utf-8', 'replace').split(',')
    token = parts[0].strip() or request.cookies.get('token', '')
    network = NetworkType.NINTENDO
    if len(parts) > 1 and parts[1]:
        network = name_to_network_type(parts[1])
    try:
        discord_id = user_from_token(token).id
    except UserError:
        return invalid_session_response()

    # Only the console's owner may remove it, and only then do we stop tracking it.
    owned = db.session.scalar(
        select(DiscordFriends)
        .where(DiscordFriends.id == discord_id)
        .where(DiscordFriends.friend_code == fc)
        .where(DiscordFriends.network == network)
    )
    if not owned:
        return 'failure!\nyou don\'t own this console!'

    db.session.execute(
        delete(DiscordFriends)
        .where(DiscordFriends.friend_code == fc)
        .where(DiscordFriends.network == network)
        .where(DiscordFriends.id == discord_id)
    )
    forget_friend(db.session, network, fc)
    db.session.commit()
    return 'success!'


# Force-refresh a console's profile (name, Mii, etc).
# This only sets a flag; the backend honors it the next time the user is
# processed in the queue (and enforces the 1-hour cooldown there).
@app.route('/api/refresh/<int:friend_code>/', methods=['POST'])
@limiter.limit(toggler_limit)
def refresher(friend_code: int):
    try:
        fc = validate_friend_code(friend_code)
    except FriendCodeValidityError:
        return 'failure!\nthat is not a real friendCode!'
    data = request.data.decode('utf-8', 'replace').split(',')
    if len(data) < 2:
        return 'failure!\nmalformed request!'
    token = data[0].strip() or request.cookies.get('token', '')
    network = name_to_network_type(data[1])
    try:
        discord_id = user_from_token(token).id
    except UserError:
        return invalid_session_response()

    owned = db.session.scalar(
        select(DiscordFriends)
        .where(DiscordFriends.id == discord_id)
        .where(DiscordFriends.friend_code == fc)
        .where(DiscordFriends.network == network)
    )
    if not owned:
        return 'failure!\nyou don\'t own this console!'

    friend = db.session.scalar(
        select(Friend)
        .where(Friend.friend_code == fc)
        .where(Friend.network == network)
    )
    if not friend:
        return 'failure!\nthat console is not currently tracked!'

    if friend.refresh_requested:
        return 'failure!\nan update is already requested'
    cooldown_remaining = refresh_remaining(friend.last_refresh, time.time())
    if cooldown_remaining > 0:
        if cooldown_remaining >= 3600:
            hours = max(1, math.ceil(cooldown_remaining / 3600))
            return f'failure!\ntry again in about {hours} hours'
        minutes = max(1, math.ceil(cooldown_remaining / 60))
        return f'failure!\ntry again in about {minutes} minutes'
    friend.refresh_requested = True
    try:
        db.session.commit()
    except Exception:
        app.logger.exception('refresh request failed for %s on %s', fc, network.lower_name())
        db.session.rollback()
        return 'failure!\nwe couldn\'t request an update!'
    return 'success!'


# Request a priority presence check for a dormant console. This promotes it to
# the fast lane until polled, but is limited to dormant consoles and rate-
# limited to once per 24 hours so slow consoles cannot bypass the normal queue.
@app.route('/api/priority-check/<int:friend_code>/', methods=['POST'])
@limiter.limit(toggler_limit)
def request_priority_check(friend_code: int):
    try:
        fc = validate_friend_code(friend_code)
    except FriendCodeValidityError:
        return 'failure!\nthat is not a real friendCode!'
    data = request.data.decode('utf-8', 'replace').split(',')
    if len(data) < 2:
        return 'failure!\nmalformed request!'
    token = data[0].strip() or request.cookies.get('token', '')
    network = name_to_network_type(data[1])
    try:
        discord_id = user_from_token(token).id
    except UserError:
        return invalid_session_response()

    owned = db.session.scalar(
        select(DiscordFriends)
        .where(DiscordFriends.id == discord_id)
        .where(DiscordFriends.friend_code == fc)
        .where(DiscordFriends.network == network)
    )
    if not owned:
        return 'failure!\nyou don\'t own this console!'

    friend = db.session.scalar(
        select(Friend)
        .where(Friend.friend_code == fc)
        .where(Friend.network == network)
    )
    if not friend:
        return 'failure!\nthat console is not currently tracked!'

    if friend.priority_check_requested:
        return 'failure!\na priority check is already requested'
    now = time.time()
    tier_entry = SchedulerEntry(
        friend_code=friend.friend_code,
        pid=0,
        online=bool(friend.online),
        last_online=int(friend.last_online or 0),
        account_creation=int(friend.account_creation or 0),
        refresh_requested=bool(friend.refresh_requested),
        last_accessed=int(friend.last_accessed or 0),
        priority_check_requested=False,
    )
    if console_tier(tier_entry, int(now), SchedulerConfig.from_env()) != 'dormant':
        return 'failure!\npriority checks are only available for dormant consoles'
    cooldown_remaining = priority_check_remaining(friend.last_priority_check, now)
    if cooldown_remaining > 0:
        if cooldown_remaining >= 3600:
            hours = max(1, math.ceil(cooldown_remaining / 3600))
            return f'failure!\ntry again in about {hours} hours'
        minutes = max(1, math.ceil(cooldown_remaining / 60))
        return f'failure!\ntry again in about {minutes} minutes'
    friend.priority_check_requested = True
    friend.last_priority_check = int(now)
    try:
        db.session.commit()
    except Exception:
        app.logger.exception('priority check request failed for %s on %s', fc, network.lower_name())
        db.session.rollback()
        return 'failure!\nwe couldn\'t request a priority check!'
    return 'success!'


# Regenerate the logged-in user's API key
@app.route('/api/regenerate-key/', methods=['POST'])
@limiter.limit(toggler_limit)
def regenerate_key():
    try:
        discord_user = user_from_token(request.cookies['token'])
    except (UserError, KeyError):
        # KeyError: the browser sent no token cookie at all, which is the same
        # dead-session case as a token that no longer maps to an account.
        return invalid_session_response()
    new_key = secrets.token_hex(16)

    try:
        db.session.execute(
            update(Discord)
            .where(Discord.id == discord_user.id)
            .values(api_key=new_key)
        )
        db.session.commit()
    except Exception:
        app.logger.exception('failed to regenerate API key for %s', discord_user.id)
        db.session.rollback()
        return 'failure!\nwe couldn\'t regenerate your key!'
    return 'success!'


# Toggle one
@app.route('/api/settings/<string:which>/', methods=['POST'])
@limiter.limit(toggler_limit)
def settings_toggler(which: str):
    if which not in ('smallImage', 'profileButton', 'rpcEnabled'):
        return 'failure!\nthat is not a valid setting!'
    raw_toggle = request.data.decode('utf-8', 'replace').strip()
    if raw_toggle not in ('0', '1'):
        return 'failure!\nmalformed request!'
    toggle = raw_toggle == '1'
    token = request.cookies.get('token')
    if not token:
        # No session cookie at all; treat it the same as a stale one so the
        # browser is sent through the reconnect flow instead of a dead toggle.
        return invalid_session_response()
    if which == 'smallImage':
        which = 'show_small_image'
    elif which == 'profileButton':
        which = 'show_profile_button'
    else:
        which = 'rpc_enabled'
    try:
        result = db.session.execute(
            update(Discord)
            .where(Discord.site_session_token == token)
            .values({getattr(Discord, which): toggle})
        )
        if not result.rowcount:
            # The cookie no longer maps to an account, so nothing was updated.
            db.session.rollback()
            return invalid_session_response()
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'failure!\nwe couldn\'t update that setting!'
    return 'success!'


# Make Nintendo's cert a 'secure' cert
_CDN_FILE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')


@app.route('/cdn/i/<string:file>/', methods=['GET'])
@limiter.limit(cdn_limit)
def cdn_image(file: str):
    # Reject anything that is not a plain CDN file name: no path separators,
    # control characters, or query/fragment markers.
    if not _CDN_FILE_NAME.fullmatch(file):
        abort(404)
    # Nintendo's legacy CDN certificates are rejected by modern OpenSSL.
    upstream = requests.get(
        f'https://kanzashi-ctr.cdn.nintendo.net/i/{quote(file)}',
        verify=False,
        timeout=30,
    )
    upstream.raise_for_status()
    response = make_response(upstream.content)
    response.headers['Content-Type'] = upstream.headers.get('Content-Type', 'image/jpeg')
    return response


# Local image cache
@app.route('/cdn/l/<string:file>/', methods=['GET'])
@limiter.limit(cdn_limit)
def local_image_cdn(file: str):
    try:
        file = hex(int(file, 16)).replace('0x', '').zfill(16).upper()
    except ValueError:
        abort(404)
    return send_file(os.path.join(app.root_path, 'cache', file + '.png'))


# Login route
@app.route('/login', methods=['POST'])
@limiter.limit(new_user_limit)
def login():
    try:
        fc = validate_friend_code(request.form.get('fc'))
        network_raw = request.form.get('network')
        network = NetworkType(int(network_raw)) if network_raw else NetworkType.NINTENDO
        new_user(fc, network, False)
    except FriendCodeValidityError:
        return redirect('/error?reason=' + quote('That friend code is not valid.'))
    except Exception:
        return redirect('/error?reason=' + quote('We couldn\'t register that friend code.'))
    return redirect(f'/success.html?fc={fc}&network={network.lower_name()}')


# Discord route
@app.route('/authorize')
@limiter.limit(new_user_limit)
def authorize():
    if request.args.get('error'):
        return redirect('/error?reason=' + quote('Discord authorization was cancelled or denied.'))
    if not request.args.get('code'):
        return render_template('dist/404.html'), 404
    try:
        token, user, pfp = create_discord_user(request.args['code'])
    except UserError as e:
        if str(e) == 'reauth':
            # Stale/replayed/mismatched authorization (e.g. a browser replaying
            # a cached redirect, or an already-used single-use code). Clear the
            # dead session and let the user reconnect Discord.
            return discord_reauth_redirect('Your Discord login could not be verified. Please reconnect Discord.')
        app.logger.exception('Discord authorization failed')
        return redirect('/error?reason=' + quote('We couldn\'t complete Discord authorization. Please try again.'))
    except Exception:
        app.logger.exception('Discord authorization failed')
        return redirect('/error?reason=' + quote('We couldn\'t complete Discord authorization. Please try again.'))
    response = make_response(redirect('/consoles'))
    return set_session_cookies(response, token, user, pfp)


@app.route('/refresh')
def refresh():
    if not local:
        return redirect('/404.html')
    token = request.cookies.get('token')
    if not token:
        return redirect('/connect')
    try:
        token, user, pfp = refresh_bearer(token)
    except Exception:
        # Do not delete the account on a transient Discord/network failure.
        app.logger.exception('local Discord refresh failed')
        return discord_reauth_redirect('Your Discord session could not be refreshed. Please reconnect Discord.')
    response = make_response(redirect('/consoles'))
    return set_session_cookies(response, token, user, pfp)


if __name__ == '__main__':
    if local:
        app.run(host='0.0.0.0', port=port)
    else:
        import gevent.pywsgi
        server = gevent.pywsgi.WSGIServer(('0.0.0.0', port), app)
        server.serve_forever()
