# Created by Deltaion Lee (MCMi460) on Github
# Grab icons and title information from IDBE database

# A solid afternoon was spent. :D

# Thank you to 3DBrew's IDBE page (https://www.3dbrew.org/wiki/IDBE)

import json
import math
import os
from binascii import unhexlify

import requests
from Cryptodome.Cipher import AES
from PIL import Image


def normalize_title_id(title_id) -> str:
	"""Normalize decimal/hex/prefixed Title IDs to 16-char uppercase hex."""
	if isinstance(title_id, bool) or title_id is None:
		return '0' * 16
	if isinstance(title_id, int):
		value = title_id
	else:
		text = str(title_id).strip()
		if not text:
			return '0' * 16
		try:
			is_hex = (
				text.lower().startswith('0x')
				or any(char in 'abcdefABCDEF' for char in text)
				or (len(text) == 16 and text.startswith('0'))
			)
			value = int(text, 16 if is_hex else 10)
		except ValueError:
			return '0' * 16
	if value < 0 or value > 0xFFFFFFFFFFFFFFFF:
		return '0' * 16
	return f'{value:016X}'


def getTitleData(titleID:hex):
	# Nintendo's legacy CDN certificates are rejected by modern OpenSSL, so
	# these requests cannot be verified. The URL is a fixed Nintendo host.
	r = requests.get(
		f'https://idbe-ctr.cdn.nintendo.net/icondata/10/{titleID.zfill(16)}.idbe',
		verify = False,
		timeout = 15,
	)
	r.raise_for_status()
	data = r.content

	IV = unhexlify('A46987AE47D82BB4FA8ABC0450285FA4')

	K0 = unhexlify('4AB9A40E146975A84BB1B4F3ECEFC47B')
	K1 = unhexlify('90A0BB1E0E864AE87D13A6A03D28C9B8')
	K2 = unhexlify('FFBB57C14E98EC6975B384FCF40786B5')
	K3 = unhexlify('80923799B41F36A6A75FB8B48C95F66F')

	AES_KEYS = [K0, K1, K2, K3]

	key = AES_KEYS[data[1]]

	decipher = AES.new(key,AES.MODE_CBC,IV)

	return decipher.decrypt(data[2:])

def getTitleInfo(titleID:hex):
	titleID = normalize_title_id(titleID)
	if titleID == ''.zfill(16):
		return None

	if os.path.isfile('cache/homebrew' + titleID + '.txt'):
		return None

	if os.path.isfile('cache/' + titleID + '.txt') and os.path.isfile('cache/' + titleID + '.png'):
		with open('cache/' + titleID + '.txt', 'r') as file:
			return json.loads(file.read())

	try:
		data = getTitleData(titleID)
	except requests.HTTPError as e:
		# Only a 404 is permanent (homebrew/unknown title). Never cache a
		# transient failure as "homebrew", or the title stays broken forever.
		if e.response is not None and e.response.status_code == 404:
			with open('cache/homebrew' + titleID + '.txt', 'w') as file:
				file.write('')
		return None
	except Exception:
		return None

	for i in range(3):
		offset = 0x50 + i * 0x200

		n = data[offset:offset+0x200]
		short = n[0x00:0x00+0x80].decode('utf-16').replace('\x00', '')
		long = n[0x80:0x80+0x100].decode('utf-16').replace('\x00', '')
		publisher = n[0x180:0x180+0x80].decode('utf-16').replace('\x00', '')
		if short:
			break

	ret = {
		'short': short,
		'long': long,
		'publisher': publisher,
		'imageID': titleID,
	}

	with open('cache/' + titleID + '.txt', 'w') as file:
		file.write(json.dumps(ret))

	icon_data = data[0x24D0:0x24D0+0x1200] # 48x48 icon data

	# Taken from Repo3DS (https://github.com/Repo3DS/shop-cache/blob/master/TitleInfo.py)
	(w, h) = (48, 48)
	tiled_icon = Image.frombuffer('RGB', (w, h), icon_data, 'raw', 'BGR;16')
	# Untile the image
	tile_order = [0,1,8,9,2,3,10,11,16,17,24,25,18,19,26,27,4,5,12,13,6,7,14,15,20,21,28,29,22,23,30,31,32,33,40,41,34,35,42,43,48,49,56,57,50,51,58,59,36,37,44,45,38,39,46,47,52,53,60,61,54,55,62,63]
	icon = Image.new('RGB', (w, h))
	pos = 0
	for y in range(0, h, 8):
		for x in range(0, w, 8):
			for k in range(8 * 8):
				xoff = tile_order[k] % 8
				yoff = int((tile_order[k] - xoff) / 8)

				posx = pos % w
				posy = math.floor(pos / w)
				pos += 1

				pixel = tiled_icon.getpixel((posx, posy))
				icon.putpixel((x + xoff, y + yoff), pixel)

	icon.save('cache/' + titleID + '.png', 'PNG')

	return ret
