# Created by Deltaion Lee (MCMi460) on Github

import os
import sys
import threading
import time

from .love3 import *

try:
    terminalSize = os.get_terminal_size(0).columns - 2
except OSError:
    terminalSize = 40

class Color:
    DEFAULT = '\033[0m'
    RED = '\033[91m'
    PURPLE = '\033[0;35m'
    YELLOW = '\033[93m'
    BLUE = '\033[94m'
    GREEN = '\033[92m'

class ProgressBar: # Written with help from https://stackoverflow.com/a/3160819/11042767
    def __init__(self, width:int = terminalSize):
        self.width = width
        sys.stdout.write('[%s]' % (' ' * self.width))
        sys.stdout.flush()
        sys.stdout.write('\r[')

        self.progress = 0
        self.close = True

    def update(self, fraction:float):
        fraction = int(fraction * self.width)
        self.progress += fraction
        def loop(self):
            for n in range(fraction):
                self.close = False
                sys.stdout.write('#')
                sys.stdout.flush()
                time.sleep(0.1)
                self.close = False
            self.close = True
        threading.Thread(target = loop, args = (self,)).start()

    def end(self): # Can take up time on main thread to finish
        for n in range(self.width - self.progress):
            sys.stdout.write('#')
            sys.stdout.flush()
        for i in range(10):
            while not self.close:
                time.sleep(0.2)
        sys.stdout.write(']\n')

def normalize_title_name(name: str) -> str:
    """Collapse embedded line breaks and HTML breaks in a title name."""
    if not name:
        return name
    name = name.replace('\r', ' ').replace('\n', ' ').replace('<br>', ' ')
    return ' '.join(name.split())


# Build lookup tables once so per-request title rendering stays O(1).
def build_title_indexes(titlesToUID, titleDatabase):
    uid_index = {entry['TitleID']: entry['UID'] for entry in titlesToUID}
    title_index = {}
    for region in titleDatabase:
        for title in region['eshop']['contents']['content']:
            title_index[title['title']['@id']] = title['title']
    return uid_index, title_index


# Get image url from title ID
def getTitle(titleID, titlesToUID, titleDatabase, uid_index = None, title_index = None):
    _pass = None

    uid = None
    tid = normalize_title_id(titleID)
    _template = {
        'name': 'Unknown 3DS App',
        'icon_url': '',
        'banner_url': '',
        'publisher': {
            'name': 'Unknown',
        },
        'star_rating_info': {
            'score': '??',
        },
        'display_genre': '??',
        'price_on_retail': '$??.??',
        'release_date_on_eshop': '????-??-??',
        '@id': tid,
    }
    if uid_index is not None:
        uid = uid_index.get(tid)
    else:
        for game in titlesToUID:
            if game['TitleID'] == tid:
                uid = game['UID']
                break
    if not uid:
        if tid == ''.zfill(16):
            _pass = _template
            _pass['name'] = 'Home Screen'
        else:
            _pass = _template
        # raise TitleIDMatchError('unknown title id: %s' % tid)

    game = None
    if title_index is not None:
        if uid:
            game = title_index.get(uid)
    else:
        for region in titleDatabase:
            for title in region['eshop']['contents']['content']:
                if title['title']['@id'] == uid:
                    game = title['title']
                    break
            if game:
                break
    if not game:
        _pass = _template
        # raise GameMatchError('unknown game: %s' % uid)
    if _pass:
        game = _pass

    for key, value in _template.items():
        if key not in game:
            game[key] = value

    if game == _template:
        response = getTitleInfo(tid)
        if response:
            game['name'] = response['short']
            game['publisher']['name'] = response['publisher']
            game['icon_url'] = '/cdn/l/' + response['imageID']
            game['banner_url'] = '/cdn/l/' + response['imageID']

    # Support browsers' security stuff
    game['icon_url'] = game['icon_url'].replace('https://kanzashi-ctr.cdn.nintendo.net/i/', '/cdn/i/')
    game['banner_url'] = game['banner_url'].replace('https://kanzashi-ctr.cdn.nintendo.net/i/', '/cdn/i/')
    if isinstance(game.get('name'), str):
        game['name'] = normalize_title_name(game['name'])

    return game

# Exception handling
def APIExcept(r):
    text = r.text
    if '429' in r.text:
        text = 'You have reached your rate-limit for this resource.'
    elif '502' in r.text:
        text = 'The frontend is offline. Please try again later.'
    raise APIException(text)

class APIException(Exception):
    pass

class TitleIDMatchError(Exception):
    pass

class GameMatchError(Exception):
    pass
