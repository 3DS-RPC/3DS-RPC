import json
import logging
import pickle
import time
from collections import defaultdict
from dataclasses import dataclass
from functools import cache
from urllib.parse import urlparse

import requests
from requests.exceptions import HTTPError
from sqlalchemy import and_, create_engine, delete, select, update
from sqlalchemy.orm import Session

from api.love2 import *
from api.networks import NetworkType
from api.private import CLIENT_ID, CLIENT_SECRET, HOST
from api.settings import PRESENCE_STALE_SECONDS
from database import Discord as DiscordTable
from database import DiscordFriends, Friend, get_db_url

API_ENDPOINT: str = 'https://discord.com/api/v10'

# How often to run a scan pass when idle, plus Discord API limits.
LOOP_INTERVAL = 2
REQUEST_TIMEOUT = 30
MAX_RATE_LIMIT_RETRIES = 5   # how many times to retry a 429 using Retry-After
MANUAL_RATE_LIMIT = 30       # seconds between manual presence updates/resets
PRESENCE_MIN_INTERVAL = 60   # seconds before re-issuing a presence update
TOKEN_LIFETIME = 604800      # Discord OAuth2 access token lifetime (7 days)
TOKEN_REFRESH_BUFFER = 1800  # refresh the token 30 minutes before expiry
RESET_RETRY_COOLDOWN = 300   # cap reset attempts for users whose reset keeps failing

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# Tracks the last reset_presence attempt per user id so users whose resets keep
# failing aren't hammered with requests on every single loop pass.
_last_reset_attempts: dict = {}

# Last presence payload successfully pushed, keyed by Discord user id. This lets
# a changed 3DS presence be sent immediately while unchanged sessions are only
# refreshed at PRESENCE_MIN_INTERVAL.
_last_presence_states: dict[int, tuple[tuple, float]] = {}

# Reused HTTP session for Discord API calls.
http = requests.Session()


def _presence_is_fresh_online(friend_data, now: float) -> bool:
	"""True when the worker has confirmed this console online recently."""
	if not friend_data.online:
		return False
	last_online = int(friend_data.last_online or 0)
	if last_online <= 0:
		return True
	return now - last_online <= PRESENCE_STALE_SECONDS


def _presence_signature(discord_friend, discord_user, friend_data) -> tuple:
	"""Values that change what Discord should display for this console."""
	return (
		discord_friend.friend_code,
		discord_friend.network,
		bool(friend_data.online),
		friend_data.title_id,
		friend_data.game_description,
		friend_data.username,
		friend_data.mii,
		discord_user.show_profile_button,
		discord_user.show_small_image,
	)


def _can_attempt_reset(user, now: float) -> bool:
	"""Quiet pre-check so the loop doesn't log rate-limit/cooldown spam."""
	if now - (user.last_accessed or 0) <= MANUAL_RATE_LIMIT:
		return False
	last_attempt = _last_reset_attempts.get(user.id)
	return last_attempt is None or now - last_attempt >= RESET_RETRY_COOLDOWN


def _choose_console_row(rows, now: float):
	"""Pick the best eligible console if legacy data has more than one active."""
	return max(
		rows,
		key=lambda row: (
			_presence_is_fresh_online(row[2], now),
			int(row[2].last_online or 0),
			int(row[2].last_updated or 0),
		),
	)


def _retry_after_seconds(response) -> float:
	"""How long Discord wants us to wait before retrying after a 429."""
	retry_after = response.headers.get('Retry-After')
	if retry_after is None:
		try:
			retry_after = str(response.json()['retry_after'])
		except (ValueError, KeyError):
			retry_after = response.headers.get('X-RateLimit-Reset-After')
	return float(retry_after or 0)


def _respect_rate_limit(response) -> None:
	"""Sleep until the current rate-limit bucket resets if we've exhausted it."""
	remaining = response.headers.get('X-RateLimit-Remaining')
	if remaining is None or int(remaining) > 0:
		return

	reset_after = response.headers.get('X-RateLimit-Reset-After')
	if reset_after is None:
		reset = response.headers.get('X-RateLimit-Reset')
		if reset is None:
			return
		reset_after = max(0.0, float(reset) - time.time())
	log.warning('[RATE LIMIT EXHAUSTED] waiting %ss', reset_after)
	time.sleep(float(reset_after))


def discord_post(url: str, bearer_token: str, data: dict, content_type: str = 'application/json'):
	"""POST to the Discord API, honoring its rate-limit response headers."""
	headers = {
		'Content-Type': content_type,
	}
	if bearer_token:
		headers['Authorization'] = f'Bearer {bearer_token}'
	payload = json.dumps(data) if content_type == 'application/json' else data

	response = None
	for attempt in range(MAX_RATE_LIMIT_RETRIES):
		response = http.post(url, data=payload, headers=headers, timeout=REQUEST_TIMEOUT)
		if response.status_code == 429:
			retry_after = _retry_after_seconds(response)
			log.warning(
				'[RATE LIMITED] %s (attempt %s/%s), waiting %ss',
				url, attempt + 1, MAX_RATE_LIMIT_RETRIES, retry_after
			)
			time.sleep(retry_after)
			continue
		# Pace proactively if we've exhausted this bucket.
		_respect_rate_limit(response)
		return response

	response.raise_for_status()
	return response

with open('./cache/databases.dat', 'rb') as file:
	t = pickle.loads(file.read())
	titleDatabase = t[0]
	titlesToUID = t[1]

@cache
def cached_get_title(title_id: str) -> dict:
	"""Cached wrapper around getTitle, which does expensive linear scans
	over the title database on every call. Results are shared and must be
	treated as read-only (callers already share them in the original code)."""
	return getTitle(title_id, titlesToUID, titleDatabase)

engine = create_engine(get_db_url())

session = Session(engine)

@dataclass
class UserData:
	"""Represents information about the current Discord user's game."""
	friend_code: str
	online: bool
	game: dict
	game_description: str
	username: str
	mii_urls: dict | None


class DiscordSession:
	def retire(self, refresh_token: str):
		session.execute(
			update(DiscordTable)
			.where(DiscordTable.refresh_token == refresh_token)
			.values(
				rpc_session_token=None,
				last_accessed=time.time()
			)
		)
		session.commit()

	def create(self, refresh_token: str, session_token: str | None):
		session.execute(
			update(DiscordTable)
			.where(DiscordTable.refresh_token == refresh_token)
			.values(
				rpc_session_token=session_token,
				last_accessed=time.time()
			)
		)
		session.commit()


def _absolute_url(value: str) -> bool:
	if not value:
		return False
	try:
		parsed = urlparse(value)
	except ValueError:
		return False
	return parsed.scheme in ('http', 'https') and bool(parsed.netloc)


class APIClient:
	current_user: DiscordTable

	def __init__(self, current_user: DiscordTable):
		self.current_user = current_user


	def update_presence(self, user_data: UserData, network: NetworkType):
		if time.time() - self.current_user.last_accessed <= MANUAL_RATE_LIMIT:
			log.info('[MANUAL RATE LIMITED] %s', self.current_user.id)
			return False

		game = user_data.game

		# This ends up in an array of activities - see `data` below.
		activity_data = {
			'type': 0,
			'application_id': CLIENT_ID,
			'assets': {},
			'name': game['name'] + ' (3DS)',
			'platform': 'desktop'
		}

		base = HOST.rstrip('/')
		icon_url = game['icon_url']
		if icon_url and icon_url.startswith('/'):
			icon_url = base + icon_url if base else ''
		if _absolute_url(icon_url):
			activity_data['assets']['large_image'] = icon_url
			activity_data['assets']['large_text'] = game['name']
		if user_data.game_description:
			activity_data['details'] = user_data.game_description

		# Only add a profile button if the user has enabled it.
		if user_data.username and self.current_user.show_profile_button:
			profile_url = base + '/user/' + user_data.friend_code + '/?network=' + network.lower_name() if base else ''
			if _absolute_url(profile_url):
				activity_data['buttons'] = [{
					'label': 'Profile',
					'url': profile_url
				}]

		# Similarly, only show the user's Mii if enabled.
		if user_data.username and self.current_user.show_small_image and user_data.mii_urls:
			face_url = user_data.mii_urls.get('face', '')
			if _absolute_url(face_url):
				# Format as a human-readable friend code (XXXX-XXXX-XXXX).
				user_friend_code = '-'.join(user_data.friend_code[i:i+4] for i in range(0, 12, 4))
				user_network_name = network.lower_name().capitalize()
				small_text_detail = f"{user_friend_code} on {user_network_name}"

				activity_data['assets']['small_image'] = face_url
				activity_data['assets']['small_text'] = small_text_detail

		if not activity_data['assets']:
			activity_data.pop('assets')

		# Quickly sanitize our activity data by truncating
		# any text exceeding the maximum field limit, 128 characters.
		for key_name in list(activity_data):
			# However, don't modify image assets as they can go over 128.
			if 'image' in key_name:
				continue

			if isinstance(activity_data[key_name], str) and len(activity_data[key_name]) > 128:
				activity_data[key_name] = activity_data[key_name][:128]

		had_token = bool(self.current_user.rpc_session_token)
		data = {'activities': [activity_data]}
		if had_token:
			data['token'] = self.current_user.rpc_session_token

		r = discord_post(f'{API_ENDPOINT}/users/@me/headless-sessions', self.current_user.bearer_token, data)
		if had_token and r.status_code in (400, 404):
			# The stored headless session expired or was invalidated. Drop it and
			# create a fresh session instead of failing forever with the stale token.
			log.info('[STALE SESSION] Creating new headless session for %s', self.current_user.id)
			DiscordSession().retire(self.current_user.refresh_token)
			data.pop('token', None)
			r = discord_post(f'{API_ENDPOINT}/users/@me/headless-sessions', self.current_user.bearer_token, data)
		r.raise_for_status()

		response = r.json()
		DiscordSession().create(self.current_user.refresh_token, response['token'])
		return True


	def reset_presence(self):
		user_id = self.current_user.id
		refresh_token = self.current_user.refresh_token
		session_token = self.current_user.rpc_session_token
		if not session_token:
			log.info('[NO SESSION TO RESET] %s', user_id)
			return False
		now = time.time()
		if now - self.current_user.last_accessed <= MANUAL_RATE_LIMIT:
			log.info('[MANUAL RATE LIMITED] %s', user_id)
			return False
		last_attempt = _last_reset_attempts.get(user_id)
		if last_attempt is not None and now - last_attempt < RESET_RETRY_COOLDOWN:
			log.info('[RESET COOLDOWN] %s', user_id)
			return False
		_last_reset_attempts[user_id] = now

		def finish():
			DiscordSession().retire(refresh_token)
			_last_reset_attempts.pop(user_id, None)
			_last_presence_states.pop(user_id, None)
			return True

		# Discord doesn't always properly terminate activity sessions anymore,
		# so we explicitly clear them first to avoid ghost/stuck presence before disconnecting
		data = {
			'activities': [],
			'token': session_token,
		}
		r = discord_post(f'{API_ENDPOINT}/users/@me/headless-sessions', self.current_user.bearer_token, data)
		if r.status_code in (400, 404):
			# Session already expired; make sure the stale token is cleared too.
			return finish()
		r.raise_for_status()

		# Then delete the session
		data = {
			'token': session_token,
		}
		r = discord_post(f'{API_ENDPOINT}/users/@me/headless-sessions/delete', self.current_user.bearer_token, data)
		if r.status_code in (400, 404):
			# The clear worked but Discord no longer knows the session; retire it.
			return finish()
		r.raise_for_status()
		return finish()


	def refresh_bearer(self):
		log.info('[REFRESH BEARER %s]', self.current_user.id)
		current_refresh_token = self.current_user.refresh_token
		data = {
			'client_id': f'{CLIENT_ID}',
			'client_secret': f'{CLIENT_SECRET}',
			'grant_type': 'refresh_token',
			'refresh_token': current_refresh_token,
		}
		json_response = discord_post(f'{API_ENDPOINT}/oauth2/token', '', data, 'application/x-www-form-urlencoded')
		json_response.raise_for_status()
		response = json_response.json()

		# Rotate the tokens on the ORM object itself; the flush on commit will
		# persist them and keep the identity map in sync automatically.
		self.current_user.refresh_token = response['refresh_token']
		self.current_user.bearer_token = response['access_token']
		self.current_user.generation_date = time.time()
		session.commit()


	def delete_discord_user(self):
		user_id = self.current_user.id
		log.warning('[DELETING %s]', user_id)
		session.execute(delete(DiscordTable).where(DiscordTable.id == user_id))
		session.execute(delete(DiscordFriends).where(DiscordFriends.id == user_id))
		session.commit()


def run_loop_pass():
	# End the previous loop's transaction and drop the session's identity map
	# so the SELECTs below read freshly-committed rows (e.g. users/consoles added
	# or toggled by the web frontend while this process was already running)
	# instead of stale, cached objects from an earlier loop.
	session.rollback()
	session.expire_all()

	# First, refresh all OAuth2 bearer tokens if necessary.
	all_users = session.scalars(select(DiscordTable)).all()
	for oauth_user in all_users:
		# We only need to refresh 30 minutes before the token expires.
		if time.time() - oauth_user.generation_date < TOKEN_LIFETIME - TOKEN_REFRESH_BUFFER:
			continue

		# A 400/401/403 here means the refresh token is now invalid,
		# likely due to the user removing access via Discord,
		# so we remove the account. Transient 5xx/429 responses are
		# skipped and retried on the next loop instead.
		api_client = APIClient(oauth_user)
		try:
			api_client.refresh_bearer()
		except HTTPError as e:
			# Only a 400/401/403 means the refresh token itself is invalid
			# (e.g. the user revoked access), so only then should we delete the
			# account. Transient 5xx or 429 responses should just skip and
			# retry next loop instead of wiping the user's data.
			if e.response.status_code in (400, 401, 403):
				api_client.delete_discord_user()
			else:
				log.warning('[REFRESH FAILURE] %s', e)

	# Fetch active Discord connections together with their account and friend
	# rows in a single query instead of issuing per-friend SELECTs (N+1).
	discord_rows = session.execute(
		select(DiscordFriends, DiscordTable, Friend)
			.join(DiscordTable, DiscordTable.id == DiscordFriends.id)
			.join(
				Friend,
				and_(
					Friend.friend_code == DiscordFriends.friend_code,
					Friend.network == DiscordFriends.network,
				)
			)
			.where(DiscordFriends.active)
			.where(DiscordTable.rpc_enabled)
	).all()

	rows_by_user = defaultdict(list)
	for row in discord_rows:
		rows_by_user[row[1].id].append(row)

	# Any account with a live RPC session but no eligible console (RPC disabled,
	# all consoles inactive, or the friend row was purged) must have its status
	# cleared. Otherwise a disabled/deleted console leaves Discord stuck showing
	# the last game forever.
	session_users = session.scalars(
		select(DiscordTable).where(DiscordTable.rpc_session_token.is_not(None))
	).all()
	inactive_users = [user for user in session_users if user.id not in rows_by_user]
	if inactive_users:
		log.info('[INACTIVES] Handling %s', len(inactive_users))
	for inactive_user in inactive_users:
		if not _can_attempt_reset(inactive_user, time.time()):
			continue
		api_client = APIClient(inactive_user)
		try:
			log.info('[INACTIVES] Resetting %s', inactive_user.id)
			api_client.reset_presence()
		except Exception as e:
			log.warning('[INACTIVE RESET FAILURE] %s', e)
			# api_client.delete_discord_user()

	if not rows_by_user:
		time.sleep(LOOP_INTERVAL)
		return

	active_ids = set(rows_by_user)
	for stale_id in list(_last_presence_states):
		if stale_id not in active_ids:
			_last_presence_states.pop(stale_id, None)

	now = time.time()
	for user_id, rows in rows_by_user.items():
		discord_friend, discord_user, friend_data = _choose_console_row(rows, now)
		api_client = APIClient(discord_user)

		if not _presence_is_fresh_online(friend_data, now):
			# If the user is offline (or the worker stopped confirming their
			# online presence), there's no session to reset when we never
			# created one.
			if not discord_user.rpc_session_token:
				_last_presence_states.pop(user_id, None)
				continue

			# Remove our presence for this now-offline/stale user.
			if not _can_attempt_reset(discord_user, time.time()):
				continue
			try:
				reason = 'offline' if not friend_data.online else 'stale presence'
				log.info('[FRIENDS] Resetting presence (%s) for %s on %s', reason, friend_data.friend_code, friend_data.network.lower_name())
				api_client.reset_presence()
			except Exception as e:
				log.warning('[FRIEND RESET FAILURE] %s', e)
				# api_client.delete_discord_user()
			continue

		signature = _presence_signature(discord_friend, discord_user, friend_data)
		last_state = _last_presence_states.get(user_id)
		changed = last_state is None or last_state[0] != signature
		# React to a changed 3DS presence as soon as Discord's per-user API
		# throttle allows, while only refreshing unchanged sessions periodically.
		elapsed = now - (discord_user.last_accessed or 0)
		if elapsed <= (MANUAL_RATE_LIMIT if changed else PRESENCE_MIN_INTERVAL):
			continue

		log.info('[FRIENDS] Creating RPC for Discord ID %s - %s on %s]', discord_friend.id, discord_friend.friend_code, discord_friend.network.lower_name())
		try:
			principal_id = friend_code_to_principal_id(friend_data.friend_code)
		except FriendCodeValidityError as e:
			log.warning('[FRIENDS] Skipping invalid friend code %s on %s: %s', friend_data.friend_code, friend_data.network.lower_name(), e)
			continue

		try:
			mii = friend_data.mii
			if mii:
				mii = MiiData().mii_studio_url(mii)
			friend_code = str(principal_id_to_friend_code(principal_id)).zfill(12)
			title_data = cached_get_title(friend_data.title_id)

			discord_user_data = UserData(
				friend_code=friend_code,
				online=friend_data.online,
				game=title_data,
				game_description=friend_data.game_description,
				username=friend_data.username,
				mii_urls=mii
			)

			updated = api_client.update_presence(discord_user_data, discord_friend.network)
			if updated:
				_last_presence_states[user_id] = (signature, time.time())
		except Exception as e:
			log.warning('[FRIEND PRESENCE FAILURE] %s', e)
			# api_client.delete_discord_user()

	# Pace the loop before the next scan pass.
	time.sleep(LOOP_INTERVAL)


if __name__ == '__main__':
	while True:
		try:
			run_loop_pass()
		except Exception:
			log.exception('Unhandled error in main loop; retrying in %ss', LOOP_INTERVAL)
			session.rollback()
			time.sleep(LOOP_INTERVAL)
